"""
Customer lifecycle states for placement gating.

States: pending → (reviews) → active; also paused, disconnected, disabled.
Owner is migrated to ``active`` so live behaviour is unchanged.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tt_elite_bot.customer import OWNER_CUSTOMER_ID, validate_customer_id

logger = logging.getLogger(__name__)

MIGRATION_ID = "customer_lifecycle_v1"

STATE_PENDING = "pending"
STATE_ACTIVE = "active"
STATE_PAUSED = "paused"
STATE_DISCONNECTED = "disconnected"
STATE_DISABLED = "disabled"

LIFECYCLE_STATES = frozenset(
    {
        STATE_PENDING,
        STATE_ACTIVE,
        STATE_PAUSED,
        STATE_DISCONNECTED,
        STATE_DISABLED,
    }
)

# Placement is allowed only when active (and other gates pass).
PLACEMENT_ALLOWED_STATES = frozenset({STATE_ACTIVE})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def apply_customer_lifecycle_v1(conn: sqlite3.Connection, db_path: Path) -> bool:
    """
    Create ``customers`` table, migrate owner to active, backup if needed.

    Idempotent. Returns True when migration ran.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            id TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    if migration_applied(conn):
        # Still ensure owner row exists for safety on fresh partial upgrades.
        _ensure_owner_active(conn)
        return False

    # Backup once before first lifecycle migrate when isolation has not already
    # backed up this DB. Skip when nested inside Ledger._init_db after
    # customer_isolation_v1 (avoids sqlite lock + duplicate backups).
    if Path(db_path).is_file() and _table_exists(conn, "tickets"):
        try:
            from tt_elite_bot.ledger_customer_migration import (
                backup_db_file,
                migration_applied as isolation_applied,
            )

            if not isolation_applied(conn):
                # Release write locks before file copy.
                conn.commit()
                dest = backup_db_file(Path(db_path))
                if dest is not None:
                    logger.info("Lifecycle DB backup written to %s", dest.name)
        except Exception:
            logger.exception("Lifecycle DB backup failed; continuing migrate")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customers (
            customer_id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            connection_ready INTEGER NOT NULL DEFAULT 0,
            stake_reviewed INTEGER NOT NULL DEFAULT 0,
            guard_reviewed INTEGER NOT NULL DEFAULT 0,
            admin_activated INTEGER NOT NULL DEFAULT 0,
            paused_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    _ensure_owner_active(conn)
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(id, applied_at) VALUES (?, ?)",
        (MIGRATION_ID, _utc_now()),
    )
    logger.info("Applied ledger migration %s", MIGRATION_ID)
    return True


def _ensure_owner_active(conn: sqlite3.Connection) -> None:
    now = _utc_now()
    row = conn.execute(
        "SELECT customer_id FROM customers WHERE customer_id = ?",
        (OWNER_CUSTOMER_ID,),
    ).fetchone()
    if row:
        conn.execute(
            """
            UPDATE customers
            SET state = ?, connection_ready = 1, stake_reviewed = 1,
                guard_reviewed = 1, admin_activated = 1, updated_at = ?
            WHERE customer_id = ? AND state != ?
            """,
            (STATE_ACTIVE, now, OWNER_CUSTOMER_ID, STATE_ACTIVE),
        )
        # Force owner active even if already present with wrong flags.
        conn.execute(
            """
            UPDATE customers
            SET state = ?, connection_ready = 1, stake_reviewed = 1,
                guard_reviewed = 1, admin_activated = 1, updated_at = ?
            WHERE customer_id = ?
            """,
            (STATE_ACTIVE, now, OWNER_CUSTOMER_ID),
        )
        return
    conn.execute(
        """
        INSERT INTO customers(
            customer_id, state, connection_ready, stake_reviewed,
            guard_reviewed, admin_activated, paused_reason, created_at, updated_at
        ) VALUES (?, ?, 1, 1, 1, 1, NULL, ?, ?)
        """,
        (OWNER_CUSTOMER_ID, STATE_ACTIVE, now, now),
    )


