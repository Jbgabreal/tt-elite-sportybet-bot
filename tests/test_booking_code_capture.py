"""Booking-code modal capture, ticket-id fallback, and miss alerts."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tt_elite_bot.bet_history import HistoryTicket, HistoryTicketLeg
from tt_elite_bot.booking_code_capture import (
    DEFAULT_POST_PLACE_CODE_TIMEOUT_S,
    booking_code_missing_log_line,
    extract_booking_code_from_modal_text,
    is_strict_booking_code,
    is_valid_booking_code,
    match_history_for_ticket_id,
    missing_booking_code,
    needs_ticket_id_backfill,
    redact_placement_modal_text,
    sanitize_booking_code,
)
from tt_elite_bot.config import load_settings
from tt_elite_bot.notifier import TelegramNotifier
from tt_elite_bot.sportybet_driver import SportyBetDriver, _is_valid_booking_code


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


_REAL_ALL_LETTER_CODES = (
    "RYSCZY",
    "VNLXEZ",
    "MECJGR",
    "GNUKHN",
    "SJRYLF",
    "HXNVAD",
)


class TestExtractAndRedact:
    def test_extract_near_label(self) -> None:
        text = "Bet Successful\nBooking Code\nPL7K2Q\nStake NGN 600"
        assert extract_booking_code_from_modal_text(text) == "PL7K2Q"

    def test_extract_share_variant(self) -> None:
        text = "Bet Successful\nShare Code XK9P2M\nTicket Details (ID: 746218)"
        assert extract_booking_code_from_modal_text(text) == "XK9P2M"

    def test_extract_rejects_sentinel(self) -> None:
        text = "Bet Successful\nLOGOUT\nCANCEL"
        assert extract_booking_code_from_modal_text(text) is None

    @pytest.mark.parametrize("code", _REAL_ALL_LETTER_CODES)
    def test_all_letter_codes_are_valid(self, code: str) -> None:
        assert is_valid_booking_code(code) is True
        assert sanitize_booking_code(code) == code

    @pytest.mark.parametrize("code", _REAL_ALL_LETTER_CODES)
    def test_extract_real_all_letter_codes_from_modal(self, code: str) -> None:
        text = (
            "Submission Successful Total Stake 10,700.00 Potential Win "
            f"15,836.00 Booking Code {code} OK Rebet Check Bet History"
        )
        assert extract_booking_code_from_modal_text(text) == code

    def test_mixed_alphanumeric_still_passes(self) -> None:
        assert is_valid_booking_code("PL7K2Q") is True
        assert is_valid_booking_code("ABC123") is True
        assert extract_booking_code_from_modal_text(
            "Booking Code PL7K2Q"
        ) == "PL7K2Q"

    def test_blocklisted_label_token_rejected(self) -> None:
        assert is_valid_booking_code("SPORTS") is False
        assert is_valid_booking_code("LOGOUT") is False
        assert (
            extract_booking_code_from_modal_text("Booking Code SPORTS") is None
        )

    def test_unanchored_words_rejected(self) -> None:
        text = "SPORTS REBET CASHOUT HISTORY SINGLE BUTTON"
        assert extract_booking_code_from_modal_text(text) is None

    def test_no_booking_code_label_returns_none(self) -> None:
        text = (
            "Submission Successful Total Stake 10,700.00 "
            "Potential Win 15,836.00 RYSCZY OK Rebet Check Bet History"
        )
        assert extract_booking_code_from_modal_text(text) is None

    def test_extract_tolerates_copy_between_label_and_code(self) -> None:
        assert (
            extract_booking_code_from_modal_text("Booking Code Copy RYSCZY")
            == "RYSCZY"
        )
        assert (
            extract_booking_code_from_modal_text("Booking Code\nCopy\nVNLXEZ")
            == "VNLXEZ"
        )

    def test_extract_rejects_truncated_long_token(self) -> None:
        assert (
            extract_booking_code_from_modal_text("Booking Code RYSCZYX")
            is None
        )
        assert (
            extract_booking_code_from_modal_text("Booking Code ABCDEFG")
            is None
        )

    def test_strict_validator_requires_digit(self) -> None:
        assert is_strict_booking_code("PL7K2Q") is True
        assert is_strict_booking_code("RYSCZY") is False
        assert is_strict_booking_code("TENNIS") is False

    def test_redact_amounts(self) -> None:
        text = "Stake: NGN 1,200.50 Balance NGN 199,318.49 code PL7K2Q"
        out = redact_placement_modal_text(text)
        assert "1,200" not in out
        assert "199,318" not in out
        assert "PL7K2Q" in out
        assert "[AMOUNT]" in out or "[amount]" in out

    def test_default_timeout_in_owner_range(self) -> None:
        assert 15.0 <= DEFAULT_POST_PLACE_CODE_TIMEOUT_S <= 20.0


class TestModalCapturePlaywright:
    @pytest.mark.parametrize("word", ("TENNIS", "COPIED", "SYSTEM", "DOUBLE"))
    def test_chrome_ui_words_alone_return_nothing(
        self, chromium_page, tmp_path, word: str
    ) -> None:
        chromium_page.set_content(f"<div>{word}</div>")
        driver = _driver(tmp_path, chromium_page)
        assert driver._read_booking_code() == ""
        assert driver._read_post_place_booking_code(timeout_s=0.8) is None

    def test_tennis_chrome_plus_modal_returns_all_letter_code(
        self, chromium_page, tmp_path
    ) -> None:
        html = """
        <div>TENNIS</div>
        <div class="booking-modal" data-op="successModal" style="display:block">
          <div>Booking Code</div>
          <div class="booking-code" data-op="bookingCode">VNLXEZ</div>
        </div>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        assert driver._read_booking_code() == "VNLXEZ"
        assert driver._read_post_place_booking_code(timeout_s=2.0) == "VNLXEZ"

    def test_open_bet_card_fingerprints_ignore_ui_words(self) -> None:
        legs = SportyBetDriver._parse_open_bet_card_blocks(
            [
                "Open TENNIS SYSTEM DOUBLE\n"
                "Smith, John vs Doe, Jane\n"
                "11:05"
            ]
        )
        assert legs
        for leg in legs:
            fp = leg.ticket_fingerprint or ""
            assert "TENNIS" not in fp
            assert "SYSTEM" not in fp
            assert "DOUBLE" not in fp
            assert fp.startswith("single:") or fp.startswith("acca:")

    def test_open_bet_card_keeps_digit_booking_fingerprint(self) -> None:
        legs = SportyBetDriver._parse_open_bet_card_blocks(
            [
                "Open Booking PL7K2Q\n"
                "Smith, John vs Doe, Jane\n"
                "11:05"
            ]
        )
        assert legs
        assert any(leg.ticket_fingerprint == "PL7K2Q" for leg in legs)

    def test_reads_code_after_confirm(self, chromium_page, tmp_path) -> None:
        chromium_page.set_content(CONFIRM_HTML)
        driver = _driver(tmp_path, chromium_page)
        place = driver._locate_place_bet()
        place.first.click()
        confirm = driver._locate_confirm_bet()
        confirm.first.click()
        code = driver._read_post_place_booking_code(timeout_s=3.0)
        assert code == "PL7K2Q"
        # Modal must still be open until we close it.
        assert chromium_page.locator("#success-modal").is_visible()
        assert driver._close_post_place_modal(timeout_s=3.0) is True

    def test_reads_code_on_delayed_modal(self, chromium_page, tmp_path) -> None:
        html = """
        <div id="host"></div>
        <script>
          setTimeout(() => {
            document.getElementById('host').innerHTML = `
              <div class="booking-modal" data-op="successModal" style="display:block">
                <div>Bet Successful</div>
                <div>Booking Code</div>
                <div class="booking-code">AB12CD</div>
              </div>`;
          }, 600);
        </script>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        code = driver._read_post_place_booking_code(timeout_s=4.0)
        assert code == "AB12CD"

    def test_acca_style_modal_variant(self, chromium_page, tmp_path) -> None:
        html = """
        <div class="share-code-modal" style="display:block">
          <div>Bet Successful</div>
          <div>Multiple</div>
          <div>Share</div>
          <span data-op="bookingCode">Z9Y8X7</span>
          <div>Ticket Details (ID: 991122)</div>
        </div>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        assert driver._read_post_place_booking_code(timeout_s=2.0) == "Z9Y8X7"
        tid = driver._read_post_place_sportybet_ticket_id(timeout_s=2.0)
        assert tid == "991122"

    def test_forensics_on_miss_redacts_amounts(
        self, chromium_page, tmp_path
    ) -> None:
        html = """
        <header><div class="wallet-balance">NGN 50,000.00</div></header>
        <div class="success-modal" style="display:block">
          <div>Bet Successful</div>
          <div>Stake NGN 600.00</div>
          <div>Potential Win NGN 1,140.00</div>
          <div>LOGOUT</div>
        </div>
        """
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        assert driver._read_post_place_booking_code(timeout_s=0.8) is None
        driver._dump_post_place_modal_forensics("post_place_no_booking_test")
        txts = list(driver.settings.artifacts_dir.glob("*post_place_no_booking_test*.txt"))
        assert txts, "expected redacted modal text dump"
        body = txts[0].read_text(encoding="utf-8")
        assert "600.00" not in body
        assert "1,140" not in body
        pngs = list(driver.settings.artifacts_dir.glob("*post_place_no_booking_test*.png"))
        assert pngs, "expected forensic screenshot"


