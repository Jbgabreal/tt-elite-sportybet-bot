"""User-facing clocks render in SITE_TIMEZONE (America/Toronto), not UTC."""

from __future__ import annotations

from datetime import datetime, timezone

from tt_elite_bot.config import Settings
from tt_elite_bot.notifier import (
    TORONTO_TZ,
    format_site_iso,
    format_site_timestamp,
    site_timezone_abbr,
    to_site_datetime,
)
from tt_elite_bot.web.service import DashboardService


def test_known_utc_timestamp_renders_as_toronto_est() -> None:
    # 2026-12-15 10:53:30 UTC → 05:53:30 EST (America/Toronto, winter).
    utc = datetime(2026, 12, 15, 10, 53, 30, tzinfo=timezone.utc)
    settings = Settings(
        mode="dry_run",
        sqlite_path="/tmp/unused-tz-display.db",
        artifacts_dir="/tmp/unused-art",
        user_data_dir="/tmp/unused-profile",
        site_timezone="America/Toronto",
    )
    local = to_site_datetime(utc, settings=settings)
    assert local is not None
    assert local.tzinfo is not None
    assert local.hour == 5
    assert local.minute == 53
    assert local.second == 30
    display = format_site_timestamp(utc, settings=settings)
    assert display.startswith("05:53:30")
    assert "EST" in display
    iso = format_site_iso(utc.isoformat(), settings=settings)
    assert iso is not None
    assert iso.startswith("2026-12-15T05:53:30")
    assert "-05:00" in iso
    assert site_timezone_abbr(settings=settings, at=utc) == "EST"


def test_toronto_summer_shows_edt() -> None:
    # 2026-07-15 10:53:30 UTC → 06:53:30 EDT.
    utc = datetime(2026, 7, 15, 10, 53, 30, tzinfo=timezone.utc)
    settings = Settings(
        mode="dry_run",
        sqlite_path="/tmp/unused-tz-display2.db",
        artifacts_dir="/tmp/unused-art2",
        user_data_dir="/tmp/unused-profile2",
        site_timezone="America/Toronto",
    )
    display = format_site_timestamp(utc, settings=settings)
    assert display.startswith("06:53:30")
    assert "EDT" in display
    assert site_timezone_abbr(settings=settings, at=utc) == "EDT"


def test_activity_api_returns_site_local_clock(tmp_path, monkeypatch) -> None:
    from tests.conftest import authed_client
    from tt_elite_bot.config import load_settings
    from tt_elite_bot.web.app import create_app

    monkeypatch.delenv("STAKE_PCT", raising=False)
    settings = load_settings(
        sqlite_path=tmp_path / "tz.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        mode="dry_run",
        site_timezone="America/Toronto",
        stake_pct=0.025,
        telegram_bot_token="",
        telegram_chat_id="",
    )
    service = DashboardService(settings)
    client = authed_client(create_app(settings, service=service))
    # Persist a known UTC instant, then read through /api/activity.
    service.ledger.log_activity("tz probe", category="test")
    with service.ledger._conn() as conn:
        conn.execute(
            "UPDATE activity_log SET created_at = ? "
            "WHERE customer_id = ? AND message = ?",
            (
                "2026-12-15T10:53:30+00:00",
                service.ledger.customer_id,
                "tz probe",
            ),
        )
    act = client.get("/api/activity").json()
    row = next(i for i in act["items"] if i["message"] == "tz probe")
    assert "05:53:30" in (row.get("created_at_display") or "")
    assert "EST" in (row.get("created_at_display") or "")
    assert row["created_at"].startswith("2026-12-15T05:53:30")
    status = client.get("/api/status").json()
    assert status["site_timezone_abbr"] in {"EST", "EDT"}
    assert status["site_timezone"]


def test_kickoff_helpers_unchanged_by_display_helpers() -> None:
    """Display conversion must not alter SportyBet HH:MM kickoff buffer logic."""
    from tt_elite_bot.notifier import match_too_close_to_start, minutes_until_kickoff

    now = datetime(2026, 12, 15, 5, 53, tzinfo=TORONTO_TZ)
    assert minutes_until_kickoff("05:55", now=now, tz=TORONTO_TZ) == 2.0
    assert match_too_close_to_start(
        "05:55", min_minutes=2, now=now, tz=TORONTO_TZ
    ) is True
    assert match_too_close_to_start(
        "06:00", min_minutes=2, now=now, tz=TORONTO_TZ
    ) is False
