"""Bukola trading-rule tightenings: odds bands, negative drift, live-only 5R."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import (
    CleanLeg,
    evaluate_window,
    filter_negative_drift,
    filter_odds,
    in_sweet_spot,
    live_odds_rejection_reason,
)
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match
from tests.test_guardrails import _ticket


class TestAllowedOddsBands:
    def test_band_edges_pass_and_ceiling_rejects(
        self, tmp_settings: Settings
    ) -> None:
        # Forensic v2: continuous 1.45–1.99 (former 1.67–1.79 trap reopened).
        cands = [
            make_match("A", "B", "A", 1.66),
            make_match("C", "D", "C", 1.67),
            make_match("E", "F", "E", 1.71),
            make_match("G", "H", "G", 1.79),
            make_match("I", "J", "I", 1.80),
            make_match("K", "L", "K", 1.99),
            make_match("M", "N", "M", 2.00),
        ]
        kept, rejected = filter_odds(cands, tmp_settings)
        assert sorted(c.odds for c in kept) == [1.66, 1.67, 1.71, 1.79, 1.80, 1.99]
        rejected_odds = {c.odds: reason for c, reason in rejected}
        assert 2.00 in rejected_odds
        assert "outside sweet spot" in rejected_odds[2.00]
        assert not any("excluded_odds_band" in r for r in rejected_odds.values())

    def test_in_sweet_spot_helper_respects_excluded_band(self) -> None:
        # Legacy exclusion still works when explicitly enabled.
        assert in_sweet_spot(
            1.66, 1.45, 1.99, excluded_min=1.67, excluded_max=1.79
        )
        assert not in_sweet_spot(
            1.67, 1.45, 1.99, excluded_min=1.67, excluded_max=1.79
        )
        assert not in_sweet_spot(
            1.75, 1.45, 1.99, excluded_min=1.67, excluded_max=1.79
        )
        assert in_sweet_spot(
            1.80, 1.45, 1.99, excluded_min=1.67, excluded_max=1.79
        )
        assert not in_sweet_spot(
            2.00, 1.45, 1.99, excluded_min=1.67, excluded_max=1.79
        )
        # Disabled exclusion (min > max) allows the former trap.
        assert in_sweet_spot(
            1.71, 1.45, 1.99, excluded_min=0.0, excluded_max=-1.0
        )


class TestNegativeDriftVeto:
    def test_drift_thresholds(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        # First sight pins earliest at 1.59
        first = make_match(
            "A", "B", "A", 1.59, mid="g1|a", game_id="g1", side_index=0
        )
        kept1, rej1 = filter_negative_drift([first], tmp_settings, ledger)
        assert kept1 and not rej1
        assert ledger.get_earliest_prematch_odds(game_id="g1", side_key="A") == 1.59

        # +0.07 → still allowed
        mild = make_match(
            "A", "B", "A", 1.66, mid="g1|a", game_id="g1", side_index=0
        )
        kept2, rej2 = filter_negative_drift([mild], tmp_settings, ledger)
        assert kept2 and not rej2

        # +0.08 exactly → reject
        ledger.observe_prematch_odds(
            game_id="g2", side_key="C", odds=1.59, selection="C"
        )
        edge = make_match(
            "C", "D", "C", 1.67, mid="g2|a", game_id="g2", side_index=0
        )
        kept3, rej3 = filter_negative_drift([edge], tmp_settings, ledger)
        assert not kept3
        assert len(rej3) == 1
        assert "negative_drift" in rej3[0][1]
        assert "1.59" in rej3[0][1] and "1.67" in rej3[0][1]

        # +0.12 → reject
        ledger.observe_prematch_odds(
            game_id="g3", side_key="E", odds=1.59, selection="E"
        )
        big = make_match(
            "E", "F", "E", 1.71, mid="g3|a", game_id="g3", side_index=0
        )
        kept4, rej4 = filter_negative_drift([big], tmp_settings, ledger)
        assert not kept4
        assert "negative_drift" in rej4[0][1]
        assert "+0.12" in rej4[0][1]

    def test_evaluate_window_records_negative_drift_in_rejected(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        # Pin earliest then lengthen into the upper allowed band (1.80).
        ledger.observe_prematch_odds(
            game_id="drift2", side_key="A2", odds=1.59, selection="A2"
        )
        cands = [
            make_match(
                "A2", "B2", "A2", 1.80, mid="d2", game_id="drift2", side_index=0
            ),
            make_match(
                "A3", "B3", "A3", 1.90, mid="d3", game_id="drift3", side_index=0
            ),
        ]
        result = evaluate_window(
            cands, tmp_settings, ledger=ledger, h2h_client=None
        )
        assert any(
            "negative_drift" in reason and "1.59" in reason and "1.80" in reason
            for _, reason in result.rejected
        )

    def test_cleanup_scopes_by_date_and_game_id(self, ledger: Ledger) -> None:
        ledger.observe_prematch_odds(
            game_id="old", side_key="A", odds=1.5, session_date="2000-01-01"
        )
        ledger.observe_prematch_odds(
            game_id="keep", side_key="A", odds=1.5
        )
        ledger.observe_prematch_odds(
            game_id="drop", side_key="A", odds=1.5
        )
        deleted = ledger.cleanup_prematch_odds(keep_game_ids=["keep"])
        assert deleted >= 2
        assert ledger.get_earliest_prematch_odds(game_id="keep", side_key="A") == 1.5
        assert ledger.get_earliest_prematch_odds(game_id="drop", side_key="A") is None
        assert (
            ledger.get_earliest_prematch_odds(
                game_id="old", side_key="A", session_date="2000-01-01"
            )
            is None
        )


class TestLiveOddsRevalidation:
    """Booking/placement-time band + drift gate."""

    def test_former_dead_zone_tick_1_66_to_1_69_allowed(
        self, tmp_settings: Settings
    ) -> None:
        # Forensic v2: 1.69 is inside continuous 1.45–1.99.
        assert (
            live_odds_rejection_reason(1.69, tmp_settings, scanned_odds=1.66)
            is None
        )

    def test_small_tick_inside_band_allowed(self, tmp_settings: Settings) -> None:
        assert (
            live_odds_rejection_reason(1.52, tmp_settings, scanned_odds=1.54)
            is None
        )
        assert (
            live_odds_rejection_reason(1.66, tmp_settings, scanned_odds=1.66)
            is None
        )
        assert (
            live_odds_rejection_reason(1.78, tmp_settings, scanned_odds=1.75)
            is None
        )

    def test_drift_plus_0_08_rejects_even_inside_band(
        self, tmp_settings: Settings
    ) -> None:
        # 1.80 is allowed, but +0.08 vs scanned 1.72 must still abort.
        reason = live_odds_rejection_reason(
            1.80, tmp_settings, scanned_odds=1.72
        )
        assert reason is not None
        assert "negative_drift" in reason

    def test_outside_ceiling_2_00_rejects(self, tmp_settings: Settings) -> None:
        reason = live_odds_rejection_reason(2.00, tmp_settings, scanned_odds=1.95)
        assert reason is not None
        assert "outside sweet spot" in reason
        assert "1.99" in reason
        assert "2.15" not in reason

    def test_guardrails_abort_when_slip_leaves_allowed_band(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        expected = [
            CleanLeg(
                match=make_match(
                    "Przewlocki, Jacek",
                    "Kotwica, Dawid",
                    "Kotwica, Dawid",
                    1.90,
                    mid="k1",
                    game_id="12715",
                    side_index=1,
                )
            ),
            CleanLeg(
                match=make_match(
                    "A1", "B1", "A1", 1.90, mid="p1", game_id="p1", side_index=0
                )
            ),
        ]
        slip = [
            {
                "match_id": "k1",
                "selection": "Kotwica, Dawid",
                "odds": 2.05,
            },
            {"match_id": "p1", "selection": "A1", "odds": 1.90},
        ]
        result = g.check_odds_drift(
            expected,
            slip_legs=slip,
            slip_total_odds=3.895,
            slip_stake=1000,
            planned_stake=1000,
        )
        assert not result.ok
        assert any(
            "Live odds re-validation" in r and "2.05" in r for r in result.reasons
        )


class TestLegacyMaxLegOddsMigration:
    def test_persisted_2_15_clamped_and_trap_retired(
        self, tmp_settings: Settings
    ) -> None:
        data, changed = DashboardService._migrate_persisted_strategy(
            {
                "max_leg_odds": 2.15,
                "min_leg_odds": 1.45,
                "stake_pct": 0.10,
                "excluded_odds_min": 1.67,
                "excluded_odds_max": 1.79,
            }
        )
        assert changed
        assert data["max_leg_odds"] == 1.99
        assert data["h2h_extended_min_win_rate"] == 0.55
        assert data["excluded_odds_min"] == 0.0
        assert data["excluded_odds_max"] == -1.0
        assert abs(data["stake_pct"] - 0.025) < 1e-9

    def test_rejection_message_never_advertises_2_15(
        self, tmp_settings: Settings
    ) -> None:
        kept, rejected = filter_odds(
            [make_match("A", "B", "A", 3.90)], tmp_settings
        )
        assert not kept
        assert len(rejected) == 1
        reason = rejected[0][1]
        assert "1.99" in reason
        assert "2.15" not in reason
        # Simulate legacy persisted ceiling — migration must prevent this shape.
        migrated, _ = DashboardService._migrate_persisted_strategy(
            {"max_leg_odds": 2.15}
        )
        fixed = tmp_settings.model_copy(update=migrated)
        _, rejected2 = filter_odds(
            [make_match("A", "B", "A", 3.90)], fixed
        )
        assert "2.15" not in rejected2[0][1]
        assert "1.99" in rejected2[0][1]


class TestFiveRLiveOnly:
    def test_dry_run_tracks_but_does_not_halt(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        for i in range(5):
            ledger.record_open_ticket(
                f"d{i}",
                booking_code=None,
                total_odds=3.5,
                stake_ngn=500,
                legs=[],
            )
            streak, tripped = g.on_ticket_settled(f"d{i}", "loss")
        assert streak == 5
        assert tripped
        assert ledger.is_kill_switch_active()
        assert tmp_settings.mode.value == "dry_run"
        assert g.check_kill_switch().allowed
        decision = g.preflight(
            balance_ngn=10_000, ticket=_ticket(1.6, 1.8), confirm_live=False
        )
        assert decision.allowed

    def test_live_mode_halts_at_5r(self, tmp_path) -> None:
        settings = Settings(
            mode="live",
            sqlite_path=tmp_path / "live.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            max_consecutive_losses=5,
        )
        settings.ensure_dirs()
        ledger = Ledger(settings.sqlite_path)
        g = Guardrails(settings, ledger)
        for i in range(5):
            ledger.record_open_ticket(
                f"l{i}",
                booking_code=None,
                total_odds=3.5,
                stake_ngn=500,
                legs=[],
            )
            g.on_ticket_settled(f"l{i}", "loss")
        assert ledger.is_kill_switch_active()
        assert not g.check_kill_switch().allowed
        denied = g.preflight(
            balance_ngn=10_000, ticket=_ticket(1.6, 1.8), confirm_live=True
        )
        assert not denied.allowed
        assert any("Kill switch" in r for r in denied.reasons)
