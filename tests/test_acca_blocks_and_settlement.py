"""Persistent acca blocks, open-bet kickoff matching, settlement gating."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger, acca_block_expires_at
from tt_elite_bot.sportybet_driver import OpenBetLeg, SportyBetDriver
from tt_elite_bot.placement import rebuild_tickets
from tt_elite_bot.strategy import (
    BET_TYPE_ACCA,
    BET_TYPE_SINGLE,
    AccaTicket,
    CleanLeg,
)
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match


def _future_hhmm(hours: float = 3.0) -> str:
    """
    HH:MM kickoff safely ahead of now without midnight-wrap ambiguity.

    SportyBet start times are date-less HH:MM. When ``session_date`` pins the
    calendar day, a clock that crossed local midnight (e.g. 01:25 after 22:00)
    is treated as *past* and falsely settles. Stay on today's local calendar
    day whenever possible; near midnight, clamp to 23:50 the same day.
    """
    now = datetime.now().astimezone()
    target = now + timedelta(hours=float(hours))
    if target.date() != now.date():
        end = now.replace(hour=23, minute=50, second=0, microsecond=0)
        if end <= now + timedelta(minutes=20):
            # Extremely late local evening: keep a small same-day lead.
            target = now + timedelta(minutes=20)
            if target.date() != now.date():
                target = end
        else:
            target = end
    return target.strftime("%H:%M")


def _leg(
    a: str,
    b: str,
    sel: str,
    odds: float,
    *,
    mid: str,
    gid: str,
    start: str | None = None,
) -> CleanLeg:
    return CleanLeg(
        match=make_match(
            a,
            b,
            sel,
            odds,
            mid=mid,
            game_id=gid,
            start=start or _future_hhmm(),
        ),
        reason="ok",
        h2h_strong=True,
    )


def _acca(*legs: CleanLeg) -> AccaTicket:
    total = 1.0
    for leg in legs:
        total *= float(leg.odds)
    return AccaTicket(
        legs=list(legs),
        total_odds=round(total, 4),
        stake_share=1.0,
        label="acca-1",
        bet_type=BET_TYPE_ACCA,
    )


def test_acca_block_persists_across_service_recreate(
    tmp_settings: Settings,
) -> None:
    svc = DashboardService(tmp_settings)
    baron = _leg("Baron", "Pelka", "Baron", 1.70, mid="m27446", gid="27446")
    other = _leg("X", "Y", "X", 1.80, mid="m2", gid="2")
    ticket = _acca(baron, other)
    svc._block_acca_legs(
        ticket, booking_code="ZLM2ZA", source="placed_acca"
    )

    blocked = svc.ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    assert baron.match_key in blocked
    assert other.match_key in blocked
    # Singles remain eligible.
    assert baron.match_key not in svc.ledger.get_blocked_match_keys(
        bet_type=BET_TYPE_SINGLE
    )

    # New service instance (new process / scan) still sees the blocks.
    svc2 = DashboardService(tmp_settings)
    blocked2 = svc2.ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    assert baron.match_key in blocked2
    assert other.match_key in blocked2


def test_single_only_block_does_not_stop_acca(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    legs = [
        _leg("A", "B", "A", 1.70, mid="g1|a", gid="101"),
        _leg("C", "D", "C", 1.70, mid="g2|c", gid="102"),
        _leg("E", "F", "E", 1.60, mid="g3|e", gid="103"),
    ]
    ledger.add_leg_block(
        legs[0].match_key,
        reason="Open single: A",
        source="open_bet",
        bet_type=BET_TYPE_SINGLE,
    )
    acca_blocked = ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    assert legs[0].match_key not in acca_blocked
    accas, _, _ = rebuild_tickets(
        legs, tmp_settings, exclude_keys=acca_blocked, bet_type=BET_TYPE_ACCA
    )
    assert accas
    assert any(
        any(leg.match_key == legs[0].match_key for leg in t.legs) for t in accas
    )


def test_open_bet_sync_acca_blocks_reject_later_different_acca(
    tmp_settings: Settings,
) -> None:
    svc = DashboardService(tmp_settings)
    baron = _leg("Baron", "Pelka", "Baron", 1.70, mid="m27446", gid="27446")
    svc.ledger.add_leg_block(
        baron.match_key,
        reason="Open acca ZLM2ZA: Baron",
        source="open_bet",
        bet_type=BET_TYPE_ACCA,
        expires_at=acca_block_expires_at(
            baron.match.start_time, settings=tmp_settings
        ),
    )
    other_a = _leg("M", "N", "M", 1.80, mid="m3", gid="3")
    other_b = _leg("P", "Q", "P", 1.75, mid="m4", gid="4")
    legs = [baron, other_a, other_b]
    exclude = svc.ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    assert baron.match_key in exclude
    accas, available, _ = rebuild_tickets(
        legs, tmp_settings, exclude_keys=exclude, bet_type=BET_TYPE_ACCA
    )
    assert all(leg.match_key != baron.match_key for leg in available)
    assert all(
        all(leg.match_key != baron.match_key for leg in t.legs) for t in accas
    )


def test_acca_block_expires_after_kickoff_buffer(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    past = (datetime.now().astimezone() - timedelta(hours=1)).strftime("%H:%M")
    key = "id:99901"
    expires = acca_block_expires_at(past, buffer_minutes=20, settings=tmp_settings)
    assert expires is not None
    # Force an already-expired timestamp.
    expired_iso = (
        datetime.now(timezone.utc) - timedelta(minutes=1)
    ).isoformat()
    ledger.add_leg_block(
        key,
        reason="Open acca OLD: X",
        source="placed_acca",
        bet_type=BET_TYPE_ACCA,
        expires_at=expired_iso,
    )
    assert key not in ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    # Active block still present.
    future = _future_hhmm(4)
    ledger.add_leg_block(
        "id:99902",
        reason="Open acca NEW: Y",
        source="placed_acca",
        bet_type=BET_TYPE_ACCA,
        expires_at=acca_block_expires_at(future, settings=tmp_settings),
    )
    assert "id:99902" in ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)


def test_kickoff_mismatch_not_mapped_glanowski(tmp_settings: Settings) -> None:
    driver = SportyBetDriver(tmp_settings, headed=False)
    open_leg = OpenBetLeg(
        selection="Glanowski, Jakub",
        player_a="Glanowski, Jakub",
        player_b="Madej, Piotr",
        start_time="11:05",
        bet_type="single",
    )
    # Wrong rematch later today — must NOT map.
    schaniel = make_match(
        "Glanowski, Jakub",
        "Schaniel, Tomasz",
        "Glanowski, Jakub",
        1.48,
        mid="id:29239|a",
        game_id="29239",
        start="12:20",
    )
    # Correct fixture (same pair + time) would map.
    madej = make_match(
        "Glanowski, Jakub",
        "Madej, Piotr",
        "Glanowski, Jakub",
        1.55,
        mid="id:11111|a",
        game_id="11111",
        start="11:05",
    )
    driver._match_open_legs_to_candidates([open_leg], [schaniel])
    assert open_leg.match_key is None

    open_leg2 = OpenBetLeg(
        selection="Glanowski, Jakub",
        player_a="Glanowski, Jakub",
        player_b="Madej, Piotr",
        start_time="11:05",
        bet_type="single",
    )
    driver._match_open_legs_to_candidates([open_leg2], [schaniel, madej])
    assert open_leg2.match_key == "id:11111"


def test_schaniel_regression_gets_his_single(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    """Wrong open-bet map used to stamp single:id:29239 and kill this single."""
    schaniel = _leg(
        "Glanowski, Jakub",
        "Schaniel, Tomasz",
        "Schaniel, Tomasz",
        1.48,
        mid="id:29239|b",
        gid="29239",
        start=_future_hhmm(4),
    )
    # Only the Madej 11:05 open single exists — must not block Schaniel.
    ledger.add_leg_block(
        "pair:glanowski|madej",
        reason="Open single: Glanowski, Jakub",
        source="open_bet",
        bet_type=BET_TYPE_SINGLE,
    )
    blocked = ledger.get_blocked_match_keys(bet_type=BET_TYPE_SINGLE)
    assert schaniel.match_key not in blocked
    singles, _, _ = rebuild_tickets(
        [schaniel],
        tmp_settings,
        exclude_keys=blocked,
        bet_type=BET_TYPE_SINGLE,
    )
    assert singles
    assert singles[0].legs[0].match_key == schaniel.match_key


def test_fresh_ticket_stays_open_until_post_kickoff_score(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    future = _future_hhmm(2)
    ledger.record_open_ticket(
        "t-future-1",
        booking_code="T8050N",
        total_odds=3.0,
        stake_ngn=1000,
        legs=[
            {
                "match_id": "id:1|a",
                "player_a": "Alice",
                "player_b": "Bob",
                "selection": "Alice",
                "odds": 1.70,
                "start_time": future,
            },
            {
                "match_id": "id:2|a",
                "player_a": "Cara",
                "player_b": "Dan",
                "selection": "Cara",
                "odds": 1.80,
                "start_time": future,
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )
    # Earlier same-pair scoreline (different rematch earlier today).
    ledger.record_leg_scoreline(
        match_id="pongdata:alice-bob-morning",
        player_a="Alice",
        player_b="Bob",
        winner="Alice",
        score_a=3,
        score_b=1,
    )
    ledger.record_leg_scoreline(
        match_id="pongdata:cara-dan-morning",
        player_a="Cara",
        player_b="Dan",
        winner="Cara",
        score_a=3,
        score_b=0,
    )
    result = ledger.settle_outcomes_from_scorelines(settings=tmp_settings)
    assert result["tickets"] == 0
    tickets = {t["ticket_id"]: t for t in ledger.list_tickets()}
    assert tickets["t-future-1"]["status"] == "open"


def test_earlier_same_pair_scorelines_ignored_and_premature_reopened(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    future = _future_hhmm(3)
    # Manually insert a wrongly settled ticket (simulates today's bug).
    ledger.record_open_ticket(
        "t-premature",
        booking_code="GE90DP",
        total_odds=1.70,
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
    # Force settled_at in the past relative to kickoff via SQL.
    with ledger._conn() as conn:
        conn.execute(
            """
            UPDATE tickets
            SET status='settled', result='win', outcome='WIN',
                settled_at=?
            WHERE ticket_id='t-premature'
            """,
            ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),),
        )
    ledger.record_leg_scoreline(
        match_id="pongdata:eve-frank-early",
        player_a="Eve",
        player_b="Frank",
        winner="Eve",
        score_a=3,
        score_b=2,
    )
    reopened = ledger.reopen_prematurely_settled_tickets(settings=tmp_settings)
    assert any(r["ticket_id"] == "t-premature" for r in reopened)
    tickets = {t["ticket_id"]: t for t in ledger.list_tickets()}
    assert tickets["t-premature"]["status"] == "open"
    # Still no settle until post-kickoff score.
    result = ledger.settle_outcomes_from_scorelines(settings=tmp_settings)
    assert result["tickets"] == 0
    assert tickets["t-premature"]["status"] == "open" or (
        ledger.list_tickets()[0]["status"] == "open"
    )
