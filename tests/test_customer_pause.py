"""Customer-scoped POST /api/lifecycle/pause — auth, idempotency, placement.

No live SportyBet connection, bets, or second customer profile — mocks only.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_lifecycle import (
    STATE_ACTIVE,
    STATE_DISABLED,
    STATE_DISCONNECTED,
    STATE_PAUSED,
    STATE_PENDING,
    CustomerLifecycleStore,
    sanitize_pause_reason,
)
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.jwt_auth import (
    ROLE_ADMIN,
    ROLE_CUSTOMER,
    mint_auditor_token,
    mint_test_token,
)
from tt_elite_bot.runner import Runner
from tt_elite_bot.strategy import CleanLeg, MatchCandidate
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web import schemas as web_schemas
from tt_elite_bot.web.schemas import AccaOut, DashboardSettingsUpdate, PlaceBetRequest
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "cust_pause.db",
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
    jti: str | None = None,
) -> str:
    return mint_test_token(
        customer_id=customer_id,
        role=role,
        secret=secret,
        kid="k1",
        ttl_seconds=ttl,
        jti=jti,
    )


def _auth(
    secret: str,
    customer_id: str,
    *,
    role: str = ROLE_CUSTOMER,
    jti: str | None = None,
) -> dict:
    return {
        "Authorization": (
            f"Bearer {_tok(secret, customer_id, role=role, jti=jti)}"
        )
    }


def _seed_active(life: CustomerLifecycleStore, cid: str) -> None:
    life.ensure_customer(cid, state=STATE_PENDING)
    life.set_flags(
        cid,
        connection_ready=True,
        stake_reviewed=True,
        guard_reviewed=True,
    )
    ok, code, _ = life.activate_customer(cid, confirm=True)
    assert ok, code


class TestSanitizePauseReason:
    def test_truncates_and_strips_controls(self) -> None:
        raw = "ok\x00pause\nreason " + ("x" * 250)
        out = sanitize_pause_reason(raw)
        assert out is not None
        assert "\x00" not in out
        assert "\n" not in out
        assert len(out) <= 200
        assert out.startswith("ok pause reason")


class TestCustomerPauseAuth:
    def test_customer_pauses_own_only(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_active(life, "cust_a")
        _seed_active(life, "cust_b")
        client = TestClient(app)

        r = client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, "cust_a"),
            json={"confirm": True, "reason": "going offline"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["customer_id"] == "cust_a"
        assert body["lifecycle_state"] == STATE_PAUSED
        assert body["admin_activated"] is False
        assert body["placement_allowed"] is False
        assert body["pause_reason"] == "going offline"
        assert isinstance(body.get("audit_reference"), int)
        assert body["audit_reference"] > 0

        row_b = life.get("cust_b")
        assert row_b is not None
        assert row_b["state"] == STATE_ACTIVE
        assert int(row_b["admin_activated"]) == 1

    def test_customer_a_cannot_pause_b_via_admin_path(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        _seed_active(svc._lifecycle, "cust_b")
        client = TestClient(app)
        r = client.post(
            "/api/admin/customers/cust_b/pause",
            headers=_auth(secret, "cust_a"),
        )
        assert r.status_code == 403
        assert svc._lifecycle.get("cust_b")["state"] == STATE_ACTIVE

    def test_body_spoofed_customer_id_ignored(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_active(life, "cust_a")
        _seed_active(life, "cust_b")
        client = TestClient(app)
        r = client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, "cust_a"),
            json={
                "confirm": True,
                "customer_id": "cust_b",
                "reason": "spoof body",
            },
        )
        assert r.status_code == 200
        assert r.json()["customer_id"] == "cust_a"
        assert life.get("cust_a")["state"] == STATE_PAUSED
        assert life.get("cust_b")["state"] == STATE_ACTIVE

    def test_query_spoof_rejected(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        _seed_active(svc._lifecycle, "cust_a")
        client = TestClient(app)
        r = client.post(
            "/api/lifecycle/pause?customer_id=cust_b",
            headers=_auth(secret, "cust_a"),
            json={"confirm": True},
        )
        assert r.status_code == 403
        assert svc._lifecycle.get("cust_a")["state"] == STATE_ACTIVE

    def test_confirm_required_no_change(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        _seed_active(svc._lifecycle, "cust_c")
        client = TestClient(app)
        r = client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, "cust_c"),
            json={"confirm": False},
        )
        assert r.status_code == 400
        assert svc._lifecycle.get("cust_c")["state"] == STATE_ACTIVE
        audits = svc.ledger.list_audit_events(
            customer_id="cust_c", event_type="customer.pause"
        )
        assert audits == []

    def test_auditor_refused(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        client = TestClient(app)
        tok = mint_auditor_token(secret=secret, kid="k1")
        r = client.post(
            "/api/lifecycle/pause",
            headers={"Authorization": f"Bearer {tok}"},
            json={"confirm": True},
        )
        assert r.status_code == 403

    def test_admin_jwt_pauses_own_context_only(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_active(life, "admin_self")
        _seed_active(life, "other_cust")
        client = TestClient(app)
        r = client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, "admin_self", role=ROLE_ADMIN),
            json={"confirm": True, "reason": "admin self pause"},
        )
        assert r.status_code == 200
        assert r.json()["customer_id"] == "admin_self"
        assert life.get("admin_self")["state"] == STATE_PAUSED
        assert life.get("other_cust")["state"] == STATE_ACTIVE

    def test_owner_bearer_can_pause(self, app_bundle) -> None:
        app, store, svc, _secret, _settings = app_bundle
        life = svc._lifecycle
        life.ensure_customer(OWNER_CUSTOMER_ID, state=STATE_ACTIVE)
        life.set_flags(
            OWNER_CUSTOMER_ID,
            connection_ready=True,
            stake_reviewed=True,
            guard_reviewed=True,
            admin_activated=True,
        )
        owner_tok = store.token_for(OWNER_CUSTOMER_ID) or store.ensure_owner_token()
        client = TestClient(app)
        r = client.post(
            "/api/lifecycle/pause",
            headers={"Authorization": f"Bearer {owner_tok}"},
            json={"confirm": True},
        )
        assert r.status_code == 200
        assert r.json()["customer_id"] == OWNER_CUSTOMER_ID
        assert life.get(OWNER_CUSTOMER_ID)["state"] == STATE_PAUSED


class TestCustomerPauseIdempotencyAndAudit:
    def test_idempotent_paused_disabled_disconnected(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        client = TestClient(app)
        for cid, state in (
            ("id_paused", STATE_PAUSED),
            ("id_disabled", STATE_DISABLED),
            ("id_disc", STATE_DISCONNECTED),
        ):
            life.ensure_customer(cid, state=state)
            life.set_flags(cid, connection_ready=True, admin_activated=False)
            before = dict(life.get(cid) or {})
            r = client.post(
                "/api/lifecycle/pause",
                headers=_auth(secret, cid),
                json={"confirm": True, "reason": "again"},
            )
            assert r.status_code == 200, cid
            body = r.json()
            assert body["lifecycle_state"] == state
            assert body["admin_activated"] is False
            after = life.get(cid)
            assert after is not None
            assert after["state"] == before["state"]
            # Disabled/disconnected must not be rewritten to paused.
            assert after["state"] == state

    def test_audit_event_has_actor_jti_no_secrets(self, app_bundle) -> None:
        app, store, svc, secret, _settings = app_bundle
        _seed_active(svc._lifecycle, "aud_cust")
        jti = "pause-jti-unique-001"
        client = TestClient(app)
        r = client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, "aud_cust", jti=jti),
            json={"confirm": True, "reason": "audit me"},
        )
        assert r.status_code == 200
        ref = r.json()["audit_reference"]
        events = svc.ledger.list_audit_events(
            customer_id="aud_cust", event_type="customer.pause", limit=10
        )
        assert len(events) == 1
        ev = events[0]
        assert ev["id"] == ref
        payload = ev["payload"]
        assert payload.get("actor") == "customer"
        assert payload.get("customer_id") == "aud_cust"
        assert payload.get("jti") == jti
        blob = json.dumps(ev)
        owner_tok = store.token_for(OWNER_CUSTOMER_ID) or ""
        assert "Bearer" not in blob
        if owner_tok:
            assert owner_tok not in blob
        assert secret not in blob


class TestPauseBlocksPlacementPaths:
    def test_dashboard_manual_place_blocked(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_active(life, "place_cust")
        client = TestClient(app)
        assert (
            client.post(
                "/api/lifecycle/pause",
                headers=_auth(secret, "place_cust"),
                json={"confirm": True},
            ).status_code
            == 200
        )
        with customer_scope("place_cust"):
            svc._confirm_live = True
            svc.ledger.set_dashboard_setting("execution_mode", "live")
            svc.ledger.set_dashboard_setting("live_confirmed", "1")
            from tt_elite_bot.strategy import AccaTicket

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

    def test_test_single_blocked(self, app_bundle) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        _seed_active(life, "ts_cust")
        client = TestClient(app)
        client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, "ts_cust"),
            json={"confirm": True},
        )
        with customer_scope("ts_cust"):
            svc._confirm_live = True
            svc.ledger.set_dashboard_setting("execution_mode", "live")
            svc.ledger.set_dashboard_setting("live_confirmed", "1")
            resp = svc.place_test_single(
                web_schemas.TestSingleRequest(stake_ngn=100.0)
            )
            assert resp.ok is False
            assert "paused" in (resp.message or "").lower()

    def test_runner_live_path_blocked(self, tmp_settings: Settings) -> None:
        life = CustomerLifecycleStore(tmp_settings.sqlite_path)
        life.ensure_customer(OWNER_CUSTOMER_ID, state=STATE_ACTIVE)
        life.set_flags(
            OWNER_CUSTOMER_ID,
            connection_ready=True,
            stake_reviewed=True,
            guard_reviewed=True,
            admin_activated=True,
        )
        life.pause_customer(
            OWNER_CUSTOMER_ID, reason="customer pause", idempotent=True
        )
        runner = Runner(tmp_settings, confirm_live=True)
        runner.ledger.set_dashboard_setting("execution_mode", "live")
        block = runner.assert_placement_lifecycle_allowed()
        assert block is not None
        assert "paused" in block.lower()

    def test_auto_place_loop_stops_mid_scan(
        self, app_bundle, monkeypatch
    ) -> None:
        from tt_elite_bot.balance_guard import BalancePlacementDecision
        from tt_elite_bot.strategy import AccaTicket, BET_TYPE_SINGLE

        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        # Owner is seeded active on migrate; ensure flags without re-activate.
        life.ensure_customer(OWNER_CUSTOMER_ID, state=STATE_ACTIVE)
        life.set_flags(
            OWNER_CUSTOMER_ID,
            connection_ready=True,
            stake_reviewed=True,
            guard_reviewed=True,
            admin_activated=True,
        )
        client = TestClient(app)

        def _ticket(i: int) -> AccaTicket:
            match = MatchCandidate(
                match_id=f"m{i}",
                player_a=f"A{i}",
                player_b=f"B{i}",
                selection=f"A{i}",
                odds=1.55,
                start_time=(
                    datetime.now(timezone.utc) + timedelta(hours=3)
                ).isoformat(),
                game_id=f"g{i}",
            )
            leg = CleanLeg(match=match, reason="test", h2h_strong=True)
            return AccaTicket(
                legs=[leg],
                total_odds=1.55,
                stake_share=1.0,
                label=f"single-{i}",
            )

        singles = [_ticket(1), _ticket(2)]
        place_calls: list[str] = []

        def fake_rebuild(
            clean_legs,
            settings,
            *,
            exclude_keys,
            failed_combo_sigs=None,
            now=None,
            bet_type=None,
        ):
            if (bet_type or "").strip().lower() == BET_TYPE_SINGLE:
                left = [
                    t
                    for t in singles
                    if t.label not in place_calls
                    and all(
                        leg.match_key not in exclude_keys for leg in t.legs
                    )
                ]
                return left, list(clean_legs), exclude_keys
            return [], list(clean_legs), exclude_keys

        def fake_process(*, ticket, **_kwargs):
            place_calls.append(ticket.label)
            if len(place_calls) == 1:
                # Customer pause mid-scan via the real endpoint path.
                assert (
                    client.post(
                        "/api/lifecycle/pause",
                        headers=_auth(secret, OWNER_CUSTOMER_ID),
                        json={"confirm": True, "reason": "mid-scan"},
                    ).status_code
                    == 200
                )
            out = AccaOut(
                id=f"id-{ticket.label}",
                label=ticket.label,
                total_odds=ticket.total_odds,
                stake_ngn=100.0,
                stake_share=1.0,
                legs=[],
                bet_type="single",
                placed=True,
                ticket_id=f"t-{ticket.label}",
                place_mode="live",
                place_message="ok",
            )
            return out, {}

        monkeypatch.setattr(
            "tt_elite_bot.web.service.rebuild_tickets", fake_rebuild
        )
        monkeypatch.setattr(svc, "_process_qualify_ticket", fake_process)
        monkeypatch.setattr(
            svc,
            "_ensure_verified_balance_for_placement",
            lambda **_k: BalancePlacementDecision(
                allowed=True,
                needs_refresh=False,
                code="",
                customer_reason="",
                admin_reason="",
                freshness="fresh",
                display_balance_ngn=10_000.0,
                verified_balance_ngn=10_000.0,
            ),
        )

        with customer_scope(OWNER_CUSTOMER_ID):
            svc._confirm_live = True
            svc.ledger.set_dashboard_setting("execution_mode", "live")
            svc.ledger.set_dashboard_setting("live_confirmed", "1")
            driver = MagicMock()
            driver.read_balance_and_bets.return_value = MagicMock(
                available_ngn=10_000.0,
                open_bets=0,
                raw_text="10000",
                readable=True,
                verified=True,
                read_error=None,
            )
            guards = MagicMock()
            guards.check_kill_switch.return_value = MagicMock(
                allowed=True, reasons=[]
            )
            settings = svc.effective_settings().model_copy(
                update={"place_clean_singles": True, "min_acca_odds": 99.0}
            )
            _accas, _pending, _stakes, _codes, status, reason = (
                svc._live_rebuild_place_loop(
                    driver=driver,
                    guards=guards,
                    settings=settings,
                    clean_legs=[singles[0].legs[0], singles[1].legs[0]],
                    balance_ngn=10_000.0,
                    open_bet_keys=set(),
                    booking_codes=[],
                )
            )
            assert place_calls == ["single-1"]
            assert "paused" in reason.lower()
            assert status == "QUALIFY"


class TestPauseNotReactivatedExceptAdminActivate:
    def test_reviews_settings_reconnect_do_not_reactivate(
        self, app_bundle
    ) -> None:
        app, _store, svc, secret, _settings = app_bundle
        life = svc._lifecycle
        cid = "no_react"
        _seed_active(life, cid)
        client = TestClient(app)
        paused = client.post(
            "/api/lifecycle/pause",
            headers=_auth(secret, cid),
            json={"confirm": True, "reason": "stop"},
        )
        assert paused.status_code == 200
        assert paused.json()["lifecycle_state"] == STATE_PAUSED

        # Review flags (admin) must not clear pause.
        rev = client.post(
            f"/api/admin/customers/{cid}/reviews",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
            json={
                "connection_ready": True,
                "stake_reviewed": True,
                "guard_reviewed": True,
            },
        )
        assert rev.status_code == 200
        assert life.get(cid)["state"] == STATE_PAUSED
        assert int(life.get(cid)["admin_activated"]) == 0

        # Settings change under customer scope must not reactivate.
        with customer_scope(cid):
            svc.update_settings(
                DashboardSettingsUpdate(auto_scan_enabled=True)
            )
            ok, reasons = svc.evaluate_placement_allowed(cid)
            assert ok is False
            assert any("paused" in r.lower() for r in reasons)

        # "Reconnect" flag flip alone must not reactivate.
        life.set_flags(cid, connection_ready=True)
        assert life.get(cid)["state"] == STATE_PAUSED
        assert int(life.get(cid)["admin_activated"]) == 0

        # Only admin activate restores.
        act = client.post(
            f"/api/admin/customers/{cid}/activate",
            headers=_auth(secret, "admin_op", role=ROLE_ADMIN),
            json={"confirm": True},
        )
        assert act.status_code == 200
        assert act.json()["state"] == STATE_ACTIVE
        assert act.json()["admin_activated"] is True