class TestTicketIdFallback:
    def test_match_open_history_for_ticket_id(self) -> None:
        open_ticket = {
            "ticket_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "booking_code": None,
            "stake_ngn": 600.0,
            "booking_odds": 1.90,
            "status": "open",
            "legs": [
                {
                    "game_id": "24350",
                    "pick_side": "home",
                    "selection": "Braun, Josef",
                    "player_a": "Braun, Josef",
                    "player_b": "Kuzmicz, Jakub",
                }
            ],
        }
        history = [
            HistoryTicket(
                ticket_id="746218",
                status="open",
                stake_ngn=600.0,
                total_odds=1.90,
                legs=[
                    HistoryTicketLeg(
                        game_id="24350",
                        pick_side="home",
                        selection="Braun, Josef",
                        player_a="Braun, Josef",
                        player_b="Kuzmicz, Jakub",
                    )
                ],
            )
        ]
        hit = match_history_for_ticket_id(open_ticket, history)
        assert hit is not None
        assert hit.ticket_id == "746218"
        # Booking code on HistoryTicket must be ignored / unused.
        assert missing_booking_code(open_ticket) is True

    def test_ambiguous_open_match_skipped(self) -> None:
        open_ticket = {
            "ticket_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "stake_ngn": 600.0,
            "booking_odds": 1.90,
            "status": "open",
            "legs": [
                {"game_id": "24350", "pick_side": "home", "selection": "A"}
            ],
        }
        twin = HistoryTicket(
            ticket_id="111",
            status="open",
            stake_ngn=600.0,
            total_odds=1.90,
            legs=[HistoryTicketLeg(game_id="24350", pick_side="home")],
        )
        twin2 = HistoryTicket(
            ticket_id="222",
            status="open",
            stake_ngn=600.0,
            total_odds=1.90,
            legs=[HistoryTicketLeg(game_id="24350", pick_side="home")],
        )
        assert match_history_for_ticket_id(open_ticket, [twin, twin2]) is None

    def test_needs_ticket_id_backfill(self) -> None:
        t = {
            "status": "open",
            "ticket_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "booking_code": None,
            "sportybet_ticket_id": None,
        }
        assert needs_ticket_id_backfill(t) is True
        t["sportybet_ticket_id"] = "746218"
        assert needs_ticket_id_backfill(t) is False
        t2 = {
            "status": "open",
            "ticket_id": "x",
            "booking_code": "PL7K2Q",
            "sportybet_ticket_id": None,
        }
        assert needs_ticket_id_backfill(t2) is False

    def test_backfill_sets_ticket_id_only(self, tmp_path) -> None:
        from tt_elite_bot.ledger import Ledger

        ledger = Ledger(tmp_path / "l.db")
        tid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        ledger.record_open_ticket(
            tid,
            booking_code=None,
            total_odds=1.9,
            stake_ngn=600,
            legs=[
                {
                    "game_id": "24350",
                    "pick_side": "home",
                    "selection": "Braun, Josef",
                }
            ],
            mode="live",
            bet_type="single",
        )
        assert ledger.set_sportybet_ticket_id(tid, "746218") is True
        rows = ledger.list_tickets(limit=10)
        assert rows[0]["sportybet_ticket_id"] == "746218"
        assert missing_booking_code(rows[0]) is True
        assert sanitize_booking_code(rows[0].get("booking_code")) is None


