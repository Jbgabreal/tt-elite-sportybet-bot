"""Pre-confirm drift false positive: hidden print clone + Confirm click."""

from __future__ import annotations

from pathlib import Path

import pytest

from tt_elite_bot.config import load_settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.sportybet_driver import (
    SportyBetDriver,
    _is_valid_booking_code,
)
from tt_elite_bot.strategy import CleanLeg
from tests.conftest import make_match

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CONFIRM_HTML = (FIXTURES / "betslip_confirm_braun.html").read_text(
    encoding="utf-8"
)


@pytest.fixture
def chromium_page():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover
        pw.stop()
        pytest.skip(f"Chromium not available: {exc}")
    page = browser.new_page()
    yield page
    browser.close()
    pw.stop()


def _driver(tmp_path, page) -> SportyBetDriver:
    settings = load_settings(
        sqlite_path=tmp_path / "t.db",
        artifacts_dir=tmp_path / "a",
        user_data_dir=tmp_path / "p",
        telegram_bot_token="",
        telegram_chat_id="",
        site_timezone="America/Toronto",
    )
    settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
    driver = SportyBetDriver(settings, headed=False)
    driver._page = page
    driver.screenshot = lambda label: settings.artifacts_dir / f"{label}.png"
    driver.assert_session_ok = lambda: None  # type: ignore[method-assign]
    return driver


def _braun_leg() -> CleanLeg:
    return CleanLeg(
        match=make_match(
            "Braun, Josef",
            "Kuzmicz, Jakub",
            "Braun, Josef",
            1.90,
            mid="m-braun",
            start="15:00",
        ),
        reason="test",
        h2h_strong=True,
    )


class TestReadBetslipIgnoresPrintClone:
    def test_root_cause_hidden_print_would_double_count(
        self, chromium_page, tmp_path
    ) -> None:
        """Document the PR #29-era failure mode against the live confirm DOM."""
        chromium_page.set_content(CONFIRM_HTML)
        # Old relative CSS matched [class*='bet-item'] → print clone + live row.
        raw_items = chromium_page.locator(
            "#j_betslip .m-list .m-item, [class*='bet-item'], [class*='selection']"
        )
        assert raw_items.count() >= 2  # live + hidden print

        driver = _driver(tmp_path, chromium_page)
        legs, total, stake = driver.read_betslip()
        assert len(legs) == 1, (
            "read_betslip must ignore #j_betslips_print — "
            f"got {len(legs)} legs: {[l.get('selection') for l in legs]}"
        )
        assert legs[0]["odds"] == pytest.approx(1.90)
        assert "Braun" in (legs[0]["selection"] or "")
        assert total == pytest.approx(1.90)
        assert stake == pytest.approx(600.0)

        # Pre-confirm drift must pass for the test-single min_total override.
        ledger = Ledger(driver.settings.sqlite_path)
        guards = Guardrails(driver.settings, ledger)
        expected = [_braun_leg()]
        driver._stamp_slip_legs_from_expected(expected, legs)
        result = guards.check_odds_drift(
            expected,
            slip_legs=legs,
            slip_total_odds=total,
            slip_stake=stake,
            planned_stake=600.0,
            min_total_odds=1.0,
        )
        assert result.ok, result.reasons

    def test_betslip_count_is_one(self, chromium_page, tmp_path) -> None:
        chromium_page.set_content(CONFIRM_HTML)
        driver = _driver(tmp_path, chromium_page)
        assert driver._betslip_selection_count() == 1


class TestConfirmButtonAndSuccess:
    def test_confirm_data_op_and_success_modal_code(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(CONFIRM_HTML)
        driver = _driver(tmp_path, chromium_page)

        place = driver._locate_place_bet()
        assert place.count() >= 1
        place.first.click()
        assert chromium_page.locator("#confirm-overlay").is_visible()

        confirm = driver._locate_confirm_bet()
        assert confirm.count() >= 1
        assert "desktop-betslip-confirm-button" in (
            confirm.first.get_attribute("data-op") or ""
        )

        # Drift check at confirm step still clean.
        legs, total, stake = driver.read_betslip()
        assert len(legs) == 1
        assert stake == pytest.approx(600.0)

        before = driver._peek_header_balance()
        confirm.first.click()
        assert chromium_page.evaluate("() => document.body.dataset.confirmed") == "1"
        assert driver._detect_place_success(before_balance=before) is True
        assert driver._betslip_selection_count() == 0

        # Live path: booking code from success modal, then close it.
        code = driver._read_post_place_booking_code(timeout_s=3.0)
        assert code == "PL7K2Q"
        assert driver._close_post_place_modal(timeout_s=3.0) is True
        assert (
            chromium_page.evaluate("() => document.body.dataset.modalClosed")
            == "1"
        )


class TestBookingCodeSentinel:
    def test_logout_is_not_a_booking_code(self) -> None:
        assert _is_valid_booking_code("LOGOUT") is False
        assert _is_valid_booking_code("CANCEL") is False
        assert _is_valid_booking_code("XK9P2M") is True
        assert _is_valid_booking_code("ABC123") is True
        # SportyBet issues all-letter codes; digit presence is not required.
        assert _is_valid_booking_code("ABCDEF") is True
        assert _is_valid_booking_code("RYSCZY") is True

    def test_read_booking_code_skips_logout_token(
        self, chromium_page, tmp_path
    ) -> None:
        html = """
        <div>LOGOUT</div>
        <div class="booking-modal" style="display:block">
          <div class="booking-label">Booking Code</div>
          <div class="booking-code">PL7K2Q</div>
        </div>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        assert driver._read_booking_code() == "PL7K2Q"

    def test_post_place_never_returns_sentinel(
        self, chromium_page, tmp_path
    ) -> None:
        html = """
        <div class="success-modal" style="display:block">
          <div>Bet Successful</div>
          <div>LOGOUT</div>
          <div>Share</div>
        </div>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        assert driver._read_post_place_booking_code(timeout_s=1.0) is None
