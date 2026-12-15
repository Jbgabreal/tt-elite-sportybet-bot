"""Placed-ticket Telegram message: odds, stake/return, tap-to-copy code."""

from __future__ import annotations

import json

import httpx

from tt_elite_bot.config import Settings
from tt_elite_bot.notifier import (
    TelegramNotifier,
    escape_html,
    format_booking_alert_message,
    format_booking_code_line,
    format_clean_legs_message,
    format_played_odds_line,
    format_scan_ticket_note,
    html_to_plain,
)
from tt_elite_bot.strategy import AccaTicket, CleanLeg
from tests.conftest import make_match


def _acca_ticket(
    *,
    scan_a: float = 1.85,
    scan_b: float = 1.80,
    player_a: str = "Alice",
    player_b: str = "Bob",
) -> AccaTicket:
    return AccaTicket(
        legs=[
            CleanLeg(
                match=make_match(
                    player_a,
                    player_b,
                    player_a,
                    scan_a,
                    mid="m1|a",
                    start="16:05",
                    tournament_id="36377",
                    tournament_name="TT Elite Series",
                )
            ),
            CleanLeg(
                match=make_match(
                    "Cara",
                    "Dan",
                    "Cara",
                    scan_b,
                    mid="m2|a",
                    start="16:30",
                    tournament_id="32129",
                    tournament_name="International TT Cup",
                )
            ),
        ],
        total_odds=round(scan_a * scan_b, 4),
        stake_share=1.0,
        label="acca-1",
        bet_type="acca",
    )


def test_format_played_odds_shows_scanned_when_different() -> None:
    assert format_played_odds_line(played=1.83, scanned=1.85) == (
        "played @1.83 (scanned 1.85)"
    )
    assert format_played_odds_line(played=1.80, scanned=1.80) == "played @1.80"


def test_booking_code_line_is_tap_to_copy_html() -> None:
    assert format_booking_code_line("GE90DP") == "Booking code: <code>GE90DP</code>"
    assert format_booking_code_line("A&B<C>") == (
        "Booking code: <code>A&amp;B&lt;C&gt;</code>"
    )


def test_escape_html_and_plain_fallback() -> None:
    assert escape_html('A & B <C> "q"') == "A &amp; B &lt;C&gt; \"q\""
    html = "<b>ACCA</b>\nBooking code: <code>GE90DP</code>\nA &amp; B"
    plain = html_to_plain(html)
    assert "<" not in plain and ">" not in plain
    assert "GE90DP" in plain
    assert "A & B" in plain


def test_main_message_includes_odds_stake_and_potential_return(
    tmp_settings: Settings,
) -> None:
    ticket = _acca_ticket(scan_a=1.85, scan_b=1.80)
    played_legs = [{"odds": 1.83}, {"odds": 1.80}]
    played_total = 1.83 * 1.80
    stake = 5000.0
    text = format_booking_alert_message(
        booking_code="XY9K2Q",
        stake_ngn=stake,
        ticket=ticket,
        mode="live",
        dry_run=False,
        played_legs=played_legs,
        played_total_odds=played_total,
        settings=tmp_settings,
        include_stake=True,
    )
    assert "Booking code: <code>XY9K2Q</code>" in text
    assert text.splitlines()[2] == "Booking code: <code>XY9K2Q</code>"
    assert "STAKE:" in text
    assert "5,000.00" in text or "5000" in text.replace(",", "")
    assert "POTENTIAL RETURN:" in text
    potential = stake * played_total
    assert f"{potential:,.2f}" in text or f"{potential:.2f}" in text.replace(",", "")
    assert "₦" in text
    assert "played @1.83 (scanned 1.85)" in text
    assert "played @1.80" in text
    assert "Combined odds:" in text
    assert "3.29" in text or f"{played_total:.2f}" in text
    assert "Bet type:" in text and "acca" in text
    assert "Alice vs Bob" in text
    assert "Selection: Alice" in text
    assert "Start:" in text
    assert "TT Elite Series" in text or "International TT Cup" in text


