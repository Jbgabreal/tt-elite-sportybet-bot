"""SQLite ledger for tickets, scorelines, kill-switch, and duplicate locks."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

# Scoreline may arrive slightly before wall-clock kickoff; still require it not
# come from an earlier same-day rematch.
_SCORELINE_KICKOFF_TOLERANCE = timedelta(minutes=5)
_ACCA_BLOCK_POST_KICKOFF_MINUTES = 20.0
# PongData fallback: don't expect a missing result until this long after kickoff.
_SETTLE_EXPECT_AFTER_KICKOFF = timedelta(minutes=20)
_PREKICKOFF_SCAN_LEG_RESET_DATE = "2026-12-15"
_PREKICKOFF_SCAN_LEG_RESET_META = "scan_legs_prekickoff_reset_2026_12_15"


def _utc_now() -> str:
    from tt_elite_bot.clock import now_utc

    return now_utc().isoformat()


def _today() -> str:
    from tt_elite_bot.clock import now as clock_now

    return clock_now().date().isoformat()


def _site_day(settings: Any = None) -> str:
    """America/Toronto (site) calendar day; falls back to local date."""
    try:
        from tt_elite_bot.notifier import site_session_date

        return site_session_date(settings)
    except Exception:
        return _today()


# Polish letters NFKD does not fold (notably ł/Ł). Keep in sync with h2h._POLISH_FOLD.
_POLISH_FOLD = str.maketrans(
    {
        "ł": "l",
        "Ł": "l",
        "ą": "a",
        "Ą": "a",
        "ć": "c",
        "Ć": "c",
        "ę": "e",
        "Ę": "e",
        "ń": "n",
        "Ń": "n",
        "ó": "o",
        "Ó": "o",
        "ś": "s",
        "Ś": "s",
        "ź": "z",
        "Ź": "z",
        "ż": "z",
        "Ż": "z",
    }
)


def _canonical_player_tokens(name: str) -> tuple[str, ...]:
    """
    Alphabetic name tokens after diacritic fold (order preserved).

    ``\"Krolak, Arkadiusz\"`` → ``(\"krolak\", \"arkadiusz\")``.
    ``\"Arkadiusz Krolak\"`` → ``(\"arkadiusz\", \"krolak\")``.
    ``\"Królak, Arkadiusz\"`` / ``\"Łukaszewski\"`` fold ł/Ł and accents.
    """
    translated = (name or "").translate(_POLISH_FOLD)
    normalized = unicodedata.normalize("NFKD", translated)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return tuple(re.findall(r"[a-z]+", ascii_only))


def _canonical_player_key(name: str) -> tuple[str, ...]:
    """
    Order-independent player identity key.

    ``\"Krolak, Arkadiusz\"``, ``\"Arkadiusz Krolak\"``, and ``\"Królak, Arkadiusz\"``
    all become ``(\"arkadiusz\", \"krolak\")``.
    """
    return tuple(sorted(_canonical_player_tokens(name)))


def _player_keys_equal(left: str, right: str) -> bool:
    """True when two display names share the same canonical token key."""
    a = _canonical_player_key(left)
    b = _canonical_player_key(right)
    return bool(a) and a == b


def _pair_key(player_a: str, player_b: str) -> Optional[frozenset[tuple[str, ...]]]:
    """Unordered canonical pair key, or None if either name is empty."""
    a = _canonical_player_key(player_a)
    b = _canonical_player_key(player_b)
    if not a or not b:
        return None
    return frozenset({a, b})


def _row_get(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """Read a key from dict or ``sqlite3.Row`` (which lacks ``.get``)."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _scoreline_match_identity(
    row: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[int, int]]:
    """
    Identity for mirror PongData rows of the same match.

    Same canonical winner + same sorted (score_a, score_b) means ``3-2`` and
    ``2-3`` mirrors collapse to one result.
    """
    winner_key = _canonical_player_key(str(_row_get(row, "winner") or ""))
    scores = tuple(
        sorted((int(row["score_a"]), int(row["score_b"])))
    )
    return (winner_key, scores)  # type: ignore[return-value]


