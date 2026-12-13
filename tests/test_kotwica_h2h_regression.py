"""Kotwica vs Przewlocki (NP5TGT) H2H regression — Dec 13 2026 false clean leg."""

from __future__ import annotations

from datetime import date

import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import (
    H2HMatch,
    H2HReport,
    report_from_recent_and_all_time,
    same_day_h2h_loss,
    sort_matches_newest_first,
)
from tt_elite_bot.strategy import (
    evaluate_window,
    extended_h2h_floor_reason,
    same_day_h2h_loss_reason,
    verify_legs_h2h,
)
from tests.conftest import make_match
from tests.test_strategy_bukola_rules import FakeH2H, _strong_report


def _kotwica_przewlocki_history() -> list[H2HMatch]:
    """
    Live PongData order (newest-first) for Kotwica, Dawid vs Przewlocki, Jacek.

    Last 10 for Kotwica = 7W-3L (70%) — previously clean-qualified.
    Last 15 ≈ 8W-7L (53%) — below the 55% extended floor.
    Career 22-19 (53.7%) — above the soft 52% all-time floor.
    Same-day Dec 13 loss to Przewlocki must hard-veto.
    """
    a, b = "Przewlocki, Jacek", "Kotwica, Dawid"
    return [
        H2HMatch(winner=a, loser=b, score="2-3", date="Dec 13, 2026"),
        H2HMatch(winner=b, loser=a, score="3-2", date="Nov 11, 2026"),
        H2HMatch(winner=b, loser=a, score="3-1", date="Nov 10, 2026"),
        H2HMatch(winner=a, loser=b, score="2-3", date="Apr 17, 2026"),
        H2HMatch(winner=b, loser=a, score="3-2", date="Mar 21, 2026"),
        H2HMatch(winner=b, loser=a, score="3-1", date="Mar 4, 2026"),
        H2HMatch(winner=b, loser=a, score="3-0", date="Mar 3, 2026"),
        H2HMatch(winner=b, loser=a, score="3-2", date="Jan 26, 2026"),
        H2HMatch(winner=b, loser=a, score="3-0", date="Dec 23, 2025"),
        H2HMatch(winner=a, loser=b, score="1-3", date="Dec 20, 2025"),
        H2HMatch(winner=a, loser=b, score="1-3", date="Dec 19, 2025"),
        H2HMatch(winner=a, loser=b, score="1-3", date="Dec 1, 2025"),
        H2HMatch(winner=a, loser=b, score="0-3", date="Nov 30, 2025"),
        H2HMatch(winner=a, loser=b, score="2-3", date="Nov 21, 2025"),
        H2HMatch(winner=b, loser=a, score="3-0", date="Nov 21, 2025"),
    ]


def _kotwica_report() -> H2HReport:
    history = _kotwica_przewlocki_history()
    return report_from_recent_and_all_time(
        "Przewlocki, Jacek",
        "Kotwica, Dawid",
        recent_matches=history,
        wins_a=19,
        wins_b=22,
        meetings=41,
        source="pongdata",
        recent_window=10,
        lookback=15,
    )


class TestPongDataOrderingGuards:
    def test_sort_newest_first_fixes_reversed_table(self) -> None:
        history = list(reversed(_kotwica_przewlocki_history()))
        assert history[0].date == "Nov 21, 2025"
        ordered = sort_matches_newest_first(history)
        assert ordered[0].date == "Dec 13, 2026"
        assert ordered[0].winner == "Przewlocki, Jacek"

    def test_report_keeps_last10_strong_but_stores_lookback15(self) -> None:
        report = _kotwica_report()
        assert report.uses_recent
        assert report.recent_meetings == 10
        assert report.recent_wins_b == 7  # Kotwica
        assert report.recent_wins_a == 3  # Przewlocki
        assert len(report.lookback_matches) == 15
        assert report.lookback_matches[0].date == "Dec 13, 2026"
        # Primary scoring window still last-10 (7-3 for Kotwica).
        assert len(report.matches) == 10


