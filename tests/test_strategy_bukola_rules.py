"""Bukola 2026-12-12 strategy tightenings: 2-folds, H2H separation, no streak chase."""

from __future__ import annotations

import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HMatch, H2HReport
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import (
    evaluate_window,
    format_h2h_note,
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
    wins_a = wins if selection == a else losses
    wins_b = losses if selection == a else wins
    meetings = wins + losses
    return H2HReport(
        player_a=a,
        player_b=b,
        source="test",
        matches=matches,
        verified=True,
        auto_pass=False,
        reason="verified",
        meetings=meetings,
        wins_a=wins_a,
        wins_b=wins_b,
        uses_recent=False,
    )


def _recent_vs_all_time_report(
    a: str,
    b: str,
    *,
    recent_wins_a: int,
    recent_wins_b: int,
    all_wins_a: int,
    all_wins_b: int,
) -> H2HReport:
    """Build a report where strategy scores the recent window, not all-time."""
    recent: list[H2HMatch] = []
    for _ in range(recent_wins_a):
        recent.append(H2HMatch(winner=a, loser=b, score="3-1"))
    for _ in range(recent_wins_b):
        recent.append(H2HMatch(winner=b, loser=a, score="3-1"))
    recent_n = recent_wins_a + recent_wins_b
    all_n = all_wins_a + all_wins_b
    return H2HReport(
        player_a=a,
        player_b=b,
        source="pongdata",
        matches=recent,
        verified=True,
        auto_pass=False,
        reason="verified recent",
        meetings=all_n,
        wins_a=all_wins_a,
        wins_b=all_wins_b,
        recent_meetings=recent_n,
        recent_wins_a=recent_wins_a,
        recent_wins_b=recent_wins_b,
        recent_window=10,
        uses_recent=True,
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
        accas = [t for t in result.tickets if not t.is_single]
        assert len(accas) == 1
        ticket = accas[0]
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
    def test_strong_h2h_marked_and_coin_flip_watchlisted_only(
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
        assert list(by_id) == ["m1"]
        assert by_id["m1"].h2h_strong is True
        assert "m2" not in by_id
        assert any("Coin-flip" in w.reason for w in watch)
        assert any(w.match.match_id == "m2" for w in watch)

    def test_insufficient_h2h_sample_watchlisted_not_clean(
        self, tmp_settings: Settings
    ) -> None:
        thin = _strong_report("A1", "B1", "A1", wins=2, losses=1)  # 3 meetings
        client = FakeH2H({("A1", "B1"): thin})
        cands = [make_match("A1", "B1", "A1", 1.70, mid="m1")]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert clean == []
        assert not rejected
        assert any("Insufficient H2H sample" in w.reason for w in watch)

    def test_lopsided_h2h_vs_cold_form_stays_clean_not_watchlist(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        from tt_elite_bot.clock import now as clock_now

        ledger.upsert_player_flag(
            player="A1",
            session_date=clock_now().date().isoformat(),
            flag="cold",
            reason="looked shaky",
            weight=1.5,
        )
        strong = _strong_report("A1", "B1", "A1", wins=6, losses=1)
        strong2 = _strong_report("A2", "B2", "A2", wins=5, losses=1)
        client = FakeH2H({("A1", "B1"): strong, ("A2", "B2"): strong2})
        cands = [
            make_match("A1", "B1", "A1", 1.65, mid="m1"),
            make_match("A2", "B2", "A2", 1.80, mid="m2"),
        ]
        result = evaluate_window(
            cands, tmp_settings, ledger=ledger, h2h_client=client  # type: ignore[arg-type]
        )
        # Clean legs must not also appear on watch_list.
        clean_sels = {(leg.selection or "").lower() for leg in result.clean_legs}
        watch_sels = {
            (w.match.selection or "").lower() for w in result.watch_list
        }
        assert clean_sels.isdisjoint(watch_sels)
        # Advisory lives on CleanLeg.watch_reason only.
        cold_clean = [
            leg for leg in result.clean_legs if leg.selection == "A1"
        ]
        assert cold_clean
        assert "Lopsided H2H" in (cold_clean[0].watch_reason or "")
        assert not any("Lopsided H2H" in w.reason for w in result.watch_list)


class TestNoSameDayStreakChase:
    def test_hot_streak_is_not_required_to_qualify(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """Without chasing, plain sweet-spot legs still qualify (hot not needed)."""
        from tt_elite_bot.clock import now as clock_now

        today = clock_now().date().isoformat()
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


class TestStrictCleanH2HGateLiveScanRegression:
    """Live scan 2820859: Fira 51% coin-flip must never pad Panczyk into an acca."""

    def test_fira_coin_flip_excluded_even_when_product_would_clear_3(
        self, tmp_settings: Settings
    ) -> None:
        # Panczyk @ 1.52 — 6W-1L (86%) over 7 meetings → CLEAN
        panczyk = _strong_report(
            "Mucha, Grzegorz",
            "Panczyk, Adrian",
            "Panczyk, Adrian",
            wins=6,
            losses=1,
        )
        # Fira @ 1.86 — 91W-88L (51%) over 179 → WATCH only (not clean)
        fira = _strong_report(
            "Fira, Damian",
            "Wiza, Roman",
            "Fira, Damian",
            wins=91,
            losses=88,
        )
        client = FakeH2H(
            {
                ("Mucha, Grzegorz", "Panczyk, Adrian"): panczyk,
                ("Fira, Damian", "Wiza, Roman"): fira,
            }
        )
        legs = [
            make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Panczyk, Adrian",
                1.52,
                mid="panczyk",
            ),
            make_match(
                "Fira, Damian",
                "Wiza, Roman",
                "Fira, Damian",
                1.86,
                mid="fira",
            ),
        ]
        result = evaluate_window(
            legs, tmp_settings, h2h_client=client  # type: ignore[arg-type]
        )
        assert len(result.clean_legs) == 1
        assert result.clean_legs[0].selection == "Panczyk, Adrian"
        assert result.clean_legs[0].h2h_strong is True
        # One clean leg → single ticket (no acca without a 2nd clean leg).
        assert result.status == "QUALIFY"
        assert len(result.tickets) == 1
        assert result.tickets[0].is_single
        assert result.tickets[0].legs[0].selection == "Panczyk, Adrian"
        assert any(
            w.match.selection == "Fira, Damian" and "Coin-flip" in w.reason
            for w in result.watch_list
        )
        assert all(leg.selection != "Fira, Damian" for leg in result.clean_legs)

    def test_fira_at_205_still_cannot_build_acca(
        self, tmp_settings: Settings
    ) -> None:
        """1.52 × 2.05 would clear 3.00 — still no acca if Fira is a 51% coin flip."""
        panczyk = _strong_report(
            "Mucha, Grzegorz",
            "Panczyk, Adrian",
            "Panczyk, Adrian",
            wins=6,
            losses=1,
        )
        fira = _strong_report(
            "Fira, Damian",
            "Wiza, Roman",
            "Fira, Damian",
            wins=91,
            losses=88,
        )
        client = FakeH2H(
            {
                ("Mucha, Grzegorz", "Panczyk, Adrian"): panczyk,
                ("Fira, Damian", "Wiza, Roman"): fira,
            }
        )
        legs = [
            make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Panczyk, Adrian",
                1.52,
                mid="panczyk",
            ),
            make_match(
                "Fira, Damian",
                "Wiza, Roman",
                "Fira, Damian",
                2.05,
                mid="fira",
            ),
        ]
        result = evaluate_window(
            legs, tmp_settings, h2h_client=client  # type: ignore[arg-type]
        )
        # Panczyk alone is clean → single only; Fira outside sweet spot / coin-flip.
        assert result.status == "QUALIFY"
        assert len(result.clean_legs) == 1
        assert result.clean_legs[0].selection == "Panczyk, Adrian"
        assert all(t.is_single for t in result.tickets)
        assert all(
            "Fira" not in leg.selection
            for ticket in result.tickets
            for leg in ticket.legs
        )


class TestRecentH2HWindowOverAllTime:
    """Recent window still drives separation notes; all-time floor demotes rivals."""

    def test_fira_recent_3_7_stays_watch_despite_all_time_lead(
        self, tmp_settings: Settings
    ) -> None:
        report = _recent_vs_all_time_report(
            "Fira, Damian",
            "Wiza, Roman",
            recent_wins_a=3,
            recent_wins_b=7,
            all_wins_a=91,
            all_wins_b=88,
        )
        client = FakeH2H({("Fira, Damian", "Wiza, Roman"): report})
        cands = [
            make_match(
                "Fira, Damian",
                "Wiza, Roman",
                "Fira, Damian",
                1.86,
                mid="fira",
            )
        ]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert clean == []
        assert not rejected
        assert any(w.match.selection == "Fira, Damian" for w in watch)
        note = next(w.reason for w in watch if w.match.selection == "Fira, Damian")
        assert "3W-7L" in note or "30%" in note
        assert "recent" in note.lower() or "Coin-flip" in note or "weak" in note.lower()
        assert any(w.h2h_win_rate == pytest.approx(0.30) for w in watch)

    def test_compact_note_when_total_meetings_within_window(self) -> None:
        report = _strong_report(
            "Mucha, Grzegorz",
            "Panczyk, Adrian",
            "Panczyk, Adrian",
            wins=6,
            losses=1,
        )
        note = format_h2h_note(
            wins=6,
            losses=1,
            meetings=7,
            win_rate=6 / 7,
            report=report,
            selection="Panczyk, Adrian",
            strong=True,
        )
        assert note == "Strong H2H separation (6W-1L, 86% across 7)"
        assert "all-time" not in note


def _panczyk_mucha_report() -> H2HReport:
    """Dec 12 live: Panczyk 6–1 all-time / recent, one 3-2 among wins — still clean."""
    a, b = "Mucha, Grzegorz", "Panczyk, Adrian"
    recent = [
        H2HMatch(winner=b, loser=a, score="1-3", date="Dec 12, 2026"),
        H2HMatch(winner=b, loser=a, score="0-3", date="Dec 6, 2026"),
        H2HMatch(winner=b, loser=a, score="2-3", date="Dec 6, 2026"),
        H2HMatch(winner=b, loser=a, score="1-3", date="Nov 23, 2026"),
        H2HMatch(winner=b, loser=a, score="0-3", date="Nov 23, 2026"),
        H2HMatch(winner=a, loser=b, score="3-2", date="Oct 5, 2024"),
        H2HMatch(winner=b, loser=a, score="1-3", date="Oct 5, 2024"),
    ]
    return H2HReport(
        player_a=a,
        player_b=b,
        source="pongdata",
        matches=recent,
        verified=True,
        auto_pass=False,
        reason="verified recent",
        meetings=7,
        wins_a=1,
        wins_b=6,
        recent_meetings=7,
        recent_wins_a=1,
        recent_wins_b=6,
        recent_window=10,
        uses_recent=True,
        last_h2h_days_ago=0,
    )


def _wiza_fira_report() -> H2HReport:
    """Dec 12 live false positive: Wiza 7–3 last 10 but 88–91 all-time."""
    report = _recent_vs_all_time_report(
        "Fira, Damian",
        "Wiza, Roman",
        recent_wins_a=3,
        recent_wins_b=7,
        all_wins_a=91,
        all_wins_b=88,
    )
    report.last_h2h_days_ago = 21
    return report


def _sikon_sawicki_report() -> H2HReport:
    """
    Dec 12 live false positive: Sikon 7–3 last 10, but 15–18 all-time and
    3 of last 4 wins were 3-2 deciders (thin set margin).
    """
    a, b = "Sawicki, Piotr", "Sikon, Mateusz"
    # Newest-first recent window: 7 Sikon wins / 3 Sawicki wins.
    # 3 of Sikon's last 4 wins are 3-2; 4/7 scored wins are deciders (≥50%).
    # Set WR stays ≥58% so the decider-share guard is what fires when the
    # all-time floor is disabled in tests.
    recent = [
        H2HMatch(winner=b, loser=a, score="3-2", date="Nov 28, 2026"),
        H2HMatch(winner=b, loser=a, score="2-3", date="Nov 20, 2026"),
        H2HMatch(winner=a, loser=b, score="3-1", date="Nov 15, 2026"),
        H2HMatch(winner=b, loser=a, score="3-2", date="Nov 10, 2026"),
        H2HMatch(winner=b, loser=a, score="3-0", date="Nov 5, 2026"),
        H2HMatch(winner=a, loser=b, score="3-1", date="Oct 30, 2026"),
        H2HMatch(winner=b, loser=a, score="3-0", date="Oct 25, 2026"),
        H2HMatch(winner=b, loser=a, score="3-0", date="Oct 20, 2026"),
        H2HMatch(winner=a, loser=b, score="3-1", date="Oct 15, 2026"),
        H2HMatch(winner=b, loser=a, score="3-2", date="Oct 10, 2026"),
    ]
    return H2HReport(
        player_a=a,
        player_b=b,
        source="pongdata",
        matches=recent,
        verified=True,
        auto_pass=False,
        reason="verified recent",
        meetings=33,
        wins_a=18,
        wins_b=15,
        recent_meetings=10,
        recent_wins_a=3,
        recent_wins_b=7,
        recent_window=10,
        uses_recent=True,
        last_h2h_days_ago=14,
    )


class TestCleanLegH2HQualityGuards:
    """Dec 12 live: all-time floor + set-dominance / 3-2 decider guards."""

    def test_panczyk_mucha_still_qualifies_as_clean_leg(
        self, tmp_settings: Settings
    ) -> None:
        report = _panczyk_mucha_report()
        peer = _strong_report("A1", "B1", "A1", wins=5, losses=1)
        client = FakeH2H(
            {
                ("Mucha, Grzegorz", "Panczyk, Adrian"): report,
                ("A1", "B1"): peer,
            }
        )
        legs = [
            make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Panczyk, Adrian",
                1.54,
                mid="panczyk",
            ),
            # 1.54 × 1.95 = 3.003 → clears min acca 3.00
            make_match("A1", "B1", "A1", 1.95, mid="peer"),
        ]
        result = evaluate_window(
            legs, tmp_settings, h2h_client=client  # type: ignore[arg-type]
        )
        by_sel = {leg.selection: leg for leg in result.clean_legs}
        assert "Panczyk, Adrian" in by_sel
        panczyk = by_sel["Panczyk, Adrian"]
        assert panczyk.h2h_strong is True
        assert panczyk.h2h_win_rate == pytest.approx(6 / 7)
        assert panczyk.h2h_meetings == 7
        assert not any(
            "Panczyk" in m.selection for m, _ in result.rejected
        )
        assert result.status == "QUALIFY"
        assert any(
            "Panczyk, Adrian" in leg.selection
            for ticket in result.tickets
            for leg in ticket.legs
        )

    def test_wiza_rejected_for_all_time_h2h_floor(
        self, tmp_settings: Settings
    ) -> None:
        report = _wiza_fira_report()
        client = FakeH2H({("Fira, Damian", "Wiza, Roman"): report})
        cands = [
            make_match(
                "Fira, Damian",
                "Wiza, Roman",
                "Wiza, Roman",
                1.72,
                mid="wiza",
            )
        ]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert clean == []
        assert not any(w.match.selection == "Wiza, Roman" for w in watch)
        assert len(rejected) == 1
        match, reason = rejected[0]
        assert match.selection == "Wiza, Roman"
        assert "all-time H2H below floor" in reason
        assert "88-91" in reason
        assert "49%" in reason

    def test_sikon_rejected_for_all_time_floor_and_deciders(
        self, tmp_settings: Settings
    ) -> None:
        report = _sikon_sawicki_report()
        client = FakeH2H({("Sawicki, Piotr", "Sikon, Mateusz"): report})
        cands = [
            make_match(
                "Sawicki, Piotr",
                "Sikon, Mateusz",
                "Sikon, Mateusz",
                2.00,
                mid="sikon",
            )
        ]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert clean == []
        assert not watch
        assert len(rejected) == 1
        _, reason = rejected[0]
        # All-time floor fires first (15-18 / 33 = 45%).
        assert "all-time H2H below floor" in reason
        assert "15-18" in reason
        assert "45%" in reason

        # With the all-time floor disabled, the 3-2 decider / set guard still rejects.
        relaxed = tmp_settings.model_copy(
            update={"all_time_h2h_min_meetings": 1000}
        )
        clean2, rejected2, _ = verify_legs_h2h(
            cands, client, None, settings=relaxed  # type: ignore[arg-type]
        )
        assert clean2 == []
        assert len(rejected2) == 1
        set_reason = rejected2[0][1]
        assert "thin H2H set margin" in set_reason
        assert "3-2 deciders" in set_reason

    def test_absent_set_scorelines_skip_set_dominance_guard(
        self, tmp_settings: Settings
    ) -> None:
        # Strong recent 7-3 with healthy all-time (60%), but no usable scores.
        report = _recent_vs_all_time_report(
            "Alpha, A",
            "Beta, B",
            recent_wins_a=7,
            recent_wins_b=3,
            all_wins_a=30,
            all_wins_b=20,
        )
        for m in report.matches:
            m.score = ""
        report.last_h2h_days_ago = 5
        client = FakeH2H({("Alpha, A", "Beta, B"): report})
        cands = [
            make_match("Alpha, A", "Beta, B", "Alpha, A", 1.70, mid="alpha")
        ]
        clean, rejected, watch = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert rejected == []
        assert watch == []
        assert len(clean) == 1
        assert clean[0].selection == "Alpha, A"
        assert clean[0].h2h_strong is True

    def test_stale_recent_run_rejected_when_all_time_soft(
        self, tmp_settings: Settings
    ) -> None:
        report = _recent_vs_all_time_report(
            "Alpha, A",
            "Beta, B",
            recent_wins_a=7,
            recent_wins_b=3,
            all_wins_a=28,
            all_wins_b=22,  # 56% all-time would pass; use soft 53%
        )
        # Force soft all-time under the stale ceiling (0.55) but above the
        # hard all-time floor (0.52) so only the stale guard fires.
        report.wins_a, report.wins_b, report.meetings = 27, 23, 50  # 54%
        report.last_h2h_days_ago = 30
        for m in report.matches:
            m.score = ""
        client = FakeH2H({("Alpha, A", "Beta, B"): report})
        cands = [
            make_match("Alpha, A", "Beta, B", "Alpha, A", 1.70, mid="alpha")
        ]
        clean, rejected, _ = verify_legs_h2h(
            cands, client, None, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert clean == []
        assert len(rejected) == 1
        assert "stale recent H2H run" in rejected[0][1]
        assert "30d ago" in rejected[0][1]
