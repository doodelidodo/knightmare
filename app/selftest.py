"""Selbsttest ohne Netz und ohne Datenbank.

Auf dem Server aufrufen mit:

    docker compose exec chess-analyzer python -m app.selftest

Geprueft wird:
  1. Hilfsfunktionen (Bewertungskurve, Zeitkontrolle, Spielphasen).
  2. Die Abbildung eines Chess.com-API-Eintrags auf das Datenmodell.
  3. Die Einordnung der Fehlerarten an konstruierten Stellungen.
  4. Stockfish laesst sich starten und analysiert eine ganze Partie korrekt.
  5. Taktikaufgaben: Wiederholung, Tagesauswahl, Zugpruefung, Vorbereitung
     mit Stockfish (in einer eigenen SQLite-Datei, nicht der echten DB).

Rueckgabecode 0 = alles gut, 1 = mindestens ein Test fehlgeschlagen.
"""

from __future__ import annotations

import io
import sys
from typing import Optional

import chess
import chess.pgn

from .analysis import (
    CATEGORY_BLUNDER,
    CATEGORY_MISTAKE,
    CATEGORY_OK,
    ERROR_ALLOWED_MATE,
    ERROR_BAD_TRADE,
    ERROR_FORK,
    ERROR_HANGING_PIECE,
    ERROR_LABELS,
    ERROR_MISSED_MATE,
    ERROR_MISSED_THREAT,
    ERROR_MISSED_WIN,
    ERROR_POSITIONAL,
    MISSED_DISCOVERED,
    MISSED_FORK,
    MISSED_LABELS,
    MISSED_MATE,
    MISSED_MATERIAL,
    MISSED_PIN,
    MISSED_SKEWER,
    MISSED_TYPES,
    EngineAnalyzer,
    classify_error,
    categorize,
    classify_missed,
    mate_bucket,
    material_balance,
    parse_increment,
    phase_for,
    win_percent,
)
from .config import load_settings
from .lichess import QUERY_PARAMS
from .pipeline import (
    map_chesscom_game,
    map_lichess_game,
    opening_family_from_name,
    opening_name_from_url,
)

# Schulmatt: Schwarz spielt im 3. Zug Sf6?? und wird im 4. Zug matt gesetzt.
# Kurz genug fuer einen schnellen Test, aber mit einem eindeutigen Patzer.
SAMPLE_PGN = """[Event "Selbsttest"]
[Site "Chess.com"]
[Date "2026.01.01"]
[White "Gegner"]
[Black "Ich"]
[Result "1-0"]
[ECO "C23"]
[ECOUrl "https://www.chess.com/openings/Bishops-Opening-2...Nc6"]
[TimeControl "300+2"]
[Termination "Gegner won by checkmate"]

1. e4 {[%clk 0:05:00]} 1... e5 {[%clk 0:04:58]}
2. Bc4 {[%clk 0:04:55]} 2... Nc6 {[%clk 0:04:50]}
3. Qh5 {[%clk 0:04:52]} 3... Nf6 {[%clk 0:04:20]}
4. Qxf7# {[%clk 0:04:50]} 1-0
"""

SAMPLE_PAYLOAD = {
    "url": "https://www.chess.com/game/live/1234567890",
    "uuid": "selftest-0001",
    "pgn": SAMPLE_PGN,
    "time_control": "300+2",
    "end_time": 1767225600,
    "rated": True,
    "time_class": "rapid",
    "rules": "chess",
    "white": {"username": "Gegner", "rating": 1450, "result": "win"},
    "black": {"username": "Ich", "rating": 1430, "result": "checkmated"},
    "accuracies": {"white": 88.5, "black": 41.2},
}

LICHESS_PAYLOAD = {
    "id": "aBcD1234",
    "rated": True,
    "variant": "standard",
    "speed": "rapid",
    "perf": "rapid",
    "createdAt": 1767225000000,
    "lastMoveAt": 1767225600000,
    "status": "mate",
    "winner": "white",
    "players": {
        "white": {"user": {"name": "Gegner", "id": "gegner"}, "rating": 1500},
        "black": {"user": {"name": "aBetterDodo", "id": "abetterdodo"}, "rating": 1480,
                  "analysis": {"accuracy": 44.0}},
    },
    "opening": {"eco": "C23", "name": "Bishop's Opening: Boi Variation", "ply": 4},
    "clock": {"initial": 600, "increment": 5, "totalTime": 800},
    "pgn": SAMPLE_PGN,
}

PASS = "  OK  "
FAIL = " FEHL "


def _check(label: str, condition: bool, detail: str = "") -> bool:
    marker = PASS if condition else FAIL
    print(f"[{marker}] {label}{(' - ' + detail) if detail else ''}")
    return condition


# --------------------------------------------------------------------------
# 1) Hilfsfunktionen
# --------------------------------------------------------------------------
def test_helpers() -> bool:
    ok = True
    ok &= _check("Inkrement aus '300+2'", parse_increment("300+2") == 2.0)
    ok &= _check("Inkrement aus '600'", parse_increment("600") == 0.0)
    ok &= _check("Inkrement aus Daily '1/86400'", parse_increment("1/86400") == 0.0)
    ok &= _check("Gewinnkurve bei 0 cp", abs(win_percent(0) - 50.0) < 0.01)
    ok &= _check(
        "Gewinnkurve bei +300 cp", win_percent(300) > 70.0, f"{win_percent(300):.1f}%"
    )

    board = chess.Board()
    ok &= _check("Grundstellung ist Eroeffnung", phase_for(board, 0, 20) == "opening")
    endgame = chess.Board("8/5k2/8/8/8/8/5K2/7R w - - 0 1")
    ok &= _check("Turmendspiel ist Endspiel", phase_for(endgame, 60, 20) == "endgame")

    ok &= _check(
        "Materialbilanz Grundstellung ist ausgeglichen",
        material_balance(chess.Board(), chess.WHITE) == 0,
    )
    ok &= _check(
        "Materialbilanz: ein Bauer mehr",
        material_balance(chess.Board("4k3/8/8/8/8/8/4P3/4K3 w - - 0 1"), chess.WHITE) == 1,
    )

    # Einstufung: derselbe Zug, zwei Massstaebe. 100 Centipawn bei +800
    # sind nach Centipawn ein "Fehler", nach Gewinnwahrscheinlichkeit nichts -
    # genau der Unterschied, der den Resttopf Stellungsfehler aufgeblaeht hat.
    class _Scale:
        def __init__(self, scale: str) -> None:
            self.error_scale = scale
            self.inaccuracy_cp, self.mistake_cp, self.blunder_cp = 50, 100, 300
            self.inaccuracy_win, self.mistake_win, self.blunder_win = 10.0, 20.0, 30.0

    drop_at_equality = win_percent(0) - win_percent(-100)      # ~9.2 Punkte
    drop_when_winning = win_percent(800) - win_percent(700)   # ~1.4 Punkte
    ok &= _check(
        "100 cp bei Gleichstand: nach Centipawn ein Fehler",
        categorize(_Scale("centipawn"), 100, drop_at_equality) == CATEGORY_MISTAKE,
    )
    ok &= _check(
        "100 cp bei +800: nach Centipawn immer noch ein Fehler",
        categorize(_Scale("centipawn"), 100, drop_when_winning) == CATEGORY_MISTAKE,
    )
    ok &= _check(
        "100 cp bei +800: nach Gewinnwahrscheinlichkeit kein Fehler",
        categorize(_Scale("winprob"), 100, drop_when_winning) == CATEGORY_OK,
        f"{drop_when_winning:.1f} Punkte",
    )
    ok &= _check(
        "Patzer bleibt Patzer: 35 Punkte Verlust",
        categorize(_Scale("winprob"), 400, 35.0) == CATEGORY_BLUNDER,
    )
    ok &= _check(
        "verpasstes Matt bei +900 zaehlt trotzdem als Fehler",
        categorize(_Scale("winprob"), 100, 1.0, missed_mate=True) == CATEGORY_MISTAKE,
    )
    ok &= _check(
        "verpasstes Matt in 4 bei +900 zaehlt noch als Fehler",
        categorize(_Scale("winprob"), 100, 1.0, missed_mate=True, mate_in=4) == CATEGORY_MISTAKE,
    )
    ok &= _check(
        "verpasstes Matt in 5 bei +900 zaehlt nicht mehr - kein Trainingsthema",
        categorize(_Scale("winprob"), 100, 1.0, missed_mate=True, mate_in=5) == CATEGORY_OK,
    )
    ok &= _check(
        "nachgeprueft ohne Matt (-1) hebt nicht an",
        categorize(_Scale("winprob"), 100, 1.0, missed_mate=True, mate_in=-1) == CATEGORY_OK,
    )
    ok &= _check(
        "Mattgruppen 1..4, 5+ und unklar",
        [mate_bucket(n) for n in (1, 2, 3, 4, 5, 12, None, -1)]
        == ["1", "2", "3", "4", "5+", "5+", "?", "?"],
    )
    ok &= _check(
        "verpasstes Matt macht aus einem Patzer keinen Fehler",
        categorize(_Scale("winprob"), 900, 45.0, missed_mate=True) == CATEGORY_BLUNDER,
    )
    ok &= _check(
        "unter 50 cp erreicht nie 10 Punkte - nach Umstellung kommen keine neuen Fehler hinzu",
        win_percent(0) - win_percent(-49) < 10.0,
        f"{win_percent(0) - win_percent(-49):.1f} Punkte bei 49 cp am steilsten Punkt",
    )

    family = opening_family_from_name("Scandinavian Defense Mieses Kotroc Variation")
    ok &= _check("Eroeffnungsfamilie (Chess.com-Schreibweise)",
                 family == "Scandinavian Defense", str(family))
    lichess_family = opening_family_from_name("Sicilian Defense: Najdorf Variation")
    ok &= _check("Eroeffnungsfamilie (Lichess-Schreibweise mit Doppelpunkt)",
                 lichess_family == "Sicilian Defense", str(lichess_family))

    name = opening_name_from_url(
        "https://www.chess.com/openings/Sicilian-Defense-Najdorf-Variation-6.Be3"
    )
    ok &= _check(
        "Eroeffnungsname aus URL",
        name == "Sicilian Defense Najdorf Variation",
        str(name),
    )
    return bool(ok)


# --------------------------------------------------------------------------
# 2) Abbildung der Chess.com-Daten
# --------------------------------------------------------------------------
def test_mapping() -> bool:
    game = map_chesscom_game(SAMPLE_PAYLOAD, "ich")
    if not _check("Partie liess sich abbilden", game is not None):
        return False
    assert game is not None

    ok = True
    ok &= _check("eigene Farbe erkannt", game.color == "black", game.color)
    ok &= _check("Ergebnis erkannt", game.result == "loss", game.result)
    ok &= _check("Gegner erkannt", game.opponent == "Gegner", game.opponent)
    ok &= _check("eigene Wertung", game.my_rating == 1430, str(game.my_rating))
    ok &= _check("Zeitkategorie", game.time_class == "rapid", game.time_class)
    ok &= _check("ECO-Code aus PGN", game.eco == "C23", str(game.eco))
    ok &= _check(
        "eigene Genauigkeit", game.accuracy_self == 41.2, str(game.accuracy_self)
    )
    ok &= _check("Plattform vermerkt", game.platform == "chesscom", game.platform)
    ok &= _check(
        "Schluessel traegt Plattform-Praefix",
        game.uuid.startswith("chesscom:"),
        game.uuid,
    )
    ok &= _check(
        "Partie eines anderen Spielers wird ignoriert",
        map_chesscom_game(SAMPLE_PAYLOAD, "jemand-anderes") is None,
    )
    return bool(ok)


def test_lichess_mapping() -> bool:
    # Diese drei Parameter entscheiden, ob ueberhaupt etwas Analysierbares
    # ankommt. "moves=false" liefert ein PGN aus reinen Kopfzeilen - die
    # Partien landen dann alle als "enthaelt keine Zuege" im Fehlertopf.
    ok = True
    ok &= _check("Lichess liefert die Zuege mit",
                 QUERY_PARAMS.get("moves") == "true",
                 str(QUERY_PARAMS.get("moves")))
    ok &= _check("PGN kommt im JSON",
                 QUERY_PARAMS.get("pgnInJson") == "true",
                 str(QUERY_PARAMS.get("pgnInJson")))
    ok &= _check("Uhrzeiten kommen mit",
                 QUERY_PARAMS.get("clocks") == "true",
                 str(QUERY_PARAMS.get("clocks")))

    game = map_lichess_game(LICHESS_PAYLOAD, "aBetterDodo")
    if not _check("Lichess-Partie liess sich abbilden", game is not None):
        return False
    assert game is not None

    ok &= _check("Plattform vermerkt", game.platform == "lichess", game.platform)
    ok &= _check("Schluessel mit Praefix", game.uuid == "lichess:aBcD1234", game.uuid)
    ok &= _check("eigene Farbe erkannt", game.color == "black", game.color)
    ok &= _check("Ergebnis aus dem Sieger abgeleitet", game.result == "loss", game.result)
    ok &= _check("Gegner erkannt", game.opponent == "Gegner", game.opponent)
    ok &= _check("eigene Wertung", game.my_rating == 1480, str(game.my_rating))
    ok &= _check("Zeitkategorie", game.time_class == "rapid", game.time_class)
    ok &= _check("Zeitkontrolle aus der Uhr", game.time_control == "600+5",
                 game.time_control)
    ok &= _check("ECO direkt uebernommen", game.eco == "C23", str(game.eco))
    ok &= _check("Eroeffnungsfamilie abgeleitet",
                 game.opening_family == "Bishop's Opening",
                 str(game.opening_family))
    ok &= _check("Genauigkeit aus der Lichess-Analyse",
                 game.accuracy_self == 44.0, str(game.accuracy_self))
    ok &= _check("Link zeigt die eigene Farbe",
                 game.url == "https://lichess.org/aBcD1234/black", game.url)
    ok &= _check("Zeitstempel in Millisekunden umgerechnet",
                 game.played_at.year == 2026, str(game.played_at))

    # Gross-/Kleinschreibung darf keine Rolle spielen.
    ok &= _check("Benutzername unabhaengig von Schreibweise",
                 map_lichess_game(LICHESS_PAYLOAD, "abetterdodo") is not None)
    ok &= _check("fremde Partie wird ignoriert",
                 map_lichess_game(LICHESS_PAYLOAD, "jemand-anderes") is None)

    variant = dict(LICHESS_PAYLOAD, variant="chess960")
    ok &= _check("Variante wird uebersprungen",
                 map_lichess_game(variant, "aBetterDodo") is None)

    aborted = dict(LICHESS_PAYLOAD, status="aborted")
    ok &= _check("abgebrochene Partie wird uebersprungen",
                 map_lichess_game(aborted, "aBetterDodo") is None)

    draw = dict(LICHESS_PAYLOAD)
    draw.pop("winner")
    drawn = map_lichess_game(draw, "aBetterDodo")
    ok &= _check("fehlender Sieger bedeutet Remis",
                 drawn is not None and drawn.result == "draw",
                 drawn.result if drawn else "-")
    return bool(ok)


# --------------------------------------------------------------------------
# 3) Fehlerarten
# --------------------------------------------------------------------------
def _classify_case(
    fen: str,
    move_uci: str,
    reply_uci: Optional[str],
    cp_before: int,
    cp_after: int,
    mate_now: bool = False,
    mate_before: bool = False,
    mate_for_us_before: bool = False,
    mate_for_us_now: bool = False,
) -> str:
    """Baut eine Stellung auf, spielt Zug und Gegenzug, und ordnet den Fehler ein."""
    board_before = chess.Board(fen)
    move = chess.Move.from_uci(move_uci)
    if move not in board_before.legal_moves:
        raise ValueError(f"Zug {move_uci} ist in dieser Stellung nicht legal: {fen}")

    board_after = board_before.copy(stack=False)
    board_after.push(move)

    reply: Optional[chess.Move] = None
    if reply_uci:
        reply = chess.Move.from_uci(reply_uci)
        if reply not in board_after.legal_moves:
            raise ValueError(f"Gegenzug {reply_uci} ist nach {move_uci} nicht legal")

    return classify_error(
        board_before=board_before,
        move=move,
        board_after=board_after,
        reply=reply,
        cp_before=cp_before,
        cp_after=cp_after,
        mate_against_now=mate_now,
        mate_against_before=mate_before,
        mate_for_us_before=mate_for_us_before,
        mate_for_us_now=mate_for_us_now,
    )


