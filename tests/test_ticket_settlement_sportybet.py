"""SportyBet Bet History primary settlement + PongData fallback fixes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest

from tt_elite_bot.bet_history import (
    HistoryTicket,
    HistoryTicketLeg,
    explain_prematch_list_row,
    extract_sportybet_ticket_id_from_modal,
    find_open_tickets_for_list_row,
    is_placeholder_ticket_id,
    match_history_ticket,
    parse_bet_history_list_rows,
    parse_bet_history_tickets,
    should_fetch_next_list_page,
    ticket_display_label,
)
from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HClient, PongdataScoreline
from tt_elite_bot.ledger import Ledger, _pick_scoreline_for_leg
from tt_elite_bot.strategy import BET_TYPE_ACCA, BET_TYPE_SINGLE
from tt_elite_bot.web.service import DashboardService


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "bet_history"
TORONTO = ZoneInfo("America/Toronto")


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _site_now(settings: Settings | None = None) -> datetime:
    from tt_elite_bot.clock import now as clock_now

    tz_name = (settings.site_timezone if settings else None) or "America/Toronto"
    try:
        return clock_now().astimezone(ZoneInfo(tz_name))
    except Exception:
        return clock_now()


def _past(hours: float = 2.0, settings: Settings | None = None) -> str:
    """Absolute ISO kickoff — clock-only HH:MM is ambiguous near midnight."""
    return (_site_now(settings) - timedelta(hours=hours)).isoformat()


def _future(hours: float = 3.0, settings: Settings | None = None) -> str:
    """Absolute ISO kickoff — clock-only HH:MM is ambiguous near midnight."""
    return (_site_now(settings) + timedelta(hours=hours)).isoformat()


def _placed_iso(hint: str = "15/12/2026 12:05") -> str:
    """ISO placed_at aligned with fixture datetime in America/Toronto."""
    dt = datetime.strptime(hint, "%d/%m/%Y %H:%M").replace(tzinfo=TORONTO)
    return dt.isoformat()


def test_parse_settled_single_won_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_single_won.html"))
    assert len(tickets) == 1
    t = tickets[0]
    assert t.booking_code == ""
    assert t.ticket_id == "710001"
    assert t.status == "won"
    assert t.stake_ngn == 1000.0
    assert t.total_odds == 1.70
    assert t.legs
    assert t.legs[0].game_id == "88001"
    assert t.legs[0].pick_side == "home"
    assert t.legs[0].selection.startswith("Baron")
    assert t.legs[0].result == "won"
    assert t.legs[0].score == "3-2"


def test_parse_settled_single_lost_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_single_lost.html"))
    assert tickets[0].ticket_id == "710105"
    assert tickets[0].booking_code == ""
    assert tickets[0].status == "lost"
    assert tickets[0].legs[0].game_id == "77055"
    assert tickets[0].legs[0].result == "lost"


def test_parse_acca_one_leg_lost_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))
    assert len(tickets) == 1
    t = tickets[0]
    assert t.booking_code == ""
    assert t.ticket_id == "746218"
    assert t.status == "lost"
    assert t.stake_ngn == 6600.0
    assert t.total_odds == 2.56
    assert t.bet_type == "multiple"
    by_gid = {leg.game_id: leg for leg in t.legs}
    assert set(by_gid) == {"29239", "43033"}
    assert by_gid["29239"].pick_side == "away"
    assert by_gid["29239"].result == "won"
    assert by_gid["29239"].score == "0-3"
    assert by_gid["43033"].pick_side == "home"
    assert by_gid["43033"].result == "lost"
    assert t.fixture_pick_set() == frozenset(
        {("29239", "away"), ("43033", "home")}
    )


def test_parse_void_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_void.html"))
    assert tickets[0].ticket_id == "700200"
    assert tickets[0].booking_code == ""
    assert tickets[0].status == "void"


def test_parse_list_page_fixture() -> None:
    rows = parse_bet_history_list_rows(_load("settled_list_page.html"))
    assert len(rows) >= 4
    lost = next(r for r in rows if r.status == "lost")
    assert lost.bet_type == "multiple"
    assert lost.stake_ngn == 6600.0
    assert lost.placed_hint.startswith("15/12/2026 12:05")
    assert len(lost.fixtures) == 2
    running = next(r for r in rows if r.status == "open")
    assert running.payout_ngn is None


def test_list_prematch_by_names_stake_type_time(
    tmp_settings: Settings,
) -> None:
    rows = parse_bet_history_list_rows(_load("settled_list_page.html"))
    open_ticket = {
        "ticket_id": "local-tpx",
        "booking_code": "TPX2YX",
        "stake_ngn": 6600.0,
        "bet_type": BET_TYPE_ACCA,
        "placed_at": _placed_iso("15/12/2026 12:05"),
        "legs": [
            {
                "game_id": "29239",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "selection": "Schaniel, Tomasz",
                "side_index": 1,
            },
            {
                "game_id": "43033",
                "player_a": "Strejc, Martin",
                "player_b": "Orzechowski, Piotr",
                "selection": "Strejc, Martin",
                "side_index": 0,
            },
        ],
    }
    hits = find_open_tickets_for_list_row(
        next(r for r in rows if r.status == "lost"),
        [open_ticket],
        settings=tmp_settings,
    )
    assert len(hits) == 1
    # Unrelated running row must not match.
    running = next(r for r in rows if r.status == "open")
    assert find_open_tickets_for_list_row(
        running, [open_ticket], settings=tmp_settings
    ) == []


def test_pagination_stops_when_rows_older_than_open(
    tmp_settings: Settings,
) -> None:
    old_rows = parse_bet_history_list_rows(_load("settled_list_page_old.html"))
    oldest_open = datetime(2026, 12, 15, 12, 0, tzinfo=TORONTO)
    assert should_fetch_next_list_page(
        page_number=1,
        rows=old_rows,
        oldest_open=oldest_open,
        settings=tmp_settings,
    ) is False
    recent_rows = parse_bet_history_list_rows(_load("settled_list_page.html"))
    assert should_fetch_next_list_page(
        page_number=1,
        rows=recent_rows,
        oldest_open=oldest_open,
        settings=tmp_settings,
    ) is True
    assert should_fetch_next_list_page(
        page_number=3,
        rows=recent_rows,
        oldest_open=oldest_open,
        settings=tmp_settings,
    ) is False


def test_match_by_fixture_id_set(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    history = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))
    ledger.record_open_ticket(
        "t-tpx",
        booking_code="TPX2YX",
        total_odds=2.56,
        stake_ngn=6600,
        legs=[
            {
                "match_id": "id:29239|a",
                "game_id": "29239",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "selection": "Schaniel, Tomasz",
                "side_index": 1,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "match_id": "id:43033|a",
                "game_id": "43033",
                "player_a": "Strejc, Martin",
                "player_b": "Orzechowski, Piotr",
                "selection": "Strejc, Martin",
                "side_index": 0,
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    with ledger._conn() as conn:
        conn.execute(
            "UPDATE tickets SET placed_at = ? WHERE ticket_id = ?",
            (_placed_iso("15/12/2026 12:05"), "t-tpx"),
        )
    open_ticket = ledger.list_tickets()[0]
    matched = match_history_ticket(
        open_ticket, history, settings=tmp_settings
    )
    assert matched is not None
    assert matched.ticket_id == "746218"
    result = ledger.settle_tickets_from_sportybet(
        history, settings=tmp_settings
    )
    assert result["tickets"] == 1
    ticket = ledger.list_tickets()[0]
    assert ticket["status"] == "settled"
    assert ticket["result"] == "loss"
    assert ticket["sportybet_ticket_id"] == "746218"


def test_ambiguous_fixture_match_skipped(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    """Two identical History details → no unique match; leave open."""
    detail = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))[0]
    twin = HistoryTicket(
        ticket_id="746219",
        status=detail.status,
        stake_ngn=detail.stake_ngn,
        total_odds=detail.total_odds,
        placed_hint=detail.placed_hint,
        bet_type=detail.bet_type,
        legs=list(detail.legs),
    )
    history = [detail, twin]
    ledger.record_open_ticket(
        "t-ambig",
        booking_code="TPX2YX",
        total_odds=2.56,
        stake_ngn=6600,
        legs=[
            {
                "game_id": "29239",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "selection": "Schaniel, Tomasz",
                "side_index": 1,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "game_id": "43033",
                "player_a": "Strejc, Martin",
                "player_b": "Orzechowski, Piotr",
                "selection": "Strejc, Martin",
                "side_index": 0,
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    with ledger._conn() as conn:
        conn.execute(
            "UPDATE tickets SET placed_at = ? WHERE ticket_id = ?",
            (_placed_iso("15/12/2026 12:05"), "t-ambig"),
        )
    open_ticket = ledger.list_tickets()[0]
    assert match_history_ticket(open_ticket, history, settings=tmp_settings) is None
    result = ledger.settle_tickets_from_sportybet(
        history, settings=tmp_settings
    )
    assert result["tickets"] == 0
    assert ledger.list_tickets()[0]["status"] == "open"
    assert not ledger.list_tickets()[0].get("sportybet_ticket_id")


def test_sportybet_ticket_id_persisted_on_settle(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    history = parse_bet_history_tickets(_load("settled_mixed_booking_codes.html"))
    ledger.record_open_ticket(
        "t-t8050n",
        booking_code="T8050N",
        total_odds=2.62,
        stake_ngn=1200,
        legs=[
            {
                "match_id": "id:10001|a",
                "game_id": "10001",
                "player_a": "Schaniel, Tomasz",
                "player_b": "Glanowski, Jakub",
                "selection": "Schaniel, Tomasz",
                "side_index": 0,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "match_id": "id:10002|a",
                "game_id": "10002",
                "player_a": "Baron, Kamil",
                "player_b": "Pelka, Mateusz",
                "selection": "Baron, Kamil",
                "side_index": 0,
                "odds": 1.70,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    with ledger._conn() as conn:
        conn.execute(
            "UPDATE tickets SET placed_at = ? WHERE ticket_id = ?",
            (_placed_iso("15/12/2026 12:00"), "t-t8050n"),
        )
    # Unmatched open ticket stays open.
    ledger.record_open_ticket(
        "t-still-open",
        booking_code="MISSING",
        total_odds=1.7,
        stake_ngn=100,
        legs=[
            {
                "match_id": "id:9|a",
                "game_id": "9",
                "player_a": "X",
                "player_b": "Y",
                "selection": "X",
                "side_index": 0,
                "odds": 1.7,
                "start_time": _future(2, tmp_settings),
            }
        ],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
    )
    result = ledger.settle_tickets_from_sportybet(
        history, settings=tmp_settings
    )
    assert result["tickets"] == 1
    by_id = {t["ticket_id"]: t for t in ledger.list_tickets()}
    assert by_id["t-t8050n"]["status"] == "settled"
    assert by_id["t-t8050n"]["result"] == "win"
    assert by_id["t-t8050n"]["sportybet_ticket_id"] == "746100"
    assert by_id["t-still-open"]["status"] == "open"


def test_record_open_ticket_accepts_sportybet_ticket_id(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    ledger.record_open_ticket(
        "t-placed",
        booking_code="TPX2YX",
        total_odds=2.56,
        stake_ngn=6600,
        legs=[{"game_id": "29239", "selection": "A", "odds": 1.5}],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
        sportybet_ticket_id="746218",
    )
    ticket = ledger.list_tickets()[0]
    assert ticket["sportybet_ticket_id"] == "746218"
    assert ledger.set_sportybet_ticket_id("t-placed", "999999")
    assert ledger.list_tickets()[0]["sportybet_ticket_id"] == "999999"


def test_known_sportybet_ticket_id_matches_directly(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    history = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))
    ledger.record_open_ticket(
        "t-known",
        booking_code="TPX2YX",
        total_odds=2.56,
        stake_ngn=6600,
        legs=[
            {
                "game_id": "29239",
                "side_index": 1,
                "selection": "Schaniel, Tomasz",
                "player_a": "G",
                "player_b": "S",
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "game_id": "43033",
                "side_index": 0,
                "selection": "Strejc, Martin",
                "player_a": "S",
                "player_b": "O",
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
        sportybet_ticket_id="746218",
    )
    result = ledger.settle_tickets_from_sportybet(
        history, settings=tmp_settings
    )
    assert result["tickets"] == 1
    assert ledger.list_tickets()[0]["result"] == "loss"


def test_sportybet_acca_one_lost_settles_loss(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    history = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))
    ledger.record_open_ticket(
        "t-tpx",
        booking_code="TPX2YX",
        total_odds=2.56,
        stake_ngn=6600,
        legs=[
            {
                "game_id": "29239",
                "selection": "Schaniel, Tomasz",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "side_index": 1,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "game_id": "43033",
                "selection": "Strejc, Martin",
                "player_a": "Strejc, Martin",
                "player_b": "Orzechowski, Piotr",
                "side_index": 0,
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    result = ledger.settle_tickets_from_sportybet(
        history, settings=tmp_settings
    )
    assert result["tickets"] == 1
    ticket = ledger.list_tickets()[0]
    assert ticket["status"] == "settled"
    assert ticket["result"] == "loss"
    assert ticket["sportybet_ticket_id"] == "746218"


def test_open_ticket_player_fetched_without_upcoming(
    tmp_settings: Settings, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open-ticket player with no upcoming candidate still gets a PongData fetch."""
    ledger.record_open_ticket(
        "t-orphan",
        booking_code="ORPH01",
        total_odds=1.7,
        stake_ngn=500,
        legs=[
            {
                "match_id": "id:55|a",
                "game_id": "55",
                "player_a": "Orphan, Player",
                "player_b": "Opp, X",
                "selection": "Orphan, Player",
                "odds": 1.70,
                "start_time": _past(2, tmp_settings),
            }
        ],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
    )
    names = ledger.open_ticket_player_names()
    assert any("Orphan" in n for n in names)

    h2h = H2HClient(
        primary_base=tmp_settings.h2h_primary_base,
        secondary_base=tmp_settings.h2h_secondary_base,
        tertiary_base=tmp_settings.h2h_tertiary_base,
        pongdata_base=tmp_settings.h2h_pongdata_base,
        lookback=tmp_settings.h2h_lookback,
    )
    fetched: list[str] = []

    def _fake_boards():
        return []

    def _fake_resolve(sporty, fixtures):
        return "pid-orphan" if "Orphan" in sporty else None

    def _fake_fetch(pid, sporty):
        fetched.append(sporty)
        return [
            PongdataScoreline(
                player=sporty,
                opponent="Opp, X",
                score_player=3,
                score_opponent=1,
                match_date=datetime.now().date(),
                player_id=pid,
                match_order=0,
            )
        ]

    monkeypatch.setattr(h2h, "_pongdata_boards", _fake_boards)
    monkeypatch.setattr(h2h, "_resolve_pongdata_slug", _fake_resolve)
    monkeypatch.setattr(h2h, "_fetch_pongdata_player_matches", _fake_fetch)

    n = h2h.apply_pongdata_session_sweeps(ledger, candidates=[])
    assert n >= 1
    assert any("Orphan" in f for f in fetched)


