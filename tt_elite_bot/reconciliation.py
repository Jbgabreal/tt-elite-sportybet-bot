"""
Additive SportyBet open-bets vs history reconciliation (multi-user ready).

Does not change settlement outcomes. When Open Bets and Bet History disagree
for the same ticket identity, mark ``reconciliation_pending``, preserve both
observations, audit the event, and treat the ticket as open for duplicate
prevention / leg exclusion.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

# Placement-time window for composite fallback keys (minutes).
COMPOSITE_PLACED_WINDOW_MINUTES = 10

SOURCE_OPEN_BETS = "sportybet_open_bets"
SOURCE_HISTORY = "sportybet_history"
SOURCE_LOCAL = "local_ledger"

STATUS_OPEN = "open"
STATUS_SETTLED = "settled"
STATUS_UNKNOWN = "unknown"
STATUS_ABSENT = "absent"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_booking_code(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "").strip().upper())


def normalize_sportybet_ticket_id(value: object) -> str:
    return re.sub(r"[^\d]", "", str(value or "").strip())


def _leg_selection_pairs(legs: Sequence[Mapping[str, Any]] | None) -> list[str]:
    pairs: list[str] = []
    for leg in legs or []:
        if not isinstance(leg, Mapping):
            continue
        match_id = str(
            leg.get("game_id")
            or leg.get("match_id")
            or leg.get("match_key")
            or ""
        ).strip().lower()
        selection = str(leg.get("selection") or "").strip().lower()
        if not match_id and not selection:
            continue
        pairs.append(f"{match_id}|{selection}")
    return sorted(pairs)


def placed_window_bucket(
    placed_at: object,
    *,
    window_minutes: int = COMPOSITE_PLACED_WINDOW_MINUTES,
) -> str:
    """Floor placement time to a fixed UTC window for composite keys."""
    if placed_at is None:
        return "unknown"
    text = str(placed_at).strip()
    if not text:
        return "unknown"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return "unknown"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    minutes = (dt.minute // max(1, window_minutes)) * max(1, window_minutes)
    floored = dt.replace(minute=minutes, second=0, microsecond=0)
    return floored.strftime("%Y%m%dT%H%M")


def composite_ticket_key(
    *,
    customer_id: str,
    tournament_id: object = "",
    legs: Sequence[Mapping[str, Any]] | None = None,
    stake_ngn: object = 0,
    placed_at: object = None,
) -> str:
    """
    Deterministic fallback identity when SportyBet ticket id / booking code
    are missing: customer + tournament + sorted selection set + stake +
    placement time window.
    """
    try:
        stake = f"{float(stake_ngn or 0):.2f}"
    except (TypeError, ValueError):
        stake = "0.00"
    payload = "|".join(
        [
            str(customer_id or "owner").strip() or "owner",
            str(tournament_id or "").strip(),
            ",".join(_leg_selection_pairs(legs)),
            stake,
            placed_window_bucket(placed_at),
        ]
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"cmp:{digest}"


def ticket_match_keys(
    ticket: Mapping[str, Any],
    *,
    customer_id: str = "owner",
) -> dict[str, str]:
    """Return the three match tiers for a local or remote ticket-like dict."""
    sb = normalize_sportybet_ticket_id(ticket.get("sportybet_ticket_id"))
    booking = normalize_booking_code(ticket.get("booking_code"))
    composite = composite_ticket_key(
        customer_id=customer_id,
        tournament_id=ticket.get("tournament_id"),
        legs=ticket.get("legs") if isinstance(ticket.get("legs"), list) else [],
        stake_ngn=ticket.get("stake_ngn"),
        placed_at=ticket.get("placed_at"),
    )
    return {
        "sportybet_ticket_id": sb,
        "booking_code": booking,
        "composite_key": composite,
    }


def resolve_match_tier(
    local: Mapping[str, Any],
    remote: Mapping[str, Any],
    *,
    customer_id: str = "owner",
) -> Optional[str]:
    """
    Return match tier name: sportybet_ticket_id | booking_code | composite_key.
    """
    left = ticket_match_keys(local, customer_id=customer_id)
    right = ticket_match_keys(remote, customer_id=customer_id)
    if left["sportybet_ticket_id"] and left["sportybet_ticket_id"] == right[
        "sportybet_ticket_id"
    ]:
        return "sportybet_ticket_id"
    if left["booking_code"] and left["booking_code"] == right["booking_code"]:
        return "booking_code"
    if left["composite_key"] == right["composite_key"]:
        return "composite_key"
    return None


@dataclass
class ObservationInput:
    source: str
    status: str
    sportybet_ticket_id: str = ""
    booking_code: str = ""
    composite_key: str = ""
    local_ticket_id: str = ""
    payload: Optional[dict[str, Any]] = None


def open_bets_vs_history_disagree(
    open_bets_status: str, history_status: str
) -> bool:
    """True when SportyBet open-bets and history views conflict."""
    ob = (open_bets_status or "").strip().lower()
    hist = (history_status or "").strip().lower()
    if not ob or not hist or ob == STATUS_UNKNOWN or hist == STATUS_UNKNOWN:
        return False
    # Present as open in open-bets but settled (or absent) in history, or vice versa.
    if ob == STATUS_OPEN and hist in {STATUS_SETTLED, STATUS_ABSENT}:
        return True
    if hist == STATUS_SETTLED and ob == STATUS_OPEN:
        return True
    if hist == STATUS_OPEN and ob in {STATUS_SETTLED, STATUS_ABSENT}:
        return True
    return False