def test_classification() -> bool:
    cases = [
        (
            "Figur eingestellt: Laeufer zieht auf ein vom Bauern gedecktes Feld",
            # Weiss: La3, Kd1. Schwarz: Bauer c5, Ke8. Weiss zieht Lb4?? cxb4
            ("4k3/8/8/2p5/8/B7/8/3K4 w - - 0 1", "a3b4", "c5b4", 200, -100),
            ERROR_HANGING_PIECE,
        ),
        (
            "Drohung uebersehen: Turm zieht weg, der Laeufer stand schon haengen",
            ("4k3/8/8/2p5/1B6/8/7R/3K4 w - - 0 1", "h2h3", "c5b4", 600, 300),
            ERROR_MISSED_THREAT,
        ),
        (
            "Gabel kassiert: Koenigszug erlaubt Springergabel auf Koenig und Turm",
            # Weiss: Ke1, Tf1. Schwarz: Sg4, Ke8. Nach Kd1?? folgt Se3+ (Gabel).
            ("4k3/8/8/8/6n1/8/8/4KR2 w - - 0 1", "e1d1", "g4e3", 100, -200),
            ERROR_FORK,
        ),
        (
            "Schlechter Abtausch: Laeufer schlaegt gedeckten Bauern",
            # Weiss: Lb4, Kd1. Schwarz: Bauern b6+c5, Ke8. Lxc5?? bxc5
            ("4k3/8/1p6/2p5/1B6/8/8/3K4 w - - 0 1", "b4c5", "b6c5", 150, -150),
            ERROR_BAD_TRADE,
        ),
        (
            "Gewinn verpasst: klarer Vorteil verspielt, ohne Material zu verlieren",
            (chess.STARTING_FEN, "e2e4", "e7e5", 400, 10),
            ERROR_MISSED_WIN,
        ),
        (
            "Stellungsfehler: kein Material weg, Stellung nur schlechter",
            (chess.STARTING_FEN, "e2e4", "e7e5", 30, -80),
            ERROR_POSITIONAL,
        ),
        (
            "Matt zugelassen schlaegt alles andere",
            ("4k3/8/8/2p5/8/B7/8/3K4 w - - 0 1", "a3b4", "c5b4", 200, -1000, True, False),
            ERROR_ALLOWED_MATE,
        ),
        (
            # Weiss: Ta1, Kg1. Schwarz: Kg8 ohne Luft. Ta8 waere matt, Ta7 nicht.
            "Matt verpasst, Stellung bleibt trotzdem gewonnen",
            ("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "a1a7", "g8h8",
             1000, 400, False, False, True, False),
            ERROR_MISSED_MATE,
        ),
        (
            # Der wichtige Fall: kein Gegenzug, weil die Partie zu Ende ist -
            # patt gesetzt statt matt gesetzt. Fiel frueher in den Resttopf,
            # weil die Einordnung bei fehlendem Gegenzug sofort ausstieg.
            "Matt verpasst, auch ohne Gegenzug (patt statt matt)",
            ("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "a1a7", None,
             1000, 0, False, False, True, False),
            ERROR_MISSED_MATE,
        ),
        (
            "weiter bestehendes Matt ist kein verpasstes",
            ("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "a1a7", "g8h8",
             1000, 1000, False, False, True, True),
            ERROR_POSITIONAL,
        ),
    ]

    ok = True
    for label, arguments, expected in cases:
        try:
            result = _classify_case(*arguments)
        except Exception as exc:  # noqa: BLE001
            ok &= _check(label, False, f"Stellung ungueltig: {exc}")
            continue
        ok &= _check(
            label,
            result == expected,
            f"erwartet {ERROR_LABELS[expected]}, bekommen {ERROR_LABELS.get(result, result)}",
        )

    # Gegenprobe: ohne Widerlegung der Engine bleibt es beim Stellungsfehler.
    quiet = _classify_case(
        "4k3/8/8/8/8/8/8/3QK3 w - - 0 1", "d1d4", None, 50, -60
    )
    ok &= _check(
        "Ohne Gegenzug wird nichts hineininterpretiert",
        quiet == ERROR_POSITIONAL,
        quiet,
    )
    return bool(ok)


# --------------------------------------------------------------------------
# 5) Verpasste Taktik
#
# Jede Stellung ist von Hand gebaut und enthaelt genau ein Motiv. Die beiden
# letzten Faelle sind die wichtigeren: sie pruefen, dass NICHTS gemeldet wird,
# wo nichts ist. Eine Erkennung, die grosszuegig ist, fuellt die Liste mit
# Rauschen - und dann trainiert man das Falsche.
# --------------------------------------------------------------------------
def _missed_case(fen: str, move_uci: str, mate_for_us: bool = False) -> Optional[str]:
    board = chess.Board(fen)
    move = chess.Move.from_uci(move_uci)
    if move not in board.legal_moves:
        raise ValueError(f"Zug {move_uci} ist in dieser Stellung nicht legal: {fen}")
    return classify_missed(board, move, mate_for_us)


