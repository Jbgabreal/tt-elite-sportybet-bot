"""Odds filters, H2H-aware leg scoring, and accumulator builder (accas only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Optional, Sequence

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import H2HClient, H2HReport
from tt_elite_bot.ledger import Ledger


@dataclass(frozen=True)
class MatchCandidate:
    match_id: str
    player_a: str
    player_b: str
    selection: str  # player name to back
    odds: float
    start_time: Optional[str] = None
    market: str = "match_winner"


@dataclass
class CleanLeg:
    match: MatchCandidate
    h2h: Optional[H2HReport] = None
    reason: str = "ok"
    session_penalty: float = 0.0

    @property
    def odds(self) -> float:
        return self.match.odds

    @property
    def match_id(self) -> str:
        return self.match.match_id

    @property
    def selection(self) -> str:
        return self.match.selection


@dataclass
class AccaTicket:
    legs: list[CleanLeg]
    total_odds: float
    stake_share: float  # fraction of the 10% risk budget, e.g. 0.5 for 5%/5%
    label: str = ""

    @property
    def match_ids(self) -> list[str]:
        return [leg.match_id for leg in self.legs]


@dataclass
class StrategyResult:
    status: str  # PASS | QUALIFY
    tickets: list[AccaTicket] = field(default_factory=list)
    clean_legs: list[CleanLeg] = field(default_factory=list)
    rejected: list[tuple[MatchCandidate, str]] = field(default_factory=list)
    reason: str = ""


def product_odds(odds: Sequence[float]) -> float:
    total = 1.0
    for o in odds:
        total *= o
    return round(total, 4)


def is_banned_short(odds: float, banned: float) -> bool:
    return odds <= banned


def in_sweet_spot(odds: float, min_odds: float, max_odds: float) -> bool:
    return min_odds <= odds <= max_odds


def filter_odds(
    candidates: Sequence[MatchCandidate], settings: Settings
) -> tuple[list[MatchCandidate], list[tuple[MatchCandidate, str]]]:
    kept: list[MatchCandidate] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    for c in candidates:
        if is_banned_short(c.odds, settings.banned_short_odds):
            rejected.append(
                (c, f"banned short-priced favorite trap odds={c.odds:.2f}")
            )
            continue
        if not in_sweet_spot(c.odds, settings.min_leg_odds, settings.max_leg_odds):
            rejected.append(
                (
                    c,
                    f"outside sweet spot [{settings.min_leg_odds}, {settings.max_leg_odds}] "
                    f"odds={c.odds:.2f}",
                )
            )
            continue
        kept.append(c)
    return kept, rejected


def apply_session_learning(
    candidates: Sequence[MatchCandidate],
    ledger: Ledger,
    *,
    reject_swept_selections: bool = True,
) -> tuple[list[MatchCandidate], list[tuple[MatchCandidate, str]]]:
    """Penalize / reject selections that were swept 0-3 earlier in the session."""
    kept: list[MatchCandidate] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    for c in candidates:
        if reject_swept_selections and ledger.was_swept_0_3(c.selection):
            rejected.append(
                (c, f"session learning: {c.selection} was swept 0-3 earlier today")
            )
            continue
        # Prefer not to fade a hot opponent blindly — if selection faces a hot
        # same-day opponent who swept someone, keep but strategy notes penalty.
        kept.append(c)
    return kept, rejected


def verify_legs_h2h(
    candidates: Sequence[MatchCandidate],
    h2h_client: Optional[H2HClient],
    ledger: Optional[Ledger] = None,
) -> tuple[list[CleanLeg], list[tuple[MatchCandidate, str]]]:
    """
    Attach H2H reports. Auto-PASS (keep) on 0/1-match or unverifiable H2H.
    Soft-reject only when verified H2H strongly contradicts selection AND
    session form is cold — kept permissive per requirements.
    """
    clean: list[CleanLeg] = []
    rejected: list[tuple[MatchCandidate, str]] = []

    for c in candidates:
        report: Optional[H2HReport] = None
        if h2h_client is not None:
            report = h2h_client.verify(c.player_a, c.player_b, selection=c.selection)

        penalty = 0.0
        if ledger is not None:
            penalty = ledger.session_penalty_weight(c.selection)

        # Auto-pass unverifiable / thin H2H — still a clean leg
        if report is None or report.auto_pass or not report.verified:
            clean.append(
                CleanLeg(
                    match=c,
                    h2h=report,
                    reason=(report.reason if report else "H2H skipped/auto-pass"),
                    session_penalty=penalty,
                )
            )
            continue

        # Verified H2H: if selection lost majority of recent H2H AND has cold flag,
        # reject; otherwise keep (prioritize same-day over stale all-time).
        sel = c.selection.lower()
        wins = sum(1 for m in report.matches if sel in m.winner.lower())
        losses = sum(1 for m in report.matches if sel in m.loser.lower())
        if losses > wins and penalty >= 1.5:
            rejected.append(
                (
                    c,
                    f"H2H adverse ({wins}W-{losses}L) + cold/swept session form",
                )
            )
            continue

        clean.append(
            CleanLeg(
                match=c,
                h2h=report,
                reason=report.reason,
                session_penalty=penalty,
            )
        )
    return clean, rejected


def _best_subset(
    legs: Sequence[CleanLeg],
    *,
    min_odds: float,
    preferred_odds: float,
    min_legs: int = 2,
    max_legs: int = 6,
) -> Optional[list[CleanLeg]]:
    """
    Find a subset of distinct legs with product odds in target band.

    Prefer the *smallest* subset that reaches preferred_odds (4.00+) without
    forcing extra weak legs; else the smallest that reaches min_odds (3.00+).
    Compact tickets leave leftover clean legs for independent accas.
    """
    n = len(legs)
    if n < min_legs:
        return None

    # score tuple (higher is better):
    #   tier: 2 = preferred band, 1 = acceptable band
    #   -size: fewer legs better
    #   -distance_above_target: closer to target band better (avoid mega-accas)
    #   -penalty: lower session penalty better
    best: Optional[list[CleanLeg]] = None
    best_score: tuple[int, int, float, float] | None = None

    for size in range(min_legs, min(max_legs, n) + 1):
        for combo in combinations(legs, size):
            total = product_odds([leg.odds for leg in combo])
            penalty = sum(leg.session_penalty for leg in combo)

            if total >= preferred_odds:
                tier = 2
                distance = total - preferred_odds
            elif total >= min_odds:
                tier = 1
                distance = total - min_odds
            else:
                continue

            score = (tier, -size, -distance, -penalty)
            if best_score is None or score > best_score:
                best = list(combo)
                best_score = score

    return best


def build_independent_accas(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
) -> list[AccaTicket]:
    """
    Build one or more independent accas with ZERO shared legs.
    Split the 10% risk evenly across tickets when multiple are built.
    """
    remaining = sorted(clean_legs, key=lambda leg: leg.odds)
    tickets: list[AccaTicket] = []

    while len(remaining) >= 2:
        subset = _best_subset(
            remaining,
            min_odds=settings.min_acca_odds,
            preferred_odds=settings.preferred_acca_odds,
        )
        if not subset:
            break
        used_ids = {leg.match_id for leg in subset}
        tickets.append(
            AccaTicket(
                legs=subset,
                total_odds=product_odds([leg.odds for leg in subset]),
                stake_share=0.0,  # filled below
            )
        )
        remaining = [leg for leg in remaining if leg.match_id not in used_ids]

        # Only keep building if enough distinct legs remain for another 3.00+ acca
        if len(remaining) < 2:
            break
        # Peek whether another valid subset exists; stop if not
        peek = _best_subset(
            remaining,
            min_odds=settings.min_acca_odds,
            preferred_odds=settings.preferred_acca_odds,
        )
        if not peek:
            break

    if not tickets:
        return []

    share = round(1.0 / len(tickets), 4)
    for i, ticket in enumerate(tickets):
        ticket.stake_share = share
        ticket.label = f"acca-{i + 1}-of-{len(tickets)}"
    return tickets


def evaluate_window(
    candidates: Sequence[MatchCandidate],
    settings: Settings,
    *,
    ledger: Optional[Ledger] = None,
    h2h_client: Optional[H2HClient] = None,
) -> StrategyResult:
    """Full selection pipeline for one scrape window."""
    rejected: list[tuple[MatchCandidate, str]] = []

    odds_ok, odds_rej = filter_odds(candidates, settings)
    rejected.extend(odds_rej)

    if ledger is not None:
        session_ok, session_rej = apply_session_learning(odds_ok, ledger)
        rejected.extend(session_rej)
    else:
        session_ok = list(odds_ok)

    clean, h2h_rej = verify_legs_h2h(session_ok, h2h_client, ledger)
    rejected.extend(h2h_rej)

    if len(clean) < 2:
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            reason="Fewer than 2 clean legs qualify",
        )

    tickets = build_independent_accas(clean, settings)
    if not tickets:
        combined = product_odds([leg.odds for leg in clean])
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            reason=(
                f"Clean legs combine to {combined:.2f} (< {settings.min_acca_odds:.2f}) "
                "or no valid acca subset"
            ),
        )

    return StrategyResult(
        status="QUALIFY",
        tickets=tickets,
        clean_legs=clean,
        rejected=rejected,
        reason=f"{len(tickets)} independent acca(s) built from {len(clean)} clean legs",
    )
