"""D10 live SportyBet connection for non-owner Wagerly customers.

Fake Playwright driver only: no SportyBet login, no network, no bets.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.credential_login import (
    CredentialLoginRefused,
    CustomerLoginManager,
    normalize_ng_phone,
    normalize_otp,
)
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.jwt_auth import ROLE_ADMIN, ROLE_CUSTOMER, mint_test_token
from tt_elite_bot.remote_access import DEFAULT_REMOTE_ALLOWLIST
from tt_elite_bot.sportybet_driver import BalanceSnapshot
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import LIVE_CONFIRM_PHRASE
from tt_elite_bot.web.service import DashboardService

PASSWORD = "S3cret-Pa55-do-not-leak"
PHONE = "08031234567"
OTP = "482913"


class _Loc:
    def __init__(self, page: "FakePage", sel: str) -> None:
        self.page, self.sel = page, sel

    def count(self) -> int:
        return 1 if self.page.matches(self.sel) else 0

    @property
    def first(self) -> "_Loc":
        return self

    def is_visible(self) -> bool:
        return self.page.matches(self.sel)

    def fill(self, value: str, timeout: int = 0) -> None:
        self.page.filled.append((self.sel, value))

    def click(self, timeout: int = 0) -> None:
        self.page.click(self.sel)

    def press(self, key: str) -> None:
        self.page.click("enter")

    def inner_text(self, timeout: int = 0) -> str:
        return self.page.body_text


class FakePage:
    def __init__(self, script: list[str]) -> None:
        # script: phase after each submit, e.g. ["otp", "signed_in"]
        self.phase = "home"
        self.script = list(script)
        self.filled: list[tuple[str, str]] = []
        self.body_text = ""

    def matches(self, sel: str) -> bool:
        if sel == "body":
            return True
        if self.phase == "home":
            return sel == "text=Login"
        if self.phase == "form":
            return sel in ("input[type='tel']", "input[type='password']", "button:has-text('Log In')")
        if self.phase in ("otp", "otp_bad"):
            return sel in ("input[autocomplete='one-time-code']", "button:has-text('Verify')")
        return False

    def click(self, sel: str) -> None:
        if self.phase == "home" and sel == "text=Login":
            self.phase = "form"
            return
        nxt = self.script.pop(0) if self.script else "error"
        self.phase = nxt
        self.body_text = {
            "bad_password": "Incorrect password, please try again",
            "otp_bad": "Invalid code",
        }.get(nxt, "")

    def locator(self, sel: str) -> _Loc:
        return _Loc(self, sel)

    def wait_for_timeout(self, ms: int) -> None:
        return None


class FakeSelectors:
    login_button = "text=Login"


class FakeDriver:
    instances: list["FakeDriver"] = []
    script: list[str] = ["signed_in"]

    def __init__(self, settings: Settings, headed: bool = True) -> None:
        self.settings = settings
        self.page = FakePage(list(FakeDriver.script))
        self.selectors = FakeSelectors()
        FakeDriver.instances.append(self)

    def __enter__(self) -> "FakeDriver":
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def goto_tournament(self, url: Any = None) -> None:
        return None

    def _header_looks_logged_in(self) -> bool:
        return self.page.phase == "signed_in"

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        return BalanceSnapshot(available_ngn=12345.0, open_bets=0, raw_text="₦12,345.00", readable=True)

    def sync_loss_streak_from_history(self, navigate: bool = True) -> Any:
        raise RuntimeError("not in tests")


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch):
    secret = "test-hmac-secret-key-32bytes-min!!"
    monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": secret}))
    monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
    monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
    settings = load_settings(
        sqlite_path=tmp_path / "live_conn.db",
        user_data_dir=tmp_path / ".browser_profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        telegram_bot_token="123:owner-token",
        telegram_chat_id="111",
        telegram_commands_enabled=False,
        customer_id="owner",
    )
    FakeDriver.instances = []
    FakeDriver.script = ["signed_in"]
    svc = DashboardService(settings, driver_factory=lambda s, headed=True: FakeDriver(s, headed))
    store = AuthStore(auth_store_path(settings.sqlite_path))
    app = create_app(settings, service=svc, auth_store=store)
    client = TestClient(app)
    yield client, svc, secret, settings
    svc._auto_stop.set()


def _h(secret: str, cid: str, role: str = ROLE_CUSTOMER) -> dict[str, str]:
    tok = mint_test_token(customer_id=cid, role=role, secret=secret, kid="k1", ttl_seconds=300)
    return {"Authorization": f"Bearer {tok}"}


# ------------------------------------------------------------------ unit


def test_phone_and_otp_normalisation() -> None:
    assert normalize_ng_phone("08031234567") == "8031234567"
    assert normalize_ng_phone("+234 803 123 4567") == "8031234567"
    for bad in ("", "12345", "0603123456", "080312345678"):
        with pytest.raises(CredentialLoginRefused):
            normalize_ng_phone(bad)
    assert normalize_otp(" 482 913 ") == "482913"
    with pytest.raises(CredentialLoginRefused):
        normalize_otp("12ab")


def test_manager_refuses_owner_before_browser() -> None:
    opened: list[str] = []
    mgr = CustomerLoginManager(
        open_driver=lambda cid: opened.append(cid),
        on_signed_in=lambda cid, d: None,
        on_event=lambda *a: None,
    )
    with pytest.raises(CredentialLoginRefused):
        mgr.start(OWNER_CUSTOMER_ID, PHONE, PASSWORD)
    assert opened == []


# ------------------------------------------------------------------ API


def test_owner_admin_and_localhost_cannot_use_connection_api(bundle) -> None:
    client, _svc, secret, _s = bundle
    body = {"phone": PHONE, "password": PASSWORD}
    assert client.post("/api/connection/login", json=body, headers=_h(secret, OWNER_CUSTOMER_ID)).status_code == 403
    assert client.post("/api/connection/login", json=body, headers=_h(secret, "cust_a", ROLE_ADMIN)).status_code == 403
    assert client.get("/api/connection").status_code in (401, 403)
    assert FakeDriver.instances == []


def test_login_with_otp_connects_customer_in_isolated_profile(bundle, caplog) -> None:
    client, svc, secret, settings = bundle
    FakeDriver.script = ["otp", "signed_in"]
    caplog.set_level(logging.DEBUG)
    r = client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_a"))
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "otp_required"
    assert r.json()["connection"]["login"]["otp_pending"] is True
    r2 = client.post("/api/connection/otp", json={"code": OTP}, headers=_h(secret, "cust_a"))
    assert r2.status_code == 200, r2.text
    data = r2.json()
    assert data["state"] == "signed_in"
    assert data["balance_ngn"] == 12345.0
    assert data["connection"]["lifecycle"]["connection_ready"] in (True, 1)
    assert data["connection"]["lifecycle"]["placement_allowed"] is False  # admin must activate

    drv = FakeDriver.instances[-1]
    profile = Path(drv.settings.user_data_dir).resolve()
    assert profile != Path(settings.user_data_dir).resolve()
    assert profile.name == ".browser_profile_cust_a"
    assert ("input[type='password']", PASSWORD) in drv.page.filled
    assert ("input[autocomplete='one-time-code']", OTP) in drv.page.filled

    # Owner untouched.
    with customer_scope(OWNER_CUSTOMER_ID):
        assert svc._balance_ngn is None
    # Secrets never leak to responses, logs, audit or activity.
    blob = r.text + r2.text + caplog.text
    with customer_scope("cust_a"):
        blob += json.dumps(svc.ledger.list_audit_events(limit=100) if hasattr(svc.ledger, "list_audit_events") else [], default=str)
        blob += json.dumps([a.model_dump() if hasattr(a, "model_dump") else a for a in svc.get_activity().items], default=str)
    import sqlite3

    raw_db = "\n".join(str(row) for row in sqlite3.connect(settings.sqlite_path).iterdump())
    for secret_text in (PASSWORD, OTP, "8031234567"):
        assert secret_text not in blob
        assert secret_text not in raw_db


def test_bad_password_reports_without_connecting(bundle) -> None:
    client, svc, secret, _s = bundle
    FakeDriver.script = ["bad_password"]
    r = client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_b"))
    assert r.json()["state"] == "invalid_credentials"
    assert not (svc._lifecycle.get("cust_b") or {}).get("connection_ready")


def test_login_rate_limited(bundle) -> None:
    client, _svc, secret, _s = bundle
    FakeDriver.script = ["bad_password"]
    codes = [
        client.post("/api/connection/login", json={"phone": PHONE, "password": "x"}, headers=_h(secret, "cust_c")).status_code
        for _ in range(6)
    ]
    assert codes[:5] == [200] * 5 and codes[5] == 429


def test_automation_is_per_customer_and_never_touches_owner(bundle) -> None:
    client, svc, secret, _s = bundle
    with customer_scope(OWNER_CUSTOMER_ID):
        owner_before = svc.get_settings().model_dump()
    body = {"auto_scan_enabled": True, "stake_pct": 0.02, "interval_minutes": 20, "live": True}
    # Must be connected first.
    assert client.post("/api/connection/automation", json=body, headers=_h(secret, "cust_d")).status_code == 409
    client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_d"))
    assert client.post("/api/connection/automation", json=body, headers=_h(secret, "cust_d")).status_code == 400
    body["live_confirm_phrase"] = LIVE_CONFIRM_PHRASE
    r = client.post("/api/connection/automation", json=body, headers=_h(secret, "cust_d"))
    assert r.status_code == 200, r.text
    auto = r.json()["automation"]
    assert auto["execution_mode"] == "live" and auto["live_confirmed"] is True
    assert auto["stake_pct"] == 0.02 and auto["auto_scan_enabled"] is True
    assert r.json()["lifecycle"]["placement_allowed"] is False
    names = {t.name for t in threading.enumerate()}
    assert "tt-auto-scan-cust_d" in names
    assert svc._auto_thread is None  # owner loop not started by a customer
    with customer_scope(OWNER_CUSTOMER_ID):
        assert svc.get_settings().model_dump() == owner_before
    with customer_scope("cust_d"):
        eff = svc.effective_settings()
        assert eff.telegram_bot_token == "" and eff.telegram_forward_chat_ids == []
    with customer_scope(OWNER_CUSTOMER_ID):
        assert svc.effective_settings().telegram_bot_token == "123:owner-token"


def test_disconnect_forget_session_only_removes_customer_profile(bundle) -> None:
    client, svc, secret, settings = bundle
    client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_e"))
    owner_dir = Path(settings.user_data_dir)
    owner_dir.mkdir(parents=True, exist_ok=True)
    cust_dir = Path(svc._runtimes.profile_dir("cust_e"))
    cust_dir.mkdir(parents=True, exist_ok=True)
    assert client.post("/api/connection/disconnect", json={}, headers=_h(secret, "cust_e")).status_code == 400
    r = client.post("/api/connection/disconnect", json={"confirm": True, "forget_session": True}, headers=_h(secret, "cust_e"))
    assert r.status_code == 200
    assert r.json()["lifecycle"]["lifecycle_state"] == "disconnected"
    assert r.json()["automation"]["auto_scan_enabled"] is False
    assert not cust_dir.exists() and owner_dir.exists()


def test_remote_allowlist_has_connection_routes_and_tunnel_works(bundle) -> None:
    client, _svc, secret, _s = bundle
    allowed = set(DEFAULT_REMOTE_ALLOWLIST)
    for m, p in (("GET", "/api/connection"), ("POST", "/api/connection/login"), ("POST", "/api/connection/otp")):
        assert (m, p) in allowed
    hdr = {**_h(secret, "cust_f"), "ngrok-skip-browser-warning": "1", "X-Forwarded-For": "203.0.113.9"}
    r = client.get("/api/connection", headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["customer_id"] == "cust_f"
    # Owner bearer through the tunnel stays forbidden.
    r2 = client.get("/api/connection", headers={**_h(secret, OWNER_CUSTOMER_ID), "X-Forwarded-For": "203.0.113.9"})
    assert r2.status_code == 403


def test_automation_preserves_stake_reviewed_when_stake_pct_unchanged(bundle) -> None:
    client, svc, secret, _s = bundle
    client.post("/api/connection/login", json={"phone": PHONE, "password": PASSWORD}, headers=_h(secret, "cust_f"))
    # Set stake_pct=0.05 first, then mark stake_reviewed=True (as after review/activation).
    body = {
        "auto_scan_enabled": True,
        "stake_pct": 0.05,
        "interval_minutes": 20,
        "live": True,
        "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
    }
    r1 = client.post("/api/connection/automation", json=body, headers=_h(secret, "cust_f"))
    assert r1.status_code == 200
    svc._lifecycle.set_flags("cust_f", stake_reviewed=True, guard_reviewed=True, admin_activated=True)

    # Re-saving automation with the SAME stake_pct keeps stake_reviewed=True.
    r2 = client.post("/api/connection/automation", json=body, headers=_h(secret, "cust_f"))
    assert r2.status_code == 200
    assert r2.json()["lifecycle"]["stake_reviewed"] is True

    # Changing stake_pct clears stake_reviewed=False so the new stake must be reviewed.
    body_changed = {**body, "stake_pct": 0.03}
    r3 = client.post("/api/connection/automation", json=body_changed, headers=_h(secret, "cust_f"))
    assert r3.status_code == 200
    assert r3.json()["lifecycle"]["stake_reviewed"] is False
