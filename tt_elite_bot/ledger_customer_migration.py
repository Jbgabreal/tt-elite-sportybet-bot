"""
Additive, idempotent customer_id schema migration for the SQLite ledger.

- Backs up the DB file once before the first migrate (timestamped copy).
- Adds customer_id to customer-owned tables and rebuilds PKs/UNIQUEs.
- Backfills existing rows to customer_id='owner'.
- Never deletes data.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from tt_elite_bot.customer import OWNER_CUSTOMER_ID

logger = logging.getLogger(__name__)

MIGRATION_ID = "customer_isolation_v1"

# Tables that become customer-scoped (reconciliation/audit already have it).
CUSTOMER_TABLES = (
    "meta",
    "tickets",
    "daily_stats",
    "duplicate_locks",
    "leg_blocklist",
    "scan_history",
    "scan_legs",
    "activity_log",
    "dashboard_settings",
    "player_session_flags",
    "leg_scorelines",
    "same_day_form",
    "failed_combos",
    "clean_leg_alerts",
    "prematch_odds",
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def migration_applied(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "schema_migrations"):
        return False
    row = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE id = ?",
        (MIGRATION_ID,),
    ).fetchone()
    return row is not None


def backup_db_file(db_path: Path) -> Optional[Path]:
    """Copy DB to ``{name}.backup-YYYYMMDD-HHMMSS`` alongside it. Never deletes."""
    path = Path(db_path)
    if not path.is_file():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.backup-{stamp}")
    # Avoid clobbering an existing backup with the same second.
    n = 0
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.name}.backup-{stamp}-{n}")
    shutil.copy2(path, dest)
    logger.info("Ledger DB backup written to %s", dest.name)
    return dest


def _ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            id TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )


def _add_customer_column_if_missing(conn: sqlite3.Connection, table: str) -> None:
    if not _table_exists(conn, table):
        return
    cols = _table_columns(conn, table)
    if "customer_id" not in cols:
        conn.execute(
            f"ALTER TABLE {table} ADD COLUMN customer_id TEXT NOT NULL "
            f"DEFAULT '{OWNER_CUSTOMER_ID}'"
        )
    conn.execute(
        f"UPDATE {table} SET customer_id = ? "
        f"WHERE customer_id IS NULL OR TRIM(customer_id) = ''",
        (OWNER_CUSTOMER_ID,),
    )


def _rebuild_table(
    conn: sqlite3.Connection,
    table: str,
    create_sql: str,
    insert_sql: str,
) -> None:
    """Replace ``table`` with a new definition; preserve all rows."""
    tmp = f"{table}__cust_iso_v1"
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    conn.execute(create_sql.replace(f"CREATE TABLE {table}", f"CREATE TABLE {tmp}", 1))
    # insert_sql should select from old table into tmp
    conn.execute(insert_sql.replace(f"INTO {table}", f"INTO {tmp}", 1))
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {tmp} RENAME TO {table}")


def _pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    # cid, name, type, notnull, dflt, pk
    keyed = [(int(r[5]), str(r[1])) for r in rows if int(r[5] or 0) > 0]
    keyed.sort()
    return [name for _, name in keyed]


def _needs_pk_rebuild(conn: sqlite3.Connection, table: str, expected_pk: set[str]) -> bool:
    if not _table_exists(conn, table):
        return False
    actual = set(_pk_columns(conn, table))
    return actual != expected_pk


def apply_customer_isolation_v1(conn: sqlite3.Connection, db_path: Path) -> bool:
    """
    Apply customer isolation schema if not yet applied.

    Returns True if migration ran (and backup was attempted when DB existed).
    """
    _ensure_schema_migrations(conn)
    if migration_applied(conn):
        return False

    # Backup existing file once before mutating schema.
    if Path(db_path).is_file():
        # Only backup if any customer table exists without customer_id or wrong PK.
        needs = False
        for t in CUSTOMER_TABLES:
            if not _table_exists(conn, t):
                continue
            if "customer_id" not in _table_columns(conn, t):
                needs = True
                break
            if t == "meta" and _needs_pk_rebuild(conn, t, {"customer_id", "key"}):
                needs = True
                break
            if t == "dashboard_settings" and _needs_pk_rebuild(
                conn, t, {"customer_id", "key"}
            ):
                needs = True
                break
            if t == "tickets" and _needs_pk_rebuild(
                conn, t, {"customer_id", "ticket_id"}
            ):
                needs = True
                break
            if t == "daily_stats" and _needs_pk_rebuild(conn, t, {"customer_id", "day"}):
                needs = True
                break
            if t == "duplicate_locks" and _needs_pk_rebuild(
                conn, t, {"customer_id", "lock_key"}
            ):
                needs = True
                break
        if needs:
            # Must backup before ALTER; connection may hold the file — use
            # online backup API for a consistent copy.
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                dest = Path(db_path).with_name(f"{Path(db_path).name}.backup-{stamp}")
                n = 0
                while dest.exists():
                    n += 1
                    dest = Path(db_path).with_name(
                        f"{Path(db_path).name}.backup-{stamp}-{n}"
                    )
                dest_conn = sqlite3.connect(str(dest))
                try:
                    conn.backup(dest_conn)
                finally:
                    dest_conn.close()
                logger.info("Ledger DB backup written to %s", dest.name)
            except Exception:
                logger.exception("Online backup failed; falling back to file copy")
                conn.commit()
                backup_db_file(Path(db_path))

    # Phase 1: add column + backfill on every owned table (including those we rebuild).
    for table in CUSTOMER_TABLES:
        _add_customer_column_if_missing(conn, table)

    # Phase 2: rebuild tables whose PRIMARY KEY must include customer_id.
    # meta
    if _table_exists(conn, "meta") and _needs_pk_rebuild(
        conn, "meta", {"customer_id", "key"}
    ):
        _rebuild_table(
            conn,
            "meta",
            """
            CREATE TABLE meta (
                customer_id TEXT NOT NULL DEFAULT 'owner',
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (customer_id, key)
            )
            """,
            """
            INSERT INTO meta(customer_id, key, value)
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'), key, value
            FROM meta
            """,
        )

    if _table_exists(conn, "dashboard_settings") and _needs_pk_rebuild(
        conn, "dashboard_settings", {"customer_id", "key"}
    ):
        _rebuild_table(
            conn,
            "dashboard_settings",
            """
            CREATE TABLE dashboard_settings (
                customer_id TEXT NOT NULL DEFAULT 'owner',
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (customer_id, key)
            )
            """,
            """
            INSERT INTO dashboard_settings(customer_id, key, value)
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'), key, value
            FROM dashboard_settings
            """,
        )

    if _table_exists(conn, "tickets") and _needs_pk_rebuild(
        conn, "tickets", {"customer_id", "ticket_id"}
    ):
        cols = _table_columns(conn, "tickets")
        # Preserve all known columns dynamically.
        col_list = [c for c in cols if c != "customer_id"]
        select_cols = ", ".join(col_list)
        create_cols = ", ".join(
            f"{c} " + _column_decl(conn, "tickets", c) for c in col_list
        )
        _rebuild_table(
            conn,
            "tickets",
            f"""
            CREATE TABLE tickets (
                customer_id TEXT NOT NULL DEFAULT 'owner',
                {create_cols},
                PRIMARY KEY (customer_id, ticket_id)
            )
            """,
            f"""
            INSERT INTO tickets(customer_id, {select_cols})
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'), {select_cols}
            FROM tickets
            """,
        )

    if _table_exists(conn, "daily_stats") and _needs_pk_rebuild(
        conn, "daily_stats", {"customer_id", "day"}
    ):
        _rebuild_table(
            conn,
            "daily_stats",
            """
            CREATE TABLE daily_stats (
                customer_id TEXT NOT NULL DEFAULT 'owner',
                day TEXT NOT NULL,
                bets_count INTEGER NOT NULL DEFAULT 0,
                loss_ngn REAL NOT NULL DEFAULT 0,
                stake_ngn REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (customer_id, day)
            )
            """,
            """
            INSERT INTO daily_stats(customer_id, day, bets_count, loss_ngn, stake_ngn)
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   day, bets_count, loss_ngn, stake_ngn
            FROM daily_stats
            """,
        )

    if _table_exists(conn, "duplicate_locks") and _needs_pk_rebuild(
        conn, "duplicate_locks", {"customer_id", "lock_key"}
    ):
        _rebuild_table(
            conn,
            "duplicate_locks",
            """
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
            """
            INSERT INTO duplicate_locks(
                customer_id, lock_key, match_ids_json, start_time, created_at, ticket_id
            )
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   lock_key, match_ids_json, start_time, created_at, ticket_id
            FROM duplicate_locks
            """,
        )

    # Tables with UNIQUE constraints that must include customer_id — rebuild when
    # the unique index does not mention customer_id.
    _rebuild_unique_if_needed(
        conn,
        "leg_blocklist",
        expected_unique=("customer_id", "session_date", "match_key", "source"),
        create_sql="""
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
        insert_sql="""
            INSERT INTO leg_blocklist(
                id, customer_id, session_date, match_key, reason, source,
                created_at, expires_at, bet_type
            )
            SELECT id, COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   session_date, match_key, reason, source, created_at, expires_at,
                   bet_type
            FROM leg_blocklist
            """,
    )

    _rebuild_unique_if_needed(
        conn,
        "leg_scorelines",
        expected_unique=("customer_id", "match_id", "session_date"),
        create_sql="""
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
        insert_sql="""
            INSERT INTO leg_scorelines(
                id, customer_id, match_id, player_a, player_b, winner,
                score_a, score_b, session_date, settled_at,
                first_seen_at, match_order, match_time
            )
            SELECT id, COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   match_id, player_a, player_b, winner, score_a, score_b,
                   session_date, settled_at, first_seen_at, match_order, match_time
            FROM leg_scorelines
            """,
    )

    _rebuild_unique_if_needed(
        conn,
        "player_session_flags",
        expected_unique=("customer_id", "player", "session_date", "flag"),
        create_sql="""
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
        insert_sql="""
            INSERT INTO player_session_flags(
                id, customer_id, player, session_date, flag, reason, weight, created_at
            )
            SELECT id, COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   player, session_date, flag, reason, weight, created_at
            FROM player_session_flags
            """,
    )

    if _table_exists(conn, "prematch_odds") and _needs_pk_rebuild(
        conn, "prematch_odds", {"customer_id", "game_id", "side_key", "session_date"}
    ):
        _rebuild_table(
            conn,
            "prematch_odds",
            """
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
            """
            INSERT INTO prematch_odds(
                customer_id, game_id, side_key, side_index, selection,
                earliest_odds, latest_odds, session_date, first_seen_at, updated_at
            )
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   game_id, side_key, side_index, selection,
                   earliest_odds, latest_odds, session_date, first_seen_at, updated_at
            FROM prematch_odds
            """,
        )

    if _table_exists(conn, "same_day_form") and _needs_pk_rebuild(
        conn, "same_day_form", {"customer_id", "player", "session_date"}
    ):
        _rebuild_table(
            conn,
            "same_day_form",
            """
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
            """
            INSERT INTO same_day_form(
                customer_id, player, session_date, wins, losses, status, updated_at
            )
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   player, session_date, wins, losses, status, updated_at
            FROM same_day_form
            """,
        )

    if _table_exists(conn, "failed_combos") and _needs_pk_rebuild(
        conn, "failed_combos", {"customer_id", "signature", "session_date"}
    ):
        _rebuild_table(
            conn,
            "failed_combos",
            """
            CREATE TABLE failed_combos (
                customer_id TEXT NOT NULL DEFAULT 'owner',
                signature TEXT NOT NULL,
                session_date TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY (customer_id, signature, session_date)
            )
            """,
            """
            INSERT INTO failed_combos(
                customer_id, signature, session_date, reason, created_at
            )
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   signature, session_date, reason, created_at
            FROM failed_combos
            """,
        )

    if _table_exists(conn, "clean_leg_alerts") and _needs_pk_rebuild(
        conn, "clean_leg_alerts", {"customer_id", "session_date", "alert_key"}
    ):
        _rebuild_table(
            conn,
            "clean_leg_alerts",
            """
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
            """
            INSERT INTO clean_leg_alerts(
                customer_id, session_date, alert_key, selection,
                last_odds, active, last_sent_at
            )
            SELECT COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   session_date, alert_key, selection, last_odds, active, last_sent_at
            FROM clean_leg_alerts
            """,
        )

    _rebuild_unique_if_needed(
        conn,
        "scan_legs",
        expected_unique=(
            "customer_id",
            "session_date",
            "match_id",
            "selection",
            "scan_odds",
            "status",
        ),
        create_sql="""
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
                outcome TEXT,
                final_score TEXT,
                settled_at TEXT,
                tournament_id TEXT,
                tournament_name TEXT,
                UNIQUE(customer_id, session_date, match_id, selection, scan_odds, status)
            )
            """,
        insert_sql="""
            INSERT INTO scan_legs(
                id, customer_id, scan_id, created_at, session_date, match_id, game_id,
                player_a, player_b, selection, side_index, start_time, scan_odds,
                status, rejection_reason, h2h_summary, h2h_win_rate, h2h_meetings,
                same_day_wins, same_day_losses, same_day_net, same_day_status,
                opp_same_day_wins, opp_same_day_losses, opp_same_day_net,
                opp_same_day_status, fade_cold_opp, outcome, final_score, settled_at,
                tournament_id, tournament_name
            )
            SELECT id, COALESCE(NULLIF(TRIM(customer_id), ''), 'owner'),
                   scan_id, created_at, session_date, match_id, game_id,
                   player_a, player_b, selection, side_index, start_time, scan_odds,
                   status, rejection_reason, h2h_summary, h2h_win_rate, h2h_meetings,
                   same_day_wins, same_day_losses, same_day_net, same_day_status,
                   opp_same_day_wins, opp_same_day_losses, opp_same_day_net,
                   opp_same_day_status, fade_cold_opp, outcome, final_score, settled_at,
                   tournament_id, tournament_name
            FROM scan_legs
            """,
    )

    # Indexes for filtered queries
    for table in ("tickets", "activity_log", "scan_history", "scan_legs", "daily_stats"):
        if _table_exists(conn, table):
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_customer "
                f"ON {table}(customer_id)"
            )

    applied_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(id, applied_at) VALUES (?, ?)",
        (MIGRATION_ID, applied_at),
    )
    logger.info("Applied ledger migration %s", MIGRATION_ID)
    return True