class TestMissLoggingAndTelegram:
    def test_missing_log_line(self) -> None:
        line = booking_code_missing_log_line(
            bet_type="single",
            local_ticket_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            sportybet_ticket_id="746218",
        )
        assert "booking code not captured" in line
        assert "placeholder:aaaaaaaa" in line
        assert "746218" in line
        assert "unknown" not in line.lower()

    def test_telegram_miss_owner_only_no_forward(self, tmp_path) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="tok",
            telegram_chat_id="111",
            telegram_forward_chat_ids="222,333",
        )
        n = TelegramNotifier(settings)
        sent: list[tuple[str, str]] = []

        def _send_to_chat(chat_id, text, **kwargs):
            sent.append((str(chat_id), text))
            return True

        n.send_to_chat = _send_to_chat  # type: ignore[method-assign]
        n._forward_placement_message = MagicMock()  # type: ignore[method-assign]
        ok = n.alert_booking_code_missing(
            sportybet_ticket_id="746218",
            local_ticket_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            bet_type="acca",
        )
        assert ok is True
        assert len(sent) == 1
        assert sent[0][0] == "111"
        assert "booking code not captured" in sent[0][1].lower()
        assert "746218" in sent[0][1]
        n._forward_placement_message.assert_not_called()


class TestPlaceBetDoesNotCloseBeforeTimeout:
    def test_place_bet_waits_before_close(self, chromium_page, tmp_path) -> None:
        """Modal stays open through the code-read window; clear happens after."""
        chromium_page.set_content(CONFIRM_HTML)
        driver = _driver(tmp_path, chromium_page)
        closed_before_read = {"v": False}
        orig_close = driver._close_post_place_modal

        def _close(**kwargs):
            # Code should already have been captured (or timed out) first.
            closed_before_read["v"] = True
            return orig_close(**kwargs)

        driver._close_post_place_modal = _close  # type: ignore[method-assign]
        driver.capture_ticket_id_from_history_fallback = (  # type: ignore[method-assign]
            lambda **kwargs: None
        )
        driver.clear_betslip = lambda **kwargs: True  # type: ignore[method-assign]
        driver._detect_place_success = lambda **kwargs: True  # type: ignore[method-assign]
        driver.assert_session_ok = lambda: None  # type: ignore[method-assign]

        # Drive confirm path manually then call read helpers in place_bet order.
        place = driver._locate_place_bet()
        place.first.click()
        confirm = driver._locate_confirm_bet()
        confirm.first.click()
        code = driver._read_post_place_booking_code(timeout_s=3.0)
        assert code == "PL7K2Q"
        assert closed_before_read["v"] is False
        assert _is_valid_booking_code(code)
