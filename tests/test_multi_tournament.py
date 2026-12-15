"""Multi-tournament config, tagging, backfill, and per-tournament ROI."""

from __future__ import annotations

from pathlib import Path

from tt_elite_bot.config import load_settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import (
    AccaTicket,
    CleanLeg,
    serialize_evaluated_legs,
    StrategyResult,
)
from tt_elite_bot.tournaments import (
    DEFAULT_TOURNAMENT_IDS,
    MIXED_TOURNAMENT_ID,
    TOURNAMENT_TT_CUP,
    TOURNAMENT_TT_ELITE,
    parse_tournament_ids,
    tag_from_tournament_ids,
    tournament_listing_url,
    tournament_name_for,
)
from tests.conftest import make_match


def test_tournament_display_names() -> None:
    assert tournament_name_for(TOURNAMENT_TT_ELITE) == "TT Elite Series"
    assert tournament_name_for(TOURNAMENT_TT_CUP) == "International TT Cup"
    assert tournament_name_for("sr:tournament:32129") == "International TT Cup"


def test_parse_tournament_ids_defaults_and_csv() -> None:
    assert parse_tournament_ids(None) == list(DEFAULT_TOURNAMENT_IDS)
    assert parse_tournament_ids("") == list(DEFAULT_TOURNAMENT_IDS)
    assert parse_tournament_ids("36377,32129") == ["36377", "32129"]
    assert parse_tournament_ids("sr:tournament:32129") == ["32129"]
    assert tournament_listing_url("32129").endswith("sr:tournament:32129/")


