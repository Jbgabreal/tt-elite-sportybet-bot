"""Betslip clear via per-row × (no Remove All) + smart reuse of leftover legs."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.sportybet_driver import SportyBetDriver
from tt_elite_bot.strategy import CleanLeg
from tests.conftest import make_match

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ROW_X_HTML = (FIXTURES / "betslip_row_close_x.html").read_text(encoding="utf-8")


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


def _driver(tmp_settings: Settings, page) -> SportyBetDriver:
    driver = SportyBetDriver(tmp_settings, headed=False)
    driver._page = page
    driver.assert_session_ok = lambda: None  # type: ignore[method-assign]
    tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
    driver.screenshot = (  # type: ignore[method-assign]
        lambda label: tmp_settings.artifacts_dir / f"{label}.png"
    )
    # Avoid real network reload in clear retries for fixture pages.
    driver._reload_for_betslip_clear = lambda: None  # type: ignore[method-assign]
    return driver


def _baron_leg() -> CleanLeg:
    return CleanLeg(
        match=make_match(
            "Fira, Damian",
            "Baron, Mariusz",
            "Baron, Mariusz",
            1.68,
            mid="m-baron",
            start="11:00",
        ),
        reason="test",
        h2h_strong=True,
    )


class TestBetslipRowCloseClear:
    def test_clear_via_row_x_without_remove_all(
        self, chromium_page, tmp_settings: Settings
    ) -> None:
        chromium_page.set_content(ROW_X_HTML)
        driver = _driver(tmp_settings, chromium_page)

        assert driver._betslip_selection_count() == 1
        assert driver._remove_all_visible() is False

        remaining = driver.clear_betslip(require_empty=True)
        assert remaining == 0
        assert chromium_page.locator("#slip-legs [data-op='selection']").count() == 0
        assert chromium_page.locator("[data-op='betslipCount']").inner_text() == "0"
        # Must not click the left market-panel grey ×.
        assert (
            chromium_page.evaluate("() => document.body.dataset.marketCloseClicks")
            in (None, "", "0")
        )

    def test_row_clear_stays_scoped_to_betslip(
        self, chromium_page, tmp_settings: Settings
    ) -> None:
        chromium_page.set_content(ROW_X_HTML)
        driver = _driver(tmp_settings, chromium_page)
        # Explicit per-row path only.
        before = driver._betslip_selection_count()
        assert before == 1
        assert driver._remove_betslip_legs_individually() == 0
        assert (
            chromium_page.evaluate("() => document.body.dataset.marketCloseClicks")
            in (None, "", "0")
        )

    def test_clear_failure_saves_html_and_screenshot(
        self, tmp_settings: Settings, monkeypatch
    ) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        shots: list[str] = []
        htmls: list[str] = []

        def _shot(label: str) -> Path:
            path = tmp_settings.artifacts_dir / f"{label}.png"
            path.write_bytes(b"png")
            shots.append(label)
            return path

        def _dump(label: str = "book_bet_missing") -> Path:
            path = tmp_settings.artifacts_dir / f"{label}.html"
            path.write_text("<div id='betslip'>stub</div>", encoding="utf-8")
            htmls.append(label)
            return path

        monkeypatch.setattr(driver, "screenshot", _shot)
        monkeypatch.setattr(driver, "dump_betslip_html", _dump)
        monkeypatch.setattr(driver, "_close_booking_modal", lambda: None)
        monkeypatch.setattr(driver, "_ensure_betslip_panel_ready", lambda: None)
        monkeypatch.setattr(driver, "_accept_betslip_changes", lambda: False)
        monkeypatch.setattr(driver, "_remove_all_visible", lambda: False)
        monkeypatch.setattr(driver, "_reload_for_betslip_clear", lambda: None)
        monkeypatch.setattr(
            driver, "_remove_betslip_legs_individually", lambda **kw: 1
        )
        monkeypatch.setattr(driver, "_betslip_selection_count", lambda: 1)
        monkeypatch.setattr(
            driver, "_page_url", lambda: "https://www.sportybet.com/ng/sport/x"
        )

        with pytest.raises(RuntimeError, match="Could not clear SportyBet betslip"):
            driver.clear_betslip(require_empty=True)
        assert "clear_betslip_failed" in shots
        assert "clear_betslip_failed" in htmls


class TestBetslipReuse:
    def test_reuse_when_slip_already_has_target_leg(
        self, chromium_page, tmp_settings: Settings, monkeypatch
    ) -> None:
        chromium_page.set_content(ROW_X_HTML)
        driver = _driver(tmp_settings, chromium_page)
        leg = _baron_leg()

        assert driver.betslip_already_has_legs([leg]) is True

        cleared = {"n": 0}
        clicked = {"n": 0}

        def _clear(*, require_empty: bool = True) -> int:
            cleared["n"] += 1
            return 0

        def _click(leg_arg: CleanLeg) -> None:
            clicked["n"] += 1

        monkeypatch.setattr(driver, "clear_betslip", _clear)
        monkeypatch.setattr(driver, "_click_selection", _click)

        reused = driver._prepare_betslip_for_legs([leg])
        assert reused is True
        assert cleared["n"] == 0
        assert clicked["n"] == 0
        # Slip still has the Baron row.
        assert chromium_page.locator("#slip-legs [data-op='selection']").count() == 1

    def test_prepare_clears_when_slip_has_different_leg(
        self, chromium_page, tmp_settings: Settings, monkeypatch
    ) -> None:
        chromium_page.set_content(ROW_X_HTML)
        driver = _driver(tmp_settings, chromium_page)
        other = CleanLeg(
            match=make_match(
                "Alice", "Bob", "Alice", 1.70, mid="m-other", start="12:00"
            ),
            reason="test",
            h2h_strong=True,
        )
        assert driver.betslip_already_has_legs([other]) is False

        cleared = {"n": 0}
        clicked = {"n": 0}

        def _clear(*, require_empty: bool = True) -> int:
            cleared["n"] += 1
            # Simulate clear emptying the fixture slip.
            chromium_page.evaluate(
                "() => { document.getElementById('slip-legs').innerHTML = ''; "
                "document.querySelector('[data-op=\"betslipCount\"]').textContent = '0'; }"
            )
            return 0

        def _click(leg_arg: CleanLeg) -> None:
            clicked["n"] += 1

        monkeypatch.setattr(driver, "clear_betslip", _clear)
        monkeypatch.setattr(driver, "_click_selection", _click)
        monkeypatch.setattr(driver, "wait_for_betslip_loading", lambda **kw: None)

        reused = driver._prepare_betslip_for_legs([other])
        assert reused is False
        assert cleared["n"] == 1
        assert clicked["n"] == 1
