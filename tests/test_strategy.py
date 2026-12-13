"""Strategy rules: odds filters, acca builder, multi-ticket split, PASS paths."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HReport
from tt_elite_bot.strategy import (
    evaluate_window,
    filter_odds,
    product_odds,
)
from tests.conftest import make_match


class TestOddsFilters:
    def test_bans_short_priced_favorites(self, tmp_settings: Settings) -> None:
        cands = [
            make_match("A", "B", "A", 1.20),
            make_match("C", "D", "C", 1.35),
            make_match("E", "F", "E", 1.36),
            make_match("G", "H", "G", 1.50),
        ]
        kept, rejected = filter_odds(cands, tmp_settings)
        odds = {c.odds for c in kept}
        assert 1.20 not in odds
        assert 1.35 not in odds
        # 1.36 is above ban but below sweet-spot min 1.45 → rejected
        assert 1.36 not in odds
        assert 1.50 in odds
        assert any("banned short" in r for _, r in rejected)

    def test_sweet_spot_bounds(self, tmp_settings: Settings) -> None:
        cands = [
            make_match("A", "B", "A", 1.45),
            make_match("C", "D", "C", 1.99),
            make_match("E", "F", "E", 2.00),
            make_match("G", "H", "G", 1.44),
            make_match("I", "J", "I", 1.66),
            make_match("K", "L", "K", 1.80),
        ]
        kept, rejected = filter_odds(cands, tmp_settings)
        assert sorted(c.odds for c in kept) == [1.45, 1.66, 1.80, 1.99]
        assert 2.00 not in {c.odds for c in kept}
        assert any("outside sweet spot" in r for _, r in rejected)


class TestAccaBuilder:
    def test_prefer_4plus_when_available(self, tmp_settings: Settings) -> None:
        # 1.55 * 1.60 * 1.65 ≈ 4.092
        legs_src = [
            make_match("A1", "B1", "A1", 1.55, mid="m1"),
            make_match("A2", "B2", "A2", 1.60, mid="m2"),
            make_match("A3", "B3", "A3", 1.65, mid="m3"),
        ]
        result = evaluate_window(legs_src, tmp_settings, ledger=None, h2h_client=None)
        assert result.status == "QUALIFY"
        assert len(result.tickets) == 1
        assert result.tickets[0].total_odds >= 4.00

    def test_accept_3_to_399_when_cannot_reach_4(self, tmp_settings: Settings) -> None:
        # 1.50 * 1.55 * 1.50 = 3.4875
        legs_src = [
            make_match("A1", "B1", "A1", 1.50, mid="m1"),
            make_match("A2", "B2", "A2", 1.55, mid="m2"),
            make_match("A3", "B3", "A3", 1.50, mid="m3"),
        ]
        result = evaluate_window(legs_src, tmp_settings, ledger=None, h2h_client=None)
        assert result.status == "QUALIFY"
        total = result.tickets[0].total_odds
        assert 3.00 <= total < 4.00

    def test_pass_when_combined_under_3(self, tmp_settings: Settings) -> None:
        legs_src = [
            make_match("A1", "B1", "A1", 1.45, mid="m1"),
            make_match("A2", "B2", "A2", 1.45, mid="m2"),
        ]
        # 1.45*1.45 = 2.1025 < 3.00
        result = evaluate_window(legs_src, tmp_settings, ledger=None, h2h_client=None)
        assert result.status == "PASS"
        assert "3.00" in result.reason or "<" in result.reason

    def test_pass_with_fewer_than_two_clean_legs(self, tmp_settings: Settings) -> None:
        legs_src = [make_match("A1", "B1", "A1", 1.80, mid="m1")]
        result = evaluate_window(legs_src, tmp_settings, ledger=None, h2h_client=None)
        assert result.status == "PASS"
        assert "Fewer than 2" in result.reason

    def test_zero_repeated_legs_across_multiple_accas(self, tmp_settings: Settings) -> None:
        # 6 legs that can form two independent ~4.0+ accas
        legs_src = [
            make_match("A1", "B1", "A1", 1.60, mid="m1"),
            make_match("A2", "B2", "A2", 1.65, mid="m2"),
            make_match("A3", "B3", "A3", 1.80, mid="m3"),
            make_match("A4", "B4", "A4", 1.60, mid="m4"),
            make_match("A5", "B5", "A5", 1.65, mid="m5"),
            make_match("A6", "B6", "A6", 1.80, mid="m6"),
        ]
        result = evaluate_window(legs_src, tmp_settings, ledger=None, h2h_client=None)
        assert result.status == "QUALIFY"
        assert len(result.tickets) >= 2
        seen: set[str] = set()
        for ticket in result.tickets:
            for mid in ticket.match_ids:
                assert mid not in seen, "Repeated leg across tickets"
                seen.add(mid)
            assert abs(ticket.stake_share - (1.0 / len(result.tickets))) < 1e-6
            assert ticket.total_odds >= 3.00

    def test_product_odds_helper(self) -> None:
        assert product_odds([2.0, 2.0]) == 4.0
        assert product_odds([1.5, 1.5, 1.5]) == 3.375

    def test_no_singles_ever(self, tmp_settings: Settings) -> None:
        # Even with one price inside the upper band, singles are forbidden
        legs_src = [make_match("A1", "B1", "A1", 1.90, mid="m1")]
        result = evaluate_window(legs_src, tmp_settings)
        assert result.status == "PASS"
        assert result.tickets == []


class TestH2HFailClosedIntegration:
    def test_auto_pass_thin_h2h_is_rejected(self, tmp_settings: Settings) -> None:
        """FAIL CLOSED: 0/1-match / unverifiable H2H never becomes a clean leg."""

        class FakeH2H:
            def verify(self, player_a, player_b, selection=None):
                return H2HReport(
                    player_a=player_a,
                    player_b=player_b,
                    source="test",
                    matches=[],
                    verified=False,
                    auto_pass=True,
                    reason="Auto-PASS: 0/1-match H2H",
                )

        legs_src = [
            make_match("A1", "B1", "A1", 1.65, mid="m1"),
            make_match("A2", "B2", "A2", 1.80, mid="m2"),
            make_match("A3", "B3", "A3", 1.90, mid="m3"),
        ]
        result = evaluate_window(
            legs_src, tmp_settings, h2h_client=FakeH2H()  # type: ignore[arg-type]
        )
        assert result.status == "PASS"
        assert result.clean_legs == []
        assert result.tickets == []
        assert all("H2H fail-closed" in reason for _, reason in result.rejected)
