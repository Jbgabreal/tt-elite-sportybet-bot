"""SQLite ledger for tickets, scorelines, kill-switch, and duplicate locks."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return date.today().isoformat()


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
    flag: str  # swept_0_3 | hot | cold
    reason: str
    weight: float


class Ledger:
    """Persistent store for risk state and session learning."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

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
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    booking_code TEXT,
                    total_odds REAL NOT NULL,
                    stake_ngn REAL NOT NULL,
                    result TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    placed_at TEXT NOT NULL,
                    settled_at TEXT,
                    legs_json TEXT NOT NULL,
                    session_date TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS leg_scorelines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    match_id TEXT NOT NULL,
                    player_a TEXT NOT NULL,
                    player_b TEXT NOT NULL,
                    winner TEXT NOT NULL,
                    score_a INTEGER NOT NULL,
                    score_b INTEGER NOT NULL,
                    session_date TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    UNIQUE(match_id, session_date)
                );

                CREATE TABLE IF NOT EXISTS player_session_flags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    player TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    flag TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    created_at TEXT NOT NULL,
                    UNIQUE(player, session_date, flag)
                );

                CREATE TABLE IF NOT EXISTS duplicate_locks (
                    lock_key TEXT PRIMARY KEY,
                    match_ids_json TEXT NOT NULL,
                    start_time TEXT,
                    created_at TEXT NOT NULL,
                    ticket_id TEXT
                );

                CREATE TABLE IF NOT EXISTS daily_stats (
                    day TEXT PRIMARY KEY,
                    bets_count INTEGER NOT NULL DEFAULT 0,
                    loss_ngn REAL NOT NULL DEFAULT 0,
                    stake_ngn REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS dashboard_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT 'info',
                    category TEXT NOT NULL DEFAULT 'general',
                    message TEXT NOT NULL,
                    payload_json TEXT
                );

                CREATE TABLE IF NOT EXISTS scan_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                    game_id TEXT NOT NULL,
                    side_key TEXT NOT NULL,
                    side_index INTEGER NOT NULL DEFAULT 0,
                    selection TEXT NOT NULL DEFAULT '',
                    earliest_odds REAL NOT NULL,
                    latest_odds REAL NOT NULL,
                    session_date TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (game_id, side_key, session_date)
                );
                """
            )
            self._ensure_column(conn, "scan_history", "clean_json", "TEXT")
            self._ensure_column(conn, "scan_history", "rejected_json", "TEXT")
            self._ensure_column(conn, "scan_history", "source", "TEXT")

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

    # --- meta / kill switch / consecutive losses ---

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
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
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO tickets(
                    ticket_id, booking_code, total_odds, stake_ngn, result,
                    status, placed_at, settled_at, legs_json, session_date
                ) VALUES (?, ?, ?, ?, NULL, 'open', ?, NULL, ?, ?)
                """,
                (
                    ticket_id,
                    booking_code,
                    total_odds,
                    stake_ngn,
                    _utc_now(),
                    json.dumps(legs),
                    session_date or _today(),
                ),
            )

    def settle_ticket(self, ticket_id: str, result: str) -> SettledTicket:
        if result not in {"win", "loss", "void"}:
            raise ValueError(f"Invalid result: {result}")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown ticket: {ticket_id}")
            settled_at = _utc_now()
            conn.execute(
                """
                UPDATE tickets
                SET result = ?, status = 'settled', settled_at = ?
                WHERE ticket_id = ?
                """,
                (result, settled_at, ticket_id),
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
        day = day or _today()
        conn.execute(
            "INSERT OR IGNORE INTO daily_stats(day, bets_count, loss_ngn, stake_ngn) "
            "VALUES (?, 0, 0, 0)",
            (day,),
        )
        return day

    def get_daily_stats(self, day: Optional[str] = None) -> dict[str, float | int | str]:
        day = day or _today()
        with self._conn() as conn:
            self._ensure_daily(conn, day)
            row = conn.execute(
                "SELECT * FROM daily_stats WHERE day = ?", (day,)
            ).fetchone()
            return {
                "day": row["day"],
                "bets_count": int(row["bets_count"]),
                "loss_ngn": float(row["loss_ngn"]),
                "stake_ngn": float(row["stake_ngn"]),
            }

    def increment_daily_bet(self, stake_ngn: float, day: Optional[str] = None) -> None:
        with self._conn() as conn:
            day = self._ensure_daily(conn, day)
            conn.execute(
                """
                UPDATE daily_stats
                SET bets_count = bets_count + 1,
                    stake_ngn = stake_ngn + ?
                WHERE day = ?
                """,
                (stake_ngn, day),
            )

    def add_daily_loss(self, loss_ngn: float, day: Optional[str] = None) -> None:
        with self._conn() as conn:
            day = self._ensure_daily(conn, day)
            conn.execute(
                """
                UPDATE daily_stats
                SET loss_ngn = loss_ngn + ?
                WHERE day = ?
                """,
                (loss_ngn, day),
            )

    # --- duplicate locks ---

    @staticmethod
    def make_lock_key(
        match_ids: list[str] | list[tuple[str, str]],
        start_time: Optional[str] = None,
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
            return f"{base}@{start_time}"
        return base

    def has_duplicate_lock(self, lock_key: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM duplicate_locks WHERE lock_key = ?", (lock_key,)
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
                "SELECT 1 FROM duplicate_locks WHERE lock_key = ?", (lock_key,)
            ).fetchone()
            if existing:
                return False
            conn.execute(
                """
                INSERT INTO duplicate_locks(
                    lock_key, match_ids_json, start_time, created_at, ticket_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    lock_key,
                    json.dumps(match_ids),
                    start_time,
                    _utc_now(),
                    ticket_id,
                ),
            )
            return True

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
    ) -> None:
        session_date = session_date or _today()
        settled_at = _utc_now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO leg_scorelines(
                    match_id, player_a, player_b, winner, score_a, score_b,
                    session_date, settled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(match_id, session_date) DO UPDATE SET
                    winner = excluded.winner,
                    score_a = excluded.score_a,
                    score_b = excluded.score_b,
                    settled_at = excluded.settled_at
                """,
                (
                    match_id,
                    player_a,
                    player_b,
                    winner,
                    score_a,
                    score_b,
                    session_date,
                    settled_at,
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
                    player, session_date, flag, reason, weight, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(player, session_date, flag) DO UPDATE SET
                    reason = excluded.reason,
                    weight = excluded.weight,
                    created_at = excluded.created_at
                """,
                (player, session_date, flag, reason, weight, _utc_now()),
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
                WHERE lower(player) = lower(?) AND session_date = ?
                """,
                (player, session_date),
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
                WHERE game_id = ? AND side_key = ? AND session_date = ?
                """,
                (game_id, side_key, session_date),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO prematch_odds(
                        game_id, side_key, side_index, selection,
                        earliest_odds, latest_odds, session_date,
                        first_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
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
                WHERE game_id = ? AND side_key = ? AND session_date = ?
                """,
                (
                    float(odds),
                    side_index,
                    selection,
                    now,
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
                WHERE game_id = ? AND side_key = ? AND session_date = ?
                """,
                (game_id, side_key, session_date),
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
                "DELETE FROM prematch_odds WHERE session_date != ?",
                (keep_session_date,),
            )
            deleted = int(cur.rowcount or 0)
            if keep_game_ids is not None:
                ids = [str(g).strip() for g in keep_game_ids if str(g).strip()]
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    cur2 = conn.execute(
                        f"""
                        DELETE FROM prematch_odds
                        WHERE session_date = ? AND game_id NOT IN ({placeholders})
                        """,
                        (keep_session_date, *ids),
                    )
                    deleted += int(cur2.rowcount or 0)
                else:
                    cur2 = conn.execute(
                        "DELETE FROM prematch_odds WHERE session_date = ?",
                        (keep_session_date,),
                    )
                    deleted += int(cur2.rowcount or 0)
            return deleted

    # --- dashboard settings ---

    def get_dashboard_setting(
        self, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM dashboard_settings WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_dashboard_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO dashboard_settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_all_dashboard_settings(self) -> dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT key, value FROM dashboard_settings"
            ).fetchall()
            return {r["key"]: r["value"] for r in rows}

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
                INSERT INTO activity_log(created_at, level, category, message, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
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
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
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
        source: str = "web",
    ) -> dict[str, Any]:
        """Persist a scan summary for PASS/QUALIFY audit (SQLite + JSONL)."""
        created_at = _utc_now()
        booking_codes = booking_codes or []
        tickets = tickets or []
        watch = watch or []
        clean_legs = clean_legs or []
        rejected = rejected or []
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO scan_history(
                    created_at, status, reason, booking_codes_json, tickets_json,
                    watch_json, clean_json, rejected_json, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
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

    def list_scans(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, status, reason, booking_codes_json,
                       tickets_json, watch_json, clean_json, rejected_json, source
                FROM scan_history
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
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
                       status, placed_at, settled_at, legs_json, session_date
                FROM tickets
                ORDER BY placed_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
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
                        "legs": json.loads(r["legs_json"] or "[]"),
                        "session_date": r["session_date"],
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
                ORDER BY settled_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def pnl_summary(self) -> dict[str, Any]:
        """Aggregate P&L from settled tickets (wins credit stake*(odds-1))."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT result, stake_ngn, total_odds, status
                FROM tickets
                """
            ).fetchall()
        open_count = 0
        wins = 0
        losses = 0
        voids = 0
        staked = 0.0
        pnl = 0.0
        for r in rows:
            stake = float(r["stake_ngn"])
            odds = float(r["total_odds"])
            if r["status"] == "open" or r["result"] is None:
                open_count += 1
                continue
            staked += stake
            if r["result"] == "win":
                wins += 1
                pnl += stake * (odds - 1.0)
            elif r["result"] == "loss":
                losses += 1
                pnl -= stake
            else:
                voids += 1
        return {
            "open_tickets": open_count,
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "staked_ngn": round(staked, 2),
            "pnl_ngn": round(pnl, 2),
        }
