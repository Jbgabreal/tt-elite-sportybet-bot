"""Regression tests for live Scan Now DOM/strategy bugs (PR #4)."""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import MagicMock

import httpx
import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HClient, H2HMatch, H2HReport
from tt_elite_bot.sportybet_driver import (
    BookResult,
    SportyBetDriver,
    consecutive_loss_streak_from_results,
    parse_match_row_text,
)
from tt_elite_bot.strategy import (
    CleanLeg,
    MatchCandidate,
    dedupe_rejected,
    evaluate_window,
    match_key_for,
    pick_best_side_per_match,
    select_sides_after_h2h,
)
from tests.conftest import make_match


SAMPLE_ROW = "16:05\nID: 24350\nMisiak, Mateusz\nMaruszak, Piotr"


class TestMatchRowParsing:
    def test_multiline_sportybet_row(self) -> None:
        parsed = parse_match_row_text(SAMPLE_ROW)
        assert parsed is not None
        assert parsed.start_time == "16:05"
        assert parsed.game_id == "24350"
        assert parsed.player_a == "Misiak, Mateusz"
        assert parsed.player_b == "Maruszak, Piotr"
        assert "\n" not in parsed.player_a
        assert "\n" not in parsed.player_b
        assert parsed.player_a != parsed.player_b

    def test_rejects_identical_players(self) -> None:
        assert (
            parse_match_row_text("12:00\nID: 1\nSame Player\nSame Player") is None
        )

    def test_scrape_emits_distinct_odds_and_side_index(
        self, tmp_settings: Settings
    ) -> None:
        """Driver scrape must attach game_id + distinct Home/Away odds."""
        driver = SportyBetDriver(tmp_settings, headed=False)

        class FakeBtn:
            def __init__(self, text: str) -> None:
                self._text = text

            def inner_text(self, timeout: int = 0) -> str:
                return self._text

            def click(self, timeout: int = 0) -> None:
                return None

        class FakeOdds:
            def __init__(self, odds: list[str]) -> None:
                self._odds = odds

            def count(self) -> int:
                return len(self._odds)

            def nth(self, i: int) -> FakeBtn:
                return FakeBtn(self._odds[i])

        class FakeNames:
            def count(self) -> int:
                return 0  # force multiline fallback

        class FakeRow:
            def inner_text(self, timeout: int = 0) -> str:
                return SAMPLE_ROW + "\n1.42\n2.20"

            def locator(self, sel: str):
                if "odd" in sel or "outcome" in sel:
                    return FakeOdds(["1.42", "2.20"])
                if "team" in sel or "player" in sel or "participant" in sel:
                    return FakeNames()
                return FakeNames()

        class FakeRows:
            def count(self) -> int:
                return 1

            def nth(self, i: int) -> FakeRow:
                return FakeRow()

        class FakePage:
            def locator(self, sel: str):
                return FakeRows()

            def screenshot(self, **kwargs: Any) -> None:
                return None

            def goto(self, *a: Any, **k: Any) -> None:
                return None

        driver._page = FakePage()
        driver.assert_session_ok = lambda: None  # type: ignore[method-assign]
        driver.goto_tournament = lambda *a, **k: None  # type: ignore[method-assign]
        driver.screenshot = lambda label: tmp_settings.artifacts_dir / "x.png"  # type: ignore[method-assign]

        cands = driver.scrape_upcoming_matches()
        assert len(cands) == 2
        home, away = cands
        assert home.player_a == "Misiak, Mateusz"
        assert home.player_b == "Maruszak, Piotr"
        assert home.selection == "Misiak, Mateusz"
        assert away.selection == "Maruszak, Piotr"
        assert home.odds == 1.42
        assert away.odds == 2.20
        assert home.odds != away.odds
        assert home.game_id == "24350"
        assert away.game_id == "24350"
        assert home.side_index == 0
        assert away.side_index == 1
        assert home.start_time == "16:05"
        assert match_key_for(home) == match_key_for(away) == "id:24350"