def test_forward_message_omits_stake_return_and_naira(
    tmp_settings: Settings,
) -> None:
    ticket = _acca_ticket(scan_a=1.85, scan_b=1.80)
    text = format_booking_alert_message(
        booking_code="XY9K2Q",
        stake_ngn=5000.0,
        ticket=ticket,
        mode="live",
        dry_run=False,
        played_legs=[{"odds": 1.83}, {"odds": 1.80}],
        played_total_odds=1.83 * 1.80,
        settings=tmp_settings,
        include_stake=False,
    )
    assert "Booking code: <code>XY9K2Q</code>" in text
    assert "STAKE:" not in text
    assert "POTENTIAL RETURN:" not in text
    assert "₦" not in text
    assert "5,000" not in text
    assert "played @1.83 (scanned 1.85)" in text
    assert "Combined odds:" in text
    assert "Bet type:" in text
    assert "Selection: Alice" in text


def test_booking_message_escapes_player_names(
    tmp_settings: Settings,
) -> None:
    ticket = _acca_ticket(player_a="Ann & Co", player_b="Bob <Jr>")
    text = format_booking_alert_message(
        booking_code="GE90DP",
        stake_ngn=1000,
        ticket=ticket,
        mode="live",
        dry_run=False,
        settings=tmp_settings,
        include_stake=True,
    )
    assert "Ann &amp; Co vs Bob &lt;Jr&gt;" in text
    assert "Booking code: <code>GE90DP</code>" in text
    assert "Ann & Co" not in text  # raw ampersand must be escaped


def test_clean_legs_alert_wraps_booking_codes_in_code_tags(
    tmp_settings: Settings,
) -> None:
    legs = [
        CleanLeg(
            match=make_match(
                "A & B", "C <D>", "A & B", 1.7, mid="m1|a", start="16:05"
            )
        )
    ]
    text = format_clean_legs_message(
        legs,
        status="QUALIFY",
        reason="booked A & B",
        booking_codes=["GE90DP", "XY9K2Q"],
        settings=tmp_settings,
    )
    assert "<code>GE90DP</code>" in text
    assert "<code>XY9K2Q</code>" in text
    assert "A &amp; B" in text
    assert "C &lt;D&gt;" in text
    note = format_scan_ticket_note(
        status="QUALIFY", booking_codes=["GE90DP"]
    )
    assert note == "Ticket this scan: booked/placed — <code>GE90DP</code>"
    note_reason = format_scan_ticket_note(
        status="PASS", reason="no legs A & B <x>"
    )
    assert note_reason == "PASS — no legs A &amp; B &lt;x&gt;"


def test_alert_booking_main_has_naira_forward_does_not(
    tmp_settings: Settings,
) -> None:
    by_chat: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        by_chat[str(payload["chat_id"])] = payload["text"]
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.telegram_forward_chat_ids = ["-5527750734"]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    ticket = _acca_ticket(scan_a=1.85, scan_b=1.80)
    assert notifier.alert_booking(
        booking_code="AB12CD",
        stake_ngn=2500,
        ticket=ticket,
        mode="live",
        dry_run=False,
        played_legs=[{"odds": 1.83}, {"odds": 1.79}],
        played_total_odds=1.83 * 1.79,
    )
    main = by_chat["123"]
    fwd = by_chat["-5527750734"]
    assert "Booking code: <code>AB12CD</code>" in main
    assert "Booking code: <code>AB12CD</code>" in fwd
    assert "STAKE:" in main and "POTENTIAL RETURN:" in main and "₦" in main
    assert "STAKE:" not in fwd and "POTENTIAL RETURN:" not in fwd and "₦" not in fwd
    assert "played @1.83 (scanned 1.85)" in main
    assert "played @1.83 (scanned 1.85)" in fwd
    assert "TOKEN" not in json.dumps(by_chat)
    notifier.close()


def test_send_to_chat_falls_back_to_plain_when_html_fails(
    tmp_settings: Settings,
) -> None:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        calls.append(payload)
        if payload.get("parse_mode") == "HTML":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "description": "Bad Request: can't parse entities",
                },
            )
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    html = "Booking code: <code>GE90DP</code>\nAnn &amp; Co"
    assert notifier.send_to_chat("123", html) is True
    assert len(calls) == 2
    assert calls[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in calls[1]
    assert calls[1]["text"] == "Booking code: GE90DP\nAnn & Co"
    notifier.close()
