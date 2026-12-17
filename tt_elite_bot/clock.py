"""
Injectable wall clock for kickoff guards and tests.

Production default is the real local time. Tests may freeze via
``freeze_time`` / ``set_clock`` (or ``TT_ELITE_FAKE_NOW``) without patching
the OS clock or adding freezegun/time-machine.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional

_ClockFn = Callable[[], datetime]
_override: Optional[_ClockFn] = None


def _parse_fake_now_env() -> Optional[datetime]:
    raw = (os.environ.get("TT_ELITE_FAKE_NOW") or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value


def now() -> datetime:
    """
    Aware ``now`` in the process local timezone (or a frozen / env override).

    Resolution order: ``set_clock`` / ``freeze_time`` override, then
    ``TT_ELITE_FAKE_NOW`` (ISO-8601), then the real wall clock.
    """
    if _override is not None:
        value = _override()
        if value.tzinfo is None:
            return value.astimezone()
        return value
    env_now = _parse_fake_now_env()
    if env_now is not None:
        return env_now
    return datetime.now().astimezone()


def now_utc() -> datetime:
    """Aware UTC ``now`` (respects the same override as :func:`now`)."""
    return now().astimezone(timezone.utc)


def set_clock(fn: Optional[_ClockFn]) -> None:
    """Install or clear a process-wide clock override (tests only)."""
    global _override
    _override = fn


@contextmanager
def freeze_time(when: datetime) -> Iterator[datetime]:
    """
    Freeze :func:`now` to ``when`` for the duration of the context.

    Nested freezes restore the previous override on exit.
    """
    if when.tzinfo is None:
        when = when.astimezone()
    previous = _override
    set_clock(lambda: when)
    try:
        yield when
    finally:
        set_clock(previous)


def hhmm_after(
    minutes: float = 30.0,
    *,
    when: Optional[datetime] = None,
    prefer_same_day: bool = True,
    min_lead_minutes: float = 5.0,
) -> str:
    """
    Return an ``HH:MM`` kickoff at least ``minutes`` after ``when`` (default
    :func:`now`).

    Near midnight, prefers a same-day clock that still clears
    ``min_lead_minutes`` (default 5 > the production 2-minute placement
    buffer). When no safe same-day slot remains, returns the next-day
    ``HH:MM`` and relies on the ±12h kickoff rollover (callers that pin
    ``session_date`` should freeze the clock to midday or use ISO times).
    """
    current = when if when is not None else now()
    if current.tzinfo is None:
        current = current.astimezone()
    lead = max(float(minutes), float(min_lead_minutes) + 0.01)
    target = current + timedelta(minutes=lead)
    if target.date() == current.date():
        return target.strftime("%H:%M")
    if prefer_same_day:
        end = current.replace(hour=23, minute=59, second=0, microsecond=0)
        minutes_left = (end - current).total_seconds() / 60.0
        # Need strictly more than the placement buffer; keep a small margin.
        if minutes_left > float(min_lead_minutes) + 1.0:
            same_day_lead = min(lead, minutes_left - 1.0)
            if same_day_lead > float(min_lead_minutes):
                return (current + timedelta(minutes=same_day_lead)).strftime("%H:%M")
    return target.strftime("%H:%M")