def _column_decl(conn: sqlite3.Connection, table: str, column: str) -> str:
    for row in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if str(row[1]) == column:
            typ = str(row[2] or "TEXT")
            notnull = " NOT NULL" if int(row[3] or 0) else ""
            dflt = row[4]
            dflt_sql = f" DEFAULT {dflt}" if dflt is not None else ""
            return f"{typ}{notnull}{dflt_sql}"
    return "TEXT"


def _unique_index_covers(
    conn: sqlite3.Connection, table: str, expected: tuple[str, ...]
) -> bool:
    """True if some unique index on ``table`` has exactly these columns (order-insensitive for match)."""
    indexes = conn.execute(f"PRAGMA index_list({table})").fetchall()
    for idx in indexes:
        # seq, name, unique, origin, partial
        if not int(idx[2]):
            continue
        name = str(idx[1])
        cols = [
            str(r[2])
            for r in conn.execute(f"PRAGMA index_info({name})").fetchall()
        ]
        if set(cols) == set(expected) and len(cols) == len(expected):
            return True
    return False


def _rebuild_unique_if_needed(
    conn: sqlite3.Connection,
    table: str,
    *,
    expected_unique: tuple[str, ...],
    create_sql: str,
    insert_sql: str,
) -> None:
    if not _table_exists(conn, table):
        return
    if _unique_index_covers(conn, table, expected_unique):
        return
    # Drop autoincrement id conflicts: rebuild
    tmp = f"{table}__cust_iso_v1"
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    conn.execute(
        create_sql.replace(f"CREATE TABLE {table}", f"CREATE TABLE {tmp}", 1)
    )
    # insert into tmp from old — strip id from insert if column sets conflict
    # Use the provided insert rewritten for tmp
    sql = insert_sql.replace(f"INTO {table}", f"INTO {tmp}", 1)
    # If insert lists id, keep it; SQLite allows explicit ids.
    try:
        conn.execute(sql)
    except sqlite3.OperationalError:
        # Older DBs may lack optional columns (bet_type, etc.) — select what exists.
        cols = _table_columns(conn, table)
        # Fall back: copy shared columns only
        create_cols = _table_columns(conn, tmp)
        shared = [c for c in create_cols if c in cols]
        col_csv = ", ".join(shared)
        conn.execute(
            f"INSERT INTO {tmp}({col_csv}) SELECT {col_csv} FROM {table}"
        )
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