class TestH2HFailClosed:
    def test_403_timeout_zero_meetings_pass_with_zero_legs(
        self, tmp_settings: Settings
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Just a moment...")

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            tertiary_base="https://scores24.live/en/table-tennis/h2h",
            client=client,
        )
        legs = [
            make_match("A1", "B1", "A1", 1.65, mid="m1|a", game_id="1"),
            make_match("A2", "B2", "A2", 1.80, mid="m2|a", game_id="2"),
            make_match("A3", "B3", "A3", 1.90, mid="m3|a", game_id="3"),
        ]
        result = evaluate_window(legs, tmp_settings, h2h_client=h2h)
        h2h.close()
        assert result.status == "PASS"
        assert result.clean_legs == []
        assert result.tickets == []
        assert len(result.rejected) >= 1
        assert all("fail-closed" in r.lower() for _, r in result.rejected)

    def test_zero_meetings_auto_pass_rejected(self, tmp_settings: Settings) -> None:
        class FakeH2H:
            def verify(self, player_a, player_b, selection=None):
                return H2HReport(
                    player_a=player_a,
                    player_b=player_b,
                    source="test",
                    matches=[],
                    verified=False,
                    auto_pass=True,
                    reason="Auto-PASS: 0/1-match H2H or unverifiable matchup",
                )

        result = evaluate_window(
            [
                make_match("A1", "B1", "A1", 1.65, mid="m1"),
                make_match("A2", "B2", "A2", 1.80, mid="m2"),
            ],
            tmp_settings,
            h2h_client=FakeH2H(),  # type: ignore[arg-type]
        )
        assert result.status == "PASS"
        assert result.clean_legs == []
        assert result.tickets == []

    def test_browser_fetch_fallback_used_on_httpx_403(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="blocked")

        html = (
            "<html><body>"
            "<p>Alice 3-1 Bob</p><p>Alice 3-0 Bob</p><p>Bob 3-2 Alice</p>"
            "</body></html>"
        )

        def browser_fetch(url: str) -> Optional[str]:
            calls.append(url)
            return html

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            client=client,
            browser_fetch=browser_fetch,
        )
        report = h2h.verify("Alice", "Bob", selection="Alice")
        h2h.close()
        assert calls, "browser_fetch should run after httpx 403"
        assert report.verified
        assert report.match_count >= 2
        assert not report.auto_pass


