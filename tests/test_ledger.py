"""Session scoreline learning: 0-3 sweep flags, hot/cold opponents."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import apply_session_learning, evaluate_window
from tests.conftest import make_match


class TestSweepLearning:
    def test_record_0_3_flags_swept_player(self, ledger: Ledger) -> None:
        ledger.record_leg_scoreline(
            match_id="m1",
            player_a="Alice",
            player_b="Bob",
            winner="Bob",
            score_a=0,
            score_b=3,
        )
        assert ledger.was_swept_0_3("Alice")
        assert not ledger.was_swept_0_3("Bob")
        flags_alice = {f.flag for f in ledger.get_player_flags("Alice")}
        flags_bob = {f.flag for f in ledger.get_player_flags("Bob")}
        assert "swept_0_3" in flags_alice
        assert "cold" in flags_alice
        assert "hot" in flags_bob

    def test_strategy_rejects_swept_selection(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        ledger.record_leg_scoreline(
            match_id="m1",
            player_a="ColdPlayer",
            player_b="HotPlayer",
            winner="HotPlayer",
            score_a=0,
            score_b=3,
        )
        cands = [
            make_match("ColdPlayer", "X", "ColdPlayer", 1.70, mid="n1"),
            make_match("Y", "Z", "Y", 1.80, mid="n2"),
            make_match("P", "Q", "P", 1.90, mid="n3"),
        ]
        kept, rejected = apply_session_learning(cands, ledger)
        assert all(c.selection != "ColdPlayer" for c in kept)
        assert any("swept 0-3" in reason for _, reason in rejected)

    def test_evaluate_window_uses_session_learning(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        ledger.record_leg_scoreline(
            match_id="sweep1",
            player_a="Weak",
            player_b="Strong",
            winner="Strong",
            score_a=0,
            score_b=3,
        )
        # Without Weak, remaining two legs under 3.00 → PASS
        cands = [
            make_match("Weak", "Opp", "Weak", 1.90, mid="a"),
            make_match("A2", "B2", "A2", 1.50, mid="b"),
            make_match("A3", "B3", "A3", 1.50, mid="c"),
        ]
        result = evaluate_window(cands, tmp_settings, ledger=ledger, h2h_client=None)
        # Weak rejected → 1.5*1.5=2.25 < 3 → PASS
        assert result.status == "PASS"
        assert any(c.selection == "Weak" for c, _ in result.rejected)

    def test_3_1_does_not_flag_sweep(self, ledger: Ledger) -> None:
        ledger.record_leg_scoreline(
            match_id="m2",
            player_a="A",
            player_b="B",
            winner="A",
            score_a=3,
            score_b=1,
        )
        assert not ledger.was_swept_0_3("B")
        assert ledger.get_player_flags("B") == []
