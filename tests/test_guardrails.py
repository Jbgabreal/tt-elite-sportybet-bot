"""Kill switch, stake sizing, daily caps, duplicate lock, odds-drift abort."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import AccaTicket, CleanLeg
from tests.conftest import make_match


def _ticket(*odds: float) -> AccaTicket:
    legs = []
    for i, o in enumerate(odds):
        m = make_match(f"A{i}", f"B{i}", f"A{i}", o, mid=f"m{i}")
        legs.append(CleanLeg(match=m))
    total = 1.0
    for o in odds:
        total *= o
    return AccaTicket(legs=legs, total_odds=round(total, 4), stake_share=1.0)


class TestModeGate:
    def test_dry_run_blocks_live(self, tmp_settings: Settings, ledger: Ledger) -> None:
        g = Guardrails(tmp_settings, ledger)
        d = g.assert_live_allowed(confirm_live=True)
        assert not d.allowed

    def test_live_requires_confirm_flag(self, tmp_path) -> None:
        settings = Settings(
            mode="live",
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
        )
        settings.ensure_dirs()
        g = Guardrails(settings, Ledger(settings.sqlite_path))
        assert not g.assert_live_allowed(confirm_live=False).allowed
        assert g.assert_live_allowed(confirm_live=True).allowed


class TestStakeSizing:
    def test_two_point_five_percent_of_balance(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        plan = g.size_stake(100_000)
        assert plan.stake_ngn == 2_500  # 2.5% default, already ₦100 multiple
        assert not plan.capped
        assert not plan.floored

    def test_hard_ceiling(self, tmp_settings: Settings, ledger: Ledger) -> None:
        g = Guardrails(tmp_settings, ledger)
        plan = g.size_stake(3_000_000)  # 2.5% = 75k → capped at 50k
        assert plan.stake_ngn == 50_000
        assert plan.capped

    def test_round_down_to_nearest_100_bukola_example(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        # 5% of ₦207,367.49 = ₦10,368.37 → ₦10,300
        settings = tmp_settings.model_copy(update={"stake_pct": 0.05})
        g = Guardrails(settings, ledger)
        plan = g.size_stake(207_367.49)
        assert plan.raw_stake_ngn == 10_368.37
        assert plan.stake_ngn == 10_300
        assert not plan.floored

    def test_exact_multiple_unchanged(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        settings = tmp_settings.model_copy(update={"stake_pct": 0.05})
        g = Guardrails(settings, ledger)
        plan = g.size_stake(200_000)  # 5% = 10_000 exactly
        assert plan.stake_ngn == 10_000
        assert not plan.floored

    def test_below_100_after_round_down_does_not_bump(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        settings = tmp_settings.model_copy(update={"stake_pct": 0.05})
        g = Guardrails(settings, ledger)
        plan = g.size_stake(1_000)  # 5% = 50 → ₦0 after floor-to-100
        assert plan.stake_ngn == 0
        assert plan.floored
        reason = g.below_min_stake_reason(plan)
        assert reason is not None
        assert "below minimum" in reason.lower()

    def test_float_edge_exact_multiple_not_truncated(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """0.05*200000 must stay ₦10,000 even if float is 9999.999…"""
        from tt_elite_bot.guardrails import floor_percent_stake_to_100

        # Simulate under-represented float near an exact ₦100 boundary.
        assert floor_percent_stake_to_100(9999.999999999998) == 10_000
        assert floor_percent_stake_to_100(0.05 * 200_000) == 10_000
        settings = tmp_settings.model_copy(update={"stake_pct": 0.05})
        g = Guardrails(settings, ledger)
        plan = g.size_stake(200_000)
        assert plan.stake_ngn == 10_000

    def test_share_split_rounds_down(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        plan = g.size_stake(100_000, share=0.5)  # 2.5% * 0.5 = 1250 → 1200
        assert plan.stake_ngn == 1_200

    def test_preflight_skips_when_rounded_stake_below_100(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        from tt_elite_bot.config import ExecutionMode
        from tt_elite_bot.strategy import AccaTicket, CleanLeg
        from tests.conftest import make_match

        settings = tmp_settings.model_copy(
            update={"stake_pct": 0.05, "mode": ExecutionMode.LIVE}
        )
        g = Guardrails(settings, ledger)
        leg = CleanLeg(
            match=make_match("A", "B", "A", 1.80, mid="m1", start="18:00"),
            reason="ok",
        )
        ticket = AccaTicket(
            legs=[leg], total_odds=1.80, stake_share=1.0, label="tiny"
        )
        pre = g.preflight(
            balance_ngn=1_000,
            ticket=ticket,
            confirm_live=True,
            ticket_id="t-tiny",
            require_live=False,
            acquire_lock=False,
        )
        assert pre.allowed is False
        assert any("below minimum" in r.lower() for r in pre.reasons)


class TestKillSwitch:
    def test_trips_at_five_consecutive_losses(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        for i in range(5):
            tid = f"t{i}"
            ledger.record_open_ticket(
                tid,
                booking_code="ABC123",
                total_odds=4.0,
                stake_ngn=1000,
                legs=[],
            )
            streak, tripped = g.on_ticket_settled(tid, "loss")
            if i < 4:
                assert not tripped
                assert streak == i + 1
            else:
                assert tripped
                assert streak == 5
        assert ledger.is_kill_switch_active()
        # dry_run does not enforce; hard check still sees the trip
        assert g.check_kill_switch().allowed
        assert not g.check_kill_switch(enforce=True).allowed

    def test_dry_run_does_not_enforce_5r_halt(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        ledger.activate_kill_switch("5 consecutive losses")
        ledger.set_consecutive_losses(5)
        g = Guardrails(tmp_settings, ledger)
        assert tmp_settings.mode.value == "dry_run"
        assert not g.kill_switch_enforced()
        assert g.check_kill_switch().allowed
        # Preflight must not fail on kill switch in dry_run
        decision = g.preflight(
            balance_ngn=10_000,
            ticket=_ticket(1.6, 1.8),
            confirm_live=False,
        )
        assert decision.allowed
        assert not any("Kill switch" in r for r in decision.reasons)

    def test_live_enforces_5r_halt(self, tmp_path) -> None:
        settings = Settings(
            mode="live",
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
        )
        settings.ensure_dirs()
        ledger = Ledger(settings.sqlite_path)
        ledger.activate_kill_switch("5 consecutive losses")
        ledger.set_consecutive_losses(5)
        g = Guardrails(settings, ledger)
        assert g.kill_switch_enforced()
        assert not g.check_kill_switch().allowed
        denied = g.preflight(
            balance_ngn=10_000,
            ticket=_ticket(1.6, 1.8),
            confirm_live=True,
        )
        assert not denied.allowed
        assert any("Kill switch" in r for r in denied.reasons)

    def test_win_resets_streak(self, tmp_settings: Settings, ledger: Ledger) -> None:
        g = Guardrails(tmp_settings, ledger)
        for i in range(3):
            ledger.record_open_ticket(
                f"l{i}", booking_code=None, total_odds=3.5, stake_ngn=500, legs=[]
            )
            g.on_ticket_settled(f"l{i}", "loss")
        ledger.record_open_ticket(
            "w1", booking_code=None, total_odds=3.5, stake_ngn=500, legs=[]
        )
        streak, tripped = g.on_ticket_settled("w1", "win")
        assert streak == 0 and not tripped

    def test_reset_kill_switch_cli_path(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        ledger.activate_kill_switch("test")
        ledger.set_consecutive_losses(5)
        g = Guardrails(tmp_settings, ledger)
        g.reset_kill_switch()
        assert not ledger.is_kill_switch_active()
        assert ledger.get_consecutive_losses() == 0


class TestDailyCaps:
    def test_max_daily_bets(self, tmp_settings: Settings, ledger: Ledger) -> None:
        tmp_settings.max_daily_bets = 2
        g = Guardrails(tmp_settings, ledger)
        ledger.increment_daily_bet(100)
        ledger.increment_daily_bet(100)
        assert not g.check_daily_caps().allowed

    def test_max_daily_loss(self, tmp_settings: Settings, ledger: Ledger) -> None:
        tmp_settings.max_daily_loss_ngn = 1000
        g = Guardrails(tmp_settings, ledger)
        ledger.add_daily_loss(1000)
        d = g.check_daily_caps()
        assert not d.allowed
        assert any("LOSS" in r for r in d.reasons)


class TestDuplicateLock:
    def test_blocks_second_ticket_same_matches(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        t1 = _ticket(1.6, 1.7, 1.8)
        assert g.check_and_lock_ticket(t1, ticket_id="t1").allowed
        t2 = _ticket(1.6, 1.7, 1.8)
        # same match ids
        denied = g.check_and_lock_ticket(t2, ticket_id="t2")
        assert not denied.allowed
        assert any("Duplicate" in r for r in denied.reasons)


class TestOddsDrift:
    def test_abort_on_short_leg(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        expected = _ticket(1.6, 1.7).legs
        slip = [
            {"match_id": expected[0].match_id, "selection": "A0", "odds": 1.30},
            {"match_id": expected[1].match_id, "selection": "A1", "odds": 1.70},
        ]
        result = g.check_odds_drift(
            expected,
            slip_legs=slip,
            slip_total_odds=2.21,
            slip_stake=1000,
            planned_stake=1000,
        )
        assert not result.ok
        assert any(
            "short price" in r or "Live odds re-validation" in r or "banned short" in r
            for r in result.reasons
        )

    def test_abort_on_total_below_3(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        expected = _ticket(1.5, 1.5).legs
        slip = [
            {"match_id": expected[0].match_id, "selection": "A0", "odds": 1.5},
            {"match_id": expected[1].match_id, "selection": "A1", "odds": 1.5},
        ]
        result = g.check_odds_drift(
            expected,
            slip_legs=slip,
            slip_total_odds=2.25,
            slip_stake=1000,
            planned_stake=1000,
        )
        assert not result.ok
        assert any("Total odds drifted" in r for r in result.reasons)

    def test_abort_on_stake_mismatch(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        expected = _ticket(1.8, 1.9).legs
        slip = [
            {"match_id": expected[0].match_id, "selection": "A0", "odds": 1.8},
            {"match_id": expected[1].match_id, "selection": "A1", "odds": 1.9},
        ]
        result = g.check_odds_drift(
            expected,
            slip_legs=slip,
            slip_total_odds=3.42,
            slip_stake=500,
            planned_stake=1000,
        )
        assert not result.ok
        assert any("Stake mismatch" in r for r in result.reasons)

    def test_abort_on_unexpected_legs(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        expected = _ticket(1.8, 1.9).legs
        slip = [
            {"match_id": expected[0].match_id, "selection": "A0", "odds": 1.8},
            {"match_id": "extra", "selection": "X", "odds": 1.9},
        ]
        result = g.check_odds_drift(
            expected,
            slip_legs=slip,
            slip_total_odds=3.42,
            slip_stake=1000,
            planned_stake=1000,
        )
        assert not result.ok
        assert any("Unexpected" in r for r in result.reasons)

    def test_ok_when_aligned(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        expected = _ticket(1.8, 1.9).legs
        slip = [
            {"match_id": expected[0].match_id, "selection": "A0", "odds": 1.8},
            {"match_id": expected[1].match_id, "selection": "A1", "odds": 1.9},
        ]
        result = g.check_odds_drift(
            expected,
            slip_legs=slip,
            slip_total_odds=3.42,
            slip_stake=1000,
            planned_stake=1000,
        )
        assert result.ok