class TestPostH2HSideSelection:
    def test_legacy_pick_still_one_side(self) -> None:
        both_sides = [
            make_match(
                "Misiak, Mateusz",
                "Maruszak, Piotr",
                "Misiak, Mateusz",
                1.55,
                mid="id:24350|a",
                game_id="24350",
                side_index=0,
            ),
            make_match(
                "Misiak, Mateusz",
                "Maruszak, Piotr",
                "Maruszak, Piotr",
                2.10,
                mid="id:24350|b",
                game_id="24350",
                side_index=1,
            ),
            make_match("A2", "B2", "A2", 1.80, mid="m2", game_id="99"),
            make_match("A3", "B3", "A3", 1.90, mid="m3", game_id="100"),
        ]
        kept, discarded = pick_best_side_per_match(both_sides)
        keys = [match_key_for(c) for c in kept]
        assert len(keys) == len(set(keys))
        assert sum(1 for c in kept if c.game_id == "24350") == 1
        assert discarded

    def test_both_sweet_spot_sides_evaluated_then_one_kept(
        self, tmp_settings: Settings
    ) -> None:
        """Do not drop the stronger H2H side before verification (scan #2 bug)."""
        calls: list[tuple[str, str, str | None]] = []

        # Live scan #2 pattern: both sides in allowed bands; old code kept Pyrek
        # (weaker H2H) and skipped Mucha @ 1.52 before H2H.
        legs = [
            make_match(
                "Pyrek, Dawid",
                "Mucha, Grzegorz",
                "Pyrek, Dawid",
                1.85,
                mid="id:100|a",
                game_id="100",
                side_index=0,
            ),
            make_match(
                "Pyrek, Dawid",
                "Mucha, Grzegorz",
                "Mucha, Grzegorz",
                1.52,
                mid="id:100|b",
                game_id="100",
                side_index=1,
            ),
            make_match(
                "Misiak, Mateusz",
                "Maruszak, Piotr",
                "Misiak, Mateusz",
                1.50,
                mid="id:200|a",
                game_id="200",
                side_index=0,
            ),
            make_match(
                "A3",
                "B3",
                "A3",
                1.80,
                mid="id:300|a",
                game_id="300",
            ),
        ]

        class FakeH2HMulti:
            def verify(self, player_a, player_b, selection=None):
                calls.append((player_a, player_b, selection))
                if "Pyrek" in player_a or "Pyrek" in player_b:
                    matches = [
                        H2HMatch(
                            winner="Mucha, Grzegorz",
                            loser="Pyrek, Dawid",
                            score="3-0",
                        )
                        for _ in range(9)
                    ] + [
                        H2HMatch(
                            winner="Pyrek, Dawid",
                            loser="Mucha, Grzegorz",
                            score="3-1",
                        )
                    ]
                elif "Misiak" in player_a:
                    matches = [
                        H2HMatch(
                            winner="Misiak, Mateusz",
                            loser="Maruszak, Piotr",
                            score="3-1",
                        )
                        for _ in range(37)
                    ] + [
                        H2HMatch(
                            winner="Maruszak, Piotr",
                            loser="Misiak, Mateusz",
                            score="3-1",
                        )
                        for _ in range(21)
                    ]
                else:
                    matches = [
                        H2HMatch(winner=player_a, loser=player_b, score="3-1")
                        for _ in range(5)
                    ]
                return H2HReport(
                    player_a=player_a,
                    player_b=player_b,
                    source="ogtabletennis",
                    matches=matches,
                    verified=True,
                    auto_pass=False,
                    reason="verified",
                )

        result = evaluate_window(
            legs, tmp_settings, h2h_client=FakeH2HMulti()  # type: ignore[arg-type]
        )
        # Both sides of Pyrek/Mucha were verified (not pre-dropped).
        pyrek_calls = [c for c in calls if "Pyrek" in c[0] or "Pyrek" in c[1]]
        assert len(pyrek_calls) >= 2
        # After H2H, Mucha (90%) is clean; Pyrek (10%) fails the ≥65% gate
        # and is watch-listed (never clean / never an "after H2H" discard of a
        # clean peer — weak H2H never enters clean_legs).
        assert any("Mucha" in leg.selection for leg in result.clean_legs)
        assert not any(
            leg.selection == "Pyrek, Dawid" and leg.match.game_id == "100"
            for leg in result.clean_legs
        )
        assert any(
            w.match.selection == "Pyrek, Dawid"
            and ("Coin-flip" in w.reason or "weak H2H" in w.reason)
            for w in result.watch_list
        )
        # Never both sides in clean legs
        assert sum(1 for leg in result.clean_legs if leg.match.game_id == "100") == 1

    def test_select_sides_after_h2h_prefers_win_rate(self) -> None:
        strong = CleanLeg(
            match=make_match("A", "B", "A", 1.90, mid="id:1|a", game_id="1"),
            h2h_win_rate=0.80,
            h2h_meetings=10,
            h2h_strong=True,
        )
        weak = CleanLeg(
            match=make_match("A", "B", "B", 1.50, mid="id:1|b", game_id="1"),
            h2h_win_rate=0.20,
            h2h_meetings=10,
            h2h_strong=False,
        )
        kept, discarded = select_sides_after_h2h([weak, strong])
        assert len(kept) == 1
        assert kept[0].selection == "A"
        assert discarded and "after H2H" in discarded[0][1]


