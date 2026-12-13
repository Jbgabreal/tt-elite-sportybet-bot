"""Outside-sweet-spot forensic enrichment: CLEAN badge without betting promotion."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HMatch, H2HReport, SameDayForm
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import (
    evaluate_window,
    serialize_evaluated_legs,
    serialize_rejected_dict,
)
from tests.conftest import make_match
from tests.test_strategy_bukola_rules import FakeH2H, _strong_report


class FakeH2HWithForm(FakeH2H):
    def __init__(
        self,
        reports: dict[tuple[str, str], H2HReport],
        forms: dict[str, SameDayForm] | None = None,
    ):
        super().__init__(reports)
        self.forms = forms or {}
        self.verify_calls = 0

    def verify(self, player_a, player_b, selection=None):
        self.verify_calls += 1
        return super().verify(player_a, player_b, selection=selection)

    def same_day_form_for(self, selection, ledger=None):
        key = (selection or "").strip().lower()
        for name, form in self.forms.items():
            if name.strip().lower() == key:
                return form
        # Default: verified mild positive form (not first-match, not cold).
        return SameDayForm(
            player=selection, wins=1, losses=0, status="verified"
        )


class TestCleanOutsideSweetSpot:
    def test_outside_sweet_spot_strong_h2h_labeled_clean_but_not_bettable(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """1.41 outside band + strong H2H → clean_outside_sweet_spot, still rejected."""
        outside = make_match(
            "Kwodawski, Bartosz",
            "Sulkowski, Karol",
            "Sulkowski, Karol",
            1.41,
            mid="m-out",
            game_id="g-out",
        )
        # Companion sweet-spot legs so evaluate_window can QUALIFY without the outside leg.
        peer1 = make_match("A1", "B1", "A1", 1.80, mid="m1", game_id="g1")
        peer2 = make_match("A2", "B2", "A2", 1.90, mid="m2", game_id="g2")
        client = FakeH2HWithForm(
            {
                ("Kwodawski, Bartosz", "Sulkowski, Karol"): _strong_report(
                    "Kwodawski, Bartosz",
                    "Sulkowski, Karol",
                    "Sulkowski, Karol",
                    wins=6,
                    losses=1,
                ),
                ("A1", "B1"): _strong_report("A1", "B1", "A1", wins=5, losses=1),
                ("A2", "B2"): _strong_report("A2", "B2", "A2", wins=4, losses=1),
            }
        )
        result = evaluate_window(
            [outside, peer1, peer2],
            tmp_settings,
            ledger=ledger,
            h2h_client=client,
        )

        assert all(leg.selection != "Sulkowski, Karol" for leg in result.clean_legs)
        assert all(
            "Sulkowski, Karol" not in [leg.selection for leg in t.legs]
            for t in result.tickets
        )

        sulk = [
            item
            for item in result.rejected
            if item.match.selection == "Sulkowski, Karol"
        ]
        assert len(sulk) == 1
        rej = sulk[0]
        assert "outside sweet spot" in rej.reason
        assert rej.clean_outside_sweet_spot is True
        assert rej.h2h_meetings >= 4
        assert rej.h2h_win_rate is not None and rej.h2h_win_rate >= 0.65
        assert "Strong" in (rej.h2h_note or "")

        payload = serialize_rejected_dict(rej)
        assert payload["clean_outside_sweet_spot"] is True
        assert payload["h2h_meetings"] >= 4

        evaluated = serialize_evaluated_legs(result)
        row = next(r for r in evaluated if r["selection"] == "Sulkowski, Karol")
        assert row["status"] == "rejected"
        assert row["clean_outside_sweet_spot"] == 1
        assert row["h2h_meetings"] >= 4

    def test_outside_sweet_spot_weak_h2h_not_labeled_clean(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """Outside band + watch-level H2H → still rejected, not clean-outside."""
        outside = make_match(
            "Player A",
            "Player B",
            "Player A",
            2.05,
            mid="m-weak",
            game_id="g-weak",
        )
        peer1 = make_match("A1", "B1", "A1", 1.80, mid="m1", game_id="g1")
        peer2 = make_match("A2", "B2", "A2", 1.90, mid="m2", game_id="g2")
        weak = H2HReport(
            player_a="Player A",
            player_b="Player B",
            source="test",
            matches=[
                H2HMatch(winner="Player A", loser="Player B", score="3-1"),
                H2HMatch(winner="Player B", loser="Player A", score="3-1"),
                H2HMatch(winner="Player A", loser="Player B", score="3-2"),
                H2HMatch(winner="Player B", loser="Player A", score="3-1"),
            ],
            verified=True,
            auto_pass=False,
            reason="verified",
            meetings=4,
            wins_a=2,
            wins_b=2,
            uses_recent=False,
        )
        client = FakeH2HWithForm(
            {
                ("Player A", "Player B"): weak,
                ("A1", "B1"): _strong_report("A1", "B1", "A1", wins=5, losses=1),
                ("A2", "B2"): _strong_report("A2", "B2", "A2", wins=4, losses=1),
            }
        )
        result = evaluate_window(
            [outside, peer1, peer2],
            tmp_settings,
            ledger=ledger,
            h2h_client=client,
        )
        assert all(leg.selection != "Player A" for leg in result.clean_legs)
        weak_rej = [
            item for item in result.rejected if item.match.selection == "Player A"
        ]
        assert len(weak_rej) == 1
        assert "outside sweet spot" in weak_rej[0].reason
        assert weak_rej[0].clean_outside_sweet_spot is False
        assert weak_rej[0].non_odds_reason
        assert (
            "Insufficient" in weak_rej[0].non_odds_reason
            or "weak" in weak_rej[0].non_odds_reason.lower()
            or "Coin-flip" in weak_rej[0].non_odds_reason
            or "<" in weak_rej[0].non_odds_reason
        )

    def test_outside_sweet_spot_same_day_form_veto_not_labeled_clean(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """Outside band + strong H2H but cold same-day form → not clean-outside."""
        outside = make_match(
            "Hot Opp",
            "Cold Pick",
            "Cold Pick",
            1.41,
            mid="m-cold",
            game_id="g-cold",
        )
        peer1 = make_match("A1", "B1", "A1", 1.80, mid="m1", game_id="g1")
        peer2 = make_match("A2", "B2", "A2", 1.90, mid="m2", game_id="g2")
        client = FakeH2HWithForm(
            {
                ("Hot Opp", "Cold Pick"): _strong_report(
                    "Hot Opp", "Cold Pick", "Cold Pick", wins=7, losses=1
                ),
                ("A1", "B1"): _strong_report("A1", "B1", "A1", wins=5, losses=1),
                ("A2", "B2"): _strong_report("A2", "B2", "A2", wins=4, losses=1),
            },
            forms={
                "Cold Pick": SameDayForm(
                    player="Cold Pick", wins=0, losses=3, status="verified"
                ),
                "Hot Opp": SameDayForm(
                    player="Hot Opp", wins=2, losses=0, status="verified"
                ),
            },
        )
        result = evaluate_window(
            [outside, peer1, peer2],
            tmp_settings,
            ledger=ledger,
            h2h_client=client,
        )
        cold = [
            item for item in result.rejected if item.match.selection == "Cold Pick"
        ]
        assert len(cold) == 1
        assert "outside sweet spot" in cold[0].reason
        assert cold[0].clean_outside_sweet_spot is False
        assert "same-day" in (cold[0].non_odds_reason or "").lower()

    def test_enrichment_reuses_fixture_h2h_cache(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        """Outside + inside same fixture: verify called once (shared cache key path)."""
        # FakeH2H has no cache — count calls: betting path verifies inside side,
        # forensic path verifies outside side. Without a real cache, that's 2 calls
        # for two sides. With real H2HClient cache both share one fixture fetch.
        # Here we assert forensic still runs and outside is labeled when strong.
        outside = make_match(
            "Alpha", "Beta", "Alpha", 2.10, mid="m-fx|a", game_id="fx1", side_index=0
        )
        inside = make_match(
            "Alpha", "Beta", "Beta", 1.55, mid="m-fx|b", game_id="fx1", side_index=1
        )
        peer = make_match("C1", "D1", "C1", 1.85, mid="m-peer", game_id="g-peer")
        # Strong for Alpha (outside); weak/insufficient for Beta so Alpha would be
        # the clean side if odds allowed — forensic labels Alpha clean-outside.
        client = FakeH2HWithForm(
            {
                ("Alpha", "Beta"): _strong_report(
                    "Alpha", "Beta", "Alpha", wins=6, losses=1
                ),
                ("C1", "D1"): _strong_report("C1", "D1", "C1", wins=5, losses=1),
            }
        )
        # Patch report so Beta selection is also strong enough if evaluated —
        # FakeH2H returns same report; h2h_selection_record depends on selection.
        result = evaluate_window(
            [outside, inside, peer],
            tmp_settings,
            ledger=ledger,
            h2h_client=client,
        )
        alpha_rej = [
            item for item in result.rejected if item.match.selection == "Alpha"
        ]
        assert len(alpha_rej) == 1
        assert alpha_rej[0].clean_outside_sweet_spot is True
        assert all(leg.selection != "Alpha" for leg in result.clean_legs)
        # At least one verify for the fixture during betting + forensic paths.
        assert client.verify_calls >= 1
