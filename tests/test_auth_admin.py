"""Wagerly JWT auth, admin routes, lifecycle gates, secret redaction."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, AuthStoreError, auth_store_path
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.customer_lifecycle import (
    STATE_ACTIVE,
    STATE_DISABLED,
    STATE_DISCONNECTED,
    STATE_PAUSED,
    STATE_PENDING,
    CustomerLifecycleStore,
)
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.jwt_auth import (
    ROLE_ADMIN,
    ROLE_CUSTOMER,
    WagerlyTokenVerifier,
    mint_test_token,
)
from tt_elite_bot.secrets_redact import redact_secrets, refuse_secret_leak
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import PlaceBetRequest
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    # Empty Telegram token so background poller does not long-poll in tests.
    return load_settings(
        sqlite_path=tmp_path / "auth.db",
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
def app_with_jwt(tmp_settings: Settings, jwt_secret: str, monkeypatch):
    monkeypatch.setenv(
        "WAGERLY_JWT_KEYS", json.dumps({"k1": jwt_secret})
    )
    monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
    monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
    store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
    svc = DashboardService(tmp_settings)
    app = create_app(tmp_settings, service=svc, auth_store=store)
    return app, store, svc, jwt_secret


def _customer_token(
    secret: str,
    customer_id: str = "cust_a",
    *,
    role: str = ROLE_CUSTOMER,
    ttl: int = 300,
    jti: str | None = None,
    issuer: str = "wagerly",
    audience: str = "tt-elite-engine",
    kid: str = "k1",
) -> str:
    return mint_test_token(
        customer_id=customer_id,
        role=role,
        secret=secret,
        kid=kid,
        issuer=issuer,
        audience=audience,
        ttl_seconds=ttl,
        jti=jti,
    )


class TestJwtAuth:
    def test_valid_customer_token_succeeds(self, app_with_jwt) -> None:
        app, _store, _svc, secret = app_with_jwt
        tok = _customer_token(secret, "cust_a")
        client = TestClient(app)
        r = client.get(
            "/api/summary",
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 200
        assert r.json()["customer_id"] == "cust_a"

    def test_missing_token_on_write_401(self, app_with_jwt) -> None:
        app, *_ = app_with_jwt
        client = TestClient(app)
        r = client.put("/api/settings", json={"auto_scan_enabled": False})
        assert r.status_code == 401

    def test_expired_token_401(self, app_with_jwt) -> None:
        app, *_rest, secret = app_with_jwt
        tok = mint_test_token(
            customer_id="cust_a",
            secret=secret,
            ttl_seconds=-10,
            iat=int(time.time()) - 60,
        )
        client = TestClient(app)
        r = client.get(
            "/api/summary", headers={"Authorization": f"Bearer {tok}"}
        )
        assert r.status_code == 401
        assert "expired" in r.json()["detail"].lower()

    def test_forged_signature_401(self, app_with_jwt) -> None:
        app, *_rest, secret = app_with_jwt
        tok = _customer_token("wrong-secret-not-the-real-one!!!!", "cust_a")
        client = TestClient(app)
        r = client.get(
            "/api/summary", headers={"Authorization": f"Bearer {tok}"}
        )
        assert r.status_code == 401

    def test_wrong_audience_401(self, app_with_jwt) -> None:
        app, *_rest, secret = app_with_jwt
        tok = _customer_token(secret, audience="other-aud")
        client = TestClient(app)
        r = client.get(
            "/api/summary", headers={"Authorization": f"Bearer {tok}"}
        )
        assert r.status_code == 401
        assert "audience" in r.json()["detail"].lower()

    def test_wrong_issuer_401(self, app_with_jwt) -> None:
        app, *_rest, secret = app_with_jwt
        tok = _customer_token(secret, issuer="evil-iss")
        client = TestClient(app)
        r = client.get(
            "/api/summary", headers={"Authorization": f"Bearer {tok}"}
        )
        assert r.status_code == 401
        assert "issuer" in r.json()["detail"].lower()

    def test_replayed_jti_401(self, app_with_jwt) -> None:
        app, *_rest, secret = app_with_jwt
        tok = _customer_token(secret, jti="fixed-jti-1")
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {tok}"}
        assert client.get("/api/summary", headers=headers).status_code == 200
        r2 = client.get("/api/summary", headers=headers)
        assert r2.status_code == 401
        assert "replay" in r2.json()["detail"].lower()

    def test_body_customer_id_not_trusted(self, app_with_jwt) -> None:
        app, store, svc, secret = app_with_jwt
        tok_a = _customer_token(secret, "cust_a")
        client = TestClient(app)
        r = client.get(
            "/api/summary?customer_id=cust_b",
            headers={"Authorization": f"Bearer {tok_a}"},
        )
        assert r.status_code == 403


class TestCustomerIsolationAuth:
    def test_customer_a_cannot_access_b(self, app_with_jwt) -> None:
        app, store, svc, secret = app_with_jwt
        client = TestClient(app)
        # Fresh JWT per request — jti replay cache rejects reuse.
        client.put(
            "/api/settings",
            headers={
                "Authorization": f"Bearer {_customer_token(secret, 'cust_b')}"
            },
            json={"auto_scan_interval_minutes": 17},
        )
        r = client.get(
            "/api/settings",
            headers={
                "Authorization": f"Bearer {_customer_token(secret, 'cust_a')}",
                "X-TT-Elite-Customer": "cust_b",
            },
        )
        assert r.status_code == 403
        r_ok = client.get(
            "/api/settings",
            headers={
                "Authorization": f"Bearer {_customer_token(secret, 'cust_a')}"
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["auto_scan_interval_minutes"] != 17

    def test_customer_cannot_access_admin(self, app_with_jwt) -> None:
        app, *_rest, secret = app_with_jwt
        client = TestClient(app)
        r = client.get(
            "/api/admin/customers",
            headers={
                "Authorization": (
                    f"Bearer {_customer_token(secret, 'cust_a', role=ROLE_CUSTOMER)}"
                )
            },
        )
        assert r.status_code == 403


class TestAdminRoutes:
    def test_admin_actions_audited_and_no_secrets(self, app_with_jwt) -> None:
        app, store, svc, secret = app_with_jwt

        def admin_headers() -> dict[str, str]:
            return {
                "Authorization": (
                    f"Bearer {_customer_token(secret, 'admin_ops', role=ROLE_ADMIN)}"
                )
            }

        life = CustomerLifecycleStore(svc.base_settings.sqlite_path)
        life.ensure_customer("cust_b", state=STATE_PENDING)
        client = TestClient(app)
        r = client.get("/api/admin/customers", headers=admin_headers())
        assert r.status_code == 200
        body = r.json()
        blob = json.dumps(body)
        assert "password" not in blob.lower() or "[REDACTED]" in blob
        assert "password" not in json.dumps(body.get("customers", [])).lower()
        assert all(
            "user_data_dir" not in c and "browser_profile" not in str(c)
            for c in body.get("customers", [])
        )

        r2 = client.post(
            "/api/admin/customers/cust_b/pause", headers=admin_headers()
        )
        assert r2.status_code == 200
        assert r2.json()["state"] == STATE_PAUSED

        r3 = client.get("/api/admin/audit", headers=admin_headers())
        assert r3.status_code == 200
        events = r3.json()["events"]
        types = {e["event_type"] for e in events}
        assert "admin.pause_customer" in types
        assert "admin.list_customers" in types
        for ev in events:
            dump = json.dumps(ev).lower()
            assert "password" not in dump or "[redacted]" in dump
            assert "cookie" not in dump or "[redacted]" in dump


class TestLifecyclePlacement:
    def test_disabled_and_disconnected_block_placement(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        life = svc._lifecycle
        life.ensure_customer("cust_x", state=STATE_PENDING)
        with customer_scope("cust_x"):
            assert svc.assert_placement_lifecycle_allowed() is not None
        life.set_state("cust_x", STATE_DISABLED)
        with customer_scope("cust_x"):
            assert "disabled" in (
                svc.assert_placement_lifecycle_allowed() or ""
            )
            assert not svc._is_live_auto_place()
        life.set_state("cust_x", STATE_DISCONNECTED)
        with customer_scope("cust_x"):
            assert "disconnected" in (
                svc.assert_placement_lifecycle_allowed() or ""
            )
        life.set_state("cust_x", STATE_ACTIVE)
        with customer_scope("cust_x"):
            assert svc.assert_placement_lifecycle_allowed() is None

    def test_owner_migrated_active(self, tmp_settings: Settings) -> None:
        svc = DashboardService(tmp_settings)
        row = svc._lifecycle.get("owner")
        assert row is not None
        assert row["state"] == STATE_ACTIVE
        with customer_scope("owner"):
            assert svc.assert_placement_lifecycle_allowed() is None

    def test_place_bet_live_blocked_when_disabled(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        life = svc._lifecycle
        life.ensure_customer("cust_z", state=STATE_DISABLED)
        with customer_scope("cust_z"):
            # Force live flags in memory for this customer.
            svc._confirm_live = True
            svc.ledger.set_dashboard_setting("execution_mode", "live")
            svc.ledger.set_dashboard_setting("live_confirmed", "1")
            svc._pending_accas["acca1"] = object()  # type: ignore[assignment]
            svc._pending_stakes["acca1"] = 100.0
            # place_bet will fail earlier on unknown ticket type — seed a minimal Acca
            from tt_elite_bot.strategy import AccaTicket, CleanLeg, MatchCandidate

            match = MatchCandidate(
                match_id="m1",
                player_a="A",
                player_b="B",
                selection="A",
                odds=1.5,
                start_time="23:59",
            )
            leg = CleanLeg(match=match)
            ticket = AccaTicket(
                legs=[leg], total_odds=1.5, stake_share=1.0, label="t"
            )
            svc._pending_accas["acca1"] = ticket
            resp = svc.place_bet("acca1", PlaceBetRequest(confirmed=True))
            assert resp.ok is False
            assert "disabled" in (resp.message or "").lower()


class TestOwnerLocalhostFallback:
    def test_unauthenticated_localhost_reads_200(self, app_with_jwt) -> None:
        app, store, svc, _secret = app_with_jwt
        client = TestClient(app)
        for path in ("/api/status", "/api/summary", "/api/history"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.headers.get("X-TT-Elite-Customer") == "owner"

    def test_index_injects_owner_token(self, app_with_jwt) -> None:
        app, store, *_ = app_with_jwt
        owner_tok = store.token_for("owner")
        client = TestClient(app)
        r = client.get("/")
        assert r.status_code == 200
        assert owner_tok and owner_tok in r.text


class TestAuthStoreFailLoud:
    def test_corrupt_auth_file_raises(self, tmp_path: Path) -> None:
        path = tmp_path / ".tt_elite_auth.json"
        path.write_text("{not-json", encoding="utf-8")
        with pytest.raises(AuthStoreError):
            AuthStore(path, allow_create=True)


class TestInMemoryIsolation:
    def test_auto_scan_not_shared_across_customers(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        with customer_scope("owner"):
            from tt_elite_bot.web.schemas import DashboardSettingsUpdate

            svc.update_settings(
                DashboardSettingsUpdate(auto_scan_enabled=True)
            )
            assert svc.get_settings().auto_scan_enabled is True
        with customer_scope("cust_b"):
            assert svc.get_settings().auto_scan_enabled is False
            svc.update_settings(
                DashboardSettingsUpdate(auto_scan_interval_minutes=11)
            )
            assert svc.get_settings().auto_scan_interval_minutes == 11
        with customer_scope("owner"):
            # Owner auto-scan must still be on; interval unchanged by cust_b.
            assert svc.get_settings().auto_scan_enabled is True
            assert svc.get_settings().auto_scan_interval_minutes != 11


class TestSecretsRedactor:
    def test_recursive_redact_and_refuse(self) -> None:
        payload = {
            "ok": True,
            "nested": {
                "password": "secret-pass",
                "cookie": "sid=abc",
                "user_data_dir": "/home/x/.browser_profile",
                "safe": "value",
            },
            "list": [{"api_key": "k", "n": 1}],
        }
        out = redact_secrets(payload)
        assert out["nested"]["password"] == "[REDACTED]"
        assert out["nested"]["cookie"] == "[REDACTED]"
        assert out["nested"]["user_data_dir"] == "[REDACTED]"
        assert out["nested"]["safe"] == "value"
        assert out["list"][0]["api_key"] == "[REDACTED]"
        with pytest.raises(ValueError):
            refuse_secret_leak(
                {"telegram_bot_token": "leak"},
                known_secrets=["leak"],
            )


class TestKeyRotation:
    def test_previous_kid_still_verifies(self, jwt_secret: str) -> None:
        keys = {"k1": jwt_secret, "k0": "previous-secret-key-xxxxxxxxxxxxx"}
        verifier = WagerlyTokenVerifier(keys=keys)
        tok = mint_test_token(
            customer_id="cust_a",
            secret=keys["k0"],
            kid="k0",
        )
        verified = verifier.verify(tok)
        assert verified.customer_id == "cust_a"
        assert verified.kid == "k0"


class TestTokenLifetimeCap:
    def test_ten_year_token_rejected(self, jwt_secret: str) -> None:
        verifier = WagerlyTokenVerifier(
            keys={"k1": jwt_secret}, max_ttl_seconds=900
        )
        tok = mint_test_token(
            customer_id="cust_a",
            secret=jwt_secret,
            ttl_seconds=10 * 365 * 24 * 3600,
        )
        with pytest.raises(Exception) as excinfo:
            verifier.verify(tok)
        assert "lifetime" in str(excinfo.value).lower()

    def test_default_ttl_still_accepted(self, jwt_secret: str) -> None:
        verifier = WagerlyTokenVerifier(
            keys={"k1": jwt_secret}, max_ttl_seconds=900
        )
        tok = mint_test_token(
            customer_id="cust_a", secret=jwt_secret, ttl_seconds=300
        )
        assert verifier.verify(tok).customer_id == "cust_a"


class TestOwnerPauseSticks:
    def test_admin_pause_owner_not_undone_by_migrate(
        self, tmp_settings: Settings
    ) -> None:
        life = CustomerLifecycleStore(tmp_settings.sqlite_path)
        assert life.get("owner")["state"] == STATE_ACTIVE
        life.set_state("owner", STATE_PAUSED, reason="paused by admin")
        assert life.get("owner")["state"] == STATE_PAUSED
        # Re-open store / re-run migrate path must not force active again.
        life2 = CustomerLifecycleStore(tmp_settings.sqlite_path)
        assert life2.get("owner")["state"] == STATE_PAUSED
        from tt_elite_bot.ledger import Ledger

        Ledger(tmp_settings.sqlite_path, customer_id="owner")
        assert life2.get("owner")["state"] == STATE_PAUSED


class TestLifecycleBackup:
    def test_backup_taken_even_when_isolation_already_applied(
        self, tmp_path: Path
    ) -> None:
        from tt_elite_bot.ledger import Ledger
        from tt_elite_bot.customer_lifecycle import (
            MIGRATION_ID,
            apply_customer_lifecycle_v1,
            migration_applied,
        )

        db = tmp_path / "iso_then_life.db"
        # Apply isolation (#48) first via Ledger — no customers table yet
        # if we strip lifecycle... Ledger applies both. Simulate: create DB
        # with isolation migration recorded, then run lifecycle alone.
        led = Ledger(db, customer_id="owner")
        del led
        # Remove lifecycle migration marker + customers to re-run lifecycle
        # on a DB that already has isolation.
        import sqlite3

        conn = sqlite3.connect(str(db))
        conn.execute(
            "DELETE FROM schema_migrations WHERE id = ?", (MIGRATION_ID,)
        )
        conn.execute("DROP TABLE IF EXISTS customers")
        conn.commit()
        assert not migration_applied(conn)
        before = {
            p.name for p in tmp_path.iterdir() if "backup-lifecycle" in p.name
        }
        assert apply_customer_lifecycle_v1(conn, db) is True
        conn.commit()
        after = {
            p.name for p in tmp_path.iterdir() if "backup-lifecycle" in p.name
        }
        assert after - before, "expected a new .backup-lifecycle-* file"
        # Idempotent: second call does not create another backup.
        before2 = set(after)
        assert apply_customer_lifecycle_v1(conn, db) is False
        after2 = {
            p.name for p in tmp_path.iterdir() if "backup-lifecycle" in p.name
        }
        assert after2 == before2
        conn.close()


class TestRunnerLifecycleGate:
    def test_runner_halts_live_when_customer_disabled(
        self, tmp_path: Path
    ) -> None:
        from tt_elite_bot.config import ExecutionMode, load_settings
        from tt_elite_bot.runner import Runner

        settings = load_settings(
            sqlite_path=tmp_path / "run.db",
            user_data_dir=tmp_path / ".browser_profile",
            artifacts_dir=tmp_path / "artifacts",
            mode=ExecutionMode.LIVE,
            customer_id="cust_cli",
            telegram_bot_token="",
            telegram_commands_enabled=False,
            site_timezone="America/Toronto",
        )
        life = CustomerLifecycleStore(settings.sqlite_path)
        life.ensure_customer("cust_cli", state=STATE_DISABLED)
        runner = Runner(settings, confirm_live=True)
        report = runner.run_once()
        assert report.status == "HALT"
        assert report.messages
        assert "disabled" in report.messages[0].lower()
