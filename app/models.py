"""Datenmodell des Chess-Analyzers.

Die Tabellen liegen in derselben Postgres wie der Rest der Plattform, sind aber
mit dem Praefix "chess_" klar abgegrenzt. Angelegt werden sie beim Start dieses
Services (SQLModel.metadata.create_all) - die integration-platform-api kennt
diese Modelle nicht und fasst sie auch nicht an.
"""

from __future__ import annotations

from datetime import date, datetime, timezone


def utc_now() -> datetime:
    """Jetzt in UTC, ohne Zeitzone - so, wie alle Zeitstempel hier gespeichert
    werden. Ersetzt datetime.utcnow(), das seit Python 3.12 abgekuendigt ist."""
    return datetime.now(timezone.utc).replace(tzinfo=None)
from typing import Optional

from sqlalchemy import Column, Text
from sqlmodel import Field, SQLModel


class ChessGame(SQLModel, table=True):
    __tablename__ = "chess_games"

    id: Optional[int] = Field(default=None, primary_key=True)

    # --- Stammdaten der Plattform ---------------------------------------
    # server_default sorgt dafuer, dass bestehende Zeilen beim Ergaenzen der
    # Spalte automatisch als Chess.com markiert werden - alles, was es vor der
    # Lichess-Unterstuetzung gab, kam von dort.
    platform: str = Field(
        default="chesscom",
        index=True,
        max_length=12,
        sa_column_kwargs={"server_default": "chesscom"},
    )
    # Plattform-Praefix im Schluessel, damit sich IDs nie ueberschneiden
    # koennen ("lichess:abcd1234").
    uuid: str = Field(index=True, unique=True, max_length=64)
    url: str = Field(default="", max_length=300)
    played_at: datetime = Field(index=True)
    time_class: str = Field(default="unknown", index=True, max_length=20)
    time_control: str = Field(default="", max_length=30)
    rated: bool = Field(default=True)

    color: str = Field(default="white", index=True, max_length=5)
    result: str = Field(default="unknown", index=True, max_length=10)  # win/loss/draw
    termination: Optional[str] = Field(default=None, max_length=160)
    my_rating: Optional[int] = Field(default=None)
    opponent: str = Field(default="", max_length=60)
    opponent_rating: Optional[int] = Field(default=None)

    eco: Optional[str] = Field(default=None, index=True, max_length=10)
    opening_name: Optional[str] = Field(default=None, max_length=200)
    opening_family: Optional[str] = Field(default=None, index=True, max_length=120)
    opening_url: Optional[str] = Field(default=None, max_length=300)

    # Chess.com liefert seine eigene Genauigkeit nur, wenn der Spieler die
    # Analyse angefordert hat - darum optional.
    accuracy_self: Optional[float] = Field(default=None)
    accuracy_opponent: Optional[float] = Field(default=None)

    move_count: Optional[int] = Field(default=None)
    pgn: str = Field(default="")

    # --- Ergebnisse der eigenen Stockfish-Analyse -----------------------
    analyzed_at: Optional[datetime] = Field(default=None, index=True)
    # Mit welchem Stand der Auswertung. Leer heisst: vor der Einfuehrung
    # dieses Feldes analysiert, also aelter als alles Gezaehlte.
    analysis_version: Optional[int] = Field(default=None, index=True)
    analysis_error: Optional[str] = Field(default=None, max_length=400)
    acpl: Optional[float] = Field(default=None)
    acpl_opening: Optional[float] = Field(default=None)
    acpl_middlegame: Optional[float] = Field(default=None)
    acpl_endgame: Optional[float] = Field(default=None)
    inaccuracies: int = Field(default=0)
    mistakes: int = Field(default=0)
    blunders: int = Field(default=0)
    first_error_ply: Optional[int] = Field(default=None)

    created_at: datetime = Field(default_factory=utc_now, nullable=False)