def _dedupe_mirror_scorelines(
    rows: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Keep one representative per (winner, sorted scores) match identity."""
    by_id: dict[tuple[tuple[str, ...], tuple[int, int]], Mapping[str, Any]] = {}
    for row in rows:
        identity = _scoreline_match_identity(row)
        # Prefer the first-seen row; mirrors are equivalent for settlement.
        by_id.setdefault(identity, row)
    return list(by_id.values())


def _parse_iso_timestamp(value: Optional[str]) -> Optional[datetime]:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _kickoff_not_before(
    start_time: Optional[str],
    *,
    session_date: Optional[str] = None,
    settings: Any = None,
) -> Optional[datetime]:
    """Earliest UTC instant a scoreline may settle this leg (kickoff − tolerance)."""
    text = (start_time or "").strip()
    if not text:
        return None
    try:
        from tt_elite_bot.notifier import kickoff_in_site_tz

        on_date = None
        if session_date:
            try:
                on_date = date.fromisoformat(str(session_date)[:10])
            except ValueError:
                on_date = None
        kickoff = kickoff_in_site_tz(
            text, on_date=on_date, settings=settings
        )
    except Exception:
        kickoff = None
    if kickoff is None:
        return None
    return (kickoff - _SCORELINE_KICKOFF_TOLERANCE).astimezone(timezone.utc)


def acca_block_expires_at(
    start_time: Optional[str],
    *,
    buffer_minutes: float = _ACCA_BLOCK_POST_KICKOFF_MINUTES,
    settings: Any = None,
) -> Optional[str]:
    """ISO expiry for an acca leg block: kickoff + buffer (UTC)."""
    try:
        from tt_elite_bot.notifier import kickoff_in_site_tz

        kickoff = kickoff_in_site_tz(start_time, settings=settings)
    except Exception:
        kickoff = None
    if kickoff is None:
        return None
    return (
        kickoff + timedelta(minutes=float(buffer_minutes))
    ).astimezone(timezone.utc).isoformat()


def _scoreline_event_time(row: Mapping[str, Any]) -> Optional[datetime]:
    """Best stable event time: match_time, then first_seen_at (never scrape overwrite)."""
    for key in ("match_time", "first_seen_at"):
        ts = _parse_iso_timestamp(str(_row_get(row, key) or ""))
        if ts is not None:
            return ts
    return None


def _pick_scoreline_for_leg(
    candidates: Sequence[Mapping[str, Any]],
    *,
    created_at: Optional[str] = None,
    not_before: Optional[datetime] = None,
) -> Optional[Mapping[str, Any]]:
    """
    Choose a scoreline for a scan/ticket leg among same-day pair matches.

    Mirror rows of one match are collapsed. Candidates whose event time
    (``match_time`` / ``first_seen_at``) is before ``not_before`` (kickoff −
    tolerance) or before ``created_at`` are ignored — never reuse an earlier
    same-pair rematch.

    Among remaining rows, take the **first** match by real page order
    (``match_order``) then event time — not by closeness to the kickoff floor.
    Ambiguous ties (same order/time, different identities) refuse to settle.
    """
    unique = _dedupe_mirror_scorelines(candidates)
    if not unique:
        return None

    created = _parse_iso_timestamp(created_at)
    floor = not_before
    if created is not None:
        floor = created if floor is None else max(floor, created)

    eligible: list[Mapping[str, Any]] = []
    for row in unique:
        event_ts = _scoreline_event_time(row)
        if event_ts is None:
            # Legacy rows without first_seen_at: fall back to settled_at once.
            event_ts = _parse_iso_timestamp(str(_row_get(row, "settled_at") or ""))
        if event_ts is None:
            continue
        if floor is not None and event_ts < floor:
            continue
        eligible.append(row)
    if not eligible:
        return None
    if len(eligible) == 1:
        return eligible[0]

    def _sort_key(row: Mapping[str, Any]) -> tuple[int, datetime]:
        raw_order = _row_get(row, "match_order")
        try:
            order = int(raw_order) if raw_order is not None else 10**9
        except (TypeError, ValueError):
            order = 10**9
        ts = _scoreline_event_time(row) or _parse_iso_timestamp(
            str(_row_get(row, "settled_at") or "")
        )
        if ts is None:
            ts = datetime.max.replace(tzinfo=timezone.utc)
        return (order, ts)

    ordered = sorted(eligible, key=_sort_key)
    best = ordered[0]
    best_key = _sort_key(best)
    ties = [row for row in ordered if _sort_key(row) == best_key]
    if len(ties) > 1:
        # Same order/time but different match identities → ambiguous.
        identities = {_scoreline_match_identity(row) for row in ties}
        if len(identities) > 1:
            return None
    return best


def _outcome_from_scoreline(
    *,
    selection: str,
    winner: str,
) -> Optional[str]:
    """Return WON/LOST by canonical selection vs winner; None if unusable."""
    sel_key = _canonical_player_key(selection)
    win_key = _canonical_player_key(winner)
    if not sel_key or not win_key:
        return None
    return "WON" if sel_key == win_key else "LOST"


def _final_score_for_leg(
    *,
    leg_player_a: str,
    leg_player_b: str,
    score: Mapping[str, Any],
) -> str:
    """
    Format ``final_score`` from the scan/ticket leg's player_a/player_b view.

    Falls back to the scoreline's native ``score_a-score_b`` if orientation
    cannot be resolved.
    """
    score_a = int(score["score_a"])
    score_b = int(score["score_b"])
    sa = _canonical_player_key(str(_row_get(score, "player_a") or ""))
    sb = _canonical_player_key(str(_row_get(score, "player_b") or ""))
    la = _canonical_player_key(leg_player_a)
    lb = _canonical_player_key(leg_player_b)
    if la and lb and sa and sb:
        if la == sa and lb == sb:
            return f"{score_a}-{score_b}"
        if la == sb and lb == sa:
            return f"{score_b}-{score_a}"
    return f"{score_a}-{score_b}"


@dataclass(frozen=True)
class SettledTicket:
    ticket_id: str
    booking_code: Optional[str]
    total_odds: float
    stake_ngn: float
    result: str  # win | loss | void
    placed_at: str
    settled_at: str
    legs_json: str


@dataclass(frozen=True)
class LegScoreline:
    match_id: str
    player_a: str
    player_b: str
    winner: str
    score_a: int
    score_b: int
    session_date: str
    settled_at: str


@dataclass(frozen=True)
class PlayerSessionFlag:
    player: str
    session_date: str
    flag: str  # swept_0_3 | hot | cold | same_day_form
    reason: str
    weight: float


@dataclass(frozen=True)
class SameDayFormRecord:
    """Cached player-level same-day W–L (from PongData player matches)."""

    player: str
    wins: int
    losses: int
    status: str  # verified | unknown
    session_date: str

    @property
    def net(self) -> int:
        return self.wins - self.losses

    @property
    def meetings(self) -> int:
        return self.wins + self.losses


class Ledger:
    """Persistent store for risk state and session learning (customer-scoped)."""

    def __init__(
        self, db_path: Path | str, *, customer_id: str = "owner"
    ) -> None:
        from tt_elite_bot.customer import validate_customer_id

        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.customer_id = validate_customer_id(customer_id)
        self._init_schema()

    @property
    def _cid(self) -> str:
        return self.customer_id

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (customer_id, key)
                );

                CREATE TABLE IF NOT EXISTS tickets (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    ticket_id TEXT NOT NULL,
                    booking_code TEXT,
                    total_odds REAL NOT NULL,
                    stake_ngn REAL NOT NULL,
                    result TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    placed_at TEXT NOT NULL,
                    settled_at TEXT,
                    legs_json TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    PRIMARY KEY (customer_id, ticket_id)
                );

                CREATE TABLE IF NOT EXISTS leg_scorelines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    match_id TEXT NOT NULL,
                    player_a TEXT NOT NULL,
                    player_b TEXT NOT NULL,
                    winner TEXT NOT NULL,
                    score_a INTEGER NOT NULL,
                    score_b INTEGER NOT NULL,
                    session_date TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    UNIQUE(customer_id, match_id, session_date)
                );

                CREATE TABLE IF NOT EXISTS player_session_flags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    player TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    flag TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    created_at TEXT NOT NULL,
                    UNIQUE(customer_id, player, session_date, flag)
                );

                CREATE TABLE IF NOT EXISTS duplicate_locks (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    lock_key TEXT NOT NULL,
                    match_ids_json TEXT NOT NULL,
                    start_time TEXT,
                    created_at TEXT NOT NULL,
                    ticket_id TEXT,
                    PRIMARY KEY (customer_id, lock_key)
                );

                CREATE TABLE IF NOT EXISTS daily_stats (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    day TEXT NOT NULL,
                    bets_count INTEGER NOT NULL DEFAULT 0,
                    loss_ngn REAL NOT NULL DEFAULT 0,
                    stake_ngn REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (customer_id, day)
                );

                CREATE TABLE IF NOT EXISTS dashboard_settings (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (customer_id, key)
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT 'info',
                    category TEXT NOT NULL DEFAULT 'general',
                    message TEXT NOT NULL,
                    payload_json TEXT
                );

                CREATE TABLE IF NOT EXISTS scan_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    booking_codes_json TEXT,
                    tickets_json TEXT,
                    watch_json TEXT,
                    clean_json TEXT,
                    rejected_json TEXT,
                    source TEXT
                );

                CREATE TABLE IF NOT EXISTS prematch_odds (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    game_id TEXT NOT NULL,
                    side_key TEXT NOT NULL,
                    side_index INTEGER NOT NULL DEFAULT 0,
                    selection TEXT NOT NULL DEFAULT '',
                    earliest_odds REAL NOT NULL,
                    latest_odds REAL NOT NULL,
                    session_date TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (customer_id, game_id, side_key, session_date)
                );

                CREATE TABLE IF NOT EXISTS scan_legs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    scan_id INTEGER,
                    created_at TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    match_id TEXT NOT NULL,
                    game_id TEXT,
                    player_a TEXT NOT NULL,
                    player_b TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    side_index INTEGER NOT NULL DEFAULT 0,
                    start_time TEXT,
                    scan_odds REAL NOT NULL,
                    status TEXT NOT NULL,
                    rejection_reason TEXT,
                    h2h_summary TEXT,
                    h2h_win_rate REAL,
                    h2h_meetings INTEGER,
                    same_day_wins INTEGER,
                    same_day_losses INTEGER,
                    same_day_net INTEGER,
                    same_day_status TEXT,
                    opp_same_day_wins INTEGER,
                    opp_same_day_losses INTEGER,
                    opp_same_day_net INTEGER,
                    opp_same_day_status TEXT,
                    fade_cold_opp INTEGER NOT NULL DEFAULT 0,
                    outcome TEXT,
                    final_score TEXT,
                    settled_at TEXT,
                    UNIQUE(customer_id, session_date, match_id, selection, scan_odds, status)
                );

                CREATE TABLE IF NOT EXISTS same_day_form (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    player TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    losses INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'unknown',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (customer_id, player, session_date)
                );

                CREATE TABLE IF NOT EXISTS leg_blocklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    session_date TEXT NOT NULL,
                    match_key TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    UNIQUE(customer_id, session_date, match_key, source)
                );

                CREATE TABLE IF NOT EXISTS failed_combos (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    signature TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (customer_id, signature, session_date)
                );

                CREATE TABLE IF NOT EXISTS clean_leg_alerts (
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    session_date TEXT NOT NULL,
                    alert_key TEXT NOT NULL,
                    selection TEXT NOT NULL DEFAULT '',
                    last_odds REAL NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    last_sent_at TEXT,
                    PRIMARY KEY (customer_id, session_date, alert_key)
                );

                -- Multi-user-ready reconciliation (additive; does not settle tickets).
                CREATE TABLE IF NOT EXISTS reconciliation_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    match_tier TEXT NOT NULL,
                    sportybet_ticket_id TEXT,
                    booking_code TEXT,
                    composite_key TEXT NOT NULL,
                    local_ticket_id TEXT,
                    state TEXT NOT NULL DEFAULT 'reconciliation_pending',
                    open_bets_status TEXT,
                    history_status TEXT,
                    open_bets_payload_json TEXT,
                    history_payload_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved_at TEXT,
                    UNIQUE(customer_id, composite_key, state)
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL DEFAULT 'owner',
                    event_type TEXT NOT NULL,
                    subject_key TEXT,
                    message TEXT NOT NULL,
                    payload_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_recon_pending
                    ON reconciliation_observations(customer_id, state);
                CREATE INDEX IF NOT EXISTS idx_audit_customer
                    ON audit_events(customer_id, created_at);
                """
            )
            self._ensure_column(conn, "scan_history", "clean_json", "TEXT")
            self._ensure_column(conn, "scan_history", "rejected_json", "TEXT")
            self._ensure_column(conn, "scan_history", "source", "TEXT")
            self._ensure_column(conn, "tickets", "scan_odds", "REAL")
            self._ensure_column(conn, "tickets", "booking_odds", "REAL")
            self._ensure_column(conn, "tickets", "odds_drift", "REAL")
            self._ensure_column(conn, "tickets", "mode", "TEXT")
            self._ensure_column(conn, "tickets", "outcome", "TEXT")
            self._ensure_column(conn, "tickets", "bet_type", "TEXT")
            # Forensic fade-cold-opp columns (idempotent upgrade for older DBs).
            self._ensure_column(conn, "scan_legs", "opp_same_day_wins", "INTEGER")
            self._ensure_column(conn, "scan_legs", "opp_same_day_losses", "INTEGER")
            self._ensure_column(conn, "scan_legs", "opp_same_day_net", "INTEGER")
            self._ensure_column(conn, "scan_legs", "opp_same_day_status", "TEXT")
            self._ensure_column(
                conn, "scan_legs", "fade_cold_opp", "INTEGER NOT NULL DEFAULT 0"
            )
            # Bet-type-aware blocklist (single vs acca). Legacy rows have NULL.
            self._ensure_column(conn, "leg_blocklist", "bet_type", "TEXT")
            # Multi-tournament tagging (TT Elite + International TT Cup).
            self._ensure_column(conn, "scan_legs", "tournament_id", "TEXT")
            self._ensure_column(conn, "scan_legs", "tournament_name", "TEXT")
            self._ensure_column(conn, "tickets", "tournament_id", "TEXT")
            self._ensure_column(conn, "tickets", "tournament_name", "TEXT")
            # SportyBet numeric Ticket Details ID (not the booking/share code).
            self._ensure_column(conn, "tickets", "sportybet_ticket_id", "TEXT")
            # Stable scoreline identity: first_seen_at never overwritten on re-scrape.
            self._ensure_column(conn, "leg_scorelines", "first_seen_at", "TEXT")
            self._ensure_column(conn, "leg_scorelines", "match_order", "INTEGER")
            self._ensure_column(conn, "leg_scorelines", "match_time", "TEXT")
            # Customer isolation: backup + add customer_id + rebuild PKs (idempotent).
            from tt_elite_bot.ledger_customer_migration import (
                apply_customer_isolation_v1,
            )

            apply_customer_isolation_v1(conn, self.db_path)
            from tt_elite_bot.customer_lifecycle import (
                apply_customer_lifecycle_v1,
                apply_owner_review_flags_v1,
            )

            apply_customer_lifecycle_v1(conn, self.db_path)
            owner_flags = apply_owner_review_flags_v1(conn, self.db_path)
            if owner_flags:
                # Same-connection audit — avoid nested _conn during _init_db.
                # Never logs secrets; customer_id + flag values only.
                try:
                    cid = str(owner_flags.get("customer_id") or "owner")
                    conn.execute(
                        """
                        INSERT INTO audit_events(
                            customer_id, event_type, subject_key, message,
                            payload_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cid,
                            "system.owner_review_flags_migration",
                            cid,
                            "Backfilled owner stake_reviewed/guard_reviewed "
                            "for active install",
                            json.dumps(dict(owner_flags), default=str),
                            _utc_now(),
                        ),
                    )
                except Exception:
                    logger.exception(
                        "Failed to record owner review-flags migration audit"
                    )
            self._backfill_tournament_tags(conn)
            self._backfill_scoreline_first_seen(conn)
            self._clear_sportybet_ticket_ids_matching_leg_game_ids(conn)

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection, table: str, column: str, decl: str
    ) -> None:
        cols = {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    @staticmethod
    def _backfill_tournament_tags(conn: sqlite3.Connection) -> None:
        """Tag legacy rows as TT Elite Series (pre-multi-tournament era)."""
        from tt_elite_bot.tournaments import (
            TOURNAMENT_TT_ELITE,
            tournament_name_for,
        )

        elite_id = TOURNAMENT_TT_ELITE
        elite_name = tournament_name_for(elite_id)
        conn.execute(
            """
            UPDATE scan_legs
            SET tournament_id = ?, tournament_name = ?
            WHERE tournament_id IS NULL OR TRIM(tournament_id) = ''
            """,
            (elite_id, elite_name),
        )
        conn.execute(
            """
            UPDATE tickets
            SET tournament_id = ?, tournament_name = ?
            WHERE tournament_id IS NULL OR TRIM(tournament_id) = ''
            """,
            (elite_id, elite_name),
        )

    @staticmethod
    def _backfill_scoreline_first_seen(conn: sqlite3.Connection) -> None:
        """Seed first_seen_at from settled_at for legacy scoreline rows."""
        cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(leg_scorelines)").fetchall()
        }
        if "first_seen_at" not in cols:
            return
        conn.execute(
            """
            UPDATE leg_scorelines
            SET first_seen_at = settled_at
            WHERE first_seen_at IS NULL OR TRIM(first_seen_at) = ''
            """
        )

    @staticmethod
    def _clear_sportybet_ticket_ids_matching_leg_game_ids(
        conn: sqlite3.Connection,
    ) -> None:
        """
        One-time cleanup: NULL ``sportybet_ticket_id`` when it equals a leg
        fixture/game id (bad post-place capture from listing ``ID: NNNN``).
        """
        cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(tickets)").fetchall()
        }
        if "sportybet_ticket_id" not in cols:
            return
        from tt_elite_bot.bet_history import game_id_from_leg_payload

        rows = conn.execute(
            """
            SELECT ticket_id, sportybet_ticket_id, legs_json
            FROM tickets
            WHERE sportybet_ticket_id IS NOT NULL
              AND TRIM(sportybet_ticket_id) != ''
            """
        ).fetchall()
        cleared = 0
        for row in rows:
            sb = str(row["sportybet_ticket_id"] or "").strip()
            if not sb:
                continue
            try:
                legs = json.loads(row["legs_json"] or "[]")
            except Exception:
                legs = []
            game_ids: set[str] = set()
            for leg in legs if isinstance(legs, list) else []:
                if not isinstance(leg, dict):
                    continue
                gid = game_id_from_leg_payload(leg)
                if gid:
                    game_ids.add(gid)
            if sb in game_ids:
                conn.execute(
                    """
                    UPDATE tickets
                    SET sportybet_ticket_id = NULL
                    WHERE ticket_id = ?
                    """,
                    (row["ticket_id"],),
                )
                cleared += 1
        if cleared:
            logger.info(
                "Cleared %d sportybet_ticket_id values that matched leg game ids",
                cleared,
            )

    # --- meta / kill switch / consecutive losses ---

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE customer_id = ? AND key = ?",
                (self.customer_id, key),
            ).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO meta(customer_id, key, value) VALUES(?, ?, ?) "
                "ON CONFLICT(customer_id, key) DO UPDATE SET value = excluded.value",
                (self.customer_id, key, value),
            )

    def is_kill_switch_active(self) -> bool:
        return self.get_meta("kill_switch", "0") == "1"

    def activate_kill_switch(self, reason: str = "5 consecutive losses") -> None:
        self.set_meta("kill_switch", "1")
        self.set_meta("kill_switch_reason", reason)
        self.set_meta("kill_switch_at", _utc_now())

    def reset_kill_switch(self) -> None:
        self.set_meta("kill_switch", "0")
        self.set_meta("kill_switch_reason", "")
        self.set_meta("consecutive_losses", "0")

    def get_consecutive_losses(self) -> int:
        raw = self.get_meta("consecutive_losses", "0") or "0"
        return int(raw)

    def set_consecutive_losses(self, count: int) -> None:
        self.set_meta("consecutive_losses", str(max(0, count)))

    def sync_delta_recovery_from_settled_tickets(
        self, *, limit: int = 200
    ) -> int:
        """
        Apply Model A delta recovery for settled delta-owned tickets.

        Idempotent: already-processed ticket ids are skipped. Used after
        SportyBet / PongData bulk settlement paths that bypass
        ``Guardrails.on_ticket_settled``.
        """
        from tt_elite_bot.delta_recovery import DeltaRecoveryStore

        store = DeltaRecoveryStore(self)
        applied = 0
        for row in self.list_tickets(limit=limit):
            if str(row.get("status") or "").lower() != "settled":
                continue
            tid = str(row.get("ticket_id") or "").strip()
            if not tid or not store.is_owned_ticket(tid):
                continue
            if store.is_processed(tid):
                continue
            result = str(row.get("result") or "").strip().lower()
            if result not in {"win", "loss", "void"}:
                continue
            ok, _ = store.apply_settlement(
                ticket_id=tid,
                result=result,
                stake_ngn=float(row.get("stake_ngn") or 0.0),
                require_owned=True,
            )
            if ok:
                applied += 1
        return applied

    def has_open_tickets(self, *, limit: int = 500) -> bool:
        """True when this customer has any ledger ticket still status=open."""
        for row in self.list_tickets(limit=limit):
            if str(row.get("status") or "").lower() == "open":
                return True
        return False

    # --- tickets ---

    def record_open_ticket(
        self,
        ticket_id: str,
        *,
        booking_code: Optional[str],
        total_odds: float,
        stake_ngn: float,
        legs: list[dict[str, Any]],
        session_date: Optional[str] = None,
        scan_odds: Optional[float] = None,
        booking_odds: Optional[float] = None,
        mode: str = "dry_run",
        bet_type: Optional[str] = None,
        tournament_id: Optional[str] = None,
        tournament_name: Optional[str] = None,
        sportybet_ticket_id: Optional[str] = None,
    ) -> None:
        """
        Persist a booked / paper / live ticket.

        ``scan_odds`` = strategy total at scan time; ``booking_odds`` = SportyBet
        slip total at Book a Bet. Drift = booking - scan when both present.
        ``bet_type`` is ``single`` or ``acca`` (defaults from leg count).
        ``sportybet_ticket_id`` is the numeric Ticket Details ID when known.
        """
        from tt_elite_bot.tournaments import (
            TOURNAMENT_TT_ELITE,
            tag_from_tournament_ids,
            tournament_name_for,
        )

        book = float(booking_odds) if booking_odds is not None else float(total_odds)
        scan = float(scan_odds) if scan_odds is not None else float(total_odds)
        drift = round(book - scan, 4)
        kind = (bet_type or "").strip().lower()
        if not kind:
            kind = "single" if len(legs) == 1 else "acca"
        tid = (tournament_id or "").strip()
        tname = (tournament_name or "").strip()
        if not tid:
            tid, tname = tag_from_tournament_ids(
                [leg.get("tournament_id") for leg in legs]
            )
        if not tname:
            tname = tournament_name_for(tid or TOURNAMENT_TT_ELITE)
        sb_tid = str(sportybet_ticket_id or "").strip() or None
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO tickets(
                    customer_id, ticket_id, booking_code, total_odds, stake_ngn, result,
                    status, placed_at, settled_at, legs_json, session_date,
                    scan_odds, booking_odds, odds_drift, mode, outcome, bet_type,
                    tournament_id, tournament_name, sportybet_ticket_id
                ) VALUES (?, ?, ?, ?, ?, NULL, 'open', ?, NULL, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    self.customer_id,
                    ticket_id,
                    booking_code,
                    total_odds,
                    stake_ngn,
                    _utc_now(),
                    json.dumps(legs),
                    session_date or _today(),
                    scan,
                    book,
                    drift,
                    mode,
                    kind,
                    tid or TOURNAMENT_TT_ELITE,
                    tname,
                    sb_tid,
                ),
            )

    def set_sportybet_ticket_id(
        self, ticket_id: str, sportybet_ticket_id: str
    ) -> bool:
        """Persist SportyBet numeric Ticket Details ID on a local ticket."""
        tid = (ticket_id or "").strip()
        sb = str(sportybet_ticket_id or "").strip()
        if not tid or not sb:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE tickets
                SET sportybet_ticket_id = ?
                WHERE customer_id = ? AND ticket_id = ?
                """,
                (sb, self.customer_id, tid),
            )
            return int(cur.rowcount or 0) > 0

    def get_ticket_mode(self, ticket_id: str) -> Optional[str]:
        """Return the ticket ``mode`` (live / dry_run / paper / test_single)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT mode FROM tickets WHERE customer_id = ? AND ticket_id = ?",
                (self.customer_id, ticket_id),
            ).fetchone()
            if not row:
                return None
            keys = row.keys()
            if "mode" not in keys:
                return None
            return (row["mode"] or "").strip() or None

    def settle_ticket(self, ticket_id: str, result: str) -> SettledTicket:
        if result not in {"win", "loss", "void"}:
            raise ValueError(f"Invalid result: {result}")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE customer_id = ? AND ticket_id = ?",
                (self.customer_id, ticket_id),
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown ticket: {ticket_id}")
            settled_at = _utc_now()
            conn.execute(
                """
                UPDATE tickets
                SET result = ?, status = 'settled', settled_at = ?
                WHERE customer_id = ? AND ticket_id = ?
                """,
                (result, settled_at, self.customer_id, ticket_id),
            )
            return SettledTicket(
                ticket_id=row["ticket_id"],
                booking_code=row["booking_code"],
                total_odds=row["total_odds"],
                stake_ngn=row["stake_ngn"],
                result=result,
                placed_at=row["placed_at"],
                settled_at=settled_at,
                legs_json=row["legs_json"],
            )

    def apply_settlement_to_streak(
        self, result: str, max_consecutive_losses: int
    ) -> tuple[int, bool]:
        """Update consecutive-loss streak. Returns (streak, kill_switch_tripped)."""
        if result == "void":
            return self.get_consecutive_losses(), self.is_kill_switch_active()
        if result == "win":
            self.set_consecutive_losses(0)
            return 0, False
        streak = self.get_consecutive_losses() + 1
        self.set_consecutive_losses(streak)
        tripped = streak >= max_consecutive_losses
        if tripped:
            self.activate_kill_switch(
                reason=f"{streak} consecutive losses (limit {max_consecutive_losses})"
            )
        return streak, tripped

    # --- daily stats ---

    def _ensure_daily(self, conn: sqlite3.Connection, day: Optional[str] = None) -> str:
        day = day or _site_day()
        conn.execute(
            "INSERT OR IGNORE INTO daily_stats("
            "customer_id, day, bets_count, loss_ngn, stake_ngn) "
            "VALUES (?, ?, 0, 0, 0)",
            (self.customer_id, day),
        )
        return day

    def get_daily_stats(self, day: Optional[str] = None) -> dict[str, float | int | str]:
        day = day or _site_day()
        with self._conn() as conn:
            self._ensure_daily(conn, day)
            row = conn.execute(
                "SELECT * FROM daily_stats WHERE customer_id = ? AND day = ?",
                (self.customer_id, day),
            ).fetchone()
            return {
                "day": row["day"],
                "bets_count": int(row["bets_count"]),
                "loss_ngn": float(row["loss_ngn"]),
                "stake_ngn": float(row["stake_ngn"]),
            }

    def increment_daily_bet(self, stake_ngn: float, day: Optional[str] = None) -> None:
        with self._conn() as conn:
            day = self._ensure_daily(conn, day or _site_day())
            conn.execute(
                """
                UPDATE daily_stats
                SET bets_count = bets_count + 1,
                    stake_ngn = stake_ngn + ?
                WHERE customer_id = ? AND day = ?
                """,
                (stake_ngn, self.customer_id, day),
            )

    def add_daily_loss(self, loss_ngn: float, day: Optional[str] = None) -> None:
        with self._conn() as conn:
            day = self._ensure_daily(conn, day or _site_day())
            conn.execute(
                """
                UPDATE daily_stats
                SET loss_ngn = loss_ngn + ?
                WHERE customer_id = ? AND day = ?
                """,
                (loss_ngn, self.customer_id, day),
            )

    # --- start-of-day balance / daily limit flags (America/Toronto day) ---

    def _sod_balance_meta_key(self, day: str) -> str:
        return f"start_of_day_balance:{day}"

    def note_balance_observation(
        self,
        balance_ngn: float,
        *,
        day: Optional[str] = None,
        settings: Any = None,
    ) -> Optional[float]:
        """
        Record the first successful balance read for ``day`` as start-of-day.

        Day defaults to the site calendar date (America/Toronto). Later reads
        do not overwrite. Returns the stored SoD balance (existing or new).
        """
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date(settings)
        existing = self.get_start_of_day_balance(day=day)
        if existing is not None:
            return existing
        try:
            value = float(balance_ngn)
        except (TypeError, ValueError):
            return None
        if value < 0:
            return None
        self.set_meta(self._sod_balance_meta_key(day), f"{value:.4f}")
        self.set_meta(f"start_of_day_balance_at:{day}", _utc_now())
        return value

    def get_start_of_day_balance(self, day: Optional[str] = None) -> Optional[float]:
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date()
        raw = self.get_meta(self._sod_balance_meta_key(day))
        if raw is None or str(raw).strip() == "":
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def day_settled_pnl(self, day: Optional[str] = None) -> float:
        """
        Realised P&L from bot tickets settled on ``day`` (site session date).

        Kept as a secondary signal; profit-target gating uses balance delta
        vs start-of-day balance when available.
        """
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date()
        total = 0.0
        for ticket in self.list_tickets(limit=500):
            if str(ticket.get("session_date") or "") != day:
                continue
            if str(ticket.get("status") or "") != "settled":
                continue
            result = str(ticket.get("result") or "").lower()
            stake = float(ticket.get("stake_ngn") or 0)
            odds = float(ticket.get("total_odds") or 0)
            if result == "win":
                total += stake * (odds - 1.0)
            elif result == "loss":
                total -= stake
            # void / push: 0
        return total

    def is_sportybet_daily_limit_hit(self, day: Optional[str] = None) -> bool:
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date()
        return self.get_meta(f"sportybet_daily_limit:{day}", "0") == "1"

    def mark_sportybet_daily_limit(
        self, *, day: Optional[str] = None, detail: str = ""
    ) -> bool:
        """
        Mark SportyBet's daily/account limit as hit for ``day``.

        Returns True when this is the first mark today (caller should alert).
        """
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date()
        key = f"sportybet_daily_limit:{day}"
        first = self.get_meta(key, "0") != "1"
        self.set_meta(key, "1")
        if detail:
            self.set_meta(f"sportybet_daily_limit_detail:{day}", detail[:500])
        self.set_meta(f"sportybet_daily_limit_at:{day}", _utc_now())
        return first

    def claim_once_per_day_alert(
        self, kind: str, *, day: Optional[str] = None
    ) -> bool:
        """Return True once per ``kind`` per site day (caller should send alert)."""
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date()
        key = f"once_alert:{kind}:{day}"
        if self.get_meta(key, "0") == "1":
            return False
        self.set_meta(key, "1")
        return True

    def daily_progress(
        self,
        *,
        balance_ngn: Optional[float] = None,
        settings: Any = None,
    ) -> dict[str, Any]:
        """Dashboard payload for daily bet count + profit-target progress."""
        from tt_elite_bot.notifier import site_session_date

        day = site_session_date(settings)
        stats = self.get_daily_stats(day=day)
        sod = self.get_start_of_day_balance(day=day)
        pct = float(getattr(settings, "daily_profit_target_pct", 0) or 0) if settings else 0.0
        ngn = float(getattr(settings, "daily_profit_target_ngn", 0) or 0) if settings else 0.0
        max_bets = int(getattr(settings, "max_daily_bets", 0) or 0) if settings else 0
        profit = None
        if sod is not None and balance_ngn is not None:
            profit = float(balance_ngn) - float(sod)
        target_ngn = None
        targets: list[float] = []
        if sod is not None and pct > 0:
            targets.append(float(sod) * pct)
        if ngn > 0:
            targets.append(ngn)
        if targets:
            target_ngn = min(targets)
        reached = bool(
            target_ngn is not None
            and profit is not None
            and profit + 1e-9 >= target_ngn
        )
        return {
            "day": day,
            "bets_count": int(stats["bets_count"]),
            "max_daily_bets": max_bets,
            "bets_unlimited": max_bets <= 0,
            "start_of_day_balance_ngn": sod,
            "current_balance_ngn": balance_ngn,
            "day_profit_ngn": profit,
            "day_settled_pnl_ngn": self.day_settled_pnl(day=day),
            "daily_profit_target_pct": pct,
            "daily_profit_target_ngn": ngn,
            "effective_profit_target_ngn": target_ngn,
            "profit_target_reached": reached,
            "sportybet_daily_limit_hit": self.is_sportybet_daily_limit_hit(day=day),
        }

    # --- duplicate locks ---

    @staticmethod
    def make_lock_key(
        match_ids: list[str] | list[tuple[str, str]],
        start_time: Optional[str] = None,
        *,
        bet_type: Optional[str] = None,
    ) -> str:
        parts: list[str] = []
        for item in match_ids:
            if isinstance(item, tuple):
                a, b = sorted((item[0].lower().strip(), item[1].lower().strip()))
                parts.append(f"{a}|{b}")
            else:
                parts.append(str(item).strip().lower())
        parts = sorted(parts)
        base = "+".join(parts)
        if start_time:
            base = f"{base}@{start_time}"
        kind = (bet_type or "").strip().lower()
        if kind:
            return f"{kind}:{base}"
        return base

    def has_duplicate_lock(self, lock_key: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM duplicate_locks WHERE customer_id = ? AND lock_key = ?",
                (self.customer_id, lock_key),
            ).fetchone()
            return row is not None

    def acquire_duplicate_lock(
        self,
        lock_key: str,
        *,
        match_ids: list[str],
        start_time: Optional[str] = None,
        ticket_id: Optional[str] = None,
    ) -> bool:
        """Return True if lock acquired, False if already locked."""
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT 1 FROM duplicate_locks "
                "WHERE customer_id = ? AND lock_key = ?",
                (self.customer_id, lock_key),
            ).fetchone()
            if existing:
                return False
            conn.execute(
                """
                INSERT INTO duplicate_locks(
                    customer_id, lock_key, match_ids_json, start_time,
                    created_at, ticket_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    self.customer_id,
                    lock_key,
                    json.dumps(match_ids),
                    start_time,
                    _utc_now(),
                    ticket_id,
                ),
            )
            return True

    def release_duplicate_lock(self, ticket_id: str) -> int:
        """
        Release every duplicate_locks row acquired for ``ticket_id``.

        Returns the number of rows deleted. Safe to call when none exist.
        Never call this after a Place Bet click — a bet may really have gone through.
        """
        if not ticket_id:
            return 0
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM duplicate_locks "
                "WHERE customer_id = ? AND ticket_id = ?",
                (self.customer_id, ticket_id),
            )
            return int(cur.rowcount or 0)

    # --- session leg blocklist ---

    def add_leg_block(
        self,
        match_key: str,
        *,
        reason: str,
        source: str,
        expires_at: Optional[str] = None,
        session_date: Optional[str] = None,
        bet_type: Optional[str] = None,
    ) -> None:
        """
        Block a fixture (by match_key) for the rest of the session / until expires_at.

        ``bet_type`` scopes the block to ``single`` or ``acca`` so an open
        single does not keep that leg out of an acca (and vice versa).
        Sources: ``open_bet``, ``leg_conflict``, ``place_failed_leg``.
        """
        session_date = session_date or _today()
        match_key = (match_key or "").strip()
        if not match_key:
            return
        source = (source or "place_failed_leg").strip() or "place_failed_leg"
        kind = (bet_type or "").strip().lower() or None
        # Encode bet_type into the unique key so single/acca blocks coexist
        # under the existing UNIQUE(session_date, match_key, source).
        stored_key = f"{kind}:{match_key}" if kind else match_key
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO leg_blocklist(
                    customer_id, session_date, match_key, reason, source,
                    created_at, expires_at, bet_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(customer_id, session_date, match_key, source) DO UPDATE SET
                    reason = excluded.reason,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at,
                    bet_type = excluded.bet_type
                """,
                (
                    self.customer_id,
                    session_date,
                    stored_key,
                    reason or source,
                    source,
                    _utc_now(),
                    expires_at,
                    kind,
                ),
            )

    def clear_leg_blocks(
        self,
        *,
        source: Optional[str] = None,
        bet_type: Optional[str] = None,
        session_date: Optional[str] = None,
    ) -> int:
        """
        Delete blocklist rows for a session (optionally filtered).

        Used by open-bet sync to drop stale soft-matched ``open_bet`` rows
        before rewriting from the current Bet History cards.
        """
        session_date = session_date or _today()
        clauses = ["customer_id = ?", "session_date = ?"]
        params: list[Any] = [self.customer_id, session_date]
        if source:
            clauses.append("source = ?")
            params.append(str(source).strip())
        kind = (bet_type or "").strip().lower() or None
        if kind:
            clauses.append("(bet_type = ? OR match_key LIKE ?)")
            params.extend([kind, f"{kind}:%"])
        where = " AND ".join(clauses)
        with self._conn() as conn:
            cur = conn.execute(
                f"DELETE FROM leg_blocklist WHERE {where}",
                tuple(params),
            )
            return int(cur.rowcount or 0)

    def get_leg_blocks(
        self,
        *,
        session_date: Optional[str] = None,
        include_expired: bool = False,
    ) -> list[dict[str, Any]]:
        """Active (or all) blocklist rows for a session date."""
        session_date = session_date or _today()
        now = _utc_now()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, session_date, match_key, reason, source,
                       created_at, expires_at, bet_type
                FROM leg_blocklist
                WHERE customer_id = ? AND session_date = ?
                ORDER BY created_at DESC, id DESC
                """,
                (self.customer_id, session_date),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            expires = r["expires_at"]
            if (
                not include_expired
                and expires
                and str(expires) <= now
            ):
                continue
            raw_key = str(r["match_key"] or "")
            kind = r["bet_type"]
            display_key = raw_key
            # Stored keys are ``{bet_type}:{match_key}`` so single/acca blocks
            # coexist under UNIQUE(session_date, match_key, source). Always
            # strip the typed prefix for callers.
            if ":" in raw_key:
                maybe_kind, rest = raw_key.split(":", 1)
                if maybe_kind in {"single", "acca"} and rest:
                    if not kind:
                        kind = maybe_kind
                    display_key = rest
            out.append(
                {
                    "id": r["id"],
                    "session_date": r["session_date"],
                    "match_key": display_key,
                    "reason": r["reason"],
                    "source": r["source"],
                    "created_at": r["created_at"],
                    "expires_at": r["expires_at"],
                    "bet_type": kind,
                }
            )
        return out

    def get_blocked_match_keys(
        self,
        *,
        session_date: Optional[str] = None,
        bet_type: Optional[str] = None,
    ) -> set[str]:
        """
        Match keys blocked for ``bet_type`` (``single`` / ``acca``).

        Untyped legacy rows apply to every bet type. Typed rows only apply to
        their own kind — so an open single does not exclude that fixture from
        accas.
        """
        kind = (bet_type or "").strip().lower()
        keys: set[str] = set()
        for row in self.get_leg_blocks(session_date=session_date):
            row_kind = (row.get("bet_type") or "").strip().lower()
            if kind and row_kind and row_kind != kind:
                continue
            if kind and not row_kind:
                # Legacy untyped open_bet blocks: only apply to singles so they
                # do not keep a fixture out of accas after a manual single.
                if kind == "acca" and row.get("source") == "open_bet":
                    continue
            mk = row.get("match_key")
            if mk:
                keys.add(str(mk))
        return keys

    # --- failed combos (session-scoped; never re-attempt) ---

    def remember_failed_combo(
        self,
        signature: str,
        *,
        reason: str = "",
        session_date: Optional[str] = None,
    ) -> None:
        signature = (signature or "").strip()
        if not signature:
            return
        session_date = session_date or _today()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO failed_combos(
                    customer_id, signature, session_date, reason, created_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(customer_id, signature, session_date) DO UPDATE SET
                    reason = excluded.reason
                """,
                (
                    self.customer_id,
                    signature,
                    session_date,
                    reason or "",
                    _utc_now(),
                ),
            )

    def is_failed_combo(
        self, signature: str, *, session_date: Optional[str] = None
    ) -> bool:
        signature = (signature or "").strip()
        if not signature:
            return False
        session_date = session_date or _today()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM failed_combos
                WHERE customer_id = ? AND signature = ? AND session_date = ?
                """,
                (self.customer_id, signature, session_date),
            ).fetchone()
            return row is not None

    def get_failed_combo_signatures(
        self, *, session_date: Optional[str] = None
    ) -> set[str]:
        session_date = session_date or _today()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT signature FROM failed_combos
                WHERE customer_id = ? AND session_date = ?
                """,
                (self.customer_id, session_date),
            ).fetchall()
        return {str(r["signature"]) for r in rows}

    def _combo_soft_fail_meta_key(
        self, signature: str, *, session_date: Optional[str] = None
    ) -> str:
        session_date = session_date or _today()
        return f"combo_soft_fail:{session_date}:{signature}"

    def combo_soft_fail_count(
        self, signature: str, *, session_date: Optional[str] = None
    ) -> int:
        """How many soft (retryable) failures this combo has had today."""
        signature = (signature or "").strip()
        if not signature:
            return 0
        key = self._combo_soft_fail_meta_key(signature, session_date=session_date)
        raw = self.get_meta(key) or "0"
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 0

    def note_combo_soft_fail(
        self,
        signature: str,
        *,
        reason: str = "",
        session_date: Optional[str] = None,
    ) -> int:
        """
        Record a soft combo failure that still allows one more attempt.

        Returns the new soft-fail count for this signature/session.
        Does **not** add the combo to ``failed_combos``.
        """
        signature = (signature or "").strip()
        if not signature:
            return 0
        session_date = session_date or _today()
        count = self.combo_soft_fail_count(signature, session_date=session_date) + 1
        self.set_meta(
            self._combo_soft_fail_meta_key(signature, session_date=session_date),
            str(count),
        )
        if reason:
            self.set_meta(
                self._combo_soft_fail_meta_key(signature, session_date=session_date)
                + ":reason",
                str(reason)[:300],
            )
        return count

    # --- auto-place pause (infra backoff; one alert per session) ---

    def is_auto_place_paused(self, *, session_date: Optional[str] = None) -> bool:
        session_date = session_date or _today()
        paused = self.get_meta("auto_place_paused_session") or ""
        return paused == session_date

    def get_auto_place_pause_reason(self) -> str:
        return self.get_meta("auto_place_pause_reason") or ""

    def pause_auto_place(
        self, reason: str, *, session_date: Optional[str] = None
    ) -> bool:
        """
        Pause live auto-placement for the session.

        Returns True if this call newly paused (caller should send one alert),
        False if already paused for this session (do not re-alert).
        """
        session_date = session_date or _today()
        if self.is_auto_place_paused(session_date=session_date):
            return False
        self.set_meta("auto_place_paused_session", session_date)
        self.set_meta("auto_place_pause_reason", reason or "infrastructure backoff")
        self.set_meta("auto_place_pause_alerted", "1")
        return True

    def clear_auto_place_pause(self) -> None:
        self.set_meta("auto_place_paused_session", "")
        self.set_meta("auto_place_pause_reason", "")
        self.set_meta("auto_place_pause_alerted", "")
        self.set_meta("auto_place_infra_fingerprint", "")
        self.set_meta("auto_place_infra_count", "0")

    def note_infra_failure(
        self, fingerprint: str, *, session_date: Optional[str] = None
    ) -> tuple[int, bool]:
        """
        Record a consecutive identical infrastructure failure.

        Returns ``(consecutive_count, newly_paused)``.
        After 2 consecutive identical fingerprints, pauses auto-placement.
        """
        session_date = session_date or _today()
        prev = self.get_meta("auto_place_infra_fingerprint") or ""
        try:
            count = int(self.get_meta("auto_place_infra_count") or "0")
        except ValueError:
            count = 0
        if fingerprint and fingerprint == prev:
            count += 1
        else:
            count = 1
            self.set_meta("auto_place_infra_fingerprint", fingerprint)
        self.set_meta("auto_place_infra_count", str(count))
        newly_paused = False
        if count >= 2:
            newly_paused = self.pause_auto_place(
                f"Two consecutive infrastructure failures: {fingerprint}",
                session_date=session_date,
            )
        return count, newly_paused

    def reset_infra_failure_streak(self) -> None:
        self.set_meta("auto_place_infra_fingerprint", "")
        self.set_meta("auto_place_infra_count", "0")

    # --- scorelines & session learning ---

    def record_leg_scoreline(
        self,
        *,
        match_id: str,
        player_a: str,
        player_b: str,
        winner: str,
        score_a: int,
        score_b: int,
        session_date: Optional[str] = None,
        match_order: Optional[int] = None,
        match_time: Optional[str] = None,
    ) -> None:
        session_date = session_date or _today()
        settled_at = _utc_now()
        order_val = int(match_order) if match_order is not None else None
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO leg_scorelines(
                    customer_id, match_id, player_a, player_b, winner, score_a, score_b,
                    session_date, settled_at, first_seen_at, match_order, match_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(customer_id, match_id, session_date) DO UPDATE SET
                    winner = excluded.winner,
                    score_a = excluded.score_a,
                    score_b = excluded.score_b,
                    settled_at = excluded.settled_at,
                    match_order = COALESCE(
                        leg_scorelines.match_order, excluded.match_order
                    ),
                    match_time = COALESCE(
                        leg_scorelines.match_time, excluded.match_time
                    )
                """,
                (
                    self.customer_id,
                    match_id,
                    player_a,
                    player_b,
                    winner,
                    score_a,
                    score_b,
                    session_date,
                    settled_at,
                    settled_at,  # first_seen_at — insert only; never overwritten
                    order_val,
                    match_time,
                ),
            )
        self._update_session_flags_from_scoreline(
            player_a=player_a,
            player_b=player_b,
            winner=winner,
            score_a=score_a,
            score_b=score_b,
            session_date=session_date,
        )

    def _update_session_flags_from_scoreline(
        self,
        *,
        player_a: str,
        player_b: str,
        winner: str,
        score_a: int,
        score_b: int,
        session_date: str,
    ) -> None:
        """Flag 0-3 sweeps and hot/cold same-day opponents."""
        if _player_keys_equal(winner, player_a):
            loser = player_b
            winner_name = player_a
        elif _player_keys_equal(winner, player_b):
            loser = player_a
            winner_name = player_b
        else:
            # Legacy fallback when winner text does not canonically match either side.
            loser = player_b if winner.lower() == player_a.lower() else player_a
            winner_name = player_a if winner.lower() == player_a.lower() else player_b

        # Detect 0-3 sweep against loser
        if (score_a == 0 and score_b == 3) or (score_a == 3 and score_b == 0):
            swept = loser
            sweeper = winner_name
            self.upsert_player_flag(
                player=swept,
                session_date=session_date,
                flag="swept_0_3",
                reason=f"Swept 0-3 by {sweeper}",
                weight=2.0,
            )
            self.upsert_player_flag(
                player=sweeper,
                session_date=session_date,
                flag="hot",
                reason=f"Swept {swept} 3-0",
                weight=1.0,
            )
            self.upsert_player_flag(
                player=swept,
                session_date=session_date,
                flag="cold",
                reason=f"Swept 0-3 by {sweeper}",
                weight=1.5,
            )

    def upsert_player_flag(
        self,
        *,
        player: str,
        session_date: str,
        flag: str,
        reason: str,
        weight: float = 1.0,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO player_session_flags(
                    customer_id, player, session_date, flag, reason, weight, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(customer_id, player, session_date, flag) DO UPDATE SET
                    reason = excluded.reason,
                    weight = excluded.weight,
                    created_at = excluded.created_at
                """,
                (
                    self.customer_id,
                    player,
                    session_date,
                    flag,
                    reason,
                    weight,
                    _utc_now(),
                ),
            )

    def get_player_flags(
        self, player: str, session_date: Optional[str] = None
    ) -> list[PlayerSessionFlag]:
        session_date = session_date or _today()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT player, session_date, flag, reason, weight
                FROM player_session_flags
                WHERE customer_id = ? AND lower(player) = lower(?)
                  AND session_date = ?
                """,
                (self.customer_id, player, session_date),
            ).fetchall()
            return [
                PlayerSessionFlag(
                    player=r["player"],
                    session_date=r["session_date"],
                    flag=r["flag"],
                    reason=r["reason"],
                    weight=float(r["weight"]),
                )
                for r in rows
            ]

    def was_swept_0_3(
        self, player: str, session_date: Optional[str] = None
    ) -> bool:
        flags = self.get_player_flags(player, session_date)
        return any(f.flag == "swept_0_3" for f in flags)

    def session_penalty_weight(
        self, player: str, session_date: Optional[str] = None
    ) -> float:
        """Higher weight = more penalty / avoid selecting this player as favorite."""
        flags = self.get_player_flags(player, session_date)
        if not flags:
            return 0.0
        return max(f.weight for f in flags)

    # --- same-day form (player-level W–L across all opponents) ---

    def record_same_day_form(
        self,
        *,
        player: str,
        wins: int,
        losses: int,
        status: str = "verified",
        session_date: Optional[str] = None,
    ) -> None:
        """
        Cache same-day W–L for ``player``.

        ``status='verified'`` with wins=losses=0 means a genuine first match
        of the day (0-0). ``status='unknown'`` means PongData could not be
        resolved — callers must not invent a "has played today" record.
        """
        session_date = session_date or _today()
        status = status if status in {"verified", "unknown"} else "unknown"
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO same_day_form(
                    customer_id, player, session_date, wins, losses, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(customer_id, player, session_date) DO UPDATE SET
                    wins = excluded.wins,
                    losses = excluded.losses,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    self.customer_id,
                    player,
                    session_date,
                    int(wins),
                    int(losses),
                    status,
                    _utc_now(),
                ),
            )
            # Mirror into session flags for hot/cold soft signals.
            if status == "verified":
                net = int(wins) - int(losses)
                reason = f"same-day form {wins}W-{losses}L (net {net:+d})"
                conn.execute(
                    """
                    INSERT INTO player_session_flags(
                        customer_id, player, session_date, flag, reason, weight, created_at
                    ) VALUES (?, ?, ?, 'same_day_form', ?, ?, ?)
                    ON CONFLICT(customer_id, player, session_date, flag) DO UPDATE SET
                        reason = excluded.reason,
                        weight = excluded.weight,
                        created_at = excluded.created_at
                    """,
                    (
                        self.customer_id,
                        player,
                        session_date,
                        reason,
                        float(net),
                        _utc_now(),
                    ),
                )

    def get_same_day_form(
        self, player: str, session_date: Optional[str] = None
    ) -> Optional[SameDayFormRecord]:
        session_date = session_date or _today()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT player, wins, losses, status, session_date
                FROM same_day_form
                WHERE customer_id = ? AND lower(player) = lower(?)
                  AND session_date = ?
                """,
                (self.customer_id, player, session_date),
            ).fetchone()
            if not row:
                return None
            return SameDayFormRecord(
                player=row["player"],
                wins=int(row["wins"]),
                losses=int(row["losses"]),
                status=row["status"],
                session_date=row["session_date"],
            )

    # --- pre-match odds drift tracking ---

    def observe_prematch_odds(
        self,
        *,
        game_id: str,
        side_key: str,
        odds: float,
        side_index: int = 0,
        selection: str = "",
        session_date: Optional[str] = None,
    ) -> float:
        """
        Record / refresh pre-match odds for (game_id, side_key).

        Returns the earliest odds observed for this side on ``session_date``
        (creating the row on first sight). Latest odds are always updated.
        """
        session_date = session_date or _today()
        now = _utc_now()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT earliest_odds FROM prematch_odds
                WHERE customer_id = ? AND game_id = ? AND side_key = ?
                  AND session_date = ?
                """,
                (self.customer_id, game_id, side_key, session_date),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO prematch_odds(
                        customer_id, game_id, side_key, side_index, selection,
                        earliest_odds, latest_odds, session_date,
                        first_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.customer_id,
                        game_id,
                        side_key,
                        side_index,
                        selection,
                        float(odds),
                        float(odds),
                        session_date,
                        now,
                        now,
                    ),
                )
                return float(odds)
            earliest = float(row["earliest_odds"])
            conn.execute(
                """
                UPDATE prematch_odds
                SET latest_odds = ?, side_index = ?, selection = ?, updated_at = ?
                WHERE customer_id = ? AND game_id = ? AND side_key = ?
                  AND session_date = ?
                """,
                (
                    float(odds),
                    side_index,
                    selection,
                    now,
                    self.customer_id,
                    game_id,
                    side_key,
                    session_date,
                ),
            )
            return earliest

    def get_earliest_prematch_odds(
        self,
        *,
        game_id: str,
        side_key: str,
        session_date: Optional[str] = None,
    ) -> Optional[float]:
        session_date = session_date or _today()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT earliest_odds FROM prematch_odds
                WHERE customer_id = ? AND game_id = ? AND side_key = ?
                  AND session_date = ?
                """,
                (self.customer_id, game_id, side_key, session_date),
            ).fetchone()
            return float(row["earliest_odds"]) if row else None

    def cleanup_prematch_odds(
        self,
        *,
        keep_session_date: Optional[str] = None,
        keep_game_ids: Optional[Sequence[str]] = None,
    ) -> int:
        """
        Drop stale prematch_odds rows.

        - Always drops rows whose session_date != keep_session_date (default today).
        - If keep_game_ids is provided, also drops today's rows for other game_ids.
        Returns number of deleted rows.
        """
        keep_session_date = keep_session_date or _today()
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM prematch_odds WHERE customer_id = ? AND session_date != ?",
                (self.customer_id, keep_session_date),
            )
            deleted = int(cur.rowcount or 0)
            if keep_game_ids is not None:
                ids = [str(g).strip() for g in keep_game_ids if str(g).strip()]
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    cur2 = conn.execute(
                        f"""
                        DELETE FROM prematch_odds
                        WHERE customer_id = ? AND session_date = ?
                          AND game_id NOT IN ({placeholders})
                        """,
                        (self.customer_id, keep_session_date, *ids),
                    )
                    deleted += int(cur2.rowcount or 0)
                else:
                    cur2 = conn.execute(
                        "DELETE FROM prematch_odds WHERE customer_id = ? AND session_date = ?",
                        (self.customer_id, keep_session_date),
                    )
                    deleted += int(cur2.rowcount or 0)
            return deleted

    # --- dashboard settings ---

    def get_dashboard_setting(
        self, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM dashboard_settings "
                "WHERE customer_id = ? AND key = ?",
                (self.customer_id, key),
            ).fetchone()
            return row["value"] if row else default

    def set_dashboard_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO dashboard_settings(customer_id, key, value) "
                "VALUES(?, ?, ?) "
                "ON CONFLICT(customer_id, key) DO UPDATE SET value = excluded.value",
                (self.customer_id, key, value),
            )

    def get_all_dashboard_settings(self) -> dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT key, value FROM dashboard_settings WHERE customer_id = ?",
                (self.customer_id,),
            ).fetchall()
            return {r["key"]: r["value"] for r in rows}

    # --- clean-leg Telegram alert dedupe (session-scoped) ---

    def get_clean_leg_alert(
        self, alert_key: str, *, session_date: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        session_date = session_date or _today()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT session_date, alert_key, selection, last_odds,
                       active, last_sent_at
                FROM clean_leg_alerts
                WHERE customer_id = ? AND session_date = ? AND alert_key = ?
                """,
                (self.customer_id, session_date, alert_key),
            ).fetchone()
            if not row:
                return None
            return {
                "session_date": row["session_date"],
                "alert_key": row["alert_key"],
                "selection": row["selection"],
                "last_odds": float(row["last_odds"]),
                "active": bool(row["active"]),
                "last_sent_at": row["last_sent_at"],
            }

    def list_clean_leg_alerts(
        self, *, session_date: Optional[str] = None, active_only: bool = False
    ) -> list[dict[str, Any]]:
        session_date = session_date or _today()
        clauses = ["customer_id = ?", "session_date = ?"]
        params: list[Any] = [self.customer_id, session_date]
        if active_only:
            clauses.append("active = 1")
        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT session_date, alert_key, selection, last_odds,
                       active, last_sent_at
                FROM clean_leg_alerts
                WHERE {where}
                """,
                params,
            ).fetchall()
            return [
                {
                    "session_date": r["session_date"],
                    "alert_key": r["alert_key"],
                    "selection": r["selection"],
                    "last_odds": float(r["last_odds"]),
                    "active": bool(r["active"]),
                    "last_sent_at": r["last_sent_at"],
                }
                for r in rows
            ]

    def record_clean_leg_alert(
        self,
        alert_key: str,
        *,
        selection: str,
        odds: float,
        session_date: Optional[str] = None,
        sent: bool = True,
    ) -> None:
        """Upsert alert state. When ``sent``, refresh odds + last_sent_at."""
        session_date = session_date or _today()
        now = _utc_now()
        with self._conn() as conn:
            existing = conn.execute(
                """
                SELECT last_odds, last_sent_at FROM clean_leg_alerts
                WHERE customer_id = ? AND session_date = ? AND alert_key = ?
                """,
                (self.customer_id, session_date, alert_key),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO clean_leg_alerts(
                        customer_id, session_date, alert_key, selection, last_odds,
                        active, last_sent_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        self.customer_id,
                        session_date,
                        alert_key,
                        selection or "",
                        float(odds),
                        now if sent else None,
                    ),
                )
                return
            if sent:
                conn.execute(
                    """
                    UPDATE clean_leg_alerts
                    SET selection = ?, last_odds = ?, active = 1,
                        last_sent_at = ?
                    WHERE customer_id = ? AND session_date = ? AND alert_key = ?
                    """,
                    (
                        selection or "",
                        float(odds),
                        now,
                        self.customer_id,
                        session_date,
                        alert_key,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE clean_leg_alerts
                    SET selection = ?, active = 1
                    WHERE customer_id = ? AND session_date = ? AND alert_key = ?
                    """,
                    (selection or "", self.customer_id, session_date, alert_key),
                )

    def deactivate_clean_leg_alerts(
        self,
        *,
        except_keys: Optional[Sequence[str]] = None,
        session_date: Optional[str] = None,
    ) -> int:
        """Mark active alerts inactive when the leg is no longer clean."""
        session_date = session_date or _today()
        keep = {str(k) for k in (except_keys or []) if str(k)}
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT alert_key FROM clean_leg_alerts
                WHERE customer_id = ? AND session_date = ? AND active = 1
                """,
                (self.customer_id, session_date),
            ).fetchall()
            dropped = [r["alert_key"] for r in rows if r["alert_key"] not in keep]
            if not dropped:
                return 0
            placeholders = ",".join("?" for _ in dropped)
            cur = conn.execute(
                f"""
                UPDATE clean_leg_alerts SET active = 0
                WHERE customer_id = ? AND session_date = ?
                  AND alert_key IN ({placeholders})
                """,
                (self.customer_id, session_date, *dropped),
            )
            return int(cur.rowcount or 0)

    # --- activity / scan history ---

    def log_activity(
        self,
        message: str,
        *,
        level: str = "info",
        category: str = "general",
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO activity_log(
                    customer_id, created_at, level, category, message, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    self.customer_id,
                    _utc_now(),
                    level,
                    category,
                    message,
                    json.dumps(payload) if payload is not None else None,
                ),
            )

    def list_activity(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, level, category, message, payload_json
                FROM activity_log
                WHERE customer_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (self.customer_id, limit),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "id": r["id"],
                        "created_at": r["created_at"],
                        "level": r["level"],
                        "category": r["category"],
                        "message": r["message"],
                        "payload": json.loads(r["payload_json"])
                        if r["payload_json"]
                        else None,
                    }
                )
            return out

    @property
    def scan_audit_path(self) -> Path:
        """Lightweight JSONL audit log beside the SQLite ledger."""
        return self.db_path.parent / "scan_audit.jsonl"

    def record_scan(
        self,
        *,
        status: str,
        reason: str,
        booking_codes: Optional[list[str]] = None,
        tickets: Optional[list[dict[str, Any]]] = None,
        watch: Optional[list[dict[str, Any]]] = None,
        clean_legs: Optional[list[dict[str, Any]]] = None,
        rejected: Optional[list[dict[str, Any]]] = None,
        evaluated_legs: Optional[list[dict[str, Any]]] = None,
        source: str = "web",
    ) -> dict[str, Any]:
        """Persist a scan summary for PASS/QUALIFY audit (SQLite + JSONL)."""
        created_at = _utc_now()
        booking_codes = booking_codes or []
        tickets = tickets or []
        watch = watch or []
        clean_legs = clean_legs or []
        rejected = rejected or []
        evaluated_legs = evaluated_legs or []
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO scan_history(
                    customer_id, created_at, status, reason, booking_codes_json,
                    tickets_json, watch_json, clean_json, rejected_json, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.customer_id,
                    created_at,
                    status,
                    reason,
                    json.dumps(booking_codes),
                    json.dumps(tickets),
                    json.dumps(watch),
                    json.dumps(clean_legs),
                    json.dumps(rejected),
                    source,
                ),
            )
            row_id = int(cur.lastrowid)
            if evaluated_legs:
                self._insert_scan_legs(
                    conn,
                    scan_id=row_id,
                    created_at=created_at,
                    legs=evaluated_legs,
                )
        entry = {
            "id": row_id,
            "created_at": created_at,
            "status": status,
            "reason": reason,
            "pass_reason": reason if status == "PASS" else None,
            "booking_codes": booking_codes,
            "tickets": tickets,
            "watch": watch,
            "clean_legs": clean_legs,
            "rejected": rejected,
            "evaluated_legs": evaluated_legs,
            "source": source,
        }
        try:
            self.scan_audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.scan_audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=True) + "\n")
        except OSError:
            # SQLite row is the source of truth; JSONL is best-effort.
            pass
        return entry

    def _insert_scan_legs(
        self,
        conn: sqlite3.Connection,
        *,
        scan_id: int,
        created_at: str,
        legs: Sequence[dict[str, Any]],
        session_date: Optional[str] = None,
    ) -> int:
        """Insert per-leg forensic rows for one scan (idempotent via UNIQUE)."""
        session_date = session_date or _today()
        inserted = 0
        for leg in legs:
            match_id = str(leg.get("match_id") or "").strip()
            selection = str(leg.get("selection") or "").strip()
            if not match_id or not selection:
                continue
            try:
                odds = float(leg.get("scan_odds", leg.get("odds", 0.0)) or 0.0)
            except (TypeError, ValueError):
                odds = 0.0
            status = str(leg.get("status") or "evaluated")
            fade_raw = leg.get("fade_cold_opp", 0)
            try:
                fade_cold_opp = 1 if int(fade_raw or 0) else 0
            except (TypeError, ValueError):
                fade_cold_opp = 1 if fade_raw else 0
            from tt_elite_bot.tournaments import (
                TOURNAMENT_TT_ELITE,
                tournament_name_for,
            )

            tid = str(leg.get("tournament_id") or "").strip() or TOURNAMENT_TT_ELITE
            tname = (
                str(leg.get("tournament_name") or "").strip()
                or tournament_name_for(tid)
            )
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO scan_legs(
                        customer_id, scan_id, created_at, session_date, match_id, game_id,
                        player_a, player_b, selection, side_index, start_time,
                        scan_odds, status, rejection_reason, h2h_summary,
                        h2h_win_rate, h2h_meetings, same_day_wins,
                        same_day_losses, same_day_net, same_day_status,
                        opp_same_day_wins, opp_same_day_losses, opp_same_day_net,
                        opp_same_day_status, fade_cold_opp,
                        tournament_id, tournament_name
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.customer_id,
                        scan_id,
                        created_at,
                        session_date,
                        match_id,
                        leg.get("game_id"),
                        str(leg.get("player_a") or ""),
                        str(leg.get("player_b") or ""),
                        selection,
                        int(leg.get("side_index") or 0),
                        leg.get("start_time"),
                        odds,
                        status,
                        leg.get("rejection_reason"),
                        leg.get("h2h_summary"),
                        leg.get("h2h_win_rate"),
                        leg.get("h2h_meetings"),
                        leg.get("same_day_wins"),
                        leg.get("same_day_losses"),
                        leg.get("same_day_net"),
                        leg.get("same_day_status"),
                        leg.get("opp_same_day_wins"),
                        leg.get("opp_same_day_losses"),
                        leg.get("opp_same_day_net"),
                        leg.get("opp_same_day_status"),
                        fade_cold_opp,
                        tid,
                        tname,
                    ),
                )
                inserted += 1
            except sqlite3.Error:
                continue
        return inserted

    def record_evaluated_legs(
        self,
        legs: Sequence[dict[str, Any]],
        *,
        scan_id: Optional[int] = None,
        session_date: Optional[str] = None,
    ) -> int:
        """Public helper to persist evaluated scan legs outside ``record_scan``."""
        created_at = _utc_now()
        with self._conn() as conn:
            return self._insert_scan_legs(
                conn,
                scan_id=int(scan_id or 0),
                created_at=created_at,
                legs=legs,
                session_date=session_date,
            )

    def list_scan_legs(
        self,
        *,
        limit: int = 200,
        session_date: Optional[str] = None,
        unsettled_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["customer_id = ?"]
        params: list[Any] = [self.customer_id]
        if session_date:
            clauses.append("session_date = ?")
            params.append(session_date)
        if unsettled_only:
            clauses.append("(outcome IS NULL OR outcome = '')")
        where = " AND ".join(clauses)
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, scan_id, created_at, session_date, match_id, game_id,
                       player_a, player_b, selection, side_index, start_time,
                       scan_odds, status, rejection_reason, h2h_summary,
                       h2h_win_rate, h2h_meetings, same_day_wins,
                       same_day_losses, same_day_net, same_day_status,
                       opp_same_day_wins, opp_same_day_losses, opp_same_day_net,
                       opp_same_day_status, fade_cold_opp,
                       tournament_id, tournament_name,
                       outcome, final_score, settled_at
                FROM scan_legs
                WHERE {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def list_scans(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, status, reason, booking_codes_json,
                       tickets_json, watch_json, clean_json, rejected_json, source
                FROM scan_history
                WHERE customer_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (self.customer_id, limit),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                status = r["status"]
                reason = r["reason"]
                keys = r.keys()
                out.append(
                    {
                        "id": r["id"],
                        "created_at": r["created_at"],
                        "status": status,
                        "reason": reason,
                        "pass_reason": reason if status == "PASS" else None,
                        "booking_codes": json.loads(r["booking_codes_json"] or "[]"),
                        "tickets": json.loads(r["tickets_json"] or "[]"),
                        "watch": json.loads(r["watch_json"] or "[]"),
                        "clean_legs": json.loads(r["clean_json"] or "[]")
                        if "clean_json" in keys
                        else [],
                        "rejected": json.loads(r["rejected_json"] or "[]")
                        if "rejected_json" in keys
                        else [],
                        "source": (r["source"] if "source" in keys else None) or "web",
                    }
                )
            return out

    def list_tickets(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT ticket_id, booking_code, total_odds, stake_ngn, result,
                       status, placed_at, settled_at, legs_json, session_date,
                       scan_odds, booking_odds, odds_drift, mode, outcome,
                       bet_type, tournament_id, tournament_name,
                       sportybet_ticket_id
                FROM tickets
                WHERE customer_id = ?
                ORDER BY placed_at DESC
                LIMIT ?
                """,
                (self.customer_id, limit),
            ).fetchall()
            from tt_elite_bot.tournaments import (
                TOURNAMENT_TT_ELITE,
                tag_from_tournament_ids,
                tournament_name_for,
            )

            out: list[dict[str, Any]] = []
            for r in rows:
                keys = r.keys()
                mode = (r["mode"] if "mode" in keys else None) or "dry_run"
                legs = json.loads(r["legs_json"] or "[]")
                bet_type = None
                if "bet_type" in keys:
                    bet_type = r["bet_type"]
                if not bet_type:
                    bet_type = "single" if len(legs) == 1 else "acca"
                tid = ""
                tname = ""
                if "tournament_id" in keys:
                    tid = str(r["tournament_id"] or "").strip()
                if "tournament_name" in keys:
                    tname = str(r["tournament_name"] or "").strip()
                if not tid:
                    tid, tname = tag_from_tournament_ids(
                        [leg.get("tournament_id") for leg in legs]
                    )
                if not tname:
                    tname = tournament_name_for(tid or TOURNAMENT_TT_ELITE)
                sb_tid = None
                if "sportybet_ticket_id" in keys:
                    sb_tid = r["sportybet_ticket_id"]
                out.append(
                    {
                        "ticket_id": r["ticket_id"],
                        "booking_code": r["booking_code"],
                        "total_odds": r["total_odds"],
                        "stake_ngn": r["stake_ngn"],
                        "result": r["result"],
                        "status": r["status"],
                        "placed_at": r["placed_at"],
                        "settled_at": r["settled_at"],
                        "legs": legs,
                        "session_date": r["session_date"],
                        "scan_odds": r["scan_odds"] if "scan_odds" in keys else None,
                        "booking_odds": (
                            r["booking_odds"] if "booking_odds" in keys else None
                        ),
                        "odds_drift": (
                            r["odds_drift"] if "odds_drift" in keys else None
                        ),
                        "mode": mode,
                        # Alias for UI / watchers: test singles use mode=test_single.
                        "kind": mode,
                        "bet_type": bet_type,
                        "outcome": r["outcome"] if "outcome" in keys else None,
                        "tournament_id": tid or TOURNAMENT_TT_ELITE,
                        "tournament_name": tname,
                        "sportybet_ticket_id": sb_tid,
                    }
                )
            return out

    def list_scorelines(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT match_id, player_a, player_b, winner, score_a, score_b,
                       session_date, settled_at
                FROM leg_scorelines
                WHERE customer_id = ?
                ORDER BY settled_at DESC
                LIMIT ?
                """,
                (self.customer_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _empty_ticket_pnl_bucket() -> dict[str, Any]:
        return {
            "open_tickets": 0,
            "wins": 0,
            "losses": 0,
            "voids": 0,
            "staked_ngn": 0.0,
            "pnl_ngn": 0.0,
            "bets": 0,
            "avg_odds": None,
            "roi": None,
            "singles": {
                "bets": 0,
                "wins": 0,
                "losses": 0,
                "staked_ngn": 0.0,
                "pnl_ngn": 0.0,
            },
            "accas": {
                "bets": 0,
                "wins": 0,
                "losses": 0,
                "staked_ngn": 0.0,
                "pnl_ngn": 0.0,
            },
        }

    def pnl_summary(self) -> dict[str, Any]:
        """Aggregate P&L from settled tickets (wins credit stake*(odds-1))."""
        from tt_elite_bot.tournaments import (
            TOURNAMENT_TT_ELITE,
            tournament_name_for,
        )

        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT result, stake_ngn, total_odds, status, mode, bet_type,
                       tournament_id, tournament_name, legs_json
                FROM tickets
                WHERE customer_id = ?
                """,
                (self.customer_id,),
            ).fetchall()
        open_count = 0
        wins = 0
        losses = 0
        voids = 0
        staked = 0.0
        pnl = 0.0
        test_open = 0
        test_wins = 0
        test_losses = 0
        test_staked = 0.0
        test_pnl = 0.0
        by_tournament: dict[str, dict[str, Any]] = {}
        odds_sums: dict[str, list[float]] = defaultdict(list)

        def _bucket(tid: str, tname: str) -> dict[str, Any]:
            if tid not in by_tournament:
                bucket = self._empty_ticket_pnl_bucket()
                bucket["tournament_id"] = tid
                bucket["tournament_name"] = tname
                by_tournament[tid] = bucket
            return by_tournament[tid]

        for r in rows:
            keys = r.keys()
            mode = (r["mode"] if "mode" in keys else None) or ""
            is_test = mode == "test_single"
            stake = float(r["stake_ngn"])
            odds = float(r["total_odds"])
            tid = ""
            tname = ""
            if "tournament_id" in keys:
                tid = str(r["tournament_id"] or "").strip()
            if "tournament_name" in keys:
                tname = str(r["tournament_name"] or "").strip()
            if not tid:
                tid = TOURNAMENT_TT_ELITE
            if not tname:
                tname = tournament_name_for(tid)
            bet_type = ""
            if "bet_type" in keys:
                bet_type = str(r["bet_type"] or "").strip().lower()
            if not bet_type:
                try:
                    legs = json.loads(r["legs_json"] or "[]") if "legs_json" in keys else []
                except (TypeError, ValueError, json.JSONDecodeError):
                    legs = []
                bet_type = "single" if len(legs) == 1 else "acca"
            bucket = _bucket(tid, tname)
            kind_key = "singles" if bet_type == "single" else "accas"
            if r["status"] == "open" or r["result"] is None:
                open_count += 1
                bucket["open_tickets"] += 1
                if is_test:
                    test_open += 1
                continue
            staked += stake
            bucket["staked_ngn"] += stake
            bucket["bets"] += 1
            bucket[kind_key]["bets"] += 1
            bucket[kind_key]["staked_ngn"] += stake
            odds_sums[tid].append(odds)
            if is_test:
                test_staked += stake
            if r["result"] == "win":
                wins += 1
                credit = stake * (odds - 1.0)
                pnl += credit
                bucket["wins"] += 1
                bucket["pnl_ngn"] += credit
                bucket[kind_key]["wins"] += 1
                bucket[kind_key]["pnl_ngn"] += credit
                if is_test:
                    test_wins += 1
                    test_pnl += credit
            elif r["result"] == "loss":
                losses += 1
                pnl -= stake
                bucket["losses"] += 1
                bucket["pnl_ngn"] -= stake
                bucket[kind_key]["losses"] += 1
                bucket[kind_key]["pnl_ngn"] -= stake
                if is_test:
                    test_losses += 1
                    test_pnl -= stake
            else:
                voids += 1
                bucket["voids"] += 1

        for tid, bucket in by_tournament.items():
            samples = odds_sums.get(tid) or []
            bucket["staked_ngn"] = round(bucket["staked_ngn"], 2)
            bucket["pnl_ngn"] = round(bucket["pnl_ngn"], 2)
            bucket["avg_odds"] = (
                round(sum(samples) / len(samples), 4) if samples else None
            )
            settled = bucket["wins"] + bucket["losses"]
            bucket["roi"] = (
                round(bucket["pnl_ngn"] / bucket["staked_ngn"], 4)
                if bucket["staked_ngn"]
                else None
            )
            for kind_key in ("singles", "accas"):
                sub = bucket[kind_key]
                sub["staked_ngn"] = round(sub["staked_ngn"], 2)
                sub["pnl_ngn"] = round(sub["pnl_ngn"], 2)
            bucket["win_rate"] = (
                round(bucket["wins"] / settled, 4) if settled else None
            )

        return {
            "open_tickets": open_count,
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "staked_ngn": round(staked, 2),
            "pnl_ngn": round(pnl, 2),
            "test_single": {
                "open_tickets": test_open,
                "wins": test_wins,
                "losses": test_losses,
                "staked_ngn": round(test_staked, 2),
                "pnl_ngn": round(test_pnl, 2),
            },
            "by_tournament": by_tournament,
        }

    def pnl_summary_split(self) -> dict[str, dict[str, Any]]:
        """
        Settled P&L split into actual (live / test_single) vs paper (dry_run).

        Never combine the two — dry-run/paper must stay separate from real money.
        """
        actual = {
            "open_tickets": 0,
            "wins": 0,
            "losses": 0,
            "voids": 0,
            "staked_ngn": 0.0,
            "pnl_ngn": 0.0,
        }
        paper = {
            "open_tickets": 0,
            "wins": 0,
            "losses": 0,
            "voids": 0,
            "staked_ngn": 0.0,
            "pnl_ngn": 0.0,
        }
        for ticket in self.list_tickets(limit=500):
            mode = str(ticket.get("mode") or "").strip().lower()
            is_actual = mode in {"live", "test_single"}
            bucket = actual if is_actual else paper
            stake = float(ticket.get("stake_ngn") or 0)
            odds = float(ticket.get("total_odds") or 0)
            status = str(ticket.get("status") or "")
            result = str(ticket.get("result") or "").lower()
            if status == "open" or not result:
                bucket["open_tickets"] += 1
                continue
            bucket["staked_ngn"] += stake
            if result == "win":
                bucket["wins"] += 1
                bucket["pnl_ngn"] += stake * (odds - 1.0)
            elif result == "loss":
                bucket["losses"] += 1
                bucket["pnl_ngn"] -= stake
            else:
                bucket["voids"] += 1
        for bucket in (actual, paper):
            bucket["staked_ngn"] = round(float(bucket["staked_ngn"]), 2)
            bucket["pnl_ngn"] = round(float(bucket["pnl_ngn"]), 2)
        return {"actual": actual, "paper": paper}

    def settle_scan_leg_outcome(
        self,
        *,
        leg_id: int,
        outcome: str,
        final_score: Optional[str] = None,
    ) -> None:
        """Mark a logged scan leg WON / LOST / VOID from results backfill."""
        outcome = outcome.upper().strip()
        if outcome not in {"WON", "LOST", "VOID"}:
            raise ValueError(f"Invalid scan-leg outcome: {outcome}")
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE scan_legs
                SET outcome = ?, final_score = ?, settled_at = ?
                WHERE customer_id = ? AND id = ?
                """,
                (outcome, final_score, _utc_now(), self.customer_id, leg_id),
            )

    def reopen_ticket(self, ticket_id: str) -> bool:
        """Clear settlement fields so a ticket can settle again from scorelines."""
        ticket_id = (ticket_id or "").strip()
        if not ticket_id:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE tickets
                SET result = NULL, status = 'open', settled_at = NULL,
                    outcome = NULL
                WHERE customer_id = ? AND ticket_id = ? AND status = 'settled'
                """,
                (self.customer_id, ticket_id),
            )
            return int(cur.rowcount or 0) > 0

    def reopen_prematurely_settled_tickets(
        self, *, session_date: Optional[str] = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        """
        One-time correction: reopen today's tickets settled before kickoff.

        A ticket is premature when ``settled_at`` is earlier than every leg's
        kickoff (minus tolerance) — typically an earlier same-pair rematch
        scoreline. Returns the list of reopened ticket summaries for logging.
        """
        session_date = session_date or _today()
        reopened: list[dict[str, Any]] = []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT ticket_id, booking_code, placed_at, settled_at, legs_json,
                       result, bet_type
                FROM tickets
                WHERE customer_id = ? AND session_date = ? AND status = 'settled'
                """,
                (self.customer_id, session_date),
            ).fetchall()
        for row in rows:
            settled = _parse_iso_timestamp(str(row["settled_at"] or ""))
            if settled is None:
                continue
            legs = json.loads(row["legs_json"] or "[]")
            if not legs:
                continue
            kickoffs: list[datetime] = []
            for leg in legs:
                floor = _kickoff_not_before(
                    str(leg.get("start_time") or ""),
                    session_date=session_date,
                    settings=settings,
                )
                if floor is not None:
                    # Compare against true kickoff (floor already − tolerance).
                    kickoffs.append(floor + _SCORELINE_KICKOFF_TOLERANCE)
            if not kickoffs:
                continue
            earliest = min(kickoffs)
            # Settled before the earliest leg could have finished tipping off.
            if settled.astimezone(timezone.utc) < earliest.astimezone(timezone.utc):
                tid = str(row["ticket_id"])
                if self.reopen_ticket(tid):
                    reopened.append(
                        {
                            "ticket_id": tid,
                            "booking_code": row["booking_code"],
                            "placed_at": row["placed_at"],
                            "settled_at": row["settled_at"],
                            "result": row["result"],
                            "bet_type": row["bet_type"],
                            "earliest_kickoff": earliest.isoformat(),
                        }
                    )
        return reopened

    def open_ticket_player_names(
        self, *, session_date: Optional[str] = None
    ) -> list[str]:
        """Deduped player / selection names from every open ticket's legs."""
        session_date = session_date or _today()
        names: list[str] = []
        seen: set[str] = set()
        for ticket in self.list_tickets(limit=200):
            if str(ticket.get("status") or "").strip().lower() != "open":
                continue
            if session_date and str(ticket.get("session_date") or "") not in {
                "",
                session_date,
            }:
                # list_tickets is global; keep today's open tickets primarily.
                if str(ticket.get("session_date") or "") != session_date:
                    continue
            for leg in ticket.get("legs") or []:
                if not isinstance(leg, dict):
                    continue
                for key in ("selection", "player_a", "player_b"):
                    name = str(leg.get(key) or "").strip()
                    if not name:
                        continue
                    nk = name.lower()
                    if nk in seen:
                        continue
                    seen.add(nk)
                    names.append(name)
        return names

    def settle_tickets_from_sportybet(
        self,
        history_tickets: Sequence[Any],
        *,
        session_date: Optional[str] = None,
        settings: Any = None,
    ) -> dict[str, int]:
        """
        Settle open tickets from SportyBet Bet History (authoritative).

        Matches by exact (game_id, pick_side) set, confirmed with stake/odds
        and placement-time tie-break. Persists ``sportybet_ticket_id`` when
        matched. Applies per-leg Won/Lost/Void onto unsettled scan_legs when
        shown on the detail page. Ambiguous / unmatched tickets stay open.
        """
        from tt_elite_bot.bet_history import HistoryTicket, match_history_ticket

        session_date = session_date or _today()
        history = [h for h in history_tickets if isinstance(h, HistoryTicket)]
        settled_hist = [h for h in history if h.is_settled]
        if not settled_hist:
            return {"scan_legs": 0, "tickets": 0, "unmatched": 0, "ambiguous": 0}

        updated_tickets = 0
        updated_legs = 0
        unmatched = 0
        ambiguous = 0
        open_tickets = [
            t
            for t in self.list_tickets(limit=200)
            if str(t.get("status") or "").lower() == "open"
            and (
                not session_date
                or str(t.get("session_date") or "") in {"", session_date}
            )
        ]
        for ticket in open_tickets:
            matched = match_history_ticket(
                ticket, settled_hist, settings=settings
            )
            if matched is None:
                unmatched += 1
                self.log_activity(
                    (
                        "SportyBet History: no unique match for "
                        f"{ticket.get('booking_code') or ticket.get('ticket_id')} "
                        "— left open for PongData/retry"
                    ),
                    level="info",
                    category="settle",
                )
                continue
            status = matched.status
            if status == "won":
                result = "win"
            elif status == "lost":
                result = "loss"
            elif status in {"void", "cashout"}:
                result = "void"
            else:
                unmatched += 1
                continue
            outcome_label = (
                "VOID"
                if result == "void"
                else ("WIN" if result == "win" else "LOSS")
            )
            if status == "cashout":
                outcome_label = "CASHOUT"
            sb_tid = (matched.ticket_id or "").strip() or None
            with self._conn() as conn:
                if sb_tid:
                    conn.execute(
                        """
                        UPDATE tickets
                        SET result = ?, status = 'settled', settled_at = ?,
                            outcome = ?, sportybet_ticket_id = COALESCE(
                                sportybet_ticket_id, ?
                            )
                        WHERE customer_id = ? AND ticket_id = ? AND status = 'open'
                        """,
                        (
                            result,
                            _utc_now(),
                            outcome_label,
                            sb_tid,
                            self.customer_id,
                            ticket["ticket_id"],
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE tickets
                        SET result = ?, status = 'settled', settled_at = ?,
                            outcome = ?
                        WHERE customer_id = ? AND ticket_id = ? AND status = 'open'
                        """,
                        (
                            result,
                            _utc_now(),
                            outcome_label,
                            self.customer_id,
                            ticket["ticket_id"],
                        ),
                    )
            updated_tickets += 1
            # Propagate per-leg results onto unsettled scan_legs when present.
            for hleg in matched.legs:
                sel = (hleg.selection or "").strip()
                leg_result = (hleg.result or "").strip().lower()
                if leg_result not in {"won", "lost", "void"}:
                    continue
                outcome = {"won": "WON", "lost": "LOST", "void": "VOID"}[
                    leg_result
                ]
                gid = (hleg.game_id or "").strip()
                with self._conn() as conn:
                    rows = conn.execute(
                        """
                        SELECT id, selection, match_id, game_id FROM scan_legs
                        WHERE customer_id = ? AND session_date = ?
                          AND (outcome IS NULL OR outcome = '')
                        """,
                        (self.customer_id, session_date),
                    ).fetchall()
                    for row in rows:
                        row_gid = ""
                        if "game_id" in row.keys() and row["game_id"]:
                            row_gid = str(row["game_id"]).strip()
                        if not row_gid:
                            mid = str(row["match_id"] or "")
                            m = re.match(r"^(?:id:)?(\d+)", mid, flags=re.I)
                            if m:
                                row_gid = m.group(1)
                        matched_leg = False
                        if gid and row_gid and gid == row_gid:
                            matched_leg = True
                        elif sel and _player_keys_equal(
                            str(row["selection"] or ""), sel
                        ):
                            matched_leg = True
                        if not matched_leg:
                            continue
                        conn.execute(
                            """
                            UPDATE scan_legs
                            SET outcome = ?, final_score = ?, settled_at = ?
                            WHERE customer_id = ? AND id = ?
                            """,
                            (
                                outcome,
                                hleg.score,
                                _utc_now(),
                                self.customer_id,
                                row["id"],
                            ),
                        )
                        updated_legs += 1
                        break
        return {
            "scan_legs": updated_legs,
            "tickets": updated_tickets,
            "unmatched": unmatched,
            "ambiguous": ambiguous,
        }

    def reset_pre_kickoff_scan_leg_outcomes(
        self,
        *,
        session_date: str = _PREKICKOFF_SCAN_LEG_RESET_DATE,
        settings: Any = None,
        force: bool = False,
    ) -> int:
        """
        One-time: clear scan_legs outcomes recorded before that leg's kickoff.

        Targets false WON/LOST written pre-kickoff (e.g. 2026-12-15 Baron /
        Glanowski). Idempotent via meta flag unless ``force``.
        """
        if not force and self.get_meta(_PREKICKOFF_SCAN_LEG_RESET_META):
            return 0
        reset = 0
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, start_time, settled_at, outcome
                FROM scan_legs
                WHERE customer_id = ? AND session_date = ?
                  AND outcome IS NOT NULL AND TRIM(outcome) != ''
                """,
                (self.customer_id, session_date),
            ).fetchall()
            for row in rows:
                settled = _parse_iso_timestamp(str(row["settled_at"] or ""))
                if settled is None:
                    continue
                kickoff_floor = _kickoff_not_before(
                    str(row["start_time"] or ""),
                    session_date=session_date,
                    settings=settings,
                )
                if kickoff_floor is None:
                    continue
                true_kickoff = kickoff_floor + _SCORELINE_KICKOFF_TOLERANCE
                if settled.astimezone(timezone.utc) < true_kickoff.astimezone(
                    timezone.utc
                ):
                    conn.execute(
                        """
                        UPDATE scan_legs
                        SET outcome = NULL, final_score = NULL, settled_at = NULL
                        WHERE customer_id = ? AND id = ?
                        """,
                        (self.customer_id, row["id"]),
                    )
                    reset += 1
        self.set_meta(_PREKICKOFF_SCAN_LEG_RESET_META, _utc_now())
        if reset:
            self.log_activity(
                (
                    f"Reset {reset} pre-kickoff scan_legs outcome(s) "
                    f"for {session_date}"
                ),
                level="warning",
                category="settle",
            )
        return reset

    def settle_outcomes_from_scorelines(
        self, *, session_date: Optional[str] = None, settings: Any = None
    ) -> dict[str, int]:
        """
        Backfill WON/LOST/VOID onto scan_legs and open tickets using
        ``leg_scorelines`` (PongData / manual results) — fallback only.

        Never overrides tickets/legs already settled (e.g. from SportyBet).
        An acca settles as a **loss as soon as any leg is lost**, even when
        other legs are still pending. Wins require every non-void leg won.
        Missing results retry on later scans; legs inside the post-kickoff
        expect window are skipped quietly.
        """
        session_date = session_date or _today()
        updated_legs = 0
        updated_tickets = 0
        with self._conn() as conn:
            score_rows = conn.execute(
                """
                SELECT match_id, player_a, player_b, winner, score_a, score_b,
                       session_date, settled_at, first_seen_at, match_order,
                       match_time
                FROM leg_scorelines
                WHERE customer_id = ? AND session_date = ?
                """,
                (self.customer_id, session_date),
            ).fetchall()
            if not score_rows:
                return {"scan_legs": 0, "tickets": 0}

            by_match_id: dict[str, list[sqlite3.Row]] = defaultdict(list)
            by_pair: dict[
                frozenset[tuple[str, ...]], list[sqlite3.Row]
            ] = defaultdict(list)
            for row in score_rows:
                mid = str(row["match_id"] or "").strip()
                if mid:
                    by_match_id[mid].append(row)
                pair = _pair_key(str(row["player_a"]), str(row["player_b"]))
                if pair is not None:
                    by_pair[pair].append(row)

            def _resolve_score(
                *,
                match_id: str,
                player_a: str,
                player_b: str,
                created_at: Optional[str] = None,
                start_time: Optional[str] = None,
            ) -> Optional[Mapping[str, Any]]:
                not_before = _kickoff_not_before(
                    start_time,
                    session_date=session_date,
                    settings=settings,
                )
                mid = (match_id or "").strip()
                if mid and mid in by_match_id:
                    picked = _pick_scoreline_for_leg(
                        by_match_id[mid],
                        created_at=created_at,
                        not_before=not_before,
                    )
                    if picked is not None:
                        return picked
                pair = _pair_key(player_a, player_b)
                if pair is None:
                    return None
                return _pick_scoreline_for_leg(
                    by_pair.get(pair, []),
                    created_at=created_at,
                    not_before=not_before,
                )

            unsettled = conn.execute(
                """
                SELECT id, match_id, player_a, player_b, selection, created_at,
                       start_time
                FROM scan_legs
                WHERE customer_id = ? AND session_date = ?
                  AND (outcome IS NULL OR outcome = '')
                """,
                (self.customer_id, session_date),
            ).fetchall()
            for leg in unsettled:
                start = (
                    str(leg["start_time"] or "")
                    if "start_time" in leg.keys()
                    else ""
                )
                score = _resolve_score(
                    match_id=str(leg["match_id"] or ""),
                    player_a=str(leg["player_a"] or ""),
                    player_b=str(leg["player_b"] or ""),
                    created_at=str(leg["created_at"] or ""),
                    start_time=start,
                )
                if score is None:
                    continue
                outcome = _outcome_from_scoreline(
                    selection=str(leg["selection"] or ""),
                    winner=str(score["winner"] or ""),
                )
                if outcome is None:
                    continue
                final = _final_score_for_leg(
                    leg_player_a=str(leg["player_a"] or ""),
                    leg_player_b=str(leg["player_b"] or ""),
                    score=score,
                )
                conn.execute(
                    """
                    UPDATE scan_legs
                    SET outcome = ?, final_score = ?, settled_at = ?
                    WHERE customer_id = ? AND id = ?
                    """,
                    (outcome, final, _utc_now(), self.customer_id, leg["id"]),
                )
                updated_legs += 1

            open_tickets = conn.execute(
                """
                SELECT ticket_id, legs_json, stake_ngn, total_odds, placed_at
                FROM tickets
                WHERE customer_id = ? AND session_date = ? AND status = 'open'
                """,
                (self.customer_id, session_date),
            ).fetchall()
            for ticket in open_tickets:
                legs = json.loads(ticket["legs_json"] or "[]")
                if not legs:
                    continue
                ticket_created = str(ticket["placed_at"] or "")
                outcomes: list[Optional[str]] = []
                pending = False
                for leg in legs:
                    start = str(leg.get("start_time") or "")
                    score = _resolve_score(
                        match_id=str(leg.get("match_id") or ""),
                        player_a=str(leg.get("player_a") or ""),
                        player_b=str(leg.get("player_b") or ""),
                        created_at=ticket_created,
                        start_time=start,
                    )
                    if score is None:
                        outcomes.append(None)
                        pending = True
                        continue
                    outcome = _outcome_from_scoreline(
                        selection=str(leg.get("selection") or ""),
                        winner=str(score["winner"] or ""),
                    )
                    if outcome is None:
                        outcomes.append(None)
                        pending = True
                        continue
                    outcomes.append(outcome)

                known = [o for o in outcomes if o is not None]
                if any(o == "LOST" for o in known):
                    result = "loss"
                elif pending or any(o is None for o in outcomes):
                    # Missing results retry next scan (win needs every leg).
                    continue
                elif known and all(o == "WON" for o in known):
                    # Voids ignored; all decisive legs won.
                    result = "win"
                elif known and all(o == "VOID" for o in known):
                    result = "void"
                elif known and all(o in {"WON", "VOID"} for o in known):
                    result = "win"
                else:
                    continue
                settled_at = _utc_now()
                conn.execute(
                    """
                    UPDATE tickets
                    SET result = ?, status = 'settled', settled_at = ?,
                        outcome = ?
                    WHERE customer_id = ? AND ticket_id = ?
                    """,
                    (
                        result,
                        settled_at,
                        result.upper() if result != "void" else "VOID",
                        self.customer_id,
                        ticket["ticket_id"],
                    ),
                )
                updated_tickets += 1
        return {"scan_legs": updated_legs, "tickets": updated_tickets}

    def import_shared_scorelines(
        self, *, source_customer_id: str = "owner", session_date: Optional[str] = None
    ) -> int:
        """Copy authoritative admin scorelines into this customer's ledger.

        Match outcomes are shared facts; tickets and P&L remain customer-scoped.
        Existing customer rows are never overwritten so a later reconciliation
        can still identify a conflict.
        """
        if self.customer_id == source_customer_id:
            return 0
        day = session_date or _today()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT match_id, player_a, player_b, winner, score_a, score_b,
                       session_date, settled_at, first_seen_at, match_order,
                       match_time
                FROM leg_scorelines
                WHERE customer_id = ? AND session_date = ?
                """,
                (source_customer_id, day),
            ).fetchall()
            copied = 0
            for row in rows:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO leg_scorelines(
                        customer_id, match_id, player_a, player_b, winner,
                        score_a, score_b, session_date, settled_at,
                        first_seen_at, match_order, match_time
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.customer_id,
                        row["match_id"], row["player_a"], row["player_b"],
                        row["winner"], row["score_a"], row["score_b"],
                        row["session_date"], row["settled_at"],
                        row["first_seen_at"], row["match_order"], row["match_time"],
                    ),
                )
                copied += int(cur.rowcount or 0)
            return copied

    def settle_from_shared_customer_outcomes(
        self, *, source_customer_id: str = "owner", session_date: Optional[str] = None
    ) -> dict[str, int]:
        """Apply settled admin leg outcomes to this customer's own tickets.

        The owner/customer ledger remains the source of the shared match fact;
        only tickets already present in this customer's ledger are changed.
        """
        if self.customer_id == source_customer_id:
            return {"scan_legs": 0, "tickets": 0}
        day = session_date or _today()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT match_id, selection, outcome, final_score
                FROM scan_legs
                WHERE customer_id = ? AND session_date = ?
                  AND UPPER(COALESCE(outcome, '')) IN ('WON', 'LOST', 'VOID')
                """,
                (source_customer_id, day),
            ).fetchall()
            outcomes = {
                (str(r["match_id"] or "").strip(), str(r["selection"] or "").strip().lower()):
                (str(r["outcome"]).upper(), r["final_score"])
                for r in rows
            }
            if not outcomes:
                return {"scan_legs": 0, "tickets": 0}
            updated_legs = 0
            for key, (outcome, final_score) in outcomes.items():
                cur = conn.execute(
                    """
                    UPDATE scan_legs SET outcome = ?, final_score = ?, settled_at = ?
                    WHERE customer_id = ? AND session_date = ? AND match_id = ?
                      AND LOWER(selection) = ? AND (outcome IS NULL OR outcome = '')
                    """,
                    (outcome, final_score, _utc_now(), self.customer_id, day, key[0], key[1]),
                )
                updated_legs += int(cur.rowcount or 0)

            updated_tickets = 0
            tickets = conn.execute(
                """SELECT ticket_id, legs_json FROM tickets
                   WHERE customer_id = ? AND session_date = ? AND status = 'open'""",
                (self.customer_id, day),
            ).fetchall()
            for ticket in tickets:
                legs = json.loads(ticket["legs_json"] or "[]")
                leg_results = []
                for leg in legs:
                    key = (str(leg.get("match_id") or "").strip(), str(leg.get("selection") or "").strip().lower())
                    item = outcomes.get(key)
                    leg_results.append(item[0] if item else None)
                if not leg_results or any(x is None for x in leg_results):
                    continue
                if "LOST" in leg_results:
                    result, label = "loss", "LOSS"
                elif all(x == "VOID" for x in leg_results):
                    result, label = "void", "VOID"
                elif all(x in {"WON", "VOID"} for x in leg_results):
                    result, label = "win", "WIN"
                else:
                    continue
                conn.execute(
                    """UPDATE tickets SET result = ?, status = 'settled', settled_at = ?, outcome = ?
                       WHERE customer_id = ? AND ticket_id = ? AND status = 'open'""",
                    (result, _utc_now(), label, self.customer_id, ticket["ticket_id"]),
                )
                updated_tickets += 1
            return {"scan_legs": updated_legs, "tickets": updated_tickets}

    @staticmethod
    def _slice_leg_stats(rows: Sequence[Any]) -> dict[str, Any]:
        """Count / settled WR / flat-1u ROI for a subset of scan_legs rows."""
        count = len(rows)
        settled = [
            r for r in rows if (r["outcome"] or "").upper() in {"WON", "LOST"}
        ]
        wins = sum(1 for r in settled if (r["outcome"] or "").upper() == "WON")
        losses = sum(1 for r in settled if (r["outcome"] or "").upper() == "LOST")
        settled_n = wins + losses
        win_rate = (wins / settled_n) if settled_n else None
        pnl_u = 0.0
        odds_vals: list[float] = []
        for r in settled:
            try:
                odds = float(r["scan_odds"] or 0.0)
            except (TypeError, ValueError):
                continue
            if odds > 1.0:
                odds_vals.append(odds)
            if (r["outcome"] or "").upper() == "WON":
                pnl_u += odds - 1.0
            elif (r["outcome"] or "").upper() == "LOST":
                pnl_u -= 1.0
        roi = (pnl_u / settled_n) if settled_n else None
        return {
            "count": count,
            "settled": settled_n,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4) if win_rate is not None else None,
            "avg_odds": (
                round(sum(odds_vals) / len(odds_vals), 4) if odds_vals else None
            ),
            "pnl_u": round(pnl_u, 4),
            "roi": round(roi, 4) if roi is not None else None,
        }

    def logged_leg_stats(
        self, *, session_date: Optional[str] = None
    ) -> dict[str, Any]:
        """
        Forensic summary of logged scan legs for progress toward 100+ legs.

        Returns counted legs, settled win rate, average implied win rate from
        scan odds (1/odds), a simple flat-1u ROI on settled legs, plus
        ``by_fade_cold_opp`` and ``double_signal`` breakdowns.
        """
        clauses = ["customer_id = ?"]
        params: list[Any] = [self.customer_id]
        if session_date:
            clauses.append("session_date = ?")
            params.append(session_date)
        where = " AND ".join(clauses)
        from tt_elite_bot.tournaments import (
            TOURNAMENT_TT_ELITE,
            tournament_name_for,
        )

        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT scan_odds, status, outcome, fade_cold_opp,
                       same_day_net, opp_same_day_net,
                       tournament_id, tournament_name
                FROM scan_legs
                WHERE {where}
                """,
                params,
            ).fetchall()
        total = len(rows)
        qualified = sum(1 for r in rows if r["status"] in {"clean", "qualified"})
        rejected = sum(1 for r in rows if r["status"] == "rejected")
        settled = [
            r for r in rows if (r["outcome"] or "").upper() in {"WON", "LOST"}
        ]
        wins = sum(1 for r in settled if (r["outcome"] or "").upper() == "WON")
        losses = sum(1 for r in settled if (r["outcome"] or "").upper() == "LOST")
        settled_n = wins + losses
        win_rate = (wins / settled_n) if settled_n else None
        implied_rates = []
        for r in settled:
            try:
                odds = float(r["scan_odds"] or 0.0)
            except (TypeError, ValueError):
                continue
            if odds > 1.0:
                implied_rates.append(1.0 / odds)
        implied_rate = (
            sum(implied_rates) / len(implied_rates) if implied_rates else None
        )
        # Flat 1u ROI on settled legs: win pays (odds-1), loss loses 1.
        pnl_u = 0.0
        for r in settled:
            try:
                odds = float(r["scan_odds"] or 0.0)
            except (TypeError, ValueError):
                continue
            if (r["outcome"] or "").upper() == "WON":
                pnl_u += odds - 1.0
            elif (r["outcome"] or "").upper() == "LOST":
                pnl_u -= 1.0
        roi = (pnl_u / settled_n) if settled_n else None

        def _is_fade(row: Any) -> bool:
            try:
                return int(row["fade_cold_opp"] or 0) == 1
            except (TypeError, ValueError, KeyError):
                return False

        fade_true = [r for r in rows if _is_fade(r)]
        fade_false = [r for r in rows if not _is_fade(r)]
        double_signal = [
            r
            for r in rows
            if _is_fade(r)
            and r["same_day_net"] is not None
            and int(r["same_day_net"]) >= 2
        ]

        by_tournament: dict[str, Any] = {}
        grouped: dict[str, list[Any]] = defaultdict(list)
        names: dict[str, str] = {}
        for r in rows:
            keys = r.keys()
            tid = TOURNAMENT_TT_ELITE
            tname = tournament_name_for(tid)
            if "tournament_id" in keys and r["tournament_id"]:
                tid = str(r["tournament_id"]).strip() or tid
            if "tournament_name" in keys and r["tournament_name"]:
                tname = str(r["tournament_name"]).strip() or tournament_name_for(tid)
            else:
                tname = tournament_name_for(tid)
            grouped[tid].append(r)
            names[tid] = tname
        for tid, group in grouped.items():
            clean_rows = [
                r for r in group if r["status"] in {"clean", "qualified"}
            ]
            by_tournament[tid] = {
                "tournament_id": tid,
                "tournament_name": names.get(tid) or tournament_name_for(tid),
                "all": self._slice_leg_stats(group),
                "clean": self._slice_leg_stats(clean_rows),
            }

        return {
            "logged_legs": total,
            "qualified_legs": qualified,
            "rejected_legs": rejected,
            "settled_legs": settled_n,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4) if win_rate is not None else None,
            "implied_rate": (
                round(implied_rate, 4) if implied_rate is not None else None
            ),
            "roi": round(roi, 4) if roi is not None else None,
            "target_legs": 100,
            "progress_pct": round(min(100.0, total / 100.0 * 100.0), 1),
            "by_fade_cold_opp": {
                "true": self._slice_leg_stats(fade_true),
                "false": self._slice_leg_stats(fade_false),
            },
            "double_signal": self._slice_leg_stats(double_signal),
            "by_tournament": by_tournament,
        }

    # --- reconciliation (additive; never settles tickets) ---

    def record_audit_event(
        self,
        event_type: str,
        message: str,
        *,
        customer_id: Optional[str] = None,
        subject_key: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> int:
        """Append a customer-scoped audit row (idempotent schema; always inserts)."""
        cid = (customer_id or "").strip() or self.customer_id
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_events(
                    customer_id, event_type, subject_key, message,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    (event_type or "event").strip() or "event",
                    (subject_key or "").strip() or None,
                    message or "",
                    json.dumps(dict(payload or {}), default=str),
                    _utc_now(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_audit_events(
        self,
        *,
        customer_id: Optional[str] = None,
        limit: int = 50,
        event_type: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        cid = (customer_id or "").strip() or self.customer_id
        clauses = ["customer_id = ?"]
        params: list[Any] = [cid]
        if event_type:
            clauses.append("event_type = ?")
            params.append(str(event_type).strip())
        params.append(int(limit))
        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, customer_id, event_type, subject_key, message,
                       payload_json, created_at
                FROM audit_events
                WHERE {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            payload: Any = {}
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                payload = {}
            out.append(
                {
                    "id": r["id"],
                    "customer_id": r["customer_id"],
                    "event_type": r["event_type"],
                    "subject_key": r["subject_key"],
                    "message": r["message"],
                    "payload": payload,
                    "created_at": r["created_at"],
                }
            )
        return out

    def record_reconciliation_mismatch(
        self,
        *,
        customer_id: Optional[str] = None,
        match_tier: str,
        sportybet_ticket_id: str = "",
        booking_code: str = "",
        composite_key: str,
        local_ticket_id: str = "",
        open_bets_status: str,
        history_status: str,
        open_bets_payload: Optional[Mapping[str, Any]] = None,
        history_payload: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """
        Mark open-bets vs history disagreement as ``reconciliation_pending``.

        Preserves both observations. Does not change ticket settlement status.
        """
        from tt_elite_bot.reconciliation import (
            normalize_booking_code,
            normalize_sportybet_ticket_id,
            open_bets_vs_history_disagree,
        )

        if not open_bets_vs_history_disagree(open_bets_status, history_status):
            return {"recorded": False, "reason": "no_disagreement"}
        cid = (customer_id or "").strip() or self.customer_id
        sb = normalize_sportybet_ticket_id(sportybet_ticket_id)
        booking = normalize_booking_code(booking_code)
        composite = (composite_key or "").strip()
        if not composite:
            return {"recorded": False, "reason": "missing_composite_key"}
        now = _utc_now()
        with self._conn() as conn:
            existing = conn.execute(
                """
                SELECT id FROM reconciliation_observations
                WHERE customer_id = ? AND composite_key = ?
                  AND state = 'reconciliation_pending'
                """,
                (cid, composite),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE reconciliation_observations
                    SET match_tier = ?,
                        sportybet_ticket_id = COALESCE(?, sportybet_ticket_id),
                        booking_code = COALESCE(?, booking_code),
                        local_ticket_id = COALESCE(?, local_ticket_id),
                        open_bets_status = ?,
                        history_status = ?,
                        open_bets_payload_json = ?,
                        history_payload_json = ?,
                        updated_at = ?
                    WHERE id = ? AND customer_id = ?
                    """,
                    (
                        match_tier,
                        sb or None,
                        booking or None,
                        (local_ticket_id or "").strip() or None,
                        open_bets_status,
                        history_status,
                        json.dumps(dict(open_bets_payload or {}), default=str),
                        json.dumps(dict(history_payload or {}), default=str),
                        now,
                        existing["id"],
                        cid,
                    ),
                )
                row_id = int(existing["id"])
                created = False
            else:
                cur = conn.execute(
                    """
                    INSERT INTO reconciliation_observations(
                        customer_id, match_tier, sportybet_ticket_id,
                        booking_code, composite_key, local_ticket_id, state,
                        open_bets_status, history_status,
                        open_bets_payload_json, history_payload_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'reconciliation_pending',
                              ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        match_tier,
                        sb or None,
                        booking or None,
                        composite,
                        (local_ticket_id or "").strip() or None,
                        open_bets_status,
                        history_status,
                        json.dumps(dict(open_bets_payload or {}), default=str),
                        json.dumps(dict(history_payload or {}), default=str),
                        now,
                        now,
                    ),
                )
                row_id = int(cur.lastrowid or 0)
                created = True
        self.record_audit_event(
            "reconciliation_pending",
            (
                f"Open bets ({open_bets_status}) vs history ({history_status}) "
                f"disagree for {booking or sb or composite} "
                f"(tier={match_tier}); both observations preserved"
            ),
            customer_id=cid,
            subject_key=composite,
            payload={
                "reconciliation_id": row_id,
                "match_tier": match_tier,
                "sportybet_ticket_id": sb,
                "booking_code": booking,
                "local_ticket_id": local_ticket_id,
                "open_bets_status": open_bets_status,
                "history_status": history_status,
                "created": created,
            },
        )
        return {
            "recorded": True,
            "created": created,
            "id": row_id,
            "state": "reconciliation_pending",
            "customer_id": cid,
            "composite_key": composite,
        }

    def list_reconciliation_pending(
        self,
        *,
        customer_id: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        cid = (customer_id or "").strip() or self.customer_id
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, customer_id, match_tier, sportybet_ticket_id,
                       booking_code, composite_key, local_ticket_id, state,
                       open_bets_status, history_status,
                       open_bets_payload_json, history_payload_json,
                       created_at, updated_at, resolved_at
                FROM reconciliation_observations
                WHERE customer_id = ? AND state = 'reconciliation_pending'
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (cid, int(limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            ob_payload: Any = {}
            hist_payload: Any = {}
            try:
                ob_payload = json.loads(r["open_bets_payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                pass
            try:
                hist_payload = json.loads(r["history_payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                pass
            out.append(
                {
                    "id": r["id"],
                    "customer_id": r["customer_id"],
                    "match_tier": r["match_tier"],
                    "sportybet_ticket_id": r["sportybet_ticket_id"],
                    "booking_code": r["booking_code"],
                    "composite_key": r["composite_key"],
                    "local_ticket_id": r["local_ticket_id"],
                    "state": r["state"],
                    "open_bets_status": r["open_bets_status"],
                    "history_status": r["history_status"],
                    "open_bets_payload": ob_payload,
                    "history_payload": hist_payload,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "resolved_at": r["resolved_at"],
                }
            )
        return out

    def reconciliation_pending_ticket_ids(
        self, *, customer_id: Optional[str] = None
    ) -> set[str]:
        """Local ticket ids currently marked reconciliation_pending."""
        ids: set[str] = set()
        for row in self.list_reconciliation_pending(customer_id=customer_id):
            tid = str(row.get("local_ticket_id") or "").strip()
            if tid:
                ids.add(tid)
        return ids

    def tickets_treated_as_open_for_exclusion(
        self,
        *,
        customer_id: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """
        Tickets that must be treated as open for duplicate / leg exclusion.

        Includes ledger ``status='open'`` plus any ticket referenced by an
        active ``reconciliation_pending`` observation (even if already settled
        locally). Never silently drops pending tickets from exclusion.
        """
        pending_ids = self.reconciliation_pending_ticket_ids(
            customer_id=customer_id
        )
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for ticket in self.list_tickets(limit=limit):
            tid = str(ticket.get("ticket_id") or "")
            status = str(ticket.get("status") or "").strip().lower()
            if status == "open" or tid in pending_ids:
                out.append(ticket)
                seen.add(tid)
        # Pending rows may reference tickets older than list_tickets limit —
        # still surface identity for exclusion callers via payload legs.
        for row in self.list_reconciliation_pending(customer_id=customer_id):
            tid = str(row.get("local_ticket_id") or "").strip()
            if tid and tid not in seen:
                payload = row.get("open_bets_payload") or row.get(
                    "history_payload"
                ) or {}
                legs = []
                if isinstance(payload, Mapping):
                    legs = list(payload.get("legs") or [])
                out.append(
                    {
                        "ticket_id": tid,
                        "booking_code": row.get("booking_code"),
                        "sportybet_ticket_id": row.get("sportybet_ticket_id"),
                        "status": "reconciliation_pending",
                        "legs": legs,
                        "bet_type": (
                            payload.get("bet_type")
                            if isinstance(payload, Mapping)
                            else None
                        ),
                        "stake_ngn": (
                            payload.get("stake_ngn")
                            if isinstance(payload, Mapping)
                            else 0
                        ),
                        "tournament_id": (
                            payload.get("tournament_id")
                            if isinstance(payload, Mapping)
                            else ""
                        ),
                        "placed_at": (
                            payload.get("placed_at")
                            if isinstance(payload, Mapping)
                            else None
                        ),
                    }
                )
                seen.add(tid)
        return out

    def apply_open_vs_history_reconciliation(
        self,
        *,
        customer_id: Optional[str] = None,
        open_bets: Sequence[Mapping[str, Any]],
        history: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """
        Compare SportyBet open-bets cards vs history cards; record mismatches.

        Matching order: sportybet_ticket_id → booking_code → composite_key.
        Does not settle or reopen tickets.
        """
        from tt_elite_bot.reconciliation import (
            STATUS_ABSENT,
            STATUS_OPEN,
            STATUS_SETTLED,
            STATUS_UNKNOWN,
            open_bets_vs_history_disagree,
            resolve_match_tier,
            ticket_match_keys,
        )

        cid = (customer_id or "").strip() or self.customer_id
        recorded = 0
        checked = 0

        def _status_of(item: Mapping[str, Any], *, default_open: bool) -> str:
            raw = str(item.get("status") or "").strip().lower()
            if raw in {STATUS_OPEN, "unsettled", "pending"}:
                return STATUS_OPEN
            if raw in {STATUS_SETTLED, "won", "lost", "void", "cashout", "win", "loss"}:
                return STATUS_SETTLED
            if raw in {STATUS_ABSENT, "missing"}:
                return STATUS_ABSENT
            if raw:
                return STATUS_UNKNOWN
            return STATUS_OPEN if default_open else STATUS_UNKNOWN

        history_list = [h for h in history if isinstance(h, Mapping)]
        open_list = [o for o in open_bets if isinstance(o, Mapping)]

        # Index history by each match tier for reverse lookup.
        hist_by_sb: dict[str, Mapping[str, Any]] = {}
        hist_by_booking: dict[str, Mapping[str, Any]] = {}
        hist_by_composite: dict[str, Mapping[str, Any]] = {}
        for h in history_list:
            keys = ticket_match_keys(h, customer_id=cid)
            if keys["sportybet_ticket_id"]:
                hist_by_sb[keys["sportybet_ticket_id"]] = h
            if keys["booking_code"]:
                hist_by_booking[keys["booking_code"]] = h
            hist_by_composite[keys["composite_key"]] = h

        for ob in open_list:
            checked += 1
            ob_keys = ticket_match_keys(ob, customer_id=cid)
            matched: Optional[Mapping[str, Any]] = None
            tier = "composite_key"
            if ob_keys["sportybet_ticket_id"] and ob_keys[
                "sportybet_ticket_id"
            ] in hist_by_sb:
                matched = hist_by_sb[ob_keys["sportybet_ticket_id"]]
                tier = "sportybet_ticket_id"
            elif ob_keys["booking_code"] and ob_keys["booking_code"] in hist_by_booking:
                matched = hist_by_booking[ob_keys["booking_code"]]
                tier = "booking_code"
            elif ob_keys["composite_key"] in hist_by_composite:
                matched = hist_by_composite[ob_keys["composite_key"]]
                tier = "composite_key"

            ob_status = _status_of(ob, default_open=True)
            if matched is None:
                # Present in open bets but not in history feed — pending if we
                # expected a history row (caller may pass partial history).
                hist_status = STATUS_ABSENT
            else:
                hist_status = _status_of(matched, default_open=False)
                resolved = resolve_match_tier(ob, matched, customer_id=cid)
                if resolved:
                    tier = resolved

            if not open_bets_vs_history_disagree(ob_status, hist_status):
                continue
            result = self.record_reconciliation_mismatch(
                customer_id=cid,
                match_tier=tier,
                sportybet_ticket_id=ob_keys["sportybet_ticket_id"],
                booking_code=ob_keys["booking_code"],
                composite_key=ob_keys["composite_key"],
                local_ticket_id=str(
                    ob.get("local_ticket_id") or ob.get("ticket_id") or ""
                ),
                open_bets_status=ob_status,
                history_status=hist_status,
                open_bets_payload=dict(ob),
                history_payload=dict(matched) if matched else {},
            )
            if result.get("recorded"):
                recorded += 1

        # History says settled/open but open-bets feed lacks the ticket.
        open_composites = {
            ticket_match_keys(o, customer_id=cid)["composite_key"] for o in open_list
        }
        open_sbs = {
            ticket_match_keys(o, customer_id=cid)["sportybet_ticket_id"]
            for o in open_list
            if ticket_match_keys(o, customer_id=cid)["sportybet_ticket_id"]
        }
        open_bookings = {
            ticket_match_keys(o, customer_id=cid)["booking_code"]
            for o in open_list
            if ticket_match_keys(o, customer_id=cid)["booking_code"]
        }
        for h in history_list:
            checked += 1
            h_keys = ticket_match_keys(h, customer_id=cid)
            hist_status = _status_of(h, default_open=False)
            present = (
                (h_keys["sportybet_ticket_id"] and h_keys["sportybet_ticket_id"] in open_sbs)
                or (h_keys["booking_code"] and h_keys["booking_code"] in open_bookings)
                or h_keys["composite_key"] in open_composites
            )
            if present:
                continue
            # Only flag when history claims still-open (open bets should show it)
            # or when a settled history row conflicts with a known local open.
            if hist_status != STATUS_OPEN:
                continue
            result = self.record_reconciliation_mismatch(
                customer_id=cid,
                match_tier=(
                    "sportybet_ticket_id"
                    if h_keys["sportybet_ticket_id"]
                    else (
                        "booking_code"
                        if h_keys["booking_code"]
                        else "composite_key"
                    )
                ),
                sportybet_ticket_id=h_keys["sportybet_ticket_id"],
                booking_code=h_keys["booking_code"],
                composite_key=h_keys["composite_key"],
                local_ticket_id=str(
                    h.get("local_ticket_id") or h.get("ticket_id") or ""
                ),
                open_bets_status=STATUS_ABSENT,
                history_status=hist_status,
                open_bets_payload={},
                history_payload=dict(h),
            )
            if result.get("recorded"):
                recorded += 1

        return {
            "checked": checked,
            "recorded": recorded,
            "customer_id": cid,
        }
