"""Activation sync (UQ-053/054) and non-owner isolation tests.

No live SportyBet connection, bets, or writes — mocks/fixtures only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.customer_lifecycle import (
    REJECT_ALREADY_ACTIVE,
    REJECT_CONFIRM_REQUIRED,
    REJECT_CONNECTION_INCOMPLETE,
    REJECT_DISABLED,
    REJECT_DISCONNECTED,
    REJECT_GUARD_NOT_REVIEWED,
    REJECT_STAKE_NOT_REVIEWED,
    STATE_ACTIVE,
    STATE_DISABLED,
    STATE_DISCONNECTED,
    STATE_PAUSED,
    STATE_PENDING,
    SYNC_CONNECTED_ACTIVE,
    SYNC_CONNECTED_PAUSED,
    SYNC_CONNECTION_PENDING,
    SYNC_DISABLED,
    SYNC_DISCONNECTED,
    CustomerLifecycleStore,
    derive_sync_state,
)
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.jwt_auth import ROLE_ADMIN, ROLE_CUSTOMER, mint_test_token
from tt_elite_bot.runner import Runner
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import PlaceBetRequest
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "act.db",
        user_data_dir=tmp_path / ".browser_profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        telegram_bot_token="",
        telegram_chat_id="",
        telegram_commands_enabled=False,
        customer_id="owner",
    )


@pytest.fixture
def jwt_secret() -> str:
    return "test-hmac-secret-key-32bytes-min!!"


@pytest.fixture
def app_bundle(tmp_settings: Settings, jwt_secret: str, monkeypatch):
    monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": jwt_secret}))
    monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
    monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
    store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
    svc = DashboardService(tmp_settings)
    app = create_app(tmp_settings, service=svc, auth_store=store)
    return app, store, svc, jwt_secret, tmp_settings


def _tok(
    secret: str,
    customer_id: str,
    *,
    role: str = ROLE_CUSTOMER,
    ttl: int = 300,
) -> str:
    # Fresh jti every call — engine JWTs are single-use.
    return mint_test_token(
        customer_id=customer_id,
        role=role,
        secret=secret,
        kid="k1",
        ttl_seconds=ttl,
    )


def _auth(secret: str, customer_id: str, *, role: str = ROLE_CUSTOMER) -> dict:
    """Build Authorization headers with a fresh single-use JWT."""
    return {"Authorization": f"Bearer {_tok(secret, customer_id, role=role)}"}


def _seed_ready(life: CustomerLifecycleStore, cid: str) -> None:
    life.ensure_customer(cid, state=STATE_PENDING)
    life.set_flags(
        cid,
        connection_ready=True,
        stake_reviewed=True,
        guard_reviewed=True,
    )


class TestSyncStateMapping:
    def test_derive_sync_states(self) -> None:
        assert derive_sync_state(None) == "data_unavailable"
        assert (
            derive_sync_state({"state": STATE_DISABLED, "connection_ready": 1})
            == SYNC_DISABLED
        )
        assert (
            derive_sync_state(
                {"state": STATE_DISCONNECTED, "connection_ready": 0}
            )
            == SYNC_DISCONNECTED
        )
        assert (
            derive_sync_state({"state": STATE_PENDING, "connection_ready": 0})
            == SYNC_CONNECTION_PENDING
        )
        assert (
            derive_sync_state({"state": STATE_PAUSED, "connection_ready": 1})
            == SYNC_CONNECTED_PAUSED
        )
        assert (
            derive_sync_state({"state": STATE_ACTIVE, "connection_ready": 1})
            == SYNC_CONNECTED_ACTIVE
        )


class TestLifecycleReadApi:
    def test_customer_reads_own_lifecycle(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        life.ensure_customer("cust_a", state=STATE_PENDING)
        client = TestClient(app)
        r = client.get("/api/lifecycle", headers=_auth(secret, "cust_a"))
        assert r.status_code == 200
        body = r.json()
        assert body["customer_id"] == "cust_a"
        assert body["lifecycle_state"] == STATE_PENDING
        assert body["sync_state"] == SYNC_CONNECTION_PENDING
        assert body["placement_allowed"] is False
        assert "balance_freshness" in body

    def test_customer_cannot_read_owner_lifecycle_via_query(
        self, app_bundle
    ) -> None:
        app, *_rest, secret, _settings = app_bundle
        client = TestClient(app)
        r = client.get(
            "/api/lifecycle?customer_id=owner",
            headers=_auth(secret, "cust_a"),
        )
        assert r.status_code == 403

    def test_admin_reads_any_lifecycle(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        svc._lifecycle.ensure_customer("cust_b", state=STATE_PAUSED)
        svc._lifecycle.set_flags("cust_b", connection_ready=True)
        client = TestClient(app)
        r = client.get(
            "/api/admin/customers/cust_b/lifecycle",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
        )
        assert r.status_code == 200
        assert r.json()["customer_id"] == "cust_b"
        assert r.json()["sync_state"] == SYNC_CONNECTED_PAUSED

    def test_customer_role_forbidden_on_admin_lifecycle(
        self, app_bundle
    ) -> None:
        app, *_rest, secret, _settings = app_bundle
        client = TestClient(app)
        r = client.get(
            "/api/admin/customers/owner/lifecycle",
            headers=_auth(secret, "cust_a"),
        )
        assert r.status_code == 403

    def test_localhost_lifecycle_is_owner_only(self, app_bundle) -> None:
        app, *_ = app_bundle
        client = TestClient(app)
        r = client.get("/api/lifecycle")
        assert r.status_code == 200
        assert r.json()["customer_id"] == "owner"
        assert r.headers.get("X-TT-Elite-Customer") == "owner"


class TestActivation:
    def test_each_rejection_reason(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        client = TestClient(app)

        cases = [
            (
                "act_1",
                dict(
                    connection_ready=True,
                    stake_reviewed=True,
                    guard_reviewed=True,
                ),
                STATE_PENDING,
                {"confirm": False},
                REJECT_CONFIRM_REQUIRED,
            ),
            (
                "act_2",
                dict(
                    connection_ready=False,
                    stake_reviewed=True,
                    guard_reviewed=True,
                ),
                STATE_PENDING,
                {"confirm": True},
                REJECT_CONNECTION_INCOMPLETE,
            ),
            (
                "act_3",
                dict(
                    connection_ready=True,
                    stake_reviewed=False,
                    guard_reviewed=True,
                ),
                STATE_PENDING,
                {"confirm": True},
                REJECT_STAKE_NOT_REVIEWED,
            ),
            (
                "act_4",
                dict(
                    connection_ready=True,
                    stake_reviewed=True,
                    guard_reviewed=False,
                ),
                STATE_PENDING,
                {"confirm": True},
                REJECT_GUARD_NOT_REVIEWED,
            ),
            ("act_5", {}, STATE_DISABLED, {"confirm": True}, REJECT_DISABLED),
            (
                "act_6",
                {},
                STATE_DISCONNECTED,
                {"confirm": True},
                REJECT_DISCONNECTED,
            ),
        ]
        for cid, flags, state, body, code in cases:
            life.ensure_customer(cid, state=state)
            if flags:
                life.set_flags(cid, **flags)
            if state in {STATE_DISABLED, STATE_DISCONNECTED}:
                life.set_state(cid, state)
            r = client.post(
                f"/api/admin/customers/{cid}/activate",
                headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
                json=body,
            )
            assert r.status_code == 400, (cid, r.status_code, r.text)
            detail = r.json()["detail"]
            if isinstance(detail, str):
                pytest.fail(f"{cid}: unexpected string detail {detail!r}")
            assert detail["rejection_code"] == code, cid

    def test_successful_activation_and_audit(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_ready(life, "act_ok")
        client = TestClient(app)
        r = client.post(
            "/api/admin/customers/act_ok/activate",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
            json={"confirm": True},
        )
        assert r.status_code == 200
        assert r.json()["state"] == STATE_ACTIVE
        assert r.json()["admin_activated"] is True
        assert r.json()["sync_state"] == SYNC_CONNECTED_ACTIVE

        # Already active → reject
        r2 = client.post(
            "/api/admin/customers/act_ok/activate",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
            json={"confirm": True},
        )
        assert r2.status_code == 400
        assert r2.json()["detail"]["rejection_code"] == REJECT_ALREADY_ACTIVE

        # Audit contains success + rejection
        audit = client.get(
            "/api/admin/audit?limit=50",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
        )
        assert audit.status_code == 200
        events = audit.json()["events"]
        activate_events = [
            e for e in events if e.get("event_type") == "admin.activate_customer"
        ]
        assert len(activate_events) >= 2
        outcomes = {
            (e.get("payload") or {}).get("outcome") for e in activate_events
        }
        assert "activated" in outcomes
        assert "rejected" in outcomes
        for e in activate_events:
            dump = json.dumps(e).lower()
            assert "bearer" not in dump
            assert "hmac" not in dump

    def test_reviews_endpoint_audited(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        svc._lifecycle.ensure_customer("rev_1", state=STATE_PENDING)
        client = TestClient(app)
        r = client.post(
            "/api/admin/customers/rev_1/reviews",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
            json={
                "connection_ready": True,
                "stake_reviewed": True,
                "guard_reviewed": True,
            },
        )
        assert r.status_code == 200
        assert r.json()["connection_ready"] is True
        assert r.json()["admin_activated"] is False
        assert r.json()["state"] == STATE_PENDING

        audit = client.get(
            "/api/admin/audit?limit=20",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
        )
        assert audit.status_code == 200
        types = {e["event_type"] for e in audit.json()["events"]}
        assert "admin.set_reviews" in types

    def test_customer_cannot_activate(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        _seed_ready(svc._lifecycle, "cust_a")
        client = TestClient(app)
        r = client.post(
            "/api/admin/customers/cust_a/activate",
            headers=_auth(secret, "cust_a"),
            json={"confirm": True},
        )
        assert r.status_code == 403


class TestNonOwnerIsolation:
    def test_non_owner_reads_only_own_summary_history_activity(
        self, app_bundle
    ) -> None:
        app, store, svc, secret, _settings = app_bundle
        # Seed distinct ledger rows under owner vs cust_a
        with customer_scope("owner"):
            svc.ledger.log_activity("owner-only-event", category="test")
            svc.ledger.record_open_ticket(
                "owner-ticket-1",
                booking_code="OWN001",
                total_odds=1.5,
                stake_ngn=100,
                legs=[{"selection": "Owner"}],
                mode="dry_run",
            )
        with customer_scope("cust_a"):
            svc.ledger.log_activity("cust-a-event", category="test")
            svc.ledger.record_open_ticket(
                "cust-a-ticket-1",
                booking_code="CSTA01",
                total_odds=1.6,
                stake_ngn=120,
                legs=[{"selection": "CustA"}],
                mode="dry_run",
            )

        client = TestClient(app)

        summary = client.get(
            "/api/summary", headers=_auth(secret, "cust_a")
        )
        assert summary.status_code == 200
        assert summary.json()["customer_id"] == "cust_a"
        tickets = summary.json().get("open_tickets") or []
        codes = {t.get("booking_code") for t in tickets}
        assert "CSTA01" in codes or any(
            t.get("ticket_id") == "cust-a-ticket-1" for t in tickets
        )
        assert "OWN001" not in codes

        hist = client.get(
            "/api/history", headers=_auth(secret, "cust_a")
        )
        assert hist.status_code == 200
        hist_dump = json.dumps(hist.json())
        assert "OWN001" not in hist_dump
        assert "owner-ticket-1" not in hist_dump

        act = client.get(
            "/api/activity", headers=_auth(secret, "cust_a")
        )
        assert act.status_code == 200
        texts = " ".join(
            str(i.get("message") or "") for i in (act.json().get("items") or [])
        )
        assert "cust-a-event" in texts
        assert "owner-only-event" not in texts

        # Spoof header to owner → 403
        r = client.get(
            "/api/summary",
            headers={
                **_auth(secret, "cust_a"),
                "X-TT-Elite-Customer": "owner",
            },
        )
        assert r.status_code == 403

    def test_owner_bearer_cannot_read_non_owner_without_admin(
        self, app_bundle
    ) -> None:
        app, store, svc, secret, _settings = app_bundle
        svc._lifecycle.ensure_customer("cust_b", state=STATE_PENDING)
        with customer_scope("cust_b"):
            svc.ledger.log_activity("secret-cust-b", category="test")
        owner_tok = store.token_for("owner")
        client = TestClient(app)
        # Owner local bearer is never admin — cannot use admin lifecycle.
        r = client.get(
            "/api/admin/customers/cust_b/lifecycle",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert r.status_code == 403
        # Owner /api/lifecycle is always owner data
        r2 = client.get(
            "/api/lifecycle",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert r2.status_code == 200
        assert r2.json()["customer_id"] == "owner"

    def test_cust_a_cannot_mutate_cust_b(
        self, app_bundle
    ) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_ready(life, "cust_b")
        client = TestClient(app)

        # Pause / activate / reviews are admin-only
        for path, body in (
            ("/api/admin/customers/cust_b/pause", None),
            ("/api/admin/customers/cust_b/activate", {"confirm": True}),
            (
                "/api/admin/customers/cust_b/reviews",
                {"stake_reviewed": True},
            ),
        ):
            headers = _auth(secret, "cust_a")
            if body is None:
                r = client.post(path, headers=headers)
            else:
                r = client.post(path, headers=headers, json=body)
            assert r.status_code == 403, path

        # Settle / settings with spoofed query customer_id
        r = client.put(
            "/api/settings?customer_id=cust_b",
            headers=_auth(secret, "cust_a"),
            json={"auto_scan_enabled": True},
        )
        assert r.status_code == 403

        # Place for another customer is impossible: place uses token scope.
        # Ensure cust_b stays pending/not activated by cust_a.
        row = life.get("cust_b")
        assert row is not None
        assert not bool(row.get("admin_activated"))

    def test_localhost_fallback_unchanged_owner_only(self, app_bundle) -> None:
        app, *_ = app_bundle
        client = TestClient(app)
        for path in (
            "/api/status",
            "/api/summary",
            "/api/history",
            "/api/activity",
            "/api/lifecycle",
        ):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.headers.get("X-TT-Elite-Customer") == "owner"
        # Admin still requires auth
        r = client.get("/api/admin/customers")
        assert r.status_code == 401


class TestPausedDisabledBlockAllPaths:
    def test_dashboard_place_blocked_when_paused(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        life.ensure_customer("cust_p", state=STATE_PAUSED)
        with customer_scope("cust_p"):
            svc._confirm_live = True
            svc.ledger.set_dashboard_setting("execution_mode", "live")
            svc.ledger.set_dashboard_setting("live_confirmed", "1")
            from tt_elite_bot.strategy import AccaTicket, CleanLeg, MatchCandidate

            match = MatchCandidate(
                match_id="m1",
                player_a="A",
                player_b="B",
                selection="A",
                odds=1.5,
                start_time="23:59",
            )
            ticket = AccaTicket(
                legs=[CleanLeg(match=match)],
                total_odds=1.5,
                stake_share=1.0,
                label="t",
            )
            svc._pending_accas["acca1"] = ticket
            svc._pending_stakes["acca1"] = 100.0
            resp = svc.place_bet("acca1", PlaceBetRequest(confirmed=True))
            assert resp.ok is False
            assert "paused" in (resp.message or "").lower()
            assert svc._is_live_auto_place() is False

    def test_runner_halts_when_disabled(self, tmp_settings: Settings) -> None:
        life = CustomerLifecycleStore(tmp_settings.sqlite_path)
        life.ensure_customer("owner", state=STATE_DISABLED)
        # Re-set owner to disabled (ensure may have been active).
        life.set_state("owner", STATE_DISABLED, reason="test")
        runner = Runner(tmp_settings, confirm_live=True)
        # Force live mode settings
        runner.ledger.set_dashboard_setting("execution_mode", "live")
        block = runner.assert_placement_lifecycle_allowed()
        assert block is not None
        assert "disabled" in block.lower()

    def test_activation_does_not_start_scan(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        _seed_ready(svc._lifecycle, "no_scan")
        client = TestClient(app)
        # Capture scan status before/after activate
        with customer_scope("no_scan"):
            before = svc.get_scan_status().phase
        r = client.post(
            "/api/admin/customers/no_scan/activate",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
            json={"confirm": True},
        )
        assert r.status_code == 200
        with customer_scope("no_scan"):
            after = svc.get_scan_status().phase
        assert before == after
