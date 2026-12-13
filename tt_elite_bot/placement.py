"""Live auto-placement rebuild, exclusion, and infrastructure-backoff helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Sequence

from tt_elite_bot.config import Settings
from tt_elite_bot.strategy import AccaTicket, CleanLeg, build_independent_accas

# Reason codes surfaced in logs / alerts / PlaceResult.reason_code
REASON_OK = "OK"
REASON_LEG_CONFLICT = "LEG_CONFLICT"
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

_INFRA_PATTERNS: tuple[tuple[str, str], ...] = (
    (REASON_INFRA_STUCK_SLIP, r"clear SportyBet betslip|betslip.*remaining|stuck slip"),
    (REASON_INFRA_BUTTON, r"Place/Confirm button not found|button not found"),
    (REASON_INFRA_LEG_COUNT, r"leg count mismatch|click count"),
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
    """Stable identity for a combo (sorted match keys + selections)."""
    parts = sorted(
        f"{leg.match_key}:{leg.selection.strip().lower()}" for leg in ticket.legs
    )
    return "+".join(parts)


def classify_place_failure(reason: str) -> str:
    """Map a free-text place/abort reason to a reason code."""
    text = (reason or "").strip()
    if not text:
        return REASON_PLACE_FAILED
    lower = text.lower()
    if "odds-drift" in lower or "odds drift" in lower:
        return REASON_ODDS_DRIFT
    if "duplicate" in lower and "lock" in lower:
        return REASON_DUPLICATE_LOCK
    for code, pattern in _INFRA_PATTERNS:
        if re.search(pattern, text, flags=re.I):
            return code
    if re.search(
        r"|".join(DEFAULT_PLACE_DECLINE_PATTERNS), text, flags=re.I
    ):
        return REASON_LEG_CONFLICT
    return REASON_PLACE_FAILED


def is_infrastructure_failure(reason_code: str) -> bool:
    return reason_code.startswith("INFRA_")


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


def rebuild_tickets(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
    *,
    exclude_keys: set[str],
    failed_combo_sigs: set[str] | None = None,
) -> tuple[list[AccaTicket], list[CleanLeg], set[str]]:
    """
    Rebuild independent accas from clean legs after exclusions.

    Prefer clean 2-folds ≥ min_acca_odds; fall back to 3-folds via existing
    ``prefer_two_folds`` / ``build_independent_accas`` rules.
    Skips tickets whose combo signature is in ``failed_combo_sigs``.
    """
    available = filter_clean_legs(clean_legs, exclude_keys=exclude_keys)
    tickets = build_independent_accas(available, settings)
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