class TestNoRepeatedMatches:
    def test_zero_shared_matches_across_accas(self, tmp_settings: Settings) -> None:
        # Two sides of same fixture must never appear across / within accas.
        legs = [
            make_match("A1", "B1", "A1", 1.60, mid="id:1|a", game_id="1", side_index=0),
            make_match("A1", "B1", "B1", 1.65, mid="id:1|b", game_id="1", side_index=1),
            make_match("A2", "B2", "A2", 1.65, mid="id:2|a", game_id="2"),
            make_match("A3", "B3", "A3", 1.60, mid="id:3|a", game_id="3"),
            make_match("A4", "B4", "A4", 1.65, mid="id:4|a", game_id="4"),
            make_match("A5", "B5", "A5", 1.80, mid="id:5|a", game_id="5"),
            make_match("A6", "B6", "A6", 1.80, mid="id:6|a", game_id="6"),
        ]
        result = evaluate_window(legs, tmp_settings, h2h_client=None)
        assert result.status == "QUALIFY"
        seen: set[str] = set()
        for ticket in result.tickets:
            if ticket.is_single:
                continue  # singles may share fixtures with accas
            keys = [leg.match_key for leg in ticket.legs]
            assert len(keys) == len(set(keys)), "duplicate match inside one acca"
            for key in keys:
                assert key not in seen, "match repeated across accas"
                seen.add(key)

    def test_rejected_list_keeps_both_sides(self) -> None:
        """Bug A: Side 2 must remain visible even with the same reject reason."""
        m1 = make_match("A", "B", "A", 1.20, mid="id:1|a", game_id="1")
        m2 = make_match("A", "B", "B", 1.20, mid="id:1|b", game_id="1")
        rejected = [
            (m1, "banned short-priced favorite trap odds=1.20"),
            (m2, "banned short-priced favorite trap odds=1.20"),
        ]
        out = dedupe_rejected(rejected)
        assert len(out) == 2
        assert {m.selection for m, _ in out} == {"A", "B"}

    def test_rejected_list_dedupes_exact_side_duplicate(self) -> None:
        m1 = make_match("A", "B", "A", 1.20, mid="id:1|a", game_id="1")
        rejected = [
            (m1, "banned short-priced favorite trap odds=1.20"),
            (m1, "banned short-priced favorite trap odds=1.20"),
        ]
        out = dedupe_rejected(rejected)
        assert len(out) == 1


class TestBookingCodeNoStake:
    def test_book_bet_does_not_require_stake_input(
        self, tmp_settings: Settings
    ) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        clicked: list[str] = []
        stake_calls: list[float] = []

        driver.assert_session_ok = lambda: None  # type: ignore[method-assign]
        driver.goto_tournament = lambda *a, **k: None  # type: ignore[method-assign]
        driver.ensure_on_tt_elite_page = lambda *, force=False: None  # type: ignore[method-assign]
        driver.clear_betslip = lambda *a, **k: 0  # type: ignore[method-assign]
        driver._close_booking_modal = lambda *a, **k: True  # type: ignore[method-assign]
        driver.screenshot = lambda label: tmp_settings.artifacts_dir / "b.png"  # type: ignore[method-assign]
        driver._read_booking_code = lambda: "ABC123"  # type: ignore[method-assign]
        driver.read_betslip = lambda: ([], 3.42, 0.0)  # type: ignore[method-assign]
        driver._betslip_selection_count = lambda: len(clicked)  # type: ignore[method-assign]
        driver._ensure_betslip_panel_ready = lambda: None  # type: ignore[method-assign]

        def fake_click(leg: CleanLeg) -> None:
            clicked.append(leg.selection)

        def fake_set_stake(stake_ngn: float) -> None:
            stake_calls.append(stake_ngn)
            raise RuntimeError("Stake input not found")

        driver._click_selection = fake_click  # type: ignore[method-assign]
        driver.set_stake = fake_set_stake  # type: ignore[method-assign]

        class FakeBookBtn:
            def count(self) -> int:
                return 1

            @property
            def first(self):
                return self

            def scroll_into_view_if_needed(self, timeout: int = 0) -> None:
                return None

            def click(self, timeout: int = 0, force: bool = False) -> None:
                return None

        class FakePage:
            def locator(self, sel: str):
                return FakeBookBtn()

        driver._page = FakePage()
        driver._locate_book_a_bet = lambda: FakeBookBtn()  # type: ignore[method-assign]

        legs = [
            CleanLeg(
                match=make_match(
                    "A", "B", "A", 1.80, mid="id:1|a", game_id="1", side_index=0
                )
            ),
            CleanLeg(
                match=make_match(
                    "C", "D", "C", 1.90, mid="id:2|a", game_id="2", side_index=0
                )
            ),
        ]
        result = driver.book_bet(legs, stake_ngn=1000.0, navigate=False, require_stake=False)
        assert isinstance(result, BookResult)
        assert result.booking_code == "ABC123"
        assert clicked == ["A", "C"]
        assert stake_calls == [], "dry-run Booking Code must not touch stake input"


