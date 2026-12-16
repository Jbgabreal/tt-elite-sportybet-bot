"""Multi-user compatibility Phase B: reconciliation, isolation, summary contract."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.reconciliation import (
    STATUS_ABSENT,
    STATUS_OPEN,
    STATUS_SETTLED,
    composite_ticket_key,
    open_bets_vs_history_disagree,
    resolve_match_tier,
    ticket_match_keys,
)
from tt_elite_bot.sportybet_driver import BalanceSnapshot
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "mu.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        stake_pct=0.025,
        customer_id="owner",
    )


class _BalDriver:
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


def _leg(game_id: str, selection: str) -> dict:
    return {
        "game_id": game_id,
        "match_id": game_id,
        "selection": selection,
        "odds": 1.8,
    }


class TestReconciliationMatching:
    def test_match_tiers_sportybet_then_booking_then_composite(self) -> None:
        local = {
            "sportybet_ticket_id": "1234567890",
            "booking_code": "AB12CD",
            "tournament_id": "tt_elite",
            "stake_ngn": 500,
            "placed_at": "2026-12-16T15:00:00Z",
            "legs": [_leg("g1", "Alice")],
        }
        remote_sb = {
            "sportybet_ticket_id": "1234567890",
            "booking_code": "OTHER",
            "tournament_id": "tt_elite",
            "stake_ngn": 500,
            "placed_at": "2026-12-16T15:02:00Z",
            "legs": [_leg("g1", "Alice")],
        }
        assert resolve_match_tier(local, remote_sb) == "sportybet_ticket_id"

        remote_book = {
            "sportybet_ticket_id": "",
            "booking_code": "AB12CD",
            "tournament_id": "tt_elite",
            "stake_ngn": 500,
            "placed_at": "2026-12-16T15:02:00Z",
            "legs": [_leg("g1", "Alice")],
        }
        local_no_sb = dict(local, sportybet_ticket_id="")
        assert resolve_match_tier(local_no_sb, remote_book) == "booking_code"

        remote_cmp = {
            "sportybet_ticket_id": "",
            "booking_code": "",
            "tournament_id": "tt_elite",
            "stake_ngn": 500,
            "placed_at": "2026-12-16T15:05:00Z",
            "legs": [_leg("g1", "Alice")],
        }
        assert resolve_match_tier(local_no_sb, remote_cmp) == "composite_key"

    def test_composite_key_stable_for_customer(self) -> None:
        legs = [_leg("g9", "Bob"), _leg("g8", "Ann")]
        a = composite_ticket_key(
            customer_id="owner",
            tournament_id="tt_elite",
            legs=legs,
            stake_ngn=250,
            placed_at="2026-12-16T12:03:00Z",
        )
        b = composite_ticket_key(
            customer_id="owner",
            tournament_id="tt_elite",
            legs=list(reversed(legs)),
            stake_ngn=250.0,
            placed_at="2026-12-16T12:09:00Z",  # same 10-min window
        )
        assert a == b
        other = composite_ticket_key(
            customer_id="other",
            tournament_id="tt_elite",
            legs=legs,
            stake_ngn=250,
            placed_at="2026-12-16T12:03:00Z",
        )
        assert other != a

    def test_disagree_helper(self) -> None:
        assert open_bets_vs_history_disagree(STATUS_OPEN, STATUS_SETTLED)
        assert open_bets_vs_history_disagree(STATUS_OPEN, STATUS_ABSENT)
        assert not open_bets_vs_history_disagree(STATUS_OPEN, STATUS_OPEN)
        assert not open_bets_vs_history_disagree(STATUS_OPEN, "unknown")


class TestReconciliationLedger:
    def test_mismatch_records_pending_and_audit(
        self, tmp_settings: Settings
    ) -> None:
        ledger = Ledger(tmp_settings.sqlite_path)
        keys = ticket_match_keys(
            {
                "sportybet_ticket_id": "998877",
                "booking_code": "ZX99YY",
                "tournament_id": "tt_elite",
                "stake_ngn": 400,
                "placed_at": "2026-12-16T10:00:00Z",
                "legs": [_leg("m1", "Pat")],
                "ticket_id": "local-1",
            },
            customer_id="owner",
        )
        result = ledger.record_reconciliation_mismatch(
            customer_id="owner",
            match_tier="booking_code",
            sportybet_ticket_id=keys["sportybet_ticket_id"],
            booking_code=keys["booking_code"],
            composite_key=keys["composite_key"],
            local_ticket_id="local-1",
            open_bets_status=STATUS_OPEN,
            history_status=STATUS_SETTLED,
            open_bets_payload={"status": "open", "legs": [_leg("m1", "Pat")]},
            history_payload={"status": "won"},
        )
        assert result["recorded"] is True
        pending = ledger.list_reconciliation_pending(customer_id="owner")
        assert len(pending) == 1
        assert pending[0]["state"] == "reconciliation_pending"
        assert pending[0]["open_bets_status"] == STATUS_OPEN
        assert pending[0]["history_status"] == STATUS_SETTLED
        audits = ledger.list_audit_events(
            customer_id="owner", event_type="reconciliation_pending"
        )
        assert len(audits) >= 1
        assert "disagree" in audits[0]["message"].lower()

    def test_apply_open_vs_history_detects_mismatch(
        self, tmp_settings: Settings
    ) -> None:
        ledger = Ledger(tmp_settings.sqlite_path)
        shared = {
            "sportybet_ticket_id": "555",
            "booking_code": "CODE55",
            "tournament_id": "tt_elite",
            "stake_ngn": 100,
            "placed_at": "2026-12-16T11:00:00Z",
            "legs": [_leg("x1", "Sam")],
            "ticket_id": "t-55",
        }
        out = ledger.apply_open_vs_history_reconciliation(
            customer_id="owner",
            open_bets=[dict(shared, status="open")],
            history=[dict(shared, status="won")],
        )
        assert out["recorded"] >= 1
        assert ledger.list_reconciliation_pending()

    def test_customer_isolation(self, tmp_settings: Settings) -> None:
        ledger = Ledger(tmp_settings.sqlite_path)
        for cid in ("owner", "alice"):
            keys = ticket_match_keys(
                {
                    "booking_code": f"BK-{cid}",
                    "tournament_id": "tt_elite",
                    "stake_ngn": 100,
                    "placed_at": "2026-12-16T09:00:00Z",
                    "legs": [_leg("g", cid)],
                },
                customer_id=cid,
            )
            ledger.record_reconciliation_mismatch(
                customer_id=cid,
                match_tier="composite_key",
                booking_code=keys["booking_code"],
                composite_key=keys["composite_key"],
                local_ticket_id=f"t-{cid}",
                open_bets_status=STATUS_OPEN,
                history_status=STATUS_ABSENT,
            )
        owner_rows = ledger.list_reconciliation_pending(customer_id="owner")
        alice_rows = ledger.list_reconciliation_pending(customer_id="alice")
        assert len(owner_rows) == 1
        assert owner_rows[0]["customer_id"] == "owner"
        assert len(alice_rows) == 1
        assert alice_rows[0]["customer_id"] == "alice"
        assert ledger.list_audit_events(customer_id="alice")
        assert not any(
            r["customer_id"] == "alice"
            for r in ledger.list_audit_events(customer_id="owner")
        )

    def test_pending_treated_as_open_for_exclusion(
        self, tmp_settings: Settings
    ) -> None:
        ledger = Ledger(tmp_settings.sqlite_path)
        ledger.record_open_ticket(
            "t-pending",
            booking_code="PEND01",
            total_odds=1.9,
            stake_ngn=200,
            legs=[_leg("fx1", "Lee")],
            mode="live",
            bet_type="single",
            sportybet_ticket_id="777001",
        )
        ledger.settle_ticket("t-pending", "win")
        keys = ticket_match_keys(
            {
                "sportybet_ticket_id": "777001",
                "booking_code": "PEND01",
                "tournament_id": "tt_elite",
                "stake_ngn": 200,
                "placed_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "legs": [_leg("fx1", "Lee")],
                "ticket_id": "t-pending",
            }
        )
        ledger.record_reconciliation_mismatch(
            customer_id="owner",
            match_tier="sportybet_ticket_id",
            sportybet_ticket_id="777001",
            booking_code="PEND01",
            composite_key=keys["composite_key"],
            local_ticket_id="t-pending",
            open_bets_status=STATUS_OPEN,
            history_status=STATUS_SETTLED,
            open_bets_payload={
                "ticket_id": "t-pending",
                "bet_type": "single",
                "legs": [_leg("fx1", "Lee")],
            },
        )
        treated = ledger.tickets_treated_as_open_for_exclusion(
            customer_id="owner"
        )
        ids = {t["ticket_id"] for t in treated}
        assert "t-pending" in ids


class TestSummaryAndLegacyApi:
    def test_summary_includes_reconciliation_and_labels(
        self, tmp_settings: Settings
    ) -> None:
        snap = BalanceSnapshot(
            available_ngn=9_000.0,
            open_bets=0,
            raw_text="NGN 9000",
            readable=True,
        )
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _BalDriver(s, snap=snap),
        )
        svc.refresh_balance()
        keys = ticket_match_keys(
            {
                "booking_code": "SUM01",
                "tournament_id": "tt_elite",
                "stake_ngn": 100,
                "placed_at": "2026-12-16T08:00:00Z",
                "legs": [_leg("s1", "Jo")],
            }
        )
        svc.ledger.record_reconciliation_mismatch(
            customer_id="owner",
            match_tier="booking_code",
            booking_code="SUM01",
            composite_key=keys["composite_key"],
            local_ticket_id="t-sum",
            open_bets_status=STATUS_OPEN,
            history_status=STATUS_SETTLED,
        )
        app = create_app(service=svc)
        client = TestClient(app)
        r = client.get("/api/summary")
        assert r.status_code == 200
        assert r.headers.get("X-TT-Elite-API-Compatibility") == "single_user_v1"
        assert r.headers.get("X-TT-Elite-API-Legacy") == "0"
        data = r.json()
        assert data["balance_freshness"] == "fresh"
        assert data["balance_data_label"] == "observed"
        assert data["customer_id"] == "owner"
        assert data["api_compatibility"] == "single_user_v1"
        assert len(data["reconciliation_pending"]) == 1
        assert data["reconciliation_pending"][0]["state"] == (
            "reconciliation_pending"
        )
        # aging must never say current/verified
        old = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        svc._balance_observed_at = old
        data2 = client.get("/api/summary").json()
        assert data2["balance_freshness"] == "aging"
        assert data2["balance_data_label"] == "observed_aging"
        assert "current" not in data2["balance_data_label"]
        assert "verified" not in data2["balance_data_label"]

    def test_legacy_header_on_status(self, tmp_settings: Settings) -> None:
        svc = DashboardService(tmp_settings)
        client = TestClient(create_app(service=svc))
        r = client.get("/api/status")
        assert r.status_code == 200
        assert r.headers.get("X-TT-Elite-API-Legacy") == "1"
        assert r.headers.get("X-TT-Elite-API-Compatibility") == "single_user_v1"

    def test_summary_get_only_no_writes(self, tmp_settings: Settings) -> None:
        svc = DashboardService(tmp_settings)
        client = TestClient(create_app(service=svc))
        before = svc.ledger.list_reconciliation_pending()
        assert client.post("/api/summary").status_code == 405
        assert client.put("/api/summary").status_code == 405
        assert client.patch("/api/summary").status_code == 405
        assert client.delete("/api/summary").status_code == 405
        after = svc.ledger.list_reconciliation_pending()
        assert before == after

    def test_no_credential_leakage(self, tmp_settings: Settings) -> None:
        # Inject a fake token into settings; summary/status must not echo it.
        tmp_settings.telegram_bot_token = "123456:FAKE-SECRET-TOKEN-VALUE"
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
        client = TestClient(create_app(service=svc))
        for path in ("/api/summary", "/api/status"):
            data = client.get(path).json()
            blob = str(data).lower()
            assert "telegram_bot_token" not in blob
            assert "fake-secret-token-value" not in blob
            assert "password" not in blob
            assert "cookie" not in blob or "cookie" not in str(data.keys())


class TestDuplicatePreventionFromPending:
    def test_seed_blocks_reconciliation_pending_single(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        ledger = svc.ledger
        ledger.record_open_ticket(
            "t-dup",
            booking_code="DUP01",
            total_odds=1.7,
            stake_ngn=150,
            legs=[
                {
                    "game_id": "dup-game-1",
                    "match_id": "dup-game-1",
                    "selection": "DupPlayer",
                    "odds": 1.7,
                    "player_a": "DupPlayer",
                    "player_b": "Opp",
                }
            ],
            mode="live",
            bet_type="single",
        )
        keys = ticket_match_keys(
            {
                "booking_code": "DUP01",
                "tournament_id": "tt_elite",
                "stake_ngn": 150,
                "placed_at": "2026-12-16T07:00:00Z",
                "legs": [
                    {
                        "game_id": "dup-game-1",
                        "selection": "DupPlayer",
                    }
                ],
                "ticket_id": "t-dup",
            }
        )
        ledger.record_reconciliation_mismatch(
            customer_id="owner",
            match_tier="booking_code",
            booking_code="DUP01",
            composite_key=keys["composite_key"],
            local_ticket_id="t-dup",
            open_bets_status=STATUS_OPEN,
            history_status=STATUS_SETTLED,
            open_bets_payload={
                "ticket_id": "t-dup",
                "bet_type": "single",
                "legs": [
                    {
                        "game_id": "dup-game-1",
                        "match_id": "dup-game-1",
                        "selection": "DupPlayer",
                    }
                ],
            },
        )
        n = svc._seed_exclusion_from_reconciliation_pending()
        assert n >= 1
        blocked = ledger.get_blocked_match_keys(bet_type="single")
        assert any("dup-game-1" in k for k in blocked)
