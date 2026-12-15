"""Forward successful live placements to extra Telegram chat ids."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tt_elite_bot.config import load_settings, parse_telegram_forward_chat_ids
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.notifier import TelegramNotifier
from tt_elite_bot.strategy import AccaTicket, CleanLeg, StrategyResult
from tt_elite_bot.telegram_commands import OFFSET_META_KEY, TelegramCommandPoller
from tt_elite_bot.web.schemas import DashboardSettingsUpdate
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match
from tests.test_telegram_commands import FakeService, _poller, _settings


def _ticket() -> AccaTicket:
    return AccaTicket(
        legs=[
            CleanLeg(
                match=make_match(
                    "A", "B", "A", 1.70, mid="m1|a", start="16:05"
                )
            ),
            CleanLeg(
                match=make_match(
                    "C", "D", "C", 1.80, mid="m2|a", start="16:30"
                )
            ),
        ],
        total_odds=3.06,
        stake_share=1.0,
        label="acca-1",
        bet_type="acca",
    )


def test_parse_forward_chat_ids_keeps_negatives() -> None:
    assert parse_telegram_forward_chat_ids(None) == []
    assert parse_telegram_forward_chat_ids("") == []
    assert parse_telegram_forward_chat_ids("-5527750734, 999") == [
        "-5527750734",
        "999",
    ]
    assert parse_telegram_forward_chat_ids(["-1", "-1", "2"]) == ["-1", "2"]


def test_empty_forward_setting_does_nothing(tmp_settings) -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.telegram_forward_chat_ids = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    assert notifier.alert_booking(
        booking_code="AB12CD",
        stake_ngn=1000,
        ticket=_ticket(),
        mode="live",
        dry_run=False,
    )
    assert len(captured) == 1
    assert captured[0]["chat_id"] == "123"
    notifier.close()


def test_live_placement_forwards_to_extra_chats(tmp_settings) -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.telegram_forward_chat_ids = ["-5527750734", "777"]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    assert notifier.alert_booking(
        booking_code="XY9K2Q",
        stake_ngn=5000,
        ticket=_ticket(),
        mode="live",
        dry_run=False,
    )
    chat_ids = [p["chat_id"] for p in captured]
    assert chat_ids == ["123", "-5527750734", "777"]
    main = captured[0]["text"]
    fwd = captured[1]["text"]
    assert "Booking code: <code>XY9K2Q</code>" in main
    assert "Booking code: <code>XY9K2Q</code>" in fwd
    assert "STAKE:" in main and "₦" in main
    assert "STAKE:" not in fwd and "₦" not in fwd
    assert "Start:" in main and "Start:" in fwd
    assert captured[0].get("parse_mode") == "HTML"
    assert "TOKEN" not in json.dumps(captured)
    notifier.close()


def test_dry_run_and_clean_leg_alerts_skip_forward(tmp_settings, tmp_path) -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.telegram_forward_chat_ids = ["-5527750734"]
    tmp_settings.telegram_clean_leg_alerts = True
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)

    assert notifier.alert_booking(
        booking_code="DRY111",
        stake_ngn=1000,
        ticket=_ticket(),
        mode="dry_run",
        dry_run=True,
    )
    assert [p["chat_id"] for p in captured] == ["123"]

    captured.clear()
    ledger = Ledger(tmp_path / "fwd.db")
    result = StrategyResult(
        status="PASS",
        reason="no ticket",
        clean_legs=[CleanLeg(match=make_match("A", "B", "A", 1.70, mid="c1"))],
    )
    notifier.alert_clean_legs(result, ledger, status="PASS", reason="no ticket")
    assert all(p["chat_id"] == "123" for p in captured)
    assert not any(p["chat_id"] == "-5527750734" for p in captured)

    captured.clear()
    tmp_settings.silent_on_pass = False
    notifier.maybe_alert_pass(StrategyResult(status="PASS", reason="none"))
    assert [p["chat_id"] for p in captured] == ["123"]
    notifier.close()


def test_forward_send_failure_is_isolated(tmp_settings) -> None:
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        chat_id = str(payload["chat_id"])
        captured.append(chat_id)
        if chat_id == "-5527750734":
            return httpx.Response(500, json={"ok": False})
        return httpx.Response(200, json={"ok": True})

    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.telegram_forward_chat_ids = ["-5527750734", "777"]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    assert notifier.alert_booking(
        booking_code="OKCODE",
        stake_ngn=800,
        ticket=_ticket(),
        mode="live",
        dry_run=False,
    )
    # Failing forward chat retries once as plain text after HTML failure.
    assert captured == ["123", "-5527750734", "-5527750734", "777"]
    notifier.close()


def test_commands_from_forward_chat_ignored(
    tmp_settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    settings.telegram_forward_chat_ids = ["-5527750734"]
    service = FakeService(settings)
    captured: list[dict] = []
    poller = _poller(service, ledger, captured=captured)
    poller.handle_update(
        {
            "update_id": 50,
            "message": {
                "chat": {"id": -5527750734},
                "text": "/scan",
            },
        }
    )
    assert service.start_scan_calls == 0
    assert captured == []
    assert poller.get_offset() == 51
    poller.stop()


def test_dashboard_forward_ids_override_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_FORWARD_CHAT_IDS", "-111")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "d.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "a"))
    settings = load_settings(
        sqlite_path=tmp_path / "d.db",
        user_data_dir=tmp_path / "p",
        artifacts_dir=tmp_path / "a",
        telegram_bot_token="TOKEN",
        telegram_chat_id="123",
        telegram_forward_chat_ids=["-111"],
    )
    assert settings.telegram_forward_chat_ids == ["-111"]
    service = DashboardService(settings)
    # Before dashboard save: env/base applies.
    assert service.effective_settings().telegram_forward_chat_ids == ["-111"]
    service.update_settings(
        DashboardSettingsUpdate(telegram_forward_chat_ids="-5527750734,888")
    )
    assert service.effective_settings().telegram_forward_chat_ids == [
        "-5527750734",
        "888",
    ]
    # Empty dashboard value clears forwarding (overrides env).
    service.update_settings(DashboardSettingsUpdate(telegram_forward_chat_ids=""))
    assert service.effective_settings().telegram_forward_chat_ids == []
