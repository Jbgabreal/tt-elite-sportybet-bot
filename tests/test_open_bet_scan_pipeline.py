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
    return (datetime.now().astimezone() + timedelta(hours=hours)).strftime("%H:%M")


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
