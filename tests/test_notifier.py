"""Telegram notifier formatting — booking code + stake at top."""

from __future__ import annotations

import httpx

from tt_elite_bot.config import Settings
from tt_elite_bot.notifier import TelegramNotifier
from tt_elite_bot.strategy import AccaTicket, CleanLeg, StrategyResult
from tests.conftest import make_match


def test_booking_alert_puts_code_and_stake_first(tmp_settings: Settings) -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = httpx.Response(200).json if False else None
        import json

        captured["payload"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)

    ticket = AccaTicket(
        legs=[
            CleanLeg(match=make_match("A", "B", "A", 1.7, mid="m1")),
            CleanLeg(match=make_match("C", "D", "C", 1.8, mid="m2")),
            CleanLeg(match=make_match("E", "F", "E", 1.6, mid="m3")),
        ],
        total_odds=4.896,
        stake_share=0.5,
        label="acca-1-of-2",
    )
    assert notifier.alert_booking(
        booking_code="XY9K2Q",
        stake_ngn=5000,
        ticket=ticket,
        mode="dry_run",
        dry_run=True,
    )
    text = captured["payload"]["text"]
    lines = text.splitlines()
    # Header may be ACCA/SINGLE (or TEST SINGLE); booking code + stake follow.
    assert any(
        "Booking code: <code>XY9K2Q</code>" in line for line in lines[:4]
    )
    assert captured["payload"].get("parse_mode") == "HTML"
    assert "STAKE:" in text
    assert any(
        "5,000.00" in line or "5000" in line.replace(",", "")
        for line in lines[:8]
    )
    assert "POTENTIAL RETURN:" in text
    assert "Bet type:" in text or "ACCA" in text
    assert "played @" in text
    notifier.close()


def test_silent_on_pass_by_default(tmp_settings: Settings) -> None:
    called = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["n"] += 1
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.silent_on_pass = True
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    result = StrategyResult(status="PASS", reason="no legs")
    assert notifier.maybe_alert_pass(result) is False
    assert called["n"] == 0
    notifier.close()
