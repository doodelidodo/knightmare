"""Ausprobieren: ein freies Brett mit Stockfish (seit 2.0).

In jeder Stellung - aus einer Partie, einer Aufgabe oder frei gestellt - zieht
man selbst, und Stockfish sagt sofort, was davon zu halten ist: Bewertung,
beste Fortsetzung, auf Wunsch auch gleich die Antwort des Gegners. Damit wird
aus "der bessere Zug war Sf5" ein "was passiert eigentlich nach Sf5 - und nach
meinem Zug?".

Zustandslos wie die Aufgaben: der Browser schickt Ausgangsstellung und alle
Zuege seither, der Server spielt sie nach, prueft jeden auf Legalitaet und
rechnet nur die Endstellung. Es wird nichts gespeichert.

Gerechnet wird mit der Trainings-Engine (eigener Prozess, ein Thread), nicht
mit dem Analyse-Prozess - ein Zug soll nicht warten, bis eine Partie fertig ist.
"""

from __future__ import annotations

from typing import Optional

import chess

from .tactics import Engine, MoveError, legal_moves, mate_for, win_for

MAX_MOVES = 200
PV_PLIES = 8
SECONDS = 2.0     # Obergrenze; meist ist die Tiefe weit vorher erreicht
DEPTH = 13


def _board(fen: Optional[str]) -> chess.Board:
    try:
        board = chess.Board(fen) if fen else chess.Board()
    except ValueError as exc:
        raise MoveError("bad_fen") from exc
    if not board.is_valid():
        raise MoveError("bad_fen")
    return board


def _san_line(board: chess.Board, moves: list[chess.Move]) -> list[str]:
    b = board.copy(stack=False)
    out = []
    for mv in moves:
        if mv not in b.legal_moves:
            break
        out.append(b.san(mv))
        b.push(mv)
    return out


def _over(board: chess.Board) -> Optional[str]:
    if board.is_checkmate():
        return "checkmate"
    if board.is_stalemate():
        return "stalemate"
    if board.is_insufficient_material():
        return "insufficient"
    if board.can_claim_threefold_repetition() or board.is_fivefold_repetition():
        return "repetition"
    if board.is_fifty_moves() or board.can_claim_fifty_moves():
        return "fifty"
    return None


def evaluate(eng: Optional[Engine], board: chess.Board, seconds: float = SECONDS) -> dict:
    """Bewertung aus Sicht von Weiss (win in Prozent, cp in Bauern*100) und
    die beste Fortsetzung. Ohne Engine nur das, was das Brett selbst sagt."""
    over = _over(board)
    if over == "checkmate":
        white_won = board.turn == chess.BLACK
        return {"win": 100.0 if white_won else 0.0, "cp": None, "mate": 0, "best": None, "best_san": None,
                "line": [], "line_san": [], "over": over}
    if over:
        return {"win": 50.0, "cp": 0, "mate": None, "best": None, "best_san": None, "line": [], "line_san": [],
                "over": over}
    if eng is None or not eng.available:
        return {"win": None, "cp": None, "mate": None, "best": None, "best_san": None, "line": [], "line_san": [],
                "over": None}
    info = eng.analyse(board, seconds=seconds, depth=DEPTH)[0]
    score = info["score"]
    white = score.pov(chess.WHITE)
    mate = white.mate() if white.is_mate() else None
    cp = None if white.is_mate() else max(-1000, min(1000, white.score() or 0))
    pv = list(info.get("pv") or [])[:PV_PLIES]
    best = pv[0] if pv else None
    return {
        "win": round(win_for(score, chess.WHITE), 1),
        "cp": cp,
        # Matt in n aus Sicht von Weiss: positiv = Weiss setzt matt, negativ = Schwarz.
        "mate": mate,
        "mate_for_mover": mate_for(score, board.turn),
        "best": best.uci() if best else None,
        "best_san": board.san(best) if best and best in board.legal_moves else None,
        "line": [m.uci() for m in pv],
        "line_san": _san_line(board, pv),
        "over": None,
    }


def play(eng: Optional[Engine], fen: Optional[str], moves: list[str], reply: bool = False,
         seconds: float = SECONDS) -> dict:
    """Zuege ab fen nachspielen, optional die beste Antwort anhaengen, die
    Endstellung bewerten. Wirft MoveError bei ungueltiger Stellung oder
    illegalem Zug."""
    start = _board(fen)
    board = start.copy(stack=False)
    if len(moves) > MAX_MOVES:
        raise MoveError("too_many_moves")
    played: list[dict] = []
    for i, uci in enumerate(moves):
        try:
            mv = chess.Move.from_uci(uci)
        except ValueError as exc:
            raise MoveError("illegal_move") from exc
        if mv not in board.legal_moves:
            raise MoveError("illegal_move")
        played.append({"uci": uci, "san": board.san(mv)})
        board.push(mv)
    reply_move = None
    if reply and eng is not None and eng.available and _over(board) is None:
        before = evaluate(eng, board, seconds)
        if before["best"]:
            mv = chess.Move.from_uci(before["best"])
            reply_move = {"uci": before["best"], "san": board.san(mv)}
            played.append(reply_move)
            board.push(mv)
    result = evaluate(eng, board, seconds)
    return {
        "start_fen": start.fen(),
        "fen": board.fen(),
        "turn": "white" if board.turn == chess.WHITE else "black",
        "legal": legal_moves(board) if not result["over"] else [],
        "moves": played,
        "reply": reply_move,
        "last": played[-1]["uci"] if played else None,
        "check": board.is_check(),
        "eval": result,
        "engine": bool(eng is not None and eng.available),
    }
