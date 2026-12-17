"""Kickoff placement buffer, LEG_LOCKED classification, loading/LOGOUT waits."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.notifier import (
    LAGOS_TZ,
    match_has_started,
    match_too_close_to_start,
    minutes_until_kickoff,
    select_clean_legs_to_alert,
)
from tt_elite_bot.placement import (
    REASON_LEG_LOCKED,
    REASON_PLACE_FAILED,
    REASON_TOO_CLOSE,
    classify_place_failure,
    filter_legs_ready_for_placement,
    format_locked_leg_alert,
    is_infrastructure_failure,
    rebuild_tickets,
)
from tt_elite_bot.sportybet_driver import (
    LegLockedError,
    SportyBetDriver,
)
from tt_elite_bot.strategy import CleanLeg
from tests.conftest import make_match

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _leg(
    a: str,
    b: str,
    sel: str,
    odds: float,
    *,
    mid: str,
    gid: str,
    start: str,
) -> CleanLeg:
    return CleanLeg(
        match=make_match(a, b, sel, odds, mid=mid, game_id=gid, start=start),
        reason="ok",
        h2h_strong=True,
    )


# ---------------------------------------------------------------------------
# Buffer logic
# ---------------------------------------------------------------------------


class TestKickoffPlacementBuffer:
    def test_minutes_until_kickoff(self) -> None:
        now = datetime(2026, 12, 14, 16, 0, tzinfo=LAGOS_TZ)
        assert minutes_until_kickoff("16:05", now=now) == pytest.approx(5.0)
        assert minutes_until_kickoff("15:50", now=now) == pytest.approx(-10.0)
        assert minutes_until_kickoff(None, now=now) is None

    def test_too_close_within_default_two_minutes(self) -> None:
        now = datetime(2026, 12, 14, 16, 1, tzinfo=LAGOS_TZ)
        assert match_too_close_to_start("16:02", min_minutes=2, now=now) is True
        assert match_too_close_to_start("16:05", min_minutes=2, now=now) is False
        assert match_has_started("16:00", now=now) is True
        assert match_too_close_to_start("16:00", min_minutes=2, now=now) is True

    def test_injected_clock_keeps_two_minute_guard(self) -> None:
        """Production 2-min rule still rejects inside / accepts outside via clock seam."""
        from zoneinfo import ZoneInfo

        from tt_elite_bot.clock import freeze_time, hhmm_after

        toronto = ZoneInfo("America/Toronto")
        frozen = datetime(2026, 12, 17, 23, 49, tzinfo=toronto)
        with freeze_time(frozen):
            # Inside the buffer relative to the frozen clock.
            assert match_too_close_to_start(
                "23:50", min_minutes=2
            ) is True
            # Outside the buffer (relative helper, not a fixed wall string).
            safe = hhmm_after(30)
            assert match_too_close_to_start(safe, min_minutes=2) is False
            # Exactly at the boundary: remaining == 2 → blocked.
            assert match_too_close_to_start(
                "23:51", min_minutes=2
            ) is True
            assert match_too_close_to_start(
                "23:52", min_minutes=2
            ) is False

    def test_unknown_kickoff_not_blocked(self) -> None:
        now = datetime(2026, 12, 14, 16, 0, tzinfo=LAGOS_TZ)
        assert match_too_close_to_start(None, min_minutes=2, now=now) is False

    def test_filter_legs_ready_for_placement(
        self, tmp_settings: Settings
    ) -> None:
        settings = tmp_settings.model_copy(
            update={"min_minutes_to_start_for_placement": 2}
        )
        now = datetime(2026, 12, 14, 16, 0, tzinfo=LAGOS_TZ)
        close = _leg("A", "B", "A", 1.60, mid="m1", gid="1", start="16:01")
        far = _leg("C", "D", "C", 1.90, mid="m2", gid="2", start="17:00")
        far2 = _leg("E", "F", "E", 1.80, mid="m3", gid="3", start="18:00")
        out = filter_legs_ready_for_placement(
            [close, far, far2], settings, now=now
        )
        assert [leg.match.game_id for leg in out] == ["2", "3"]

    def test_rebuild_skips_buffer_legs(self, tmp_settings: Settings) -> None:
        settings = tmp_settings.model_copy(
            update={"min_minutes_to_start_for_placement": 2}
        )
        now = datetime(2026, 12, 14, 16, 0, tzinfo=LAGOS_TZ)
        legs = [
            _leg("A", "B", "A", 1.80, mid="m1", gid="1", start="16:01"),
            _leg("C", "D", "C", 1.90, mid="m2", gid="2", start="17:00"),
            _leg("E", "F", "E", 1.85, mid="m3", gid="3", start="18:00"),
        ]
        tickets, available, _ = rebuild_tickets(
            legs, settings, exclude_keys=set(), now=now
        )
        assert all(leg.match.game_id != "1" for leg in available)
        assert tickets
        used = {leg.match.game_id for t in tickets for leg in t.legs}
        assert "1" not in used

    def test_clean_leg_alerts_skip_too_close(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        now = datetime(2026, 12, 14, 16, 0, tzinfo=LAGOS_TZ)
        close = _leg("A", "B", "A", 1.70, mid="m1", gid="10", start="16:01")
        far = _leg("C", "D", "C", 1.70, mid="m2", gid="11", start="18:00")
        to_send = select_clean_legs_to_alert(
            [close, far],
            ledger,
            now=now,
            min_minutes_to_start=2,
        )
        assert len(to_send) == 1
        assert to_send[0].match.game_id == "11"


# ---------------------------------------------------------------------------
# Classification / alert copy
# ---------------------------------------------------------------------------


class TestLegLockedClassification:
    def test_classify_leg_locked(self) -> None:
        detail = (
            "LEG_LOCKED: Could not click selection for Slawinski, Kacper @ 1.65 "
            "(game_id=15294); row_found=True; odds_buttons_in_row=0"
        )
        assert classify_place_failure(detail) == REASON_LEG_LOCKED
        assert not is_infrastructure_failure(REASON_LEG_LOCKED)

    def test_classify_too_close(self) -> None:
        assert (
            classify_place_failure(
                "TOO_CLOSE_TO_START: start_time='16:01' within 2-minute placement buffer"
            )
            == REASON_TOO_CLOSE
        )

    def test_generic_click_failure_still_place_failed(self) -> None:
        detail = (
            "Could not click selection for Slawinski, Kacper @ 1.65 "
            "(game_id=15294); row_found=False; odds_buttons_in_row=0"
        )
        assert classify_place_failure(detail) == REASON_PLACE_FAILED

    def test_plain_alert_text(self) -> None:
        assert (
            format_locked_leg_alert(selection="Slawinski, Kacper")
            == "Leg locked (match starting) — dropped Slawinski, Kacper, rebuilding"
        )
        assert "Too close to start" in format_locked_leg_alert(
            selection="X", reason_code=REASON_TOO_CLOSE
        )


# ---------------------------------------------------------------------------
# DOM fixture: locked vs open rows
# ---------------------------------------------------------------------------


@pytest.fixture
def chromium_page():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            yield page
        finally:
            browser.close()


class TestLockedRowFixture:
    def test_locked_row_detected_open_row_clickable(
        self, chromium_page, tmp_path
    ) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        html = (FIXTURES / "locked_vs_open_match_rows.html").read_text(
            encoding="utf-8"
        )
        chromium_page.set_content(html)
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page

        locked = chromium_page.locator("#row-locked")
        open_row = chromium_page.locator("#row-open")
        assert driver._row_looks_locked(locked) is True
        assert driver._collect_clickable_outcomes(locked) == []
        assert driver._row_looks_locked(open_row) is False
        assert len(driver._collect_clickable_outcomes(open_row)) == 2

    def test_click_selection_raises_leg_locked(
        self, chromium_page, tmp_path, monkeypatch
    ) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
            min_minutes_to_start_for_placement=0,
        )
        html = (FIXTURES / "locked_vs_open_match_rows.html").read_text(
            encoding="utf-8"
        )
        chromium_page.set_content(html)
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page
        monkeypatch.setattr(driver, "ensure_on_tt_elite_page", lambda **kw: None)
        monkeypatch.setattr(driver, "goto_tournament", lambda url=None: None)
        monkeypatch.setattr(driver, "_is_on_tournament_page", lambda *a, **k: True)
        monkeypatch.setattr(driver, "_betslip_selection_count", lambda: 0)
        monkeypatch.setattr(
            driver, "_assert_leg_far_enough_from_kickoff", lambda leg: None
        )
        monkeypatch.setattr(
            driver, "save_placement_failure_artifacts", lambda *a, **k: tmp_path / "x.png"
        )

        leg = _leg(
            "Slawinski, Kacper",
            "Kurek, Dawid",
            "Slawinski, Kacper",
            1.65,
            mid="m15294",
            gid="15294",
            start="23:59",
        )
        with pytest.raises(LegLockedError) as excinfo:
            driver._click_selection(leg)
        assert excinfo.value.reason_code == REASON_LEG_LOCKED
        assert "15294" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Loading spinner / LOGOUT classification
# ---------------------------------------------------------------------------


class TestBetslipLoadingAndLogout:
    def test_wait_for_loading_then_not_signed_out(
        self, chromium_page, tmp_path
    ) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        html = (FIXTURES / "betslip_loading_spinner.html").read_text(
            encoding="utf-8"
        )
        chromium_page.set_content(html)
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page

        assert driver._betslip_is_loading() is True
        assert driver.wait_for_betslip_loading(timeout_s=5.0) is True
        assert driver._betslip_is_loading() is False
        # Balance still present — must not report signed_out.
        assert driver._header_looks_logged_out() is False
        assert driver.detect_session_wall() is None

    def test_logged_out_header_detected(
        self, chromium_page, tmp_path, monkeypatch
    ) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        html = (FIXTURES / "logged_out_header.html").read_text(encoding="utf-8")
        chromium_page.set_content(html)
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page
        # Avoid real reload in assert_session_ok path; probe helpers directly.
        assert driver._header_looks_logged_out() is True
        assert driver.detect_session_wall() == "signed_out"

    def test_assert_session_ok_rechecks_before_logout(
        self, chromium_page, tmp_path, monkeypatch
    ) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        # Start logged out, but after "reload" show a balance (false-positive recovery).
        chromium_page.set_content(
            (FIXTURES / "logged_out_header.html").read_text(encoding="utf-8")
        )
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page
        shots: list[str] = []

        def _reload(**kwargs):
            chromium_page.set_content(
                """
                <header><div class="wallet-balance" data-op="balance">NGN 1.00</div></header>
                <div id="betslip" class="betslip"><div data-op="betslipCount">0</div></div>
                """
            )

        monkeypatch.setattr(chromium_page, "reload", _reload)
        monkeypatch.setattr(
            driver, "screenshot", lambda label: shots.append(label) or tmp_path / "s.png"
        )
        # Should NOT raise after reload restores balance.
        driver.assert_session_ok()
        assert "LOGOUT" not in shots


class TestRebuildAfterLegLocked:
    def test_locked_leg_excluded_on_rebuild(
        self, tmp_settings: Settings
    ) -> None:
        settings = tmp_settings.model_copy(
            update={"min_minutes_to_start_for_placement": 0}
        )
        # Kickoffs ~3h ahead so site-tz rollover never marks them started.
        from tests.conftest import _default_test_kickoff

        start = _default_test_kickoff()
        legs = [
            _leg("Slawinski, K", "X", "Slawinski, K", 1.65, mid="m1", gid="15294", start=start),
            _leg("Piecowski, A", "Y", "Piecowski, A", 1.80, mid="m2", gid="2", start=start),
            _leg("Przewlocki, B", "Z", "Przewlocki, B", 1.90, mid="m3", gid="3", start=start),
        ]
        exclude = {legs[0].match_key}
        tickets, available, _ = rebuild_tickets(
            legs, settings, exclude_keys=exclude, bet_type="acca"
        )
        assert all(leg.match.game_id != "15294" for leg in available)
        assert tickets
        used = {leg.match.game_id for t in tickets for leg in t.legs}
        assert "15294" not in used
        # Prefer clean 2-fold from remaining legs.
        assert len(tickets[0].legs) == 2
