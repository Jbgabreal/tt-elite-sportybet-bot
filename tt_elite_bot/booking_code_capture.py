"""
Helpers for post-placement booking-code capture and ticket-id backfill.

Booking codes appear ONLY on SportyBet's post-Confirm success modal.
Open Bets / Bet History never show the booking code — they can supply the
numeric Ticket Details ID for settlement and duplicate prevention only.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional, Sequence

from tt_elite_bot.bet_history import (
    HistoryTicket,
    is_placeholder_ticket_id,
    local_ticket_fixture_pick_set,
    match_history_ticket,
    ticket_display_label,
)

logger = logging.getLogger(__name__)

# Default wait for the success modal + code read (owner: 15–20s).
DEFAULT_POST_PLACE_CODE_TIMEOUT_S = 18.0

# UI / chrome tokens that are also 6-char [A-Z0-9] — never treat as codes.
# SportyBet issues all-letter codes (e.g. RYSCZY), so digit presence is not required.
_INVALID_BOOKING_CODES = frozenset(
    {
        "LOGOUT",
        "LOGIN",
        "SIGNIN",
        "SIGNUP",
        "CANCEL",
        "CONFIRM",
        "REMOVE",
        "DELETE",
        "CLOSE",
        "SUBMIT",
        "ACCEPT",
        "REJECT",
        "FAILED",
        "ERROR",
        "SUCCESS",
        "PENDING",
        "OPENED",
        "CLOSED",
        "SPORTS",
        "BUTTON",
        "DIALOG",
        "MODALS",
        "TICKET",
        "SINGLE",
        "MULTIP",
        "RETURN",
        "AMOUNT",
        "SELECT",
        "FILTER",
        "SETTLE",
        "STATUS",
        "DETAIL",
        "WINNER",
        "MARKET",
        "SEARCH",
        "HEADER",
        "FOOTER",
        "WALLET",
        "ACTIVE",
        "RESULT",
        "CASHOU",
        "TENNIS",
        "COPIED",
        "SYSTEM",
        "DOUBLE",
    }
)


def is_valid_booking_code(code: str) -> bool:
    """True for a 6-char [A-Z0-9] token that is not a UI sentinel word."""
    text = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6}", text):
        return False
    if text in _INVALID_BOOKING_CODES:
        return False
    return True


def is_strict_booking_code(code: str) -> bool:
    """
    Booking-code shape that also contains a digit.

    Used for unscoped DOM / open-bet card scans where all-letter UI words
    (TENNIS, SYSTEM, …) must not be treated as share codes. Label-anchored
    modal capture still uses :func:`is_valid_booking_code` (all-letter OK).
    """
    text = (code or "").strip().upper()
    if not is_valid_booking_code(text):
        return False
    return bool(re.search(r"\d", text))


def sanitize_booking_code(code: Optional[str]) -> Optional[str]:
    text = (code or "").strip().upper()
    if not text or not is_valid_booking_code(text):
        return None
    return text

_AMOUNT_TOKEN_RE = re.compile(
    r"(?i)(?:NGN|₦)\s*[\d,]+(?:\.\d+)?"
)
_LABELED_AMOUNT_RE = re.compile(
    r"(?i)((?:stake|balance|pay(?:ment)?|potential(?:\s*win)?|"
    r"return|payout|about to pay)\s*[:=\-]?\s*)"
    r"(?:NGN\s*)?[\d,]+(?:\.\d+)?"
)

# Only accept a 6-char token after a booking/share-code label.
# Optional Copy button/icon text may sit between label and code.
# Trailing (?![A-Z0-9]) prevents cutting a 7+ char token down to 6.
_CODE_NEAR_LABEL_RE = re.compile(
    r"(?is)(?:Booking\s*Code|Book\s*Code|"
    r"Share(?:\s*Code)?|Your\s*Code)"
    r"(?:[^A-Z0-9]{0,16}COPY)?"
    r"[^A-Z0-9]{0,32}"
    r"([A-Z0-9]{6})(?![A-Z0-9])"
)


def redact_placement_modal_text(text: str) -> str:
    """Redact stake/balance/payout amounts from modal dumps (keep codes/ids)."""
    out = text or ""
    out = _LABELED_AMOUNT_RE.sub(r"\1[AMOUNT]", out)
    out = _AMOUNT_TOKEN_RE.sub("[AMOUNT]", out)
    return out


def extract_booking_code_from_modal_text(text: str) -> Optional[str]:
    """
    Pull a validated 6-char booking/share code from success-modal text.

    Requires a Booking Code / Share Code (etc.) label; never returns a bare
    unanchored token or sentinel word (LOGOUT, SPORTS, CANCEL, …).
    """
    body = text or ""
    if not body.strip():
        return None
    upper = body.upper()
    near = _CODE_NEAR_LABEL_RE.search(upper)
    if near:
        code = sanitize_booking_code(near.group(1))
        if code:
            return code
    return None


def missing_booking_code(ticket: dict[str, Any]) -> bool:
    """True when the ticket has no real SportyBet booking/share code."""
    code = str(ticket.get("booking_code") or "").strip()
    if not code:
        return True
    if code.lower() in {"unknown", "none", "null"}:
        return True
    if code.lower().startswith("placeholder:"):
        return True
    if code.lower().startswith("no-code:"):
        return True
    return sanitize_booking_code(code) is None


def needs_ticket_id_backfill(ticket: dict[str, Any]) -> bool:
    """Open live tickets missing booking code and SportyBet ticket id."""
    if str(ticket.get("status") or "").strip().lower() not in {"", "open"}:
        return False
    mode = str(ticket.get("mode") or "").strip().lower()
    if mode and mode not in {"live", "test_single"}:
        # Still allow backfill for any open ticket missing both identifiers.
        pass
    sb = str(ticket.get("sportybet_ticket_id") or "").strip()
    if sb:
        return False
    return missing_booking_code(ticket)


def match_history_for_ticket_id(
    open_ticket: dict[str, Any],
    history: Sequence[HistoryTicket],
    *,
    settings: Any = None,
) -> Optional[HistoryTicket]:
    """
    Match a local open ticket to a History/Open entry for ticket-id backfill.

    Includes unsettled (open) history rows as well as settled ones. Booking
    codes on HistoryTicket are ignored — History never shows the share code.
    """
    # Prefer known sportybet id / fixture match via existing helper on settled.
    settled_hit = match_history_ticket(
        open_ticket, history, settings=settings
    )
    if settled_hit is not None:
        return settled_hit

    open_rows = [
        h
        for h in history
        if not h.is_settled
        and str(h.status or "").strip().lower()
        in {"", "open", "pending", "unsettled", "running"}
    ]
    if not open_rows:
        return None

    local_keys = local_ticket_fixture_pick_set(open_ticket)
    if not local_keys:
        return None
    try:
        stake = float(open_ticket.get("stake_ngn") or 0)
    except (TypeError, ValueError):
        stake = 0.0
    try:
        odds = float(
            open_ticket.get("booking_odds")
            or open_ticket.get("total_odds")
            or 0
        )
    except (TypeError, ValueError):
        odds = 0.0

    candidates: list[HistoryTicket] = []
    for h in open_rows:
        remote_keys = h.fixture_pick_set()
        if not remote_keys or remote_keys != local_keys:
            continue
        if stake and h.stake_ngn is not None:
            if abs(float(h.stake_ngn) - stake) > 0.01:
                continue
        if odds and h.total_odds is not None:
            if abs(float(h.total_odds) - odds) > 0.02:
                continue
        candidates.append(h)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        logger.warning(
            "Ambiguous open-history match for %s (%d candidates) — skip ticket-id backfill",
            ticket_display_label(open_ticket),
            len(candidates),
        )
    return None


def booking_code_missing_log_line(
    *,
    bet_type: str,
    local_ticket_id: str,
    sportybet_ticket_id: Optional[str] = None,
) -> str:
    """Clear activity-log line when modal capture fails."""
    label = (
        f"placeholder:{local_ticket_id[:8]}"
        if is_placeholder_ticket_id(local_ticket_id)
        else (local_ticket_id or "no-code")
    )
    sb = (sportybet_ticket_id or "").strip()
    if sb:
        return (
            f"LIVE {bet_type} booking code not captured; "
            f"local={label} sportybet_ticket_id={sb}"
        )
    return (
        f"LIVE {bet_type} booking code not captured; "
        f"local={label}; no SportyBet ticket id yet"
    )


__all__ = [
    "DEFAULT_POST_PLACE_CODE_TIMEOUT_S",
    "booking_code_missing_log_line",
    "extract_booking_code_from_modal_text",
    "is_placeholder_ticket_id",
    "is_strict_booking_code",
    "is_valid_booking_code",
    "match_history_for_ticket_id",
    "missing_booking_code",
    "needs_ticket_id_backfill",
    "redact_placement_modal_text",
    "sanitize_booking_code",
    "ticket_display_label",
]
