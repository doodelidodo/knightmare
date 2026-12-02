"""Seh-Training "Was haengt?" (seit 2.0).

Die meisten Fehler auf Vereinsniveau sind kein fehlendes Wissen, sondern ein
fehlender Blick: eine Figur steht angegriffen und ungedeckt da, und man sieht
es nicht - weder bei sich ("Drohung uebersehen") noch beim Gegner ("freies
Material liegen lassen"). Genau diesen Blick trainiert diese Uebung, in
Sekunden pro Stellung und ohne Engine:

    Eine Stellung aus deinen eigenen Partien, du bist am Zug.
    Tippe alle Figuren an, die haengen - deine und seine.

"Haengen" heisst hier: angegriffen, und entweder gar nicht gedeckt oder von
einer billigeren Figur angegriffen. Bauern und Koenige zaehlen nicht als
Ziel - ein Bauer, der haengt, ist selten das, was eine Partie kippt, und er
wuerde jede Stellung zum Suchbild machen. Gefesselte Angreifer zaehlen nur
entlang ihrer Fesselung, ein Koenig nur gegen Ungedecktes. Gedeckt ist
gedeckt, auch wenn der Deckende selbst gefesselt ist: das waere schon eine
Taktik, und hier geht es um den ersten Blick.

Gut ein Drittel der Stellungen ist "nichts haengt" - sonst lernt man nur,
irgendetwas anzutippen. Bevorzugt werden Stellungen, in denen du in der
Partie tatsaechlich danebengegriffen hast (Drohung uebersehen, Figur
eingestellt, freies Material verpasst).
"""

from __future__ import annotations

import io
import random
from datetime import date, datetime, timedelta
from typing import Optional

import chess
import chess.pgn
from sqlalchemy import select
from sqlalchemy.engine import Engine as DbEngine

from .models import ChessDrillRun, ChessGame, ChessMove, utc_now
from .tactics import TacticSettings, scope_where

GAMES = ChessGame.__table__
MOVES = ChessMove.__table__
RUNS = ChessDrillRun.__table__

VALUE = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 100}
TARGETS = (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN)
ROUND = 10
EMPTY_SHARE = 0.35
LOOKBACK_DAYS = 180
MIN_PLY = 12
# Fehler, vor denen die Stellung typischerweise etwas Haengendes zeigt.
SIGHT_ERRORS = ("missed_threat", "hanging_piece", "bad_trade", "fork")


def _can_take(board: chess.Board, attacker: int, target: int, defended: bool) -> bool:
    piece = board.piece_at(attacker)
    if piece is None:
        return False
    if piece.piece_type == chess.KING and defended:
        return False
    if board.is_pinned(piece.color, attacker) and target not in board.pin(piece.color, attacker):
        return False
    return True


def hanging(board: chess.Board, victim: chess.Color) -> dict[int, int]:
    """Figuren von victim (ohne Bauern und Koenig), die der Gegner mit Gewinn
    nehmen kann. Feld -> Feld des billigsten Angreifers."""
    out: dict[int, int] = {}
    for square in chess.SquareSet(board.occupied_co[victim]):
        piece = board.piece_at(square)
        if piece is None or piece.piece_type not in TARGETS:
            continue
        defended = bool(board.attackers(victim, square))
        attackers = [a for a in board.attackers(not victim, square) if _can_take(board, a, square, defended)]
        if not attackers:
            continue
        cheapest = min(attackers, key=lambda a: VALUE[board.piece_type_at(a)])
        if not defended or VALUE[board.piece_type_at(cheapest)] < VALUE[piece.piece_type]:
            out[square] = cheapest
    return out


def position(board: chess.Board, us: chess.Color) -> dict:
    """Loesung einer Stellung: was haengt bei dir, was beim Gegner."""
    mine = hanging(board, us)
    theirs = hanging(board, not us)
    return {
        "mine": [{"square": chess.square_name(s), "by": chess.square_name(a)} for s, a in sorted(mine.items())],
        "theirs": [{"square": chess.square_name(s), "by": chess.square_name(a)} for s, a in sorted(theirs.items())],
    }


def _positions(pgn: str, color: str, plies_of_interest: set[int]) -> list[dict]:
    """Alle Stellungen einer Partie, in denen du am Zug bist (ab dem 6. Zug,
    nicht im Schach), mit Loesung. interesting = vor einem deiner Fehler."""
    try:
        game = chess.pgn.read_game(io.StringIO(pgn or ""))
    except Exception:  # noqa: BLE001 - kaputtes PGN: dann eben keine Stellungen
        return []
    if game is None:
        return []
    us = chess.WHITE if color == "white" else chess.BLACK
    board = game.board()
    out = []
    last = None
    for ply, move in enumerate(game.mainline_moves(), start=1):
        # board = Stellung vor Halbzug ply
        if board.turn == us and ply >= MIN_PLY and not board.is_check():
            sol = position(board, us)
            out.append({"fen": board.fen(), "last": last.uci() if last else None, "ply": ply,
                        "interesting": ply in plies_of_interest, **sol})
        last = move
        board.push(move)
    return out


