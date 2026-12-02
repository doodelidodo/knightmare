"""Motiv-Drill (seit 2.0): eine Serie eigener Aufgaben zu genau einem Motiv.

Die Tagessession mischt - das ist fuer die Wiederholung richtig. Wer aber
weiss, dass er immer wieder in Gabeln laeuft, will einmal acht Gabeln am
Stueck sehen, bis das Muster sitzt. Das ist der Drill:

* Motive aus beiden Achsen der Analyse: was du falsch gemacht hast
  (Figur eingestellt, Drohung uebersehen, in Gabel gelaufen, ...) und was du
  liegen gelassen hast (Gabel, Fesselung/Spiess, Abzug, Matt, Material).
* Eine Serie = bis zu acht vorbereitete Aufgaben aus chess_tactic, faellige
  und neue zuerst, gelernte zuletzt, keine Stellung doppelt. Beim ersten
  Aufruf festgeschrieben (chess_drill_task); "Neue Runde" nimmt, wenn
  moeglich, andere Aufgaben.
* Ablauf wie in der Session: Widerlegung finden, besseren Zug finden,
  Erklaerung. Der erste Versuch zaehlt auch fuer die Wiederholung (Leitner) -
  ausser die Aufgabe wurde heute schon gezaehlt.
* Fehlen Aufgaben zu einem Motiv, werden passende Fehler aus den letzten
  Monaten im Hintergrund vorbereitet.
"""

from __future__ import annotations

import logging
import random
import threading
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import and_, false, or_, select, update
from sqlalchemy.engine import Engine as DbEngine

from . import coach
from . import tactics as _tactics
from .models import ChessDrillTask, ChessGame, ChessMove, ChessTactic, utc_now
from .tactics import Engine, TacticSettings, scope_where

log = logging.getLogger(__name__)

DRILL = ChessDrillTask.__table__
TACTICS = ChessTactic.__table__
GAMES = ChessGame.__table__
MOVES = ChessMove.__table__

SIZE = 8
RECENT_DAYS = 28
PREPARE_DAYS = 180
PREPARE_MAX = 16
SERIOUS = ("mistake", "blunder")

# Reihenfolge = Anzeige. kind: "error" = was du getan hast, "missed" = was du
# liegen gelassen hast.
THEMES: dict[str, dict[str, Any]] = {
    "hanging": {"kind": "error", "error_type": ("hanging_piece",)},
    "threat": {"kind": "error", "error_type": ("missed_threat",)},
    "fork_in": {"kind": "error", "error_type": ("fork",)},
    "trade": {"kind": "error", "error_type": ("bad_trade",)},
    "mate_in": {"kind": "error", "error_type": ("allowed_mate",)},
    "win": {"kind": "error", "error_type": ("missed_win",)},
    "mate": {"kind": "missed", "missed_motif": ("mate",), "error_type": ("missed_mate",), "mate": True},
    "fork": {"kind": "missed", "missed_motif": ("fork",)},
    "pin": {"kind": "missed", "missed_motif": ("pin", "skewer")},
    "discovered": {"kind": "missed", "missed_motif": ("discovered",)},
    "material": {"kind": "missed", "missed_motif": ("material",)},
}

_lock = threading.Lock()
_status: dict[str, Optional[str]] = {"preparing": None}


def theme_where(cols, theme: str):
    """SQL-Bedingung fuer ein Motiv - auf chess_tactic wie auf chess_moves
    (gleiche Spaltennamen error_type, missed_motif, mate_in)."""
    spec = THEMES.get(theme)
    if spec is None:
        return false()
    parts = []
    if spec.get("error_type"):
        parts.append(cols.error_type.in_(spec["error_type"]))
    if spec.get("missed_motif"):
        parts.append(cols.missed_motif.in_(spec["missed_motif"]))
    if spec.get("mate"):
        parts.append(cols.mate_in > 0)
    return or_(*parts)


def theme_of(error_type: Optional[str], missed_motif: Optional[str], mate_in: Optional[int] = None) -> list[str]:
    """Alle Motive, zu denen ein Fehler gehoert (fuer Kandidaten ohne SQL)."""
    out = []
    for name, spec in THEMES.items():
        if (error_type and error_type in spec.get("error_type", ())) \
                or (missed_motif and missed_motif in spec.get("missed_motif", ())) \
                or (spec.get("mate") and mate_in and mate_in > 0):
            out.append(name)
    return out


