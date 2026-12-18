"""Customer-facing notifications derived from a customer's own activity_log.

Read-only. Used by ``GET /api/connection/notifications`` so Wagerly can show a
customer what the engine did (or deliberately did not do) on their account:
skipped / failed placements, placed bets, settled tickets and guard alerts.

Routine internal chatter (Bet History scraping, scan triggers, streak syncs,
zero-ticket settlement passes, acca exclusions, dry-run bookings) is filtered
out. Rows are always read with ``customer_id = ?`` bound to the authenticated
customer.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

NOTIFICATION_TYPES = (
    "placement_skipped",
    "placement_failed",
    "bet_placed",
    "bet_settled",
    "guard_alert",
)

TITLES = {
    "placement_skipped": "Bet skipped",
    "placement_failed": "Bet not placed",
    "bet_placed": "Bet placed",
    "bet_settled": "Bet settled",
    "guard_alert": "Guard alert",
}

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
# Scan more raw rows than the limit because most activity rows are noise.
_SCAN_FACTOR = 20
_MAX_SCAN = 2000

_WARN_LEVELS = frozenset({"warning", "error"})

# category "place" -----------------------------------------------------------
_PLACED_RES = (
    re.compile(r"^LIVE auto-placed\b", re.I),
    re.compile(r"^LIVE placed\b", re.I),
    re.compile(r"^TEST SINGLE placed\b", re.I),
    re.compile(r"^LIVE \S+ placed\b", re.I),  # "LIVE single placed — code X ..."
    re.compile(r"^LIVE \S+ booking code not captured\b", re.I),  # placed; code missing
)
_SKIPPED_PREFIXES = (
    "skipped ",
    "live auto-place skipped",
    "placement blocked",
    "place blocked",
    "auto-placement paused",
    "duplicate-bet lock",
)
_FAILED_MARKERS = (
    "place failed",
    " failed for ",
    " aborted",
    "leg_locked",
    " failed [",
)
# Warnings that are not a skipped/failed bet.
_PLACE_NOISE_PREFIXES = (
    "aging balance",
    "booking code ",  # dry-run booking code capture
    "dry-run booked",
)

# category "settle" ----------------------------------------------------------
_SETTLE_NOISE_PREFIXES = (
    "bet history",
    "sportybet bet history",
    "backfilled sportybet_ticket_id",
    "reset ",
    "sportybet history: no unique match",
)
_SETTLED_ONE_RE = re.compile(r"^Settled\s+(?P<ticket>\S+)\s+as\s+(?P<result>win|loss|void)\b", re.I)
_TICKETS_RE = re.compile(r"\b(?:tickets|sportybet_tickets|pongdata_tickets)=(\d+)", re.I)

# category "risk" ------------------------------------------------------------
_RISK_NOISE_PREFIXES = (
    "synced loss streak",
    "start-of-day balance set",
)


def _norm_limit(limit: Optional[int]) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, value))


def classify_activity(level: str, category: str, message: str) -> Optional[str]:
    """Return the notification type for an activity row, or None if noise."""
    lvl = (level or "info").strip().lower()
    cat = (category or "").strip().lower()
    msg = (message or "").strip()
    low = msg.lower()
    if not msg:
        return None

    if cat == "place":
        if any(rx.search(msg) for rx in _PLACED_RES):
            return "bet_placed"
        if low.startswith(_PLACE_NOISE_PREFIXES):
            return None
        if lvl not in _WARN_LEVELS:
            return None
        if low.startswith(_SKIPPED_PREFIXES) or " skipped" in low:
            return "placement_skipped"
        if any(marker in low for marker in _FAILED_MARKERS):
            return "placement_failed"
        if "paused" in low or "could not verify" in low or "blocked" in low:
            return "placement_skipped"
        # Other placement warnings are customer-relevant (a bet did not go on).
        return "placement_failed" if lvl == "error" else "placement_skipped"

    if cat == "settle":
        if low.startswith(_SETTLE_NOISE_PREFIXES):
            return None
        if _SETTLED_ONE_RE.search(msg):
            return "bet_settled"
        counts = [int(n) for n in _TICKETS_RE.findall(msg)]
        if counts and sum(counts) > 0:
            return "bet_settled"
        return None

    if cat == "risk":
        if lvl not in _WARN_LEVELS:
            return None
        if low.startswith(_RISK_NOISE_PREFIXES):
            return None
        return "guard_alert"

    return None


def _clean_message(kind: str, message: str) -> str:
    msg = " ".join((message or "").split())
    if kind == "bet_settled":
        m = _SETTLED_ONE_RE.search(msg)
        if m:
            result = {"win": "won", "loss": "lost", "void": "void"}[
                m.group("result").lower()
            ]
            tail = ""
            if "kill switch tripped" in msg.lower():
                tail = " The loss-streak guard was triggered."
            return f"Ticket {m.group('ticket')} settled: {result}.{tail}"
        counts = [int(n) for n in _TICKETS_RE.findall(msg)]
        total = sum(counts)
        if total > 0:
            noun = "ticket" if total == 1 else "tickets"
            return f"{total} {noun} settled. See Tickets for results."
    return msg


def _title(kind: str, message: str) -> str:
    if kind == "bet_settled":
        m = _SETTLED_ONE_RE.search(message or "")
        if m:
            result = {"win": "won", "loss": "lost", "void": "void"}[
                m.group("result").lower()
            ]
            return f"Bet settled ({result})"
    if kind == "placement_failed" and "kill switch" in (message or "").lower():
        return "Bet blocked by guard"
    return TITLES[kind]


def notifications_from_rows(
    rows: Iterable[dict[str, Any]], limit: Optional[int] = DEFAULT_LIMIT
) -> list[dict[str, Any]]:
    """Map newest-first activity rows to customer notifications."""
    out: list[dict[str, Any]] = []
    cap = _norm_limit(limit)
    for row in rows:
        message = str(row.get("message") or "")
        kind = classify_activity(
            str(row.get("level") or "info"),
            str(row.get("category") or ""),
            message,
        )
        if kind is None:
            continue
        out.append(
            {
                "id": f"engine-activity-{int(row['id'])}",
                "type": kind,
                "title": _title(kind, message),
                "message": _clean_message(kind, message),
                "level": str(row.get("level") or "info"),
                "created_at": str(row.get("created_at") or ""),
            }
        )
        if len(out) >= cap:
            break
    return out


def list_customer_notifications(
    ledger: Any, customer_id: str, limit: Optional[int] = DEFAULT_LIMIT
) -> list[dict[str, Any]]:
    """Read this customer's activity_log only and derive notifications."""
    if ledger.customer_id != customer_id:
        raise ValueError("ledger customer mismatch")
    cap = _norm_limit(limit)
    scan = min(_MAX_SCAN, max(cap * _SCAN_FACTOR, 200))
    rows = ledger.list_activity(limit=scan)
    return notifications_from_rows(rows, cap)