def test_settings_default_includes_both_tournaments(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("TOURNAMENT_IDS", raising=False)
    s = load_settings(
        sqlite_path=tmp_path / "t.db",
        user_data_dir=tmp_path / "p",
        artifacts_dir=tmp_path / "a",
        max_leg_odds=1.99,
    )
    assert s.tournament_ids == ["36377", "32129"]


def test_tag_from_tournament_ids_mixed() -> None:
    tid, name = tag_from_tournament_ids([TOURNAMENT_TT_ELITE, TOURNAMENT_TT_CUP])
    assert tid == MIXED_TOURNAMENT_ID
    assert name == "Mixed"
    tid2, name2 = tag_from_tournament_ids([TOURNAMENT_TT_CUP, TOURNAMENT_TT_CUP])
    assert tid2 == TOURNAMENT_TT_CUP
    assert name2 == "International TT Cup"


def test_scan_legs_and_tickets_tagged_and_backfilled(tmp_path: Path) -> None:
    db = tmp_path / "mt.db"
    ledger = Ledger(db)

    elite = make_match(
        "A", "B", "A", 1.70, mid="e1|a", tournament_id="36377"
    )
    cup = make_match(
        "C",
        "D",
        "C",
        1.80,
        mid="c1|a",
        tournament_id="32129",
        tournament_name="International TT Cup",
    )
    result = StrategyResult(
        status="QUALIFY",
        reason="ok",
        clean_legs=[CleanLeg(match=elite), CleanLeg(match=cup)],
        rejected=[],
        watch_list=[],
        tickets=[],
    )
    evaluated = serialize_evaluated_legs(result)
    assert {row["tournament_id"] for row in evaluated} == {"36377", "32129"}
    ledger.record_scan(
        status="QUALIFY",
        reason="ok",
        booking_codes=[],
        tickets=[],
        watch=[],
        clean_legs=[],
        rejected=[],
        evaluated_legs=evaluated,
    )
    legs = ledger.list_scan_legs()
    by_sel = {r["selection"]: r for r in legs}
    assert by_sel["A"]["tournament_id"] == "36377"
    assert by_sel["A"]["tournament_name"] == "TT Elite Series"
    assert by_sel["C"]["tournament_id"] == "32129"
    assert by_sel["C"]["tournament_name"] == "International TT Cup"

    mixed = AccaTicket(
        legs=[CleanLeg(match=elite), CleanLeg(match=cup)],
        total_odds=1.70 * 1.80,
        stake_share=1.0,
        label="mixed-acca",
        bet_type="acca",
    )
    mixed.ensure_tournament_tag()
    assert mixed.tournament_id == MIXED_TOURNAMENT_ID

    ledger.record_open_ticket(
        "t-mixed",
        booking_code="MIX123",
        total_odds=mixed.total_odds,
        stake_ngn=500,
        legs=[
            {
                "match_id": elite.match_id,
                "selection": "A",
                "odds": 1.70,
                "tournament_id": "36377",
            },
            {
                "match_id": cup.match_id,
                "selection": "C",
                "odds": 1.80,
                "tournament_id": "32129",
            },
        ],
        mode="dry_run",
        bet_type="acca",
        tournament_id=mixed.tournament_id,
        tournament_name=mixed.tournament_name,
    )
    ledger.record_open_ticket(
        "t-cup",
        booking_code="CUP123",
        total_odds=1.80,
        stake_ngn=500,
        legs=[
            {
                "match_id": cup.match_id,
                "selection": "C",
                "odds": 1.80,
                "tournament_id": "32129",
                "tournament_name": "International TT Cup",
            }
        ],
        mode="dry_run",
        bet_type="single",
    )
    tickets = {t["ticket_id"]: t for t in ledger.list_tickets()}
    assert tickets["t-mixed"]["tournament_id"] == "mixed"
    assert tickets["t-cup"]["tournament_id"] == "32129"
    assert tickets["t-cup"]["tournament_name"] == "International TT Cup"

    # Legacy-style insert without tournament columns → backfill on next open.
    import sqlite3

    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT INTO scan_legs(
                scan_id, created_at, session_date, match_id, player_a, player_b,
                selection, scan_odds, status
            ) VALUES (0, '2026-01-01T00:00:00+00:00', '2026-01-01', 'legacy|a',
                      'X', 'Y', 'X', 1.55, 'clean')
            """
        )
        conn.execute(
            "UPDATE scan_legs SET tournament_id=NULL, tournament_name=NULL "
            "WHERE selection='X'"
        )
        conn.commit()
    ledger2 = Ledger(db)
    legacy = [r for r in ledger2.list_scan_legs() if r["selection"] == "X"][0]
    assert legacy["tournament_id"] == "36377"
    assert legacy["tournament_name"] == "TT Elite Series"


def test_per_tournament_pnl_and_leg_stats(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "pnl.db")
    ledger.record_open_ticket(
        "win-elite",
        booking_code="E1",
        total_odds=2.0,
        stake_ngn=1000,
        legs=[{"selection": "A", "odds": 2.0, "tournament_id": "36377"}],
        mode="live",
        bet_type="single",
        tournament_id="36377",
        tournament_name="TT Elite Series",
    )
    ledger.settle_ticket("win-elite", "win")
    ledger.record_open_ticket(
        "loss-cup",
        booking_code="C1",
        total_odds=1.8,
        stake_ngn=1000,
        legs=[{"selection": "C", "odds": 1.8, "tournament_id": "32129"}],
        mode="live",
        bet_type="single",
        tournament_id="32129",
        tournament_name="International TT Cup",
    )
    ledger.settle_ticket("loss-cup", "loss")

    pnl = ledger.pnl_summary()
    assert "by_tournament" in pnl
    assert pnl["by_tournament"]["36377"]["wins"] == 1
    assert pnl["by_tournament"]["36377"]["pnl_ngn"] == 1000.0
    assert pnl["by_tournament"]["32129"]["losses"] == 1
    assert pnl["by_tournament"]["32129"]["pnl_ngn"] == -1000.0

    ledger.record_evaluated_legs(
        [
            {
                "match_id": "e|a",
                "selection": "A",
                "player_a": "A",
                "player_b": "B",
                "scan_odds": 1.7,
                "status": "clean",
                "tournament_id": "36377",
                "tournament_name": "TT Elite Series",
                "outcome": "WON",
            },
            {
                "match_id": "c|a",
                "selection": "C",
                "player_a": "C",
                "player_b": "D",
                "scan_odds": 1.8,
                "status": "clean",
                "tournament_id": "32129",
                "tournament_name": "International TT Cup",
                "outcome": "LOST",
            },
        ]
    )
    # Outcomes are set via settle_scan_leg_outcome for logged_leg_stats.
    legs = ledger.list_scan_legs()
    for row in legs:
        if row["selection"] == "A":
            ledger.settle_scan_leg_outcome(leg_id=row["id"], outcome="WON")
        elif row["selection"] == "C":
            ledger.settle_scan_leg_outcome(leg_id=row["id"], outcome="LOST")

    stats = ledger.logged_leg_stats()
    assert "by_tournament" in stats
    assert stats["by_tournament"]["36377"]["clean"]["wins"] == 1
    assert stats["by_tournament"]["32129"]["clean"]["losses"] == 1
