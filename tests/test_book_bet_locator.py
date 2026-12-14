"""Unit + Playwright tests for resilient Book Bet / booking-code locators."""

from __future__ import annotations

from pathlib import Path

import pytest

from tt_elite_bot.config import load_settings
from tt_elite_bot.selectors import (
    DEFAULT_BOOK_BET_LABELS,
    DEFAULT_SELECTORS,
    SportyBetSelectors,
    book_bet_label_matches,
    labels_to_anchored_regex,
)
from tt_elite_bot.sportybet_driver import SportyBetDriver


FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "betslip_book_bet_link.html"
)


class TestBookBetLabelConfig:
    def test_default_labels_match_live_and_legacy(self) -> None:
        assert book_bet_label_matches("Book Bet")
        assert book_bet_label_matches("book a bet")
        assert book_bet_label_matches("BOOKING CODE")
        assert book_bet_label_matches("Book")
        assert not book_bet_label_matches("Place Bet")
        assert not book_bet_label_matches("Print")
        assert not book_bet_label_matches("Book Betting Tips")

    def test_custom_labels_from_settings(self, tmp_path: Path) -> None:
        settings = load_settings(
            mode="dry_run",
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            book_bet_label_patterns="Book Bet,Share Slip",
        )
        assert settings.book_bet_labels_list() == ["Book Bet", "Share Slip"]
        sel = SportyBetSelectors.from_settings(settings)
        assert book_bet_label_matches("Share Slip", sel.book_bet_labels)
        assert book_bet_label_matches("Book Bet", sel.book_bet_labels)
        assert not book_bet_label_matches("Book a Bet", sel.book_bet_labels)

    def test_anchored_regex_does_not_match_place_bet(self) -> None:
        pattern = labels_to_anchored_regex(DEFAULT_BOOK_BET_LABELS)
        import re

        rx = re.compile(pattern, re.I)
        assert rx.match("Book Bet")
        assert rx.match("Book a Bet")
        assert not rx.match("Place Bet")
        assert not rx.search("Please Book a Bet now")  # anchored

    def test_default_selectors_book_regex_includes_book_bet(self) -> None:
        # Escaped spaces appear as ``Book\ Bet`` inside the Playwright text=/.../ body.
        assert r"Book\ Bet" in DEFAULT_SELECTORS.book_a_bet
        assert r"Book\ a\ Bet" in DEFAULT_SELECTORS.book_a_bet
        assert DEFAULT_SELECTORS.book_bet_pattern().match("Book Bet")
        assert DEFAULT_SELECTORS.book_bet_pattern().match("Book a Bet")


@pytest.fixture(scope="module")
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


class TestBookBetLinkFixture:
    def test_locate_book_bet_link_not_place_bet(self, chromium_page) -> None:
        html = FIXTURE_PATH.read_text(encoding="utf-8")
        chromium_page.set_content(html)
        sel = DEFAULT_SELECTORS
        book = sel.locate_book_a_bet(chromium_page)
        assert book.count() >= 1
        text = book.first.inner_text().strip()
        assert text == "Book Bet"
        # Must not resolve to Place Bet
        assert "place" not in text.lower()
        place = chromium_page.locator(sel.place_bet)
        assert place.count() >= 1
        assert place.first.inner_text().strip() == "Place Bet"

    def test_legacy_book_a_bet_button_still_matches(self, chromium_page) -> None:
        chromium_page.set_content(
            """
            <div id="betslip" class="betslip">
              <button>Book a Bet</button>
              <button>Place Bet</button>
            </div>
            """
        )
        book = DEFAULT_SELECTORS.locate_book_a_bet(chromium_page)
        assert book.count() >= 1
        assert book.first.inner_text().strip() == "Book a Bet"

    def test_driver_clicks_book_bet_link_and_reads_code(
        self, chromium_page, tmp_path: Path
    ) -> None:
        settings = load_settings(
            mode="dry_run",
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "artifacts",
            user_data_dir=tmp_path / "profile",
        )
        html = FIXTURE_PATH.read_text(encoding="utf-8")
        chromium_page.set_content(html)
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page

        book = driver._locate_book_a_bet(timeout_ms=2000)
        assert book.count() >= 1
        book.first.click()
        code = driver._read_booking_code()
        assert code == "PL7K2Q"
        driver._close_booking_modal()
        assert chromium_page.locator("#booking-modal").is_visible() is False
        # Place Bet must never have been clicked during booking-code step.
        assert chromium_page.evaluate("() => document.body.dataset.placeClicked") in (
            None,
            "",
        )

    def test_missing_book_dumps_html_artifact(
        self, chromium_page, tmp_path: Path
    ) -> None:
        settings = load_settings(
            mode="dry_run",
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "artifacts",
            user_data_dir=tmp_path / "profile",
        )
        chromium_page.set_content(
            """
            <div id="betslip" class="betslip">
              <div class="bs-item">Pelka @1.59</div>
              <button>Place Bet</button>
              <a href="#print">Print</a>
            </div>
            """
        )
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page
        # Avoid real screenshot dependency on full chromium path quirks in CI.
        driver.screenshot = lambda label: settings.artifacts_dir / f"{label}.png"  # type: ignore[method-assign]

        book = driver._locate_book_a_bet(timeout_ms=800)
        visible = False
        try:
            visible = book.count() > 0 and book.first.is_visible()
        except Exception:
            visible = book.count() > 0
        assert not visible
        path = driver.dump_betslip_html("book_bet_missing")
        assert path is not None and path.exists()
        body = path.read_text(encoding="utf-8")
        assert "Place Bet" in body
        assert "Pelka" in body
        assert "cookie" not in body.lower() or "betslip" in body.lower()
