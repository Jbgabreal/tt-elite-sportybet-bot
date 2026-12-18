"""Pause enforcement at the lowest placement layer + live-connection hardening.

No SportyBet, no network, no real bets: unstarted drivers and fakes only.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_lifecycle import STATE_ACTIVE, STATE_PENDING, CustomerLifecycleStore
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.jwt_auth import ROLE_CUSTOMER, mint_test_token
from tt_elite_bot.placement_gate import REASON_LIFECYCLE_BLOCKED, lifecycle_placement_block
from tt_elite_bot.sportybet_driver import SportyBetDriver
from tt_elite_bot.strategy import CleanLeg, MatchCandidate
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import AccaOut
from tt_elite_bot.web.service import DashboardService

from tests.test_live_connection import FakeDriver, PASSWORD, PHONE, OTP

ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path, cid: str = OWNER_CUSTOMER_ID):
    return load_settings(
        sqlite_path=tmp_path / "gate.db",
        user_data_dir=tmp_path / ".browser_profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        telegram_bot_token="",
        telegram_chat_id="",
        telegram_commands_enabled=False,
        customer_id=cid,
    )


def _activate(life: CustomerLifecycleStore, cid: str) -> None:
    life.ensure_customer(cid, state=STATE_PENDING)
    life.set_flags(cid, connection_ready=True, stake_reviewed=True, guard_reviewed=True)
    ok, code, _ = life.activate_customer(cid, confirm=True)
    assert ok, code


def _leg() -> CleanLeg:
    m = MatchCandidate(match_id="m1", player_a="A", player_b="B", selection="A", odds=1.6, start_time="23:59")
    return CleanLeg(match=m)


def _place(driver: SportyBetDriver):
    # An unstarted driver raises on any page access: a blocked result proves
    # the gate stopped placement before the browser was touched.
    return driver.place_bet([_leg()], 100.0, drift_checker=lambda *a, **k: None, expected_total_odds=1.6)


# ------------------------------------------------------------------ driver gate


@pytest.mark.parametrize("cid", ["cust_p", OWNER_CUSTOMER_ID])
def test_driver_place_bet_blocked_when_paused(tmp_path: Path, cid: str) -> None:
    s = _settings(tmp_path, cid)
    life = CustomerLifecycleStore(s.sqlite_path)
    _activate(life, cid) if cid != OWNER_CUSTOMER_ID else life.ensure_customer(cid, state=STATE_ACTIVE)
    if cid == OWNER_CUSTOMER_ID:
        life.set_flags(cid, connection_ready=True, stake_reviewed=True, guard_reviewed=True, admin_activated=True)
    assert lifecycle_placement_block(s) is None
    life.pause_customer(cid, reason="test", idempotent=True)
    res = _place(SportyBetDriver(s))
    assert res.placed is False and res.place_clicked is False
    assert res.reason_code == REASON_LIFECYCLE_BLOCKED
    assert "paused" in res.reason


def test_driver_gate_blocks_pending_missing_and_unreadable(tmp_path: Path) -> None:
    s = _settings(tmp_path, "cust_new")
    assert lifecycle_placement_block(s)  # no row → fail closed
    CustomerLifecycleStore(s.sqlite_path).ensure_customer("cust_new")
    assert "pending" in (lifecycle_placement_block(s) or "")
    (tmp_path / "dir.db").mkdir()
    bad = s.model_copy(update={"sqlite_path": tmp_path / "dir.db"})
    assert "unreadable" in (lifecycle_placement_block(bad) or "")
    assert _place(SportyBetDriver(bad)).reason_code == REASON_LIFECYCLE_BLOCKED


def test_owner_default_active_is_not_blocked(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    DashboardService(s)  # migrate + seed owner as before
    assert lifecycle_placement_block(s) is None


def test_place_click_only_inside_gated_place_bet() -> None:
    """Every real Place Bet click goes through SportyBetDriver.place_bet."""
    hits = []
    for path in (ROOT / "tt_elite_bot").rglob("*.py"):
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "_locate_place_bet(" in line or "_locate_confirm_bet(" in line or "locate_confirm_bet(" in line:
                hits.append((path.name, i, line.strip()))
    src = (ROOT / "tt_elite_bot" / "sportybet_driver.py").read_text(encoding="utf-8")
    start = src.index("    def place_bet(")
    end = src.index("\n    def ", start + 10)
    body = src[start:end]
    assert body.count("lifecycle_placement_block(self.settings)") >= 3
    for name, _i, line in hits:
        if line.startswith("def ") or "def _locate" in line or "def locate_confirm_bet" in line or line == "loc = self.selectors.locate_confirm_bet(self.page)":
            continue
        if name == "sportybet_driver.py":
            assert line in body, line
        else:
            assert name == "selectors.py", (name, line)


def test_settings_for_browser_carries_customer_id(tmp_path: Path) -> None:
    svc = DashboardService(_settings(tmp_path))
    with customer_scope("cust_z"):
        b = svc.settings_for_browser()
        assert b.customer_id == "cust_z" and b.user_data_dir.name == ".browser_profile_cust_z"
    with customer_scope(OWNER_CUSTOMER_ID):
        assert svc.settings_for_browser().customer_id == OWNER_CUSTOMER_ID


def test_strategy_profile_flows_into_scan_settings(tmp_path: Path) -> None:
    svc = DashboardService(_settings(tmp_path, "cust_beta"))
    svc.ledger.set_dashboard_setting("strategy_profile", "beta")
    assert svc.effective_settings().strategy_profile == "beta"
    assert svc.settings_for_browser().strategy_profile == "beta"


# ------------------------------------------------------------------ service paths (non-owner)


def test_customer_auto_loop_stops_when_paused_mid_scan(tmp_path: Path, monkeypatch) -> None:
    from tt_elite_bot.balance_guard import BalancePlacementDecision
    from tt_elite_bot.strategy import AccaTicket, BET_TYPE_SINGLE

    svc = DashboardService(_settings(tmp_path))
    cid = "cust_auto"
    _activate(svc._lifecycle, cid)

    def _ticket(i: int) -> AccaTicket:
        m = MatchCandidate(match_id=f"m{i}", player_a=f"A{i}", player_b=f"B{i}", selection=f"A{i}", odds=1.55,
                           start_time=(datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(), game_id=f"g{i}")
        return AccaTicket(legs=[CleanLeg(match=m, reason="t", h2h_strong=True)], total_odds=1.55, stake_share=1.0, label=f"s{i}")

    singles = [_ticket(1), _ticket(2)]
    calls: list[str] = []

    def fake_rebuild(clean_legs, settings, *, exclude_keys, failed_combo_sigs=None, now=None, bet_type=None):
        if (bet_type or "").lower() == BET_TYPE_SINGLE:
            return [t for t in singles if t.label not in calls], list(clean_legs), exclude_keys
        return [], list(clean_legs), exclude_keys

    def fake_process(*, ticket, **_k):
        calls.append(ticket.label)
        svc._lifecycle.pause_customer(cid, reason="mid-scan", idempotent=True)
        return AccaOut(id="x", label=ticket.label, total_odds=1.55, stake_ngn=100.0, stake_share=1.0, legs=[],
                       bet_type="single", placed=True, ticket_id="t", place_mode="live", place_message="ok"), {}

    monkeypatch.setattr("tt_elite_bot.web.service.rebuild_tickets", fake_rebuild)
    monkeypatch.setattr(svc, "_process_qualify_ticket", fake_process)
    monkeypatch.setattr(svc, "_ensure_verified_balance_for_placement", lambda **_k: BalancePlacementDecision(
        allowed=True, needs_refresh=False, code="", customer_reason="", admin_reason="", freshness="fresh",
        display_balance_ngn=10_000.0, verified_balance_ngn=10_000.0))
    with customer_scope(cid):
        svc._confirm_live = True
        svc.ledger.set_dashboard_setting("execution_mode", "live")
        svc.ledger.set_dashboard_setting("live_confirmed", "1")
        guards = MagicMock()
        guards.check_kill_switch.return_value = MagicMock(allowed=True, reasons=[])
        settings = svc.effective_settings().model_copy(update={"place_clean_singles": True, "min_acca_odds": 99.0})
        *_x, status, reason = svc._live_rebuild_place_loop(
            driver=MagicMock(), guards=guards, settings=settings,
            clean_legs=[t.legs[0] for t in singles], balance_ngn=10_000.0, open_bet_keys=set(), booking_codes=[])
    assert calls == ["s1"]
    assert "paused" in reason.lower()


def test_real_placement_needs_admin_activation_and_customer_confirmation(tmp_path: Path) -> None:
    svc = DashboardService(_settings(tmp_path))
    cid = "cust_conf"
    svc._lifecycle.ensure_customer(cid)
    svc._lifecycle.set_flags(cid, connection_ready=True, stake_reviewed=True, guard_reviewed=True)
    with customer_scope(cid):
        svc.ledger.set_dashboard_setting("execution_mode", "live")
        svc.ledger.set_dashboard_setting("live_confirmed", "1")
        ok, reasons = svc.evaluate_placement_allowed(cid, include_balance=False)
        assert not ok and any("lifecycle" in r or "prerequisites" in r for r in reasons)  # no admin activation
        assert svc._is_live_auto_place() is False
    ok_act, code, _ = svc._lifecycle.activate_customer(cid, confirm=True)
    assert ok_act, code
    with customer_scope(cid):
        svc.ledger.set_dashboard_setting("execution_mode", "dry_run")
        svc.ledger.set_dashboard_setting("live_confirmed", "0")
        ok, reasons = svc.evaluate_placement_allowed(cid, include_balance=False)
        assert not ok and any("live auto-place not enabled" in r for r in reasons)  # no customer confirmation
        svc.ledger.set_dashboard_setting("execution_mode", "live")
        svc.ledger.set_dashboard_setting("live_confirmed", "1")
        ok, reasons = svc.evaluate_placement_allowed(cid, include_balance=False)
        assert ok, reasons


# ------------------------------------------------------------------ live login hardening


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch):
    secret = "test-hmac-secret-key-32bytes-min!!"
    monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": secret}))
    monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
    s = _settings(tmp_path)
    FakeDriver.instances = []
    FakeDriver.script = ["signed_in"]
    svc = DashboardService(s, driver_factory=lambda st, headed=True: FakeDriver(st, headed))
    app = create_app(s, service=svc, auth_store=AuthStore(auth_store_path(s.sqlite_path)))
    yield TestClient(app), svc, secret, s
    svc._auto_stop.set()


def _h(secret: str, cid: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + mint_test_token(customer_id=cid, role=ROLE_CUSTOMER, secret=secret, kid="k1", ttl_seconds=300)}


def test_failed_login_leaves_customer_disconnected_and_blocked_then_retry_works(bundle) -> None:
    client, svc, secret, _s = bundle
    FakeDriver.script = ["bad_password"]
    r = client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_f"))
    assert r.json()["state"] == "invalid_credentials"
    snap = r.json()["connection"]
    assert snap["lifecycle"]["lifecycle_state"] == "disconnected"
    assert snap["lifecycle"]["placement_allowed"] is False
    assert snap["login"]["otp_pending"] is False and snap["login"]["last_state"] == "invalid_credentials"
    # Retry succeeds and moves disconnected → pending (still needs admin activation).
    FakeDriver.script = ["signed_in"]
    r2 = client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_f"))
    assert r2.json()["state"] == "signed_in"
    assert r2.json()["connection"]["lifecycle"]["lifecycle_state"] == "pending"
    assert r2.json()["connection"]["lifecycle"]["placement_allowed"] is False


def test_slow_login_returns_in_progress_then_poll_shows_result(bundle, monkeypatch) -> None:
    client, svc, secret, _s = bundle
    svc._connection.logins._initial_wait = 0.2
    orig = FakeDriver.goto_tournament

    def slow(self, url: Any = None) -> None:
        time.sleep(1.0)

    monkeypatch.setattr(FakeDriver, "goto_tournament", slow)
    t0 = time.monotonic()
    r = client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_slow"))
    assert time.monotonic() - t0 < 1.0
    assert r.json()["state"] == "login_in_progress"
    assert r.json()["connection"]["login"]["login_in_progress"] is True
    deadline = time.monotonic() + 5
    snap = {}
    while time.monotonic() < deadline:
        snap = client.get("/api/connection", headers=_h(secret, "cust_slow")).json()
        if not snap["login"]["login_in_progress"]:
            break
        time.sleep(0.1)
    assert snap["login"]["last_state"] == "signed_in"
    monkeypatch.setattr(FakeDriver, "goto_tournament", orig)


def test_otp_timeout_fails_closed_and_clears_pending(bundle) -> None:
    client, svc, secret, _s = bundle
    svc._connection.logins._otp_ttl = 0.3
    FakeDriver.script = ["otp"]
    r = client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_otp"))
    assert r.json()["state"] == "otp_required"
    time.sleep(0.8)
    snap = client.get("/api/connection", headers=_h(secret, "cust_otp")).json()
    assert snap["login"]["otp_pending"] is False and snap["login"]["login_in_progress"] is False
    assert snap["login"]["last_state"] == "otp_expired"
    assert snap["lifecycle"]["lifecycle_state"] == "disconnected"
    r2 = client.post("/api/connection/otp", json={"code": OTP}, headers=_h(secret, "cust_otp"))
    assert r2.json()["state"] == "otp_expired"


def test_validation_errors_never_echo_credentials(bundle, caplog) -> None:
    client, _svc, secret, settings = bundle
    caplog.set_level(logging.DEBUG)
    long_pwd = PASSWORD * 10  # > 128 chars
    r = client.post("/api/connection/login", json={"phone": PHONE, "password": long_pwd}, headers=_h(secret, "cust_v"))
    assert r.status_code == 422
    r2 = client.post("/api/connection/otp", json={"code": "1" * 40}, headers=_h(secret, "cust_v"))
    assert r2.status_code == 422
    r3 = client.post("/api/connection/login", json={"phone": "x", "password": PASSWORD}, headers=_h(secret, "cust_v"))
    blob = r.text + r2.text + r3.text + caplog.text
    assert PASSWORD not in blob and "1" * 40 not in blob and "8031234567" not in blob
    # Non-connection routes keep FastAPI's default 422 shape.
    raw_db = "\n".join(sqlite3.connect(settings.sqlite_path).iterdump())
    assert PASSWORD not in raw_db
