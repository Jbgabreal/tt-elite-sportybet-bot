"""Telegram remote commands: security, offset, rate limit, Scan Now path."""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx
import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.telegram_commands import (
    OFFSET_META_KEY,
    TelegramCommandPoller,
    format_scan_result_summary,
    format_status_reply,
    parse_command,
)
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import (
    AccaOut,
    DashboardSettingsOut,
    LegOut,
    ScanResultOut,
    ScanStatusOut,
    SessionStatusOut,
    StatusOut,
    StrategySettingsOut,
    TelegramStatusOut,
    KillSwitchOut,
)
from tt_elite_bot.web.service import DashboardService


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeService:
    """Minimal DashboardService stand-in for command tests."""

    def __init__(
        self,
        settings: Settings,
        *,
        scan_status: Optional[ScanStatusOut] = None,
        scan_result: Optional[ScanResultOut] = None,
        status: Optional[StatusOut] = None,
    ) -> None:
        self.settings = settings
        self.scan_status = scan_status or ScanStatusOut(
            running=False, phase="idle", message="Ready"
        )
        self.scan_result = scan_result or ScanResultOut(
            status="IDLE", reason="No scan yet"
        )
        self.status = status or StatusOut(
            session=SessionStatusOut(
                status="Signed In", balance_ngn=12_500.0, open_bets=2
            ),
            kill_switch=KillSwitchOut(
                active=False, streak=0, max_streak=5, enforced=False
            ),
            telegram=TelegramStatusOut(configured=True),
            settings=DashboardSettingsOut(
                auto_scan_enabled=True,
                execution_mode="dry_run",
                live_confirmed=False,
                strategy=StrategySettingsOut(),
            ),
            scan=self.scan_status,
            balance_ngn=12_500.0,
        )
        self.start_scan_calls = 0
        self._start_scan_impl: Optional[Any] = None

    def effective_settings(self) -> Settings:
        return self.settings

    def get_scan_status(self) -> ScanStatusOut:
        return self.scan_status

    def get_scan_result(self) -> ScanResultOut:
        return self.scan_result

    def get_status(self) -> StatusOut:
        return self.status

    def start_scan(self, *, background: bool = True) -> ScanStatusOut:
        self.start_scan_calls += 1
        if self._start_scan_impl is not None:
            return self._start_scan_impl(background=background)
        self.scan_status = ScanStatusOut(
            running=True,
            phase="starting",
            message="Scan started",
            started_at="2026-12-14T04:00:00+00:00",
        )
        return self.scan_status


def _settings(tmp_settings: Settings) -> Settings:
    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "999001"
    tmp_settings.telegram_commands_enabled = True
    tmp_settings.telegram_clean_leg_alerts = True
    return tmp_settings


def _poller(
    service: FakeService,
    ledger: Ledger,
    *,
    clock: Optional[FakeClock] = None,
    captured: Optional[list[dict]] = None,
    cooldown: float = 60.0,
) -> TelegramCommandPoller:
    out = captured if captured is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendMessage"):
            out.append(json.loads(request.content.decode()))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True, "result": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return TelegramCommandPoller(
        service,
        ledger,
        client=client,
        poll_timeout=1.0,
        scan_cooldown_seconds=cooldown,
        wait_poll_seconds=0.01,
        scan_wait_timeout=2.0,
        clock=clock or FakeClock(),
        sleeper=lambda _s: None,
    )


def test_parse_command_strips_bot_suffix() -> None:
    assert parse_command("/scan") == "scan"
    assert parse_command("/scan@KlembetBot") == "scan"
    assert parse_command("/status extra") == "status"
    assert parse_command("hello") is None