class CustomerLifecycleStore:
    """CRUD for the customers lifecycle table (shared SQLite file)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def get(self, customer_id: str) -> Optional[dict[str, Any]]:
        cid = validate_customer_id(customer_id)
        with self._conn() as conn:
            apply_customer_lifecycle_v1(conn, self.db_path)
            row = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            return dict(row) if row else None

    def ensure_customer(
        self,
        customer_id: str,
        *,
        state: str = STATE_PENDING,
    ) -> dict[str, Any]:
        cid = validate_customer_id(customer_id)
        if state not in LIFECYCLE_STATES:
            raise ValueError(f"invalid lifecycle state: {state}")
        now = _utc_now()
        with self._conn() as conn:
            apply_customer_lifecycle_v1(conn, self.db_path)
            existing = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                """
                INSERT INTO customers(
                    customer_id, state, connection_ready, stake_reviewed,
                    guard_reviewed, admin_activated, paused_reason,
                    created_at, updated_at
                ) VALUES (?, ?, 0, 0, 0, 0, NULL, ?, ?)
                """,
                (cid, state, now, now),
            )
            row = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            return dict(row)

    def list_customers(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            apply_customer_lifecycle_v1(conn, self.db_path)
            rows = conn.execute(
                "SELECT * FROM customers ORDER BY customer_id"
            ).fetchall()
            return [dict(r) for r in rows]

    def set_flags(
        self,
        customer_id: str,
        *,
        connection_ready: Optional[bool] = None,
        stake_reviewed: Optional[bool] = None,
        guard_reviewed: Optional[bool] = None,
        admin_activated: Optional[bool] = None,
        paused_reason: Optional[str] = None,
    ) -> dict[str, Any]:
        cid = validate_customer_id(customer_id)
        with self._conn() as conn:
            apply_customer_lifecycle_v1(conn, self.db_path)
            row = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            if not row:
                # Insert in-place — do not open a nested connection.
                now0 = _utc_now()
                conn.execute(
                    """
                    INSERT INTO customers(
                        customer_id, state, connection_ready, stake_reviewed,
                        guard_reviewed, admin_activated, paused_reason,
                        created_at, updated_at
                    ) VALUES (?, ?, 0, 0, 0, 0, NULL, ?, ?)
                    """,
                    (cid, STATE_PENDING, now0, now0),
                )
                row = conn.execute(
                    "SELECT * FROM customers WHERE customer_id = ?", (cid,)
                ).fetchone()
            assert row is not None
            conn_ready = (
                int(bool(connection_ready))
                if connection_ready is not None
                else int(row["connection_ready"])
            )
            stake = (
                int(bool(stake_reviewed))
                if stake_reviewed is not None
                else int(row["stake_reviewed"])
            )
            guard = (
                int(bool(guard_reviewed))
                if guard_reviewed is not None
                else int(row["guard_reviewed"])
            )
            activated = (
                int(bool(admin_activated))
                if admin_activated is not None
                else int(row["admin_activated"])
            )
            reason = (
                paused_reason
                if paused_reason is not None
                else row["paused_reason"]
            )
            # Auto-promote to active only when all gates cleared and not disabled.
            state = str(row["state"])
            if state not in {STATE_DISABLED, STATE_DISCONNECTED}:
                if conn_ready and stake and guard and activated:
                    state = STATE_ACTIVE
                elif state == STATE_ACTIVE and not (
                    conn_ready and stake and guard and activated
                ):
                    state = STATE_PAUSED
                elif state == STATE_PENDING and not (
                    conn_ready and stake and guard and activated
                ):
                    state = STATE_PENDING
            now = _utc_now()
            conn.execute(
                """
                UPDATE customers
                SET state = ?, connection_ready = ?, stake_reviewed = ?,
                    guard_reviewed = ?, admin_activated = ?, paused_reason = ?,
                    updated_at = ?
                WHERE customer_id = ?
                """,
                (
                    state,
                    conn_ready,
                    stake,
                    guard,
                    activated,
                    reason,
                    now,
                    cid,
                ),
            )
            out = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            return dict(out)

    def set_state(
        self,
        customer_id: str,
        state: str,
        *,
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        cid = validate_customer_id(customer_id)
        if state not in LIFECYCLE_STATES:
            raise ValueError(f"invalid lifecycle state: {state}")
        # Ensure row on its own connection first (avoid nested SQLite locks).
        self.ensure_customer(cid)
        with self._conn() as conn:
            apply_customer_lifecycle_v1(conn, self.db_path)
            now = _utc_now()
            conn.execute(
                """
                UPDATE customers
                SET state = ?, paused_reason = COALESCE(?, paused_reason),
                    updated_at = ?
                WHERE customer_id = ?
                """,
                (state, reason, now, cid),
            )
            if state == STATE_ACTIVE:
                conn.execute(
                    """
                    UPDATE customers
                    SET connection_ready = 1, stake_reviewed = 1,
                        guard_reviewed = 1, admin_activated = 1, updated_at = ?
                    WHERE customer_id = ?
                    """,
                    (now, cid),
                )
            row = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            return dict(row)

    def placement_allowed(self, customer_id: str) -> tuple[bool, str]:
        """Return (allowed, reason). Missing non-owner customers are pending."""
        cid = validate_customer_id(customer_id)
        row = self.get(cid)
        if row is None:
            if cid == OWNER_CUSTOMER_ID:
                # Should not happen after migrate; allow fail-open for owner only
                # by ensuring row.
                self.ensure_customer(OWNER_CUSTOMER_ID, state=STATE_ACTIVE)
                return True, ""
            return False, f"customer {cid} is pending (not provisioned)"
        state = str(row.get("state") or STATE_PENDING)
        if state not in PLACEMENT_ALLOWED_STATES:
            return False, f"customer lifecycle state '{state}' blocks placement"
        return True, ""


def connection_status_public(row: dict[str, Any]) -> dict[str, Any]:
    """Admin-safe connection status (no secrets / profile paths)."""
    return {
        "customer_id": row.get("customer_id"),
        "state": row.get("state"),
        "connection_ready": bool(row.get("connection_ready")),
        "stake_reviewed": bool(row.get("stake_reviewed")),
        "guard_reviewed": bool(row.get("guard_reviewed")),
        "admin_activated": bool(row.get("admin_activated")),
        "paused_reason": row.get("paused_reason"),
        "updated_at": row.get("updated_at"),
        "created_at": row.get("created_at"),
        "automation_paused": str(row.get("state"))
        in {STATE_PAUSED, STATE_DISABLED, STATE_DISCONNECTED, STATE_PENDING},
    }
