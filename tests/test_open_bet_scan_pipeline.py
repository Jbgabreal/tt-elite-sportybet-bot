"""Regression: open-bet sync in _run_scan_pipeline must not UnboundLocalError."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from tt_elite_bot.config import Settings
from tt_elite_bot.placement import rebuild_tickets
from tt_elite_bot.sportybet_driver import (
    BalanceSnapshot,
    BookResult,
    OpenBetLeg,
    PlaceResult,
)
from tt_elite_bot.strategy import BET_TYPE_ACCA, BET_TYPE_SINGLE, MatchCandidate
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match


SERVICE_PATH = (
    Path(__file__).resolve().parents[1] / "tt_elite_bot" / "web" / "service.py"
)


def _future(hours: float = 3.0) -> str:
    from tt_elite_bot.clock import hhmm_after, now as clock_now

    return hhmm_after(float(hours) * 60.0, when=clock_now(), prefer_same_day=True)


class _PipelineDriver:
    """Minimal driver that exercises the real open-bet sync path."""

    def __init__(
        self,
        settings: Settings,
        *,
        candidates: list[MatchCandidate],
        open_legs: list[OpenBetLeg],
        headed: bool = True,
    ) -> None:
        self.settings = settings
        self.headed = headed
        self.candidates = list(candidates)
        self.open_legs = list(open_legs)
        self.balance = 25_000.0

    def __enter__(self) -> "_PipelineDriver":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def goto_tournament(self, url: Optional[str] = None) -> None:
        return None

    def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
        return None

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        return BalanceSnapshot(
            available_ngn=self.balance,
            open_bets=len(self.open_legs),
            raw_text=f"NGN {self.balance}",
        )

    def sync_loss_streak_from_history(
        self, *, limit: int = 20, navigate: bool = True
    ) -> int:
        return 0

    def scrape_upcoming_matches(self) -> list[MatchCandidate]:
        return list(self.candidates)

    def read_open_bet_legs(self, *, candidates=None, navigate: bool = True):
        # Legs are pre-stamped with match_key in the test (exact-fixture sync).
        return list(self.open_legs)

    def fetch_url_text(self, url: str, *, timeout_ms: float = 12_000):
        return None

    def fetch_rendered_page(self, url: str, **kwargs: Any):
        return None

    def book_bet(self, legs, stake_ngn=0.0, **kwargs: Any) -> BookResult:
        return BookResult(
            booking_code="DRY001",
            total_odds=3.5,
            stake_ngn=stake_ngn,
            legs=[],
        )

    def generate_booking_code(self, legs, stake_ngn=0.0, **kwargs: Any) -> BookResult:
        return self.book_bet(legs, stake_ngn, **kwargs)

    def place_bet(self, *args: Any, **kwargs: Any) -> PlaceResult:
        return PlaceResult(placed=False, aborted=True, reason="not used")


def test_service_py_does_not_shadow_bet_type_imports() -> None:
    """Guard against function-local BET_TYPE_* imports (UnboundLocalError)."""
    source = SERVICE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.walk(node):
                if not isinstance(child, (ast.ImportFrom,)):
                    continue
                if (child.module or "") != "tt_elite_bot.strategy":
                    continue
                names = {a.name for a in child.names}
                if names & {"BET_TYPE_ACCA", "BET_TYPE_SINGLE"}:
                    offenders.append(
                        f"{type(node).__name__} {getattr(node, 'name', '?')} "
                        f"line {child.lineno}"
                    )
    assert offenders == [], (
        "BET_TYPE_ACCA/SINGLE must only be imported at module level in "
        f"service.py; found shadowed imports: {offenders}"
    )


def test_run_scan_pipeline_writes_acca_blocks_and_clears_stale_single(
    tmp_settings: Settings,
) -> None:
    start = _future(3)
    baron = make_match(
        "Baron",
        "Pelka",
        "Baron",
        1.70,
        mid="id:27446|a",
        game_id="27446",
        start=start,
    )
    other = make_match(
        "Alice",
        "Bob",
        "Alice",
        1.80,
        mid="id:100|a",
        game_id="100",
        start=start,
    )
    # Wrong soft-matched single from the pre-fix matcher (Glanowski→Schaniel).
    schaniel = make_match(
        "Glanowski, Jakub",
        "Schaniel, Tomasz",
        "Schaniel, Tomasz",
        1.48,
        mid="id:29239|b",
        game_id="29239",
        start=_future(4),
    )

    open_acca = OpenBetLeg(
        selection="Baron",
        player_a="Baron",
        player_b="Pelka",
        start_time=start,
        bet_type="acca",
        ticket_fingerprint="ZLM2ZA",
        match_key="id:27446",
    )
    open_acca2 = OpenBetLeg(
        selection="Alice",
        player_a="Alice",
        player_b="Bob",
        start_time=start,
        bet_type="acca",
        ticket_fingerprint="ZLM2ZA",
        match_key="id:100",
    )

    # Fix read_open_bet_legs to use the real static matcher correctly.
    def _factory(s, headed=True):
        return _PipelineDriver(
            s,
            candidates=[baron, other, schaniel],
            open_legs=[open_acca, open_acca2],
            headed=headed,
        )

    service = DashboardService(tmp_settings, driver_factory=_factory)
    # Plant the stale wrong open-single block (row 453 analogue).
    service.ledger.add_leg_block(
        "id:29239",
        reason="Open single: Glanowski",
        source="open_bet",
        bet_type=BET_TYPE_SINGLE,
    )
    assert "id:29239" in service.ledger.get_blocked_match_keys(
        bet_type=BET_TYPE_SINGLE
    )

    # Real pipeline path (not just helpers).
    out = service._run_scan_pipeline()
    assert out.status in {"PASS", "QUALIFY", "HALT"}  # must not crash

    activity = " ".join(
        str(a.get("message") or a.get("text") or a)
        for a in service.ledger.list_activity(limit=50)
    )
    assert "UnboundLocalError" not in activity
    assert "cannot access local variable 'BET_TYPE_ACCA'" not in activity
    assert "Open-bet leg read failed" not in activity

    acca_blocked = service.ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    assert "id:27446" in acca_blocked
    assert "id:100" in acca_blocked

    # Stale soft-matched single block must be gone after sync rewrite.
    single_blocked = service.ledger.get_blocked_match_keys(
        bet_type=BET_TYPE_SINGLE
    )
    assert "id:29239" not in single_blocked

    # Acca rebuild excludes the open-acca legs.
    from tt_elite_bot.strategy import CleanLeg

    legs = [
        CleanLeg(match=baron, reason="ok", h2h_strong=True),
        CleanLeg(match=other, reason="ok", h2h_strong=True),
        CleanLeg(match=schaniel, reason="ok", h2h_strong=True),
    ]
    tickets, available, _ = rebuild_tickets(
        legs,
        tmp_settings,
        exclude_keys=acca_blocked,
        bet_type=BET_TYPE_ACCA,
    )
    assert all(leg.match.game_id not in {"27446", "100"} for leg in available)


def test_pipeline_tickets_seed_blocks_t8050n_style_open_acca(
    tmp_settings: Settings,
) -> None:
    """
    Open acca T8050N (Schaniel + Baron) in tickets must block a new acca on
    those fixtures even when Bet History scrape returns nothing / wrong pairs.
    """
    start = _future(3)
    schaniel = make_match(
        "Glanowski, Jakub",
        "Schaniel, Tomasz",
        "Schaniel, Tomasz",
        1.54,
        mid="id:29239|b",
        game_id="29239",
        start=start,
    )
    baron = make_match(
        "Baron, Kamil",
        "Pelka, Mateusz",
        "Baron, Kamil",
        1.70,
        mid="id:27446|a",
        game_id="27446",
        start=start,
    )
    strejc = make_match(
        "Strejc, Martin",
        "Other, X",
        "Strejc, Martin",
        1.66,
        mid="id:30001|a",
        game_id="30001",
        start=start,
    )

    def _factory(s, headed=True):
        return _PipelineDriver(
            s,
            candidates=[schaniel, baron, strejc],
            # Simulate History miss / mis-parse for the pre-deploy ticket.
            open_legs=[],
            headed=headed,
        )

    service = DashboardService(tmp_settings, driver_factory=_factory)
    service.ledger.record_open_ticket(
        "t-t8050n",
        booking_code="T8050N",
        total_odds=round(1.54 * 1.70, 4),
        stake_ngn=1000,
        legs=[
            {
                "match_id": "id:29239|b",
                "game_id": "29239",
                "player_a": "Glanowski, Jakub",
                "player_b": "Schaniel, Tomasz",
                "selection": "Schaniel, Tomasz",
                "odds": 1.54,
                "start_time": start,
            },
            {
                "match_id": "id:27446|a",
                "game_id": "27446",
                "player_a": "Baron, Kamil",
                "player_b": "Pelka, Mateusz",
                "selection": "Baron, Kamil",
                "odds": 1.70,
                "start_time": start,
            },
        ],
        mode="live",
        bet_type=BET_TYPE_ACCA,
    )

    out = service._run_scan_pipeline()
    assert out.status in {"PASS", "QUALIFY", "HALT"}

    acca_blocked = service.ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
    assert "id:29239" in acca_blocked
    assert "id:27446" in acca_blocked

    from tt_elite_bot.strategy import CleanLeg

    legs = [
        CleanLeg(match=schaniel, reason="ok", h2h_strong=True),
        CleanLeg(match=strejc, reason="ok", h2h_strong=True),
        CleanLeg(match=baron, reason="ok", h2h_strong=True),
    ]
    # TPX2YX-style rebuild must not reuse Schaniel's fixture from T8050N.
    tickets, available, _ = rebuild_tickets(
        legs,
        tmp_settings,
        exclude_keys=acca_blocked,
        bet_type=BET_TYPE_ACCA,
    )
    assert all(leg.match.game_id != "29239" for leg in available)
    assert all(
        all(leg.match.game_id != "29239" for leg in t.legs) for t in tickets
    )


def test_pipeline_finished_glanowski_single_does_not_block_schaniel(
    tmp_settings: Settings,
) -> None:
    """
    Open single on Glanowski's finished 11:05 Madej match must not stamp
    single:id:29239 and kill Schaniel's single on the 12:20 rematch.
    """
    schaniel_start = _future(4)
    schaniel = make_match(
        "Glanowski, Jakub",
        "Schaniel, Tomasz",
        "Schaniel, Tomasz",
        1.48,
        mid="id:29239|b",
        game_id="29239",
        start=schaniel_start,
    )
    # History still shows the earlier Glanowski single (players + kickoff).
    open_glanowski = OpenBetLeg(
        selection="Glanowski, Jakub",
        player_a="Glanowski, Jakub",
        player_b="Madej, Piotr",
        start_time="11:05",
        bet_type="single",
        ticket_fingerprint="OLDGLA",
    )

    def _factory(s, headed=True):
        driver = _PipelineDriver(
            s,
            candidates=[schaniel],
            open_legs=[open_glanowski],
            headed=headed,
        )

        def _read(*, candidates=None, navigate: bool = True):
            legs = [OpenBetLeg(
                selection=open_glanowski.selection,
                player_a=open_glanowski.player_a,
                player_b=open_glanowski.player_b,
                start_time=open_glanowski.start_time,
                bet_type="single",
                ticket_fingerprint="OLDGLA",
            )]
            # Exercise the real matcher against upcoming fixtures.
            from tt_elite_bot.sportybet_driver import SportyBetDriver

            SportyBetDriver._match_open_legs_to_candidates(
                SportyBetDriver.__new__(SportyBetDriver),
                legs,
                list(candidates or []),
            )
            return legs

        driver.read_open_bet_legs = _read  # type: ignore[method-assign]
        return driver

    service = DashboardService(tmp_settings, driver_factory=_factory)
    # Stale wrong block from a prior soft-match (row 480 analogue).
    service.ledger.add_leg_block(
        "id:29239",
        reason="Open single: Glanowski",
        source="open_bet",
        bet_type=BET_TYPE_SINGLE,
    )

    out = service._run_scan_pipeline()
    assert out.status in {"PASS", "QUALIFY", "HALT"}

    single_blocked = service.ledger.get_blocked_match_keys(
        bet_type=BET_TYPE_SINGLE
    )
    assert "id:29239" not in single_blocked
    # Pair fallback for the real Madej fixture is fine; it must not be 29239.
    assert all(not k.endswith("29239") for k in single_blocked)

    from tt_elite_bot.strategy import CleanLeg

    singles, _, _ = rebuild_tickets(
        [CleanLeg(match=schaniel, reason="ok", h2h_strong=True)],
        tmp_settings,
        exclude_keys=single_blocked,
        bet_type=BET_TYPE_SINGLE,
    )
    assert singles
    assert singles[0].legs[0].match_key == "id:29239"


def test_parse_acca_card_does_not_invent_cross_pair_keys() -> None:
    """
    Card names from two real fixtures must not become Baron|Glanowski /
    Madej|Pelka pair keys (names that never play each other).
    """
    from tt_elite_bot.sportybet_driver import SportyBetDriver

    # Selection-first order across two legs — the old consecutive-pairer
    # would invent Baron|Glanowski and Madej|Pelka.
    card = (
        "Open\n"
        "T8050N\n"
        "11:05 Baron, Kamil 1.70\n"
        "12:20 Schaniel, Tomasz 1.54\n"
        "Baron, Kamil Pelka, Mateusz\n"
        "Glanowski, Jakub Schaniel, Tomasz\n"
    )
    # Flattened unique-name order that previously cross-paired:
    bad_order_card = (
        "Open Booking T8050N "
        "11:05 Baron, Kamil 12:20 Glanowski, Jakub "
        "Pelka, Mateusz Madej, Piotr "
        "Schaniel, Tomasz Strejc, Martin"
    )
    legs = SportyBetDriver._parse_open_bet_card_blocks(
        [card, bad_order_card]
    )
    assert legs
    assert all(leg.bet_type == "acca" for leg in legs)
    # No invented opponent pairs on multi-leg cards.
    assert all(not (leg.player_a and leg.player_b) for leg in legs)

    # After mapping against real fixtures, keys are fixture ids — never
    # Baron|Glanowski or Madej|Pelka.
    candidates = [
        make_match(
            "Baron, Kamil",
            "Pelka, Mateusz",
            "Baron, Kamil",
            1.70,
            mid="id:27446|a",
            game_id="27446",
            start="11:05",
        ),
        make_match(
            "Glanowski, Jakub",
            "Schaniel, Tomasz",
            "Schaniel, Tomasz",
            1.54,
            mid="id:29239|b",
            game_id="29239",
            start="12:20",
        ),
        make_match(
            "Madej, Piotr",
            "Strejc, Martin",
            "Strejc, Martin",
            1.66,
            mid="id:30001|a",
            game_id="30001",
            start="13:00",
        ),
    ]
    driver = SportyBetDriver.__new__(SportyBetDriver)
    SportyBetDriver._match_open_legs_to_candidates(driver, legs, candidates)
    stamped = [leg.match_key for leg in legs if leg.match_key]
    assert "id:27446" in stamped or "id:29239" in stamped
    joined = " ".join(stamped).lower()
    assert "baron" not in joined or "id:" in joined
    assert "pair:baron" not in joined
    assert "pair:glanowski|baron" not in joined
    assert "pair:madej|pelka" not in joined
    assert "pair:baron, kamil|glanowski" not in joined


def test_single_without_kickoff_does_not_soft_map_later_rematch(
    tmp_settings: Settings,
) -> None:
    from tt_elite_bot.sportybet_driver import SportyBetDriver

    open_leg = OpenBetLeg(
        selection="Glanowski, Jakub",
        # Opponent known, but no kickoff on the scraped card.
        player_a="Glanowski, Jakub",
        player_b="Madej, Piotr",
        start_time=None,
        bet_type="single",
    )
    later = make_match(
        "Glanowski, Jakub",
        "Schaniel, Tomasz",
        "Glanowski, Jakub",
        1.48,
        mid="id:29239|a",
        game_id="29239",
        start="12:20",
    )
    driver = SportyBetDriver(tmp_settings, headed=False)
    driver._match_open_legs_to_candidates([open_leg], [later])
    assert open_leg.match_key is None
