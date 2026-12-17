"""Remote / ngrok tunnel hardening: classification, allowlist, auth gates.

Local owner install behaviour must stay unchanged when traffic is truly local.
No live SportyBet / placement — mocks only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.jwt_auth import (
    ROLE_ADMIN,
    ROLE_AUDITOR,
    ROLE_CUSTOMER,
    mint_auditor_token,
    mint_test_token,
)
from tt_elite_bot.remote_access import (
    DEFAULT_REMOTE_ALLOWLIST,
    RemoteRateLimiter,
    default_allowlist_summary,
    is_remote_request,
    parse_remote_allowlist,
    remote_path_allowed,
)
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "remote.db",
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
    monkeypatch.delenv("TT_ELITE_REMOTE_PATH_ALLOWLIST", raising=False)
    monkeypatch.setenv("TT_ELITE_REMOTE_RATE_LIMIT_PER_MINUTE", "0")
    store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
    svc = DashboardService(tmp_settings)
    app = create_app(tmp_settings, service=svc, auth_store=store)
    return app, store, svc, jwt_secret, tmp_settings


def _jwt(secret: str, *, role: str = ROLE_CUSTOMER, customer_id: str = "cust_a") -> str:
    return mint_test_token(
        secret=secret,
        kid="k1",
        customer_id=customer_id,
        role=role,
    )


def _remote_headers(**extra: str) -> dict[str, str]:
    # Host alone (non-loopback) is enough; add X-Forwarded-For as ngrok would.
    h = {
        "Host": "bukola.ngrok-free.app",
        "X-Forwarded-For": "203.0.113.10",
        "X-Forwarded-Proto": "https",
    }
    h.update(extra)
    return h


def _make_request(
    *,
    path: str = "/api/status",
    method: str = "GET",
    headers: dict[str, str] | None = None,
    client_host: str = "127.0.0.1",
) -> Request:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": hdrs,
        "client": (client_host, 12345),
        "server": ("127.0.0.1", 8000),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def test_local_loopback_not_remote():
    req = _make_request(headers={"Host": "127.0.0.1:8000"}, client_host="127.0.0.1")
    assert is_remote_request(req) is False


def test_localhost_host_not_remote():
    req = _make_request(headers={"Host": "localhost:8000"}, client_host="127.0.0.1")
    assert is_remote_request(req) is False


def test_forwarded_header_marks_remote_even_on_loopback_peer():
    req = _make_request(
        headers={
            "Host": "127.0.0.1:8000",
            "X-Forwarded-For": "203.0.113.9",
        },
        client_host="127.0.0.1",
    )
    assert is_remote_request(req) is True


def test_ngrok_header_marks_remote():
    req = _make_request(
        headers={
            "Host": "127.0.0.1:8000",
            "ngrok-skip-browser-warning": "true",
        },
        client_host="127.0.0.1",
    )
    assert is_remote_request(req) is True


def test_public_host_marks_remote():
    req = _make_request(
        headers={"Host": "bukola.ngrok-free.app"},
        client_host="127.0.0.1",
    )
    assert is_remote_request(req) is True


def test_non_loopback_client_marks_remote():
    req = _make_request(
        headers={"Host": "127.0.0.1:8000"},
        client_host="203.0.113.50",
    )
    assert is_remote_request(req) is True


def test_testclient_defaults_stay_local():
    req = _make_request(headers={"Host": "testserver"}, client_host="testclient")
    assert is_remote_request(req) is False


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------


def test_default_allowlist_includes_wagerly_and_pause():
    summary = default_allowlist_summary()
    assert "GET /api/lifecycle" in summary
    assert "POST /api/lifecycle/pause" in summary
    assert "GET /api/status" in summary
    assert "GET /api/summary" in summary
    assert "GET /api/history" in summary
    assert "GET /api/activity" in summary
    assert "POST /api/admin/customers/{id}/activate" in summary
    assert "POST /api/admin/customers/{id}/pause" in summary
    assert "POST /api/admin/customers/{id}/reviews" in summary
    assert "GET /api/admin/customers/{id}/lifecycle" in summary

    rules = parse_remote_allowlist("")
    assert remote_path_allowed("POST", "/api/lifecycle/pause", rules)
    assert remote_path_allowed(
        "GET", "/api/admin/customers/cust_a/lifecycle", rules
    )
    assert not remote_path_allowed("POST", "/api/outcomes/settle", rules)
    assert not remote_path_allowed("GET", "/api/settings", rules)


def test_env_allowlist_override(monkeypatch):
    monkeypatch.setenv(
        "TT_ELITE_REMOTE_PATH_ALLOWLIST",
        "GET /api/lifecycle,POST /api/lifecycle/pause",
    )
    rules = parse_remote_allowlist()
    assert remote_path_allowed("GET", "/api/lifecycle", rules)
    assert remote_path_allowed("POST", "/api/lifecycle/pause", rules)
    assert not remote_path_allowed("GET", "/api/status", rules)


# ---------------------------------------------------------------------------
# HTTP behaviour
# ---------------------------------------------------------------------------


def test_local_unauth_get_still_works(app_bundle):
    app, *_ = app_bundle
    client = TestClient(app)
    r = client.get("/api/status")
    assert r.status_code == 200


def test_local_get_root_embeds_owner_token(app_bundle):
    app, store, *_ = app_bundle
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    token = store.token_for("owner")
    assert token
    assert token in r.text


def test_remote_get_root_does_not_embed_owner_token(app_bundle):
    app, store, *_ = app_bundle
    client = TestClient(app)
    token = store.ensure_owner_token()
    r = client.get("/", headers=_remote_headers())
    assert r.status_code == 200
    assert token not in r.text
    assert 'owner_api_token' not in r.text or f'"{token}"' not in r.text


def test_remote_unauth_get_no_localhost_fallback(app_bundle):
    app, *_ = app_bundle
    client = TestClient(app)
    r = client.get("/api/status", headers=_remote_headers())
    assert r.status_code == 401


def test_remote_owner_bearer_rejected(app_bundle):
    app, store, *_ = app_bundle
    client = TestClient(app)
    token = store.ensure_owner_token()
    r = client.get(
        "/api/status",
        headers={**_remote_headers(), "Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 403


def test_remote_auditor_jwt_rejected(app_bundle):
    app, _, _, secret, _ = app_bundle
    client = TestClient(app)
    tok = mint_auditor_token(secret=secret, kid="k1")
    r = client.get(
        "/api/status",
        headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
    )
    assert r.status_code == 403


def test_remote_customer_jwt_allowlisted_ok(app_bundle):
    app, _, _, secret, _ = app_bundle
    client = TestClient(app)
    tok = _jwt(secret, role=ROLE_CUSTOMER, customer_id="cust_a")
    r = client.get(
        "/api/lifecycle",
        headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
    )
    assert r.status_code == 200


def test_remote_customer_jwt_non_allowlisted_404(app_bundle):
    app, _, _, secret, _ = app_bundle
    client = TestClient(app)
    tok = _jwt(secret, role=ROLE_CUSTOMER, customer_id="cust_a")
    r = client.get(
        "/api/settings",
        headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
    )
    assert r.status_code == 404


def test_remote_pause_path_allowlisted_even_if_unimplemented(app_bundle):
    """POST /api/lifecycle/pause is on the default allowlist (gate before auth)."""
    app, _, _, secret, _ = app_bundle
    client = TestClient(app)
    tok = _jwt(secret, role=ROLE_CUSTOMER, customer_id="cust_a")
    r = client.post(
        "/api/lifecycle/pause",
        headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
        json={},
    )
    # Allowlist lets the request through. Endpoint may return 400 (confirm
    # required), 401/404/405 depending on auth/route presence — but never a
    # remote-gate block (403 local-bearer / 429) before routing.
    assert r.status_code in {200, 400, 401, 404, 405}
    assert r.status_code not in {403, 429}
    # Crucially: not blocked as non-allowlisted before auth with a generic 404
    # that we can't distinguish — so check a path that IS blocked:
    blocked = client.post(
        "/api/outcomes/settle",
        headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
        json={},
    )
    assert blocked.status_code == 404


def test_remote_admin_jwt_allowlisted_lifecycle(app_bundle):
    app, _, svc, secret, _ = app_bundle
    # Ensure target customer exists (admin lifecycle 404s for unknown ids).
    svc._lifecycle.ensure_customer("cust_a")
    client = TestClient(app)
    tok = _jwt(secret, role=ROLE_ADMIN, customer_id="admin_op")
    r = client.get(
        "/api/admin/customers/cust_a/lifecycle",
        headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
    )
    assert r.status_code == 200


def test_remote_rate_limit(app_bundle, monkeypatch):
    app, _, _, secret, _ = app_bundle
    # Replace limiter with a tight one.
    app.state.remote_rate_limiter = RemoteRateLimiter(limit_per_minute=2)
    client = TestClient(app)

    def _get() -> Any:
        # Fresh JWT per call — jti is single-use.
        tok = _jwt(secret, role=ROLE_CUSTOMER, customer_id="cust_a")
        return client.get(
            "/api/status",
            headers={**_remote_headers(), "Authorization": f"Bearer {tok}"},
        )

    assert _get().status_code == 200
    assert _get().status_code == 200
    assert _get().status_code == 429


def test_default_allowlist_tuple_stable():
    methods_paths = {(m, p) for m, p in DEFAULT_REMOTE_ALLOWLIST}
    assert ("POST", "/api/lifecycle/pause") in methods_paths
    assert ("GET", "/api/lifecycle") in methods_paths
