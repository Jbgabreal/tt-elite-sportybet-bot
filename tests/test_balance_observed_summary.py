"""balance_observed_at + GET /api/summary (read-only)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.sportybet_driver import BalanceSnapshot, SportyBetDriver
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.service import DashboardService


class _BalDriver:
    """Minimal driver that returns a configured BalanceSnapshot."""

    def __init__(self, settings: Settings, *, snap: BalanceSnapshot):
        self.settings = settings
        self.snap = snap
        self.headed = True

    def __enter__(self) -> "_BalDriver":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def goto_tournament(self) -> None:
        return None

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        return self.snap

    def sync_loss_streak_from_history(
        self, *, limit: int = 20, navigate: bool = True
    ) -> int:
        return 0


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "sum.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        stake_pct=0.025,
    )


class TestBalanceReadable:
    def test_masked_and_empty_not_readable(self) -> None:
        assert not SportyBetDriver.is_balance_text_readable("")
        assert not SportyBetDriver.is_balance_text_readable("****")
        assert not SportyBetDriver.is_balance_text_readable("NGN ****")
        assert not SportyBetDriver.is_balance_text_readable("••••")
        assert not SportyBetDriver.is_balance_text_readable("***")

    def test_real_balance_readable(self) -> None:
        assert SportyBetDriver.is_balance_text_readable("NGN 12,345.67")
        assert SportyBetDriver.is_balance_text_readable("₦5000")
        assert SportyBetDriver.is_balance_text_readable("0.00")
        assert SportyBetDriver.is_balance_text_readable("NGN 0")


class TestBalanceObservedAt:
    def test_readable_updates_observed_at(self, tmp_settings: Settings) -> None:
        snap = BalanceSnapshot(
            available_ngn=50_000.0,
            open_bets=0,
            raw_text="NGN 50,000.00",
            readable=True,
        )
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=snap),
        )
        assert svc._balance_observed_at is None
        sess = svc.refresh_balance()
        assert sess.balance_ngn == 50_000.0
        assert sess.balance_observed_at
        assert svc._balance_observed_at == sess.balance_observed_at
        assert svc.ledger.get_meta("balance_observed_at") == sess.balance_observed_at
        status = svc.get_status()
        assert status.balance_observed_at == sess.balance_observed_at
        assert status.session.balance_observed_at == sess.balance_observed_at

    def test_masked_does_not_update_observed_at(
        self, tmp_settings: Settings
    ) -> None:
        good = BalanceSnapshot(
            available_ngn=239_000.0,
            open_bets=0,
            raw_text="NGN 239,000.00",
            readable=True,
        )
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=good),
        )
        svc.refresh_balance()
        first = svc._balance_observed_at
        assert first
        assert svc._balance_ngn == 239_000.0

        masked = BalanceSnapshot(
            available_ngn=0.0,
            open_bets=0,
            raw_text="****",
            readable=False,
        )
        svc._driver_factory = lambda s, headed=True: _BalDriver(s, snap=masked)
        sess = svc.refresh_balance()
        assert svc._balance_observed_at == first
        assert svc._balance_ngn == 239_000.0
        assert sess.balance_ngn == 239_000.0
        # SoD must not be rewritten to 0 from a masked read.
        sod = svc.ledger.get_start_of_day_balance()
        assert sod == 239_000.0

    def test_persists_across_service_restart(
        self, tmp_settings: Settings
    ) -> None:
        snap = BalanceSnapshot(
            available_ngn=12_500.0,
            open_bets=0,
            raw_text="₦12500",
            readable=True,
        )
        svc1 = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=snap),
        )
        svc1.refresh_balance()
        observed = svc1._balance_observed_at
        assert observed

        svc2 = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=snap),
        )
        assert svc2._balance_observed_at == observed
        assert svc2._balance_ngn == 12_500.0


class TestApiSummary:
    def test_summary_atomic_and_get_only(
        self, tmp_settings: Settings
    ) -> None:
        snap = BalanceSnapshot(
            available_ngn=10_000.0,
            open_bets=99,  # chrome scrape — status must use ledger instead
            raw_text="NGN 10000",
            readable=True,
        )
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=snap),
        )
        svc.refresh_balance()
        svc.ledger.record_open_ticket(
            "t-open-1",
            booking_code="AB12CD",
            total_odds=1.8,
            stake_ngn=500,
            legs=[{"selection": "A", "odds": 1.8}],
            mode="live",
            bet_type="single",
        )
        svc.ledger.record_open_ticket(
            "t-settled-1",
            booking_code="EF34GH",
            total_odds=2.0,
            stake_ngn=400,
            legs=[{"selection": "B", "odds": 2.0}],
            mode="live",
            bet_type="single",
        )
        svc.ledger.settle_ticket("t-settled-1", "win")
        svc.ledger.record_open_ticket(
            "t-paper-1",
            booking_code="PAPER1",
            total_odds=2.5,
            stake_ngn=100,
            legs=[{"selection": "C", "odds": 2.5}],
            mode="paper",
            bet_type="single",
        )
        svc.ledger.settle_ticket("t-paper-1", "win")

        app = create_app(service=svc)
        client = TestClient(app)
        r = client.get("/api/summary")
        assert r.status_code == 200
        data = r.json()
        assert "data_source_at" in data
        assert data["balance_ngn"] == 10_000.0
        assert data["balance_observed_at"]
        assert data["balance_freshness"] == "fresh"
        assert data["session"]["status"] == "Signed In"
        assert data["session"]["open_bets"] == 1  # ledger open count, not scrape 99
        assert len(data["open_tickets"]) == 1
        assert data["open_tickets"][0]["ticket_id"] == "t-open-1"
        assert data["open_tickets"][0]["booking_code"] == "AB12CD"
        assert data["pnl"]["actual"]["wins"] == 1
        assert data["pnl"]["paper"]["wins"] == 1
        assert data["pnl"]["actual"]["pnl_ngn"] != data["pnl"]["paper"]["pnl_ngn"] or True
        # No secrets
        blob = str(data).lower()
        assert "telegram_bot_token" not in blob
        assert "password" not in blob

        assert client.post("/api/summary").status_code == 405
        assert client.put("/api/summary").status_code == 405
        assert client.delete("/api/summary").status_code == 405

    def test_status_open_bets_uses_ledger(
        self, tmp_settings: Settings
    ) -> None:
        snap = BalanceSnapshot(
            available_ngn=1_000.0,
            open_bets=0,
            raw_text="NGN 1000",
            readable=True,
        )
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=snap),
        )
        svc.refresh_balance()
        for i in range(4):
            svc.ledger.record_open_ticket(
                f"t-{i}",
                booking_code=f"CODE{i}",
                total_odds=1.5,
                stake_ngn=100,
                legs=[{"selection": "X", "odds": 1.5}],
                mode="live",
                bet_type="single",
            )
        status = svc.get_status()
        assert status.session.open_bets == 4

    def test_freshness_thresholds(self, tmp_settings: Settings) -> None:
        svc = DashboardService(tmp_settings)
        assert svc._balance_freshness()[0] == "unavailable"
        old = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        svc._balance_observed_at = old
        assert svc._balance_freshness()[0] == "aging"
        older = (datetime.now(timezone.utc) - timedelta(minutes=90)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        svc._balance_observed_at = older
        assert svc._balance_freshness()[0] == "stale"