class TestSameDayH2HLossVeto:
    def test_same_day_loss_detected(self) -> None:
        loss = same_day_h2h_loss(
            _kotwica_przewlocki_history(),
            "Kotwica, Dawid",
            today=date(2026, 12, 13),
        )
        assert loss is not None
        assert loss.winner == "Przewlocki, Jacek"
        reason = same_day_h2h_loss_reason(
            _kotwica_report(),
            "Kotwica, Dawid",
            today=date(2026, 12, 13),
        )
        assert reason is not None
        assert "same-day H2H loss" in reason
        assert "Przewlocki" in reason

    def test_no_same_day_loss_when_won_today(self) -> None:
        rows = [
            H2HMatch(
                winner="Kotwica, Dawid",
                loser="Przewlocki, Jacek",
                score="3-1",
                date="Dec 13, 2026",
            ),
            *_kotwica_przewlocki_history()[1:],
        ]
        assert (
            same_day_h2h_loss(
                rows, "Kotwica, Dawid", today=date(2026, 12, 13)
            )
            is None
        )


class TestExtendedH2HFloor:
    def test_last15_below_55_rejects_even_when_last10_is_70(self) -> None:
        report = _kotwica_report()
        # Confirm last-10 would still look strong in isolation.
        assert report.recent_wins_b / report.recent_meetings == pytest.approx(0.7)
        reason = extended_h2h_floor_reason(
            report,
            "Kotwica, Dawid",
            window=15,
            min_win_rate=0.55,
        )
        assert reason is not None
        assert "extended H2H below floor" in reason
        assert "last 15" in reason


class TestKotwicaCleanLegRejection:
    def test_kotwica_rejected_from_clean_legs(
        self, tmp_settings: Settings
    ) -> None:
        report = _kotwica_report()
        peer = _strong_report("A1", "B1", "A1", wins=5, losses=1)
        client = FakeH2H(
            {
                ("Przewlocki, Jacek", "Kotwica, Dawid"): report,
                ("A1", "B1"): peer,
            }
        )
        legs = [
            make_match(
                "Przewlocki, Jacek",
                "Kotwica, Dawid",
                "Kotwica, Dawid",
                1.66,
                mid="kotwica",
                game_id="12715",
                side_index=1,
            ),
            make_match("A1", "B1", "A1", 1.90, mid="peer"),
        ]
        result = evaluate_window(
            legs, tmp_settings, h2h_client=client  # type: ignore[arg-type]
        )
        assert all(leg.selection != "Kotwica, Dawid" for leg in result.clean_legs)
        assert all(
            "Kotwica" not in leg.selection
            for ticket in result.tickets
            for leg in ticket.legs
        )
        rejected_reasons = [
            reason
            for match, reason in result.rejected
            if match.selection == "Kotwica, Dawid"
        ]
        assert rejected_reasons
        # Same-day veto fires first; extended floor is the belt-and-suspenders.
        assert any(
            "same-day H2H loss" in r or "extended H2H below floor" in r
            for r in rejected_reasons
        )

    def test_extended_floor_alone_rejects_when_no_same_day_loss(
        self, tmp_settings: Settings
    ) -> None:
        """If same-day row is removed, weak last-15 still demotes the 7-3 last-10."""
        history = _kotwica_przewlocki_history()[1:]  # drop Dec 13 loss
        # Pad to 15 with another older Kotwica loss so extended window applies.
        history.append(
            H2HMatch(
                winner="Przewlocki, Jacek",
                loser="Kotwica, Dawid",
                score="3-1",
                date="Nov 1, 2025",
            )
        )
        report = report_from_recent_and_all_time(
            "Przewlocki, Jacek",
            "Kotwica, Dawid",
            recent_matches=history,
            wins_a=19,
            wins_b=22,
            meetings=41,
            source="pongdata",
            recent_window=10,
            lookback=15,
        )
        # last 10 without today's loss: 8W-2L — still strong.
        assert report.recent_wins_b >= 7
        client = FakeH2H(
            {("Przewlocki, Jacek", "Kotwica, Dawid"): report}
        )
        cands = [
            make_match(
                "Przewlocki, Jacek",
                "Kotwica, Dawid",
                "Kotwica, Dawid",
                1.66,
                mid="kotwica",
            )
        ]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert clean == []
        assert not any(w.match.selection == "Kotwica, Dawid" for w in watch)
        assert any("extended H2H below floor" in r for _, r in rejected)