def test_chat_id_filtering_ignores_others(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(settings)
    captured: list[dict] = []
    poller = _poller(service, ledger, captured=captured)

    poller.handle_update(
        {
            "update_id": 10,
            "message": {
                "chat": {"id": 111},
                "text": "/scan",
            },
        }
    )
    assert service.start_scan_calls == 0
    assert captured == []
    assert poller.get_offset() == 11  # still advanced
    poller.stop()


def test_offset_persistence_across_instances(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(settings)
    poller = _poller(service, ledger)
    poller.handle_update(
        {
            "update_id": 42,
            "message": {"chat": {"id": 999001}, "text": "/help"},
        }
    )
    assert ledger.get_meta(OFFSET_META_KEY) == "43"
    poller.stop()

    poller2 = _poller(service, ledger)
    assert poller2.get_offset() == 43
    poller2.stop()


def test_already_running_guard(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(
        settings,
        scan_status=ScanStatusOut(
            running=True, phase="strategy", message="Evaluating…"
        ),
    )
    poller = _poller(service, ledger)
    reply = poller.handle_command("scan", chat_id="999001")
    assert reply == "Scan already running"
    assert service.start_scan_calls == 0
    poller.stop()


def test_already_running_from_start_scan_message(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(settings)

    def counting_start(*, background: bool = True) -> ScanStatusOut:
        service.start_scan_calls += 1
        return ScanStatusOut(
            running=False,
            phase="idle",
            message="Scan already in progress",
        )

    service.start_scan = counting_start  # type: ignore[method-assign]
    poller = _poller(service, ledger)
    reply = poller.handle_command("scan", chat_id="999001")
    assert reply == "Scan already running"
    assert service.start_scan_calls == 1
    poller.stop()


def test_rate_limit_one_scan_per_60s(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(settings)
    clock = FakeClock(0.0)
    poller = _poller(service, ledger, clock=clock, cooldown=60.0)

    assert poller.handle_command("scan", chat_id="999001") == "Scan started"
    assert service.start_scan_calls == 1

    # Finish the first scan so the next /scan hits the rate limit (not already-running).
    service.scan_status = ScanStatusOut(
        running=False, phase="done", message="PASS", finished_at="t0"
    )
    clock.advance(30.0)
    reply = poller.handle_command("scan", chat_id="999001")
    assert "rate-limited" in reply.lower()
    assert service.start_scan_calls == 1

    clock.advance(31.0)
    assert poller.handle_command("scan", chat_id="999001") == "Scan started"
    assert service.start_scan_calls == 2
    poller.stop()


def test_scan_calls_same_start_scan_as_api(
    tmp_settings: Settings, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    /scan must invoke DashboardService.start_scan — the same method as
    POST /api/scan (Scan Now).
    """
    settings = _settings(tmp_settings)
    service = DashboardService(settings)
    calls: list[dict] = []

    def tracking_start_scan(*, background: bool = True) -> ScanStatusOut:
        calls.append({"background": background})
        return ScanStatusOut(
            running=True, phase="starting", message="Scan started"
        )

    monkeypatch.setattr(service, "start_scan", tracking_start_scan)
    # Avoid starting the real telegram poller thread against the network.
    monkeypatch.setattr(service, "_ensure_telegram_commands", lambda: None)
    monkeypatch.setattr(service, "start_background_tasks", lambda: None)

    # API path
    app = create_app(settings, service=service)
    from tests.conftest import authed_client

    client = authed_client(app)
    res = client.post("/api/scan")
    assert res.status_code == 200
    assert calls == [{"background": True}]

    # Telegram /scan path
    poller = _poller(service, ledger)  # type: ignore[arg-type]
    reply = poller.handle_command("scan", chat_id="999001")
    assert reply == "Scan started"
    assert calls == [{"background": True}, {"background": True}]
    poller.stop()
    client.close()


def test_help_and_status_replies(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(settings)
    poller = _poller(service, ledger)
    help_txt = poller.handle_command("help", chat_id="999001")
    assert "/scan" in help_txt
    assert "/status" in help_txt
    status_txt = poller.handle_command("status", chat_id="999001")
    assert "Balance:" in status_txt
    assert "dry-run" in status_txt.lower()
    assert "Auto-Scan: ON" in status_txt
    assert "Live Auto-Place: OFF" in status_txt
    assert "Open bets: 2" in status_txt
    poller.stop()


def test_authorized_scan_update_sends_started(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    service = FakeService(settings)
    captured: list[dict] = []
    poller = _poller(service, ledger, captured=captured)
    poller.handle_update(
        {
            "update_id": 7,
            "message": {"chat": {"id": "999001"}, "text": "/scan"},
        }
    )
    assert service.start_scan_calls == 1
    assert any("Scan started" in p.get("text", "") for p in captured)
    assert poller.get_offset() == 8
    poller.stop()


def test_format_scan_result_summary_pass_and_ticket() -> None:
    pass_result = ScanResultOut(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[
            LegOut(
                match_id="m1",
                player_a="A",
                player_b="B",
                selection="A",
                odds=1.7,
            )
        ],
    )
    text = format_scan_result_summary(pass_result)
    assert "PASS" in text
    assert "A v B" in text
    assert "Fewer than 2 clean legs" in text

    qualify = ScanResultOut(
        status="QUALIFY",
        reason="1 acca",
        clean_legs=[
            LegOut(
                match_id="m1",
                player_a="A",
                player_b="B",
                selection="A",
                odds=1.7,
            ),
            LegOut(
                match_id="m2",
                player_a="C",
                player_b="D",
                selection="C",
                odds=1.8,
            ),
        ],
        accas=[
            AccaOut(
                id="1",
                label="acca-1",
                booking_code="ABC123",
                total_odds=3.06,
                stake_ngn=5000,
                stake_share=1.0,
                legs=[],
            )
        ],
        booking_codes=["ABC123"],
    )
    qtext = format_scan_result_summary(qualify)
    assert "ABC123" in qtext
    assert "5,000.00" in qtext or "5000" in qtext.replace(",", "")


def test_format_status_live_auto_place() -> None:
    status = StatusOut(
        session=SessionStatusOut(
            status="Signed In", balance_ngn=1000.0, open_bets=0
        ),
        kill_switch=KillSwitchOut(
            active=False, streak=0, max_streak=5, enforced=True
        ),
        telegram=TelegramStatusOut(configured=True),
        settings=DashboardSettingsOut(
            auto_scan_enabled=False,
            execution_mode="live",
            live_confirmed=True,
            strategy=StrategySettingsOut(),
        ),
        scan=ScanStatusOut(
            running=False,
            phase="done",
            last_status="PASS",
            finished_at="2026-12-14T04:00:00+00:00",
            pass_reason="no legs",
        ),
        balance_ngn=1000.0,
    )
    text = format_status_reply(status)
    assert "Mode: live" in text
    assert "Auto-Scan: OFF" in text
    assert "Live Auto-Place: ON" in text
    assert "PASS" in text


def test_commands_disabled_skips_dispatch(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = _settings(tmp_settings)
    settings.telegram_commands_enabled = False
    service = FakeService(settings)
    captured: list[dict] = []
    poller = _poller(service, ledger, captured=captured)
    poller.handle_update(
        {
            "update_id": 3,
            "message": {"chat": {"id": 999001}, "text": "/scan"},
        }
    )
    assert service.start_scan_calls == 0
    assert captured == []
    assert poller.get_offset() == 4
    poller.stop()


def test_default_telegram_commands_enabled(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TELEGRAM_COMMANDS_ENABLED", raising=False)
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "a"))
    from tt_elite_bot.config import load_settings

    assert load_settings().telegram_commands_enabled is True
