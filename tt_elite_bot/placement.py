"""Live auto-placement rebuild, exclusion, and infrastructure-backoff helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Sequence

from tt_elite_bot.config import Settings
from tt_elite_bot.notifier import match_too_close_to_start
from tt_elite_bot.strategy import (
    BET_TYPE_ACCA,
    BET_TYPE_SINGLE,
    AccaTicket,
    CleanLeg,
    build_clean_singles,
    build_independent_accas,
    build_session_tickets,
)

# Reason codes surfaced in logs / alerts / PlaceResult.reason_code
REASON_OK = "OK"
REASON_LEG_CONFLICT = "LEG_CONFLICT"
REASON_LEG_LOCKED = "LEG_LOCKED"
REASON_TOO_CLOSE = "TOO_CLOSE_TO_START"
REASON_INFRA_STUCK_SLIP = "INFRA_STUCK_SLIP"
REASON_INFRA_BUTTON = "INFRA_BUTTON"
REASON_INFRA_LEG_COUNT = "INFRA_LEG_COUNT"
REASON_INFRA_OTHER = "INFRA_OTHER"
REASON_ODDS_DRIFT = "ODDS_DRIFT"
REASON_PREFLIGHT = "PREFLIGHT"
REASON_DUPLICATE_LOCK = "DUPLICATE_LOCK"
REASON_PASS_EXCLUDED = "PASS_EXCLUDED"
REASON_PAUSED = "PAUSED"
REASON_PLACE_FAILED = "PLACE_FAILED"
REASON_ROW_NOT_FOUND = "ROW_NOT_FOUND"
REASON_TRANSIENT = "TRANSIENT"
REASON_DAILY_BET_CAP = "DAILY_BET_CAP"
REASON_PROFIT_TARGET = "PROFIT_TARGET"
# SportyBet account-level daily placement rejection (not the bot's own cap).
REASON_SPORTYBET_DAILY_LIMIT = "sportybet_daily_limit"

# Soft-fail cap: first failure + one next-scan retry, then day-block.
TRANSIENT_SOFT_FAIL_LIMIT = 2

# Drop + rebuild without counting toward infra backoff.
_REBUILD_LEG_CODES = frozenset({REASON_LEG_LOCKED, REASON_TOO_CLOSE, REASON_LEG_CONFLICT})

# Configurable SportyBet decline-toast patterns (no real sample yet).
DEFAULT_PLACE_DECLINE_PATTERNS: tuple[str, ...] = (
    r"already",
    r"duplicate",
    r"same selection",
    r"unavailable",
    r"suspended",
    r"not available",
    r"cannot be combined",
    r"conflict",
)

# Generic SportyBet daily / account limit wording (exact copy unknown).
DEFAULT_DAILY_LIMIT_PATTERNS: tuple[str, ...] = (
    r"daily\s*(bet|wager|ticket|order)?\s*limit",
    r"bet\s*limit",
    r"maximum\s+(number\s+of\s+)?(bets|wagers|tickets|orders)",
    r"\bmax(imum)?\s+(bets|wagers|tickets|orders)\b",
    r"exceeded.*(bet|wager|ticket|order|daily).*(limit|maximum|max)",
    r"(limit|maximum)\s+(exceeded|reached)",
    # Generic keywords — avoid bare "exceeded" (Playwright timeouts).
    r"\blimit\b",
    r"\bmaximum\b",
)

_INFRA_PATTERNS: tuple[tuple[str, str], ...] = (
    (REASON_INFRA_STUCK_SLIP, r"clear SportyBet betslip|betslip.*remaining|stuck slip"),
    (REASON_INFRA_BUTTON, r"Place/Confirm button not found|button not found"),
    (REASON_INFRA_LEG_COUNT, r"leg count mismatch|click count"),
)

# Browser/scan/network interruptions — retry next scan; never day-lock on first hit.
_TRANSIENT_PATTERNS: tuple[str, ...] = (
    r"target (page|context|browser).{0,40}closed",
    r"(page|context|browser).{0,20}has been closed",
    r"browser window was closed",
    r"scan (was )?(cancelled|canceled|stopped)",
    r"(cancelled|canceled|stopped) scan",
    r"execution context was destroyed",
    r"timeout|timed out|TimeoutError",
    r"navigation (failed|error)|net::ERR_|Page\.goto|goto.*failed",
    r"Stake input did not accept",
    r"Stake input not found",
)


@dataclass
class PlacementAttemptLog:
    attempt: int
    reason_code: str
    excluded_keys: list[str] = field(default_factory=list)
    combo_label: str = ""
    combo_signature: str = ""
    legs: list[str] = field(default_factory=list)
    message: str = ""
    next_action: str = ""


def combo_signature(ticket: AccaTicket) -> str:
    """Stable identity for a combo (bet type + sorted match keys + selections)."""
    bet_type = getattr(ticket, "bet_type", None) or (
        "single" if len(ticket.legs) == 1 else "acca"
    )
    parts = sorted(
        f"{leg.match_key}:{leg.selection.strip().lower()}" for leg in ticket.legs
    )
    return f"{bet_type}:" + "+".join(parts)


def classify_place_failure(reason: str) -> str:
    """Map a free-text place/abort reason to a reason code."""
    text = (reason or "").strip()
    if not text:
        return REASON_PLACE_FAILED
    lower = text.lower()
    if (
        "max_daily_bets" in lower
        or "daily_bet_cap" in lower
        or "max daily bets" in lower
    ):
        return REASON_DAILY_BET_CAP
    if "profit_target" in lower or "daily profit target" in lower:
        return REASON_PROFIT_TARGET
    if text.upper().startswith("LEG_LOCKED") or "leg locked" in lower:
        return REASON_LEG_LOCKED
    if (
        text.upper().startswith("TOO_CLOSE_TO_START")
        or "too close to start" in lower
        or "within placement buffer" in lower
    ):
        return REASON_TOO_CLOSE
    if "odds-drift" in lower or "odds drift" in lower:
        return REASON_ODDS_DRIFT
    if "duplicate" in lower and "lock" in lower:
        return REASON_DUPLICATE_LOCK
    # Transient / infra before generic limit keywords so "Timeout … exceeded"
    # is not mistaken for SportyBet's daily bet cap.
    if is_transient_failure_text(text):
        return REASON_TRANSIENT
    for code, pattern in _INFRA_PATTERNS:
        if re.search(pattern, text, flags=re.I):
            return code
    if (
        REASON_SPORTYBET_DAILY_LIMIT in lower
        or "sportybet_daily_limit" in lower
        or is_daily_limit_text(text)
    ):
        return REASON_SPORTYBET_DAILY_LIMIT
    if re.search(
        r"|".join(DEFAULT_PLACE_DECLINE_PATTERNS), text, flags=re.I
    ):
        return REASON_LEG_CONFLICT
    if is_row_not_found_failure(text):
        # Keep PLACE_FAILED for alerts/logs; callers detect row-not-found via
        # ``is_row_not_found_failure`` for soft-retry handling.
        return REASON_PLACE_FAILED
    return REASON_PLACE_FAILED


def is_daily_limit_text(
    text: str,
    *,
    patterns: Sequence[str] | None = None,
) -> bool:
    """
    True when toast/modal text looks like SportyBet's daily / account bet limit.

    Exact SportyBet copy is unknown — match generic limit / maximum / exceeded
    keywords (and stronger daily-bet phrases) and always preserve the raw text
    at the call site.
    """
    body = (text or "").strip()
    if not body:
        return False
    pats = (
        list(patterns)
        if patterns is not None
        else list(DEFAULT_DAILY_LIMIT_PATTERNS)
    )
    if not pats:
        return False
    combined = "|".join(f"(?:{p})" for p in pats)
    return bool(re.search(combined, body, flags=re.I))


def is_row_not_found_failure(reason: str) -> bool:
    """True when a click/place failure reports ``row_found=False``."""
    return "row_found=false" in (reason or "").lower()


def is_transient_failure_text(reason: str) -> bool:
    """True when free-text looks like a browser/scan/network interruption."""
    text = (reason or "").strip()
    if not text:
        return False
    return any(re.search(p, text, flags=re.I) for p in _TRANSIENT_PATTERNS)


def is_infrastructure_failure(reason_code: str) -> bool:
    return reason_code.startswith("INFRA_")


def is_transient_place_failure(reason_code: str, detail: str = "") -> bool:
    """
    True when the failure should not day-lock the combo on first hit.

    Covers explicit TRANSIENT codes, infrastructure errors, and free-text
    matches (browser closed, cancelled scan, timeouts, stake accept miss).
    """
    code = (reason_code or "").strip().upper()
    if code == REASON_TRANSIENT or is_infrastructure_failure(code):
        return True
    if is_row_not_found_failure(detail):
        return True
    return is_transient_failure_text(detail or "")


def is_rebuildable_leg_failure(reason_code: str) -> bool:
    """True when the failing leg should be blocklisted and the combo rebuilt."""
    return reason_code in _REBUILD_LEG_CODES


def format_locked_leg_alert(
    *,
    selection: str,
    reason_code: str = REASON_LEG_LOCKED,
    next_action: str = "rebuilding",
) -> str:
    """Plain operator-facing text for Telegram/Slack locked-leg failures."""
    name = (selection or "leg").strip() or "leg"
    if reason_code == REASON_TOO_CLOSE:
        return f"Too close to start — dropped {name}, {next_action}"
    return f"Leg locked (match starting) — dropped {name}, {next_action}"


def match_decline_text(
    text: str,
    *,
    patterns: Sequence[str] | None = None,
) -> bool:
    """Return True when toast/error text looks like a SportyBet decline."""
    body = (text or "").strip()
    if not body:
        return False
    pats = list(patterns) if patterns is not None else list(DEFAULT_PLACE_DECLINE_PATTERNS)
    if not pats:
        return False
    combined = "|".join(f"(?:{p})" for p in pats)
    return bool(re.search(combined, body, flags=re.I))


def filter_clean_legs(
    clean_legs: Sequence[CleanLeg],
    *,
    exclude_keys: set[str],
) -> list[CleanLeg]:
    """Drop legs whose match_key is in the exclusion set."""
    if not exclude_keys:
        return list(clean_legs)
    return [leg for leg in clean_legs if leg.match_key not in exclude_keys]


def filter_legs_ready_for_placement(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
    *,
    now: Optional[datetime] = None,
    exclude_keys: set[str] | None = None,
) -> list[CleanLeg]:
    """
    Drop blocklisted legs and those within ``min_minutes_to_start_for_placement``.

    Used by ticket builders, booking-code selection, and the live place loop.
    """
    min_minutes = int(getattr(settings, "min_minutes_to_start_for_placement", 2) or 0)
    blocked = set(exclude_keys or ())
    out: list[CleanLeg] = []
    for leg in clean_legs:
        if leg.match_key in blocked:
            continue
        if match_too_close_to_start(
            leg.match.start_time,
            min_minutes=min_minutes,
            now=now,
            settings=settings,
        ):
            continue
        out.append(leg)
    return out


def rebuild_tickets(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
    *,
    exclude_keys: set[str],
    failed_combo_sigs: set[str] | None = None,
    now: Optional[datetime] = None,
    bet_type: str | None = None,
) -> tuple[list[AccaTicket], list[CleanLeg], set[str]]:
    """
    Rebuild session tickets from clean legs after exclusions.

    Prefer clean 2-folds ≥ min_acca_odds; fall back to 3-folds via existing
    ``prefer_two_folds`` / ``build_independent_accas`` rules. When
    ``place_clean_singles`` is on, also emit one single per available leg.
    Pass ``bet_type='single'|'acca'`` to rebuild only that pool.
    Skips tickets whose combo signature is in ``failed_combo_sigs``.
    Also drops legs inside the kickoff placement buffer.
    """
    available = filter_legs_ready_for_placement(
        clean_legs,
        settings,
        now=now,
        exclude_keys=exclude_keys,
    )
    kind = (bet_type or "").strip().lower()
    if kind == BET_TYPE_SINGLE:
        tickets = build_clean_singles(available, settings)
    elif kind == BET_TYPE_ACCA:
        tickets = build_independent_accas(available, settings)
    else:
        tickets = build_session_tickets(available, settings)
    skipped: set[str] = set(failed_combo_sigs or ())
    if skipped:
        tickets = [t for t in tickets if combo_signature(t) not in skipped]
    return tickets, available, exclude_keys


def excluded_leg_summary(
    clean_legs: Sequence[CleanLeg],
    exclude_keys: set[str],
) -> list[str]:
    """Human-readable excluded leg labels for PASS reasons / alerts."""
    labels: list[str] = []
    for leg in clean_legs:
        if leg.match_key in exclude_keys:
            labels.append(
                f"{leg.selection}@{leg.odds:.2f} ({leg.match_key})"
            )
    return labels


def ticket_leg_labels(ticket: AccaTicket) -> list[str]:
    return [f"{leg.selection}@{leg.odds:.2f}" for leg in ticket.legs]


def infra_fingerprint(reason_code: str, detail: str) -> str:
    """Collapse infra failures so identical consecutive errors can be counted."""
    # Normalize whitespace / dynamic counts for stuck-slip messages.
    detail_n = re.sub(r"\s+", " ", (detail or "").strip().lower())
    detail_n = re.sub(r"remaining=\d+", "remaining=N", detail_n)
    detail_n = re.sub(r"started=\d+", "started=N", detail_n)
    detail_n = re.sub(r"betslip_count=\d+", "betslip_count=N", detail_n)
    return f"{reason_code}|{detail_n[:180]}"