def overview(db: DbEngine, scope: Optional[TacticSettings], today: date) -> dict:
    """Pro Motiv: wie viele Aufgaben bereit sind, wie viele davon heute
    faellig oder neu, und wie oft der Fehler in den letzten 4 Wochen vorkam.
    Vorschlag = das Motiv mit den meisten Fehlern zuletzt."""
    t, m, g = TACTICS.c, MOVES.c, GAMES.c
    since = datetime.combine(today - timedelta(days=RECENT_DAYS), datetime.min.time())
    with db.connect() as conn:
        tac = conn.execute(select(t.error_type, t.missed_motif, t.mate_in, t.box, t.due)
                           .where(t.status == "ready", scope_where(t.platform, t.time_class, scope))).all()
        recent = conn.execute(
            select(m.error_type, m.missed_motif, m.mate_in)
            .select_from(MOVES.join(GAMES, g.id == m.game_id))
            .where(g.played_at >= since, m.category.in_(SERIOUS),
                   scope_where(g.platform, g.time_class, scope, allow_any=False))).all()
    ready: Counter = Counter()
    open_: Counter = Counter()
    learned: Counter = Counter()
    for r in tac:
        for th in theme_of(r.error_type, r.missed_motif, r.mate_in):
            ready[th] += 1
            if (r.box or 0) >= 6:
                learned[th] += 1
            elif r.due is None or r.due <= today:
                open_[th] += 1
    errors: Counter = Counter()
    for r in recent:
        for th in theme_of(r.error_type, r.missed_motif, r.mate_in):
            errors[th] += 1
    themes = [{"theme": th, "kind": spec["kind"], "ready": ready.get(th, 0), "open": open_.get(th, 0),
               "learned": learned.get(th, 0), "recent": errors.get(th, 0)} for th, spec in THEMES.items()]
    suggest = max((x for x in themes if x["ready"] or x["recent"]),
                  key=lambda x: (x["recent"], x["open"], x["ready"]), default=None)
    return {"themes": themes, "suggest": suggest["theme"] if suggest else None, "days": RECENT_DAYS,
            "preparing": _status["preparing"]}


# ---------------------------------------------------------------------------
# Vorbereitung im Hintergrund
# ---------------------------------------------------------------------------
def _candidates(db: DbEngine, settings: TacticSettings, theme: str, now: datetime) -> list[dict]:
    cands = coach.week_candidates(db, now - timedelta(days=PREPARE_DAYS), now + timedelta(days=1), settings)
    plats, classes = settings.platforms, settings.time_classes
    out = [c for c in cands if theme in theme_of(c["error_type"], c["missed_motif"], c["mate_in"])
           and (not plats or c["platform"] in plats) and (not classes or c["time_class"] in classes)]
    with db.connect() as conn:
        keys = [c["key"] for c in out]
        known = {r[0] for r in conn.execute(select(TACTICS.c.key).where(TACTICS.c.key.in_(keys)))} if keys else set()
    out = [c for c in out if c["key"] not in known]
    out.sort(key=lambda c: -c["priority"])
    return out[:PREPARE_MAX]


def _prepare(db: DbEngine, eng: Engine, settings: TacticSettings, theme: str, cands: list[dict]) -> None:
    try:
        coach.prepare_week(db, eng, settings, cands)
    except Exception:  # noqa: BLE001 - Hintergrund: nur protokollieren
        log.exception("Motiv-Drill %s: Vorbereitung fehlgeschlagen", theme)
    finally:
        _status["preparing"] = None


