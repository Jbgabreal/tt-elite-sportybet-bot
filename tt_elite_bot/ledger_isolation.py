"""
One-time, idempotent ``customer_id`` isolation for the SQLite ledger.

Before any data change, an existing database that has not yet recorded
``customer_isolation_v1`` is copied to ``{stem}.backup-{UTC}.db`` beside the
original. The original is never deleted. Fresh databases (no file yet) are
created with the isolated schema and only then marked migrated, so they are
not backed up.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MIGRATION_ID = "customer_isolation_v1"
OWNER_CUSTOMER_ID = "owner"

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Canonical table DDL (no IF NOT EXISTS). Fresh installs and rebuilds share it.
_TABLE_SQL: dict[str, str] = {
    "meta": """
        CREATE TABLE meta (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (customer_id, key)
        )
    """,
    "tickets": """
        CREATE TABLE tickets (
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
            scan_odds REAL,
            booking_odds REAL,
            odds_drift REAL,
            mode TEXT,
            outcome TEXT,
            bet_type TEXT,
            tournament_id TEXT,
            tournament_name TEXT,
            sportybet_ticket_id TEXT,
            PRIMARY KEY (customer_id, ticket_id)
        )
    """,
    "leg_scorelines": """
        CREATE TABLE leg_scorelines (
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
            first_seen_at TEXT,
            match_order INTEGER,
            match_time TEXT,
            UNIQUE(customer_id, match_id, session_date)
        )
    """,
    "player_session_flags": """
        CREATE TABLE player_session_flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL DEFAULT 'owner',
            player TEXT NOT NULL,
            session_date TEXT NOT NULL,
            flag TEXT NOT NULL,
            reason TEXT NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0,
            created_at TEXT NOT NULL,
            UNIQUE(customer_id, player, session_date, flag)
        )
    """,
    "duplicate_locks": """
        CREATE TABLE duplicate_locks (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            lock_key TEXT NOT NULL,
            match_ids_json TEXT NOT NULL,
            start_time TEXT,
            created_at TEXT NOT NULL,
            ticket_id TEXT,
            PRIMARY KEY (customer_id, lock_key)
        )
    """,
    "daily_stats": """
        CREATE TABLE daily_stats (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            day TEXT NOT NULL,
            bets_count INTEGER NOT NULL DEFAULT 0,
            loss_ngn REAL NOT NULL DEFAULT 0,
            stake_ngn REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (customer_id, day)
        )
    """,
    "dashboard_settings": """
        CREATE TABLE dashboard_settings (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (customer_id, key)
        )
    """,
    "activity_log": """
        CREATE TABLE activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL DEFAULT 'owner',
            created_at TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            category TEXT NOT NULL DEFAULT 'general',
            message TEXT NOT NULL,
            payload_json TEXT
        )
    """,
    "scan_history": """
        CREATE TABLE scan_history (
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
        )
    """,
    "prematch_odds": """
        CREATE TABLE prematch_odds (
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
        )
    """,
    "scan_legs": """
        CREATE TABLE scan_legs (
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
            tournament_id TEXT,
            tournament_name TEXT,
            outcome TEXT,
            final_score TEXT,
            settled_at TEXT,
            UNIQUE(customer_id, session_date, match_id, selection, scan_odds, status)
        )
    """,
    "same_day_form": """
        CREATE TABLE same_day_form (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            player TEXT NOT NULL,
            session_date TEXT NOT NULL,
            wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'unknown',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (customer_id, player, session_date)
        )
    """,
    "leg_blocklist": """
        CREATE TABLE leg_blocklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL DEFAULT 'owner',
            session_date TEXT NOT NULL,
            match_key TEXT NOT NULL,
            reason TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            bet_type TEXT,
            UNIQUE(customer_id, session_date, match_key, source)
        )
    """,
    "failed_combos": """
        CREATE TABLE failed_combos (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            signature TEXT NOT NULL,
            session_date TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            PRIMARY KEY (customer_id, signature, session_date)
        )
    """,
    "clean_leg_alerts": """
        CREATE TABLE clean_leg_alerts (
            customer_id TEXT NOT NULL DEFAULT 'owner',
            session_date TEXT NOT NULL,
            alert_key TEXT NOT NULL,
            selection TEXT NOT NULL DEFAULT '',
            last_odds REAL NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            last_sent_at TEXT,
            PRIMARY KEY (customer_id, session_date, alert_key)
        )
    """,
    "reconciliation_observations": """
        CREATE TABLE reconciliation_observations (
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
        )
    """,
    "audit_events": """
        CREATE TABLE audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL DEFAULT 'owner',
            event_type TEXT NOT NULL,
            subject_key TEXT,
            message TEXT NOT NULL,
            payload_json TEXT,
            created_at TEXT NOT NULL
        )
    """,
}

# Primary keys that must include customer_id. Compared exactly.
_REQUIRED_PK: dict[str, tuple[str, ...]] = {
    "meta": ("customer_id", "key"),
    "tickets": ("customer_id", "ticket_id"),
    "duplicate_locks": ("customer_id", "lock_key"),
    "daily_stats": ("customer_id", "day"),
    "dashboard_settings": ("customer_id", "key"),
    "prematch_odds": ("customer_id", "game_id", "side_key", "session_date"),
    "same_day_form": ("customer_id", "player", "session_date"),
    "failed_combos": ("customer_id", "signature", "session_date"),
    "clean_leg_alerts": ("customer_id", "session_date", "alert_key"),
}

# Surrogate-key tables whose UNIQUE must include customer_id.
# scan_legs is included so two customers can log the same fixture without
# INSERT OR IGNORE dropping one of them.
_REQUIRED_UNIQUE: dict[str, tuple[str, ...]] = {
    "leg_scorelines": ("customer_id", "match_id", "session_date"),
    "player_session_flags": ("customer_id", "player", "session_date", "flag"),
    "leg_blocklist": ("customer_id", "session_date", "match_key", "source"),
    "scan_legs": (
        "customer_id",
        "session_date",
        "match_id",
        "selection",
        "scan_odds",
        "status",
    ),
}

_SAFE_INDEXES = """
    CREATE INDEX IF NOT EXISTS idx_recon_pending
        ON reconciliation_observations(customer_id, state);
    CREATE INDEX IF NOT EXISTS idx_audit_customer
        ON audit_events(customer_id, created_at);
