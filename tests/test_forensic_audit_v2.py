"""Forensic audit v2: same-day vetoes, continuous odds band, 2.5% stake, logging."""

from __future__ import annotations

from datetime import date

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.h2h import H2HMatch, H2HReport, SameDayForm, same_day_form_from_scorelines
from tt_elite_bot.h2h import PongdataScoreline
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import (
    CleanLeg,
    _best_subset,
    _side_rank,
    build_independent_accas,
    evaluate_window,
    filter_odds,
    in_excluded_odds_band,
    in_sweet_spot,
    live_odds_rejection_reason,
    same_day_form_veto_reason,
    serialize_evaluated_legs,
    verify_legs_h2h,
)
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match
from tests.test_strategy_bukola_rules import FakeH2H, _strong_report


class TestContinuousOddsBand:
    def test_former_dead_zone_now_allowed(self, tmp_settings: Settings) -> None:
        cands = [
            make_match("A", "B", "A", 1.45),
            make_match("C", "D", "C", 1.67),
            make_match("E", "F", "E", 1.75),
            make_match("G", "H", "G", 1.78),
            make_match("I", "J", "I", 1.79),
            make_match("K", "L", "K", 1.99),
            make_match("M", "N", "M", 2.00),
        ]
        kept, rejected = filter_odds(cands, tmp_settings)
        assert sorted(c.odds for c in kept) == [1.45, 1.67, 1.75, 1.78, 1.79, 1.99]
        assert all(c.odds != 2.00 for c in kept)
        assert any("outside sweet spot" in r and "2.00" in r for _, r in rejected)
        assert not any("excluded_odds_band" in r for _, r in rejected)

    def test_in_sweet_spot_continuous_default(self) -> None:
        assert in_sweet_spot(1.67, 1.45, 1.99, excluded_min=0.0, excluded_max=-1.0)
        assert in_sweet_spot(1.75, 1.45, 1.99, excluded_min=0.0, excluded_max=-1.0)
        assert not in_sweet_spot(2.00, 1.45, 1.99, excluded_min=0.0, excluded_max=-1.0)
        assert not in_excluded_odds_band(1.71, 0.0, -1.0)

    def test_live_odds_allows_former_dead_zone(
        self, tmp_settings: Settings
    ) -> None:
        assert live_odds_rejection_reason(1.69, tmp_settings, scanned_odds=1.66) is None
        assert live_odds_rejection_reason(1.78, tmp_settings, scanned_odds=1.75) is None
        reason = live_odds_rejection_reason(2.00, tmp_settings, scanned_odds=1.95)
        assert reason is not None
        assert "outside sweet spot" in reason
        assert "1.99" in reason

    def test_legacy_excluded_band_still_honored_when_enabled(
        self, tmp_settings: Settings
    ) -> None:
        legacy = tmp_settings.model_copy(
            update={"excluded_odds_min": 1.67, "excluded_odds_max": 1.79}
        )
        kept, rejected = filter_odds(
            [make_match("A", "B", "A", 1.71)], legacy
        )
        assert not kept
        assert "excluded_odds_band" in rejected[0][1]


