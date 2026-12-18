"""Tests for per-customer Wagerly stake settings and minimum-stake floor-up."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.guardrails import Guardrails, apply_stake_rounding
from tt_elite_bot.jwt_auth import ROLE_CUSTOMER, mint_test_token
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.service import DashboardService


def _customer_guards(tmp_path: Path, cid: str = "habibat-test", **overrides) -> Guardrails:
    settings = Settings(
        sqlite_path=tmp_path / "stake.db",
        artifacts_dir=tmp_path / "a",
        user_data_dir=tmp_path / "p",
        customer_id=cid,
        **overrides,
    )
    settings.ensure_dirs()
    ledger = Ledger(settings.sqlite_path, customer_id=cid)
    return Guardrails(settings, ledger)


class TestCustomerStakeSizing:
    def test_habibat_587_15_at_5pct_floors_up_to_50(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            cid="habibat-test",
            stake_mode="percentage",
            stake_pct=0.05,
            min_stake_ngn=50.0,
            max_stake_ngn=5000.0,
            rounding_rule="round_down_50",
            min_balance_ngn=50.0,
            floor_to_min_stake=True,
        )
        plan = g.size_stake(587.15)
        assert plan.raw_stake_ngn == 29.36
        assert plan.stake_ngn == 50.0
        assert plan.floored is False
        assert plan.capped is False
        assert g.below_min_stake_reason(plan) is None
        assert g.stake_affordable(plan) is True

    def test_1200_at_5pct_rounds_down_to_50(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            stake_mode="percentage",
            stake_pct=0.05,
            min_stake_ngn=50.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan = g.size_stake(1200.0)
        assert plan.raw_stake_ngn == 60.0
        assert plan.stake_ngn == 50.0
        assert plan.floored is False
        assert g.below_min_stake_reason(plan) is None

    def test_2500_at_5pct_rounds_down_to_100(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            stake_mode="percentage",
            stake_pct=0.05,
            min_stake_ngn=50.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan = g.size_stake(2500.0)
        assert plan.raw_stake_ngn == 125.0
        assert plan.stake_ngn == 100.0
        assert plan.floored is False
        assert g.below_min_stake_reason(plan) is None

    def test_balance_40_below_min_stake_50_skips_cleanly(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            stake_mode="percentage",
            stake_pct=0.05,
            min_stake_ngn=50.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan = g.size_stake(40.0)
        assert plan.stake_ngn == 50.0
        assert plan.floored is True
        assert g.stake_affordable(plan) is False
        reason = g.below_min_stake_reason(plan)
        assert reason is not None
        assert "insufficient balance" in reason.lower()

    def test_min_balance_requirement_blocks_when_balance_too_low(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            stake_mode="percentage",
            stake_pct=0.05,
            min_stake_ngn=50.0,
            rounding_rule="round_down_50",
            min_balance_ngn=500.0,
            floor_to_min_stake=True,
        )
        plan = g.size_stake(400.0)
        assert plan.floored is True
        assert g.stake_affordable(plan) is False
        reason = g.below_min_stake_reason(plan)
        assert reason is not None
        assert "minimum balance" in reason.lower()

    def test_fixed_mode_and_max_stake_cap(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            stake_mode="fixed",
            fixed_stake_ngn=620.0,
            min_stake_ngn=50.0,
            max_stake_ngn=500.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan = g.size_stake(10_000.0)
        assert plan.stake_ngn == 500.0
        assert plan.capped is True
        assert plan.floored is False
        assert g.below_min_stake_reason(plan) is None

        # Fixed stake below min_stake clamps up to min_stake.
        g_low = _customer_guards(
            tmp_path,
            stake_mode="fixed",
            fixed_stake_ngn=30.0,
            min_stake_ngn=50.0,
            max_stake_ngn=500.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan_low = g_low.size_stake(1000.0)
        assert plan_low.stake_ngn == 50.0
        assert plan_low.floored is False

    def test_percentage_mode_respects_max_stake_cap(self, tmp_path: Path) -> None:
        g = _customer_guards(
            tmp_path,
            stake_mode="percentage",
            stake_pct=0.05,
            min_stake_ngn=50.0,
            max_stake_ngn=5000.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan = g.size_stake(200_000.0)  # 5% = 10,000 -> capped at 5,000
        assert plan.stake_ngn == 5000.0
        assert plan.capped is True
        assert plan.floored is False

    def test_rounding_rules(self) -> None:
        assert apply_stake_rounding(126.0, "none") == 126.0
        assert apply_stake_rounding(126.0, "round_nearest_50") == 150.0
        assert apply_stake_rounding(124.0, "round_nearest_50") == 100.0
        assert apply_stake_rounding(126.0, "round_down_50") == 100.0
        assert apply_stake_rounding(126.0, "round_up_50") == 150.0
        assert apply_stake_rounding(199.0, "round_down_100") == 100.0

    def test_owner_regression_587_15_still_skips_below_100(self, tmp_path: Path) -> None:
        """Owner account rule is 100% unchanged: 5% of ₦587.15 rounds to ₦0 and skips."""
        g = _customer_guards(
            tmp_path,
            cid=OWNER_CUSTOMER_ID,
            stake_pct=0.05,
            min_stake_ngn=100.0,
            rounding_rule="round_down_50",
            floor_to_min_stake=True,
        )
        plan = g.size_stake(587.15)
        assert plan.raw_stake_ngn == 29.36
        assert plan.stake_ngn == 0.0
        assert plan.floored is True
        reason = g.below_min_stake_reason(plan)
        assert reason is not None
        assert "below minimum" in reason.lower()


class TestConnectionAutomationStakePersistence:
    @pytest.fixture
    def conn_env(self, tmp_path: Path, monkeypatch):
        secret = "test-hmac-secret-key-32bytes-min!!"
        monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": secret}))
        monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
        monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
        settings = load_settings(
            sqlite_path=tmp_path / "conn_stake.db",
            user_data_dir=tmp_path / ".browser_profile",
            artifacts_dir=tmp_path / "artifacts",
        )
        svc = DashboardService(settings)
        app = create_app(service=svc)
        client = TestClient(app)

        def headers(cid: str) -> dict[str, str]:
            tok = mint_test_token(secret=secret, kid="k1", customer_id=cid, role=ROLE_CUSTOMER)
            return {"Authorization": f"Bearer {tok}"}

        return svc, client, headers, settings

    def test_automation_round_trip_persists_and_preserves_stake_reviewed(self, conn_env) -> None:
        svc, client, headers, settings = conn_env
        cid = "habibat-test"
        svc._lifecycle.ensure_customer(cid)
        svc._lifecycle.set_flags(cid, connection_ready=True, stake_reviewed=True, guard_reviewed=True)

        payload = {
            "auto_scan_enabled": True,
            "stake_pct": 0.05,
            "interval_minutes": 10,
            "live": False,
            "stake_mode": "percentage",
            "fixed_stake_ngn": 1000.0,
            "min_stake_ngn": 50.0,
            "max_stake_ngn": 5000.0,
            "rounding_rule": "round_down_50",
            "min_balance_ngn": 50.0,
            "floor_to_min_stake": True,
        }
        r1 = client.post("/api/connection/automation", json=payload, headers=headers(cid))
        assert r1.status_code == 200, r1.text
        auto = r1.json()["automation"]
        assert auto["stake_pct"] == 0.05
        assert auto["stake_mode"] == "percentage"
        assert auto["fixed_stake_ngn"] == 1000.0
        assert auto["min_stake_ngn"] == 50.0
        assert auto["max_stake_ngn"] == 5000.0
        assert auto["rounding_rule"] == "round_down_50"
        assert auto["min_balance_ngn"] == 50.0
        assert auto["floor_to_min_stake"] is True
        # First change from defaults clears stake_reviewed.
        assert r1.json()["lifecycle"]["stake_reviewed"] is False

        # Re-confirm stake_reviewed, then re-POST the exact same stake settings
        # (e.g. toggling interval or auto_scan): stake_reviewed MUST stay True (PR #61).
        svc._lifecycle.set_flags(cid, stake_reviewed=True)
        r2 = client.post(
            "/api/connection/automation",
            json={**payload, "interval_minutes": 20},
            headers=headers(cid),
        )
        assert r2.status_code == 200
        assert r2.json()["lifecycle"]["stake_reviewed"] is True

        # GET /api/connection returns persisted settings.
        r3 = client.get("/api/connection", headers=headers(cid))
        assert r3.status_code == 200
        assert r3.json()["automation"]["min_stake_ngn"] == 50.0
        assert r3.json()["automation"]["floor_to_min_stake"] is True

        # Fresh DashboardService loads persisted customer stake settings and sizes ₦587.15 -> ₦50.
        svc2 = DashboardService(settings)
        with customer_scope(cid):
            assert svc2._next_stake(587.15) == 50.0
        with customer_scope(OWNER_CUSTOMER_ID):
            assert svc2._next_stake(587.15) == 0.0

    def test_automation_validation_rejects_bad_stake_fields(self, conn_env) -> None:
        svc, client, headers, _ = conn_env
        cid = "habibat-test"
        svc._lifecycle.ensure_customer(cid)
        svc._lifecycle.set_flags(cid, connection_ready=True)

        bad_mode = client.post(
            "/api/connection/automation",
            json={"auto_scan_enabled": False, "stake_pct": 0.05, "stake_mode": "martingale"},
            headers=headers(cid),
        )
        assert bad_mode.status_code == 422

        bad_round = client.post(
            "/api/connection/automation",
            json={"auto_scan_enabled": False, "stake_pct": 0.05, "rounding_rule": "round_999"},
            headers=headers(cid),
        )
        assert bad_round.status_code == 422

        bad_min = client.post(
            "/api/connection/automation",
            json={"auto_scan_enabled": False, "stake_pct": 0.05, "min_stake_ngn": 5.0},
            headers=headers(cid),
        )
        assert bad_min.status_code == 422

        bad_range = client.post(
            "/api/connection/automation",
            json={
                "auto_scan_enabled": False,
                "stake_pct": 0.05,
                "min_stake_ngn": 500.0,
                "max_stake_ngn": 100.0,
            },
            headers=headers(cid),
        )
        assert bad_range.status_code == 400
