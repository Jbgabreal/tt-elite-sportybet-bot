"""
Strict fail-closed balance verification for NEW live placement.

Last-known balance may be shown for display (with observed_at / freshness)
but must never authorize, size, or permit a new placement when the current
balance is not verified and fresh (or aging after a successful refresh).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

# Exact customer-facing string (do not paraphrase).
CUSTOMER_BALANCE_BLOCK_REASON = (
    "New placement paused because Wagerly could not verify your current balance."
)

BALANCE_MISSING = "BALANCE_MISSING"
BALANCE_HIDDEN = "BALANCE_HIDDEN"
BALANCE_UNREADABLE = "BALANCE_UNREADABLE"
BALANCE_UNPARSEABLE = "BALANCE_UNPARSEABLE"
BALANCE_UNVERIFIED = "BALANCE_UNVERIFIED"
BALANCE_STALE = "BALANCE_STALE"
BALANCE_READ_FAILED = "BALANCE_READ_FAILED"
BALANCE_PARTIAL_RESPONSE = "BALANCE_PARTIAL_RESPONSE"
BALANCE_AMBIGUOUS_ACCOUNT = "BALANCE_AMBIGUOUS_ACCOUNT"
BALANCE_AGING_REFRESH_REQUIRED = "BALANCE_AGING_REFRESH_REQUIRED"
BALANCE_AGING_REFRESH_FAILED = "BALANCE_AGING_REFRESH_FAILED"

BLOCK_CODES = frozenset(
    {
        BALANCE_MISSING,
        BALANCE_HIDDEN,
        BALANCE_UNREADABLE,
        BALANCE_UNPARSEABLE,
        BALANCE_UNVERIFIED,
        BALANCE_STALE,
        BALANCE_READ_FAILED,
        BALANCE_PARTIAL_RESPONSE,
        BALANCE_AMBIGUOUS_ACCOUNT,
        BALANCE_AGING_REFRESH_FAILED,
    }
)


@dataclass(frozen=True)
class BalancePlacementDecision:
    """Outcome of the fail-closed placement balance gate."""

    allowed: bool
    needs_refresh: bool
    code: Optional[str]
    customer_reason: str
    admin_reason: str
    freshness: str
    # Last known / display only — never size stakes from this when blocked.
    display_balance_ngn: Optional[float]
    # Verified balance permitted for stake sizing (None when blocked).
    verified_balance_ngn: Optional[float]
    warning: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "placement_blocked": not self.allowed,
            "balance_block_code": self.code,
            "balance_block_customer_reason": (
                self.customer_reason if not self.allowed else ""
            ),
            "balance_block_admin_reason": (
                self.admin_reason if not self.allowed else ""
            ),
            "balance_freshness": self.freshness,
            "balance_needs_refresh": self.needs_refresh,
            "balance_warning": self.warning,
        }


def classify_snapshot_issue(snap: Any) -> Optional[str]:
    """
    Map a BalanceSnapshot (or similar) to a machine cause code, or None if
    the snapshot itself looks like a successful readable numeric read.

    ``None`` means no snapshot was supplied (not a missing-balance failure);
    callers must rely on freshness / prior observation for that case.
    """
    if snap is None:
        return None

    read_error = str(getattr(snap, "read_error", "") or "").strip().upper()
    if read_error in BLOCK_CODES:
        return read_error
    if read_error:
        return BALANCE_READ_FAILED

    if bool(getattr(snap, "ambiguous_account", False)):
        return BALANCE_AMBIGUOUS_ACCOUNT
    if bool(getattr(snap, "partial", False)):
        return BALANCE_PARTIAL_RESPONSE
    if getattr(snap, "verified", True) is False:
        return BALANCE_UNVERIFIED

    readable = bool(getattr(snap, "readable", True))
    raw = str(getattr(snap, "raw_text", "") or "").strip()

    if not readable:
        if not raw:
            return BALANCE_MISSING
        # Masked eye-off / bullet patterns → hidden; other junk → unreadable.
        lower = raw.lower()
        if any(ch in raw for ch in "*•●∙·") or "****" in raw or "xxx" in lower:
            return BALANCE_HIDDEN
        if not any(ch.isdigit() for ch in raw):
            return BALANCE_UNREADABLE
        return BALANCE_UNPARSEABLE

    try:
        value = float(getattr(snap, "available_ngn"))
    except (TypeError, ValueError):
        return BALANCE_UNPARSEABLE
    if value != value:  # NaN
        return BALANCE_UNPARSEABLE
    return None


def admin_reason_for(code: str, detail: str = "") -> str:
    base = f"{code}: {detail}".strip() if detail else code
    if not detail:
        hints = {
            BALANCE_MISSING: "no balance observation available",
            BALANCE_HIDDEN: "SportyBet balance text masked/hidden (eye off)",
            BALANCE_UNREADABLE: "balance node text has no usable digits",
            BALANCE_UNPARSEABLE: "balance text could not be parsed as NGN",
            BALANCE_UNVERIFIED: "balance read not verified",
            BALANCE_STALE: "last verified balance observation is stale",
            BALANCE_READ_FAILED: "balance read raised or failed",
            BALANCE_PARTIAL_RESPONSE: "partial/incomplete balance response",
            BALANCE_AMBIGUOUS_ACCOUNT: "signed-in / account state ambiguous",
            BALANCE_AGING_REFRESH_FAILED: (
                "aging balance refresh did not yield a verified fresh read"
            ),
        }
        base = f"{code}: {hints.get(code, 'balance not verified for placement')}"
    return base


def evaluate_balance_for_placement(
    *,
    freshness: str,
    display_balance_ngn: Optional[float],
    snapshot: Any = None,
    snapshot_issue: Optional[str] = None,
    require_verified_fresh: bool = True,
) -> BalancePlacementDecision:
    """
    Decide whether NEW live placement may proceed.

    ``freshness`` is fresh|aging|stale|unavailable from the last successful
    observation clock. ``snapshot`` is the most recent read attempt (may be
    masked/failed even when a prior observation exists for display).
    """
    freshness = (freshness or "unavailable").strip().lower()
    issue = (
        snapshot_issue
        if snapshot_issue is not None
        else classify_snapshot_issue(snapshot)
    )

    # Snapshot quality failures always block (even if a last-known exists).
    if issue is not None:
        return BalancePlacementDecision(
            allowed=False,
            needs_refresh=False,
            code=issue,
            customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
            admin_reason=admin_reason_for(issue),
            freshness=freshness,
            display_balance_ngn=display_balance_ngn,
            verified_balance_ngn=None,
        )

    if freshness == "unavailable":
        return BalancePlacementDecision(
            allowed=False,
            needs_refresh=False,
            code=BALANCE_MISSING,
            customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
            admin_reason=admin_reason_for(BALANCE_MISSING),
            freshness=freshness,
            display_balance_ngn=display_balance_ngn,
            verified_balance_ngn=None,
        )

    if freshness == "stale":
        return BalancePlacementDecision(
            allowed=False,
            needs_refresh=False,
            code=BALANCE_STALE,
            customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
            admin_reason=admin_reason_for(BALANCE_STALE),
            freshness=freshness,
            display_balance_ngn=display_balance_ngn,
            verified_balance_ngn=None,
        )

    if freshness == "aging":
        return BalancePlacementDecision(
            allowed=False,
            needs_refresh=True,
            code=BALANCE_AGING_REFRESH_REQUIRED,
            customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
            admin_reason=admin_reason_for(
                BALANCE_AGING_REFRESH_REQUIRED,
                "aging observation — refresh required before placement",
            ),
            freshness=freshness,
            display_balance_ngn=display_balance_ngn,
            verified_balance_ngn=None,
            warning=(
                "Balance observation is aging; a verified fresh read is "
                "required before new placement."
            ),
        )

    # freshness == fresh and no snapshot issue.
    verified: Optional[float] = None
    if snapshot is not None:
        try:
            verified = float(getattr(snapshot, "available_ngn"))
        except (TypeError, ValueError):
            return BalancePlacementDecision(
                allowed=False,
                needs_refresh=False,
                code=BALANCE_UNPARSEABLE,
                customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
                admin_reason=admin_reason_for(BALANCE_UNPARSEABLE),
                freshness=freshness,
                display_balance_ngn=display_balance_ngn,
                verified_balance_ngn=None,
            )
    elif display_balance_ngn is not None:
        # Fresh prior observation, no conflicting current snapshot.
        try:
            verified = float(display_balance_ngn)
        except (TypeError, ValueError):
            verified = None

    if verified is None:
        return BalancePlacementDecision(
            allowed=False,
            needs_refresh=False,
            code=BALANCE_MISSING,
            customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
            admin_reason=admin_reason_for(BALANCE_MISSING),
            freshness=freshness,
            display_balance_ngn=display_balance_ngn,
            verified_balance_ngn=None,
        )

    return BalancePlacementDecision(
        allowed=True,
        needs_refresh=False,
        code=None,
        customer_reason="",
        admin_reason="",
        freshness=freshness,
        display_balance_ngn=display_balance_ngn,
        verified_balance_ngn=verified,
    )


def decision_after_failed_aging_refresh(
    *,
    freshness: str,
    display_balance_ngn: Optional[float],
    refresh_issue: Optional[str] = None,
) -> BalancePlacementDecision:
    """Block after an aging observation's mandatory refresh failed."""
    code = refresh_issue or BALANCE_AGING_REFRESH_FAILED
    if code == BALANCE_AGING_REFRESH_REQUIRED:
        code = BALANCE_AGING_REFRESH_FAILED
    return BalancePlacementDecision(
        allowed=False,
        needs_refresh=False,
        code=code if code in BLOCK_CODES else BALANCE_AGING_REFRESH_FAILED,
        customer_reason=CUSTOMER_BALANCE_BLOCK_REASON,
        admin_reason=admin_reason_for(
            code if code in BLOCK_CODES else BALANCE_AGING_REFRESH_FAILED,
            "aging refresh did not produce a verified fresh balance",
        ),
        freshness=freshness,
        display_balance_ngn=display_balance_ngn,
        verified_balance_ngn=None,
    )


