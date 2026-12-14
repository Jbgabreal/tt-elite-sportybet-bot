"""Playwright selector hygiene: no CSS+text= mixes, constants parse, helpers work."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tt_elite_bot.selectors import (
    DEFAULT_SELECTORS,
    SportyBetSelectors,
    assert_selector_engines_ok,
    is_mixed_engine_selector,
    locate_any,
)


# --- unit: mixed-engine detector ---------------------------------------------


class TestMixedEngineDetector:
    def test_flags_classic_bug_balance(self) -> None:
        bad = (
            "[class*='balance'], [class*='Balance'], [data-op='balance'], "
            "text=/NGN|₦/"
        )
        assert is_mixed_engine_selector(bad)

    def test_flags_classic_bug_remove_all(self) -> None:
        bad = (
            "text=/Remove All|Clear All|Delete All/i, "
            "button[class*='remove-all'], [data-op='removeAll']"
        )
        assert is_mixed_engine_selector(bad)

    def test_flags_classic_bug_booking_code(self) -> None:
        bad = (
            "[class*='booking'] [class*='code'], [class*='booking-code'], "
            "text=/^[A-Z0-9]{6}$/"
        )
        assert is_mixed_engine_selector(bad)

    def test_allows_pure_css_comma_list(self) -> None:
        assert not is_mixed_engine_selector(
            "[class*='balance'], [class*='Balance'], [data-op='balance']"
        )

    def test_allows_pure_text_with_commas_inside_regex(self) -> None:
        # Commas live inside the regex body — not selector separators.
        assert not is_mixed_engine_selector(
            "text=/Remove All|Clear All|Delete All/i"
        )

    def test_allows_text_xpath_chain(self) -> None:
        assert not is_mixed_engine_selector(
            "text=/Total Odds|total odds/i >> xpath=.."
        )

    def test_assert_raises(self) -> None:
        with pytest.raises(ValueError, match="Illegal mixed-engine"):
            assert_selector_engines_ok(
                "[class*='balance'], text=/NGN/", name="demo"
            )


class TestDefaultSelectorsClean:
    def test_as_dict_has_no_mixed_engines(self) -> None:
        for name, sel in DEFAULT_SELECTORS.as_dict().items():
            assert not is_mixed_engine_selector(sel), f"{name}: {sel}"

    def test_scan_repo_for_mixed_locator_strings(self) -> None:
        """Static audit: no page.locator("css, text=...") leftovers in package."""
        root = Path(__file__).resolve().parents[1] / "tt_elite_bot"
        offenders: list[str] = []
        # Only flag assignment / default strings that look like selector constants.
        assign_re = re.compile(
            r"""(?:locator\(|wait_for_selector\(|query_selector\()\s*['"]([^'"]+)['"]"""
            r"""|(?:=|:)\s*['"]([^'"]*(?:text=/[^'"]*|text=[^'"]*)[^'"]*)['"]""",
        )
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for m in assign_re.finditer(text):
                candidate = m.group(1) or m.group(2) or ""
                if not candidate or "Illegal mixed-engine" in candidate:
                    continue
                if is_mixed_engine_selector(candidate):
                    offenders.append(f"{path.name}: {candidate}")
        assert offenders == []


# --- Playwright: every constant must parse -----------------------------------


@pytest.fixture(scope="module")
def chromium_page():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - env without browsers
        pw.stop()
        pytest.skip(f"Chromium not available: {exc}")
    page = browser.new_page()
    yield page
    browser.close()
    pw.stop()


MOCK_HTML = """
<!doctype html>
<html><body>
  <button>Login</button>
  <div class="wallet-balance" data-op="balance">NGN 12,500.00</div>
  <div class="m-table-row m-content-row match-row">
    <span class="home-team">Kowalski, Kamil</span>
    <span class="away-team">Nowak, Piotr</span>
    <span class="clock">14:00</span>
    <button class="m-outcome odd">1.85</button>
    <button class="m-outcome odd">1.95</button>
  </div>
  <div id="betslip" class="betslip">
    <div class="bs-item">Kowalski, Kamil<br/>1.85</div>
    <div>Total Odds 1.85</div>
    <input class="stake" value="1000" />
    <button data-op="removeAll">Remove All</button>
    <button>Book a Bet</button>
    <div class="booking-code">ABC123</div>
    <button>Place Bet</button>
    <button>Confirm</button>
  </div>
  <div>Open Bets 2</div>
</body></html>
"""


class TestPlaywrightParsesSelectors:
    def test_every_as_dict_selector_parses(self, chromium_page) -> None:
        chromium_page.set_content(MOCK_HTML)
        errors: list[str] = []
        for name, sel in DEFAULT_SELECTORS.as_dict().items():
            try:
                chromium_page.locator(sel).count()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: {exc}")
        assert errors == [], errors

    def test_composed_balance_remove_booking(self, chromium_page) -> None:
        chromium_page.set_content(MOCK_HTML)
        sel = DEFAULT_SELECTORS
        assert sel.locate_balance(chromium_page).count() >= 1
        assert sel.locate_remove_all(chromium_page).count() >= 1
        assert sel.locate_booking_code(chromium_page).count() >= 1
        assert sel.locate_book_a_bet(chromium_page).count() >= 1

    def test_legacy_mixed_strings_still_fail_in_playwright(self, chromium_page) -> None:
        """Guardrail: the original Bukola Scan Now bug must remain detectable."""
        chromium_page.set_content(MOCK_HTML)
        bad = (
            "[class*='balance'], [class*='Balance'], [data-op='balance'], "
            "text=/NGN|₦/"
        )
        with pytest.raises(Exception, match=r"Unexpected token|CSS|selector"):
            chromium_page.locator(bad).count()

    def test_match_row_and_odds(self, chromium_page) -> None:
        chromium_page.set_content(MOCK_HTML)
        rows = chromium_page.locator(DEFAULT_SELECTORS.match_row)
        assert rows.count() == 1
        assert rows.first.locator(DEFAULT_SELECTORS.odds_button).count() >= 2

    def test_book_place_confirm_text_selectors(self, chromium_page) -> None:
        chromium_page.set_content(MOCK_HTML)
        assert chromium_page.locator(DEFAULT_SELECTORS.book_a_bet).count() >= 1
        assert DEFAULT_SELECTORS.locate_book_a_bet(chromium_page).count() >= 1
        assert chromium_page.locator(DEFAULT_SELECTORS.place_bet).count() >= 1
        assert chromium_page.locator(DEFAULT_SELECTORS.confirm_bet).count() >= 1

    def test_book_bet_link_variant_in_fixture(self, chromium_page) -> None:
        """Live NG label is 'Book Bet' (link), not only 'Book a Bet'."""
        chromium_page.set_content(
            """
            <div id="betslip" class="betslip">
              <button>Place Bet</button>
              <a href="#">Book Bet</a>
              <a href="#">Print</a>
            </div>
            """
        )
        book = DEFAULT_SELECTORS.locate_book_a_bet(chromium_page)
        assert book.count() >= 1
        assert book.first.inner_text().strip() == "Book Bet"

    def test_locate_any_or_composition(self, chromium_page) -> None:
        chromium_page.set_content(MOCK_HTML)
        loc = locate_any(
            chromium_page,
            css=["[data-op='missing']"],
            text_re=r"NGN|₦",
        )
        assert loc.count() >= 1


def test_sportybet_selectors_custom_extra_validated() -> None:
    sel = SportyBetSelectors(extra={"custom": "text=Hello"})
    assert "custom" in sel.as_dict()
