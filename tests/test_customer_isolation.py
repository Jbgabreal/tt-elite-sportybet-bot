"""Real customer isolation: ledger, auth, browser paths, risk scope."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.auth import AuthStore, auth_store_path
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.customer import (
    OWNER_CUSTOMER_ID,
    CustomerIdentityError,
    assert_customer_scope,
    browser_profile_dir,
    validate_customer_id,
)
from tt_elite_bot.customer_runtime import (
    CustomerRuntimeRegistry,
    customer_scope,
)
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "iso.db",
        user_data_dir=tmp_path / ".browser_profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        stake_pct=0.05,
        customer_id="owner",
    )


class TestCustomerIdentity:
    def test_validate_rejects_path_traversal(self) -> None:
        with pytest.raises(CustomerIdentityError):
            validate_customer_id("../evil")
        with pytest.raises(CustomerIdentityError):
            validate_customer_id("a/b")
        with pytest.raises(CustomerIdentityError):
            validate_customer_id("")

    def test_assert_scope_rejects_spoof(self) -> None:
        with pytest.raises(CustomerIdentityError):
            assert_customer_scope("owner", "cust_b")
        assert assert_customer_scope("owner", None) == "owner"
        assert assert_customer_scope("owner", "owner") == "owner"

    def test_owner_keeps_existing_profile_path(self, tmp_path: Path) -> None:
        owner_dir = tmp_path / ".browser_profile"
        owner_dir.mkdir()
        assert browser_profile_dir(
            customer_id=OWNER_CUSTOMER_ID, owner_user_data_dir=owner_dir
        ) == owner_dir
        other = browser_profile_dir(
            customer_id="cust_b", owner_user_data_dir=owner_dir
        )
        assert other != owner_dir
        assert other.name == ".browser_profile_cust_b"
        assert ".." not in str(other)


class TestLedgerIsolation:
    def test_customer_a_cannot_read_customer_b_tickets(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "led.db"
        a = Ledger(db, customer_id="cust_a")
        b = Ledger(db, customer_id="cust_b")
        a.record_open_ticket(
            "ticket-a",
            booking_code="AA",
            total_odds=3.0,
            stake_ngn=100.0,
            legs=[{"selection": "X", "odds": 3.0}],
            session_date="2026-01-01",
            mode="live",
            bet_type="single",
        )
        b.record_open_ticket(
            "ticket-b",
            booking_code="BB",
            total_odds=2.0,
            stake_ngn=50.0,
            legs=[{"selection": "Y", "odds": 2.0}],
            session_date="2026-01-01",
            mode="live",
            bet_type="single",
        )
        a_ids = {t["ticket_id"] for t in a.list_tickets()}
        b_ids = {t["ticket_id"] for t in b.list_tickets()}
        assert a_ids == {"ticket-a"}
        assert b_ids == {"ticket-b"}

    def test_customer_a_cannot_settle_customer_b_ticket(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "led.db"
        a = Ledger(db, customer_id="cust_a")
        b = Ledger(db, customer_id="cust_b")
        b.record_open_ticket(
            "ticket-b",
            booking_code="BB",
            total_odds=2.0,
            stake_ngn=50.0,
            legs=[{"selection": "Y", "odds": 2.0}],
            session_date="2026-01-01",
        )
        with pytest.raises(KeyError):
            a.settle_ticket("ticket-b", "win")
        still = b.list_tickets()[0]
        assert still["status"] == "open"

    def test_settings_and_kill_switch_are_customer_scoped(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "led.db"
        a = Ledger(db, customer_id="cust_a")
        b = Ledger(db, customer_id="cust_b")
        a.set_dashboard_setting("stake_pct", "0.05")
        b.set_dashboard_setting("stake_pct", "0.02")
        assert a.get_dashboard_setting("stake_pct") == "0.05"
        assert b.get_dashboard_setting("stake_pct") == "0.02"
        a.activate_kill_switch("test")
        assert a.is_kill_switch_active()
        assert not b.is_kill_switch_active()

    def test_duplicate_locks_customer_scoped(self, tmp_path: Path) -> None:
        db = tmp_path / "led.db"
        a = Ledger(db, customer_id="cust_a")
        b = Ledger(db, customer_id="cust_b")
        key = "single:m1"
        assert a.acquire_duplicate_lock(key, match_ids=["m1"], ticket_id="ta")
        assert not a.acquire_duplicate_lock(key, match_ids=["m1"], ticket_id="ta2")
        # B can still acquire the same logical key.
        assert b.acquire_duplicate_lock(key, match_ids=["m1"], ticket_id="tb")

    def test_daily_limits_customer_scoped(self, tmp_path: Path) -> None:
        db = tmp_path / "led.db"
        a = Ledger(db, customer_id="cust_a")
        b = Ledger(db, customer_id="cust_b")
        a.increment_daily_bet(100.0, day="2026-01-01")
        a.add_daily_loss(40.0, day="2026-01-01")
        assert a.get_daily_stats("2026-01-01")["bets_count"] == 1
        assert b.get_daily_stats("2026-01-01")["bets_count"] == 0

    def test_migration_legacy_db_to_owner_without_loss(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "legacy.db"
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE tickets (
                ticket_id TEXT PRIMARY KEY, booking_code TEXT,
                total_odds REAL NOT NULL, stake_ngn REAL NOT NULL,
                result TEXT, status TEXT NOT NULL DEFAULT 'open',
                placed_at TEXT NOT NULL, settled_at TEXT,
                legs_json TEXT NOT NULL, session_date TEXT NOT NULL
            );
            CREATE TABLE daily_stats (
                day TEXT PRIMARY KEY, bets_count INTEGER NOT NULL DEFAULT 0,
                loss_ngn REAL NOT NULL DEFAULT 0, stake_ngn REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE duplicate_locks (
                lock_key TEXT PRIMARY KEY, match_ids_json TEXT NOT NULL,
                start_time TEXT, created_at TEXT NOT NULL, ticket_id TEXT
            );
            CREATE TABLE dashboard_settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'info',
                category TEXT NOT NULL DEFAULT 'general',
                message TEXT NOT NULL, payload_json TEXT
            );
            INSERT INTO meta(key, value) VALUES('balance_ngn_last', '9000');
            INSERT INTO tickets VALUES(
                'legacy-1', 'CODE', 4.0, 200, NULL, 'open',
                '2026-01-01T12:00:00', NULL, '[]', '2026-01-01'
            );
            INSERT INTO daily_stats VALUES('2026-01-01', 3, 100, 600);
            """
        )
        conn.commit()
        conn.close()

        owner = Ledger(db, customer_id="owner")
        tickets = owner.list_tickets()
        assert len(tickets) == 1
        assert tickets[0]["ticket_id"] == "legacy-1"
        assert owner.get_meta("balance_ngn_last") == "9000"
        assert owner.get_daily_stats("2026-01-01")["bets_count"] == 3
        backs = list(tmp_path.glob("legacy.db.backup-*"))
        assert backs, "expected timestamped DB backup before migrate"
        # Idempotent re-open
        owner2 = Ledger(db, customer_id="owner")
        assert len(owner2.list_tickets()) == 1
        assert len(list(tmp_path.glob("legacy.db.backup-*"))) == len(backs)