"""

_SCHEMA_MIGRATIONS = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        id TEXT PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
"""


def fresh_schema_script() -> str:
    """DDL for a new database. Existing tables are left untouched."""
    parts = [_SCHEMA_MIGRATIONS.strip()]
    for sql in _TABLE_SQL.values():
        parts.append(
            sql.strip().replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
        )
    parts.append(_SAFE_INDEXES.strip())
    return ";\n".join(parts) + ";"


def backup_ledger_if_needed(db_path: Path) -> Optional[Path]:
    """
    Copy ``db_path`` once, before customer isolation alters it.

    Returns the backup path, or None when there is nothing to copy (missing /
    empty file, or ``customer_isolation_v1`` already recorded).
    """
    path = Path(db_path)
    if not path.is_file() or path.stat().st_size <= 0:
        return None
    if _migration_marker_present(path):
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = path.with_name(f"{path.stem}.backup-{stamp}.db")
    if dest.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = path.with_name(f"{path.stem}.backup-{stamp}.db")
    shutil.copy2(path, dest)
    for suffix in ("-wal", "-shm", "-journal"):
        extra = Path(str(path) + suffix)
        if extra.is_file():
            shutil.copy2(extra, Path(str(dest) + suffix))
    logger.info("Backed up ledger before customer isolation: %s", dest.name)
    return dest