class TestSide2EvaluationBugA:
    def test_nested_outcome_odds_do_not_duplicate_home(
        self, tmp_settings: Settings
    ) -> None:
        """SportyBet DOM: div.m-outcome + span.m-outcome-odds must not yield Home,Home."""
        driver = SportyBetDriver(tmp_settings, headed=False)

        class FakeBtn:
            def __init__(self, text: str) -> None:
                self._text = text

            def inner_text(self, timeout: int = 0) -> str:
                return self._text

        class NestedOdds:
            """Simulates [div 1.54, span 1.54, div 2.20, span 2.20] matching."""

            def __init__(self) -> None:
                self._odds = ["1.54", "1.54", "2.20", "2.20"]

            def count(self) -> int:
                return len(self._odds)

            def nth(self, i: int) -> FakeBtn:
                return FakeBtn(self._odds[i])

        class PreferContainers:
            def count(self) -> int:
                return 2

            def nth(self, i: int) -> FakeBtn:
                return FakeBtn(["1.54", "2.20"][i])

        class FakeRow:
            def locator(self, sel: str):
                if sel in {"div.m-outcome", ".m-outcome", "button[class*='odd']"}:
                    return PreferContainers()
                if "odd" in sel or "outcome" in sel:
                    return NestedOdds()
                return NestedOdds()

        odd_a, odd_b = driver._extract_two_winner_odds(FakeRow())
        assert odd_a == 1.54
        assert odd_b == 2.20

    def test_side2_inside_sweet_spot_qualifies_when_side1_outside(
        self, tmp_settings: Settings
    ) -> None:
        """Pyrek @ 2.20 out / Mucha @ 1.54 in → Mucha must become the clean leg."""

        class FakeH2H:
            def apply_pongdata_session_sweeps(self, ledger, candidates) -> int:
                return 0

            def verify(self, player_a, player_b, selection=None):
                from tt_elite_bot.h2h import selection_in_name

                # 8-1 for Mucha (player_b when SportyBet lists Pyrek vs Mucha)
                matches = []
                for _ in range(8):
                    matches.append(
                        H2HMatch(
                            winner="Mucha, Grzegorz",
                            loser="Pyrek, Dawid",
                            score="3-1",
                        )
                    )
                matches.append(
                    H2HMatch(
                        winner="Pyrek, Dawid",
                        loser="Mucha, Grzegorz",
                        score="3-2",
                    )
                )
                sel = selection or player_a
                wins = sum(
                    1 for m in matches if selection_in_name(sel, m.winner)
                )
                losses = sum(
                    1 for m in matches if selection_in_name(sel, m.loser)
                )
                meetings = wins + losses
                rate = wins / meetings if meetings else 0.0
                return H2HReport(
                    player_a=player_a,
                    player_b=player_b,
                    source="pongdata",
                    matches=matches,
                    verified=True,
                    auto_pass=False,
                    reason=(
                        f"pongdata: {wins}-{losses} "
                        f"({rate:.0%} over {meetings} meetings)"
                    ),
                )

        cands = [
            make_match(
                "Pyrek, Dawid",
                "Mucha, Grzegorz",
                "Pyrek, Dawid",
                2.20,
                mid="id:100|a",
                game_id="100",
                side_index=0,
            ),
            make_match(
                "Pyrek, Dawid",
                "Mucha, Grzegorz",
                "Mucha, Grzegorz",
                1.54,
                mid="id:100|b",
                game_id="100",
                side_index=1,
            ),
            make_match(
                "Fira, Damian",
                "Sikon, Mateusz",
                "Fira, Damian",
                1.90,
                mid="id:200|a",
                game_id="200",
                side_index=0,
            ),
            make_match(
                "Fira, Damian",
                "Sikon, Mateusz",
                "Sikon, Mateusz",
                1.90,
                mid="id:200|b",
                game_id="200",
                side_index=1,
            ),
        ]

        class FakeH2HMulti(FakeH2H):
            def verify(self, player_a, player_b, selection=None):
                if "Pyrek" in player_a or "Mucha" in player_a:
                    return FakeH2H.verify(self, player_a, player_b, selection)
                # Fira/Sikon level 7-7 — coin flip but verified ≥2
                matches = []
                for _ in range(7):
                    matches.append(
                        H2HMatch(
                            winner="Fira, Damian",
                            loser="Sikon, Mateusz",
                            score="3-1",
                        )
                    )
                for _ in range(7):
                    matches.append(
                        H2HMatch(
                            winner="Sikon, Mateusz",
                            loser="Fira, Damian",
                            score="3-1",
                        )
                    )
                sel = selection or player_a
                from tt_elite_bot.h2h import selection_in_name

                wins = sum(
                    1 for m in matches if selection_in_name(sel, m.winner)
                )
                losses = sum(
                    1 for m in matches if selection_in_name(sel, m.loser)
                )
                meetings = wins + losses
                rate = wins / meetings if meetings else 0.0
                return H2HReport(
                    player_a=player_a,
                    player_b=player_b,
                    source="pongdata",
                    matches=matches,
                    verified=True,
                    auto_pass=False,
                    reason=(
                        f"pongdata: {wins}-{losses} "
                        f"({rate:.0%} over {meetings} meetings)"
                    ),
                )

        result = evaluate_window(
            cands, tmp_settings, h2h_client=FakeH2HMulti()
        )
        # Pyrek @ 2.20 outside sweet spot → rejected; Mucha @ 1.54 must qualify
        assert any(
            m.selection == "Pyrek, Dawid" and "outside sweet spot" in r
            for m, r in result.rejected
        )
        assert any("Mucha" in leg.selection for leg in result.clean_legs)
        assert not any(
            leg.selection == "Pyrek, Dawid" and leg.match.game_id == "100"
            for leg in result.clean_legs
        )
        # Fira/Sikon 7–7 coin-flip must stay on watch_list, never clean_legs / accas
        assert not any("Fira" in leg.selection for leg in result.clean_legs)
        assert not any("Sikon" in leg.selection for leg in result.clean_legs)
        assert any(
            "Fira" in w.match.selection or "Sikon" in w.match.selection
            for w in result.watch_list
        )
        # Only Mucha is clean → one single ticket, no acca (need ≥2 clean for acca).
        assert len(result.clean_legs) == 1
        assert all(t.is_single for t in result.tickets)
        assert len(result.tickets) == 1
        # Side 2 still visible in rejected when skipped after H2H on other fixture
        # or Pyrek remains listed — never silently drop Side 2 of game 100 from rejected
        pyrek_rej = [
            m for m, r in result.rejected if m.selection == "Pyrek, Dawid"
        ]
        assert pyrek_rej


class TestLossStreakFromHistory:
    def test_streak_stops_at_first_win(self) -> None:
        # Newest first: Lost, Lost, Lost, Won, Lost → streak 3
        assert (
            consecutive_loss_streak_from_results(
                ["lost", "lost", "lost", "won", "lost"]
            )
            == 3
        )

    def test_streak_skips_voids(self) -> None:
        assert (
            consecutive_loss_streak_from_results(
                ["void", "lost", "lost", "won"]
            )
            == 2
        )

    def test_streak_zero_when_latest_won(self) -> None:
        assert consecutive_loss_streak_from_results(["won", "lost", "lost"]) == 0

    def test_settings_manual_override(self, tmp_settings: Settings, tmp_path) -> None:
        from tt_elite_bot.web.schemas import DashboardSettingsUpdate
        from tt_elite_bot.web.service import DashboardService

        service = DashboardService(tmp_settings)
        assert service.ledger.get_consecutive_losses() == 0
        service.update_settings(DashboardSettingsUpdate(loss_streak_override=3))
        assert service.ledger.get_consecutive_losses() == 3
