"""Tests for isolating Wagerly customer accounts from the owner's 5R kill switch."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from tt_elite_bot.config import ExecutionMode, Settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.customer_lifecycle import STATE_ACTIVE, STATE_PAUSED
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.web.service import DashboardService


def _make_service(tmp_path: Path) -> DashboardService:
    settings = Settings(
        sqlite_path=tmp_path / "tt_elite.db",
        user_data_dir=tmp_path / "browser_profile",
        execution_mode=ExecutionMode.LIVE,
    )
    return DashboardService(settings)


def _activate_live_customer(svc: DashboardService, cid: str) -> None:
    svc._lifecycle.set_state(cid, STATE_ACTIVE)
    svc._lifecycle.set_flags(
        cid,
        connection_ready=True,
        stake_reviewed=True,
        guard_reviewed=True,
        admin_activated=True,
    )
    fresh = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with customer_scope(cid):
        svc.ledger.set_dashboard_setting("execution_mode", "live")
        svc.ledger.set_dashboard_setting("live_confirmed", "1")
        svc._balance_ngn = 5000.0
        svc._balance_observed_at = fresh
        svc.ledger.set_meta("balance_observed_at", fresh)


def test_owner_kill_switch_does_not_block_active_customer(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _activate_live_customer(svc, OWNER_CUSTOMER_ID)
    _activate_live_customer(svc, "habibat-test")

    # Trip owner's personal 5-loss kill switch.
    with customer_scope(OWNER_CUSTOMER_ID):
        svc.ledger.activate_kill_switch("5 consecutive losses from SportyBet Bet History (limit 5) via scan")

    # Owner is blocked by the kill switch.
    owner_ok, owner_reasons = svc.evaluate_placement_allowed(OWNER_CUSTOMER_ID)
    assert owner_ok is False
    assert any("kill switch" in r.lower() for r in owner_reasons)

    # Customer remains unblocked.
    cust_ok, cust_reasons = svc.evaluate_placement_allowed("habibat-test")
    assert cust_ok is True
    assert cust_reasons == []


def test_history_streak_does_not_trip_customer_kill_switch(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _activate_live_customer(svc, "habibat-test")
    _activate_live_customer(svc, OWNER_CUSTOMER_ID)

    # Customer's personal SportyBet Bet History has 5 old losses -> must NOT trip kill switch.
    with customer_scope("habibat-test"):
        svc._apply_history_streak(5, source="scan")
        assert svc.ledger.is_kill_switch_active() is False
        guards = Guardrails(svc.effective_settings(), svc.ledger)
        assert guards.kill_switch_enforced() is False
        assert guards.check_kill_switch(enforce=True).allowed is True

    cust_ok, cust_reasons = svc.evaluate_placement_allowed("habibat-test")
    assert cust_ok is True
    assert cust_reasons == []

    # Even if a customer row already had kill_switch=1 from an earlier run, placement is not blocked by it.
    with customer_scope("habibat-test"):
        svc.ledger.activate_kill_switch("stale 5 consecutive losses")
    cust_ok2, cust_reasons2 = svc.evaluate_placement_allowed("habibat-test")
    assert cust_ok2 is True
    assert cust_reasons2 == []

    # Owner's own Bet History streak still trips the owner kill switch as before.
    with customer_scope(OWNER_CUSTOMER_ID):
        svc._apply_history_streak(5, source="scan")
        assert svc.ledger.is_kill_switch_active() is True
    owner_ok, owner_reasons = svc.evaluate_placement_allowed(OWNER_CUSTOMER_ID)
    assert owner_ok is False
    assert any("kill switch" in r.lower() for r in owner_reasons)


def test_customer_pause_and_missing_prerequisites_still_block(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _activate_live_customer(svc, "habibat-test")

    # Missing stake_reviewed blocks placement.
    svc._lifecycle.set_flags("habibat-test", stake_reviewed=False)
    ok_stake, reasons_stake = svc.evaluate_placement_allowed("habibat-test")
    assert ok_stake is False
    assert any("prerequisite" in r.lower() for r in reasons_stake)

    # Restore stake_reviewed, then pause customer -> blocks placement.
    svc._lifecycle.set_flags("habibat-test", stake_reviewed=True)
    svc._lifecycle.set_state("habibat-test", STATE_PAUSED, reason="customer paused")
    ok_paused, reasons_paused = svc.evaluate_placement_allowed("habibat-test")
    assert ok_paused is False
    assert any("paused" in r.lower() for r in reasons_paused)
