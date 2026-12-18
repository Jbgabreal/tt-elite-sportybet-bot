"""GET /api/connection/notifications: customer-scoped engine notifications.

Temp SQLite only: no SportyBet, no network, no bets.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.jwt_auth import ROLE_ADMIN, ROLE_CUSTOMER, mint_test_token
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.remote_access import remote_path_allowed, parse_remote_allowlist
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.customer_notifications import classify_activity
from tt_elite_bot.web.service import DashboardService

HAB = "habibat-test"
OTHER = "cust_other"
SKIP_MSG = (
    "Skipped single-1-Kujawa, Filip: Stake ₦0 below minimum ₦100 after rounding "
    "₦29.36 down to nearest ₦100 (balance ₦587.15 × stake_pct × share=1)"
)

NOISE = [
    ("Bet History: opening https://www.sportybet.com/ng/my_accounts/bet_history/sport_bets", "info", "settle"),
    ("Bet History: filters clicked=['Settled'] settled=True date=All Dates open_locals=5", "info", "settle"),
    ("PongData fallback settlement: legs=18 tickets=0", "info", "settle"),
    ("Outcome settlement: legs=15 tickets=0", "info", "settle"),
    ("Settled scan_legs=0 tickets=0", "info", "settle"),
    ("SportyBet settlement: details_read=5 tickets=0 legs=0 unmatched=0 ids=['']", "info", "settle"),
    ("Auto-scan triggered", "info", "scan"),
    ("Auto-scan triggered (customer)", "info", "scan"),
    ("Live single: single-1-Kujawa, Filip odds=1.61 bal=₦587.15", "info", "place"),
    ("Acca excluded: Kujawa, Filip (open acca G06PXT)", "info", "place"),
    ("Dry-run booked ABC123 stake=₦100.00", "info", "place"),
    ("Aging balance — refreshing before placement", "warning", "place"),
    ("Synced loss streak=0 from Bet History (scan)", "info", "risk"),
    ("Dashboard service started", "info", "system"),
]


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch):
    secret = "test-hmac-secret-key-32bytes-min!!"
    monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": secret}))
    monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
    monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
    settings = load_settings(
        sqlite_path=tmp_path / "notif.db",
        user_data_dir=tmp_path / ".browser_profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        telegram_commands_enabled=False,
        customer_id="owner",
    )
    svc = DashboardService(settings)
    store = AuthStore(auth_store_path(settings.sqlite_path))
    client = TestClient(create_app(settings, service=svc, auth_store=store))
    yield client, svc, secret, settings
    svc._auto_stop.set()


def _h(secret: str, cid: str, role: str = ROLE_CUSTOMER) -> dict[str, str]:
    tok = mint_test_token(customer_id=cid, role=role, secret=secret, kid="k1", ttl_seconds=300)
    return {"Authorization": f"Bearer {tok}"}


def _log(settings, cid: str, message: str, level: str = "info", category: str = "general") -> None:
    Ledger(settings.sqlite_path, customer_id=cid).log_activity(
        message, level=level, category=category
    )


def _seed(settings) -> None:
    # owner + other customer rows that must never leak
    _log(settings, OWNER_CUSTOMER_ID, "Skipped single-1-Owner, Pick: owner only", "warning", "place")
    _log(settings, OWNER_CUSTOMER_ID, "LIVE auto-placed single OWNER1 stake=₦9500.00 odds=1.84 for single-1-Owner", "warning", "place")
    _log(settings, OTHER, "Skipped single-1-Other, Person: other customer only", "warning", "place")
    _log(settings, OTHER, "Settled other-ticket as win. streak=0", "info", "settle")
    for msg, lvl, cat in NOISE:
        _log(settings, HAB, msg, lvl, cat)
    _log(settings, HAB, SKIP_MSG, "warning", "place")
    _log(settings, HAB, "LIVE auto-placed single HB1234 stake=₦50.00 odds=1.61 for single-1-Kujawa, Filip", "warning", "place")
    _log(settings, HAB, "Settled HB1234 as win. streak=0", "info", "settle")
    _log(settings, HAB, "Place failed [PLACE_FAILED] single-2-Strejc, Filip: Stake input did not accept value", "warning", "place")
    _log(settings, HAB, "PongData fallback settlement: legs=12 tickets=1", "info", "settle")
    _log(settings, HAB, "Bet history streak sync failed: timeout", "warning", "risk")
    for msg, lvl, cat in NOISE:
        _log(settings, HAB, msg, lvl, cat)
    _log(settings, OWNER_CUSTOMER_ID, "Settled owner-ticket as loss. streak=1", "info", "settle")


def test_customer_sees_own_skipped_placed_settled(bundle) -> None:
    client, _svc, secret, settings = bundle
    _seed(settings)
    r = client.get("/api/connection/notifications", headers=_h(secret, HAB))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["customer_id"] == HAB
    notes = body["notifications"]
    types = [n["type"] for n in notes]
    assert "placement_skipped" in types
    assert "bet_placed" in types
    assert "bet_settled" in types
    assert "placement_failed" in types
    assert "guard_alert" in types

    skipped = next(n for n in notes if n["type"] == "placement_skipped")
    assert skipped["title"] == "Bet skipped"
    assert skipped["message"].startswith("Skipped single-1-Kujawa, Filip: Stake ₦0 below minimum ₦100")
    assert skipped["id"].startswith("engine-activity-")
    assert skipped["created_at"]

    placed = next(n for n in notes if n["type"] == "bet_placed")
    assert placed["title"] == "Bet placed"
    assert "HB1234" in placed["message"]

    settled = [n for n in notes if n["type"] == "bet_settled"]
    assert any(n["title"] == "Bet settled (won)" and "HB1234" in n["message"] for n in settled)
    assert any("1 ticket settled" in n["message"] for n in settled)

    # newest first, stable ids unique
    ids = [int(n["id"].rsplit("-", 1)[1]) for n in notes]
    assert ids == sorted(ids, reverse=True)
    assert len(set(ids)) == len(ids)


def test_noisy_internal_logs_filtered(bundle) -> None:
    client, _svc, secret, settings = bundle
    _seed(settings)
    notes = client.get("/api/connection/notifications", headers=_h(secret, HAB)).json()["notifications"]
    messages = " || ".join(n["message"] for n in notes)
    for noisy in (
        "Bet History: opening",
        "filters clicked",
        "tickets=0",
        "Auto-scan triggered",
        "Live single:",
        "Acca excluded",
        "Dry-run booked",
        "Aging balance",
        "Dashboard service started",
    ):
        assert noisy not in messages, noisy


def test_customer_never_sees_owner_or_other_customer_rows(bundle) -> None:
    client, _svc, secret, settings = bundle
    _seed(settings)
    hab = client.get("/api/connection/notifications", headers=_h(secret, HAB)).json()
    text = json.dumps(hab)
    assert "owner" not in text.lower().replace("engine", "")
    assert "Other, Person" not in text
    assert "other-ticket" not in text

    other = client.get("/api/connection/notifications", headers=_h(secret, OTHER)).json()
    assert other["customer_id"] == OTHER
    otext = json.dumps(other)
    assert "Kujawa" not in otext and "HB1234" not in otext
    assert {n["type"] for n in other["notifications"]} == {"placement_skipped", "bet_settled"}

    # Query-string spoofing cannot switch the customer scope.
    spoof = client.get(
        f"/api/connection/notifications?customer_id={OTHER}", headers=_h(secret, HAB)
    )
    assert spoof.status_code == 403
    assert "Other, Person" not in spoof.text


def test_owner_and_admin_tokens_refused(bundle) -> None:
    client, _svc, secret, settings = bundle
    _seed(settings)
    assert client.get("/api/connection/notifications", headers=_h(secret, OWNER_CUSTOMER_ID)).status_code == 403
    assert client.get("/api/connection/notifications", headers=_h(secret, HAB, ROLE_ADMIN)).status_code == 403


def test_unauthenticated_gets_401(bundle) -> None:
    client, _svc, _secret, settings = bundle
    _seed(settings)
    assert client.get("/api/connection/notifications").status_code == 401
    assert client.get(
        "/api/connection/notifications", headers={"x-forwarded-for": "203.0.113.9"}
    ).status_code == 401
    assert client.get(
        "/api/connection/notifications", headers={"Authorization": "Bearer not-a-token"}
    ).status_code == 401


def test_limit_default_and_cap(bundle) -> None:
    client, _svc, secret, settings = bundle
    for i in range(120):
        _log(settings, HAB, f"Skipped single-{i}-Player: reason {i}", "warning", "place")
    d = client.get("/api/connection/notifications", headers=_h(secret, HAB)).json()
    assert len(d["notifications"]) == 50
    assert d["notifications"][0]["message"] == "Skipped single-119-Player: reason 119"
    big = client.get("/api/connection/notifications?limit=100", headers=_h(secret, HAB)).json()
    assert len(big["notifications"]) == 100
    assert client.get("/api/connection/notifications?limit=500", headers=_h(secret, HAB)).status_code == 422
    five = client.get("/api/connection/notifications?limit=5", headers=_h(secret, HAB)).json()
    assert len(five["notifications"]) == 5


def test_read_only_does_not_write_activity(bundle) -> None:
    client, _svc, secret, settings = bundle
    _seed(settings)
    led = Ledger(settings.sqlite_path, customer_id=HAB)
    before = len(led.list_activity(limit=1000))
    client.get("/api/connection/notifications", headers=_h(secret, HAB))
    assert len(led.list_activity(limit=1000)) == before


def test_remote_allowlist_includes_notifications() -> None:
    rules = parse_remote_allowlist("")
    assert remote_path_allowed("GET", "/api/connection/notifications", rules)
    assert not remote_path_allowed("POST", "/api/connection/notifications", rules)


REMOTE = {"x-forwarded-for": "203.0.113.9", "x-forwarded-proto": "https"}


def test_remote_tunnel_request_with_customer_jwt(bundle) -> None:
    client, _svc, secret, settings = bundle
    _seed(settings)
    r = client.get("/api/connection/notifications", headers={**REMOTE, **_h(secret, HAB)})
    assert r.status_code == 200, r.text
    assert r.json()["customer_id"] == HAB


CLASSIFY_CASES = [
    ("warning", "place", SKIP_MSG, "placement_skipped"),
    ("warning", "place", "Live auto-place skipped for acca-1-of-1: Duplicate-bet lock hit", "placement_skipped"),
    ("warning", "place", "Placement blocked [LIFECYCLE]: customer paused", "placement_skipped"),
    ("error", "place", "Place blocked by kill switch: 5 losses", "placement_skipped"),
    ("warning", "place", "Auto-placement paused for this session: manual", "placement_skipped"),
    ("warning", "place", "New placement paused because Wagerly could not verify your current balance.", "placement_skipped"),
    ("warning", "place", "Place failed [PLACE_FAILED] single-1-X: boom", "placement_failed"),
    ("warning", "place", "Live place aborted: odds-drift abort (pre-confirm)", "placement_failed"),
    ("warning", "place", "Live auto-place failed for single-1-X: timeout", "placement_failed"),
    ("warning", "place", "LEG_LOCKED for single-1-X: locked", "placement_failed"),
    ("warning", "place", "LIVE auto-placed single W6YZ3Z stake=₦7700.00 odds=1.48 for single-1-Tkocz, Marek", "bet_placed"),
    ("warning", "place", "LIVE placed ABC123 stake=₦100.00", "bet_placed"),
    ("warning", "place", "LIVE single placed — code ABC123 odds=1.50 stake=₦100", "bet_placed"),
    ("warning", "place", "LIVE single booking code not captured; local=abc; no SportyBet ticket id yet", "bet_placed"),
    ("info", "settle", "Settled T1 as loss. streak=2", "bet_settled"),
    ("info", "settle", "SportyBet settlement: details_read=2 tickets=2 legs=2 unmatched=0 ids=[]", "bet_settled"),
    ("info", "settle", "Settled sportybet_tickets=2 pongdata_tickets=0 legs=2", "bet_settled"),
    ("error", "risk", "Guard tripped", "guard_alert"),
    ("info", "risk", "Kill switch / loss streak reset", None),
] + [(lvl, cat, msg, None) for msg, lvl, cat in NOISE]


@pytest.mark.parametrize("level,category,message,expected", CLASSIFY_CASES)
def test_classify_activity(level, category, message, expected) -> None:
    assert classify_activity(level, category, message) == expected