def apply_customer_isolation(conn: sqlite3.Connection) -> None:
    """
    Add ``customer_id`` and rebuild uniqueness. Safe to run on every open.

    Rows with NULL or blank ``customer_id`` are backfilled to ``'owner'``.
    """
    conn.execute(_SCHEMA_MIGRATIONS)
    if _marker_row(conn) is not None:
        _ensure_duplicate_lock_index(conn)
        return
    for table in _TABLE_SQL:
        if not _table_exists(conn, table):
            continue
        _ensure_customer_id_column(conn, table)
        _backfill_owner(conn, table)
    for table, pk in _REQUIRED_PK.items():
        if not _table_exists(conn, table):
            continue
        if _primary_key(conn, table) != pk:
            logger.info("Rebuilding %s primary key to include customer_id", table)
            _rebuild_table(conn, table)
    for table, unique in _REQUIRED_UNIQUE.items():
        if not _table_exists(conn, table):
            continue
        if unique not in _unique_sets(conn, table):
            logger.info("Rebuilding %s uniqueness to include customer_id", table)
            _rebuild_table(conn, table)
    _ensure_duplicate_lock_index(conn)
    conn.execute(
        "INSERT INTO schema_migrations(id, applied_at) VALUES (?, ?)",
        (MIGRATION_ID, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
    )


def _ensure_duplicate_lock_index(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "duplicate_locks"):
        return
    if "customer_id" not in _column_names(conn, "duplicate_locks"):
        return
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_duplicate_locks_customer
            ON duplicate_locks(customer_id)
        """
    )


def _migration_marker_present(db_path: Path) -> bool:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return False
    try:
        return _marker_row(conn) is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _marker_row(conn: sqlite3.Connection) -> Optional[tuple]:
    try:
        exists = conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'schema_migrations'
            """
        ).fetchone()
    except sqlite3.Error:
        return None
    if not exists:
        return None
    return conn.execute(
        "SELECT 1 FROM schema_migrations WHERE id = ?",
        (MIGRATION_ID,),
    ).fetchone()


def _q(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise ValueError(f"unsafe SQL identifier: {name!r}")
    return '"' + name + '"'


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _column_names(conn: sqlite3.Connection, table: str) -> list[str]:
    return [
        str(row[1]) for row in conn.execute(f"PRAGMA table_info({_q(table)})")
    ]


def _ensure_customer_id_column(conn: sqlite3.Connection, table: str) -> None:
    if "customer_id" in _column_names(conn, table):
        return
    conn.execute(
        f"ALTER TABLE {_q(table)} ADD COLUMN customer_id "
        "TEXT NOT NULL DEFAULT 'owner'"
    )


def _backfill_owner(conn: sqlite3.Connection, table: str) -> None:
    conn.execute(
        f"""
        UPDATE {_q(table)}
        SET customer_id = ?
        WHERE customer_id IS NULL OR TRIM(customer_id) = ''
        """,
        (OWNER_CUSTOMER_ID,),
    )


def _primary_key(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    ranked = sorted(
        (int(row[5]), str(row[1]))
        for row in conn.execute(f"PRAGMA table_info({_q(table)})")
        if int(row[5] or 0) > 0
    )
    return tuple(name for _, name in ranked)


def _unique_sets(conn: sqlite3.Connection, table: str) -> set[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    pk = _primary_key(conn, table)
    if pk:
        found.add(pk)
    for idx in conn.execute(f"PRAGMA index_list({_q(table)})"):
        if not int(idx[2] or 0):
            continue
        index_name = str(idx[1])
        cols = tuple(
            str(info[2])
            for info in conn.execute(f"PRAGMA index_info({_q(index_name)})")
            if info[2] is not None
        )
        if cols:
            found.add(cols)
    return found


def _rebuild_table(conn: sqlite3.Connection, table: str) -> None:
    """Copy ``table`` into the canonical DDL, preserving existing column values."""
    create_sql = _TABLE_SQL[table].strip()
    old = f"{table}__pre_customer_isolation"
    conn.execute(f"ALTER TABLE {_q(table)} RENAME TO {_q(old)}")
    conn.execute(create_sql)
    old_cols = set(_column_names(conn, old))
    insert_cols: list[str] = []
    select_exprs: list[str] = []
    for col in _column_names(conn, table):
        if col == "customer_id":
            insert_cols.append(col)
            if "customer_id" in old_cols:
                select_exprs.append(
                    "COALESCE(NULLIF(TRIM(customer_id), ''), 'owner')"
                )
            else:
                select_exprs.append("'owner'")
            continue
        if col not in old_cols:
            continue
        insert_cols.append(col)
        select_exprs.append(_q(col))
    conn.execute(
        f"INSERT INTO {_q(table)} ({', '.join(_q(c) for c in insert_cols)}) "
        f"SELECT {', '.join(select_exprs)} FROM {_q(old)}"
    )
    conn.execute(f"DROP TABLE {_q(old)}")