def parse_observed_at(observed_at: object) -> Optional[datetime]:
    if not observed_at:
        return None
    try:
        raw = str(observed_at).replace("Z", "+00:00")
        when = datetime.fromisoformat(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc)
    except ValueError:
        return None


def freshness_from_observed_at(
    observed_at: object,
    *,
    fresh_minutes: float = 30.0,
    stale_minutes: float = 60.0,
    now: Optional[datetime] = None,
) -> tuple[str, Optional[float]]:
    when = parse_observed_at(observed_at)
    if when is None:
        return "unavailable", None
    now = now or datetime.now(timezone.utc)
    age = (now - when).total_seconds()
    if age < float(fresh_minutes) * 60.0:
        return "fresh", age
    if age < float(stale_minutes) * 60.0:
        return "aging", age
    return "stale", age


def block_payload_from_meta(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build public status fields from persisted placement-block meta."""
    meta = meta or {}
    code = str(meta.get("code") or "").strip()
    blocked = bool(meta.get("blocked"))
    return {
        "placement_blocked": blocked,
        "balance_block_code": code or None,
        "balance_block_customer_reason": (
            str(meta.get("customer_reason") or CUSTOMER_BALANCE_BLOCK_REASON)
            if blocked
            else ""
        ),
        "balance_block_admin_reason": (
            str(meta.get("admin_reason") or "") if blocked else ""
        ),
    }