def build_round(db: DbEngine, scope: Optional[TacticSettings], n: int = ROUND,
                rng: Optional[random.Random] = None, now: Optional[datetime] = None) -> dict:
    """Eine Runde aus den eigenen Partien der letzten Monate."""
    rng = rng or random.Random()
    now = now or utc_now()
    g, m = GAMES.c, MOVES.c
    since = now - timedelta(days=LOOKBACK_DAYS)
    with db.connect() as conn:
        games = conn.execute(
            select(g.id, g.uuid, g.pgn, g.color, g.opponent, g.played_at, g.url)
            .where(g.played_at >= since, g.analyzed_at.is_not(None),
                   scope_where(g.platform, g.time_class, scope, allow_any=False))
        ).all()
        if not games:
            # Kein Treffer im Trainingsbereich: lieber alle Partien als gar keine Uebung.
            games = conn.execute(select(g.id, g.uuid, g.pgn, g.color, g.opponent, g.played_at, g.url)
                                 .where(g.analyzed_at.is_not(None)).order_by(g.played_at.desc()).limit(60)).all()
        ids = [r.id for r in games]
        errs: dict[int, set[int]] = {}
        if ids:
            for r in conn.execute(select(m.game_id, m.ply).where(
                    m.game_id.in_(ids), m.category.in_(("mistake", "blunder")),
                    (m.error_type.in_(SIGHT_ERRORS)) | (m.missed_motif == "material"))):
                errs.setdefault(r.game_id, set()).add(r.ply)
    games = list(games)
    rng.shuffle(games)
    # Zuerst Partien mit passenden Fehlern - von dort kommen die besten Stellungen.
    games.sort(key=lambda r: 0 if r.id in errs else 1)
    full: list[dict] = []
    interesting: list[dict] = []
    empty: list[dict] = []
    for r in games[:40]:
        meta = {"game_id": r.id, "opponent": r.opponent, "played_at": r.played_at.isoformat() if r.played_at else None,
                "url": r.url, "orientation": r.color}
        pos = _positions(r.pgn, r.color, errs.get(r.id, set()))
        hits = [p for p in pos if p["mine"] or p["theirs"]]
        nones = [p for p in pos if not p["mine"] and not p["theirs"]]
        # Pro Partie hoechstens zwei Stellungen, damit die Runde abwechslungsreich ist.
        rng.shuffle(hits)
        hits.sort(key=lambda p: 0 if p["interesting"] else 1)
        for p in hits[:2]:
            (interesting if p["interesting"] else full).append({**p, **meta})
        if nones:
            empty.append({**rng.choice(nones), **meta})
        if len(interesting) + len(full) >= n * 2 and len(empty) >= n:
            break
    want_empty = max(1, round(n * EMPTY_SHARE)) if empty else 0
    want_hits = n - want_empty
    rng.shuffle(full)
    hits_all = interesting + full
    picked = hits_all[:want_hits]
    picked += rng.sample(empty, min(len(empty), n - len(picked)))
    if len(picked) < n:
        picked += hits_all[want_hits:want_hits + n - len(picked)]
    rng.shuffle(picked)
    items = []
    for i, p in enumerate(picked):
        items.append({"id": i, "fen": p["fen"], "last": p["last"], "orientation": p["orientation"],
                      "mine": p["mine"], "theirs": p["theirs"], "from_mistake": p["interesting"],
                      "game": {"id": p["game_id"], "opponent": p["opponent"], "played_at": p["played_at"],
                               "url": p["url"], "move_number": (p["ply"] + 1) // 2}})
    return {"items": items, "size": len(items)}


def record(db: DbEngine, day: date, correct: int, total: int, seconds: float, kind: str = "vision") -> None:
    with db.begin() as conn:
        conn.execute(RUNS.insert().values(day=day, kind=kind, correct=max(0, correct), total=max(0, total),
                                          seconds=max(0.0, seconds), created_at=utc_now()))


def history(db: DbEngine, kind: str = "vision", limit: int = 20) -> dict:
    with db.connect() as conn:
        rows = conn.execute(select(RUNS).where(RUNS.c.kind == kind).order_by(RUNS.c.created_at.desc()).limit(limit)).all()
    runs = [{"day": r.day.isoformat(), "correct": r.correct, "total": r.total, "seconds": round(r.seconds, 1)}
            for r in reversed(rows)]
    best = max(runs, key=lambda r: (r["correct"] / r["total"] if r["total"] else 0, -r["seconds"]), default=None)
    return {"runs": runs, "best": best, "last": runs[-1] if runs else None}