class ChessMove(SQLModel, table=True):
    """Ein eigener Zug. Gegnerzuege werden bewusst nicht gespeichert."""

    __tablename__ = "chess_moves"

    id: Optional[int] = Field(default=None, primary_key=True)
    game_id: int = Field(index=True, foreign_key="chess_games.id")

    ply: int = Field(default=0)
    move_number: int = Field(default=0)
    san: str = Field(default="", max_length=16)
    phase: str = Field(default="middlegame", index=True, max_length=12)

    cp_before: int = Field(default=0)
    cp_after: int = Field(default=0)
    cp_loss: int = Field(default=0, index=True)
    win_loss: float = Field(default=0.0)
    category: str = Field(default="ok", index=True, max_length=12)
    # Art des Fehlers (Figur eingestellt, Gabel kassiert, ...) - nur gesetzt,
    # wenn category != "ok". Siehe analysis.ERROR_TYPES.
    error_type: Optional[str] = Field(default=None, index=True, max_length=20)
    # Zweite Achse: welches Motiv im besten Zug steckte, den wir nicht
    # gespielt haben. Nullable, damit die Spalte in bestehende Datenbanken
    # nachgezogen werden kann - alte Zuege bleiben schlicht leer.
    missed_motif: Optional[str] = Field(default=None, index=True, max_length=20)
    # Laenge eines verpassten erzwungenen Matts in Zuegen (1 = Matt in 1).
    # Nur gesetzt, wenn vor dem Zug ein Matt bereitlag und danach keins mehr.
    mate_in: Optional[int] = Field(default=None, index=True)
    best_move_san: Optional[str] = Field(default=None, max_length=16)
    # Der Zug, mit dem der Gegner unseren Fehler bestraft haette.
    refutation_san: Optional[str] = Field(default=None, max_length=16)

    # Restzeit nach dem Zug bzw. fuer diesen Zug verbrauchte Zeit (aus den
    # [%clk]-Kommentaren im PGN von Chess.com).
    clock_seconds: Optional[float] = Field(default=None)
    seconds_spent: Optional[float] = Field(default=None)

    # Denormalisiert, damit Auswertungen ueber Zuege ohne Join auf die Partie
    # auskommen.
    played_at: datetime = Field(index=True)
    time_class: str = Field(default="unknown", index=True, max_length=20)
    color: str = Field(default="white", max_length=5)
    platform: str = Field(
        default="chesscom",
        index=True,
        max_length=12,
        sa_column_kwargs={"server_default": "chesscom"},
    )


class ChessSyncState(SQLModel, table=True):
    """Einzelne Zeile (id=1) mit dem Zustand des letzten Laufs.

    Fuer Lichess braucht es hier bewusst keinen Zeiger: wie weit wir sind,
    steht ohnehin in den Partien selbst (juengstes `played_at` dieser
    Plattform) - eine Zustandsvariable weniger, die falsch stehen kann.
    """

    __tablename__ = "chess_sync_state"

    id: Optional[int] = Field(default=1, primary_key=True)
    username: str = Field(default="", max_length=60)
    last_sync_at: Optional[datetime] = Field(default=None)
    last_sync_status: str = Field(default="idle", max_length=20)
    last_sync_message: str = Field(default="", max_length=600)
    last_archive: Optional[str] = Field(default=None, max_length=200)
    games_fetched_total: int = Field(default=0)
    updated_at: datetime = Field(default_factory=utc_now, nullable=False)


class ChessStudyChapter(SQLModel, table=True):
    """Welche Partie schon als Kapitel in einer Lichess-Studie liegt.

    Eine Zeile pro Partie. Ohne `chapter_id`, aber mit `error`: Lichess hat die
    Partie abgelehnt (etwa ein PGN, das es nicht lesen kann) - sie wird dann
    nicht bei jedem Lauf erneut geschickt.
    """

    __tablename__ = "chess_study_chapters"

    id: Optional[int] = Field(default=None, primary_key=True)
    game_id: int = Field(index=True, unique=True, foreign_key="chess_games.id")
    study_id: str = Field(default="", max_length=12)
    study_name: str = Field(default="", max_length=100)
    chapter_id: Optional[str] = Field(default=None, max_length=12)
    error: Optional[str] = Field(default=None, max_length=300)
    exported_at: datetime = Field(default_factory=utc_now, nullable=False)


class ChessState(SQLModel, table=True):
    """Kleine Schluessel-Wert-Ablage fuer Zustaende, die einen Neustart
    ueberleben muessen (etwa: fuer welche Woche der Wochenbrief schon raus ist)."""

    __tablename__ = "chess_state"

    key: str = Field(primary_key=True, max_length=60)
    value: str = Field(default="", max_length=400)
    updated_at: datetime = Field(default_factory=utc_now, nullable=False)


