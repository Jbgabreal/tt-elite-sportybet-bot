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
OWNER_REVIEW_FLAGS_MIGRATION_ID = "owner_review_flags_v1"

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

# Customer self-pause is a no-op (idempotent) in these states — never
# promotes disabled/disconnected back toward active via a pause call.
IDEMPOTENT_PAUSE_STATES = frozenset(
    {STATE_PAUSED, STATE_DISABLED, STATE_DISCONNECTED}
)

PAUSE_REASON_MAX_LEN = 200

# Wagerly-facing sync enum (UQ-053 / UQ-054) — distinct from raw lifecycle.
SYNC_CONNECTION_PENDING = "connection_pending"
SYNC_CONNECTED_PAUSED = "connected_paused"
SYNC_CONNECTED_ACTIVE = "connected_active"
SYNC_DISCONNECTED = "disconnected"
SYNC_DISABLED = "disabled"
SYNC_DATA_UNAVAILABLE = "data_unavailable"

SYNC_STATES = frozenset(
    {
        SYNC_CONNECTION_PENDING,
        SYNC_CONNECTED_PAUSED,
        SYNC_CONNECTED_ACTIVE,
        SYNC_DISCONNECTED,
        SYNC_DISABLED,
        SYNC_DATA_UNAVAILABLE,
    }
)

# Activation rejection codes (stable contract for Wagerly).
REJECT_CONFIRM_REQUIRED = "CONFIRM_REQUIRED"
REJECT_CONNECTION_INCOMPLETE = "CONNECTION_INCOMPLETE"
REJECT_STAKE_NOT_REVIEWED = "STAKE_NOT_REVIEWED"
REJECT_GUARD_NOT_REVIEWED = "GUARD_NOT_REVIEWED"
REJECT_DISABLED = "DISABLED"
REJECT_DISCONNECTED = "DISCONNECTED"
REJECT_ALREADY_ACTIVE = "ALREADY_ACTIVE"
REJECT_INVALID_CUSTOMER = "INVALID_CUSTOMER"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_pause_reason(
    reason: Optional[str], *, max_len: int = PAUSE_REASON_MAX_LEN
) -> Optional[str]:
    """
    Sanitize an optional pause reason for storage / audit.

    Strips control characters (keeps tab/newline as spaces), collapses
    whitespace, and truncates to ``max_len``. Empty → None. Never logs
    or returns secrets — callers must not pass tokens.
    """
    if reason is None:
        return None
    cleaned_chars: list[str] = []
    for ch in str(reason):
        code = ord(ch)
        if ch in {"\t", "\n", "\r"} or code < 32 or code == 127:
            cleaned_chars.append(" ")
        else:
            cleaned_chars.append(ch)
    text = " ".join("".join(cleaned_chars).split()).strip()
    if not text:
        return None
    limit = max(1, int(max_len))
    return text[:limit]


def derive_sync_state(row: Optional[dict[str, Any]]) -> str:
    """
    Map lifecycle row → Wagerly sync enum.

    | Condition | sync_state |
    |---|---|
    | no row / unreadable | data_unavailable |
    | state=disabled | disabled |
    | state=disconnected | disconnected |
    | not connection_ready (else) | connection_pending |
    | connection_ready + paused/pending | connected_paused |
    | connection_ready + active | connected_active |
    """
    if row is None:
        return SYNC_DATA_UNAVAILABLE
    state = str(row.get("state") or "").strip().lower()
    if state == STATE_DISABLED:
        return SYNC_DISABLED
    if state == STATE_DISCONNECTED:
        return SYNC_DISCONNECTED
    conn_ready = bool(row.get("connection_ready"))
    if not conn_ready:
        return SYNC_CONNECTION_PENDING
    if state == STATE_ACTIVE:
        return SYNC_CONNECTED_ACTIVE
    # paused, pending (with connection), or unknown → treat as connected but not live
    return SYNC_CONNECTED_PAUSED


def derive_connection_state(row: Optional[dict[str, Any]]) -> str:
    """Coarse connection field: pending | connected | disconnected | disabled | unavailable."""
    sync = derive_sync_state(row)
    if sync == SYNC_DATA_UNAVAILABLE:
        return "unavailable"
    if sync == SYNC_DISABLED:
        return "disabled"
    if sync == SYNC_DISCONNECTED:
        return "disconnected"
    if sync == SYNC_CONNECTION_PENDING:
        return "pending"
    return "connected"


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


