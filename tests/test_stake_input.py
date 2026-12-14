"""SportyBet NG stake input (#j_stake_*) + no false LOGOUT while Loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from tt_elite_bot.config import load_settings
from tt_elite_bot.sportybet_driver import SessionWallError, SportyBetDriver

FIXTURES = Path(__file__).resolve().parent / "fixtures"
STAKE_HTML = (FIXTURES / "betslip_stake_m_input.html").read_text(encoding="utf-8")
LOADING_HTML = (FIXTURES / "betslip_loading_spinner.html").read_text(
    encoding="utf-8"
)
BOOKING_MODAL_HTML = (
    FIXTURES / "betslip_booking_modal_blocks_stake.html"
).read_text(encoding="utf-8")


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
    return driver


class TestStakeInputMStake:
    def test_locate_j_stake_inside_betslip(self, chromium_page, tmp_path) -> None:
        chromium_page.set_content(STAKE_HTML)
        driver = _driver(tmp_path, chromium_page)
        loc = driver._locate_stake_input()
        assert loc is not None
        assert loc.count() >= 1
        assert loc.first.get_attribute("placeholder") == "min. 10"
        assert "m-input" in (loc.first.get_attribute("class") or "")

    def test_set_stake_integer_and_verifies(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(STAKE_HTML)
        driver = _driver(tmp_path, chromium_page)

        potential = driver.set_stake(600)
        assert chromium_page.locator("#stake-field").input_value() == "600"
        # Potential Win ≈ 600 * 1.74
        assert potential is not None
        assert potential == pytest.approx(1044.0, abs=0.05)
        assert driver._stake_error_text() == ""

        # read_betslip uses the same locator.
        _, _, stake = driver.read_betslip()
        assert stake == pytest.approx(600.0)

    def test_set_stake_raises_on_visible_error_tips(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(STAKE_HTML)
        driver = _driver(tmp_path, chromium_page)
        with pytest.raises(RuntimeError, match="Stake rejected|Minimum stake"):
            driver.set_stake(5)

    def test_legacy_stake_selectors_still_in_fallback(self) -> None:
        from tt_elite_bot.selectors import DEFAULT_SELECTORS

        css = DEFAULT_SELECTORS.stake_input
        assert "[id^='j_stake_'] input" in css
        assert "input[class*='stake']" in css
        assert DEFAULT_SELECTORS.stake_input_css[0].startswith("[id^='j_stake_']")


class TestBookingModalBeforeStake:
    def test_close_booking_modal_then_set_stake(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(BOOKING_MODAL_HTML)
        driver = _driver(tmp_path, chromium_page)

        assert driver._booking_code_modal_visible() is True
        # Capture would already have read XK9P2M; keep it, just dismiss.
        code = chromium_page.locator("#booking-code-value").inner_text().strip()
        assert code == "XK9P2M"

        assert driver._close_booking_modal(wait_for_stake=True, timeout_s=5.0) is True
        assert driver._booking_code_modal_visible() is False
        assert (
            chromium_page.evaluate("() => document.body.dataset.modalClosed") == "1"
        )

        potential = driver.set_stake(600)
        assert chromium_page.locator("#stake-field").input_value() == "600"
        assert potential == pytest.approx(1044.0, abs=0.05)
        # Booking code text remains in DOM history / was captured earlier.
        assert code == "XK9P2M"

    def test_set_stake_auto_dismisses_blocking_modal(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(BOOKING_MODAL_HTML)
        driver = _driver(tmp_path, chromium_page)
        assert driver._booking_code_modal_visible() is True
        driver.set_stake(250)
        assert driver._booking_code_modal_visible() is False
        assert chromium_page.locator("#stake-field").input_value() == "250"


class TestNoFalseLogoutWhileLoading:
    def test_assert_session_ok_with_balance_during_loading(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(LOADING_HTML)
        driver = _driver(tmp_path, chromium_page)
        shots: list[str] = []
        driver.screenshot = lambda label: shots.append(label) or (
            tmp_path / f"{label}.png"
        )
        # Must wait out Loading and treat balance as logged in — never LOGOUT.
        driver.assert_session_ok()
        assert "LOGOUT" not in shots

    def test_my_account_counts_as_logged_in(
        self, chromium_page, tmp_path
    ) -> None:
        html = """
        <header>
          <button type="button">My Account</button>
          <button type="button">Login</button>
        </header>
        <div id="betslip" class="betslip">
          <div class="m-loading">Loading...</div>
          <div data-op="betslipCount">0</div>
        </div>
        <script>
          setTimeout(() => {
            document.querySelector('.m-loading').remove();
          }, 300);
        </script>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        assert driver._header_looks_logged_in() is True
        assert driver._header_looks_logged_out() is False
        driver.assert_session_ok()
        assert driver.detect_session_wall() is None