class TestAuthAndApiIsolation:
    def test_writes_require_bearer(self, tmp_settings: Settings) -> None:
        store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
        svc = DashboardService(tmp_settings)
        app = create_app(tmp_settings, service=svc, auth_store=store)
        client = TestClient(app)
        r = client.post("/api/scan")
        assert r.status_code == 401

    def test_localhost_get_status_works_as_owner(
        self, tmp_settings: Settings
    ) -> None:
        store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
        svc = DashboardService(tmp_settings)
        app = create_app(tmp_settings, service=svc, auth_store=store)
        client = TestClient(app)
        r = client.get("/api/status")
        assert r.status_code == 200
        assert r.headers.get("X-TT-Elite-Customer") == "owner"

    def test_body_query_spoof_rejected(self, tmp_settings: Settings) -> None:
        store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
        tok_a = store.mint_token("cust_a")
        svc = DashboardService(tmp_settings)
        app = create_app(tmp_settings, service=svc, auth_store=store)
        client = TestClient(app)
        r = client.get(
            "/api/status?customer_id=cust_b",
            headers={"Authorization": f"Bearer {tok_a}"},
        )
        assert r.status_code == 403

    def test_customer_a_cannot_change_b_settings(
        self, tmp_settings: Settings
    ) -> None:
        store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
        tok_a = store.mint_token("cust_a")
        tok_b = store.mint_token("cust_b")
        svc = DashboardService(tmp_settings)
        app = create_app(tmp_settings, service=svc, auth_store=store)
        client = TestClient(app)

        # Seed B settings via B token (interval is persisted per customer).
        r = client.put(
            "/api/settings",
            headers={"Authorization": f"Bearer {tok_b}"},
            json={"auto_scan_interval_minutes": 17},
        )
        assert r.status_code == 200
        with customer_scope("cust_b"):
            assert svc.ledger.get_dashboard_setting(
                "auto_scan_interval_minutes"
            ) == "17"

        # A put (even with spoofed customer_id in body) must not overwrite B.
        # Body customer_id is ignored by the schema; auth identity wins → 200
        # for A's own settings only.
        r = client.put(
            "/api/settings",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={
                "auto_scan_interval_minutes": 99,
                "customer_id": "cust_b",
            },
        )
        assert r.status_code == 200
        with customer_scope("cust_b"):
            assert svc.ledger.get_dashboard_setting(
                "auto_scan_interval_minutes"
            ) == "17"
        with customer_scope("cust_a"):
            assert svc.ledger.get_dashboard_setting(
                "auto_scan_interval_minutes"
            ) == "99"

    def test_index_injects_owner_token_on_localhost(
        self, tmp_settings: Settings
    ) -> None:
        store = AuthStore(auth_store_path(tmp_settings.sqlite_path))
        owner_tok = store.ensure_owner_token()
        svc = DashboardService(tmp_settings)
        app = create_app(tmp_settings, service=svc, auth_store=store)
        client = TestClient(app)
        r = client.get("/")
        assert r.status_code == 200
        assert owner_tok in r.text
        assert 'name="tt-elite-token"' in r.text
        # Token must not appear in JSON API status
        st = client.get("/api/status")
        assert owner_tok not in st.text


class TestBrowserRuntimeIsolation:
    def test_profile_dirs_and_locks_differ(self, tmp_settings: Settings) -> None:
        reg = CustomerRuntimeRegistry(
            tmp_settings.sqlite_path, tmp_settings.user_data_dir
        )
        owner_p = reg.profile_dir("owner")
        b_p = reg.profile_dir("cust_b")
        assert owner_p == Path(tmp_settings.user_data_dir).resolve() or owner_p == Path(
            tmp_settings.user_data_dir
        )
        assert b_p != owner_p
        ra = reg.get("cust_a")
        rb = reg.get("cust_b")
        assert ra.browser_lock is not rb.browser_lock
        assert ra.ledger.customer_id == "cust_a"
        assert rb.ledger.customer_id == "cust_b"

    def test_service_settings_for_browser_keeps_owner_path(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        with customer_scope("owner"):
            s = svc.settings_for_browser()
            assert Path(s.user_data_dir).resolve() == Path(
                tmp_settings.user_data_dir
            ).resolve()
        with customer_scope("cust_b"):
            s = svc.settings_for_browser()
            assert Path(s.user_data_dir).name == ".browser_profile_cust_b"