def _lifecycle_backup_db(conn: sqlite3.Connection, db_path: Path) -> Optional[Path]:
    """
    Timestamped file copy before first lifecycle schema change.

    Uses a distinct ``.backup-lifecycle-*`` name. Commits the open connection
    first so the copy does not deadlock under Ledger._init_db.
    """
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        conn.commit()
    except Exception:
        logger.exception("Lifecycle pre-backup commit failed")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.backup-lifecycle-{stamp}")
    n = 0
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.name}.backup-lifecycle-{stamp}-{n}")
    import shutil

    shutil.copy2(path, dest)
    logger.info("Lifecycle DB backup written to %s", dest.name)
    return dest


def apply_customer_lifecycle_v1(conn: sqlite3.Connection, db_path: Path) -> bool:
    """
    Create ``customers`` table, seed owner as active if missing, backup once.

    Idempotent. Returns True when migration ran (schema changed). Already-applied
    migrations do not take another backup and do not overwrite an existing
    owner row (so an admin pause of the owner sticks).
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
        # Only create the owner row when missing — never force active again.
        _ensure_owner_row(conn)
        return False

    # Always take a timestamped backup before first lifecycle migrate when the
    # DB file already has data (including DBs that already applied #48).
    if Path(db_path).is_file() and (
        _table_exists(conn, "tickets") or _table_exists(conn, "schema_migrations")
    ):
        try:
            _lifecycle_backup_db(conn, Path(db_path))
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
    # Seed owner as active only when no row exists (current install unchanged).
    _ensure_owner_row(conn)
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(id, applied_at) VALUES (?, ?)",
        (MIGRATION_ID, _utc_now()),
    )
    logger.info("Applied ledger migration %s", MIGRATION_ID)
    return True


def _owner_review_flags_migration_applied(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "schema_migrations"):
        return False
    row = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE id = ?",
        (OWNER_REVIEW_FLAGS_MIGRATION_ID,),
    ).fetchone()
    return row is not None


def apply_owner_review_flags_v1(
    conn: sqlite3.Connection, db_path: Path
) -> Optional[dict[str, Any]]:
    """
    Idempotent: for the owner row only, if ``state=active`` and
    ``admin_activated=1``, set ``stake_reviewed`` / ``guard_reviewed`` to 1
    when they are 0 so live owner placement is not blocked by the new
    prerequisite check.

    Takes a ``.backup-owner-flags-*`` copy when it will mutate. Never touches
    non-owner customers. Returns a small audit dict when flags changed, else
    None. Logs only customer_id and flag values (no secrets).
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            id TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    apply_customer_lifecycle_v1(conn, db_path)
    if _owner_review_flags_migration_applied(conn):
        return None
    if not _table_exists(conn, "customers"):
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(id, applied_at) VALUES (?, ?)",
            (OWNER_REVIEW_FLAGS_MIGRATION_ID, _utc_now()),
        )
        return None

    row = conn.execute(
        "SELECT * FROM customers WHERE customer_id = ?",
        (OWNER_CUSTOMER_ID,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(id, applied_at) VALUES (?, ?)",
            (OWNER_REVIEW_FLAGS_MIGRATION_ID, _utc_now()),
        )
        return None

    state = str(row["state"] or "")
    admin_act = int(row["admin_activated"] or 0)
    stake = int(row["stake_reviewed"] or 0)
    guard = int(row["guard_reviewed"] or 0)
    changed = False
    if state == STATE_ACTIVE and admin_act == 1 and (stake == 0 or guard == 0):
        # Backup before mutating owner flags. Prefer commit + file copy —
        # sqlite3 Connection.backup() can deadlock under Ledger._init_db's
        # open write transaction (same rationale as lifecycle backup).
        path = Path(db_path)
        if path.is_file():
            try:
                conn.commit()
            except Exception:
                logger.exception("Owner-flags pre-backup commit failed")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            dest = path.with_name(f"{path.name}.backup-owner-flags-{stamp}")
            n = 0
            while dest.exists():
                n += 1
                dest = path.with_name(
                    f"{path.name}.backup-owner-flags-{stamp}-{n}"
                )
            import shutil

            shutil.copy2(path, dest)
            logger.info("Owner-flags DB backup written to %s", dest.name)
        now = _utc_now()
        conn.execute(
            """
            UPDATE customers
            SET stake_reviewed = 1, guard_reviewed = 1, updated_at = ?
            WHERE customer_id = ?
            """,
            (now, OWNER_CUSTOMER_ID),
        )
        changed = True
        logger.info(
            "Owner review-flags migration: customer_id=%s "
            "stake_reviewed %s→1 guard_reviewed %s→1",
            OWNER_CUSTOMER_ID,
            stake,
            guard,
        )

    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(id, applied_at) VALUES (?, ?)",
        (OWNER_REVIEW_FLAGS_MIGRATION_ID, _utc_now()),
    )
    if not changed:
        return None
    return {
        "customer_id": OWNER_CUSTOMER_ID,
        "before": {"stake_reviewed": stake, "guard_reviewed": guard},
        "after": {"stake_reviewed": 1, "guard_reviewed": 1},
        "state": state,
        "admin_activated": admin_act,
    }


