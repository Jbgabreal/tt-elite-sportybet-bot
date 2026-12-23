"""FastAPI dashboard routes, settings safety, and secret leakage guards."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import authed_client

from tt_elite_bot.config import load_settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import AccaTicket, CleanLeg, MatchCandidate, evaluate_window
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import LIVE_CONFIRM_PHRASE
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match

DASHBOARD_JS = (
    Path(__file__).resolve().parents[1]
    / "tt_elite_bot"
    / "web"
    / "static"
    / "dashboard.js"
)


@pytest.fixture
def web_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "dash.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MODE", "dry_run")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "SECRET-TOKEN-DO-NOT-LEAK-123")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999001")
    monkeypatch.delenv("STAKE_PCT", raising=False)
    settings = load_settings(
        sqlite_path=tmp_path / "dash.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        telegram_bot_token="SECRET-TOKEN-DO-NOT-LEAK-123",
        telegram_chat_id="999001",
        mode="dry_run",
        site_timezone="America/Toronto",
        stake_pct=0.025,
    )
    service = DashboardService(settings)
    app = create_app(settings, service=service)
    client = authed_client(app)
    return client, service, settings


def test_index_serves_dashboard(web_env) -> None:
    client, _, _ = web_env
    res = client.get("/")
    assert res.status_code == 200
    assert "TT Elite" in res.text
    assert "Open SportyBet Login" in res.text
    assert "Scan Now" in res.text
    # Static assets must be cache-busted so Bukola never loads a stale dashboard.js.
    assert re.search(r'/static/dashboard\.css\?v=[^"\']+', res.text)
    assert re.search(r'/static/dashboard\.js\?v=[^"\']+', res.text)


def test_status_never_leaks_telegram_token(web_env) -> None:
    client, _, settings = web_env
    res = client.get("/api/status")
    assert res.status_code == 200
    body = res.text
    assert settings.telegram_bot_token not in body
    assert "SECRET-TOKEN" not in body
    data = res.json()
    assert data["telegram"]["configured"] is True
    assert "token" not in data["telegram"]
    assert data["settings"]["execution_mode"] == "dry_run"
    assert data["settings"]["live_confirmed"] is False


def test_dry_run_is_default_and_live_requires_dual_confirm(web_env) -> None:
    client, service, _ = web_env
    settings = client.get("/api/settings").json()
    assert settings["execution_mode"] == "dry_run"

    # Missing checkbox + phrase
    bad = client.put(
        "/api/settings",
        json={"execution_mode": "live", "live_confirm_phrase": "nope", "live_confirm_checkbox": False},
    )
    assert bad.status_code == 400
    assert client.get("/api/settings").json()["execution_mode"] == "dry_run"

    # Phrase only
    bad2 = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            "live_confirm_checkbox": False,
        },
    )
    assert bad2.status_code == 400

    ok = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            "live_confirm_checkbox": True,
        },
    )
    assert ok.status_code == 200
    assert ok.json()["execution_mode"] == "live"
    assert ok.json()["live_confirmed"] is True

    # Persisted in SQLite
    raw = service.ledger.get_dashboard_setting("execution_mode")
    assert raw == "live"

    # Switch back without confirmation
    back = client.put("/api/settings", json={"execution_mode": "dry_run"})
    assert back.status_code == 200
    assert back.json()["execution_mode"] == "dry_run"
    assert back.json()["live_confirmed"] is False


def test_live_settings_save_without_reconfirm_updates_delta_base(web_env) -> None:
    """Already-live Save Settings must not demand the phrase again (dashboard.js)."""
    from tt_elite_bot.delta_recovery import META_BASE_TARGET

    client, service, _ = web_env
    live = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            "live_confirm_checkbox": True,
            "strategy_profile": "delta",
        },
    )
    assert live.status_code == 200
    assert live.json()["execution_mode"] == "live"
    assert live.json()["live_confirmed"] is True

    service._balance_ngn = 50_000.0

    # Mimic dashboard.js: resubmits execution_mode=live with empty confirm fields.
    saved = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "strategy_profile": "delta",
            "delta_base_target_ngn": 2000.0,
            "auto_scan_enabled": False,
            "place_accas": True,
        },
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["execution_mode"] == "live"
    assert body["live_confirmed"] is True
    assert body["strategy_profile"] == "delta"
    assert body["delta_recovery"]["base_target_ngn"] == 2000.0
    assert float(service.ledger.get_meta(META_BASE_TARGET)) == 2000.0

    status = client.get("/api/status").json()
    # Delta preview at min_acca_odds=2.0 → next stake equals base increment.
    assert status["next_stake_ngn"] == 2000.0
    assert status["session"]["next_stake_ngn"] == 2000.0

    activity = client.get("/api/activity").json()["items"]
    live_logs = [
        i
        for i in activity
        if "LIVE AUTO-PLACE" in (i.get("message") or "")
    ]
    # Only the initial dry_run → live transition should log; stay-in-live must not.
    assert len(live_logs) == 1


def test_rejected_live_switch_does_not_partially_mutate_settings(web_env) -> None:
    """Failed dry_run→live must not leave strategy_profile / delta base half-written."""
    from tt_elite_bot.delta_recovery import META_BASE_TARGET, DeltaRecoveryStore

    client, service, _ = web_env
    service.ledger.set_dashboard_setting("strategy_profile", "alpha")
    DeltaRecoveryStore(service.ledger).set_base_target(2500.0)
    assert service.ledger.get_dashboard_setting("strategy_profile") == "alpha"
    assert float(service.ledger.get_meta(META_BASE_TARGET)) == 2500.0

    bad = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": "",
            "live_confirm_checkbox": False,
            "strategy_profile": "delta",
            "delta_base_target_ngn": 2000.0,
            "customer_login_headed": False,
        },
    )
    assert bad.status_code == 400
    detail = bad.json().get("detail", "")
    assert "ENABLE LIVE AUTO-PLACE" in detail or "Live Auto-Place" in detail

    assert service.ledger.get_dashboard_setting("strategy_profile") == "alpha"
    assert float(service.ledger.get_meta(META_BASE_TARGET)) == 2500.0
    assert service.ledger.get_dashboard_setting("execution_mode", "dry_run") == "dry_run"
    # customer_login_headed must also remain untouched (was mutated before the raise).
    headed = service.ledger.get_dashboard_setting("customer_login_headed")
    assert headed in (None, "1")  # default headed; never flipped to headless


def test_settings_persistence_strategy_knobs(web_env) -> None:
    client, service, _ = web_env
    res = client.put(
        "/api/settings",
        json={
            "auto_scan_enabled": True,
            "auto_scan_interval_minutes": 45,
            "telegram_clean_leg_alerts": False,
            "strategy": {
                "stake_pct": 0.12,
                "banned_short_odds": 1.35,
                "min_leg_odds": 1.45,
                "max_leg_odds": 1.99,
                "excluded_odds_min": 0.0,
                "excluded_odds_max": -1.0,
                "max_negative_drift": 0.08,
                "same_day_net_veto_max": -2,
                "min_acca_odds": 2.0,
                "preferred_acca_odds": 4.0,
                "prefer_two_folds": True,
                "place_clean_singles": True,
                "max_acca_legs": 3,
                "h2h_min_meetings": 5,
                "h2h_strong_win_rate": 0.65,
                "all_time_h2h_min_meetings": 25,
                "min_all_time_h2h_win_rate": 0.53,
                "max_recent_decider_win_share": 0.4,
                "min_recent_h2h_set_win_rate": 0.6,
                "max_stale_h2h_days": 18,
                "chase_same_day_streaks": False,
                "max_consecutive_losses": 5,
            },
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["auto_scan_enabled"] is True
    assert data["auto_scan_interval_minutes"] == 45
    assert data["telegram_clean_leg_alerts"] is False
    assert data["strategy"]["stake_pct"] == 0.12
    assert data["strategy"]["min_acca_odds"] == 2.0
    assert data["strategy"]["place_clean_singles"] is True
    assert data["strategy"]["h2h_min_meetings"] == 5
    assert data["strategy"]["all_time_h2h_min_meetings"] == 25
    assert data["strategy"]["min_all_time_h2h_win_rate"] == 0.53
    assert data["strategy"]["max_stale_h2h_days"] == 18
    assert service.ledger.get_dashboard_setting("auto_scan_enabled") == "1"
    assert service.ledger.get_dashboard_setting("telegram_clean_leg_alerts") == "0"
    assert service.effective_settings().telegram_clean_leg_alerts is False


def test_kill_switch_blocks_placement_in_live_only(web_env) -> None:
    client, service, settings = web_env
    service.ledger.activate_kill_switch("5 consecutive losses")
    service.ledger.set_consecutive_losses(5)

    ticket = AccaTicket(
        legs=[
            CleanLeg(
                match=MatchCandidate("m1", "A", "B", "A", 1.80, "12:00"),
                reason="ok",
            ),
            CleanLeg(
                match=MatchCandidate("m2", "C", "D", "C", 1.85, "12:30"),
                reason="ok",
            ),
        ],
        total_odds=3.33,
        stake_share=1.0,
        label="acca-1",
    )
    service._balance_ngn = 20_000.0

    # Dry-run: streak warning visible, but 5R halt is not enforced.
    status = client.get("/api/status").json()
    assert status["kill_switch"]["active"] is True
    assert status["kill_switch"]["streak"] == 5
    assert status["kill_switch"]["enforced"] is False
    assert "live" in status["kill_switch"]["note"].lower()

    # Enable live dual-confirm; 5R policy is enforced in live, and the active
    # trip must block real placement (before browser).
    live = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            "live_confirm_checkbox": True,
        },
    )
    assert live.status_code == 200
    status_live = client.get("/api/status").json()
    assert status_live["kill_switch"]["enforced"] is True
    assert status_live["kill_switch"]["active"] is True

    service.set_pending_ticket_for_tests("acca-live", ticket, 1000.0)
    blocked = client.post(
        "/api/accas/acca-live/place",
        json={"confirmed": True},
    )
    assert blocked.status_code == 200
    body = blocked.json()
    assert body["ok"] is False
    assert body["blocked_by_kill_switch"] is True

    reset = client.post("/api/kill-switch/reset")
    assert reset.status_code == 200
    assert not service.ledger.is_kill_switch_active()
    assert service.ledger.get_consecutive_losses() == 0


def test_place_requires_confirmation(web_env) -> None:
    client, service, _ = web_env
    ticket = AccaTicket(
        legs=[
            CleanLeg(match=MatchCandidate("m1", "A", "B", "A", 1.80), reason="ok"),
            CleanLeg(match=MatchCandidate("m2", "C", "D", "C", 1.90), reason="ok"),
        ],
        total_odds=3.42,
        stake_share=1.0,
        label="acca-1",
    )
    service.set_pending_ticket_for_tests("x", ticket, 500.0)
    res = client.post("/api/accas/x/place", json={"confirmed": False})
    assert res.status_code == 200
    assert res.json()["ok"] is False
    assert "Confirmation required" in res.json()["message"]


def test_history_and_activity_endpoints(web_env) -> None:
    client, service, _ = web_env
    service.ledger.record_open_ticket(
        "t1",
        booking_code="ABC123",
        total_odds=3.5,
        stake_ngn=1000,
        legs=[{"match_id": "m1", "selection": "A", "odds": 1.8}],
    )
    service.ledger.log_activity("hello dashboard", category="test")
    hist = client.get("/api/history").json()
    assert hist["tickets"][0]["booking_code"] == "ABC123"
    assert "pnl" in hist
    act = client.get("/api/activity").json()
    assert any("hello dashboard" in i["message"] for i in act["items"])


def test_telegram_test_does_not_echo_token(web_env, monkeypatch) -> None:
    client, _, settings = web_env

    class FakeNotifier:
        def __init__(self, *a, **k):
            self.configured = True

        def send(self, text, *, silent=False):
            assert settings.telegram_bot_token not in text
            return True

        def close(self):
            return None

    monkeypatch.setattr("tt_elite_bot.web.service.TelegramNotifier", FakeNotifier)
    res = client.post("/api/telegram/test")
    assert res.status_code == 200
    assert settings.telegram_bot_token not in res.text
    assert res.json()["ok"] is True


def test_cli_web_flags_present() -> None:
    from tt_elite_bot.cli import build_parser

    flags = {a.option_strings[0] for a in build_parser()._actions if a.option_strings}
    for needed in {"--web", "--host", "--port", "--no-browser"}:
        assert needed in flags


def test_scan_result_injection_roundtrip(web_env) -> None:
    _, service, settings = web_env
    cands = [
        make_match("A1", "B1", "A1", 1.80, mid="m1"),
        make_match("A2", "B2", "A2", 1.90, mid="m2"),
    ]
    result = evaluate_window(cands, settings)
    assert result.status == "QUALIFY"
    out = service.inject_scan_result_for_tests(result, balance_ngn=10_000)
    assert out.accas
    # Singles-first (#33): first ticket is a single; stake is full stake_pct
    # floored to ₦100 (#32). With fixture stake_pct=0.025 → 250 → 200.
    assert out.accas[0].bet_type == "single"
    assert out.accas[0].stake_ngn == 200.0
    assert any(a.bet_type == "acca" for a in out.accas) or len(out.accas) >= 1
    assert out.clean_legs
    assert len(out.clean_legs) >= 2
    assert {leg.selection for leg in out.clean_legs} >= {"A1", "A2"}


def test_status_exposes_scan_finished_at_after_result(web_env) -> None:
    """Dashboard poll uses scan.finished_at to refresh lists without hammering result APIs."""
    client, service, settings = web_env
    before = client.get("/api/status").json()
    assert "finished_at" in before["scan"]
    assert before["scan"]["finished_at"] is None

    cands = [
        make_match("A1", "B1", "A1", 1.80, mid="m1"),
        make_match("A2", "B2", "A2", 1.90, mid="m2"),
    ]
    result = evaluate_window(cands, settings)
    service.inject_scan_result_for_tests(result, balance_ngn=10_000)

    after = client.get("/api/status").json()
    assert after["scan"]["running"] is False
    assert after["scan"]["finished_at"]
    assert after["scan"]["last_status"] == result.status
    # Result endpoint still serves the injected payload for the follow-up refresh.
    scan_result = client.get("/api/scan/result").json()
    assert scan_result["status"] == result.status
    assert scan_result["clean_legs"]


def test_status_finished_at_changes_across_scans(web_env) -> None:
    import time

    client, service, settings = web_env
    cands = [
        make_match("A1", "B1", "A1", 1.80, mid="m1"),
        make_match("A2", "B2", "A2", 1.90, mid="m2"),
    ]
    result = evaluate_window(cands, settings)
    service.inject_scan_result_for_tests(result, balance_ngn=10_000)
    first = client.get("/api/status").json()["scan"]["finished_at"]
    assert first
    time.sleep(0.002)
    service.inject_scan_result_for_tests(result, balance_ngn=11_000)
    second = client.get("/api/status").json()["scan"]["finished_at"]
    assert second
    assert second != first


def test_dashboard_js_refreshes_on_finished_at_not_every_status_tick() -> None:
    """Static contract: background poll refreshes data only when scan.finished_at changes."""
    text = DASHBOARD_JS.read_text(encoding="utf-8")
    assert "lastScanFinishedAt" in text
    assert "noteScanStateFromStatus" in text
    assert "refreshDataAfterScan" in text
    assert "settingsDirty" in text
    assert "deferredScanRefresh" in text
    assert "wireSettingsDirtyTracking" in text
    # statusTimer must detect completion and sync chrome without applying settings.
    assert "statusTimer = setInterval" in text
    assert "noteScanStateFromStatus(status)" in text
    assert "renderStatus(status, { syncSettings: false })" in text
    assert "needsDataRefresh" in text
    # refreshDataAfterScan pulls history + scan result only on change.
    assert re.search(
        r"async function refreshDataAfterScan\(\)\s*\{.*?api\(\"/api/history\"\)",
        text,
        re.DOTALL,
    )
    assert "finishedAt !== lastScanFinishedAt" in text
    # Guard: unsaved settings edits and open Place Bet modal must be respected.
    assert "if (settingsDirty) return;" in text
    assert "isPlaceModalOpen()" in text
    assert "syncSettings: !settingsDirty" in text
    # Old bug: status poll must not call renderStatus(status) alone (which applied settings).
    assert not re.search(
        r"api\(\"/api/status\"\)\.then\(renderStatus\)",
        text,
    )


def test_dashboard_js_renders_clean_outside_sweet_spot_badge() -> None:
    """Rejected cards show Clean (outside sweet spot) badge + forensic H2H/form hint."""
    text = DASHBOARD_JS.read_text(encoding="utf-8")
    assert "function cleanOutsideSweetSpotBadge" in text
    assert "function rejectedForensicHint" in text
    assert "Clean (outside sweet spot)" in text
    assert "clean_outside_sweet_spot" in text
    assert "rejectedForensicHint(r)" in text
    assert "cleanOutsideSweetSpotBadge(r)" in text
    # renderRejected must still show the odds-band reason as the primary hint.
    assert re.search(
        r"function renderRejected\(items\).*?r\.reason",
        text,
        re.DOTALL,
    )


def test_dashboard_js_toggles_delta_box_and_stake_pct_on_profile_change() -> None:
    """Picking Delta in the dropdown must show the base-target box and hide stake %."""
    text = DASHBOARD_JS.read_text(encoding="utf-8")
    html = (
        Path(__file__).resolve().parents[1]
        / "tt_elite_bot"
        / "web"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")
    assert 'id="stake-pct-field"' in html
    assert 'id="stake-pct-delta-hint"' in html
    assert 'id="delta-base-target"' in html
    assert "strategy-profile" in text
    assert 'addEventListener("change"' in text
    assert "renderDeltaRecovery(delta, profile)" in text
    assert 'stake-pct-field' in text
    assert 'stake-pct-delta-hint' in text
    assert "strategyProfileForUi" in text
    # Stake % hidden only for delta; hint shown for delta.
    assert re.search(
        r'stake-pct-field.*?display\s*=\s*isDelta\s*\?\s*"none"',
        text,
        re.DOTALL,
    )


def test_scan_result_rejected_includes_clean_outside_fields(web_env) -> None:
    """inject_scan_result serializes forensic enrichment onto rejected API dicts."""
    from tests.test_clean_outside_sweet_spot import FakeH2HWithForm
    from tests.test_strategy_bukola_rules import _strong_report

    _, service, settings = web_env
    outside = make_match(
        "Kwodawski, Bartosz",
        "Sulkowski, Karol",
        "Sulkowski, Karol",
        1.41,
        mid="m-out",
        game_id="g-out",
    )
    peer1 = make_match("A1", "B1", "A1", 1.80, mid="m1", game_id="g1")
    peer2 = make_match("A2", "B2", "A2", 1.90, mid="m2", game_id="g2")
    client = FakeH2HWithForm(
        {
            ("Kwodawski, Bartosz", "Sulkowski, Karol"): _strong_report(
                "Kwodawski, Bartosz",
                "Sulkowski, Karol",
                "Sulkowski, Karol",
                wins=6,
                losses=1,
            ),
            ("A1", "B1"): _strong_report("A1", "B1", "A1", wins=5, losses=1),
            ("A2", "B2"): _strong_report("A2", "B2", "A2", wins=4, losses=1),
        }
    )
    result = evaluate_window(
        [outside, peer1, peer2],
        settings,
        ledger=service.ledger,
        h2h_client=client,
    )
    out = service.inject_scan_result_for_tests(result, balance_ngn=10_000)
    sulk = [r for r in out.rejected if r.get("selection") == "Sulkowski, Karol"]
    assert len(sulk) == 1
    assert sulk[0]["clean_outside_sweet_spot"] is True
    assert "outside sweet spot" in sulk[0]["reason"]
    assert sulk[0]["h2h_meetings"] >= 4
    assert all(leg.selection != "Sulkowski, Karol" for leg in out.clean_legs)
