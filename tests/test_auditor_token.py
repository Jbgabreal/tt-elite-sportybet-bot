"""Auditor JWT role: allow/deny matrix, TTL, jti replay, CLI, settle audit.

No live SportyBet / placement — mocks only.
"""

from __future__ import annotations

import io
import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.auditor_token import main as auditor_cli_main
from tt_elite_bot.auditor_token import mint_auditor_jwt_for_engine
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.jwt_auth import (
    AUDITOR_TOKEN_TTL_SECONDS,
    ROLE_AUDITOR,
    ROLE_CUSTOMER,
    mint_auditor_token,
    mint_test_token,
)
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import MessageOut
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "auditor.db",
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


def _auditor(secret: str, **kwargs: Any) -> str:
    return mint_auditor_token(secret=secret, kid="k1", **kwargs)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# Exact allowlist from requirements (+ leg-stats as outcomes-adjacent read).
AUDITOR_ALLOW: list[tuple[str, str]] = [
    ("GET", "/api/status"),
    ("GET", "/api/summary"),
    ("GET", "/api/history"),
    ("GET", "/api/activity"),
    ("GET", "/api/lifecycle"),
    ("GET", "/api/leg-stats"),
    ("POST", "/api/outcomes/settle"),
]

AUDITOR_DENY: list[tuple[str, str, dict | None]] = [
    ("GET", "/api/settings", None),
    ("PUT", "/api/settings", {"auto_scan_enabled": False}),
    ("POST", "/api/scan", None),
    ("GET", "/api/scan/status", None),
    ("GET", "/api/scan/result", None),
    ("POST", "/api/login", None),
    ("POST", "/api/refresh", None),
    ("POST", "/api/accas/x/place", {"confirmed": True}),
    ("POST", "/api/test-single", {"stake_ngn": 100}),
    ("POST", "/api/kill-switch/reset", None),
    ("POST", "/api/telegram/test", None),
    ("POST", "/api/tickets/t1/settle", {"result": "won"}),
    ("GET", "/api/admin/customers", None),
    ("GET", "/api/admin/customers/owner", None),
    ("GET", "/api/admin/customers/owner/lifecycle", None),
    ("POST", "/api/admin/customers/owner/pause", None),
    ("POST", "/api/admin/customers/owner/reviews", {"stake_reviewed": True}),
    ("POST", "/api/admin/customers/owner/activate", {"confirm": True}),
    ("POST", "/api/lifecycle/pause", {"confirm": True}),
    ("GET", "/api/admin/audit", None),
]


class TestAuditorAllowDenyMatrix:
    def test_allowed_reads_and_settle(self, app_bundle, monkeypatch) -> None:
        app, _store, svc, secret, _settings = app_bundle
        client = TestClient(app)
        monkeypatch.setattr(
            svc,
            "settle_outcomes",
            lambda: MessageOut(ok=True, message="Settled sportybet_tickets=0"),
        )
        for method, path in AUDITOR_ALLOW:
            tok = _auditor(secret)
            if method == "GET":
                r = client.get(path, headers=_auth(tok))
            else:
                r = client.post(path, headers=_auth(tok))
            assert r.status_code == 200, f"{method} {path} -> {r.status_code}"
            assert r.headers.get("X-TT-Elite-Customer") == OWNER_CUSTOMER_ID

    def test_denied_routes_403(self, app_bundle) -> None:
        app, *_rest, secret, _settings = app_bundle
        client = TestClient(app)
        for method, path, body in AUDITOR_DENY:
            tok = _auditor(secret)
            headers = _auth(tok)
            if method == "GET":
                r = client.get(path, headers=headers)
            elif method == "PUT":
                r = client.put(path, headers=headers, json=body or {})
            else:
                r = client.post(path, headers=headers, json=body)
            assert r.status_code == 403, f"{method} {path} -> {r.status_code}"

    def test_non_owner_auditor_customer_id_403(self, app_bundle) -> None:
        app, *_rest, secret, _settings = app_bundle
        tok = mint_auditor_token(
            secret=secret, kid="k1", customer_id="cust_a"
        )
        client = TestClient(app)
        r = client.get("/api/status", headers=_auth(tok))
        assert r.status_code == 403