class ChessTactic(SQLModel, table=True):
    """Eine Taktikaufgabe aus einem eigenen Fehler (oder der Grund, warum der
    Fehler keine taugliche Aufgabe ist - dann wird er nicht jedes Mal neu
    gerechnet).

    Schluessel ist "<Partie-uuid>#<Halbzug>", NICHT die ID aus chess_moves:
    eine Nachanalyse loescht und schreibt die Zuege neu, die IDs wandern,
    Partie und Halbzug bleiben. Spaltennamen wie im frueheren Trainer, damit
    Lernstaende sich 1:1 uebernehmen lassen (siehe tactics.import_legacy).
    """

    __tablename__ = "chess_tactic"

    key: str = Field(primary_key=True, max_length=90)
    status: str = Field(index=True, max_length=12)  # ready | unsuitable
    reason: Optional[str] = Field(default=None, max_length=120)
    priority: Optional[float] = Field(default=None)
    # Herkunft
    game_uuid: Optional[str] = Field(default=None, index=True, max_length=64)
    ply: Optional[int] = Field(default=None)
    url: Optional[str] = Field(default=None, max_length=300)
    played_at: Optional[datetime] = Field(default=None)
    platform: Optional[str] = Field(default=None, max_length=12)
    time_class: Optional[str] = Field(default=None, max_length=20)
    color: Optional[str] = Field(default=None, max_length=5)
    opponent: Optional[str] = Field(default=None, max_length=60)
    # Aufgabe
    fen: Optional[str] = Field(default=None, max_length=100)
    last_move: Optional[str] = Field(default=None, max_length=6)  # Gegnerzug davor (uci)
    played_uci: Optional[str] = Field(default=None, max_length=6)
    played_san: Optional[str] = Field(default=None, max_length=16)
    # uci, Leerzeichen; beginnt und endet mit eigenem Zug
    solution: Optional[str] = Field(default=None, sa_column=Column(Text))
    solution_san: Optional[str] = Field(default=None, sa_column=Column(Text))
    punish_san: Optional[str] = Field(default=None, max_length=40)
    punish_uci: Optional[str] = Field(default=None, max_length=6)  # Widerlegung des Partiezugs (seit 1.18)
    # Offene Aufgabe (seit 1.18): kein eindeutig bester Zug, aber eine klare
    # Widerlegung des Partiezugs. Schritt 2 akzeptiert jeden Zug, der haelt.
    open: Optional[bool] = Field(default=None)
    win_best: Optional[float] = Field(default=None)    # Gewinnchance mit Loesung (%)
    win_played: Optional[float] = Field(default=None)  # ... mit dem Partiezug
    gap: Optional[float] = Field(default=None)         # Abstand zum zweitbesten Zug
    category: Optional[str] = Field(default=None, max_length=12)
    error_type: Optional[str] = Field(default=None, max_length=20)
    missed_motif: Optional[str] = Field(default=None, max_length=20)
    mate_in: Optional[int] = Field(default=None)
    # Wiederholung (Leitner): 0 neu, 1-5 Stufen, 6 gelernt
    box: int = Field(default=0, index=True)
    due: Optional[date] = Field(default=None, index=True)
    attempts: int = Field(default=0)
    solved: int = Field(default=0)
    last_seen: Optional[date] = Field(default=None)
    last_result: Optional[str] = Field(default=None, max_length=10)
    prepared_at: Optional[datetime] = Field(default=None)
    updated_at: Optional[datetime] = Field(default=None)


class ChessTacticDay(SQLModel, table=True):
    """Die Auswahl eines Tages, beim ersten Aufruf festgeschrieben - neu laden
    liefert dieselben Aufgaben. result: None offen, "solved", "failed"."""

    __tablename__ = "chess_tactic_day"

    day: date = Field(primary_key=True)
    pos: int = Field(primary_key=True)
    key: str = Field(max_length=90)
    result: Optional[str] = Field(default=None, max_length=10)
    updated_at: Optional[datetime] = Field(default=None)


class ChessCoachDay(SQLModel, table=True):
    """Die Tages-Session des Coachs (seit 1.18): welche Frage im Fokus stand,
    ob die Lektion gelesen wurde, wie Schritt 1 (Widerlegung finden) jeder
    Aufgabe ausging und welche Verwertungs-Stellung dran war. Die Aufgaben
    selbst und ihr Lernstand bleiben in chess_tactic / chess_tactic_day."""

    __tablename__ = "chess_coach_day"

    day: date = Field(primary_key=True)
    focus: Optional[str] = Field(default=None, max_length=12)
    lesson_seen: bool = Field(default=False)
    # JSON {key: "good" | "bad" | "revealed" | "skipped"}
    refutes: Optional[str] = Field(default=None, sa_column=Column(Text))
    convert_key: Optional[str] = Field(default=None, max_length=100)
    convert_result: Optional[str] = Field(default=None, max_length=10)
    finished_at: Optional[datetime] = Field(default=None)
    updated_at: Optional[datetime] = Field(default=None)


class ChessWeekTask(SQLModel, table=True):
    """Ergebnisse der Wochen-Session (seit 1.20): "Diese Woche trainieren".
    week = erster Tag des Zeitraums (ISO). Die Aufgaben selbst sind die
    normalen chess_tactic-Zeilen aus den Partien dieses Zeitraums; hier steht
    nur, wie der erste Versuch in der Wochen-Session ausging."""

    __tablename__ = "chess_week_task"

    week: str = Field(primary_key=True, max_length=10)
    key: str = Field(primary_key=True, max_length=90)
    result: Optional[str] = Field(default=None, max_length=10)          # solved | failed
    refute_result: Optional[str] = Field(default=None, max_length=10)   # good | bad | revealed | skipped
    updated_at: Optional[datetime] = Field(default=None)


