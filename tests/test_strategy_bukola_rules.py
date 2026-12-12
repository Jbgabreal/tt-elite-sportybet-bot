"""Bukola 2026-12-12 strategy tightenings: 2-folds, H2H separation, no streak chase."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HMatch, H2HReport
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import (
    evaluate_window,
    is_h2h_coin_flip,
    is_strong_h2h_separation,
    verify_legs_h2h,
)
from tests.conftest import make_match


class FakeH2H:
    def __init__(self, reports: dict[tuple[str, str], H2HReport]):
        self.reports = reports

    def verify(self, player_a, player_b, selection=None):
        key = (player_a, player_b)
        if key in self.reports:
            return self.reports[key]
        # try reverse
        rev = (player_b, player_a)
        if rev in self.reports:
            return self.reports[rev]
        return H2HReport(
            player_a=player_a,
            player_b=player_b,
            source="test",
            verified=False,
            auto_pass=True,
            reason="Auto-PASS",
        )


def _strong_report(a: str, b: str, selection: str, wins: int, losses: int) -> H2HReport:
    matches: list[H2HMatch] = []
    for _ in range(wins):
        matches.append(H2HMatch(winner=selection, loser=b if selection == a else a, score="3-1"))
    foe = b if selection == a else a
    for _ in range(losses):
        matches.append(H2HMatch(winner=foe, loser=selection, score="3-1"))
    return H2HReport(
        player_a=a,
        player_b=b,
        source="test",
        matches=matches,
        verified=True,
        auto_pass=False,
        reason="verified",
    )


class TestPreferTwoFolds:
    def test_prefer_clean_two_fold_over_stretch_to_four(self, tmp_settings: Settings) -> None:
        """1.80*1.80=3.24 qualifies as 2-fold; do not pad with 1.50 just to hit ~4.86."""
        legs_src = [
            make_match("A1", "B1", "A1", 1.80, mid="m1"),
            make_match("A2", "B2", "A2", 1.80, mid="m2"),
            make_match("A3", "B3", "A3", 1.50, mid="m3"),
        ]
        # Mark the 3rd leg as coin-flip H2H so stretch is forbidden
        coin = _strong_report("A3", "B3", "A3", wins=3, losses=3)  # 50% across 6
        strong1 = _strong_report("A1", "B1", "A1", wins=5, losses=1)
        strong2 = _strong_report("A2", "B2", "A2", wins=4, losses=1)
        client = FakeH2H(
            {
                ("A1", "B1"): strong1,
                ("A2", "B2"): strong2,
                ("A3", "B3"): coin,
            }
        )
        result = evaluate_window(
            legs_src, tmp_settings, h2h_client=client  # type: ignore[arg-type]
        )
        assert result.status == "QUALIFY"
        ticket = result.tickets[0]
        assert len(ticket.legs) == 2
        assert ticket.total_odds >= 3.00
        assert ticket.total_odds < 4.00
        assert "m3" not in ticket.match_ids

    def test_helpers_strong_and_coin_flip(self) -> None:
        assert is_strong_h2h_separation(0.70, 5, min_meetings=4, strong_rate=0.65)
        assert not is_strong_h2h_separation(0.60, 5, min_meetings=4, strong_rate=0.65)
        assert not is_strong_h2h_separation(0.80, 3, min_meetings=4, strong_rate=0.65)
        assert is_h2h_coin_flip(0.50, 6, min_meetings=4, coin_flip_band=0.10)
        assert is_h2h_coin_flip(0.55, 6, min_meetings=4, coin_flip_band=0.10)
        assert not is_h2h_coin_flip(0.70, 6, min_meetings=4, coin_flip_band=0.10)


class TestH2HSeparationWeighting:
    def test_strong_h2h_marked_and_coin_flip_watchlisted(
        self, tmp_settings: Settings
    ) -> None:
        strong = _strong_report("A1", "B1", "A1", wins=5, losses=1)  # 83%
        coin = _strong_report("A2", "B2", "A2", wins=3, losses=3)  # 50%
        client = FakeH2H({("A1", "B1"): strong, ("A2", "B2"): coin})
        cands = [
            make_match("A1", "B1", "A1", 1.70, mid="m1"),
            make_match("A2", "B2", "A2", 1.75, mid="m2"),
        ]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert not rejected
        by_id = {leg.match_id: leg for leg in clean}
        assert by_id["m1"].h2h_strong is True
        assert by_id["m2"].h2h_coin_flip is True
        assert any("Coin-flip" in w.reason for w in watch)

    def test_lopsided_h2h_vs_cold_form_on_watchlist(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        from datetime import date

        ledger.upsert_player_flag(
            player="A1",
            session_date=date.today().isoformat(),
            flag="cold",
            reason="looked shaky",
            weight=1.5,
        )
        strong = _strong_report("A1", "B1", "A1", wins=6, losses=1)
        strong2 = _strong_report("A2", "B2", "A2", wins=5, losses=1)
        client = FakeH2H({("A1", "B1"): strong, ("A2", "B2"): strong2})
        cands = [
            make_match("A1", "B1", "A1", 1.70, mid="m1"),
            make_match("A2", "B2", "A2", 1.80, mid="m2"),
        ]
        result = evaluate_window(
            cands, tmp_settings, ledger=ledger, h2h_client=client  # type: ignore[arg-type]
        )
        assert any("Lopsided H2H" in w.reason for w in result.watch_list)


class TestNoSameDayStreakChase:
    def test_hot_streak_is_not_required_to_qualify(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """Without chasing, plain sweet-spot legs still qualify (hot not needed)."""
        from datetime import date

        today = date.today().isoformat()
        ledger.upsert_player_flag(
            player="A1",
            session_date=today,
            flag="hot",
            reason="won 2 earlier",
            weight=1.0,
        )
        legs_src = [
            make_match("A1", "B1", "A1", 1.80, mid="m1"),
            make_match("A2", "B2", "A2", 1.90, mid="m2"),
        ]
        result = evaluate_window(legs_src, tmp_settings, ledger=ledger)
        assert result.status == "QUALIFY"

    def test_swept_still_vetoed(self, tmp_settings: Settings, ledger: Ledger) -> None:
        ledger.record_leg_scoreline(
            match_id="earlier",
            player_a="A1",
            player_b="Z",
            winner="Z",
            score_a=0,
            score_b=3,
        )
        legs_src = [
            make_match("A1", "B1", "A1", 1.80, mid="m1"),
            make_match("A2", "B2", "A2", 1.90, mid="m2"),
            make_match("A3", "B3", "A3", 1.85, mid="m3"),
        ]
        result = evaluate_window(legs_src, tmp_settings, ledger=ledger)
        assert all(t.match_id != "m1" for t in result.clean_legs)
        assert any("swept 0-3" in r for _, r in result.rejected)
