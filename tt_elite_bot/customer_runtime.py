"""
Per-customer runtime handles (ledger, browser lock, balance, dashboard state).

Uses a ContextVar so request handlers and background owner tasks bind the
active customer without rewriting every ``self.ledger`` call site.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Optional

from tt_elite_bot.customer import (
    OWNER_CUSTOMER_ID,
    browser_profile_dir,
    validate_customer_id,
)
from tt_elite_bot.ledger import Ledger

if TYPE_CHECKING:
    from tt_elite_bot.strategy import AccaTicket, CleanLeg, MatchCandidate, WatchItem
    from tt_elite_bot.web.schemas import ScanResultOut, ScanStatusOut, SessionStatusOut

_active_customer_id: ContextVar[str] = ContextVar(
    "tt_elite_active_customer_id", default=OWNER_CUSTOMER_ID
)


def get_active_customer_id() -> str:
    return _active_customer_id.get()


def set_active_customer_id(customer_id: str) -> Token:
    return _active_customer_id.set(validate_customer_id(customer_id))


def reset_active_customer_id(token: Token) -> None:
    _active_customer_id.reset(token)


@contextmanager
def customer_scope(customer_id: str) -> Iterator[str]:
    cid = validate_customer_id(customer_id)
    token = set_active_customer_id(cid)
    try:
        yield cid
    finally:
        reset_active_customer_id(token)


@dataclass
class CustomerDashboardState:
    """In-memory per-customer dashboard session (not shared across tenants)."""

    session: Any = None  # SessionStatusOut — set lazily
    scan: Any = None  # ScanStatusOut
    last_result: Any = None  # ScanResultOut
    last_clean_legs: list[Any] = field(default_factory=list)
    last_watch_items: list[Any] = field(default_factory=list)
    last_candidates: list[Any] = field(default_factory=list)
    pending_accas: dict[str, Any] = field(default_factory=dict)
    pending_stakes: dict[str, float] = field(default_factory=dict)
    confirm_live: bool = False
    auto_scan_enabled: bool = False
    auto_scan_interval: int = 30
    auto_scan_next_at: Optional[datetime] = None
    telegram_clean_leg_alerts: bool = False
    telegram_forward_override_set: bool = False
    telegram_forward_chat_ids: list[str] = field(default_factory=list)
    # Default True so existing accounts keep live-acca behavior until toggled off.
    place_accas: bool = True
    # Per-customer strategy overlay (never mutate shared base_settings).
    strategy_overrides: dict[str, Any] = field(default_factory=dict)
    scan_lock: threading.Lock = field(default_factory=threading.Lock)
    login_lock: threading.Lock = field(default_factory=threading.Lock)
    settings_loaded: bool = False


@dataclass
class CustomerRuntime:
    customer_id: str
    ledger: Ledger
    browser_lock: threading.Lock = field(default_factory=threading.Lock)
    balance_ngn: Optional[float] = None
    balance_observed_at: Optional[str] = None
    dash: CustomerDashboardState = field(default_factory=CustomerDashboardState)


class CustomerRuntimeRegistry:
    """Lazy per-customer Ledger + browser lock + dashboard state."""

    def __init__(self, sqlite_path: Path | str, owner_user_data_dir: Path | str) -> None:
        self.sqlite_path = Path(sqlite_path)
        self.owner_user_data_dir = Path(owner_user_data_dir)
        self._lock = threading.Lock()
        self._runtimes: dict[str, CustomerRuntime] = {}

    def get(self, customer_id: Optional[str] = None) -> CustomerRuntime:
        cid = validate_customer_id(customer_id or get_active_customer_id())
        with self._lock:
            rt = self._runtimes.get(cid)
            if rt is None:
                rt = CustomerRuntime(
                    customer_id=cid,
                    ledger=Ledger(self.sqlite_path, customer_id=cid),
                )
                # Hydrate balance display from this customer's meta.
                rt.balance_observed_at = rt.ledger.get_meta("balance_observed_at")
                raw = rt.ledger.get_meta("balance_ngn_last")
                if raw is not None:
                    try:
                        rt.balance_ngn = float(raw)
                    except (TypeError, ValueError):
                        pass
                self._runtimes[cid] = rt
            return rt

    def profile_dir(self, customer_id: Optional[str] = None) -> Path:
        cid = validate_customer_id(customer_id or get_active_customer_id())
        return browser_profile_dir(
            customer_id=cid,
            owner_user_data_dir=self.owner_user_data_dir,
        )
