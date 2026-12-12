"""Windows / FastAPI / Playwright runtime helpers."""

from __future__ import annotations

import sys
from unittest.mock import patch

from tt_elite_bot.sportybet_driver import humanize_playwright_error
from tt_elite_bot.web.server import ensure_windows_event_loop_policy


def test_humanize_profile_in_use() -> None:
    msg = humanize_playwright_error(
        RuntimeError(
            "Opening in existing browser session. "
            "This usually means that the profile is already in use by another "
            "instance of Chromium."
        )
    )
    assert "profile is already open" in msg.lower()
    assert len(msg) < 500


def test_humanize_truncates_huge_dump() -> None:
    huge = RuntimeError("x" * 5000)
    msg = humanize_playwright_error(huge)
    assert msg.endswith("…")
    assert len(msg) <= 401


def test_ensure_windows_policy_noop_on_linux() -> None:
    if sys.platform == "win32":
        ensure_windows_event_loop_policy()
    else:
        # Should be a no-op off Windows.
        with patch.object(sys, "platform", "linux"):
            ensure_windows_event_loop_policy()
