"""Settlement matching across SportyBet vs PongData player-name formats."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tt_elite_bot.ledger import (
    Ledger,
    _canonical_player_key,
    _canonical_player_tokens,
    _dedupe_mirror_scorelines,
    _final_score_for_leg,
    _outcome_from_scoreline,
    _player_keys_equal,
)


class TestCanonicalPlayerKeys:
    def test_last_first_equals_first_last(self) -> None:
        assert _canonical_player_key("Krolak, Arkadiusz") == (
            "arkadiusz",
            "krolak",
        )
        assert _canonical_player_key("Arkadiusz Krolak") == (
            "arkadiusz",
            "krolak",
        )
        assert _player_keys_equal("Krolak, Arkadiusz", "Arkadiusz Krolak")

    def test_polish_diacritics_including_l_stroke(self) -> None:
        assert _canonical_player_key("Królak, Arkadiusz") == (
            "arkadiusz",
            "krolak",
        )
        assert _canonical_player_key("Michał") == ("michal",)
        assert _canonical_player_key("Mikołaj") == ("mikolaj",)
        assert _canonical_player_key("Łukaszewski, Paweł") == (
            "lukaszewski",
            "pawel",
        )
        assert _player_keys_equal("Łukaszewski, Paweł", "Pawel Lukaszewski")
        assert _canonical_player_tokens("Michał Nowak") == ("michal", "nowak")


class TestSettlementHelpers:
    def test_outcome_uses_canonical_winner(self) -> None:
        assert (
            _outcome_from_scoreline(
                selection="Krolak, Arkadiusz",
                winner="Arkadiusz Krolak",
            )
            == "WON"
        )
        assert (
            _outcome_from_scoreline(
                selection="Jedrzejak, Patryk",
                winner="Arkadiusz Krolak",
            )
            == "LOST"
        )

    def test_final_score_reorients_to_leg_players(self) -> None:
        score = {
            "player_a": "Jedrzejak, Patryk",
            "player_b": "Arkadiusz Krolak",
            "score_a": 2,
            "score_b": 3,
        }
        assert (
            _final_score_for_leg(
                leg_player_a="Krolak, Arkadiusz",
                leg_player_b="Jedrzejak, Patryk",
                score=score,
            )
            == "3-2"
        )

    def test_mirror_scorelines_dedupe(self) -> None:
        rows = [
            {
                "match_id": "pongdata:krolak:3-2",
                "player_a": "Krolak, Arkadiusz",
                "player_b": "Patryk Jedrzejak",
                "winner": "Krolak, Arkadiusz",
                "score_a": 3,
                "score_b": 2,
            },
            {
                "match_id": "pongdata:jedrzejak:2-3",
                "player_a": "Jedrzejak, Patryk",
                "player_b": "Arkadiusz Krolak",
                "winner": "Arkadiusz Krolak",
                "score_a": 2,
                "score_b": 3,
            },
        ]
        assert len(_dedupe_mirror_scorelines(rows)) == 1


class TestSettleOutcomesNameFormats:
    def test_last_first_scan_matches_first_last_scoreline(
        self, ledger: Ledger
    ) -> None:
        ledger.record_scan(
            status="PASS",
            reason="test",
            evaluated_legs=[
                {
                    "match_id": "id:26870|a",
                    "player_a": "Krolak, Arkadiusz",
                    "player_b": "Jedrzejak, Patryk",
                    "selection": "Krolak, Arkadiusz",
                    "scan_odds": 1.70,
                    "status": "clean",
                    "side_index": 0,
                },
                {
                    "match_id": "id:26870|b",
                    "player_a": "Krolak, Arkadiusz",
                    "player_b": "Jedrzejak, Patryk",
                    "selection": "Jedrzejak, Patryk",
                    "scan_odds": 2.10,
                    "status": "rejected",
                    "rejection_reason": "not selected",
                    "side_index": 1,
                },
            ],
            source="test",
        )
        ledger.record_leg_scoreline(
            match_id="pongdata:krolak-a-zwgmmbr61n:2026-12-13:patryk-jedrzejak:3-2",
            player_a="Krolak, Arkadiusz",
            player_b="Patryk Jedrzejak",
            winner="Krolak, Arkadiusz",
            score_a=3,
            score_b=2,
        )
        result = ledger.settle_outcomes_from_scorelines()
        assert result["scan_legs"] == 2
        legs = {r["selection"]: r for r in ledger.list_scan_legs()}
        assert legs["Krolak, Arkadiusz"]["outcome"] == "WON"
        assert legs["Krolak, Arkadiusz"]["final_score"] == "3-2"
        assert legs["Jedrzejak, Patryk"]["outcome"] == "LOST"
        assert legs["Jedrzejak, Patryk"]["final_score"] == "3-2"

    def test_polish_diacritics_and_swapped_winner_format(
        self, ledger: Ledger
    ) -> None:
        ledger.record_scan(
            status="PASS",
            reason="test",
            evaluated_legs=[
                {
                    "match_id": "id:diacritic|a",
                    "player_a": "Łukaszewski, Paweł",
                    "player_b": "Mikołaj, Michał",
                    "selection": "Łukaszewski, Paweł",
                    "scan_odds": 1.65,
                    "status": "clean",
                    "side_index": 0,
                }
            ],
            source="test",
        )
        ledger.record_leg_scoreline(
            match_id="pongdata:pawel-vs-michal:3-1",
            player_a="Pawel Lukaszewski",
            player_b="Michal Mikolaj",
            winner="Pawel Lukaszewski",
            score_a=3,
            score_b=1,
        )
        result = ledger.settle_outcomes_from_scorelines()
        assert result["scan_legs"] == 1
        leg = ledger.list_scan_legs()[0]
        assert leg["outcome"] == "WON"
        assert leg["final_score"] == "3-1"

    def test_mirror_pongdata_rows_settle_both_sides(
        self, ledger: Ledger
    ) -> None:
        ledger.record_scan(
            status="PASS",
            reason="test",
            evaluated_legs=[
                {
                    "match_id": "id:26870|a",
                    "player_a": "Krolak, Arkadiusz",
                    "player_b": "Jedrzejak, Patryk",
                    "selection": "Krolak, Arkadiusz",
                    "scan_odds": 1.70,
                    "status": "clean",
                    "side_index": 0,
                },
                {
                    "match_id": "id:26871|a",
                    "player_a": "Jedrzejak, Patryk",
                    "player_b": "Krolak, Arkadiusz",
                    "selection": "Jedrzejak, Patryk",
                    "scan_odds": 2.05,
                    "status": "clean",
                    "side_index": 0,
                },
            ],
            source="test",
        )
        ledger.record_leg_scoreline(
            match_id="pongdata:krolak-a-zwgmmbr61n:2026-12-13:patryk-jedrzejak:3-2",
            player_a="Krolak, Arkadiusz",
            player_b="Patryk Jedrzejak",
            winner="Krolak, Arkadiusz",
            score_a=3,
            score_b=2,
        )
        ledger.record_leg_scoreline(
            match_id="pongdata:jedrzejak-p-xxxx:2026-12-13:arkadiusz-krolak:2-3",
            player_a="Jedrzejak, Patryk",
            player_b="Arkadiusz Krolak",
            winner="Arkadiusz Krolak",
            score_a=2,
            score_b=3,
        )
        result = ledger.settle_outcomes_from_scorelines()
        assert result["scan_legs"] == 2
        by_sel = {r["selection"]: r for r in ledger.list_scan_legs()}
        assert by_sel["Krolak, Arkadiusz"]["outcome"] == "WON"
        assert by_sel["Krolak, Arkadiusz"]["final_score"] == "3-2"
        assert by_sel["Jedrzejak, Patryk"]["outcome"] == "LOST"
        # From Jedrzejak-as-player_a perspective the score flips.
        assert by_sel["Jedrzejak, Patryk"]["final_score"] == "2-3"

    def test_ticket_settlement_mixed_name_formats(self, ledger: Ledger) -> None:
        ledger.record_open_ticket(
            "ticket-mixed-names",
            booking_code="MIXED1",
            total_odds=3.06,
            stake_ngn=100.0,
            legs=[
                {
                    "match_id": "id:1|a",
                    "player_a": "Krolak, Arkadiusz",
                    "player_b": "Jedrzejak, Patryk",
                    "selection": "Krolak, Arkadiusz",
                    "odds": 1.70,
                },
                {
                    "match_id": "id:2|a",
                    "player_a": "Łukaszewski, Paweł",
                    "player_b": "Nowak, Adam",
                    "selection": "Łukaszewski, Paweł",
                    "odds": 1.80,
                },
            ],
            mode="paper",
        )
        ledger.record_leg_scoreline(
            match_id="pongdata:krolak:3-2",
            player_a="Krolak, Arkadiusz",
            player_b="Patryk Jedrzejak",
            winner="Arkadiusz Krolak",
            score_a=3,
            score_b=2,
        )
        ledger.record_leg_scoreline(
            match_id="pongdata:lukaszewski:0-3",
            player_a="Pawel Lukaszewski",
            player_b="Adam Nowak",
            winner="Adam Nowak",
            score_a=0,
            score_b=3,
        )
        result = ledger.settle_outcomes_from_scorelines()
        assert result["tickets"] == 1
        ticket = ledger.list_tickets()[0]
        assert ticket["status"] == "settled"
        assert ticket["result"] == "loss"

    def test_distinct_rematches_prefer_scoreline_after_scan(
        self, ledger: Ledger
    ) -> None:
        from datetime import date as date_cls

        session_date = date_cls.today().isoformat()
        early = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        mid = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        late = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

        with ledger._conn() as conn:
            conn.execute(
                """
                INSERT INTO scan_legs(
                    scan_id, created_at, session_date, match_id, game_id,
                    player_a, player_b, selection, side_index, start_time,
                    scan_odds, status, rejection_reason, h2h_summary,
                    h2h_win_rate, h2h_meetings, same_day_wins, same_day_losses,
                    same_day_net, same_day_status
                ) VALUES (NULL, ?, ?, 'id:rematch|a', NULL,
                          'Alpha, One', 'Beta, Two', 'Alpha, One', 0, NULL,
                          1.70, 'clean', NULL, NULL, NULL, NULL,
                          NULL, NULL, NULL, NULL)
                """,
                (mid, session_date),
            )
            conn.execute(
                """
                INSERT INTO leg_scorelines(
                    match_id, player_a, player_b, winner, score_a, score_b,
                    session_date, settled_at
                ) VALUES
                ('pong:early', 'One Alpha', 'Two Beta', 'Two Beta', 1, 3,
                 ?, ?),
                ('pong:late', 'One Alpha', 'Two Beta', 'One Alpha', 3, 0,
                 ?, ?)
                """,
                (session_date, early, session_date, late),
            )

        result = ledger.settle_outcomes_from_scorelines()
        assert result["scan_legs"] == 1
        leg = ledger.list_scan_legs()[0]
        assert leg["outcome"] == "WON"
        assert leg["final_score"] == "3-0"