def test_acca_one_lost_leg_settles_loss_pongdata_fallback(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    kick = _past(3, tmp_settings)
    ledger.record_open_ticket(
        "t-early-loss",
        booking_code="EARLY1",
        total_odds=3.0,
        stake_ngn=1000,
        legs=[
            {
                "match_id": "id:1|a",
                "player_a": "Alice",
                "player_b": "Bob",
                "selection": "Alice",
                "odds": 1.70,
                "start_time": kick,
            },
            {
                "match_id": "id:2|a",
                "player_a": "Cara",
                "player_b": "Dan",
                "selection": "Cara",
                "odds": 1.80,
                "start_time": _future(2, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    ledger.record_leg_scoreline(
        match_id="pongdata:alice-bob-0",
        player_a="Alice",
        player_b="Bob",
        winner="Bob",
        score_a=1,
        score_b=3,
        match_order=0,
    )
    result = ledger.settle_outcomes_from_scorelines(settings=tmp_settings)
    assert result["tickets"] == 1
    ticket = {t["ticket_id"]: t for t in ledger.list_tickets()}["t-early-loss"]
    assert ticket["status"] == "settled"
    assert ticket["result"] == "loss"


def test_stale_rematch_not_chosen(tmp_settings: Settings, ledger: Ledger) -> None:
    future = _future(2, tmp_settings)
    with ledger._conn() as conn:
        conn.execute(
            """
            INSERT INTO leg_scorelines(
                match_id, player_a, player_b, winner, score_a, score_b,
                session_date, settled_at, first_seen_at, match_order
            ) VALUES (?, ?, ?, ?, ?, ?, date('now'), ?, ?, ?)
            """,
            (
                "pongdata:pair-morning",
                "Eve",
                "Frank",
                "Eve",
                3,
                2,
                (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),
                (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),
                0,
            ),
        )
    ledger.record_open_ticket(
        "t-eve",
        booking_code="EVE001",
        total_odds=1.7,
        stake_ngn=500,
        legs=[
            {
                "match_id": "id:10|a",
                "player_a": "Eve",
                "player_b": "Frank",
                "selection": "Eve",
                "odds": 1.70,
                "start_time": future,
            }
        ],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
    )
    result = ledger.settle_outcomes_from_scorelines(settings=tmp_settings)
    assert result["tickets"] == 0
    assert ledger.list_tickets()[0]["status"] == "open"


def test_rescrape_does_not_change_first_seen_at(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    ledger.record_leg_scoreline(
        match_id="pongdata:stable-1",
        player_a="A",
        player_b="B",
        winner="A",
        score_a=3,
        score_b=0,
        match_order=1,
    )
    with ledger._conn() as conn:
        row = conn.execute(
            "SELECT first_seen_at, settled_at FROM leg_scorelines WHERE match_id=?",
            ("pongdata:stable-1",),
        ).fetchone()
        first = row["first_seen_at"]
    import time

    time.sleep(0.01)
    ledger.record_leg_scoreline(
        match_id="pongdata:stable-1",
        player_a="A",
        player_b="B",
        winner="A",
        score_a=3,
        score_b=1,
        match_order=1,
    )
    with ledger._conn() as conn:
        row = conn.execute(
            "SELECT first_seen_at, settled_at, score_b FROM leg_scorelines "
            "WHERE match_id=?",
            ("pongdata:stable-1",),
        ).fetchone()
        assert row["first_seen_at"] == first
        assert row["score_b"] == 1


def test_missing_result_retries(tmp_settings: Settings, ledger: Ledger) -> None:
    ledger.record_open_ticket(
        "t-wait",
        booking_code="WAIT01",
        total_odds=1.7,
        stake_ngn=100,
        legs=[
            {
                "match_id": "id:77|a",
                "player_a": "Wait",
                "player_b": "Later",
                "selection": "Wait",
                "odds": 1.70,
                "start_time": _past(1, tmp_settings),
            }
        ],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
    )
    r1 = ledger.settle_outcomes_from_scorelines(settings=tmp_settings)
    assert r1["tickets"] == 0
    assert ledger.list_tickets()[0]["status"] == "open"
    ledger.record_leg_scoreline(
        match_id="pongdata:wait-later",
        player_a="Wait",
        player_b="Later",
        winner="Wait",
        score_a=3,
        score_b=2,
        match_order=0,
    )
    r2 = ledger.settle_outcomes_from_scorelines(settings=tmp_settings)
    assert r2["tickets"] == 1
    assert ledger.list_tickets()[0]["result"] == "win"


def test_migration_resets_only_pre_kickoff_outcomes(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    session = "2026-12-15"
    future_kick = "23:50"
    past_kick = "08:00"
    with ledger._conn() as conn:
        conn.execute(
            """
            INSERT INTO scan_legs(
                scan_id, created_at, session_date, match_id, player_a, player_b,
                selection, start_time, scan_odds, status, outcome, final_score,
                settled_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, 1.7, 'clean', 'WON', '3-2', ?)
            """,
            (
                f"{session}T10:00:00+00:00",
                session,
                "id:baron",
                "Baron",
                "Pelka",
                "Baron",
                future_kick,
                f"{session}T10:00:00+00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO scan_legs(
                scan_id, created_at, session_date, match_id, player_a, player_b,
                selection, start_time, scan_odds, status, outcome, final_score,
                settled_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, 1.6, 'clean', 'LOST', '1-3', ?)
            """,
            (
                f"{session}T07:00:00+00:00",
                session,
                "id:ok",
                "Ok",
                "Player",
                "Ok",
                past_kick,
                f"{session}T14:00:00+00:00",
            ),
        )
    n = ledger.reset_pre_kickoff_scan_leg_outcomes(
        session_date=session, settings=tmp_settings, force=True
    )
    assert n >= 1
    rows = {
        r["match_id"]: r
        for r in ledger.list_scan_legs(session_date=session)
    }
    assert rows["id:baron"]["outcome"] in (None, "")
    assert rows["id:ok"]["outcome"] == "LOST"


def test_pick_first_by_order_not_closeness_to_floor() -> None:
    floor = datetime(2026, 12, 15, 17, 0, tzinfo=timezone.utc)
    early = {
        "winner": "A",
        "score_a": 3,
        "score_b": 1,
        "first_seen_at": "2026-12-15T17:05:00+00:00",
        "match_order": 0,
        "settled_at": "2026-12-15T20:00:00+00:00",
    }
    later = {
        "winner": "B",
        "score_a": 3,
        "score_b": 2,
        "first_seen_at": "2026-12-15T18:00:00+00:00",
        "match_order": 1,
        "settled_at": "2026-12-15T18:01:00+00:00",
    }
    picked = _pick_scoreline_for_leg([later, early], not_before=floor)
    assert picked is not None
    assert int(picked["match_order"]) == 0
    assert picked["winner"] == "A"


class _SettleDriver:
    def __init__(self, settings, *, history_html: str, headed: bool = True):
        self.settings = settings
        self.headed = headed
        self.history_html = history_html
        self.balance = 10_000.0
        self.open_tickets_seen: Optional[list] = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def goto_tournament(self, url=None):
        return None

    def ensure_on_tt_elite_page(self, *, force: bool = False):
        return None

    def read_balance_and_bets(self, *, navigate: bool = True):
        from tt_elite_bot.sportybet_driver import BalanceSnapshot

        return BalanceSnapshot(available_ngn=self.balance, open_bets=0, raw_text="")

    def sync_loss_streak_from_history(self, *, limit: int = 20, navigate: bool = True):
        return 0

    def scrape_upcoming_matches(self):
        return []

    def read_open_bet_legs(self, *, candidates=None, navigate: bool = True):
        return []

    def read_bet_history_tickets(
        self,
        *,
        views=("Settled",),
        navigate=True,
        return_to_tournament=True,
        open_tickets=None,
    ):
        self.open_tickets_seen = list(open_tickets or [])
        return parse_bet_history_tickets(self.history_html)

    def fetch_url_text(self, url: str, *, timeout_ms: float = 12_000):
        return None

    def fetch_rendered_page(self, url: str, **kwargs: Any):
        return None


def test_pipeline_settles_from_sportybet_history(
    tmp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = _load("settled_mixed_booking_codes.html")

    def _factory(s, headed=True):
        return _SettleDriver(s, history_html=html, headed=headed)

    service = DashboardService(tmp_settings, driver_factory=_factory)
    service.ledger.record_open_ticket(
        "pipe-t8050n",
        booking_code="T8050N",
        total_odds=2.62,
        stake_ngn=1200,
        legs=[
            {
                "game_id": "10001",
                "selection": "Schaniel, Tomasz",
                "player_a": "Schaniel, Tomasz",
                "player_b": "Glanowski, Jakub",
                "side_index": 0,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "game_id": "10002",
                "selection": "Baron, Kamil",
                "player_a": "Baron, Kamil",
                "player_b": "Pelka, Mateusz",
                "side_index": 0,
                "odds": 1.70,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    monkeypatch.setattr(
        "tt_elite_bot.web.service.H2HClient.apply_pongdata_session_sweeps",
        lambda self, ledger, candidates, extra_players=None: 0,
    )
    out = service.settle_outcomes()
    assert out.ok
    ticket = {
        t["ticket_id"]: t for t in service.ledger.list_tickets()
    }["pipe-t8050n"]
    assert ticket["status"] == "settled"
    assert ticket["result"] == "win"
    assert ticket["sportybet_ticket_id"] == "746100"


def _tpx2yx_open_ticket_payload(tmp_settings: Settings) -> dict:
    return {
        "booking_code": "TPX2YX",
        "total_odds": 2.56,
        "stake_ngn": 6600.0,
        "legs": [
            {
                "match_id": "id:29239|a",
                "game_id": "29239",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "selection": "Schaniel, Tomasz",
                "side_index": 1,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "match_id": "id:43033|a",
                "game_id": "43033",
                "player_a": "Strejc, Martin",
                "player_b": "Flicek, Petr",
                "selection": "Strejc, Martin",
                "side_index": 0,
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        "mode": "live",
        "bet_type": BET_TYPE_ACCA,
    }


def test_list_parses_comma_less_sportybet_names() -> None:
    """Live list shows 'Schaniel Tomasz' without a comma — must still parse."""
    rows = parse_bet_history_list_rows(_load("settled_list_tpx2yx_won.html"))
    assert len(rows) == 4
    won = next(r for r in rows if float(r.stake_ngn or 0) == 6600.0)
    assert won.status == "won"
    assert won.bet_type == "multiple"
    assert {p for pair in won.fixtures for p in pair} >= {
        "Glanowski, Jakub",
        "Schaniel Tomasz",
        "Strejc, Martin",
        "Flicek Petr",
    }
    assert won.surname_set() == frozenset(
        {"glanowski", "schaniel", "strejc", "flicek"}
    )


def test_tpx2yx_list_prematch_and_detail_settle_won(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    """
    End-to-end: TPX2YX list-prematches the ₦6,600 Won row (mixed name formats),
    detail confirms Game IDs 29239/43033, settles win with sportybet_ticket_id=746218.
    """
    rows = parse_bet_history_list_rows(_load("settled_list_tpx2yx_won.html"))
    detail = parse_bet_history_tickets(_load("settled_detail_tpx2yx_won.html"))
    payload = _tpx2yx_open_ticket_payload(tmp_settings)
    ledger.record_open_ticket("t-tpx2yx", **payload)
    with ledger._conn() as conn:
        conn.execute(
            "UPDATE tickets SET placed_at = ? WHERE ticket_id = ?",
            (_placed_iso("15/12/2026 12:05"), "t-tpx2yx"),
        )
    open_ticket = next(
        t for t in ledger.list_tickets() if t["ticket_id"] == "t-tpx2yx"
    )

    won_row = next(r for r in rows if float(r.stake_ngn or 0) == 6600.0)
    diag = explain_prematch_list_row(
        won_row, open_ticket, settings=tmp_settings
    )
    assert diag["matched"] is True, diag["summary"]
    assert "MATCH" in diag["summary"]
    hits = find_open_tickets_for_list_row(
        won_row, [open_ticket], settings=tmp_settings
    )
    assert len(hits) == 1

    matched = match_history_ticket(
        open_ticket, detail, settings=tmp_settings
    )
    assert matched is not None
    assert matched.ticket_id == "746218"
    assert matched.status == "won"
    assert matched.payout_ngn == 17378.41

    result = ledger.settle_tickets_from_sportybet(
        detail, settings=tmp_settings
    )
    assert result["tickets"] == 1
    ticket = next(t for t in ledger.list_tickets() if t["ticket_id"] == "t-tpx2yx")
    assert ticket["status"] == "settled"
    assert ticket["result"] == "win"
    assert ticket["sportybet_ticket_id"] == "746218"


def test_pipeline_settles_tpx2yx_won_from_detail(
    tmp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/outcomes/settle path: TPX2YX → Won + sportybet_ticket_id=746218."""
    html = _load("settled_detail_tpx2yx_won.html")

    def _factory(s, headed=True):
        return _SettleDriver(s, history_html=html, headed=headed)

    service = DashboardService(tmp_settings, driver_factory=_factory)
    payload = _tpx2yx_open_ticket_payload(tmp_settings)
    service.ledger.record_open_ticket("pipe-tpx", **payload)
    with service.ledger._conn() as conn:
        conn.execute(
            "UPDATE tickets SET placed_at = ? WHERE ticket_id = ?",
            (_placed_iso("15/12/2026 12:05"), "pipe-tpx"),
        )
    monkeypatch.setattr(
        "tt_elite_bot.web.service.H2HClient.apply_pongdata_session_sweeps",
        lambda self, ledger, candidates, extra_players=None: 0,
    )
    out = service.settle_outcomes()
    assert out.ok
    ticket = {
        t["ticket_id"]: t for t in service.ledger.list_tickets()
    }["pipe-tpx"]
    assert ticket["status"] == "settled"
    assert ticket["result"] == "win"
    assert ticket["sportybet_ticket_id"] == "746218"
    # Always-on Bet History activity log (even when details_read > 0).
    activity = " ".join(
        str(a.get("message") or "") for a in service.ledger.list_activity(limit=30)
    )
    assert "SportyBet" in activity
    assert "746218" in activity or "settlement" in activity.lower()


def test_m_order_list_live_fixture_parses_separate_rows() -> None:
    """Real div.m-order-list cards → distinct rows with time/type/status/legs/stake."""
    rows = parse_bet_history_list_rows(_load("settled_m_order_list_live.html"))
    assert len(rows) == 5
    by_time = {r.placed_hint.strip(): r for r in rows}

    tpx = by_time["15/12/2026 12:05"]
    assert tpx.bet_type == "multiple"
    assert tpx.status == "won"
    assert tpx.stake_ngn == 6600.0
    assert tpx.payout_ngn == 17378.41
    assert len(tpx.fixtures) == 2
    assert tpx.surname_set() == frozenset(
        {"glanowski", "schaniel", "strejc", "flicek"}
    )

    strejc = by_time["15/12/2026 12:04"]
    assert strejc.bet_type == "single"
    assert strejc.status == "won"
    assert strejc.stake_ngn == 7000.0
    assert strejc.payout_ngn == 11620.0

    tkocz = by_time["15/12/2026 12:50"]
    assert tkocz.status == "won" and tkocz.stake_ngn == 7700.0

    krcil = by_time["15/12/2026 13:21"]
    assert krcil.status == "lost" and krcil.stake_ngn == 7400.0

    acca_lost = by_time["15/12/2026 13:22"]
    assert acca_lost.bet_type == "multiple"
    assert acca_lost.status == "lost"
    assert acca_lost.stake_ngn == 7000.0
    assert acca_lost.surname_set() == frozenset(
        {"krcil", "chmelicek", "tkocz", "pytlas"}
    )


def test_tpx2yx_matches_m_order_list_1205_card(
    tmp_settings: Settings,
) -> None:
    rows = parse_bet_history_list_rows(_load("settled_m_order_list_live.html"))
    open_ticket = {
        "ticket_id": "local-tpx",
        "booking_code": "TPX2YX",
        "stake_ngn": 6600.0,
        "bet_type": BET_TYPE_ACCA,
        "placed_at": _placed_iso("15/12/2026 12:05"),
        "legs": [
            {
                "game_id": "29239",
                "player_a": "Glanowski, Waldemar",
                "player_b": "Schaniel, Krzysztof",
                "selection": "Schaniel, Krzysztof",
                "side_index": 1,
            },
            {
                "game_id": "43033",
                "player_a": "Strejc, Filip",
                "player_b": "Flicek, Tomas",
                "selection": "Strejc, Filip",
                "side_index": 0,
            },
        ],
    }
    won = next(r for r in rows if r.placed_hint.startswith("15/12/2026 12:05"))
    diag = explain_prematch_list_row(won, open_ticket, settings=tmp_settings)
    assert diag["matched"] is True, diag["summary"]
    hits = find_open_tickets_for_list_row(
        won, [open_ticket], settings=tmp_settings
    )
    assert len(hits) == 1


def test_ticket_id_capture_rejects_fixture_game_ids() -> None:
    modal_ok = "Bet Successful\nTicket Details (ID: 746218)\nShare code TPX2YX"
    assert (
        extract_sportybet_ticket_id_from_modal(
            modal_ok, reject_ids=["29239", "43033"]
        )
        == "746218"
    )
    # Loose listing text must not be accepted (no Ticket Details / Ticket ID).
    listing = "Glanowski v Schaniel\nID: 25296\nID: 22856"
    assert extract_sportybet_ticket_id_from_modal(listing) is None
    # Even with Ticket ID wording, reject when equal to a leg game id.
    bad = "Ticket ID: 25296"
    assert (
        extract_sportybet_ticket_id_from_modal(
            bad, reject_ids=["25296", "29239"]
        )
        is None
    )


def test_clears_sportybet_ticket_id_equal_to_leg_game_id(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    ledger.record_open_ticket(
        "t-bad-id",
        booking_code="NWJ9YE",
        total_odds=1.7,
        stake_ngn=1000,
        legs=[
            {
                "game_id": "25296",
                "player_a": "A",
                "player_b": "B",
                "selection": "A",
                "side_index": 0,
                "odds": 1.7,
                "start_time": _past(1, tmp_settings),
            }
        ],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
        sportybet_ticket_id="25296",  # wrongly captured fixture id
    )
    # Re-open ledger on same DB path to re-run migration helper.
    ledger2 = Ledger(tmp_settings.sqlite_path)
    ticket = next(t for t in ledger2.list_tickets() if t["ticket_id"] == "t-bad-id")
    assert ticket.get("sportybet_ticket_id") in (None, "")


def test_placeholder_and_no_code_tickets_match_by_fixtures(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    """UUID placeholder / missing booking code still settle via Game IDs."""
    uuid = "e510e091-aaaa-bbbb-cccc-ddddeeeeffff"
    assert is_placeholder_ticket_id(uuid)
    assert "placeholder" in ticket_display_label(
        {"ticket_id": uuid, "booking_code": None}
    )

    history = parse_bet_history_tickets(_load("settled_detail_tpx2yx_won.html"))
    ledger.record_open_ticket(
        uuid,
        booking_code=None,
        total_odds=2.56,
        stake_ngn=6600,
        legs=[
            {
                "game_id": "29239",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "selection": "Schaniel, Tomasz",
                "side_index": 1,
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "game_id": "43033",
                "player_a": "Strejc, Martin",
                "player_b": "Flicek, Petr",
                "selection": "Strejc, Martin",
                "side_index": 0,
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    with ledger._conn() as conn:
        conn.execute(
            "UPDATE tickets SET placed_at = ? WHERE ticket_id = ?",
            (_placed_iso("15/12/2026 12:05"), uuid),
        )
    result = ledger.settle_tickets_from_sportybet(
        history, settings=tmp_settings
    )
    assert result["tickets"] == 1
    ticket = next(t for t in ledger.list_tickets() if t["ticket_id"] == uuid)
    assert ticket["status"] == "settled"
    assert ticket["result"] == "win"
    assert ticket["sportybet_ticket_id"] == "746218"
    assert ticket.get("booking_code") in (None, "")