def test_missed() -> bool:
    ok = True

    # Matt: Turm auf die Grundreihe, der Koenig hat keine Luft.
    ok &= _check(
        "Matt erkannt (Grundreihe)",
        _missed_case("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "a1a8") == MISSED_MATE,
        str(_missed_case("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "a1a8")),
    )

    # Gabel: Sc7+ trifft Koenig und Turm zugleich.
    ok &= _check(
        "Gabel erkannt (Koenig und Turm)",
        _missed_case("r3k3/8/8/1N6/8/8/8/4K3 w - - 0 1", "b5c7") == MISSED_FORK,
        str(_missed_case("r3k3/8/8/1N6/8/8/8/4K3 w - - 0 1", "b5c7")),
    )

    # Fesselung: Turm auf e1, der Springer auf e7 kann nicht weg.
    ok &= _check(
        "Fesselung erkannt (Springer an den Koenig)",
        _missed_case("4k3/4n3/8/8/8/8/8/R5K1 w - - 0 1", "a1e1") == MISSED_PIN,
        str(_missed_case("4k3/4n3/8/8/8/8/8/R5K1 w - - 0 1", "a1e1")),
    )

    # Spiess: Ta8+ zwingt den Koenig weg, dahinter faellt der Turm.
    ok &= _check(
        "Spiess erkannt (Koenig vorn, Turm dahinter)",
        _missed_case("4k2r/8/8/8/8/8/8/R5K1 w - - 0 1", "a1a8") == MISSED_SKEWER,
        str(_missed_case("4k2r/8/8/8/8/8/8/R5K1 w - - 0 1", "a1a8")),
    )

    # Abzug: der Springer raeumt die Diagonale b2-g7, der Laeufer trifft die Dame.
    ok &= _check(
        "Abzugsangriff erkannt (Springer raeumt die Diagonale)",
        _missed_case("6k1/6q1/8/8/3N4/8/1B6/7K w - - 0 1", "d4b5") == MISSED_DISCOVERED,
        str(_missed_case("6k1/6q1/8/8/3N4/8/1B6/7K w - - 0 1", "d4b5")),
    )

    # Freies Material: der Turm auf d5 ist von nichts gedeckt.
    ok &= _check(
        "Ungedecktes Material erkannt",
        _missed_case("4k3/8/8/3r4/8/8/8/3RK3 w - - 0 1", "d1d5") == MISSED_MATERIAL,
        str(_missed_case("4k3/8/8/3r4/8/8/8/3RK3 w - - 0 1", "d1d5")),
    )

    # Gegenprobe 1: derselbe Schlagzug, aber der Turm ist gedeckt. Gleicher
    # Wert, gedeckt - das ist ein Abtausch und kein verpasstes Motiv.
    ok &= _check(
        "gedeckter Gleichwert ist kein Motiv",
        _missed_case("3rk3/8/8/3r4/8/8/3R4/4K3 w - - 0 1", "d2d5") is None,
        str(_missed_case("3rk3/8/8/3r4/8/8/3R4/4K3 w - - 0 1", "d2d5")),
    )

    # Gegenprobe 2: ein stiller Bauernzug, der gar nichts anstellt.
    ok &= _check(
        "stiller Zug ist kein Motiv",
        _missed_case("4k3/8/8/8/8/8/4P3/4K3 w - - 0 1", "e2e3") is None,
        str(_missed_case("4k3/8/8/8/8/8/4P3/4K3 w - - 0 1", "e2e3")),
    )

    # Klassiker aus der Eroeffnung: Laeufer fesselt den Springer an die Dame.
    ok &= _check(
        "Fesselung an die Dame erkannt",
        _missed_case("3qk3/8/5n2/8/8/8/8/2B1K3 w - - 0 1", "c1g5") == MISSED_PIN,
        str(_missed_case("3qk3/8/5n2/8/8/8/8/2B1K3 w - - 0 1", "c1g5")),
    )

    # Gegenprobe 3: ein Bauer vor einem Turm ist keine Fesselung, die man
    # ueben muesste. Mit der frueheren, grosszuegigeren Schranke war sie eine -
    # und trug damit fast jeder neunte zufaellige Zug dieses Etikett.
    ok &= _check(
        "Bauer vor Turm ist keine Fesselung",
        _missed_case("4k3/8/4r3/3p4/8/1B6/8/7K w - - 0 1", "b3c4") is None,
        str(_missed_case("4k3/8/4r3/3p4/8/1B6/8/7K w - - 0 1", "b3c4")),
    )

    # Ohne besten Zug darf nichts gemeldet werden.
    ok &= _check(
        "fehlender bester Zug liefert nichts",
        classify_missed(chess.Board(), None, False) is None,
    )

    # Jede Kategorie braucht eine Beschriftung, sonst steht in der Oberflaeche
    # der rohe Schluessel.
    ok &= _check(
        "alle Motive haben eine Beschriftung",
        all(name in MISSED_LABELS for name in MISSED_TYPES),
        ", ".join(sorted(set(MISSED_TYPES) - set(MISSED_LABELS))),
    )
    return bool(ok)


# --------------------------------------------------------------------------
# 6) Vollstaendige Analyse mit Stockfish
# --------------------------------------------------------------------------
def test_analysis() -> bool:
    settings = load_settings()
    print(
        f"\nEngine: {settings.engine_path} "
        f"(Rechenzeit {settings.engine_movetime}s pro Stellung)"
    )

    try:
        with EngineAnalyzer(settings) as analyzer:
            print(f"Engine gestartet: {analyzer.engine_id()}\n")
            report = analyzer.analyse_game(SAMPLE_PGN, chess.BLACK, "300+2")
            # Grundreihe: Ta8 matt. Und ein Matt in 2 ohne Matt in 1 - Kb6,
            # dann Th8 matt; Th8+ sofort laesst Ka7 entkommen.
            mate_one = analyzer.mate_distance(
                chess.Board("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1"), chess.WHITE)
            mate_two = analyzer.mate_distance(
                chess.Board("k7/8/2K5/8/8/8/8/7R w - - 0 1"), chess.WHITE)
            no_mate = analyzer.mate_distance(chess.Board(), chess.WHITE)
    except Exception as exc:  # noqa: BLE001
        _check("Stockfish gestartet", False, str(exc))
        return False

    ok = True
    ok &= _check("Mattlaenge: Matt in 1 erkannt", mate_one == 1, str(mate_one))
    ok &= _check("Mattlaenge: Matt in 2, nicht in 1", mate_two == 2, str(mate_two))
    ok &= _check("Mattlaenge: Grundstellung hat keins", no_mate is None, str(no_mate))
    ok &= _check("Zuege gefunden", report.move_count == 7, str(report.move_count))
    ok &= _check(
        "eigene Zuege bewertet", len(report.moves) == 3, f"{len(report.moves)} Zuege"
    )
    ok &= _check("Patzer erkannt", report.blunders >= 1, f"{report.blunders} Patzer")

    blunder = next(
        (move for move in report.moves if move.category == CATEGORY_BLUNDER), None
    )
    ok &= _check(
        "Patzer ist der Springerzug im 3. Zug",
        blunder is not None and blunder.san == "Nf6",
        blunder.san if blunder else "keiner",
    )
    if blunder is not None:
        ok &= _check(
            "besserer Zug wurde mitgeliefert",
            bool(blunder.best_move_san),
            str(blunder.best_move_san),
        )
        ok &= _check(
            "Fehlerart ist 'Matt zugelassen'",
            blunder.error_type == ERROR_ALLOWED_MATE,
            str(blunder.error_type),
        )
        ok &= _check(
            "Widerlegung wurde erkannt",
            blunder.refutation_san == "Qxf7#",
            str(blunder.refutation_san),
        )

    ok &= _check(
        "fehlerfreie Zuege bekommen keine Fehlerart",
        all(move.error_type is None for move in report.moves if move.category == "ok"),
    )

    with_clock = [move for move in report.moves if move.clock_seconds is not None]
    ok &= _check(
        "Restzeiten gelesen",
        len(with_clock) == 3,
        f"{len(with_clock)} von {len(report.moves)}",
    )

    nf6 = next((move for move in report.moves if move.san == "Nf6"), None)
    if nf6 is not None:
        # 4:50 -> 4:20 sind 30 Sekunden, plus 2 Sekunden Inkrement.
        ok &= _check(
            "Zugzeit berechnet",
            nf6.seconds_spent is not None and abs(nf6.seconds_spent - 32.0) < 0.6,
            f"{nf6.seconds_spent}s",
        )

    ok &= _check(
        "Durchschnittsverlust berechnet", report.acpl is not None, f"{report.acpl} cp"
    )

    print("\nAnalysierte eigene Zuege:")
    for move in report.moves:
        extra = ""
        if move.error_type:
            extra = f"  [{ERROR_LABELS.get(move.error_type, move.error_type)}]"
        print(
            f"  {move.move_number:>2}. {move.san:<6} "
            f"{move.phase:<11} Verlust {move.cp_loss:>5} cp  "
            f"({move.category}{', besser: ' + move.best_move_san if move.best_move_san else ''})"
            f"{extra}"
        )
    return bool(ok)


# --------------------------------------------------------------------------
# 7) Taktikaufgaben
# --------------------------------------------------------------------------
SCHOLAR_PGN = """[Event "Test"]
[White "ich"]
[Black "gegner"]
[Result "0-1"]

1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. d3 Nxh5 0-1
"""


def _temp_db():
    """Eigene SQLite-Datei - der Selbsttest fasst die echte Datenbank nicht an."""
    import tempfile

    from sqlmodel import SQLModel, create_engine

    from . import models  # noqa: F401 - Tabellen in die Metadata

    path = tempfile.mkdtemp()
    engine = create_engine(f"sqlite:///{path}/selftest.db", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return engine


def test_tactics() -> bool:
    from datetime import date, datetime, timedelta
    from types import SimpleNamespace

    import chess.engine
    from sqlalchemy import select, text

    from . import tactics as tx

    ok = True
    d = date(2026, 9, 28)
    ok &= _check("Leitner: neu + gelöst -> Stufe 2 in 3 Tagen", tx.schedule(0, True, d) == (2, d + timedelta(days=3)))
    ok &= _check("Leitner: Stufe 3 + gelöst -> 4 in 14 Tagen", tx.schedule(3, True, d) == (4, d + timedelta(days=14)))
    ok &= _check("Leitner: Stufe 5 + gelöst -> gelernt", tx.schedule(5, True, d) == (tx.LEARNED, None))
    ok &= _check("Leitner: falsch -> Stufe 1, morgen", tx.schedule(4, False, d) == (1, d + timedelta(days=1)))
    even = chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE)
    ok &= _check("Gewinnchance: 0 cp = 50 %", abs(tx.win_for(even, chess.WHITE) - 50) < 0.01)
    ok &= _check("Gewinnchance: gleiche Kurve wie die Analyse",
                 abs(tx.win_for(chess.engine.PovScore(chess.engine.Cp(150), chess.WHITE), chess.WHITE) - win_percent(150)) < 0.01)
    mate = chess.engine.PovScore(chess.engine.Mate(2), chess.WHITE)
    ok &= _check("Matt aus beiden Sichten", tx.win_for(mate, chess.BLACK) == 0.0 and tx.mate_for(mate, chess.WHITE) == 2)
    ok &= _check("Priorität: kurzes Matt vor Stellungsfehler",
                 tx.priority("blunder", 1, "mate", "missed_mate", None, d) > tx.priority("mistake", None, None, "positional", None, d))
    row = SimpleNamespace(url="https://lichess.org/abcd1234", platform="lichess", ply=31)
    ok &= _check("Lichess-Link zeigt die Stellung vor dem Zug", tx.game_link(row) == "https://lichess.org/abcd1234#30")
    ok &= _check("Stellungsschlüssel ohne Zugzähler",
                 tx.position_key("8/8/8/8/8/8/K7/k7 w - - 3 40") == tx.position_key("8/8/8/8/8/8/K7/k7 w - - 0 1"))

    # Zugpruefung ohne Engine: zwei Matts in 1 - beide zaehlen.
    no_engine = tx.Engine(None, 0.1)
    two = SimpleNamespace(fen="6k1/5ppp/8/8/8/8/5PPP/R2Q2K1 w - - 0 1", solution="a1a8")
    s = tx.TacticSettings()
    ok &= _check("Lösungszug gelöst", tx.check_move(no_engine, two, ["a1a8"], s)["result"] == "solved")
    ok &= _check("anderes Matt zählt auch", tx.check_move(no_engine, two, ["d1d8"], s)["result"] == "solved")
    ok &= _check("ohne Engine: anderer Zug falsch", tx.check_move(no_engine, two, ["h2h3"], s)["result"] == "wrong")
    for bad, code in ((["a1a9"], "unknown_move"), (["a1b3"], "illegal_move"), (["a1a8", "g8h7"], "expected_own_move")):
        try:
            tx.check_move(no_engine, two, bad, s)
            ok &= _check(f"{code} abgelehnt", False)
        except tx.MoveError as exc:
            ok &= _check(f"{code} abgelehnt", exc.code == code, exc.code)

    # Tagesauswahl: hoechstens zwei neue je Partie, Wiederholungen dabei,
    # festgeschrieben.
    T, D = tx.TACTICS, tx.DAYS
    eng = _temp_db()

    def fen_n(i: int) -> str:
        # Die Auswahl vergleicht nur den Stellungsschluessel - lauter
        # verschiedene genuegen, gueltig muessen sie hier nicht sein.
        return f"stellung-{i} w - - 0 1"

    base = {"status": "ready", "attempts": 0, "solved": 0}
    with eng.begin() as conn:
        n = 0
        for i in range(6):
            conn.execute(T.insert().values(key=f"g1#{i}", priority=10 - i, game_uuid="g1", box=0, fen=fen_n(n), **base)); n += 1
        for i in range(6):
            conn.execute(T.insert().values(key=f"g{i + 2}#1", priority=1, game_uuid=f"g{i + 2}", box=0, fen=fen_n(n), **base)); n += 1
        for i in range(3):
            conn.execute(T.insert().values(key=f"r{i}#1", priority=0, game_uuid=f"r{i}", box=2, fen=fen_n(n),
                                           due=d - timedelta(days=i), **{**base, "attempts": 1, "solved": 1})); n += 1
        conn.execute(T.insert().values(key="later#1", game_uuid="later", box=3, due=d + timedelta(days=2), fen=fen_n(n), **base)); n += 1
        conn.execute(T.insert().values(key="bad#1", status="unsuitable", game_uuid="bad", box=0, attempts=0, solved=0))
        keys = [r.key for r in tx.build_day(conn, d, tx.TacticSettings(per_day=10))]
        again = [r.key for r in tx.build_day(conn, d, tx.TacticSettings(per_day=10))]
    ok &= _check("zehn Aufgaben", len(keys) == 10, str(len(keys)))
    ok &= _check("höchstens zwei aus derselben Partie", sum(k.startswith("g1#") for k in keys) == 2)
    ok &= _check("fällige Wiederholungen dabei, spätere nicht",
                 {"r0#1", "r1#1", "r2#1"} <= set(keys) and "later#1" not in keys)
    ok &= _check("Wiederholung und neu abwechselnd, älteste zuerst",
                 keys[0].startswith("r2#") and not keys[1].startswith("r"))
    ok &= _check("unbrauchbare nie, Auswahl bleibt fest", "bad#1" not in keys and keys == again)
    with eng.begin() as conn:
        ok &= _check("erstes Ergebnis des Tages zählt", tx.record(conn, d, keys[0], False) is True)
        ok &= _check("zweites nicht", tx.record(conn, d, keys[0], True) is False)
        r0 = conn.execute(select(T).where(T.c.key == keys[0])).first()
        st = tx.stats(conn, d)
    ok &= _check("falsch -> zurück auf Stufe 1", r0.box == 1 and r0.due == d + timedelta(days=1) and r0.attempts == 2)
    # Neue bleiben "neu", bis sie beantwortet sind; r2 ist nach dem Fehlversuch erst morgen wieder faellig.
    ok &= _check("Statistik zählt Vorrat",
                 (st["new"], st["learning"], st["due"], st["unsuitable"]) == (12, 4, 2, 1), str(st))

    # Gleiche Stellung aus mehreren Partien: am selben Tag nur einmal.
    fen_a = "r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3"
    fen_b = "rnbqkbnr/pp1ppppp/8/2p5/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
    fen_c = "rnbqkb1r/pppppppp/5n2/8/3P4/8/PPP1PPPP/RNBQKBNR w KQkq - 1 2"
    eng2 = _temp_db()
    with eng2.begin() as conn:
        for i in range(4):
            conn.execute(T.insert().values(key=f"a{i}#5", priority=5, game_uuid=f"a{i}", box=0,
                                           fen=fen_a.replace(" 2 3", f" {i} {i + 3}"), **base))
        for i in range(2):
            conn.execute(T.insert().values(key=f"b{i}#5", priority=5, game_uuid=f"b{i}", box=1, due=d, fen=fen_b, **base))
        conn.execute(T.insert().values(key="bnew#5", priority=9, game_uuid="bnew", box=0, fen=fen_b, **base))
        conn.execute(T.insert().values(key="clearn#5", priority=0, game_uuid="clearn", box=3,
                                       due=d + timedelta(days=5), fen=fen_c, **base))
        conn.execute(T.insert().values(key="cnew#5", priority=9, game_uuid="cnew", box=0, fen=fen_c, **base))
        for i in range(5):
            conn.execute(T.insert().values(key=f"x{i}#5", priority=1, game_uuid=f"x{i}", box=0, fen=fen_n(i + 1), **base))
        keys = [r.key for r in tx.build_day(conn, d, tx.TacticSettings(per_day=10))]
    ok &= _check("gleiche Stellung aus vier Partien: nur einmal am Tag", sum(k.startswith("a") for k in keys) == 1, str(keys))
    ok &= _check("doppelte Wiederholung und Zwilling: nur einmal", sum(k.startswith("b") for k in keys) == 1)
    ok &= _check("Stellung schon in Wiederholung -> nicht nochmal neu", "cnew#5" not in keys)
    ok &= _check("Rest füllt auf", len(keys) == len(set(keys)) == 7, str(len(keys)))

    # Uebernahme aus dem frueheren Trainer (gleiche Spalten, gleicher Schluessel).
    eng3 = _temp_db()
    with eng3.begin() as conn:
        conn.execute(text("CREATE TABLE trainer_tactic (key VARCHAR(90) PRIMARY KEY, status VARCHAR(12), fen VARCHAR(100), "
                          "solution TEXT, box INTEGER, due DATE, attempts INTEGER, solved INTEGER, extra_col INTEGER)"))
        conn.execute(text("INSERT INTO trainer_tactic VALUES ('lichess:x#7', 'ready', :f, 'a1a8', 3, '2026-10-05', 4, 3, 1)"),
                     {"f": two.fen})
        conn.execute(text("CREATE TABLE trainer_tactic_day (day DATE, pos INTEGER, key VARCHAR(90), result VARCHAR(10), updated_at TIMESTAMP)"))
        conn.execute(text("INSERT INTO trainer_tactic_day VALUES ('2026-09-29', 0, 'lichess:x#7', 'solved', NULL)"))
    first = tx.import_legacy(eng3)
    second = tx.import_legacy(eng3)
    with eng3.connect() as conn:
        moved = conn.execute(select(T).where(T.c.key == "lichess:x#7")).first()
        days = conn.execute(select(D)).all()
    ok &= _check("Trainer-Aufgaben übernommen, samt Lernstand",
                 first == 1 and moved is not None and moved.box == 3 and moved.attempts == 4 and str(moved.due) == "2026-10-05")
    ok &= _check("Tagesauswahl übernommen, zweiter Start ändert nichts", len(days) == 1 and second == 0)
    ok &= _check("ohne Trainer-Tabellen passiert nichts", tx.import_legacy(eng) == 0)

    # Mit Stockfish: echte Vorbereitung. Schaefermatt verpasst -> Qxf7#.
    settings = load_settings()
    sf = tx.Engine(settings.engine_path, 0.2)
    if not sf.available:
        print("  (Stockfish nicht gefunden - Vorbereitung übersprungen)")
        return bool(ok)
    try:
        cand = {"key": "lichess:test0001#7", "ply": 7, "color": "white", "pgn": SCHOLAR_PGN, "category": "blunder",
                "mate_in": 1, "game_uuid": "lichess:test0001"}
        row = tx.prepare(sf, cand, tx.TacticSettings())
        ok &= _check("Aufgabe vorbereitet", row["status"] == "ready", row.get("reason") or "")
        ok &= _check("Lösung Qxf7#", row.get("solution") == "h5f7" and row.get("solution_san") == "4. Qxf7#",
                     str(row.get("solution_san")))
        ok &= _check("Partiezug und Gegnerzug davor", row.get("played_san") == "d3" and row.get("last_move") == "g8f6")
        ok &= _check("Partiezug kostet die Dame", (row.get("win_played") or 100) < 20, str(row.get("win_played")))
        same = tx.prepare(sf, {**cand, "pgn": SCHOLAR_PGN.replace("4. d3 Nxh5", "4. Qxf7#")}, tx.TacticSettings())
        ok &= _check("bester Zug gespielt -> keine Aufgabe", same["status"] == "unsuitable" and same["reason"] == "played_best",
                     str(same.get("reason")))
        # Ganzer Weg: Partie + Zug in der Datenbank -> Vorrat -> Tagesauswahl -> loesen.
        with eng.begin() as conn:
            conn.execute(T.delete())
            conn.execute(D.delete())
            game_id = conn.execute(tx.GAMES.insert().values(
                platform="lichess", uuid="lichess:test0001", url="https://lichess.org/test0001",
                played_at=datetime(2026, 9, 20, 18, 0), time_class="rapid", time_control="600+0", rated=True,
                color="white", result="loss", opponent="gegner", pgn=SCHOLAR_PGN, inaccuracies=0, mistakes=0,
                blunders=1, created_at=datetime(2026, 9, 20, 18, 0),
            )).inserted_primary_key[0]
            conn.execute(tx.MOVES.insert().values(
                game_id=game_id, ply=7, move_number=4, san="d3", phase="opening", cp_before=1000, cp_after=-900,
                cp_loss=1900, win_loss=90.0, category="blunder", error_type="missed_mate", missed_motif="mate",
                mate_in=1, best_move_san="Qxf7#", played_at=datetime(2026, 9, 20, 18, 0), time_class="rapid",
                color="white", platform="lichess",
            ))
        pool = tx.ensure_pool(eng, sf, tx.TacticSettings(), d, 5, 5)
        ok &= _check("Vorrat aus der Datenbank", pool["ready"] == 1 and pool["exhausted"], str(pool))
        with eng.begin() as conn:
            day = tx.build_day(conn, d, tx.TacticSettings())
            trow = conn.execute(select(T).where(T.c.key == "lichess:test0001#7")).first()
        ok &= _check("in der Tagesauswahl", [r.key for r in day] == ["lichess:test0001#7"])
        res = tx.check_move(sf, trow, ["h5f7"], tx.TacticSettings())
        ok &= _check("Qxf7# löst die Aufgabe", res["result"] == "solved")
        res = tx.check_move(sf, trow, ["d2d3"], tx.TacticSettings())
        # Welche Widerlegung kommt, haengt von Engine-Version und Rechenzeit ab:
        # Stockfish 16 (apt in der CI) nennt mal Nxh5, mal Bb4+ - beide gewinnen
        # die Dame. Geprueft wird darum nur, dass eine Widerlegung gezeigt wird.
        ok &= _check("Partiezug wird widerlegt", res["result"] == "wrong" and bool(res.get("punish_san")),
                     str(res.get("punish_san")))
    finally:
        sf.close()
    return bool(ok)


def test_focus() -> bool:
    """Fokus-Karte und Zusammenfuehrung der Eroeffnungsnamen - ohne Engine,
    mit gebauten Partien. Zahlen absichtlich so gewaehlt, dass jeder Punkt
    eindeutig ueber oder unter seiner Schwelle liegt."""
    from datetime import datetime, timedelta

    from . import focus as fx
    from .models import ChessGame, ChessMove
    from .stats import group_openings

    ok = True

    # --- Eroeffnungsnamen: Chess.com-URL-Schreibweise und Lichess zusammen
    def g(name: str, i: int = 0) -> ChessGame:
        return ChessGame(id=i, uuid=f"t:{name}:{i}", played_at=datetime(2026, 1, 1), opening_family=name)
    groups = group_openings([g("Caro-Kann Defense", 1), g("Caro Kann Defense", 2),
                             g("Bishops Opening", 3), g("Bishop's Opening", 4), g("Vienna Game", 5)])
    labels = sorted(label for label, _ in groups.values())
    ok &= _check("Caro-Kann aus beiden Schreibweisen eine Gruppe",
                 len(groups) == 3 and "Caro-Kann Defense" in labels, str(labels))
    ok &= _check("Anzeige nimmt die Schreibweise mit Apostroph", "Bishop's Opening" in labels, str(labels))

    # --- Fokus aus gebauten Partien
    start = datetime(2026, 1, 1)
    games: list[ChessGame] = []
    moves: dict[int, list[ChessMove]] = {}

    def add(i: int, result: str, plan: list[tuple[int, int, Optional[str], Optional[float]]],
            platform: str = "lichess", color: str = "white", opening: str = "Vienna Game") -> None:
        game = ChessGame(id=i, uuid=f"f:{i}", platform=platform, played_at=start + timedelta(hours=i),
                         color=color, result=result, opening_family=opening, analyzed_at=start)
        games.append(game)
        rows = []
        for n, (before, after, etype, clock) in enumerate(plan, start=1):
            loss = max(0.0, win_percent(before) - win_percent(after))
            rows.append(ChessMove(game_id=i, ply=2 * n - 1, move_number=n, san="e4", phase="middlegame",
                                  cp_before=before, cp_after=after, cp_loss=max(0, before - after),
                                  win_loss=round(loss, 2), category="blunder" if loss >= 30 else "ok",
                                  error_type=etype if loss >= 30 else None, clock_seconds=clock,
                                  played_at=game.played_at, platform=platform))
        moves[i] = rows

    # Abwechselnd ueber den Zeitraum verteilt, damit beide Haelften gleich aussehen:
    # 20 Siege, 10 Niederlagen aus Gewinnstellung (Figur eingestellt),
    # 10 Niederlagen aus Ausgleich (Drohung uebersehen), alle mit viel Zeit.
    i = 0
    for k in range(10):
        add(i, "win", [(30, 20, None, 300.0), (400, 600, None, 300.0)]); i += 1
        add(i, "win", [(30, 20, None, 300.0), (400, 600, None, 300.0)]); i += 1
        add(i, "loss", [(30, 400, None, 300.0), (400, -500, "hanging_piece", 300.0)]); i += 1
        add(i, "loss", [(30, 20, None, 300.0), (20, -500, "missed_threat", 300.0)]); i += 1

    result = fx.build(games, moves)
    keys = [item["key"] for item in result["items"]]
    by_key = {item["key"]: item for item in result["items"]}
    ok &= _check("genug Daten erkannt", result["enough"], f"{result['games']} Partien")
    ok &= _check("Gegnerzug uebersehen: alle 20 Kipp-Zuege",
                 by_key.get("threats", {}).get("count") == 20 and by_key["threats"]["share"] == 100.0,
                 str(by_key.get("threats", {}).get("share")))
    ok &= _check("Gewinnstellung: 10 von 20 Niederlagen",
                 by_key.get("conversion", {}).get("count") == 10 and by_key["conversion"]["share"] == 50.0,
                 str(by_key.get("conversion", {}).get("share")))
    ok &= _check("beide stabil ueber die Haelften",
                 all(by_key[k]["stable"] for k in ("threats", "conversion") if k in by_key))
    ok &= _check("Zeitdruck erscheint nicht, wenn er nicht ausschlaegt", "pressure" not in keys, str(keys))
    ok &= _check("Beispiele: hoechstens fuenf, neueste zuerst",
                 len(by_key["threats"]["examples"]) == 5
                 and by_key["threats"]["examples"][0]["played_at"] >= by_key["threats"]["examples"][-1]["played_at"])

    few = fx.build(games[:12], moves)
    ok &= _check("zu wenige Partien: keine Empfehlung", not few["enough"] and not few["items"])

    # Eroeffnung gegen den Schnitt DERSELBEN Plattform: Chess.com 30 Partien mit
    # 50 % bei Plattformschnitt 50 % ist unauffaellig, auch wenn der
    # Gesamtschnitt (mit schwacher Lichess-Bilanz) niedriger liegt.
    base_games: list[ChessGame] = []
    for k in range(30):
        base_games.append(ChessGame(id=1000 + k, uuid=f"c:{k}", platform="chesscom", color="black",
                                    played_at=start, result="win" if k % 2 else "loss",
                                    opening_family="Caro Kann Defense"))
    for k in range(30):
        base_games.append(ChessGame(id=2000 + k, uuid=f"l:{k}", platform="lichess", color="white",
                                    played_at=start, result="loss" if k % 3 else "win",
                                    opening_family="Queen's Pawn Game"))
    base = fx._platform_baselines(base_games)
    _, expected, z = fx._opening_z(base_games[:30], base)
    ok &= _check("Eroeffnung: Erwartung aus der eigenen Plattform", abs(expected - 0.5) < 1e-9 and abs(z) < 0.01,
                 f"Erwartung {expected:.2f}, z {z:.2f}")
    return bool(ok)


def test_duplicates() -> bool:
    """Doppelte Partien: alter Chess.com-Schluessel ohne Praefix neben dem
    neuen. Am 6.10. auf tando 74 Stueck - jede zaehlte in jeder Auswertung
    doppelt."""
    from datetime import date, datetime

    from sqlmodel import Session, select

    from .models import ChessGame, ChessMove, ChessTactic, ChessTacticDay
    from .pipeline import _is_known, merge_duplicate_games

    eng = _temp_db()
    ok = True
    url = "https://www.chess.com/game/daily/1032231630"
    with Session(eng) as s:
        old = ChessGame(platform="chesscom", uuid="3d7874b0", url=url, played_at=datetime(2026, 9, 20),
                        analyzed_at=datetime(2026, 9, 21), analysis_version=3)
        new = ChessGame(platform="chesscom", uuid="chesscom:3d7874b0", url=url, played_at=datetime(2026, 9, 20),
                        analyzed_at=datetime(2026, 9, 23), analysis_version=4)
        solo = ChessGame(platform="chesscom", uuid="aaaa1111", url="https://www.chess.com/game/live/1",
                         played_at=datetime(2026, 9, 1), analyzed_at=datetime(2026, 9, 2), analysis_version=4)
        s.add_all([old, new, solo]); s.commit()
        for g in (old, new):
            s.add(ChessMove(game_id=g.id, ply=7, played_at=g.played_at))
        # Lernstand haengt am alten Schluessel, eine leere Kopie am neuen.
        s.add(ChessTactic(key="3d7874b0#7", status="ready", game_uuid="3d7874b0", attempts=3, box=3))
        s.add(ChessTactic(key="chesscom:3d7874b0#7", status="ready", game_uuid="chesscom:3d7874b0"))
        s.add(ChessTactic(key="aaaa1111#9", status="ready", game_uuid="aaaa1111", attempts=1, box=2))
        s.add(ChessTacticDay(day=date(2026, 10, 1), pos=0, key="3d7874b0#7"))
        s.commit()
        new_id = new.id

        first = merge_duplicate_games(s)
        second = merge_duplicate_games(s)
        games = list(s.exec(select(ChessGame)).all())
        uuids = sorted(g.uuid for g in games)
        moves = list(s.exec(select(ChessMove)).all())
        tactics = {t.key: t for t in s.exec(select(ChessTactic)).all()}
        day = s.exec(select(ChessTacticDay)).first()
        ok &= _check("eine Kopie entfernt, ein alter Schluessel umbenannt",
                     first["removed"] == 1 and first["renamed"] == 1, str(first))
        ok &= _check("zweiter Lauf aendert nichts", not any(second.values()), str(second))
        ok &= _check("die weiter analysierte Kopie bleibt", [g.id for g in games if g.url == url] == [new_id])
        ok &= _check("alle Schluessel mit Praefix", uuids == ["chesscom:3d7874b0", "chesscom:aaaa1111"], str(uuids))
        ok &= _check("Zuege der entfernten Kopie weg", len(moves) == 1 and moves[0].game_id == new_id)
        ok &= _check("Lernstand bleibt erhalten (3 Versuche)",
                     tactics.get("chesscom:3d7874b0#7") is not None
                     and tactics["chesscom:3d7874b0#7"].attempts == 3 and "3d7874b0#7" not in tactics,
                     str(sorted(tactics)))
        ok &= _check("Aufgabe ohne Zwilling zieht mit um", "chesscom:aaaa1111#9" in tactics)
        ok &= _check("Tagesauswahl zeigt auf den neuen Schluessel", day is not None and day.key == "chesscom:3d7874b0#7",
                     str(day.key if day else None))
        ok &= _check("Import erkennt die Partie an der URL",
                     _is_known(s, "chesscom:anders", url) and not _is_known(s, "chesscom:anders", "https://x"))
    return bool(ok)


def test_board() -> bool:
    """Stellung zu einem Fehler fuer das kleine Brett: aus dem PGN nachgespielt,
    Pfeile als UCI. Partie: Schaefermatt-Falle, 4. d3?? statt 4. Qxf7#."""
    from datetime import datetime

    from sqlmodel import Session

    from .models import ChessGame, ChessMove
    from .stats import move_board

    eng = _temp_db()
    ok = True
    with Session(eng) as s:
        g = ChessGame(platform="lichess", uuid="lichess:brett", url="https://lichess.org/brett",
                      played_at=datetime(2026, 10, 6), color="white", pgn=SCHOLAR_PGN)
        s.add(g); s.commit()
        m = ChessMove(game_id=g.id, ply=7, move_number=4, san="d3", best_move_san="Qxf7#",
                      refutation_san="Nxh5", color="white", played_at=g.played_at)
        wrong = ChessMove(game_id=g.id, ply=7, move_number=4, san="Nc3", color="white", played_at=g.played_at)
        s.add_all([m, wrong]); s.commit()
        d = move_board(s, m.id)
        ok &= _check("Stellung vor dem Zug", d.get("fen", "").startswith("r1bqkb1r/pppp1ppp/2n2n2/4p2Q/2B1P3/"),
                     str(d.get("fen")))
        ok &= _check("Pfeile: dein Zug, bester Zug, Widerlegung",
                     (d["played"], d["best"], d["refutation"]) == ("d2d3", "h5f7", "f6h5"),
                     f"{d['played']} {d['best']} {d['refutation']}")
        ok &= _check("letzter Gegnerzug markiert", d["last"] == "g8f6", str(d["last"]))
        ok &= _check("aus eigener Sicht gedreht", d["orientation"] == "white")
        ok &= _check("Abweichung zum Gespeicherten wird erkannt", move_board(s, wrong.id)["consistent"] is False)
        ok &= _check("unbekannter Zug: nicht gefunden", move_board(s, 99999) == {"found": False})
    return bool(ok)


# --------------------------------------------------------------------------
# 11) Online-Fassung: viele Spieler, eine Datenbank pro Spieler
# --------------------------------------------------------------------------
ONLINE_PGN = """[Event "Club"]
[Date "2026.09.01"]
[White "Dodo"]
[Black "Gegner"]
[Result "0-1"]
[TimeControl "600+5"]
[WhiteElo "1400"]
[BlackElo "1450"]

1. e4 e5 2. Nf3 Nc6 3. Bc4 Bc5 4. d3 d6 0-1

[Event "Club"]
[Date "2026.09.03"]
[White "Gegner"]
[Black "dodo"]
[Result "1/2-1/2"]
[TimeControl "180"]

1. d4 d5 2. c4 e6 1/2-1/2

[Event "Club"]
[Date "2026.09.05"]
[White "Jemand"]
[Black "Anders"]
[Result "1-0"]

1. e4 e5 1-0

[Event "Club"]
[Date "2026.09.07"]
[White "Dodo"]
[Black "Gegner"]
[Result "*"]

1. e4 *
"""


def test_online() -> bool:
    """Ohne Engine und ohne Netz: PGN-Upload, Umschalten zwischen Spielern,
    nur lesender Zugriff, Weiterleitung auf die Startseite."""
    import os
    import tempfile
    from datetime import datetime

    from sqlmodel import Session

    from .models import ChessGame, utc_now
    from .pipeline import ingest_pgn, keep_newest, pgn_players, time_class_from_control

    ok = True
    ok &= _check("Partieart aus TimeControl",
                 [time_class_from_control(x) for x in ("600+5", "180", "60+1", "1800", "-", "1/259200", "15")]
                 == ["rapid", "blitz", "bullet", "classical", "unknown", "daily", "ultrabullet"])
    ok &= _check("Namen in der Datei, haeufigster zuerst", list(pgn_players(ONLINE_PGN))[:2] == ["Gegner", "Dodo"],
                 str(pgn_players(ONLINE_PGN)))

    eng = _temp_db()
    with Session(eng) as s:
        res = ingest_pgn(s, ONLINE_PGN, "DODO")
        again = ingest_pgn(s, ONLINE_PGN, "dodo")
        games = sorted(s.exec(select_games()).all(), key=lambda g: g.played_at)
        ok &= _check("zwei eigene Partien, fremde und unbeendete uebersprungen",
                     res["added"] == 2 and res["skipped"] == 2, str(res))
        ok &= _check("zweiter Upload legt nichts doppelt an", again["added"] == 0, str(again))
        ok &= _check("Farbe und Ergebnis aus Sicht des Namens",
                     [(g.color, g.result, g.time_class) for g in games]
                     == [("white", "loss", "rapid"), ("black", "draw", "blitz")],
                     str([(g.color, g.result, g.time_class) for g in games]))
        removed = keep_newest(s, 1)
        left = s.exec(select_games()).all()
        ok &= _check("nur die juengste Partie bleibt", removed == 1 and len(left) == 1
                     and left[0].played_at == datetime(2026, 9, 3, 12, 0), str(removed))

    # Der Dienst selbst - eigener Datenordner, ohne Hintergrundarbeiter.
    keep_env = {k: os.environ.get(k) for k in ("ONLINE_DATA_DIR", "ONLINE_WORKER", "ONLINE_PER_IP_HOUR")}
    os.environ.update(ONLINE_DATA_DIR=tempfile.mkdtemp(), ONLINE_WORKER="0", ONLINE_PER_IP_HOUR="4")
    try:
        from fastapi.testclient import TestClient

        from . import main as regular
        from . import online

        online.cfg = online.OnlineConfig.from_env()
        online.registry = online.Registry(online.cfg)
        online.worker = online.Worker(online.registry, load_settings())
        online.limiter = online.RateLimit(online.cfg.per_ip_hour)
        regular_exists = regular._account_exists
        regular._account_exists = lambda platform, name: name != "gibtsnicht"

        def player(slug: str, kind: str, name: str, count: int) -> None:
            online.registry.enqueue(slug, kind, name)
            with Session(online.registry.engine_for(slug)) as s:
                for i in range(count):
                    s.add(ChessGame(platform=kind, uuid=f"{kind}:{name}{i}", played_at=datetime(2026, 9, 1 + i),
                                    analyzed_at=datetime(2026, 9, 2), time_class="blitz"))
                s.commit()
            online.registry.update(slug, status="ready", games=count, analyzed=count,
                                   finished_at=utc_now())

        player("lichess/anna", "lichess", "Anna", 2)
        player("chesscom/bert", "chesscom", "Bert", 3)
        client = TestClient(online.app)
        a = client.get("/lichess/anna/api/status").json()
        b = client.get("/chesscom/bert/api/status").json()
        ok &= _check("jeder Spieler sieht nur seine Partien",
                     (a["games_total"], b["games_total"]) == (2, 3), f"{a['games_total']} / {b['games_total']}")
        ok &= _check("Einstellungen pro Spieler", a["online"] and a["lichess_username"] == "Anna"
                     and b["chesscom_username"] == "Bert" and a["run"] is None)
        ok &= _check("Seite unter dem Spieler-Praefix", client.get("/lichess/anna/").status_code == 200
                     and client.get("/lichess/anna/assets/logo.svg").status_code == 200)
        ok &= _check("API-Antworten nie aus dem Cache",
                     client.get("/lichess/anna/api/status").headers.get("cache-control") == "no-store")
        ok &= _check("nur lesen: Abholen gesperrt", client.post("/lichess/anna/api/sync").status_code == 403)
        ok &= _check("Training aus", client.get("/lichess/anna/api/tactics/today").json()["enabled"] is False)
        r = client.get("/lichess/niemand/", follow_redirects=False)
        ok &= _check("Unbekannter Spieler -> Startseite holt ihn",
                     r.status_code == 302 and r.headers["location"] == "/?p=lichess/niemand", r.headers.get("location", ""))
        ok &= _check("ohne Schraegstrich -> mit", client.get("/lichess/anna", follow_redirects=False).status_code == 308)
        ok &= _check("Startseite", client.get("/").status_code == 200 and client.get("/privacy").status_code == 200)

        ok &= _check("unbekannte Plattform abgelehnt",
                     client.post("/api/analyse", json={"platform": "x", "username": "anna"}).status_code == 400)
        ok &= _check("ungueltiger Name abgelehnt",
                     client.post("/api/analyse", json={"platform": "lichess", "username": "a b"}).status_code == 400)
        ok &= _check("frisch analysiert: sofort fertig, kein neuer Auftrag",
                     client.post("/api/analyse", json={"platform": "lichess", "username": "ANNA"}).json()["status"] == "ready")
        ok &= _check("Konto gibt es nicht -> 404",
                     client.post("/api/analyse", json={"platform": "lichess", "username": "gibtsnicht"}).status_code == 404)
        q = client.post("/api/analyse", json={"platform": "chesscom", "username": "Neu1"}).json()
        ok &= _check("neuer Spieler kommt in die Warteschlange",
                     q["status"] == "queued" and q["position"] == 1 and q["url"] == "/chesscom/neu1/", str(q))

        up = client.post("/api/upload", files={"file": ("g.pgn", ONLINE_PGN)})
        ok &= _check("Upload ohne Namen fragt nach", up.json().get("need_name") is True, up.text[:80])
        up = client.post("/api/upload", files={"file": ("g.pgn", ONLINE_PGN)}, data={"name": "Dodo"}).json()
        ok &= _check("Upload mit Namen: eigene, zufaellige Adresse",
                     up.get("status") == "queued" and up["url"].startswith("/pgn/") and len(up["url"]) > 20, str(up)[:120])
        bad = client.post("/api/upload", files={"file": ("g.pgn", ONLINE_PGN)}, data={"name": "Niemand"})
        ok &= _check("Name nicht in der Datei -> Fehler", bad.status_code == 400, bad.text[:80])
        limited = [client.post("/api/analyse", json={"platform": "lichess", "username": f"neu{i}"}).status_code
                   for i in range(3)]
        ok &= _check("Grenze pro Verbindung", 429 in limited, str(limited))

        st = client.get("/api/stats?days=7")
        t = st.json()["totals"]
        ok &= _check("Zaehler pro Tag: Startseite, Ergebnis, neue Spieler",
                     t["visit"] >= 1 and t["result"] >= 1 and t["new_chesscom"] == 1 and t["new_pgn"] == 1
                     and len(st.json()["days"]) == 7, str(t))
        ok &= _check("Zaehler fuers Dashboard abrufbar (CORS)",
                     st.headers.get("access-control-allow-origin") == "*")
        online.registry.update("lichess/anna", viewed_at=datetime(2020, 1, 1))
        removed = online.worker.cleanup()
        ok &= _check("lange nicht besucht -> geloescht", removed == 1 and online.registry.get("lichess/anna") is None
                     and not online.registry.db_path("lichess/anna").exists())
        regular._account_exists = regular_exists
    finally:
        for key, value in keep_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return bool(ok)


# --------------------------------------------------------------------------
# 12) Partiebericht und Repertoire
# --------------------------------------------------------------------------
def test_review_repertoire() -> bool:
    """Phasen-Noten einer Partie, wiederkehrende Eroeffnungsfehler,
    Zugumstellungen im Baum und der Drill gegen die Engine."""
    from datetime import datetime, timedelta

    from sqlmodel import Session

    from . import repertoire, review
    from .models import ChessGame, ChessMove

    ok = True
    acc0, acc10, acc30 = (review.move_accuracy(v) for v in (0, 10, 30))
    ok &= _check("Genauigkeit: 0 Verlust = 100, faellt mit dem Verlust",
                 acc0 == 100.0 and 60 < acc10 < 70 and 20 < acc30 < 30 and review.move_accuracy(80) >= 0,
                 f"{acc0:.1f} {acc10:.1f} {acc30:.1f}")
    ref = sorted(float(v) for v in range(80, 100))
    ok &= _check("Note relativ zu den eigenen Partien",
                 (review.grade_for(review.percentile(ref, 99.5)), review.grade_for(review.percentile(ref, 89.5)),
                  review.grade_for(review.percentile(ref, 80.0))) == ("strong", "average", "weak"))

    eng = _temp_db()
    base = datetime(2026, 9, 1)
    # Dreimal dieselbe Falle: 1.e4 e5 2.Nf3 Nc6 3.Bc4 Nd4 4.Nxe5? - einmal
    # korrekt 4.Nxd4. Dazu eine Partie ueber 1.Nf3 d5 2.d4 und eine ueber
    # 1.d4 d5 2.Nf3 - dieselbe Stellung.
    lines = ["e4 e5 Nf3 Nc6 Bc4 Nd4 Nxe5", "e4 e5 Nf3 Nc6 Bc4 Nd4 Nxe5", "e4 e5 Nf3 Nc6 Bc4 Nd4 Nxd4",
             "e4 e5 Nf3 Nc6 Bc4 Nd4 Nxe5", "Nf3 d5 d4 Nf6", "d4 d5 Nf3 Nf6"]
    with Session(eng) as s:
        for i, line in enumerate(lines):
            board = chess.Board()
            sans = line.split()
            for san in sans:
                board.push_san(san)
            pgn = str(chess.pgn.Game.from_board(board))
            g = ChessGame(platform="lichess", uuid=f"lichess:rep{i}", url=f"https://lichess.org/rep{i}",
                          played_at=base + timedelta(days=i), color="white", result="loss" if "Nxe5" in line else "win",
                          time_class="rapid", pgn=pgn, analyzed_at=base, acpl=10.0)
            s.add(g); s.commit()
            for ply in range(1, len(sans) + 1, 2):
                bad = sans[ply - 1] == "Nxe5"
                s.add(ChessMove(game_id=g.id, ply=ply, move_number=(ply + 1) // 2, san=sans[ply - 1],
                                phase="opening", cp_before=0, cp_after=-200 if bad else 0, cp_loss=200 if bad else 0,
                                win_loss=18.0 if bad else 0.0, category="mistake" if bad else "ok",
                                best_move_san="Nxd4" if bad else None, refutation_san="Qg5" if bad else None,
                                played_at=g.played_at, time_class="rapid", color="white", platform="lichess"))
            s.commit()

        leaks = repertoire.leaks(s, color="white")
        row = leaks["leaks"][0] if leaks["leaks"] else {}
        ok &= _check("wiederkehrender Fehler gefunden: 4.Nxe5 dreimal",
                     leaks["total"] == 1 and row.get("san") == "Nxe5" and row.get("times") == 3, str(row.get("san")))
        ok &= _check("besserer Zug als UCI fuers Brett", row.get("best_san") == "Nxd4" and row.get("best_uci") == "f3d4",
                     str(row.get("best_uci")))
        ok &= _check("saubere Alternative und Verlauf",
                     row.get("others") == [{"san": "Nxd4", "times": 1, "ok": True}] and len(row.get("history", [])) == 4
                     and row.get("since_last") == 0 and row.get("path_text") == "1.e4 e5 2.Nf3 Nc6 3.Bc4 Nd4")
        tree = repertoire.explore(s, color="white")
        ok &= _check("Baum: erste Zuege mit Partienzahl",
                     {m["san"]: m["games"] for m in tree["moves"]} == {"e4": 4, "Nf3": 1, "d4": 1})
        b = chess.Board(); [b.push_san(m) for m in "d4 d5 Nf3".split()]
        node = repertoire.explore(s, color="white", key=repertoire.position_key(b))
        ok &= _check("Zugumstellung: 1.Nf3 d5 2.d4 = 1.d4 d5 2.Nf3", node["games"] == 2, str(node["games"]))
        b = chess.Board(); [b.push_san(m) for m in "e4 e5 Nf3 Nc6 Bc4 Nd4".split()]
        node = repertoire.explore(s, color="white", key=repertoire.position_key(b))
        nxe5 = next((m for m in node["moves"] if m["san"] == "Nxe5"), {})
        ok &= _check("Baum: eigener Zug mit Fehlern und besserem Zug",
                     nxe5.get("errors") == 3 and nxe5.get("better") == "Nxd4" and nxe5.get("score") == 0.0)

        first = s.get(ChessGame, 1)
        rep = review.game_report(s, first.id)
        ok &= _check("Partiebericht: Eroeffnung bewertet, Fehler gelistet",
                     rep["phases"][0]["reached"] and rep["phases"][0]["mistakes"] == 1
                     and [e["san"] for e in rep["errors"]] == ["Nxe5"] and not rep["phases"][2]["reached"])
        ok &= _check("Partieliste mit Phasen", review.game_list(s, limit=2)["total"] == 6)

    from .config import load_settings
    from .tactics import Engine

    engine = Engine(load_settings().engine_path, 0.3)
    if not engine.available:
        print("[ SKIP ] Drill gegen Stockfish - keine Engine")
    else:
        try:
            b = chess.Board(); [b.push_san(m) for m in "e4 e5 Nf3 Nc6 Bc4 Nd4".split()]
            good = repertoire.check_drill(engine, b.fen(), "f3d4")
            bad = repertoire.check_drill(engine, b.fen(), "f3e5")
            ok &= _check("Drill: 4.Nxd4 gut, 4.Nxe5 schlecht",
                         good["result"] == "good" and bad["result"] == "bad", f"{good['result']} {bad['result']}")
        finally:
            engine.close()
    return bool(ok)


# --------------------------------------------------------------------------
# 13) Uebungen: Gewohnheiten, Gewinn verwerten, Was droht?, Woodpecker, Fortschritt
# --------------------------------------------------------------------------
def _add_game(s, uuid, sans, color, result, played_at, own_moves):
    """own_moves: {ply: dict(cp_before, cp_after, win_loss, category, ...)} fuer
    eigene Zuege; alle anderen eigenen Zuege werden als sauber eingetragen."""
    from .models import ChessGame, ChessMove

    board = chess.Board()
    for san in sans:
        board.push_san(san)
    g = ChessGame(platform="lichess", uuid=uuid, url=f"https://lichess.org/{uuid}", played_at=played_at,
                  color=color, result=result, time_class="rapid", pgn=str(chess.pgn.Game.from_board(board)),
                  analyzed_at=played_at, acpl=10.0)
    s.add(g); s.commit()
    first = 1 if color == "white" else 2
    for ply in range(first, len(sans) + 1, 2):
        extra = own_moves.get(ply, {})
        s.add(ChessMove(game_id=g.id, ply=ply, move_number=(ply + 1) // 2, san=sans[ply - 1],
                        phase=extra.pop("phase", "opening"), cp_before=extra.pop("cp_before", 0),
                        cp_after=extra.pop("cp_after", 0), cp_loss=0, win_loss=extra.pop("win_loss", 0.0),
                        category=extra.pop("category", "ok"), played_at=played_at, time_class="rapid",
                        color=color, platform="lichess", **extra))
    s.commit()
    return g


def test_practice() -> bool:
    from datetime import date, datetime, timedelta

    from sqlalchemy import select as sa_sel
    from sqlmodel import Session

    from . import practice, progress, tactics
    from .config import load_settings
    from .models import ChessTactic

    ok = True
    eng = _temp_db()
    base = datetime(2026, 8, 3)
    trap = "e4 e5 Nf3 Nc6 Bc4 Nd4 Nxe5".split()
    with Session(eng) as s:
        for i in range(3):
            _add_game(s, f"lichess:hab{i}", trap, "white", "loss", base + timedelta(days=i),
                      {7: {"cp_before": 0, "cp_after": -200, "win_loss": 18.0, "category": "mistake",
                           "best_move_san": "Nxd4", "refutation_san": "Qg5", "error_type": "positional"}})
        # Verlorene Partie aus Gewinnstellung: nach 2...Qg5?? haengt die Dame, gespielt wurde 3.e3.
        _add_game(s, "lichess:conv", "d4 e5 dxe5 Qg5 e3 Qxe5".split(), "white", "loss", base + timedelta(days=5),
                  {5: {"cp_before": 900, "cp_after": 0, "win_loss": 45.0, "category": "blunder",
                       "best_move_san": "Bxg5", "error_type": "missed_win"}})
        # Uebersehene Drohung: 3.Qh5 droht Qxf7#, gespielt wurde 3...Nf6??
        _add_game(s, "lichess:thr", "e4 e5 Bc4 Nc6 Qh5 Nf6 Qxf7#".split(), "black", "loss", base + timedelta(days=6),
                  {6: {"cp_before": 0, "cp_after": -1000, "win_loss": 50.0, "category": "blunder",
                       "best_move_san": "Qe7", "refutation_san": "Qxf7#", "error_type": "allowed_mate"}})
        # Fuer den Fortschritt: je fuenf Partien in zwei Monaten.
        for i in range(10):
            month = datetime(2026, 6, 10) if i < 5 else datetime(2026, 7, 10)
            _add_game(s, f"lichess:prog{i}", "d4 d5 c4 e6".split(), "white", "win" if i % 2 else "draw",
                      month + timedelta(days=i), {1: {"win_loss": 2.0 if i < 5 else 0.0}})

    added = tactics.sync_habits(eng)
    with eng.connect() as conn:
        habit = conn.execute(sa_sel(ChessTactic.__table__).where(ChessTactic.__table__.c.key.like("rep:%"))).first()
    ok &= _check("Gewohnheit landet im Aufgabenvorrat", added == 1 and habit is not None and habit.solution == "f3d4"
                 and chess.Board(habit.fen).fullmove_number == 4, f"{added}")
    ok &= _check("... und nur einmal", tactics.sync_habits(eng) == 0)
    sol = tactics.check_move(tactics.Engine(None, 0.1), habit, ["f3d4"], tactics.TacticSettings())
    ok &= _check("Gewohnheit loesen wie eine Aufgabe", sol["result"] == "solved")
    ok &= _check("Oberflaeche erkennt die Gewohnheit", tactics.puzzle_payload(habit)["habit"] is True)

    with eng.connect() as conn:
        conv = practice.convert_candidates(conn)
        thr = practice.threat_candidates(conn)
    ok &= _check("Gewinn verwerten: Kandidat aus der verlorenen Partie",
                 [(c["uuid"], c["ply"]) for c in conv] == [("lichess:conv", 5)], str(conv))
    ok &= _check("Was droht?: Kandidat aus der uebersehenen Drohung",
                 [(c["uuid"], c["ply"]) for c in thr] == [("lichess:thr", 6)], str(thr))

    with Session(eng) as s:
        prog = progress.progress(s, time_class="rapid")
    june = next((m for m in prog["months"] if m["month"] == "2026-06"), {})
    july = next((m for m in prog["months"] if m["month"] == "2026-07"), {})
    ok &= _check("Fortschritt: Monate mit Genauigkeit",
                 bool(june.get("enough")) and bool(july.get("enough")) and (july.get("accuracy") or 0) > (june.get("accuracy") or 0),
                 f"{june.get('accuracy')} {july.get('accuracy')}")
    aug = next((m for m in prog["months"] if m["month"] == "2026-08"), {})
    ok &= _check("Fortschritt: Gewohnheit wiederholt gezaehlt", aug.get("habit_repeated") == 3, str(aug.get("habit_repeated")))

    # Woodpecker: acht Aufgaben aus derselben Stellung reichen fuer einen Satz.
    with eng.begin() as conn:
        for i in range(8):
            tactics.upsert(conn, tactics.TACTICS, {
                "key": f"wp{i}", "status": "ready", "priority": float(i), "fen": habit.fen,
                "solution": "f3d4", "solution_san": "4. Nxd4", "played_uci": "f3e5", "played_san": "Nxe5",
                "box": 0, "attempts": 0, "solved": 0, "color": "white"}, ["key"])
    st = practice.woodpecker_start(eng, new_cycle=True)
    ok &= _check("Woodpecker: Satz mit Runde 1", st["active"] and st["round"] == 1 and len(st["items"]) == 9,
                 f"{st.get('round')} {len(st.get('items', []))}")
    first = st["items"][0]["key"]
    r1 = practice.woodpecker_record(eng, first, True, 12.5)
    r2 = practice.woodpecker_record(eng, first, False, 3.0)
    st = practice.woodpecker_state(eng)
    ok &= _check("Woodpecker: erster Ausgang zaehlt, Zeit summiert",
                 r1["counted"] and not r2["counted"] and st["items"][0]["result"] == "solved" and st["seconds"] == 15.5,
                 f"{st['seconds']}")
    st = practice.woodpecker_start(eng, new_cycle=False)
    ok &= _check("Woodpecker: naechste Runde mit demselben Satz",
                 st["round"] == 2 and [i["key"] for i in st["items"]][0] == first and all(not i["result"] for i in st["items"]))

    engine = tactics.Engine(load_settings().engine_path, 0.2)
    if not engine.available:
        print("[ SKIP ] Gewinn verwerten / Was droht? gegen Stockfish - keine Engine")
        return bool(ok)
    try:
        practice.ensure(eng, engine, "convert")
        practice.ensure(eng, engine, "threat")
        conv = practice.listing(eng, "convert")
        thr = practice.listing(eng, "threat")
        ok &= _check("Stellungen mit Stockfish vorbereitet", conv["total"] == 1 and thr["total"] == 1,
                     f"{conv['total']} {thr['total']}")
        if conv["items"]:
            key = conv["items"][0]["key"]
            res = practice.convert_move(eng, engine, key, ["c1g5"])
            ok &= _check("Verwerten: Dame nehmen, Engine antwortet, Vorteil bleibt",
                         res["status"] == "continue" and res["win"] >= 85 and bool(res["reply"]), str(res.get("status")))
            res = practice.convert_move(eng, engine, key, ["a2a3"])
            ok &= _check("Verwerten: Dame stehen lassen = verloren", res["status"] == "fail"
                         and res.get("better_san") == "Bxg5", f"{res['status']} {res.get('better_san')}")
            try:
                practice.convert_move(eng, engine, key, ["e1e8"])
                ok &= _check("Verwerten: unmoeglicher Zug abgelehnt", False)
            except tactics.MoveError:
                ok &= _check("Verwerten: unmoeglicher Zug abgelehnt", True)
        if thr["items"]:
            item = thr["items"][0]
            good = practice.threat_check(eng, engine, item["key"], "h5f7")
            bad = practice.threat_check(eng, engine, item["key"], "a2a3")
            ok &= _check("Was droht?: Qxf7# erkannt, a3 nicht", good["result"] == "good" and bad["result"] == "bad"
                         and "h5f7" in item["legal_them"], f"{good['result']} {bad['result']}")
            listed = practice.listing(eng, "threat")
            ok &= _check("Versuche werden gezaehlt", listed["items"][0]["attempts"] == 2 and listed["mastered"] == 1)
    finally:
        engine.close()
    return bool(ok)


# --------------------------------------------------------------------------
# 14) Lichess-Studien (ohne Netz: ein nachgebauter Client)
# --------------------------------------------------------------------------
class _FakeStudyClient:
    """Verhaelt sich wie LichessStudyClient: jede Studie fasst `capacity`
    Kapitel, danach "Too many chapters"."""

    def __init__(self, existing=None, capacity=64, reject=()):
        self.store = dict(existing or {})  # Name -> ID
        self.chapters = {}  # ID -> [(name, pgn, orientation)]
        self.capacity = capacity
        self.reject = set(reject)
        self.created = []

    def username(self):
        return "abetterdodo"

    def studies(self, _user):
        return dict(self.store)

    def create_study(self, name):
        study_id = f"S{len(self.store) + 1:07d}"
        self.store[name] = study_id
        self.created.append(name)
        return study_id

    def import_chapter(self, study_id, pgn, name, orientation):
        from .lichess_study import GameRejected, StudyFull

        if any(marker in pgn for marker in self.reject):
            raise GameRejected("Invalid PGN")
        items = self.chapters.setdefault(study_id, [])
        if len(items) >= self.capacity:
            raise StudyFull(study_id)
        items.append((name, pgn, orientation))
        return f"C{len(items):07d}"

    def close(self):
        pass


def test_lichess_study() -> bool:
    import dataclasses
    from datetime import datetime

    from sqlmodel import Session, select

    from .lichess_study import (
        annotated_pgn,
        chapter_name,
        export_games,
        month_key,
        move_comment,
        parse_month,
        pending_games,
        study_names,
    )
    from .models import ChessGame, ChessMove, ChessStudyChapter

    ok = True
    names = study_names("Partien {month}", "2026-10")
    ok &= _check("Studienname pro Monat", names[0] == "Partien 2026-10", names[0])
    ok &= _check("Ueberlauf heisst (2)", names[1] == "Partien 2026-10 (2)", names[1])
    ok &= _check("Name ohne {month} bekommt den Monat angehaengt",
                 study_names("Meine Partien", "2026-10")[0] == "Meine Partien 2026-10")
    ok &= _check("Monat nach Ortszeit (31.10. 23:30 UTC ist in Zuerich November)",
                 month_key(datetime(2026, 10, 31, 23, 30), "Europe/Zurich") == "2026-11")
    ok &= _check("Unbekannte Zeitzone faellt auf UTC zurueck",
                 month_key(datetime(2026, 10, 31, 23, 30), "Mars/Olympus") == "2026-10")
    ok &= _check("CHESS_STUDY_FROM wird gelesen", parse_month("2026-10") == datetime(2026, 10, 1))
    ok &= _check("Unlesbarer Monat ergibt None", parse_month("Oktober") is None)

    # Kommentar und Symbol am richtigen Zug, Uhrzeiten bleiben stehen
    blunder = ChessMove(game_id=1, ply=6, san="Nf6", category="blunder", error_type="allowed_mate",
                        best_move_san="Qe7", refutation_san="Qxf7#", played_at=datetime(2026, 1, 1))
    text = annotated_pgn(SAMPLE_PGN, [blunder], "de")
    game = chess.pgn.read_game(io.StringIO(text))
    nodes = list(game.mainline())
    sixth = nodes[5]
    ok &= _check("Patzer bekommt ?? am sechsten Halbzug", chess.pgn.NAG_BLUNDER in sixth.nags, str(sixth.nags))
    ok &= _check("Kommentar nennt Fehlerart, besseren Zug und Antwort",
                 "Matt zugelassen" in sixth.comment and "Besser Qe7" in sixth.comment
                 and "Antwort Qxf7#" in sixth.comment, sixth.comment)
    ok &= _check("Uhrzeit-Kommentar bleibt erhalten", "%clk" in sixth.comment)
    ok &= _check("Andere Zuege bleiben ohne Symbol", not any(n.nags for n in nodes[:5]))
    ok &= _check("Englischer Kommentar", "Blunder: Allowed mate" in move_comment(blunder, "en"))
    ok &= _check("Kaputtes PGN geht unveraendert durch", annotated_pgn("kein pgn", [blunder], "de") is not None)

    engine = _temp_db()
    settings = dataclasses.replace(
        load_settings(), study_token="test", study_name="Partien {month}", study_from="2026-10",
        study_lang="de", study_timezone="Europe/Zurich", online_mode=False,
    )
    with Session(engine) as s:
        def add(uuid, platform="chesscom", time_class="rapid", when=datetime(2026, 10, 5, 18, 0),
                analyzed=True, pgn=SAMPLE_PGN):
            g = ChessGame(platform=platform, uuid=uuid, played_at=when, time_class=time_class, color="black",
                          result="loss", opponent="Gegner", pgn=pgn,
                          analyzed_at=when if analyzed else None)
            s.add(g)
            s.commit()
            return g

        a = add("cc:1")
        add("cc:2", when=datetime(2026, 10, 6, 18, 0))
        add("cc:3", when=datetime(2026, 10, 7, 18, 0), pgn=SAMPLE_PGN.replace("Selbsttest", "KAPUTT"))
        add("cc:blitz", time_class="blitz")
        add("li:rapid", platform="lichess")
        add("cc:offen", analyzed=False)
        add("cc:sept", when=datetime(2026, 9, 30, 12, 0))
        s.add(ChessMove(game_id=a.id, ply=6, san="Nf6", category="blunder", error_type="allowed_mate",
                        best_move_san="Qe7", played_at=a.played_at))
        s.commit()

        pending = {g.uuid for g in pending_games(s, settings)}
        ok &= _check("Nur Chess.com, nur Rapid, nur analysiert, ab Oktober",
                     pending == {"cc:1", "cc:2", "cc:3"}, str(sorted(pending)))
        ok &= _check("Kapitelname mit Datum, Gegner und Ergebnis",
                     chapter_name(a, "de", "Europe/Zurich") == "05.10.2026 gegen Gegner · Niederlage",
                     chapter_name(a, "de", "Europe/Zurich"))

        fake = _FakeStudyClient(existing={"Partien 2026-10": "4wdGZUsz"}, capacity=1, reject=("KAPUTT",))
        result = export_games(s, settings, client=fake, pause_seconds=0)
        ok &= _check("Zwei Partien exportiert, eine abgelehnt",
                     result["exported"] == 2 and result["rejected"] == 1, str(result))
        ok &= _check("Bestehende Studie wird benutzt, volle laeuft in (2) ueber",
                     fake.created == ["Partien 2026-10 (2)"] and len(fake.chapters.get("4wdGZUsz", [])) == 1,
                     str(fake.created))
        first_pgn = fake.chapters["4wdGZUsz"][0][1]
        ok &= _check("Exportierte Partie traegt Knightmares Kommentar", "Matt zugelassen" in first_pgn)
        ok &= _check("Brett aus eigener Sicht", fake.chapters["4wdGZUsz"][0][2] == "black")
        rows = s.exec(select(ChessStudyChapter)).all()
        ok &= _check("Drei Zeilen gemerkt (zwei Kapitel, eine Ablehnung)",
                     len(rows) == 3 and sum(1 for r in rows if r.error) == 1, str(len(rows)))
        again = export_games(s, settings, client=fake, pause_seconds=0)
        ok &= _check("Zweiter Lauf schickt nichts doppelt", again["exported"] == 0 and again["rejected"] == 0,
                     str(again))

        # Ohne CHESS_STUDY_FROM: ab dem Monat der ersten exportierten Partie
        loose = dataclasses.replace(settings, study_from="")
        late = add("cc:4", when=datetime(2026, 10, 20, 9, 0))
        ok &= _check("Ohne Startmonat zaehlt der Monat des ersten Exports",
                     {g.uuid for g in pending_games(s, loose)} == {late.uuid})

        off = dataclasses.replace(settings, study_token="")
        ok &= _check("Ohne Token passiert nichts", export_games(s, off, client=fake) is None)
        online = dataclasses.replace(settings, online_mode=True)
        ok &= _check("In der Online-Fassung aus", export_games(s, online, client=fake) is None)
    return ok


# --------------------------------------------------------------------------
# 15) Trainingsbereich (CHESS_TRAINING_PLATFORMS / _TIME_CLASSES)
# --------------------------------------------------------------------------
def test_training_scope() -> bool:
    import dataclasses
    from datetime import date, datetime, timedelta

    from sqlmodel import Session

    from . import practice
    from . import tactics as tx
    from .models import ChessGame, ChessMove

    ok = True
    d = date(2026, 10, 28)
    scope = tx.TacticSettings(per_day=10, platforms=("chesscom",), time_classes=("rapid",))
    ok &= _check("Ohne Einstellung ist nichts eingeschraenkt", not tx.TacticSettings().scoped)
    ok &= _check("Aus der Umgebung gelesen",
                 tx.settings_from(dataclasses.replace(load_settings(), training_platforms=("chesscom",),
                                                      training_time_classes=("rapid",))).platforms == ("chesscom",))
    ok &= _check("Gewohnheiten: genau eine Plattform und Partieart wird gefiltert und markiert",
                 tx.habit_scope(scope) == ("chesscom", "rapid", "chesscom", "rapid"))
    ok &= _check("Gewohnheiten: mehrere Partiearten gelten ueberall",
                 tx.habit_scope(dataclasses.replace(scope, time_classes=("rapid", "blitz")))
                 == (None, None, tx.ANY_SCOPE, tx.ANY_SCOPE))

    T = tx.TACTICS
    eng = _temp_db()
    base = {"status": "ready", "attempts": 0, "solved": 0, "box": 0}
    rows = [("cc-rapid", "chesscom", "rapid"), ("cc-blitz", "chesscom", "blitz"),
            ("li-rapid", "lichess", "rapid"), ("habit-alt", None, None), ("habit-any", tx.ANY_SCOPE, tx.ANY_SCOPE)]
    with eng.begin() as conn:
        for i, (key, platform, time_class) in enumerate(rows):
            conn.execute(T.insert().values(key=f"{key}#1", game_uuid=key, priority=5, fen=f"s{i} w - - 0 1",
                                           platform=platform, time_class=time_class, **base))
        conn.execute(T.insert().values(key="li-due#1", game_uuid="li-due", priority=5, fen="due w - - 0 1",
                                       platform="lichess", time_class="rapid",
                                       **{**base, "box": 2, "due": d - timedelta(days=1)}))
        picked = {r.key for r in tx.build_day(conn, d, scope)}
        st = tx.stats(conn, d, scope)
    ok &= _check("Tagesauswahl nur Chess.com-Rapid (plus markierte Gewohnheiten)",
                 picked == {"cc-rapid#1", "habit-any#1"}, str(sorted(picked)))
    ok &= _check("Faellige Lichess-Wiederholung bleibt draussen", st["due"] == 0 and st["new"] == 2, str(st))

    with Session(eng) as s:
        when = datetime(2026, 10, 20, 18, 0)
        games = {}
        for uuid, platform, time_class in (("g-cc", "chesscom", "rapid"), ("g-li", "lichess", "rapid"),
                                           ("g-bl", "chesscom", "blitz")):
            g = ChessGame(platform=platform, uuid=uuid, played_at=when, time_class=time_class, color="white",
                          result="loss", pgn=SAMPLE_PGN, analyzed_at=when)
            s.add(g)
            s.commit()
            games[uuid] = g.id
            s.add(ChessMove(game_id=g.id, ply=5, san="Qh5", category="blunder", error_type="missed_threat",
                            best_move_san="Nf3", refutation_san="Nf6", cp_before=0, cp_after=-400,
                            win_loss=40.0, played_at=when))
            s.commit()
    with eng.connect() as conn:
        cands = {c["game_id"] for c in tx.find_candidates(conn, scope, d, 50)}
        threats = {c["uuid"] for c in practice.threat_candidates(conn, scope)}
        unscoped = {c["uuid"] for c in practice.threat_candidates(conn)}
    ok &= _check("Neue Aufgaben nur aus Chess.com-Rapid", cands == {games["g-cc"]}, str(cands))
    ok &= _check("Was droht? nur aus Chess.com-Rapid", threats == {"g-cc"}, str(threats))
    ok &= _check("Ohne Einschraenkung alle drei", len(unscoped) == 3, str(unscoped))
    wood = practice.woodpecker_state(eng, scope)
    ok &= _check("Woodpecker zaehlt nur den Bereich", wood["available"] == 2, str(wood["available"]))
    return ok


# --------------------------------------------------------------------------
# 16) Jeder Fehler in der Eroeffnung
# --------------------------------------------------------------------------
def test_opening_mistakes() -> bool:
    from datetime import datetime, timedelta

    from sqlmodel import Session

    from . import repertoire

    ok = True
    eng = _temp_db()
    base = datetime(2026, 10, 1)
    trap = "e4 e5 Nf3 Nc6 Bc4 Nd4 Nxe5".split()
    caro = "e4 c6 d4 d5 e5 Bf5 Nf3 e6 Be2 Nd7".split()
    with Session(eng) as s:
        games = []
        for i in range(2):
            games.append(_add_game(s, f"lichess:om{i}", trap, "white", "loss", base + timedelta(days=i),
                                   {7: {"category": "mistake", "win_loss": 18.0, "best_move_san": "Nxd4",
                                        "refutation_san": "Qg5", "error_type": "positional"}}))
        games.append(_add_game(s, "lichess:caro", caro, "black", "loss", base + timedelta(days=3),
                               {6: {"category": "blunder", "win_loss": 35.0, "best_move_san": "Bg4",
                                    "error_type": "hanging_piece"},
                                8: {"category": "inaccuracy", "win_loss": 6.0, "best_move_san": "c5"}}))
        games.append(_add_game(s, "lichess:clean", caro, "black", "win", base + timedelta(days=4), {}))
        games.append(_add_game(s, "lichess:mid", trap, "white", "draw", base + timedelta(days=5),
                               {7: {"category": "blunder", "win_loss": 40.0, "phase": "middlegame"}}))
        for g, name in zip(games, ["Italian Game", "Italian Game", "Caro-Kann Defense", "Caro-Kann Defense",
                                   "Italian Game"]):
            g.opening_family = name
            s.add(g)
        s.commit()
        d = repertoire.opening_mistakes(s)
        withi = repertoire.opening_mistakes(s, include_inaccuracies=True)
        black = repertoire.opening_mistakes(s, color="black")
    ok &= _check("Drei Fehler in der Eroeffnung (Mittelspiel und Ungenauigkeit nicht)",
                 d["errors"] == 3 and d["blunders"] == 1, str((d["errors"], d["blunders"])))
    ok &= _check("Mit Ungenauigkeiten einer mehr", withi["errors"] == 4)
    ok &= _check("Partien gezaehlt: 5 analysiert, 3 mit Fehler",
                 d["games"] == 5 and d["games_with_error"] == 3, str((d["games"], d["games_with_error"])))
    first = {(o["opening"], o["color"]): o for o in d["openings"]}
    caro_row = first.get(("Caro-Kann Defense", "black"))
    ok &= _check("Pro Eroeffnung und Farbe: Caro-Kann mit Schwarz, 2 Partien, 1 Fehler",
                 caro_row is not None and caro_row["games"] == 2 and caro_row["errors"] == 1
                 and caro_row["top_type"] == "hanging_piece", str(caro_row))
    ok &= _check("Teuerste Eroeffnung zuerst", d["openings"][0]["opening"] == "Italian Game", str(d["openings"][0]))
    habit = [i for i in d["items"] if i["san"] == "Nxe5"]
    ok &= _check("Zweimal derselbe Zug ist als Gewohnheit markiert",
                 len(habit) == 2 and all(i["leak_id"] and i["repeated"] >= 2 for i in habit))
    bf5 = next((i for i in d["items"] if i["san"] == "Bf5"), None)
    ok &= _check("Stellung, Weg und besserer Zug stimmen",
                 bf5 is not None and bf5["move_number"] == 3 and bf5["path_text"] == "1.e4 c6 2.d4 d5 3.e5"
                 and bf5["best_uci"] == "c8g4" and bf5["last_move"] == "e4e5" and not bf5["leak_id"], str(bf5))
    ok &= _check("Neueste zuerst", d["items"][0]["san"] == "Bf5")
    ok &= _check("Farbfilter", black["errors"] == 1 and black["items"][0]["color"] == "black")
    return ok


# --------------------------------------------------------------------------
# 17) Mein Weg: Checkliste, Prozess-Zahlen, Wochenbrief
# --------------------------------------------------------------------------
def test_journey() -> bool:
    import dataclasses
    import json as _json
    from datetime import date, datetime

    import httpx
    from sqlmodel import Session

    from . import journey as jy
    from .models import ChessGame, ChessMove

    ok = True
    ok &= _check("Fehlerart -> Checkliste",
                 [jy.checklist_point(t) for t in ("missed_threat", "missed_win", "hanging_piece", "fork",
                                                  "positional")] == ["threat", "chance", "safe", "reply", None])
    ok &= _check("Stellungsfehler mit verpasster Taktik gehoert zu 'Was kann ich?'",
                 jy.checklist_point("positional", "fork") == "chance")
    run = [ChessMove(ply=p, category=c, played_at=datetime(2026, 1, 1)) for p, c in
           [(1, "ok"), (3, "inaccuracy"), (5, "ok"), (7, "blunder"), (9, "ok"), (11, "ok")]]
    ok &= _check("Saubere Serie: Ungenauigkeit unterbricht nicht, Patzer schon", jy.longest_clean_run(run) == 3)
    ok &= _check("Woche beginnt am Montag", jy.week_start(date(2026, 11, 1)) == date(2026, 10, 26))

    settings = dataclasses.replace(load_settings(), study_timezone="Europe/Zurich", study_lang="de",
                                   ntfy_url="http://ntfy:80", ntfy_topic="schach", ntfy_token="tk",
                                   brief_hour=18, online_mode=False)
    tz = jy._zone("Europe/Zurich")
    ok &= _check("Brief faellig Sonntag ab 18 Uhr", jy.brief_due(settings, datetime(2026, 11, 1, 18, 5, tzinfo=tz), None) == "2026-10-26")
    ok &= _check("Sonntag frueher nicht", jy.brief_due(settings, datetime(2026, 11, 1, 17, 0, tzinfo=tz), None) is None)
    ok &= _check("Montagmorgen wird nachgeholt", jy.brief_due(settings, datetime(2026, 11, 2, 9, 0, tzinfo=tz), None) == "2026-10-26")
    ok &= _check("... aber nur einmal", jy.brief_due(settings, datetime(2026, 11, 2, 9, 0, tzinfo=tz), "2026-10-26") is None)
    ok &= _check("Mittwoch nichts", jy.brief_due(settings, datetime(2026, 10, 28, 20, 0, tzinfo=tz), None) is None)

    eng = _temp_db()
    with Session(eng) as s:
        def game(uuid, when, result, cats):
            g = ChessGame(platform="chesscom", uuid=uuid, played_at=when, time_class="rapid", color="white",
                          result=result, opponent="Gegner-" + uuid, pgn="", analyzed_at=when)
            s.add(g); s.commit()
            for i, (cat, et) in enumerate(cats):
                s.add(ChessMove(game_id=g.id, ply=2 * i + 1, move_number=i + 1, san=f"Z{i}", category=cat,
                                error_type=et, win_loss=35.0 if cat == "blunder" else (18.0 if cat == "mistake" else 1.0),
                                played_at=when, color="white", time_class="rapid", platform="chesscom"))
            s.commit()
        # Vorwoche (19.-25.10.): 2 Partien, keine ohne Patzer
        game("p1", datetime(2026, 10, 20, 18), "loss", [("ok", None)] * 3 + [("blunder", "hanging_piece")])
        game("p2", datetime(2026, 10, 22, 18), "loss", [("blunder", "missed_threat"), ("ok", None)])
        # Diese Woche (ab 26.10.): 3 Partien, 2 ohne Patzer, 1 ganz sauber
        game("c1", datetime(2026, 10, 26, 18), "win", [("ok", None)] * 20)
        game("c2", datetime(2026, 10, 27, 18), "draw", [("ok", None)] * 5 + [("mistake", "missed_threat")] + [("ok", None)] * 4)
        game("c3", datetime(2026, 10, 28, 18), "loss", [("ok", None)] * 2 + [("blunder", "fork"), ("mistake", "positional")])
        d = jy.journey(s, settings, today=date(2026, 10, 29))
        cur, prev = d["current"], d["previous"]
        ok &= _check("Diese Woche: 3 Partien, 2 ohne Patzer, 1 sauber",
                     (cur["games"], cur["blunder_free"], cur["clean"]) == (3, 2, 1), str(cur))
        ok &= _check("Vorwoche: 2 Partien, 0 ohne Patzer", (prev["games"], prev["blunder_free"]) == (2, 0))
        ok &= _check("Checkliste: Was will er? 1x, Seine Antwort 1x, Stellungsfehler zaehlt nicht",
                     cur["points"] == {"threat": 1, "chance": 0, "safe": 0, "reply": 1} and cur["preventable"] == 2,
                     str(cur["points"]))
        ok &= _check("Laengste Serie 20", cur["longest_run"] == 20)
        ok &= _check("Ziel: eine mehr als letzte Woche, mindestens 2", d["goal"] == {"target": 2, "done": 2})
        ok &= _check("Fokus aus vier Wochen: Was will er?", d["focus"] == "threat", str(d["focus"]))
        keys = [h["key"] for h in d["highlights"]]
        ok &= _check("Positive Punkte: ohne Patzer (+2), sauber, Serie, weniger vermeidbar",
                     keys == ["blunder_free", "clean", "run", "fewer"] and d["highlights"][0]["more"] == 2, str(d["highlights"]))
        ok &= _check("Lehrreich = teuerster Fehler (Gabel), gut = saubere Partie",
                     d["lesson"]["opponent"] == "Gegner-c3" and d["best"]["opponent"] == "Gegner-c1")
        ok &= _check("Acht Wochen Verlauf", len(d["weeks"]) == 8 and d["weeks"][-1]["blunder_free_pct"] == 67)
        ok &= _check("Beispiele pro Frage", set(d["examples"]) == {"threat", "safe", "reply"}, str(set(d["examples"])))
        title, body = jy.brief_text(d, "de")
        ok &= _check("Brieftitel", title == "Schachwoche: 3 Partien, 2 ohne Patzer", title)
        ok &= _check("Brief nennt Checkliste und Video-Partien",
                     "Was will er?" in body and "gegen Gegner-c3" in body and "gegen Gegner-c1" in body, body)

        sent = []

        def handler(request):
            sent.append((request.headers.get("authorization"), _json.loads(request.content)))
            return httpx.Response(200, json={"id": "x"})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        week = jy.maybe_send_brief(s, settings, now=datetime(2026, 11, 1, 17, 30), client=client)  # 18:30 Zuerich
        again = jy.maybe_send_brief(s, settings, now=datetime(2026, 11, 1, 19, 30), client=client)
        ok &= _check("Brief geht einmal raus, an das Topic, mit Token",
                     week == "2026-10-26" and again is None and len(sent) == 1
                     and sent[0][0] == "Bearer tk" and sent[0][1]["topic"] == "schach", str(sent))
        off = dataclasses.replace(settings, ntfy_url="")
        ok &= _check("Ohne URL kein Brief", jy.maybe_send_brief(s, off, now=datetime(2026, 11, 8, 18, 30)) is None)
    return ok


# --------------------------------------------------------------------------
# 18) "Was droht?" nur mit echten Drohungen
# --------------------------------------------------------------------------
def test_real_threats() -> bool:
    from datetime import datetime

    from . import practice

    ok = True
    # Aus einer echten Partie: Weiss haette Nb6+ (Gabel Kd7/Ra8). Schwarzes
    # bester Zug "am Zug" waere ...Ra7 - eine Rettung, keine Drohung.
    fen = "r4b1r/3k4/p3ppn1/3p3p/N2p3P/5PB1/PP3P2/1R3RK1 w - - 0 1"
    null = practice.null_board(chess.Board(fen))
    ok &= _check("...Ra7 (Turm aus der Gabel) ist keine Drohung",
                 not practice.is_real_threat(null, chess.Move.from_uci("a8a7")))
    ok &= _check("...Nxh4 (Schlagen) ist eine", practice.is_real_threat(null, chess.Move.from_uci("g6h4")))
    ok &= _check("...Ne5 greift den ungedeckten Bauern f3 an: Drohung",
                 practice.is_real_threat(null, chess.Move.from_uci("g6e5")))
    ok &= _check("...Kc7 (Koenigszug ohne Angriff): keine",
                 not practice.is_real_threat(null, chess.Move.from_uci("d7c7")))
    ok &= _check("Bauer greift Springer an (billiger als die Figur): Drohung",
                 practice.is_real_threat(practice.null_board(chess.Board("4k3/8/2p5/8/3N4/8/8/4K3 w - - 0 1")),
                                         chess.Move.from_uci("c6c5")))
    # Grundreihe: ...Re7 bereitet Re1# vor (der Springer a3 kann nicht dazwischen).
    back = practice.null_board(chess.Board("6k1/r7/8/8/8/N7/5PPP/6K1 w - - 0 1"))
    ok &= _check("Zug, der Matt im naechsten Zug vorbereitet: Drohung",
                 practice.is_real_threat(back, chess.Move.from_uci("a7e7")))
    ok &= _check("...Kf8 bereitet kein Matt vor (Ra1+ Nb1)",
                 not practice.is_real_threat(back, chess.Move.from_uci("g8f8")))

    eng = _temp_db()
    with eng.begin() as conn:
        base = {"kind": "threat", "status": "ready", "attempts": 0, "solved": 0, "game_uuid": "g", "ply": 1}
        conn.execute(practice.PRACTICE.insert().values(key="t:ra7", fen=fen, solution="a8a7", **base))
        conn.execute(practice.PRACTICE.insert().values(key="t:nxh4", fen=fen, solution="g6h4", **base))
    dropped = practice.recheck_threats(eng)
    listed = practice.listing(eng, "threat")
    ok &= _check("Vorbereitete Stellung ohne echte Drohung wird aussortiert",
                 dropped == 1 and [i["key"] for i in listed["items"]] == ["t:nxh4"] and listed["total"] == 1,
                 str((dropped, [i["key"] for i in listed["items"]])))
    return ok


# --------------------------------------------------------------------------
# 19) Coach: Fakten aus der Geometrie, Widerlegung finden, offene Aufgaben
# --------------------------------------------------------------------------
def test_coach() -> bool:
    from datetime import date, datetime
    from types import SimpleNamespace

    from sqlalchemy import select

    from . import coach, tactics as tx

    ok = True
    kinds = lambda facts: [f["kind"] for f in facts]  # noqa: E731
    # Springergabel mit Schach: c7 greift Ke8 und Ta8 an.
    mv = lambda *u: [chess.Move.from_uci(x) for x in u]  # noqa: E731
    fork_board = chess.Board("r3k3/8/8/3N4/8/8/8/4K3 w - - 0 1")
    facts = coach.describe_move(fork_board, chess.Move.from_uci("d5c7"), line=mv("d5c7", "e8d7", "c7a8"))
    fork = next((f for f in facts if f["kind"] == "fork"), None)
    ok &= _check("Gabel: Schach + zwei Ziele (Variante holt den Turm)", "check" in kinds(facts) and fork is not None
                 and sorted(t["square"] for t in fork["targets"]) == ["a8", "e8"], str(facts))
    facts = coach.describe_move(fork_board, chess.Move.from_uci("d5c7"))
    ok &= _check("ohne Variante kein Motiv, nur das Sichere", kinds(facts) == ["check"], str(facts))
    # Turm schlaegt ungedeckten Springer - "umsonst".
    facts = coach.describe_move(chess.Board("4k3/8/8/3n4/8/8/8/3RK3 w - - 0 1"), chess.Move.from_uci("d1d5"))
    ok &= _check("Schlagen einer ungedeckten Figur", kinds(facts) == ["capture"] and facts[0]["free"], str(facts))
    # Fesselung: Lb5 fesselt Sc6 an Ke8 (Laeufer von f1 nach b5).
    facts = coach.describe_move(chess.Board("4k3/8/2n5/8/8/8/8/4KB2 w - - 0 1"), chess.Move.from_uci("f1b5"),
                                line=mv("f1b5", "e8e7", "b5c6"))
    ok &= _check("Fesselung erkannt", "pin" in kinds(facts) and next(f for f in facts if f["kind"] == "pin")["front"] == "c6", str(facts))
    # Mattdrohung: Dh5 im Schaefermatt-Aufbau droht Dxf7#.
    facts = coach.describe_move(chess.Board("r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 2 3"),
                                chess.Move.from_uci("d1h5"))
    ok &= _check("Mattdrohung erkannt", any(f["kind"] == "mate_threat" and f["move"] == "h5f7" for f in facts), str(facts))
    # Ein Bauer als Ziel ist keine Meldung wert.
    facts = coach.describe_move(chess.Board("4k3/8/8/8/8/8/p7/R3K3 w - - 0 1"), chess.Move.from_uci("a1a2"))
    ok &= _check("Bauer schlagen bleibt ein Schlagzug, Bauern-Angriff keine Meldung",
                 kinds(facts) == ["capture"], str(facts))
    # Ruhiger Zug ohne alles.
    facts = coach.describe_move(chess.Board("4k3/8/8/8/8/8/8/4K3 w - - 0 1"), chess.Move.from_uci("e1d1"))
    ok &= _check("ruhiger Zug", kinds(facts) == ["quiet"], str(facts))

    # Aus einer echten Partie (6.11.): 20. Qc1? Rxb1. Geometrisch "Spiess" Turm
    # b8 -> Dame c8 -> Turm e8 - aber die Dame nimmt zurueck. Kein Motiv.
    real = chess.Board("1rq1r1k1/4nppp/p1p1p3/2PpPbB1/3P4/P4N2/5PPP/1R1Q1RK1 w - - 0 20")
    facts = coach.describe_move(real, chess.Move.from_uci("b1b8"), line=mv("b1b8", "c8b8", "f3h4", "e7g6"))
    ok &= _check("Rxb8 Qxb8: kein Spiess", kinds(facts) == ["capture"], str(facts))
    qc1 = real.copy()
    qc1.push_uci("d1c1")
    line = mv("b8b1", "c1b1", "f5b1", "f1b1", "h7h6")
    facts = coach.describe_move(qc1, chess.Move.from_uci("b8b1"), line=line)
    ok &= _check("Rxb1: kein Spiess Dame/Tf1", kinds(facts) == ["capture"], str(facts))
    lf = coach.line_fact(qc1, line, chess.WHITE)
    ok &= _check("Variante bis Ende der Schlagfolge, Bilanz -6", lf is not None and lf["uci"] == ["b8b1", "c1b1", "f5b1", "f1b1"]
                 and lf["material"] == -6, str(lf))
    why = coach.why_played_is_bad(real, chess.Move.from_uci("d1c1"), chess.Move.from_uci("b8b1"))
    att = next((f for f in why if f["kind"] == "was_already_attacked"), None)
    ok &= _check("b1 angegriffen von Lf5 und Tb8, gedeckt nur von Dd1", att is not None
                 and sorted(a["square"] for a in att["attackers"]) == ["b8", "f5"]
                 and [d["square"] for d in att["defenders"]] == ["d1"], str(why))

    # Warum der eigene Zug schlecht war: Springer nach c6, wo der Springer d4 ihn nimmt.
    before = chess.Board("1r2r1k1/p1p2ppp/5b2/4n3/3NP3/P2P4/1PP3PP/R1B2RK1 b - - 4 20")
    why = coach.why_played_is_bad(before, chess.Move.from_uci("e5c6"), chess.Move.from_uci("d4c6"))
    ok &= _check("gezogene Figur im Schlag", any(f["kind"] == "moved_into_capture" and f["to"] == "c6" for f in why), str(why))

    # Widerlegung pruefen (ohne Engine): nur der gespeicherte Zug zaehlt.
    row = SimpleNamespace(key="k", fen=before.fen(), played_uci="e5c6", punish_uci="d4c6", punish_san="21. Nxc6",
                          error_type="hanging_piece", missed_motif=None, solution="e5d3", solution_san="20...Nxd3",
                          played_san="Nc6", win_best=41.6, win_played=14.0, mate_in=None, open=True, category="mistake",
                          url="", color="black", platform="pgn", time_class="rapid", opponent="x", played_at=None,
                          box=0, last_move=None)
    no_engine = tx.Engine(None, 0.1)
    res = coach.check_refutation(no_engine, row, "d4c6")
    ok &= _check("Widerlegung gefunden", res["result"] == "good" and res["san"] == "Nxc6" and "capture" in kinds(res["facts"]), str(res))
    res = coach.check_refutation(no_engine, row, "d4e6")
    ok &= _check("anderer Zug ohne Engine: falsch, Loesung nicht verraten",
                 res["result"] == "bad" and "facts" not in res and "punish_uci" not in res, str(res))
    for bad, code in (("zzzz", "unknown_move"), ("a1a8", "illegal_move")):
        try:
            coach.check_refutation(no_engine, row, bad)
            ok &= _check(f"{code} abgelehnt", False)
        except tx.MoveError as exc:
            ok &= _check(f"{code} abgelehnt", exc.code == code, exc.code)
    rev = coach.reveal_refutation(row)
    ok &= _check("Aufdecken liefert Zug und Fakten", rev["punish_san"] == "Nxc6" and bool(rev["facts"]), str(rev))
    ok &= _check("Schritt 1 nur bei Widerlegungs-Fehlerarten", coach.has_refute_step(row)
                 and not coach.has_refute_step(SimpleNamespace(error_type="missed_win", played_uci="e5c6")))

    # Erklaerung: Pfeile, Fakten, Checklisten-Frage.
    eng = _temp_db()
    xp = coach.explain(eng, no_engine, row)
    ok &= _check("Erklaerung: Frage 3, Widerlegung, besserer Zug",
                 xp["point"] == "safe" and xp["refutation"]["san"] == "Nxc6" and xp["best"]["san"] == "Nxd3"
                 and xp["open"] and bool(xp["played_facts"]), str({k: xp[k] for k in ("point", "refutation", "best")}))

    # Widerlegung aus punish_san nachtragen (Aufgaben von vor 1.18).
    with eng.begin() as conn:
        conn.execute(tx.TACTICS.insert().values(
            key="old#1", status="ready", fen=before.fen(), played_uci="e5c6", played_san="Nc6", punish_san="21. Nxc6 Rxb2",
            solution="e5d3", solution_san="20...Nxd3", error_type="hanging_piece", color="black", box=0, attempts=0, solved=0))
        old = conn.execute(select(tx.TACTICS).where(tx.TACTICS.c.key == "old#1")).first()
    ok &= _check("punish_uci aus punish_san ergaenzt", coach.ensure_punish(eng, no_engine, old) == "d4c6")
    with eng.connect() as conn:
        stored = conn.execute(select(tx.TACTICS.c.punish_uci).where(tx.TACTICS.c.key == "old#1")).scalar_one()
    ok &= _check("... und gespeichert", stored == "d4c6")

    # Session des Tages: Fokus festgeschrieben, Lektion, Schritt-1-Ergebnisse, Verlauf.
    day = date(2026, 11, 5)
    with eng.begin() as conn:
        conn.execute(tx.DAYS.insert().values(day=day, pos=0, key="old#1", result=None))
    payload = {"items": [{"pos": 0, "key": "old#1", "result": None}], "stats": {"streak": 0}}
    sess = coach.session(eng, no_engine, None, day, payload)
    item = sess["items"][0]
    ok &= _check("Session: Aufgabe mit Schritt 1", len(sess["items"]) == 1 and item["exercise"]["refute"] is not None
                 and item["exercise"]["point"] == "safe" and not sess["lesson_seen"], str(item["exercise"].get("refute")))
    ok &= _check("Schritt 1: erster Ausgang zaehlt", coach.record_refute(eng, day, "old#1", "bad")
                 and not coach.record_refute(eng, day, "old#1", "good"))
    coach.mark_lesson(eng, day)
    sess = coach.session(eng, no_engine, None, day, payload)
    ok &= _check("Session: Lektion gesehen, Schritt-1-Ergebnis da",
                 sess["lesson_seen"] and sess["items"][0]["refute_result"] == "bad" and sess["progress"]["refute_total"] == 1)
    hist = coach.history(eng, day, days=3)
    ok &= _check("Verlauf: heute offen", len(hist) == 3 and hist[-1]["day"] == day.isoformat() and not hist[-1]["done"])
    # Requeue: frueher als "ambiguous" abgelehnte Widerlegungs-Fehler werden neu gerechnet, einmalig.
    with eng.begin() as conn:
        conn.execute(tx.TACTICS.insert().values(key="amb#1", status="unsuitable", reason="ambiguous (gap 2.0)",
                                                error_type="hanging_piece", box=0, attempts=0, solved=0))
        conn.execute(tx.TACTICS.insert().values(key="amb#2", status="unsuitable", reason="ambiguous (gap 2.0)",
                                                error_type="positional", box=0, attempts=0, solved=0))
    ok &= _check("Requeue: nur Widerlegungs-Fehlerarten, nur einmal",
                 tx.requeue_ambiguous(eng) == 1 and tx.requeue_ambiguous(eng) == 0)

    # Mit Stockfish: ein Fehler ohne eindeutig besten Zug wird eine offene Aufgabe.
    settings = load_settings()
    sf = tx.Engine(settings.engine_path, 0.2)
    if not sf.available:
        print("  (Stockfish nicht gefunden - offene Aufgabe übersprungen)")
        return bool(ok)
    try:
        # Ausgeglichene Stellung, Weiss stellt den Springer ein: 1. Nc3-b5?? axb5.
        pgn = ("[Event \"t\"]\n[Site \"?\"]\n[Date \"2026.11.05\"]\n[Round \"-\"]\n[White \"me\"]\n[Black \"x\"]\n"
               "[Result \"0-1\"]\n\n1. e4 e5 2. Nf3 Nc6 3. Nc3 Nf6 4. Bc4 Bc5 5. d3 d6 6. O-O a6 7. Nb5 axb5 0-1\n")
        cand = {"key": "open:test#13", "ply": 13, "color": "white", "pgn": pgn, "category": "blunder",
                "error_type": "hanging_piece", "game_uuid": "open:test"}
        row = tx.prepare(sf, cand, tx.TacticSettings())
        ok &= _check("offene Aufgabe: bereit statt 'ambiguous'", row["status"] == "ready" and row.get("open") is True,
                     f"{row['status']} {row.get('reason')} open={row.get('open')}")
        ok &= _check("offene Aufgabe: ein Zug, Widerlegung axb5", row.get("punish_uci") == "a6b5"
                     and len((row.get("solution") or "").split()) == 1, str((row.get("punish_uci"), row.get("solution"))))
        # Schritt 2 einer offenen Aufgabe: irgendein Zug, der haelt, gilt.
        stored = SimpleNamespace(**row)
        other = next(m for m in chess.Board(row["fen"]).legal_moves if m.uci() not in (row["solution"], "c3b5") and m.uci().startswith("h2h3"))
        res = tx.check_move(sf, stored, [other.uci()], tx.TacticSettings())
        ok &= _check("offene Aufgabe: h3 haelt und gilt", res["result"] == "solved", str(res))
        res = tx.check_move(sf, stored, ["c3b5"], tx.TacticSettings())
        ok &= _check("offene Aufgabe: der Partiezug ist falsch", res["result"] == "wrong", str(res))
        res = coach.check_refutation(sf, stored, "c6d4")
        ok &= _check("Widerlegung mit Engine: schwaecherer Zug ist falsch", res["result"] == "bad", str(res))
    finally:
        sf.close()
    return bool(ok)


# --------------------------------------------------------------------------
# 20) Varianten in den Erklaerungen
# --------------------------------------------------------------------------
def test_lines() -> bool:
    from . import coach

    ok = True
    # Variante: die Folge endet beim ersten ruhigen Zug - eine Antwort auf Schach
    # ist aber nicht ruhig, sonst bricht eine Mattfolge nach dem ersten Zug ab.
    lf = coach.line_fact(chess.Board("k7/8/1K6/8/8/8/8/7R w - - 0 1"),
                         [chess.Move.from_uci(u) for u in ("h1h7", "a8b8", "h7h8")], chess.WHITE)
    ok &= _check("Variante: ruhiger Erstzug ohne Folge -> keine Variante", lf is None, str(lf))
    lf = coach.line_fact(chess.Board("7k/8/5K2/8/8/8/8/1R6 w - - 0 1"),
                         [chess.Move.from_uci(u) for u in ("b1b8", "h8h7", "b8h8")], chess.WHITE)
    ok &= _check("Variante: Antwort auf Schach gehoert dazu", lf is not None and len(lf["uci"]) == 3, str(lf))
    return bool(ok)




# --------------------------------------------------------------------------
# 22) Seh-Training, Motiv-Drill, Ausprobieren (seit 2.0)
# --------------------------------------------------------------------------
def test_new_training() -> bool:
    from datetime import date, datetime, timedelta

    from . import drill as dr, sandbox, tactics as tx, vision
    from .config import load_settings
    from .models import utc_now

    ok = True
    H = lambda fen, c: {chess.square_name(s) for s in vision.hanging(chess.Board(fen), c)}  # noqa: E731
    # Ungedeckter Springer, angegriffen vom Laeufer: haengt.
    ok &= _check("Seh-Training: ungedeckte Figur haengt", H("4k3/8/8/3n4/8/8/6B1/4K3 b - - 0 1", chess.BLACK) == {"d5"})
    # Gedeckt und nur von einer gleichwertigen Figur angegriffen: haengt nicht.
    ok &= _check("Seh-Training: gedeckt gegen Gleichwertiges haengt nicht",
                 H("4k3/4p3/3n4/8/8/8/1B6/4K3 b - - 0 1", chess.BLACK) == set()
                 and H("4k3/2p5/3n4/8/5N2/8/8/4K3 b - - 0 1", chess.BLACK) == set())
    # Dame, von einem Bauern angegriffen - gedeckt oder nicht: haengt.
    ok &= _check("Seh-Training: billigerer Angreifer", H("4k3/8/4q3/3P4/8/8/8/3QK3 b - - 0 1", chess.BLACK) == {"e6"})
    # Bauern und Koenig sind kein Ziel.
    ok &= _check("Seh-Training: Bauern zaehlen nicht", H("4k3/8/8/3p4/8/8/6B1/4K3 b - - 0 1", chess.BLACK) == set())
    pinned = chess.Board("4k3/4r3/8/8/4N3/8/5r2/4K3 w - - 0 1")
    # Ne4 ist gefesselt (Te7-Ke1); Tf2 steht ungedeckt neben dem Koenig - der darf schlagen.
    hits = {chess.square_name(s): chess.square_name(a) for s, a in vision.hanging(pinned, chess.BLACK).items()}
    ok &= _check("Seh-Training: Koenig nimmt Ungedecktes, gefesselter Springer nicht", hits == {"f2": "e1"}, str(hits))
    defended = chess.Board("3rk3/8/8/8/8/8/3r4/4K3 w - - 0 1")
    hits = {chess.square_name(s) for s in vision.hanging(defended, chess.BLACK)}
    ok &= _check("Seh-Training: Koenig nimmt nichts Gedecktes", hits == set(), str(hits))
    sol = vision.position(chess.Board("4k3/8/8/3n4/8/8/6B1/4K3 w - - 0 1"), chess.WHITE)
    ok &= _check("Seh-Training: Loesung getrennt nach mein/sein",
                 sol["mine"] == [] and sol["theirs"] == [{"square": "d5", "by": "g2"}], str(sol))

    # Runde aus einer gespielten Partie: nur Stellungen mit mir am Zug.
    eng = _temp_db()
    now = utc_now()
    pgn = "1. e4 e5 2. Nf3 Nc6 3. Bc4 Nd4 4. Nxe5 Qg5 5. Nxf7 Qxg2 6. Rf1 Qxe4+ 7. Be2 Nf3# 0-1"
    with eng.begin() as conn:
        conn.execute(tx.GAMES.insert().values(
            platform="lichess", uuid="lichess:v1", url="u", played_at=now - timedelta(days=3), time_class="rapid",
            time_control="600+0", rated=True, color="white", result="loss", opponent="x", pgn=pgn,
            inaccuracies=0, mistakes=0, blunders=0, analyzed_at=now, created_at=now))
    # MIN_PLY greift: die Partie ist zu kurz - also kurz absenken.
    old_min = vision.MIN_PLY
    vision.MIN_PLY = 1
    try:
        rnd = vision.build_round(eng, None, n=4)
    finally:
        vision.MIN_PLY = old_min
    ok &= _check("Seh-Training: Runde aus eigener Partie, Weiss am Zug",
                 rnd["size"] >= 1 and all(chess.Board(i["fen"]).turn == chess.WHITE for i in rnd["items"]), str(rnd)[:300])
    vision.record(eng, date.today(), 7, 10, 95.0)
    hist = vision.history(eng)
    ok &= _check("Seh-Training: Verlauf", hist["last"] == {"day": date.today().isoformat(), "correct": 7, "total": 10,
                                                          "seconds": 95.0}, str(hist))

    # Motiv-Drill: Zuordnung, feste Serie, erster Versuch zaehlt.
    ok &= _check("Drill: Motive eines Fehlers", dr.theme_of("missed_mate", "mate", 2) == ["mate"]
                 and dr.theme_of("hanging_piece", "fork") == ["hanging", "fork"], str(dr.theme_of("hanging_piece", "fork")))
    today = date.today()
    fen = "1r2r1k1/p1p2ppp/5b2/4n3/3NP3/P2P4/1PP3PP/R1B2RK1 b - - 4 20"
    with eng.begin() as conn:
        for i, (et, mm) in enumerate((("hanging_piece", None), ("fork", "fork"), ("positional", None))):
            conn.execute(tx.TACTICS.insert().values(
                key=f"lichess:d{i}#40", status="ready", game_uuid=f"lichess:d{i}", ply=40,
                fen=fen.replace(" 20", f" {20 + i}"), played_uci="e5c6", played_san="Nc6", solution="e5d3",
                solution_san="Nxd3", category="mistake", error_type=et, missed_motif=mm, platform="lichess",
                time_class="rapid", color="black", box=0, attempts=0, solved=0, priority=3.0))
    no_engine = tx.Engine(None, 0.1)
    settings = tx.TacticSettings()
    sess = dr.session(eng, no_engine, settings, "hanging", today)
    ok &= _check("Drill: nur das Motiv", [i["key"] for i in sess["items"]] == ["lichess:d0#40"], str(sess)[:300])
    again = dr.session(eng, no_engine, settings, "hanging", today)
    ok &= _check("Drill: dieselbe Serie beim zweiten Aufruf", again["drill"] == sess["drill"] and again["round"] == 1)
    ok &= _check("Drill: Zugehoerigkeit", dr.has(eng, sess["drill"], "lichess:d0#40")
                 and not dr.has(eng, sess["drill"], "lichess:d1#40"))
    ok &= _check("Drill: erster Versuch zaehlt, zweiter nicht",
                 dr.record(eng, sess["drill"], "lichess:d0#40", False, today)
                 and not dr.record(eng, sess["drill"], "lichess:d0#40", True, today))
    with eng.connect() as conn:
        t = conn.execute(tx.TACTICS.select().where(tx.TACTICS.c.key == "lichess:d0#40")).first()
    ok &= _check("Drill: Wiederholung nachgefuehrt", t.box == 1 and t.due == today + timedelta(days=1), str(t))
    ov = dr.overview(eng, settings, today)
    by = {x["theme"]: x for x in ov["themes"]}
    ok &= _check("Drill: Uebersicht zaehlt bereite Aufgaben", by["hanging"]["ready"] == 1 and by["fork"]["ready"] == 1
                 and by["fork_in"]["ready"] == 1, str(by)[:300])
    nxt = dr.session(eng, no_engine, settings, "fork", today, new_round=True)
    ok &= _check("Drill: Runde 1 fuer ein neues Motiv", nxt["round"] == 1 and len(nxt["items"]) == 1, str(nxt)[:200])
    try:
        dr.session(eng, no_engine, settings, "gibtsnicht", today)
        ok &= _check("Drill: unbekanntes Motiv abgelehnt", False)
    except tx.MoveError as exc:
        ok &= _check("Drill: unbekanntes Motiv abgelehnt", exc.code == "unknown_theme")

    # Ausprobieren: Legalitaet ohne Engine, Bewertung und Antwort mit Engine.
    res = sandbox.play(None, None, ["e2e4", "e7e5"])
    ok &= _check("Ausprobieren: Zuege nachgespielt, ohne Engine keine Bewertung",
                 [m["san"] for m in res["moves"]] == ["e4", "e5"] and res["turn"] == "white" and res["eval"]["win"] is None)
    try:
        sandbox.play(None, None, ["e2e5"])
        ok &= _check("Ausprobieren: illegaler Zug abgelehnt", False)
    except tx.MoveError as exc:
        ok &= _check("Ausprobieren: illegaler Zug abgelehnt", exc.code == "illegal_move")
    mate = sandbox.play(None, None, ["f2f3", "e7e5", "g2g4", "d8h4"])
    ok &= _check("Ausprobieren: Matt erkannt", mate["eval"]["over"] == "checkmate" and mate["eval"]["win"] == 0.0
                 and mate["legal"] == [])
    sf = tx.Engine(load_settings().engine_path, 0.2)
    if not sf.available:
        print("  (Stockfish nicht gefunden - Bewertung übersprungen)")
        return bool(ok)
    try:
        res = sandbox.play(sf, "6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", [], reply=False)
        ok &= _check("Ausprobieren: Grundreihenmatt gesehen", res["eval"]["best"] == "a1a8" and res["eval"]["mate"] == 1,
                     str(res["eval"]))
        res = sandbox.play(sf, "6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", ["g1f2"], reply=True)
        ok &= _check("Ausprobieren: Stockfish antwortet", res["reply"] is not None and res["turn"] == "white"
                     and len(res["moves"]) == 2, str(res)[:200])
    finally:
        sf.close()
    return bool(ok)


# --------------------------------------------------------------------------
# 21) Wochen-Session: Fehler der Woche trainieren
# --------------------------------------------------------------------------
def test_week_session() -> bool:
    from datetime import date, datetime, timedelta

    from sqlalchemy import select

    from . import coach, tactics as tx
    from .models import utc_now

    ok = True
    eng = _temp_db()
    now = utc_now()
    fen = "1r2r1k1/p1p2ppp/5b2/4n3/3NP3/P2P4/1PP3PP/R1B2RK1 b - - 4 20"
    with eng.begin() as conn:
        for uuid, days_ago in (("lichess:wk1", 2), ("lichess:old", 20)):
            gid = conn.execute(tx.GAMES.insert().values(
                platform="lichess", uuid=uuid, url="u", played_at=now - timedelta(days=days_ago), time_class="rapid",
                time_control="600+0", rated=True, color="black", result="loss", opponent="x", pgn="",
                inaccuracies=0, mistakes=1, blunders=0, analyzed_at=now, created_at=now)).inserted_primary_key[0]
            conn.execute(tx.MOVES.insert().values(
                game_id=gid, ply=40, move_number=20, san="Nc6", phase="middlegame", cp_before=-30, cp_after=-500,
                cp_loss=470, win_loss=28.0, category="mistake", error_type="hanging_piece", best_move_san="Nxd3",
                played_at=now - timedelta(days=days_ago), time_class="rapid", color="black", platform="lichess"))
            conn.execute(tx.TACTICS.insert().values(
                key=f"{uuid}#40", status="ready", game_uuid=uuid, ply=40, fen=fen, played_uci="e5c6", played_san="Nc6",
                punish_uci="d4c6", solution="e5d3", solution_san="20...Nxd3", error_type="hanging_piece",
                color="black", platform="lichess", time_class="rapid", played_at=now - timedelta(days=days_ago),
                box=0, attempts=0, solved=0, priority=3.0))
    no_engine = tx.Engine(None, 0.1)
    sess = coach.week_session(eng, no_engine, tx.TacticSettings(), 0, now=now)
    ok &= _check("Woche: nur die Aufgabe aus den letzten 7 Tagen", [i["key"] for i in sess["items"]] == ["lichess:wk1#40"]
                 and sess["candidates"] == 1, str([i["key"] for i in sess["items"]]))
    ok &= _check("Woche: mit Schritt 1 (Widerlegung)", sess["items"][0]["exercise"]["refute"] is not None)
    old = coach.week_session(eng, no_engine, tx.TacticSettings(), 2, now=now)
    ok &= _check("Woche: offset 2 findet die alte", [i["key"] for i in old["items"]] == ["lichess:old#40"])
    wid = sess["week"]
    ok &= _check("Woche: Aufgabe gehoert dazu, fremde nicht", coach.week_has(eng, wid, "lichess:wk1#40")
                 and not coach.week_has(eng, wid, "lichess:old#40"))
    today = date.today()
    ok &= _check("Woche: erster Versuch zaehlt, zweiter nicht",
                 coach.record_week(eng, wid, "lichess:wk1#40", False, today)
                 and not coach.record_week(eng, wid, "lichess:wk1#40", True, today))
    with eng.connect() as conn:
        t = conn.execute(select(tx.TACTICS).where(tx.TACTICS.c.key == "lichess:wk1#40")).first()
    ok &= _check("Woche: Wiederholung nachgefuehrt (Stufe 1, morgen)", t.box == 1 and t.due == today + timedelta(days=1)
                 and t.attempts == 1, str((t.box, t.due, t.attempts)))
    # Schon heute in der Tages-Session gezaehlt -> Leitner bleibt, Woche zaehlt trotzdem.
    with eng.begin() as conn:
        conn.execute(tx.TACTICS.update().where(tx.TACTICS.c.key == "lichess:old#40").values(last_seen=today, box=3))
    coach.record_week(eng, old["week"], "lichess:old#40", True, today)
    with eng.connect() as conn:
        t = conn.execute(select(tx.TACTICS).where(tx.TACTICS.c.key == "lichess:old#40")).first()
    ok &= _check("Woche: am selben Tag nicht doppelt fuer die Wiederholung", t.box == 3 and (t.attempts or 0) == 0)
    ok &= _check("Woche: Schritt 1 erster Ausgang", coach.record_week_refute(eng, wid, "lichess:wk1#40", "good")
                 and not coach.record_week_refute(eng, wid, "lichess:wk1#40", "bad"))
    sess = coach.week_session(eng, no_engine, tx.TacticSettings(), 0, now=now)
    it = sess["items"][0]
    ok &= _check("Woche: Ergebnisse im Stand", it["result"] == "failed" and it["refute_result"] == "good"
                 and sess["progress"]["exercises"] == 1)
    return bool(ok)


def select_games():
    from sqlmodel import select

    from .models import ChessGame

    return select(ChessGame)


def main() -> int:
    print("=" * 66)
    print("Chess-Analyzer Selbsttest")
    print("=" * 66)

    print("\n1) Hilfsfunktionen")
    helpers_ok = test_helpers()

    print("\n2) Abbildung der Chess.com-Daten")
    mapping_ok = test_mapping()

    print("\n3) Abbildung der Lichess-Daten")
    lichess_ok = test_lichess_mapping()

    print("\n4) Einordnung der Fehlerarten")
    classification_ok = test_classification()

    print("\n5) Verpasste Taktik")
    missed_ok = test_missed()

    print("\n6) Stockfish-Analyse einer ganzen Partie")
    analysis_ok = test_analysis()

    print("\n7) Taktikaufgaben aus eigenen Fehlern")
    tactics_ok = test_tactics()

    print("\n8) Fokus: woran sich das Training lohnt")
    focus_ok = test_focus()

    print("\n9) Doppelte Partien zusammenfuehren")
    dup_ok = test_duplicates()

    print("\n10) Brett zu einem Fehler")
    board_ok = test_board()

    print("\n11) Online-Fassung: viele Spieler")
    online_ok = test_online()

    print("\n12) Partiebericht und Repertoire")
    review_ok = test_review_repertoire()

    print("\n13) Uebungen und Fortschritt")
    practice_ok = test_practice()

    print("\n14) Lichess-Studien")
    study_ok = test_lichess_study()

    print("\n15) Trainingsbereich")
    scope_ok = test_training_scope()

    print("\n16) Fehler in der Eroeffnung")
    om_ok = test_opening_mistakes()

    print("\n17) Mein Weg")
    journey_ok = test_journey()

    print("\n18) Was droht? nur echte Drohungen")
    threat_ok = test_real_threats()

    print("\n19) Coach: Fakten, Widerlegung, offene Aufgaben")
    coach_ok = test_coach()

    print("\n20) Varianten in den Erklaerungen")
    content_ok = test_lines()

    print("\n21) Wochen-Session")
    week_ok = test_week_session()

    print("\n22) Seh-Training, Motiv-Drill, Ausprobieren")
    new_ok = test_new_training()

    print("\n" + "=" * 66)
    if (new_ok and week_ok and content_ok and coach_ok and threat_ok and journey_ok and om_ok and scope_ok and study_ok and practice_ok and review_ok and helpers_ok and mapping_ok and lichess_ok and classification_ok
            and missed_ok and analysis_ok and tactics_ok and focus_ok and dup_ok and board_ok
            and online_ok):
        print("Alles in Ordnung.")
        return 0
    print("Mindestens ein Test ist fehlgeschlagen (siehe oben).")
    return 1


if __name__ == "__main__":
    sys.exit(main())
