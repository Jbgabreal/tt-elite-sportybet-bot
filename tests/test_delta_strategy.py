"""Delta strategy profile: gamma legs, 2-folds only, Model A recovery, gates."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tt_elite_bot.config import ExecutionMode, Settings
from tt_elite_bot.delta_recovery import (
    DEFAULT_DELTA_BASE_TARGET_NGN,
    DeltaRecoveryState,
    DeltaRecoveryStore,
    ceil_stake_to_100,
    compute_delta_stake_ngn,
    transition_delta_state,
)
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.h2h import SameDayForm
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.placement import rebuild_tickets
from tt_elite_bot.strategy import (
    BET_TYPE_ACCA,
    BET_TYPE_SINGLE,
    AccaTicket,
    CleanLeg,
    build_independent_accas,
    build_session_tickets,
    verify_legs_h2h,
)
from tt_elite_bot.strategy_profiles import VALID_STRATEGY_PROFILES, normalize_strategy_profile
from tt_elite_bot.web.connection import ConnectionAutomationRequest
from tt_elite_bot.web.schemas import DashboardSettingsUpdate
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match
from tests.test_strategy_bukola_rules import FakeH2H, _strong_report


def _client(opp_net: int | None) -> FakeH2H:
    client = FakeH2H({("A", "B"): _strong_report("A", "B", "A", 7, 3)})
    forms = {
        "a": SameDayForm("A", wins=2, losses=0, status="verified"),
        "b": SameDayForm(
            "B",
            wins=max(opp_net or 0, 0),
            losses=max(-(opp_net or 0), 0),
            status="verified" if opp_net is not None else "unknown",
        ),
    }
    client.same_day_form_for = lambda player, ledger=None: forms[player.lower()]  # type: ignore[attr-defined]
    return client


def _clean(a: str, b: str, sel: str, odds: float, *, mid: str) -> CleanLeg:
    return CleanLeg(
        match=make_match(a, b, sel, odds, mid=mid, game_id=mid.lstrip("m")),
        reason="ok",
        h2h_strong=True,
    )


# ---------------------------------------------------------------------------
# Profile registry / API
# ---------------------------------------------------------------------------


def test_delta_is_a_valid_strategy_profile() -> None:
    assert "delta" in VALID_STRATEGY_PROFILES
    assert normalize_strategy_profile("Delta") == "delta"
    assert DashboardSettingsUpdate(strategy_profile="delta").strategy_profile == "delta"
    assert ConnectionAutomationRequest(
        auto_scan_enabled=True, strategy_profile="delta", stake_pct=0.05
    ).strategy_profile == "delta"
    from pydantic import ValidationError

    req = ConnectionAutomationRequest(
        auto_scan_enabled=False,
        stake_pct=0.05,
        delta_base_target_ngn=1500.0,
    )
    assert req.delta_base_target_ngn == 1500.0
    with pytest.raises(ValidationError):
        ConnectionAutomationRequest(
            auto_scan_enabled=False, stake_pct=0.05, delta_base_target_ngn=50.0
        )


def test_delta_leg_filtering_matches_gamma(tmp_settings: Settings, ledger: Ledger) -> None:
    delta = tmp_settings.model_copy(update={"strategy_profile": "delta"})
    gamma = tmp_settings.model_copy(update={"strategy_profile": "gamma"})
    for net in (0, 1):
        for profile in (delta, gamma):
            clean, rejected, _ = verify_legs_h2h(
                [make_match("A", "B", "A", 1.70)], _client(net), ledger, settings=profile
            )
            assert not clean
            assert f"[{profile.strategy_profile}]" in rejected[0].reason
    for net in (-1, -2):
        for profile in (delta, gamma):
            clean, rejected, _ = verify_legs_h2h(
                [make_match("A", "B", "A", 1.70)], _client(net), ledger, settings=profile
            )
            assert len(clean) == 1 and not rejected

    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)],
        _client(None),
        ledger,
        settings=delta.model_copy(update={"same_day_form_fail_closed": True}),
    )
    assert not clean
    assert "opponent same-day form unavailable [delta]" in rejected[0].reason


def test_alpha_beta_gamma_unchanged_by_delta_registry(tmp_settings: Settings, ledger: Ledger) -> None:
    # Alpha still allows positive opponent net.
    alpha = tmp_settings.model_copy(update={"strategy_profile": "alpha"})
    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)], _client(1), ledger, settings=alpha
    )
    assert len(clean) == 1 and not rejected
    # Beta still allows net 0.
    beta = tmp_settings.model_copy(update={"strategy_profile": "beta"})
    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)], _client(0), ledger, settings=beta
    )
    assert len(clean) == 1 and not rejected


# ---------------------------------------------------------------------------
# 2-fold only / one acca per rebuild under delta overlays
# ---------------------------------------------------------------------------


def test_delta_effective_settings_force_two_folds_only(tmp_path: Path, tmp_settings: Settings) -> None:
    svc = DashboardService(tmp_settings.model_copy(update={"sqlite_path": tmp_path / "d.db"}))
    svc.ledger.set_dashboard_setting("strategy_profile", "delta")
    eff = svc.effective_settings()
    assert eff.strategy_profile == "delta"
    assert eff.place_clean_singles is False
    assert eff.max_acca_legs == 2
    assert eff.prefer_two_folds is True


def test_delta_skips_singles_and_builds_only_two_folds(tmp_settings: Settings) -> None:
    settings = tmp_settings.model_copy(
        update={
            "strategy_profile": "delta",
            "place_clean_singles": False,
            "max_acca_legs": 2,
            "prefer_two_folds": True,
            "min_acca_odds": 2.00,
        }
    )
    legs = [
        _clean("A1", "B1", "A1", 1.50, mid="m1"),
        _clean("A2", "B2", "A2", 1.55, mid="m2"),
        _clean("A3", "B3", "A3", 1.60, mid="m3"),
        _clean("A4", "B4", "A4", 1.65, mid="m4"),
    ]
    tickets = build_session_tickets(legs, settings)
    assert all(len(t.legs) == 2 for t in tickets)
    assert all(getattr(t, "bet_type", "") == BET_TYPE_ACCA for t in tickets)
    singles, _, _ = rebuild_tickets(
        legs, settings, exclude_keys=set(), bet_type=BET_TYPE_SINGLE
    )
    assert singles == []
    accas, _, _ = rebuild_tickets(
        legs, settings, exclude_keys=set(), bet_type=BET_TYPE_ACCA
    )
    assert accas
    assert all(len(t.legs) == 2 for t in accas)
    assert all(t.total_odds + 1e-9 >= 2.00 for t in accas)


# ---------------------------------------------------------------------------
# Model A stake math + state machine + idempotency
# ---------------------------------------------------------------------------


def test_ceil_stake_to_100() -> None:
    assert ceil_stake_to_100(0) == 0.0
    assert ceil_stake_to_100(1) == 100.0
    assert ceil_stake_to_100(100) == 100.0
    assert ceil_stake_to_100(100.01) == 200.0
    assert ceil_stake_to_100(2500) == 2500.0


def test_model_a_stake_steps() -> None:
    # step 1, L=0, odds=2.50 → (0+2500)/1.5 = 1666.67 → ₦1700
    assert compute_delta_stake_ngn(
        step=1, cycle_lost_ngn=0.0, base_target_ngn=2500.0, odds=2.50
    ) == 1700.0
    # step 2, L=1700, odds=2.50 → (1700+5000)/1.5 = 4466.67 → ₦4500
    assert compute_delta_stake_ngn(
        step=2, cycle_lost_ngn=1700.0, base_target_ngn=2500.0, odds=2.50
    ) == 4500.0
    # step 3, L=6200, odds=2.20 → (6200+7500)/1.2 = 11416.67 → ₦11500
    assert compute_delta_stake_ngn(
        step=3, cycle_lost_ngn=6200.0, base_target_ngn=2500.0, odds=2.20
    ) == 11500.0


def test_transition_win_loss_void() -> None:
    base = DeltaRecoveryState(step=2, cycle_lost_ngn=1700.0, base_target_ngn=2500.0)
    won = transition_delta_state(base, result="win", stake_ngn=4500.0)
    assert won.step == 1 and won.cycle_lost_ngn == 0.0
    lost = transition_delta_state(base, result="loss", stake_ngn=4500.0)
    assert lost.step == 3 and lost.cycle_lost_ngn == 6200.0
    voided = transition_delta_state(base, result="void", stake_ngn=4500.0)
    assert voided.step == 2 and voided.cycle_lost_ngn == 1700.0


def test_delta_recovery_idempotent_settlement(ledger: Ledger) -> None:
    store = DeltaRecoveryStore(ledger)
    store.mark_owned_ticket("t1")
    ok1, state1 = store.apply_settlement(
        ticket_id="t1", result="loss", stake_ngn=1700.0
    )
    assert ok1 is True
    assert state1.step == 2 and state1.cycle_lost_ngn == 1700.0
    ok2, state2 = store.apply_settlement(
        ticket_id="t1", result="loss", stake_ngn=1700.0
    )
    assert ok2 is False
    assert state2.step == 2 and state2.cycle_lost_ngn == 1700.0


def test_delta_recovery_ignores_unowned_and_ambiguous(ledger: Ledger) -> None:
    store = DeltaRecoveryStore(ledger)
    ok, state = store.apply_settlement(
        ticket_id="other", result="loss", stake_ngn=1000.0, require_owned=True
    )
    assert ok is False and state.step == 1
    store.mark_owned_ticket("t2")
    ok, state = store.apply_settlement(
        ticket_id="t2", result="unknown", stake_ngn=1000.0
    )
    assert ok is False and state.step == 1


def test_guardrails_delta_size_stake_and_insufficient_balance(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    settings = tmp_settings.model_copy(
        update={"strategy_profile": "delta", "delta_base_target_ngn": 2500.0}
    )
    store = DeltaRecoveryStore(ledger)
    store.set_state(DeltaRecoveryState(step=1, cycle_lost_ngn=0.0, base_target_ngn=2500.0))
    g = Guardrails(settings, ledger)
    plan = g.size_stake(50_000.0, total_odds=2.50)
    assert plan.stake_ngn == 1700.0
    assert g.below_min_stake_reason(plan) is None

    poor = g.size_stake(500.0, total_odds=2.50)
    reason = g.below_min_stake_reason(poor)
    assert reason is not None
    assert "Insufficient balance" in reason
    assert "1700" in reason


def test_sync_delta_recovery_from_settled_tickets(ledger: Ledger) -> None:
    store = DeltaRecoveryStore(ledger)
    ledger.record_open_ticket(
        "live-1",
        booking_code="ABC123",
        total_odds=2.5,
        stake_ngn=1700.0,
        legs=[{"match_id": "1", "selection": "A", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    store.mark_owned_ticket("live-1")
    ledger.settle_ticket("live-1", "loss")
    applied = ledger.sync_delta_recovery_from_settled_tickets()
    assert applied == 1
    state = store.get_state()
    assert state.step == 2 and state.cycle_lost_ngn == 1700.0
    # Second sync is a no-op (idempotent).
    assert ledger.sync_delta_recovery_from_settled_tickets() == 0


# ---------------------------------------------------------------------------
# Sequential gating + 5R bypass
# ---------------------------------------------------------------------------


def _delta_live_svc(tmp_path: Path, tmp_settings: Settings, *, name: str) -> DashboardService:
    settings = tmp_settings.model_copy(
        update={
            "sqlite_path": tmp_path / f"{name}.db",
            "strategy_profile": "delta",
            "execution_mode": ExecutionMode.LIVE,
            # Match Delta dashboard floor (legacy 3.00 migrates to 2.00).
            "min_acca_odds": 2.00,
        }
    )
    svc = DashboardService(settings)
    svc.ledger.set_dashboard_setting("strategy_profile", "delta")
    return svc


def _delta_place_settings(svc: DashboardService) -> Settings:
    """Effective Delta settings with a qualifying 2-fold odds floor."""
    return svc.effective_settings().model_copy(update={"min_acca_odds": 2.00})


def _two_clean_legs() -> list[CleanLeg]:
    return [
        _clean("A1", "B1", "A1", 1.50, mid="m1"),
        _clean("A2", "B2", "A2", 1.55, mid="m2"),
    ]


def test_has_open_owned_tickets_scopes_to_delta_owned_and_mode(
    ledger: Ledger,
) -> None:
    store = DeltaRecoveryStore(ledger)
    ledger.record_open_ticket(
        "stale-pre-delta",
        booking_code="STALE1",
        total_odds=2.4,
        stake_ngn=1000.0,
        legs=[{"match_id": "1", "selection": "A", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    assert store.has_open_owned_tickets(modes={"live"}) is False

    ledger.record_open_ticket(
        "delta-live",
        booking_code="DLIVE1",
        total_odds=2.5,
        stake_ngn=1700.0,
        legs=[{"match_id": "2", "selection": "B", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    store.mark_owned_ticket("delta-live")
    assert "delta-live" in store.get_owned_ticket_ids()
    assert store.has_open_owned_tickets(modes={"live"}) is True
    assert store.has_open_owned_tickets(modes={"dry_run", "paper"}) is False

    ledger.record_open_ticket(
        "delta-paper",
        booking_code="DPAPR1",
        total_odds=2.5,
        stake_ngn=1700.0,
        legs=[{"match_id": "3", "selection": "C", "odds": 1.5}],
        mode="paper",
        bet_type="acca",
    )
    store.mark_owned_ticket("delta-paper")
    assert store.has_open_owned_tickets(modes={"dry_run", "paper"}) is True

    ledger.settle_ticket("delta-live", "win")
    assert store.has_open_owned_tickets(modes={"live"}) is False


def test_delta_sequential_gate_blocks_while_delta_owned_open(
    tmp_path: Path, tmp_settings: Settings
) -> None:
    svc = _delta_live_svc(tmp_path, tmp_settings, name="seq")
    svc.ledger.record_open_ticket(
        "open-1",
        booking_code="OPEN01",
        total_odds=2.4,
        stake_ngn=1700.0,
        legs=[{"match_id": "9", "selection": "X", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    DeltaRecoveryStore(svc.ledger).mark_owned_ticket("open-1")
    place_settings = _delta_place_settings(svc)
    guards = Guardrails(place_settings, svc.ledger)
    driver = MagicMock()
    placed, pending, stakes, codes, status, reason = svc._live_rebuild_place_loop(
        driver=driver,
        guards=guards,
        settings=place_settings,
        clean_legs=_two_clean_legs(),
        balance_ngn=50_000.0,
        open_bet_keys=set(),
        booking_codes=[],
    )
    assert status == "PASS"
    assert "sequential gate" in reason.lower()
    assert placed == []
    driver.place_bet.assert_not_called()


def test_delta_sequential_gate_ignores_stale_non_delta_open(
    tmp_path: Path, tmp_settings: Settings
) -> None:
    """Pre-Delta / non-owned open rows must not permanently block Delta."""
    svc = _delta_live_svc(tmp_path, tmp_settings, name="stale")
    svc.ledger.record_open_ticket(
        "stale-gamma",
        booking_code="GAMMA1",
        total_odds=3.2,
        stake_ngn=500.0,
        legs=[{"match_id": "19", "selection": "Z", "odds": 1.6}],
        mode="live",
        bet_type="acca",
    )
    assert svc.ledger.has_open_tickets() is True
    assert (
        DeltaRecoveryStore(svc.ledger).has_open_owned_tickets(modes={"live"})
        is False
    )
    place_settings = _delta_place_settings(svc)
    guards = Guardrails(place_settings, svc.ledger)
    driver = MagicMock()
    _placed, _pending, _stakes, _codes, status, reason = svc._live_rebuild_place_loop(
        driver=driver,
        guards=guards,
        settings=place_settings,
        clean_legs=_two_clean_legs(),
        balance_ngn=50_000.0,
        open_bet_keys=set(),
        booking_codes=[],
    )
    assert "sequential gate" not in reason.lower()
    # Gate cleared; placement may still PASS for unrelated mock/driver reasons.
    assert status in {"PASS", "QUALIFY"}


@pytest.mark.parametrize("settle_result", ["win", "loss"])
def test_delta_resumes_after_owned_settlement(
    tmp_path: Path, tmp_settings: Settings, settle_result: str
) -> None:
    svc = _delta_live_svc(tmp_path, tmp_settings, name=f"resume-{settle_result}")
    store = DeltaRecoveryStore(svc.ledger)
    svc.ledger.record_open_ticket(
        "open-2",
        booking_code="OPEN02",
        total_odds=2.4,
        stake_ngn=1700.0,
        legs=[{"match_id": "9", "selection": "X", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    store.mark_owned_ticket("open-2")
    assert store.has_open_owned_tickets(modes={"live"}) is True
    assert svc.ledger.has_open_tickets() is True

    place_settings = _delta_place_settings(svc)
    guards = Guardrails(place_settings, svc.ledger)
    driver = MagicMock()
    _p, _pend, _st, _c, status, reason = svc._live_rebuild_place_loop(
        driver=driver,
        guards=guards,
        settings=place_settings,
        clean_legs=_two_clean_legs(),
        balance_ngn=50_000.0,
        open_bet_keys=set(),
        booking_codes=[],
    )
    assert status == "PASS"
    assert "sequential gate" in reason.lower()
    driver.place_bet.assert_not_called()

    svc.ledger.settle_ticket("open-2", settle_result)
    assert store.has_open_owned_tickets(modes={"live"}) is False
    assert svc.ledger.has_open_tickets() is False

    _p2, _pend2, _st2, _c2, status2, reason2 = svc._live_rebuild_place_loop(
        driver=driver,
        guards=guards,
        settings=place_settings,
        clean_legs=_two_clean_legs(),
        balance_ngn=50_000.0,
        open_bet_keys=set(),
        booking_codes=[],
    )
    assert "sequential gate" not in reason2.lower()
    assert status2 in {"PASS", "QUALIFY"}


def test_delta_sequential_gate_not_reported_without_qualifying_two_fold(
    tmp_path: Path, tmp_settings: Settings
) -> None:
    """0/1 clean legs keep the normal PASS reason even with a Delta-owned open."""
    svc = _delta_live_svc(tmp_path, tmp_settings, name="nolegs")
    svc.ledger.record_open_ticket(
        "delta-open",
        booking_code="DOPEN1",
        total_odds=2.4,
        stake_ngn=1700.0,
        legs=[{"match_id": "9", "selection": "X", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    DeltaRecoveryStore(svc.ledger).mark_owned_ticket("delta-open")
    place_settings = _delta_place_settings(svc)
    guards = Guardrails(place_settings, svc.ledger)
    driver = MagicMock()

    for clean_legs in ([], [_clean("A1", "B1", "A1", 1.50, mid="m1")]):
        _p, _pend, _st, _c, status, reason = svc._live_rebuild_place_loop(
            driver=driver,
            guards=guards,
            settings=place_settings,
            clean_legs=clean_legs,
            balance_ngn=50_000.0,
            open_bet_keys=set(),
            booking_codes=[],
        )
        assert status == "PASS"
        assert "sequential gate" not in reason.lower()
        assert "no acca" in reason.lower() or "available legs" in reason.lower()
    driver.place_bet.assert_not_called()


def test_delta_bypasses_5r_kill_switch(tmp_settings: Settings, ledger: Ledger) -> None:
    settings = tmp_settings.model_copy(
        update={
            "strategy_profile": "delta",
            "mode": ExecutionMode.LIVE,
            "max_consecutive_losses": 5,
        }
    )
    ledger.activate_kill_switch("5 consecutive losses")
    g = Guardrails(settings, ledger)
    assert g.kill_switch_enforced() is False
    assert g.check_kill_switch(enforce=True).allowed is True

    # Settling a loss under delta must not trip / advance 5R.
    ledger.reset_kill_switch()
    ledger.set_consecutive_losses(4)
    ledger.record_open_ticket(
        "d1",
        booking_code="D1",
        total_odds=2.5,
        stake_ngn=1700.0,
        legs=[{"match_id": "1", "selection": "A", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    DeltaRecoveryStore(ledger).mark_owned_ticket("d1")
    streak, tripped = g.on_ticket_settled("d1", "loss")
    assert tripped is False
    assert streak == 4  # unchanged
    assert ledger.is_kill_switch_active() is False
    # Recovery still advanced.
    state = DeltaRecoveryStore(ledger).get_state()
    assert state.step == 2 and state.cycle_lost_ngn == 1700.0


def test_alpha_still_trips_5r(tmp_settings: Settings, ledger: Ledger) -> None:
    settings = tmp_settings.model_copy(
        update={
            "strategy_profile": "alpha",
            "mode": ExecutionMode.LIVE,
            "max_consecutive_losses": 5,
        }
    )
    ledger.set_consecutive_losses(4)
    ledger.record_open_ticket(
        "a1",
        booking_code="A1",
        total_odds=2.5,
        stake_ngn=1000.0,
        legs=[{"match_id": "1", "selection": "A", "odds": 1.5}],
        mode="live",
        bet_type="acca",
    )
    g = Guardrails(settings, ledger)
    streak, tripped = g.on_ticket_settled("a1", "loss")
    assert tripped is True
    assert streak == 5
    assert ledger.is_kill_switch_active() is True


def test_delta_dashboard_reset_and_visibility(tmp_path: Path, tmp_settings: Settings) -> None:
    svc = DashboardService(tmp_settings.model_copy(update={"sqlite_path": tmp_path / "vis.db"}))
    svc.ledger.set_dashboard_setting("strategy_profile", "delta")
    store = DeltaRecoveryStore(svc.ledger)
    store.set_state(DeltaRecoveryState(step=3, cycle_lost_ngn=6200.0, base_target_ngn=2500.0))
    settings_out = svc.get_settings()
    assert settings_out.strategy_profile == "delta"
    assert settings_out.delta_recovery is not None
    assert settings_out.delta_recovery.step == 3
    assert settings_out.delta_recovery.cycle_lost_ngn == 6200.0

    msg = svc.reset_delta_recovery()
    assert msg.ok
    state = store.get_state()
    assert state.step == 1 and state.cycle_lost_ngn == 0.0

    updated = svc.update_settings(
        DashboardSettingsUpdate(delta_base_target_ngn=3000.0, reset_delta_recovery=True)
    )
    assert updated.delta_recovery is not None
    assert updated.delta_recovery.base_target_ngn == 3000.0
    assert updated.delta_recovery.step == 1


def test_delta_isolation_between_customers(tmp_path: Path, tmp_settings: Settings) -> None:
    db = tmp_path / "iso.db"
    owner = Ledger(db, customer_id="owner")
    habibat = Ledger(db, customer_id="habibat-test")
    owner.set_dashboard_setting("strategy_profile", "gamma")
    habibat.set_dashboard_setting("strategy_profile", "delta")
    DeltaRecoveryStore(habibat).set_state(
        DeltaRecoveryState(step=2, cycle_lost_ngn=1700.0, base_target_ngn=2500.0)
    )
    assert owner.get_dashboard_setting("strategy_profile") == "gamma"
    assert habibat.get_dashboard_setting("strategy_profile") == "delta"
    assert DeltaRecoveryStore(owner).get_state().step == 1
    assert DeltaRecoveryStore(habibat).get_state().step == 2


def test_connection_automation_syncs_delta_base_without_resetting_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wagerly automation sync may change ₦ base while a recovery cycle is open."""
    import json

    from fastapi.testclient import TestClient

    from tt_elite_bot.config import load_settings
    from tt_elite_bot.customer_runtime import customer_scope
    from tt_elite_bot.jwt_auth import ROLE_CUSTOMER, mint_test_token
    from tt_elite_bot.web.app import create_app

    secret = "test-hmac-secret-key-32bytes-min!!"
    monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": secret}))
    monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
    monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")

    settings = load_settings(
        sqlite_path=tmp_path / "delta_conn.db",
        user_data_dir=tmp_path / ".browser_profile",
        artifacts_dir=tmp_path / "artifacts",
    )
    svc = DashboardService(settings)
    client = TestClient(create_app(service=svc))
    cid = "habibat-test"

    def headers() -> dict[str, str]:
        # Fresh JWT per call — engine jti is single-use.
        tok = mint_test_token(
            secret=secret, kid="k1", customer_id=cid, role=ROLE_CUSTOMER
        )
        return {"Authorization": f"Bearer {tok}"}

    svc._lifecycle.ensure_customer(cid)
    svc._lifecycle.set_flags(cid, connection_ready=True)
    with customer_scope(cid):
        svc.ledger.set_dashboard_setting("strategy_profile", "delta")
        store = DeltaRecoveryStore(svc.ledger)
        store.set_state(
            DeltaRecoveryState(step=3, cycle_lost_ngn=6200.0, base_target_ngn=2500.0)
        )

    payload = {
        "auto_scan_enabled": False,
        "stake_pct": 0.05,
        "interval_minutes": 20,
        "live": False,
        "strategy_profile": "delta",
        "delta_base_target_ngn": 1500.0,
    }
    r = client.post("/api/connection/automation", json=payload, headers=headers())
    assert r.status_code == 200, r.text
    auto = r.json()["automation"]
    assert auto["delta_base_target_ngn"] == 1500.0

    with customer_scope(cid):
        state = DeltaRecoveryStore(svc.ledger).get_state()
    assert state.base_target_ngn == 1500.0
    assert state.step == 3
    assert state.cycle_lost_ngn == 6200.0

    # Omitted field leaves base (and cycle) unchanged.
    omit_base = {k: v for k, v in payload.items() if k != "delta_base_target_ngn"}
    omit_base["interval_minutes"] = 30
    r2 = client.post(
        "/api/connection/automation",
        json=omit_base,
        headers=headers(),
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["automation"]["delta_base_target_ngn"] == 1500.0
    with customer_scope(cid):
        state2 = DeltaRecoveryStore(svc.ledger).get_state()
    assert state2.base_target_ngn == 1500.0
    assert state2.step == 3
    assert state2.cycle_lost_ngn == 6200.0

    # GET status also surfaces the current base.
    r3 = client.get("/api/connection", headers=headers())
    assert r3.status_code == 200
    assert r3.json()["automation"]["delta_base_target_ngn"] == 1500.0

    # Reject below-floor values.
    bad = client.post(
        "/api/connection/automation",
        json={**payload, "delta_base_target_ngn": 50.0},
        headers=headers(),
    )
    assert bad.status_code == 422
