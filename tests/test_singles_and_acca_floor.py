"""Singles + accas ≥2.00: selection, open-single-in-acca, exact-dup, stake floor."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.placement import combo_signature, rebuild_tickets
from tt_elite_bot.strategy import (
    BET_TYPE_ACCA,
    BET_TYPE_SINGLE,
    AccaTicket,
    CleanLeg,
    build_clean_singles,
    build_independent_accas,
    build_session_tickets,
)
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match


def _leg(a: str, b: str, sel: str, odds: float, *, mid: str | None = None) -> CleanLeg:
    return CleanLeg(
        match=make_match(a, b, sel, odds, mid=mid or f"{a}|{b}|{sel}".lower()),
        h2h_strong=True,
    )


def _settings_2(tmp_settings: Settings) -> Settings:
    return tmp_settings.model_copy(
        update={
            "min_acca_odds": 2.00,
            "preferred_acca_odds": 4.00,
            "prefer_two_folds": True,
            "place_clean_singles": True,
            "stake_pct": 0.05,
        }
    )


class TestSinglesPlacementSelection:
    def test_every_clean_leg_becomes_a_single(
        self, tmp_settings: Settings
    ) -> None:
        settings = _settings_2(tmp_settings)
        legs = [
            _leg("A", "B", "A", 1.55),
            _leg("C", "D", "C", 1.70),
            _leg("E", "F", "E", 1.90),
        ]
        singles = build_clean_singles(legs, settings)
        assert len(singles) == 3
        assert all(t.is_single for t in singles)
        assert all(t.bet_type == BET_TYPE_SINGLE for t in singles)
        assert all(t.stake_share == 1.0 for t in singles)
        assert {t.legs[0].selection for t in singles} == {"A", "C", "E"}

    def test_place_clean_singles_off_emits_no_singles(
        self, tmp_settings: Settings
    ) -> None:
        settings = _settings_2(tmp_settings).model_copy(
            update={"place_clean_singles": False}
        )
        legs = [_leg("A", "B", "A", 1.80), _leg("C", "D", "C", 1.80)]
        assert build_clean_singles(legs, settings) == []
        session = build_session_tickets(legs, settings)
        assert session
        assert all(not t.is_single for t in session)


class TestAccaFormationAtTwo:
    def test_two_fold_over_2_00_qualifies(
        self, tmp_settings: Settings
    ) -> None:
        settings = _settings_2(tmp_settings)
        # 1.50 * 1.50 = 2.25 ≥ 2.00 — prefer 2-fold, no need for 3rd.
        legs = [
            _leg("A", "B", "A", 1.50),
            _leg("C", "D", "C", 1.50),
            _leg("E", "F", "E", 1.50),
        ]
        accas = build_independent_accas(legs, settings)
        assert accas
        assert all(t.bet_type == BET_TYPE_ACCA for t in accas)
        # Prefer 2-folds; leftover odd leg may form a 3-fold or sit out.
        assert any(len(t.legs) == 2 for t in accas)
        assert all(t.total_odds >= 2.00 for t in accas)
        # No fixture reused across two accas.
        used: set[str] = set()
        for t in accas:
            keys = {leg.match_key for leg in t.legs}
            assert not (keys & used)
            used |= keys

    def test_session_tickets_singles_then_accas(
        self, tmp_settings: Settings
    ) -> None:
        settings = _settings_2(tmp_settings)
        legs = [
            _leg("A", "B", "A", 1.60),
            _leg("C", "D", "C", 1.60),
            _leg("E", "F", "E", 1.70),
        ]
        tickets = build_session_tickets(legs, settings)
        assert tickets
        # Singles first.
        assert tickets[0].is_single
        n_singles = sum(1 for t in tickets if t.is_single)
        n_accas = sum(1 for t in tickets if not t.is_single)
        assert n_singles == 3
        assert n_accas >= 1
        # First non-single comes after all singles.
        first_acca_idx = next(i for i, t in enumerate(tickets) if not t.is_single)
        assert all(t.is_single for t in tickets[:first_acca_idx])


class TestOpenSingleStillAllowedInAcca:
    def test_blocked_single_fixture_still_builds_acca(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        settings = _settings_2(tmp_settings)
        legs = [
            _leg("A", "B", "A", 1.70, mid="g1|a"),
            _leg("C", "D", "C", 1.70, mid="g2|c"),
            _leg("E", "F", "E", 1.60, mid="g3|e"),
        ]
        open_key = legs[0].match_key
        ledger.add_leg_block(
            open_key,
            reason="Open single: A",
            source="open_bet",
            bet_type=BET_TYPE_SINGLE,
        )
        single_blocked = ledger.get_blocked_match_keys(bet_type=BET_TYPE_SINGLE)
        acca_blocked = ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
        assert open_key in single_blocked
        assert open_key not in acca_blocked

        singles, _, _ = rebuild_tickets(
            legs,
            settings,
            exclude_keys=single_blocked,
            bet_type=BET_TYPE_SINGLE,
        )
        assert all(leg.match_key != open_key for t in singles for leg in t.legs)

        accas, _, _ = rebuild_tickets(
            legs,
            settings,
            exclude_keys=acca_blocked,
            bet_type=BET_TYPE_ACCA,
        )
        assert accas
        # Open-single fixture may appear inside an acca.
        assert any(
            any(leg.match_key == open_key for leg in t.legs) for t in accas
        )

    def test_duplicate_lock_single_does_not_block_acca(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        settings = _settings_2(tmp_settings)
        g = Guardrails(settings, ledger)
        single = AccaTicket(
            legs=[_leg("A", "B", "A", 1.80, mid="m1")],
            total_odds=1.80,
            stake_share=1.0,
            label="single-1",
            bet_type=BET_TYPE_SINGLE,
        )
        acca = AccaTicket(
            legs=[
                _leg("A", "B", "A", 1.80, mid="m1"),
                _leg("C", "D", "C", 1.80, mid="m2"),
            ],
            total_odds=3.24,
            stake_share=1.0,
            label="acca-1",
            bet_type=BET_TYPE_ACCA,
        )
        assert g.check_and_lock_ticket(single, ticket_id="s1").allowed
        # Same fixture inside an acca must still lock (different bet_type key).
        assert g.check_and_lock_ticket(acca, ticket_id="a1").allowed
        # Exact duplicate single is blocked.
        again = AccaTicket(
            legs=[_leg("A", "B", "A", 1.80, mid="m1")],
            total_odds=1.80,
            stake_share=1.0,
            label="single-dup",
            bet_type=BET_TYPE_SINGLE,
        )
        denied = g.check_and_lock_ticket(again, ticket_id="s2")
        assert not denied.allowed
        assert any("Duplicate" in r for r in denied.reasons)


class TestExactDuplicateBlock:
    def test_combo_signature_includes_bet_type(
        self, tmp_settings: Settings
    ) -> None:
        single = AccaTicket(
            legs=[_leg("A", "B", "A", 1.70, mid="m1")],
            total_odds=1.70,
            stake_share=1.0,
            bet_type=BET_TYPE_SINGLE,
        )
        as_acca_leg = AccaTicket(
            legs=[
                _leg("A", "B", "A", 1.70, mid="m1"),
                _leg("C", "D", "C", 1.70, mid="m2"),
            ],
            total_odds=2.89,
            stake_share=1.0,
            bet_type=BET_TYPE_ACCA,
        )
        assert combo_signature(single).startswith("single:")
        assert combo_signature(as_acca_leg).startswith("acca:")
        assert combo_signature(single) != combo_signature(as_acca_leg)

    def test_failed_combo_skips_exact_duplicate_rebuild(
        self, tmp_settings: Settings
    ) -> None:
        settings = _settings_2(tmp_settings)
        legs = [
            _leg("A", "B", "A", 1.70, mid="m1"),
            _leg("C", "D", "C", 1.70, mid="m2"),
        ]
        tickets, _, _ = rebuild_tickets(
            legs, settings, exclude_keys=set(), bet_type=BET_TYPE_ACCA
        )
        assert tickets
        sig = combo_signature(tickets[0])
        rebuilt, _, _ = rebuild_tickets(
            legs,
            settings,
            exclude_keys=set(),
            failed_combo_sigs={sig},
            bet_type=BET_TYPE_ACCA,
        )
        assert rebuilt == []


class TestStakeFlooringPerBet:
    def test_each_ticket_uses_full_stake_pct_floored(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        settings = _settings_2(tmp_settings)
        g = Guardrails(settings, ledger)
        # 5% of 207_367.49 → 10_368.37 → floor 10_300
        plan = g.size_stake(207_367.49, share=1.0)
        assert plan.stake_ngn == 10_300
        # Share is always 1.0 per single/acca — never split across tickets.
        tickets = build_session_tickets(
            [
                _leg("A", "B", "A", 1.60),
                _leg("C", "D", "C", 1.60),
            ],
            settings,
        )
        assert tickets
        assert all(abs(t.stake_share - 1.0) < 1e-9 for t in tickets)

    def test_below_100_skips(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        settings = _settings_2(tmp_settings)
        g = Guardrails(settings, ledger)
        plan = g.size_stake(1_000, share=1.0)  # 5% = 50 → ₦0
        assert plan.floored
        assert plan.stake_ngn < 100
        assert g.below_min_stake_reason(plan)


class TestSettingsMigrationAndApi:
    def test_migrate_old_min_acca_3_to_2(self) -> None:
        data, changed = DashboardService._migrate_persisted_strategy(
            {"min_acca_odds": 3.0, "stake_pct": 0.05}
        )
        assert changed
        assert abs(data["min_acca_odds"] - 2.00) < 1e-9
        assert data.get("place_clean_singles") is True

    def test_strategy_settings_out_defaults_new_knobs(self) -> None:
        from tt_elite_bot.web.schemas import StrategySettingsOut

        out = StrategySettingsOut(stake_pct=0.05, min_acca_odds=2.5)
        assert out.min_acca_odds == 2.5
        assert out.place_clean_singles is True

    def test_strategy_settings_out_omitted_place_singles_defaults_true(
        self,
    ) -> None:
        """PUT body without place_clean_singles stays backward compatible."""
        from tt_elite_bot.web.schemas import StrategySettingsOut

        out = StrategySettingsOut.model_validate(
            {
                "stake_pct": 0.04,
                "min_acca_odds": 2.5,
                "prefer_two_folds": True,
                "max_acca_legs": 3,
            }
        )
        assert out.min_acca_odds == 2.5
        assert out.place_clean_singles is True
