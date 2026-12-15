"""Session scoreline learning: 0-3 sweep flags, hot/cold opponents."""

from __future__ import annotations

import json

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
        # Without Weak, remaining two legs under min_acca 3.00 → singles only.
        cands = [
            make_match("Weak", "Opp", "Weak", 1.90, mid="a"),
            make_match("A2", "B2", "A2", 1.50, mid="b"),
            make_match("A3", "B3", "A3", 1.50, mid="c"),
        ]
        result = evaluate_window(cands, tmp_settings, ledger=ledger, h2h_client=None)
        # Weak rejected → 1.5*1.5=2.25 < 3 → QUALIFY via singles, no acca.
        assert result.status == "QUALIFY"
        assert any(c.selection == "Weak" for c, _ in result.rejected)
        assert all(t.is_single for t in result.tickets)
        assert len(result.tickets) == 2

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


class TestScanAuditPersistence:
    def test_pass_scan_writes_sqlite_and_jsonl(self, ledger: Ledger) -> None:
        rejected = [
            {
                "match": "Mucha, Grzegorz vs Pyrek, Dawid",
                "selection": "Mucha, Grzegorz",
                "odds": "1.72",
                "reason": "H2H fail-closed: Auto-PASS: unverifiable (pongdata: not found on /today)",
            },
            {
                "match": "A vs B",
                "selection": "A",
                "odds": "1.55",
                "reason": "outside sweet spot [1.45, 2.15]",
            },
        ]
        entry = ledger.record_scan(
            status="PASS",
            reason="Fewer than 2 clean legs qualify",
            booking_codes=[],
            tickets=[],
            watch=[],
            clean_legs=[],
            rejected=rejected,
            source="web",
        )
        assert entry["status"] == "PASS"
        assert entry["pass_reason"] == "Fewer than 2 clean legs qualify"
        assert entry["rejected"][0]["odds"] == "1.72"

        rows = ledger.list_scans(limit=5)
        assert rows
        assert rows[0]["status"] == "PASS"
        assert rows[0]["pass_reason"] == "Fewer than 2 clean legs qualify"
        assert rows[0]["rejected"][0]["reason"].startswith("H2H fail-closed")
        assert rows[0]["clean_legs"] == []
        assert rows[0]["source"] == "web"

        audit_path = ledger.scan_audit_path
        assert audit_path.exists()
        lines = audit_path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) >= 1
        payload = json.loads(lines[-1])
        assert payload["status"] == "PASS"
        assert payload["rejected"][0]["selection"] == "Mucha, Grzegorz"
        assert "1.72" in str(payload["rejected"][0]["odds"])