class TestAuditorTokenSecurity:
    def test_expired_401(self, app_bundle) -> None:
        app, *_rest, secret, _settings = app_bundle
        tok = mint_auditor_token(
            secret=secret,
            kid="k1",
            ttl_seconds=1,
            iat=int(time.time()) - 120,
        )
        client = TestClient(app)
        r = client.get("/api/status", headers=_auth(tok))
        assert r.status_code == 401

    def test_auditor_lifetime_over_300s_rejected_at_verify(
        self, app_bundle
    ) -> None:
        """Verify enforces 300s even if mint bypasses the auditor clamp."""
        app, *_rest, secret, _settings = app_bundle
        # Bypass mint_auditor_token's clamp — mint_test_token allows 600s.
        tok = mint_test_token(
            customer_id=OWNER_CUSTOMER_ID,
            role=ROLE_AUDITOR,
            secret=secret,
            kid="k1",
            ttl_seconds=600,
        )
        client = TestClient(app)
        r = client.get("/api/status", headers=_auth(tok))
        assert r.status_code == 401
        assert "lifetime" in (r.json().get("detail") or "").lower()

    def test_jti_replay_401(self, app_bundle) -> None:
        app, *_rest, secret, _settings = app_bundle
        tok = _auditor(secret, jti="auditor-replay-1")
        client = TestClient(app)
        assert client.get("/api/status", headers=_auth(tok)).status_code == 200
        assert client.get("/api/status", headers=_auth(tok)).status_code == 401

    def test_wrong_signature_401(self, app_bundle) -> None:
        app, *_ = app_bundle
        tok = mint_auditor_token(
            secret="wrong-secret-key-not-configured!!!!", kid="k1"
        )
        client = TestClient(app)
        r = client.get("/api/status", headers=_auth(tok))
        assert r.status_code == 401

    def test_customer_role_still_cannot_use_auditor_only_semantics(
        self, app_bundle
    ) -> None:
        """Customer JWT on settle is allowed (owner/customer scope); not 403."""
        app, *_rest, secret, _settings = app_bundle
        tok = mint_test_token(
            customer_id=OWNER_CUSTOMER_ID,
            role=ROLE_CUSTOMER,
            secret=secret,
            kid="k1",
        )
        client = TestClient(app)
        # Customer may call settle; we only assert auth is not auditor-deny.
        # Mock to avoid browser.
        app.state.service.settle_outcomes = (  # type: ignore[method-assign]
            lambda: MessageOut(ok=True, message="ok")
        )
        r = client.post("/api/outcomes/settle", headers=_auth(tok))
        assert r.status_code == 200

    def test_token_never_appears_in_logs(
        self, app_bundle, caplog
    ) -> None:
        app, _store, svc, secret, _settings = app_bundle
        tok = _auditor(secret)
        client = TestClient(app)
        with caplog.at_level(logging.DEBUG):
            r = client.get("/api/status", headers=_auth(tok))
        assert r.status_code == 200
        blob = " ".join(rec.getMessage() for rec in caplog.records)
        assert tok not in blob
        # Activity log must not store the JWT either.
        with customer_scope(OWNER_CUSTOMER_ID):
            for row in svc.ledger.list_activity(limit=50):
                assert tok not in json.dumps(row)


class TestAuditorSettleAudit:
    def test_settle_records_actor_and_jti_not_token(
        self, app_bundle, monkeypatch
    ) -> None:
        app, _store, svc, secret, _settings = app_bundle
        jti = "auditor-settle-jti-9"
        tok = _auditor(secret, jti=jti)
        monkeypatch.setattr(
            svc,
            "settle_outcomes",
            lambda: MessageOut(ok=True, message="Settled sportybet_tickets=0"),
        )
        client = TestClient(app)
        r = client.post("/api/outcomes/settle", headers=_auth(tok))
        assert r.status_code == 200
        assert r.json()["ok"] is True

        with customer_scope(OWNER_CUSTOMER_ID):
            events = svc.ledger.list_audit_events(
                customer_id=OWNER_CUSTOMER_ID, limit=20
            )
        settle_events = [
            e
            for e in events
            if e.get("event_type") == "auditor.outcomes_settle"
        ]
        assert len(settle_events) == 1
        payload = settle_events[0].get("payload") or {}
        assert payload.get("actor") == "auditor"
        assert payload.get("jti") == jti
        assert payload.get("role") == ROLE_AUDITOR
        dump = json.dumps(settle_events[0]).lower()
        assert "bearer" not in dump
        assert tok.lower() not in dump
        assert "hmac" not in dump


class TestAuditorCli:
    def test_cli_stdout_is_raw_jwt(
        self, tmp_settings: Settings, jwt_secret: str, monkeypatch
    ) -> None:
        monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": jwt_secret}))
        monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
        buf = io.StringIO()
        err = io.StringIO()
        code = auditor_cli_main(
            ["--sqlite-path", str(tmp_settings.sqlite_path)],
            stdout=buf,
        )
        assert code == 0
        out = buf.getvalue().strip()
        assert out.count(".") == 2
        assert "\n" not in out
        # Usable against a verifier with same secret.
        from tt_elite_bot.jwt_auth import WagerlyTokenVerifier

        v = WagerlyTokenVerifier(keys={"k1": jwt_secret})
        verified = v.verify(out)
        assert verified.role == ROLE_AUDITOR
        assert verified.customer_id == OWNER_CUSTOMER_ID
        assert verified.claims["exp"] - verified.claims["iat"] <= (
            AUDITOR_TOKEN_TTL_SECONDS
        )

    def test_mint_helper_matches_cli(
        self, tmp_settings: Settings, jwt_secret: str, monkeypatch
    ) -> None:
        monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": jwt_secret}))
        monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
        tok = mint_auditor_jwt_for_engine(sqlite_path=tmp_settings.sqlite_path)
        assert tok.count(".") == 2

    def test_cli_missing_keys_stderr_only(
        self, tmp_settings: Settings, monkeypatch, capsys
    ) -> None:
        monkeypatch.delenv("WAGERLY_JWT_KEYS", raising=False)
        monkeypatch.delenv("WAGERLY_JWT_KID", raising=False)
        # No secrets file next to empty tmp db dir.
        code = auditor_cli_main(
            ["--sqlite-path", str(tmp_settings.sqlite_path)]
        )
        assert code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "auditor_token:" in captured.err


class TestLocalhostFallbackUnchanged:
    def test_localhost_get_still_works_without_auditor(
        self, app_bundle
    ) -> None:
        app, *_ = app_bundle
        client = TestClient(app)
        r = client.get("/api/status")
        assert r.status_code == 200
        assert r.headers.get("X-TT-Elite-Customer") == OWNER_CUSTOMER_ID

    def test_localhost_settle_still_requires_bearer(
        self, app_bundle
    ) -> None:
        app, *_ = app_bundle
        client = TestClient(app)
        r = client.post("/api/outcomes/settle")
        assert r.status_code == 401
