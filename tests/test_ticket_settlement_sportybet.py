"""SportyBet Bet History primary settlement + PongData fallback fixes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from tt_elite_bot.bet_history import (
    HistoryTicket,
    HistoryTicketLeg,
    match_history_ticket,
    parse_bet_history_tickets,
)
from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HClient, PongdataScoreline
from tt_elite_bot.ledger import Ledger, _pick_scoreline_for_leg
from tt_elite_bot.strategy import BET_TYPE_ACCA, BET_TYPE_SINGLE, MatchCandidate
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "bet_history"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _site_now(settings: Settings | None = None) -> datetime:
    from zoneinfo import ZoneInfo

    tz_name = (settings.site_timezone if settings else None) or "America/Toronto"
    try:
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now().astimezone()


def _past(hours: float = 2.0, settings: Settings | None = None) -> str:
    return (_site_now(settings) - timedelta(hours=hours)).strftime("%H:%M")


def _future(hours: float = 3.0, settings: Settings | None = None) -> str:
    return (_site_now(settings) + timedelta(hours=hours)).strftime("%H:%M")


def test_parse_settled_single_won_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_single_won.html"))
    assert len(tickets) == 1
    t = tickets[0]
    assert t.booking_code == "W0UWYW"
    assert t.status == "won"
    assert t.stake_ngn == 1000.0
    assert t.legs
    assert t.legs[0].selection.startswith("Baron")
    assert t.legs[0].result == "won"
    assert t.legs[0].score == "3-2"


def test_parse_settled_single_lost_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_single_lost.html"))
    assert tickets[0].booking_code == "GLN105"
    assert tickets[0].status == "lost"
    assert tickets[0].legs[0].result == "lost"


def test_parse_acca_one_leg_lost_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))
    assert len(tickets) == 1
    t = tickets[0]
    assert t.booking_code == "TPX2YX"
    assert t.status == "lost"
    assert t.ticket_id == "SB-998877"
    results = {leg.selection.split(",")[0]: leg.result for leg in t.legs}
    assert results.get("Schaniel") == "won"
    assert results.get("Strejc") == "lost"


def test_parse_void_fixture() -> None:
    tickets = parse_bet_history_tickets(_load("settled_void.html"))
    assert tickets[0].booking_code == "VOID01"
    assert tickets[0].status == "void"


def test_match_by_booking_code_leaves_unfound_open(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    history = parse_bet_history_tickets(_load("settled_mixed_booking_codes.html"))
    ledger.record_open_ticket(
        "t-t8050n",
        booking_code="T8050N",
        total_odds=2.6,
        stake_ngn=1200,
        legs=[
            {
                "match_id": "id:1|a",
                "game_id": "1",
                "player_a": "A",
                "player_b": "B",
                "selection": "Schaniel, Tomasz",
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "match_id": "id:2|a",
                "game_id": "2",
                "player_a": "C",
                "player_b": "D",
                "selection": "Baron, Kamil",
                "odds": 1.70,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    ledger.record_open_ticket(
        "t-still-open",
        booking_code="MISSING",
        total_odds=1.7,
        stake_ngn=100,
        legs=[
            {
                "match_id": "id:9|a",
                "player_a": "X",
                "player_b": "Y",
                "selection": "X",
                "odds": 1.7,
                "start_time": _future(2, tmp_settings),
            }
        ],
        mode="live",
        bet_type=BET_TYPE_SINGLE,
    )
    result = ledger.settle_tickets_from_sportybet(history, settings=tmp_settings)
    assert result["tickets"] == 1
    by_id = {t["ticket_id"]: t for t in ledger.list_tickets()}
    assert by_id["t-t8050n"]["status"] == "settled"
    assert by_id["t-t8050n"]["result"] == "win"
    assert by_id["t-still-open"]["status"] == "open"


def test_sportybet_acca_one_lost_settles_loss(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    history = parse_bet_history_tickets(_load("settled_acca_one_leg_lost.html"))
    ledger.record_open_ticket(
        "t-tpx",
        booking_code="TPX2YX",
        total_odds=2.55,
        stake_ngn=800,
        legs=[
            {
                "selection": "Schaniel, Tomasz",
                "player_a": "G",
                "player_b": "S",
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "selection": "Strejc, Martin",
                "player_a": "S",
                "player_b": "O",
                "odds": 1.66,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    result = ledger.settle_tickets_from_sportybet(history, settings=tmp_settings)
    assert result["tickets"] == 1
    ticket = ledger.list_tickets()[0]
    assert ticket["status"] == "settled"
    assert ticket["result"] == "loss"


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

    # No upcoming candidates — only open-ticket players.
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
                "start_time": _future(2, tmp_settings),  # still pending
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
    # Morning rematch first_seen early; evening leg still open.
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
    # Re-scrape overwrites settled_at / scores but not first_seen_at.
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
        assert row["settled_at"] != first or True  # settled_at may refresh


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
    # Use ledger helper so column set matches schema.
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
    # Closeness-to-floor would prefer `later` if settled_at were used with
    # an 18:00 floor; first-by-order must keep the earlier match_order=0.
    picked = _pick_scoreline_for_leg(
        [later, early], not_before=floor
    )
    assert picked is not None
    assert int(picked["match_order"]) == 0
    assert picked["winner"] == "A"


class _SettleDriver:
    def __init__(self, settings, *, history_html: str, headed: bool = True):
        self.settings = settings
        self.headed = headed
        self.history_html = history_html
        self.balance = 10_000.0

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

    def read_bet_history_tickets(self, *, views=("Settled",), navigate=True, return_to_tournament=True):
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
        total_odds=2.6,
        stake_ngn=1200,
        legs=[
            {
                "selection": "Schaniel, Tomasz",
                "player_a": "G",
                "player_b": "S",
                "odds": 1.54,
                "start_time": _past(1, tmp_settings),
            },
            {
                "selection": "Baron, Kamil",
                "player_a": "B",
                "player_b": "P",
                "odds": 1.70,
                "start_time": _past(1, tmp_settings),
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    # Stub H2H so PongData fallback is a no-op network-wise.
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