def ensure(db: DbEngine, eng: Engine, settings: TacticSettings, theme: str, background: bool = True,
           now: Optional[datetime] = None) -> bool:
    """Startet die Vorbereitung fehlender Aufgaben zu einem Motiv. Liefert,
    ob gerade vorbereitet wird."""
    if not eng.available:
        return False
    if _status["preparing"]:
        return _status["preparing"] == theme
    cands = _candidates(db, settings, theme, now or utc_now())
    if not cands:
        return False
    if not background:
        coach.prepare_week(db, eng, settings, cands)
        return False
    with _lock:
        if _status["preparing"]:
            return _status["preparing"] == theme
        _status["preparing"] = theme
    threading.Thread(target=_prepare, args=(db, eng, settings, theme, cands), name="knightmare-drill",
                     daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Die Serie
# ---------------------------------------------------------------------------
def drill_id(theme: str, day: date, rnd: int) -> str:
    return f"{theme}:{day.isoformat()}:{rnd}"


def parse_id(drill: str) -> Optional[tuple[str, date, int]]:
    try:
        theme, day, rnd = drill.split(":")
        return theme, date.fromisoformat(day), int(rnd)
    except ValueError:
        return None


def _rounds(conn, theme: str, day: date) -> list[str]:
    prefix = f"{theme}:{day.isoformat()}:"
    return sorted({r[0] for r in conn.execute(select(DRILL.c.drill).where(DRILL.c.drill.like(prefix + "%")))},
                  key=lambda d: int(d.rsplit(":", 1)[1]))


def _pick(conn, theme: str, scope: Optional[TacticSettings], today: date, avoid: set[str],
          rng: random.Random) -> list:
    t = TACTICS.c
    rows = conn.execute(select(TACTICS).where(t.status == "ready", theme_where(t, theme),
                                              scope_where(t.platform, t.time_class, scope))).all()
    rows = list(rows)
    rng.shuffle(rows)

    def order(r):
        learned = (r.box or 0) >= 6
        later = r.due is not None and r.due > today
        return (r.key in avoid, learned, later, -(r.priority or 0))

    rows.sort(key=order)
    seen: set[str] = set()
    out = []
    for r in rows:
        pk = _tactics.position_key(r.fen)
        if pk and pk in seen:
            continue
        seen.add(pk)
        out.append(r)
        if len(out) >= SIZE:
            break
    return out


def session(db: DbEngine, eng: Engine, settings: TacticSettings, theme: str, day: date, new_round: bool = False,
            rng: Optional[random.Random] = None, background: bool = True) -> dict:
    if theme not in THEMES:
        raise _tactics.MoveError("unknown_theme")
    rng = rng or random.Random()
    with db.begin() as conn:
        rounds = _rounds(conn, theme, day)
        current = rounds[-1] if rounds else None
        if current is None or new_round:
            used: set[str] = set()
            for d in rounds:
                used |= {r[0] for r in conn.execute(select(DRILL.c.key).where(DRILL.c.drill == d))}
            picked = _pick(conn, theme, settings, day, used, rng)
            if picked:
                current = drill_id(theme, day, len(rounds) + 1)
                for pos, r in enumerate(picked):
                    conn.execute(DRILL.insert().values(drill=current, key=r.key, pos=pos, updated_at=utc_now()))
    preparing = False
    if current is None or new_round or _count(db, current) < SIZE:
        preparing = ensure(db, eng, settings, theme, background=background)
    if current is None:
        return {"mode": "drill", "theme": theme, "drill": None, "round": 0, "items": [],
                "preparing": preparing, "engine": eng.available, "progress": _progress([])}
    with db.connect() as conn:
        tasks = conn.execute(select(DRILL).where(DRILL.c.drill == current).order_by(DRILL.c.pos)).all()
        keys = [r.key for r in tasks]
        rows = {r.key: r for r in conn.execute(select(TACTICS).where(TACTICS.c.key.in_(keys)))} if keys else {}
    items = []
    for task in tasks:
        r = rows.get(task.key)
        if r is None or r.status != "ready":
            continue
        items.append({"key": r.key, "pos": task.pos, "result": task.result, "refute_result": task.refute_result,
                      "exercise": coach.exercise_payload(db, eng, r), "explain": None})
    rnd = int(current.rsplit(":", 1)[1])
    return {"mode": "drill", "theme": theme, "drill": current, "round": rnd, "items": items,
            "preparing": preparing, "engine": eng.available, "progress": _progress(items)}


def _count(db: DbEngine, drill: str) -> int:
    with db.connect() as conn:
        return len(conn.execute(select(DRILL.c.key).where(DRILL.c.drill == drill)).all())


def _progress(items: list[dict]) -> dict:
    return {"exercises": sum(1 for i in items if i["result"]), "exercises_total": len(items),
            "solved": sum(1 for i in items if i["result"] == "solved"),
            "refute_good": sum(1 for i in items if i["refute_result"] == "good"),
            "refute_total": sum(1 for i in items if i["exercise"]["refute"] or i["refute_result"])}


def has(db: DbEngine, drill: str, key: str) -> bool:
    with db.connect() as conn:
        return conn.execute(select(DRILL.c.key).where(DRILL.c.drill == drill, DRILL.c.key == key)).first() is not None


def result(db: DbEngine, drill: str, key: str):
    with db.connect() as conn:
        return conn.execute(select(DRILL).where(DRILL.c.drill == drill, DRILL.c.key == key)).first()


def record(db: DbEngine, drill: str, key: str, solved: bool, today: date) -> bool:
    """Erster Versuch zaehlt - auch fuer die Wiederholung, ausser die Aufgabe
    wurde heute schon gezaehlt. Liefert, ob er gezaehlt wurde."""
    T = TACTICS
    with db.begin() as conn:
        row = conn.execute(select(DRILL).where(DRILL.c.drill == drill, DRILL.c.key == key)).first()
        if row is None or row.result:
            return False
        value = "solved" if solved else "failed"
        conn.execute(update(DRILL).where(and_(DRILL.c.drill == drill, DRILL.c.key == key))
                     .values(result=value, updated_at=utc_now()))
        t = conn.execute(select(T).where(T.c.key == key)).first()
        if t is not None and t.last_seen != today:
            box, due = _tactics.schedule(t.box or 0, solved, today)
            conn.execute(update(T).where(T.c.key == key).values(
                box=box, due=due, attempts=(t.attempts or 0) + 1, solved=(t.solved or 0) + (1 if solved else 0),
                last_seen=today, last_result=value, updated_at=utc_now()))
    return True


def record_refute(db: DbEngine, drill: str, key: str, outcome: str) -> bool:
    with db.begin() as conn:
        row = conn.execute(select(DRILL).where(DRILL.c.drill == drill, DRILL.c.key == key)).first()
        if row is None or row.refute_result:
            return False
        conn.execute(update(DRILL).where(and_(DRILL.c.drill == drill, DRILL.c.key == key))
                     .values(refute_result=outcome, updated_at=utc_now()))
    return True
