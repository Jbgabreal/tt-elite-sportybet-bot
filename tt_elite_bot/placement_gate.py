"""
Lowest-layer lifecycle gate for real SportyBet placement (fail closed).

Every live placement path (dashboard manual place, test single, auto-scan for
the owner and for per-customer ``tt-auto-scan-{cid}`` loops, CLI Runner)
ends in ``SportyBetDriver.place_bet``, which calls
``lifecycle_placement_block`` immediately before it starts and again right
before the Place Bet control is clicked. A paused / pending / disconnected /
disabled customer, a missing lifecycle row, or an unreadable DB blocks the
click. Entry-point checks stay in place; this is the backstop.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from tt_elite_bot.customer import OWNER_CUSTOMER_ID

logger = logging.getLogger(__name__)

REASON_LIFECYCLE_BLOCKED = "LIFECYCLE_BLOCKED"


def lifecycle_placement_block(settings: Any) -> Optional[str]:
    """Return a block reason, or None when lifecycle allows placement."""
    try:
        from tt_elite_bot.customer_lifecycle import CustomerLifecycleStore

        cid = str(getattr(settings, "customer_id", "") or OWNER_CUSTOMER_ID).strip()
        store = CustomerLifecycleStore(getattr(settings, "sqlite_path"))
        ok, reason = store.placement_allowed(cid)
    except Exception as exc:  # fail closed
        logger.warning("Lifecycle gate unreadable: %s", type(exc).__name__)
        return "customer lifecycle unreadable (placement blocked)"
    if ok:
        return None
    return reason or "customer lifecycle blocks placement"