class ChessDrillTask(SQLModel, table=True):
    """Ein Motiv-Drill (seit 2.0): eine feste Serie von Aufgaben zu einem Motiv,
    etwa "Gabeln" oder "Figur eingestellt". drill = "<motiv>:<tag>:<runde>".
    Beim ersten Aufruf wird die Auswahl festgeschrieben (eine Zeile pro
    Aufgabe, result leer); hier steht dann, wie der erste Versuch ausging.
    Die Aufgaben selbst sind die normalen chess_tactic-Zeilen."""

    __tablename__ = "chess_drill_task"

    drill: str = Field(primary_key=True, max_length=40)
    key: str = Field(primary_key=True, max_length=90)
    pos: int = Field(default=0)
    result: Optional[str] = Field(default=None, max_length=10)          # solved | failed
    refute_result: Optional[str] = Field(default=None, max_length=10)   # good | bad | revealed | skipped
    updated_at: Optional[datetime] = Field(default=None)


class ChessDrillRun(SQLModel, table=True):
    """Eine abgeschlossene Runde Seh-Training (seit 2.0): wie viele Stellungen
    richtig, wie lange. Fuer den Verlauf auf der Startseite."""

    __tablename__ = "chess_drill_run"

    id: Optional[int] = Field(default=None, primary_key=True)
    day: date = Field(index=True)
    kind: str = Field(default="vision", index=True, max_length=12)
    correct: int = Field(default=0)
    total: int = Field(default=0)
    seconds: float = Field(default=0.0)
    created_at: datetime = Field(default_factory=utc_now, nullable=False)


class ChessPractice(SQLModel, table=True):
    """Uebungsstellungen jenseits der Taktik: "Gewinn verwerten" (kind=convert)
    und "Was droht?" (kind=threat). Wie bei den Aufgaben werden auch
    unbrauchbare Kandidaten mit Grund gespeichert, damit sie nicht jedes Mal
    neu gerechnet werden. Schluessel "<kind>:<Partie-uuid>#<Halbzug>"."""

    __tablename__ = "chess_practice"

    key: str = Field(primary_key=True, max_length=100)
    kind: str = Field(index=True, max_length=12)
    status: str = Field(index=True, max_length=12)  # ready | unsuitable
    reason: Optional[str] = Field(default=None, max_length=120)
    game_uuid: Optional[str] = Field(default=None, index=True, max_length=64)
    ply: Optional[int] = Field(default=None)
    url: Optional[str] = Field(default=None, max_length=300)
    played_at: Optional[datetime] = Field(default=None)
    platform: Optional[str] = Field(default=None, max_length=12)
    time_class: Optional[str] = Field(default=None, max_length=20)
    color: Optional[str] = Field(default=None, max_length=5)
    opponent: Optional[str] = Field(default=None, max_length=60)
    result: Optional[str] = Field(default=None, max_length=10)  # Ausgang der Partie
    fen: Optional[str] = Field(default=None, max_length=100)
    last_move: Optional[str] = Field(default=None, max_length=6)
    # threat: die Drohung (uci); convert: leer
    solution: Optional[str] = Field(default=None, max_length=12)
    solution_san: Optional[str] = Field(default=None, max_length=16)
    played_san: Optional[str] = Field(default=None, max_length=16)
    best_san: Optional[str] = Field(default=None, max_length=16)
    win_start: Optional[float] = Field(default=None)
    priority: Optional[float] = Field(default=None)
    attempts: int = Field(default=0)
    solved: int = Field(default=0)
    last_result: Optional[str] = Field(default=None, max_length=10)
    last_seen: Optional[date] = Field(default=None)
    prepared_at: Optional[datetime] = Field(default=None)
    updated_at: Optional[datetime] = Field(default=None)


class ChessWoodpecker(SQLModel, table=True):
    """Eine Runde der Woodpecker-Methode: derselbe Satz eigener Aufgaben,
    immer wieder, jedes Mal schneller. cycle = ein Satz, round = Durchgang."""

    __tablename__ = "chess_woodpecker"

    cycle: int = Field(primary_key=True)
    round: int = Field(primary_key=True)
    keys: str = Field(sa_column=Column(Text))  # Aufgaben-Schluessel, Leerzeichen
    results: str = Field(default="{}", sa_column=Column(Text))  # JSON key -> solved/failed
    seconds: float = Field(default=0.0)  # reine Loesezeit, vom Browser gemessen
    started_at: Optional[datetime] = Field(default=None)
    finished_at: Optional[datetime] = Field(default=None)