def _ensure_owner_row(conn: sqlite3.Connection) -> None:
    """
    Insert owner as ``active`` only when no customers row exists.

    Never overwrites an existing owner state (admin pause must stick).
    """
    if not _table_exists(conn, "customers"):
        return
    row = conn.execute(
        "SELECT customer_id FROM customers WHERE customer_id = ?",
        (OWNER_CUSTOMER_ID,),
    ).fetchone()
    if row:
        return
    now = _utc_now()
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
            # Flags only — never change lifecycle state here. Only
            # ``activate_customer`` (via /activate with confirm=true) may move
            # a customer to ``active``. Clearing flags while active does not
            # auto-pause; admins must call /pause explicitly.
            state = str(row["state"])
            now = _utc_now()
            conn.execute(
                """
                UPDATE customers
                SET connection_ready = ?, stake_reviewed = ?,
                    guard_reviewed = ?, admin_activated = ?, paused_reason = ?,
                    updated_at = ?
                WHERE customer_id = ?
                """,
                (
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
        clear_admin_activated: bool = False,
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
                        guard_reviewed = 1, admin_activated = 1,
                        paused_reason = NULL, updated_at = ?
                    WHERE customer_id = ?
                    """,
                    (now, cid),
                )
            elif clear_admin_activated or state == STATE_PAUSED:
                # Pause requires a fresh confirmed /activate to resume.
                conn.execute(
                    """
                    UPDATE customers
                    SET admin_activated = 0, updated_at = ?
                    WHERE customer_id = ?
                    """,
                    (now, cid),
                )
            row = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (cid,)
            ).fetchone()
            return dict(row)

    def pause_customer(
        self,
        customer_id: str,
        *,
        reason: Optional[str] = None,
        idempotent: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        """
        Apply the admin-pause lifecycle transition for ``customer_id``.

        Sets ``state=paused``, clears ``admin_activated``, stores ``reason``.
        When ``idempotent`` is True (customer self-pause), an already
        ``paused`` / ``disabled`` / ``disconnected`` row is left unchanged
        and ``changed=False`` — never reactivates. Resume stays admin-only
        via ``activate_customer``.

        Returns ``(row, changed)``.
        """
        cid = validate_customer_id(customer_id)
        safe_reason = sanitize_pause_reason(reason)
        self.ensure_customer(cid)
        row = self.get(cid)
        assert row is not None
        state = str(row.get("state") or STATE_PENDING)
        if idempotent and state in IDEMPOTENT_PAUSE_STATES:
            return row, False
        paused = self.set_state(
            cid,
            STATE_PAUSED,
            reason=safe_reason or "paused by customer",
        )
        return paused, True

    def placement_allowed(self, customer_id: str) -> tuple[bool, str]:
        """
        Return (allowed, reason) for lifecycle prerequisites only.

        Missing customer rows fail closed (including owner if somehow absent —
        callers should run migrations first). Does not check kill switch,
        live mode, or balance — use ``DashboardService.evaluate_placement_allowed``.
        """
        cid = validate_customer_id(customer_id)
        row = self.get(cid)
        if row is None:
            return False, f"customer {cid} lifecycle data unavailable"
        state = str(row.get("state") or STATE_PENDING)
        if state not in PLACEMENT_ALLOWED_STATES:
            return False, f"customer lifecycle state '{state}' blocks placement"
        # Active requires all review flags; re-check explicitly for fail-closed.
        if not (
            bool(row.get("connection_ready"))
            and bool(row.get("stake_reviewed"))
            and bool(row.get("guard_reviewed"))
            and bool(row.get("admin_activated"))
        ):
            return False, "customer activation prerequisites incomplete"
        return True, ""

    def activate_prerequisites(
        self, customer_id: str, *, confirm: bool
    ) -> tuple[bool, str, dict[str, Any]]:
        """
        Evaluate activation prerequisites without mutating state.

        Returns ``(ok, rejection_code_or_empty, detail)``.
        Does not create a customer row — unknown ids return INVALID_CUSTOMER.
        """
        try:
            cid = validate_customer_id(customer_id)
        except Exception:
            return False, REJECT_INVALID_CUSTOMER, {"customer_id": customer_id}
        row = self.get(cid)
        if row is None:
            return False, REJECT_INVALID_CUSTOMER, {"customer_id": cid}
        detail = {
            "customer_id": cid,
            "lifecycle_state": row.get("state"),
            "connection_ready": bool(row.get("connection_ready")),
            "stake_reviewed": bool(row.get("stake_reviewed")),
            "guard_reviewed": bool(row.get("guard_reviewed")),
            "admin_activated": bool(row.get("admin_activated")),
            "confirm": bool(confirm),
        }
        state = str(row.get("state") or STATE_PENDING)
        if state == STATE_DISABLED:
            return False, REJECT_DISABLED, detail
        if state == STATE_DISCONNECTED:
            return False, REJECT_DISCONNECTED, detail
        if not confirm:
            return False, REJECT_CONFIRM_REQUIRED, detail
        if not bool(row.get("connection_ready")):
            return False, REJECT_CONNECTION_INCOMPLETE, detail
        if not bool(row.get("stake_reviewed")):
            return False, REJECT_STAKE_NOT_REVIEWED, detail
        if not bool(row.get("guard_reviewed")):
            return False, REJECT_GUARD_NOT_REVIEWED, detail
        if state == STATE_ACTIVE and bool(row.get("admin_activated")):
            return False, REJECT_ALREADY_ACTIVE, detail
        return True, "", detail

    def activate_customer(
        self, customer_id: str, *, confirm: bool
    ) -> tuple[bool, str, dict[str, Any]]:
        """
        Activate a customer when all prerequisites pass.

        Never starts a scan or places a bet. On success sets
        ``admin_activated`` and promotes to ``active`` via ``set_flags``.
        Returns ``(ok, rejection_code_or_empty, row_or_detail)``.
        """
        ok, code, detail = self.activate_prerequisites(
            customer_id, confirm=confirm
        )
        if not ok:
            return False, code, detail
        cid = str(detail["customer_id"])
        row = self.set_flags(cid, admin_activated=True)
        # Promote + clear pause reason (set_flags keeps prior reason when None).
        now = _utc_now()
        with self._conn() as conn:
            apply_customer_lifecycle_v1(conn, self.db_path)
            conn.execute(
                """
                UPDATE customers
                SET state = ?, admin_activated = 1, paused_reason = NULL,
                    updated_at = ?
                WHERE customer_id = ?
                """,
                (STATE_ACTIVE, now, cid),
            )
            row = dict(
                conn.execute(
                    "SELECT * FROM customers WHERE customer_id = ?", (cid,)
                ).fetchone()
            )
        return True, "", row


def connection_status_public(row: dict[str, Any]) -> dict[str, Any]:
    """Admin-safe connection status (no secrets / profile paths)."""
    sync = derive_sync_state(row)
    return {
        "customer_id": row.get("customer_id"),
        "state": row.get("state"),
        "lifecycle_state": row.get("state"),
        "sync_state": sync,
        "connection_state": derive_connection_state(row),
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


def build_lifecycle_payload(
    row: Optional[dict[str, Any]],
    *,
    customer_id: str,
    placement_allowed: bool,
    placement_block_reason: str = "",
    balance_ngn: Optional[float] = None,
    balance_observed_at: Optional[str] = None,
    balance_freshness: str = "unavailable",
    last_successful_engine_read_at: Optional[str] = None,
) -> dict[str, Any]:
    """
    Customer-facing lifecycle snapshot for Wagerly (no secrets).

    ``placement_allowed`` must already combine lifecycle + Guard + balance
    fail-closed rules from the caller.
    """
    if row is None:
        return {
            "customer_id": customer_id,
            "lifecycle_state": None,
            "sync_state": SYNC_DATA_UNAVAILABLE,
            "connection_state": "unavailable",
            "placement_allowed": False,
            "placement_block_reason": placement_block_reason
            or "lifecycle data unavailable",
            "pause_reason": None,
            "last_state_change_at": None,
            "balance_ngn": balance_ngn,
            "balance_observed_at": balance_observed_at,
            "balance_freshness": balance_freshness,
            "last_successful_engine_read_at": last_successful_engine_read_at,
            "connection_ready": False,
            "stake_reviewed": False,
            "guard_reviewed": False,
            "admin_activated": False,
            "created_at": None,
            "updated_at": None,
        }
    sync = derive_sync_state(row)
    return {
        "customer_id": row.get("customer_id") or customer_id,
        "lifecycle_state": row.get("state"),
        "sync_state": sync,
        "connection_state": derive_connection_state(row),
        "placement_allowed": bool(placement_allowed),
        "placement_block_reason": (
            "" if placement_allowed else (placement_block_reason or "")
        ),
        "pause_reason": row.get("paused_reason"),
        "last_state_change_at": row.get("updated_at"),
        "balance_ngn": balance_ngn,
        "balance_observed_at": balance_observed_at,
        "balance_freshness": balance_freshness,
        "last_successful_engine_read_at": last_successful_engine_read_at,
        "connection_ready": bool(row.get("connection_ready")),
        "stake_reviewed": bool(row.get("stake_reviewed")),
        "guard_reviewed": bool(row.get("guard_reviewed")),
        "admin_activated": bool(row.get("admin_activated")),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
