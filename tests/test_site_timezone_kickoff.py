"""SportyBet HH:MM kickoffs use the site/browser timezone (not Lagos)."""

from __future__ import annotations

from datetime import datetime

import pytest

from tt_elite_bot.notifier import (
    TORONTO_TZ,
    format_kickoff_line,
    kickoff_in_site_tz,
    match_has_started,
    match_too_close_to_start,
    minutes_until_kickoff,
)


@pytest.fixture
def toronto_0830() -> datetime:
    # Winter EST: America/Toronto is UTC-5.
    return datetime(2026, 12, 14, 8, 30, tzinfo=TORONTO_TZ)


class TestTorontoSiteKickoff:
    def test_0845_not_too_close_at_0830(self, toronto_0830: datetime) -> None:
        now = toronto_0830
        assert match_too_close_to_start(
            "08:45", min_minutes=2, now=now, tz=TORONTO_TZ
        ) is False
        assert minutes_until_kickoff("08:45", now=now, tz=TORONTO_TZ) == pytest.approx(
            15.0
        )
        assert match_has_started("08:45", now=now, tz=TORONTO_TZ) is False

    def test_0930_and_1400_not_started_at_0830(self, toronto_0830: datetime) -> None:
        now = toronto_0830
        # These were falsely "too close" when HH:MM was read as Lagos (14:30 WAT).
        assert match_too_close_to_start(
            "09:30", min_minutes=2, now=now, tz=TORONTO_TZ
        ) is False
        assert match_too_close_to_start(
            "14:00", min_minutes=2, now=now, tz=TORONTO_TZ
        ) is False
        assert match_has_started("09:30", now=now, tz=TORONTO_TZ) is False
        assert match_has_started("14:00", now=now, tz=TORONTO_TZ) is False

    def test_0831_is_too_close_at_0830(self, toronto_0830: datetime) -> None:
        now = toronto_0830
        assert match_too_close_to_start(
            "08:31", min_minutes=2, now=now, tz=TORONTO_TZ
        ) is True
        assert minutes_until_kickoff("08:31", now=now, tz=TORONTO_TZ) == pytest.approx(
            1.0
        )

    def test_padlock_at_kickoff(self) -> None:
        now = datetime(2026, 12, 14, 3, 44, tzinfo=TORONTO_TZ)
        assert match_too_close_to_start(
            "03:45", min_minutes=2, now=now, tz=TORONTO_TZ
        ) is True
        assert match_has_started("03:45", now=now, tz=TORONTO_TZ) is False

    def test_midnight_rollover_2358_to_0005(self) -> None:
        now = datetime(2026, 12, 14, 23, 58, tzinfo=TORONTO_TZ)
        kickoff = kickoff_in_site_tz("00:05", tz=TORONTO_TZ, now=now)
        assert kickoff is not None
        assert kickoff.date().isoformat() == "2026-12-15"
        assert minutes_until_kickoff("00:05", now=now, tz=TORONTO_TZ) == pytest.approx(
            7.0
        )
        assert match_too_close_to_start(
            "00:05", min_minutes=2, now=now, tz=TORONTO_TZ
        ) is False

    def test_early_morning_sees_late_clock_as_yesterday(self) -> None:
        now = datetime(2026, 12, 15, 0, 30, tzinfo=TORONTO_TZ)
        kickoff = kickoff_in_site_tz("23:50", tz=TORONTO_TZ, now=now)
        assert kickoff is not None
        assert kickoff.date().isoformat() == "2026-12-14"
        assert match_has_started("23:50", now=now, tz=TORONTO_TZ) is True

    def test_format_kickoff_line_site_primary(self, toronto_0830: datetime) -> None:
        line = format_kickoff_line(
            "08:45", tz=TORONTO_TZ, now=toronto_0830
        )
        assert line.startswith("Start: 08:45")
        # December → EST (UTC-5); 08:45 Toronto = 14:45 WAT.
        assert "14:45 WAT" in line