class TestSameDayFormVetoes:
    def test_first_match_of_day_0_0_rejected(self) -> None:
        form = SameDayForm(player="A", wins=0, losses=0, status="verified")
        reason = same_day_form_veto_reason(form, net_veto_max=-2)
        assert reason is not None
        assert "first match of the day" in reason
        assert "0-0" in reason

    def test_cold_net_le_minus_2_rejected(self) -> None:
        form = SameDayForm(player="A", wins=0, losses=2, status="verified")
        reason = same_day_form_veto_reason(form, net_veto_max=-2)
        assert reason is not None
        assert "same-day cold form" in reason
        assert "0W-2L" in reason

        form2 = SameDayForm(player="A", wins=1, losses=3, status="verified")
        assert same_day_form_veto_reason(form2, net_veto_max=-2) is not None

    def test_net_minus_1_and_hot_pass(self) -> None:
        mild = SameDayForm(player="A", wins=0, losses=1, status="verified")
        assert same_day_form_veto_reason(mild, net_veto_max=-2) is None
        hot = SameDayForm(player="A", wins=3, losses=0, status="verified")
        assert same_day_form_veto_reason(hot, net_veto_max=-2) is None

    def test_unknown_fail_closed(self) -> None:
        unknown = SameDayForm(player="A", status="unknown")
        reason = same_day_form_veto_reason(unknown, fail_closed=True)
        assert reason is not None
        assert "unverifiable" in reason
        assert same_day_form_veto_reason(unknown, fail_closed=False) is None

    def test_unknown_does_not_invent_has_played(self) -> None:
        """Missing same-day data must not be treated as 'has played today'."""
        form = SameDayForm(player="A", wins=0, losses=0, status="unknown")
        # Fail-closed rejects; fail-open does not invent meetings either.
        assert form.meetings == 0
        assert not form.verified
        assert same_day_form_veto_reason(form, fail_closed=True) is not None

    def test_verify_legs_applies_first_match_and_cold_vetoes(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        a, b = "Alpha, A", "Beta, B"
        c, d = "Cold, C", "Delta, D"
        e, f = "Echo, E", "Foxtrot, F"
        reports = {
            (a, b): _strong_report(a, b, a, 7, 3),
            (c, d): _strong_report(c, d, c, 7, 3),
            (e, f): _strong_report(e, f, e, 7, 3),
        }
        client = FakeH2H(reports)
        # Wire same_day_form_for onto FakeH2H
        forms = {
            a.lower(): SameDayForm(player=a, wins=0, losses=0, status="verified"),
            c.lower(): SameDayForm(player=c, wins=0, losses=2, status="verified"),
            e.lower(): SameDayForm(player=e, wins=2, losses=0, status="verified"),
        }

        def _form(player, ledger=None):
            return forms.get(player.lower(), SameDayForm(player=player, status="unknown"))

        client.same_day_form_for = _form  # type: ignore[attr-defined]

        cands = [
            make_match(a, b, a, 1.70),
            make_match(c, d, c, 1.75),
            make_match(e, f, e, 1.80),
        ]
        clean, rejected, _ = verify_legs_h2h(
            cands, client, ledger, settings=tmp_settings
        )
        reasons = {m.selection: r for m, r in rejected}
        assert a in reasons and "first match of the day" in reasons[a]
        assert c in reasons and "same-day cold form" in reasons[c]
        assert any(leg.selection == e for leg in clean)
        hot = next(leg for leg in clean if leg.selection == e)
        assert hot.same_day_net == 2
        assert hot.same_day_wins == 2

    def test_same_day_h2h_loss_veto_still_intact(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        today = date.today().strftime("%b %d, %Y")
        a, b = "Kotwica, Dawid", "Przewlocki, Jacek"
        matches = [
            H2HMatch(winner=b, loser=a, score="3-1", date=today),
            H2HMatch(winner=a, loser=b, score="3-0"),
            H2HMatch(winner=a, loser=b, score="3-1"),
            H2HMatch(winner=a, loser=b, score="3-2"),
            H2HMatch(winner=a, loser=b, score="3-1"),
            H2HMatch(winner=a, loser=b, score="3-0"),
            H2HMatch(winner=a, loser=b, score="3-1"),
            H2HMatch(winner=b, loser=a, score="3-1"),
            H2HMatch(winner=a, loser=b, score="3-0"),
            H2HMatch(winner=a, loser=b, score="3-1"),
        ]
        report = H2HReport(
            player_a=a,
            player_b=b,
            source="test",
            matches=matches,
            lookback_matches=matches,
            verified=True,
            auto_pass=False,
            reason="verified",
            meetings=10,
            wins_a=8,
            wins_b=2,
            uses_recent=True,
            recent_meetings=10,
            recent_wins_a=8,
            recent_wins_b=2,
        )
        client = FakeH2H({(a, b): report})
        client.same_day_form_for = (  # type: ignore[attr-defined]
            lambda player, ledger=None: SameDayForm(
                player=player, wins=1, losses=1, status="verified"
            )
        )
        clean, rejected, _ = verify_legs_h2h(
            [make_match(a, b, a, 1.66)],
            client,
            ledger,
            settings=tmp_settings,
        )
        assert not clean
        assert any("same-day H2H loss" in r for _, r in rejected)


class TestHotNetRanking:
    def test_hot_net_ranks_above_equal_h2h(self) -> None:
        cold = CleanLeg(
            match=make_match("A", "B", "A", 1.70),
            h2h_win_rate=0.70,
            h2h_meetings=10,
            h2h_strong=True,
            same_day_net=0,
        )
        hot = CleanLeg(
            match=make_match("C", "D", "C", 1.72),
            h2h_win_rate=0.70,
            h2h_meetings=10,
            h2h_strong=True,
            same_day_net=3,
        )
        assert _side_rank(hot, hot_net_min=2) > _side_rank(cold, hot_net_min=2)

    def test_hot_is_soft_not_required(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """Legs with net < +2 still clean-qualify when other gates pass."""
        a, b = "Mild, A", "Other, B"
        c, d = "Also, C", "Pair, D"
        reports = {
            (a, b): _strong_report(a, b, a, 7, 3),
            (c, d): _strong_report(c, d, c, 7, 3),
        }
        client = FakeH2H(reports)
        client.same_day_form_for = (  # type: ignore[attr-defined]
            lambda player, ledger=None: SameDayForm(
                player=player, wins=1, losses=0, status="verified"
            )
        )
        clean, rejected, _ = verify_legs_h2h(
            [
                make_match(a, b, a, 1.70),
                make_match(c, d, c, 1.80),
            ],
            client,
            ledger,
            settings=tmp_settings,
        )
        assert len(clean) == 2
        assert not any("first match" in r or "cold form" in r for _, r in rejected)


class TestTwoFoldPreferenceAndStake:
    def test_prefers_two_fold_over_three_when_two_clears_min(
        self, tmp_settings: Settings
    ) -> None:
        legs = [
            CleanLeg(match=make_match("A", "B", "A", 1.80), h2h_strong=True),
            CleanLeg(match=make_match("C", "D", "C", 1.80), h2h_strong=True),
            CleanLeg(match=make_match("E", "F", "E", 1.55), h2h_strong=True),
        ]
        subset = _best_subset(
            legs,
            min_odds=3.00,
            preferred_odds=4.00,
            max_legs=3,
            prefer_two_folds=True,
        )
        assert subset is not None
        assert len(subset) == 2
        product = 1.80 * 1.80
        assert product >= 3.00

    def test_three_fold_only_when_two_cannot_clear_min(
        self, tmp_settings: Settings
    ) -> None:
        # 1.50 * 1.50 = 2.25 < 3.00; need a 3rd leg.
        legs = [
            CleanLeg(match=make_match("A", "B", "A", 1.50), h2h_strong=True),
            CleanLeg(match=make_match("C", "D", "C", 1.50), h2h_strong=True),
            CleanLeg(match=make_match("E", "F", "E", 1.50), h2h_strong=True),
        ]
        subset = _best_subset(
            legs,
            min_odds=3.00,
            preferred_odds=4.00,
            max_legs=3,
            prefer_two_folds=True,
        )
        assert subset is not None
        assert len(subset) == 3

    def test_build_independent_accas_two_fold_default(
        self, tmp_settings: Settings
    ) -> None:
        legs = [
            CleanLeg(match=make_match("A", "B", "A", 1.85), h2h_strong=True),
            CleanLeg(match=make_match("C", "D", "C", 1.85), h2h_strong=True),
            CleanLeg(match=make_match("E", "F", "E", 1.60), h2h_strong=True),
        ]
        tickets = build_independent_accas(legs, tmp_settings)
        assert tickets
        assert all(len(t.legs) == 2 for t in tickets)

    def test_default_stake_pct_is_2_5_percent(self) -> None:
        s = load_settings(
            mode="dry_run",
            sqlite_path="/tmp/unused-tt-elite.db",
            artifacts_dir="/tmp/unused-art",
            user_data_dir="/tmp/unused-profile",
        )
        assert abs(s.stake_pct - 0.025) < 1e-9

    def test_migrate_old_10pct_and_dead_zone(
        self, tmp_settings: Settings
    ) -> None:
        data, changed = DashboardService._migrate_persisted_strategy(
            {
                "max_leg_odds": 1.99,
                "stake_pct": 0.10,
                "excluded_odds_min": 1.67,
                "excluded_odds_max": 1.79,
            }
        )
        assert changed
        assert abs(data["stake_pct"] - 0.025) < 1e-9
        assert data["excluded_odds_min"] == 0.0
        assert data["excluded_odds_max"] == -1.0
        assert data["same_day_net_veto_max"] == -2

    def test_migrate_preserves_user_custom_stake(
        self, tmp_settings: Settings
    ) -> None:
        data, _ = DashboardService._migrate_persisted_strategy(
            {"stake_pct": 0.03, "excluded_odds_min": 0.0, "excluded_odds_max": -1.0}
        )
        assert abs(data["stake_pct"] - 0.03) < 1e-9


class TestSqliteScanLoggingAndSettlement:
    def test_record_scan_persists_evaluated_legs(
        self, ledger: Ledger, tmp_settings: Settings
    ) -> None:
        result = evaluate_window(
            [
                make_match("A", "B", "A", 1.70, mid="m1", game_id="g1"),
                make_match("C", "D", "C", 1.80, mid="m2", game_id="g2"),
                make_match("E", "F", "E", 2.20, mid="m3", game_id="g3"),
            ],
            tmp_settings,
            ledger=ledger,
            h2h_client=None,
        )
        evaluated = serialize_evaluated_legs(result)
        assert any(r["status"] == "rejected" for r in evaluated)
        entry = ledger.record_scan(
            status=result.status,
            reason=result.reason,
            evaluated_legs=evaluated,
            clean_legs=[{"selection": leg.selection} for leg in result.clean_legs],
            rejected=[
                {"selection": m.selection, "reason": r} for m, r in result.rejected
            ],
            source="test",
        )
        rows = ledger.list_scan_legs()
        assert len(rows) >= 2
        assert entry["id"]
        stats = ledger.logged_leg_stats()
        assert stats["logged_legs"] >= 2
        assert stats["target_legs"] == 100

    def test_ticket_records_scan_and_booking_odds(self, ledger: Ledger) -> None:
        ledger.record_open_ticket(
            "t1",
            booking_code="ABCD12",
            total_odds=3.24,
            stake_ngn=250.0,
            legs=[
                {
                    "match_id": "m1",
                    "player_a": "A",
                    "player_b": "B",
                    "selection": "A",
                    "scan_odds": 1.80,
                    "booking_odds": 1.82,
                    "odds_drift": 0.02,
                }
            ],
            scan_odds=3.24,
            booking_odds=3.30,
            mode="paper",
        )
        tickets = ledger.list_tickets()
        assert len(tickets) == 1
        t = tickets[0]
        assert t["booking_code"] == "ABCD12"
        assert abs(float(t["scan_odds"]) - 3.24) < 1e-9
        assert abs(float(t["booking_odds"]) - 3.30) < 1e-9
        assert abs(float(t["odds_drift"]) - 0.06) < 1e-9
        assert t["mode"] == "paper"

    def test_outcome_settlement_from_scorelines(self, ledger: Ledger) -> None:
        ledger.record_scan(
            status="PASS",
            reason="test",
            evaluated_legs=[
                {
                    "match_id": "m1",
                    "player_a": "Alpha",
                    "player_b": "Beta",
                    "selection": "Alpha",
                    "scan_odds": 1.70,
                    "status": "clean",
                    "side_index": 0,
                },
                {
                    "match_id": "m2",
                    "player_a": "Gamma",
                    "player_b": "Delta",
                    "selection": "Gamma",
                    "scan_odds": 1.80,
                    "status": "rejected",
                    "rejection_reason": "first match of the day",
                    "side_index": 0,
                },
            ],
            source="test",
        )
        ledger.record_open_ticket(
            "ticket-settle",
            booking_code="ZZZZ99",
            total_odds=3.06,
            stake_ngn=100.0,
            legs=[
                {
                    "match_id": "m1",
                    "player_a": "Alpha",
                    "player_b": "Beta",
                    "selection": "Alpha",
                    "odds": 1.70,
                },
                {
                    "match_id": "m2",
                    "player_a": "Gamma",
                    "player_b": "Delta",
                    "selection": "Gamma",
                    "odds": 1.80,
                },
            ],
            mode="paper",
        )
        ledger.record_leg_scoreline(
            match_id="pong:1",
            player_a="Alpha",
            player_b="Beta",
            winner="Alpha",
            score_a=3,
            score_b=1,
        )
        ledger.record_leg_scoreline(
            match_id="pong:2",
            player_a="Gamma",
            player_b="Delta",
            winner="Delta",
            score_a=1,
            score_b=3,
        )
        result = ledger.settle_outcomes_from_scorelines()
        assert result["scan_legs"] >= 2
        assert result["tickets"] == 1
        legs = ledger.list_scan_legs()
        by_sel = {r["selection"]: r["outcome"] for r in legs}
        assert by_sel["Alpha"] == "WON"
        assert by_sel["Gamma"] == "LOST"
        tickets = ledger.list_tickets()
        assert tickets[0]["status"] == "settled"
        assert tickets[0]["result"] == "loss"
        stats = ledger.logged_leg_stats()
        assert stats["settled_legs"] == 2
        assert stats["wins"] == 1
        assert stats["losses"] == 1
        assert stats["win_rate"] == 0.5
        assert stats["implied_rate"] is not None
        assert stats["roi"] is not None

    def test_same_day_form_from_scorelines_helper(self) -> None:
        rows = [
            PongdataScoreline(
                player="A",
                opponent="B",
                score_player=3,
                score_opponent=1,
                match_date=date.today(),
            ),
            PongdataScoreline(
                player="A",
                opponent="C",
                score_player=0,
                score_opponent=3,
                match_date=date.today(),
            ),
        ]
        form = same_day_form_from_scorelines(rows, "A")
        assert form.wins == 1
        assert form.losses == 1
        assert form.net == 0
        assert form.verified

    def test_ledger_same_day_form_roundtrip(self, ledger: Ledger) -> None:
        ledger.record_same_day_form(
            player="Player, One", wins=0, losses=0, status="verified"
        )
        rec = ledger.get_same_day_form("Player, One")
        assert rec is not None
        assert rec.meetings == 0
        assert rec.status == "verified"
        ledger.record_same_day_form(
            player="Missing", wins=0, losses=0, status="unknown"
        )
        miss = ledger.get_same_day_form("Missing")
        assert miss is not None
        assert miss.status == "unknown"
