"""Odds filters, H2H-aware leg scoring, and accumulator builder (accas only).

Bukola 2026-12-12 strategy notes:
- Do not chase 1–2 match same-day streaks; same-day form is primarily a veto
  against players swept 0–3 or collapsing today.
- Weight real recent H2H separation heavily (~65%+ across ≥4–5 meetings)
  over 50/50 coin flips.
- Prefer clean 2-folds (3.00+) over stretching to a 3rd coin-flip leg just
  to hit 4.00–5.00+.
"""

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
    h2h_win_rate: Optional[float] = None
    h2h_meetings: int = 0
    h2h_strong: bool = False
    h2h_coin_flip: bool = False
    form_note: str = ""
    watch_reason: str = ""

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
class WatchItem:
    match: MatchCandidate
    reason: str
    h2h_win_rate: Optional[float] = None
    h2h_meetings: int = 0
    form_note: str = ""


@dataclass
class StrategyResult:
    status: str  # PASS | QUALIFY
    tickets: list[AccaTicket] = field(default_factory=list)
    clean_legs: list[CleanLeg] = field(default_factory=list)
    rejected: list[tuple[MatchCandidate, str]] = field(default_factory=list)
    watch_list: list[WatchItem] = field(default_factory=list)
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


def h2h_selection_record(
    report: H2HReport, selection: str
) -> tuple[int, int, int, Optional[float]]:
    """Return (wins, losses, meetings, win_rate) for selection in verified H2H."""
    sel = selection.lower()
    wins = sum(1 for m in report.matches if sel in m.winner.lower())
    losses = sum(1 for m in report.matches if sel in m.loser.lower())
    meetings = wins + losses
    if meetings <= 0:
        return 0, 0, 0, None
    return wins, losses, meetings, wins / meetings


def is_strong_h2h_separation(
    win_rate: Optional[float],
    meetings: int,
    *,
    min_meetings: int,
    strong_rate: float,
) -> bool:
    if win_rate is None or meetings < min_meetings:
        return False
    return win_rate >= strong_rate


def is_h2h_coin_flip(
    win_rate: Optional[float],
    meetings: int,
    *,
    min_meetings: int,
    coin_flip_band: float,
) -> bool:
    """Near 50/50 across enough meetings — do not stretch tickets with these."""
    if win_rate is None or meetings < min_meetings:
        return False
    return abs(win_rate - 0.5) <= coin_flip_band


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
    chase_same_day_streaks: bool = False,
) -> tuple[list[MatchCandidate], list[tuple[MatchCandidate, str]]]:
    """
    Same-day form is a *veto*, not a chase signal.

    Reject selections swept 0–3 (or otherwise cold/collapsing). Do not boost or
    chase 1–2 match same-day win streaks unless chase_same_day_streaks=True
    (disabled by Bukola 2026-12-12 defaults).
    """
    kept: list[MatchCandidate] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    for c in candidates:
        # Hard veto: 0–3 sweeps / outright collapses earlier today.
        if reject_swept_selections and ledger.was_swept_0_3(c.selection):
            rejected.append(
                (c, f"session learning: {c.selection} was swept 0-3 earlier today")
            )
            continue
        # Cold form without a sweep is handled downstream as a watch-list /
        # adverse-H2H veto — not a blind chase signal.
        # Hot 1–2 match same-day streaks are never used as a positive filter
        # when chase_same_day_streaks is False (default).
        _ = chase_same_day_streaks  # documented policy knob for future scoring
        kept.append(c)
    return kept, rejected


def verify_legs_h2h(
    candidates: Sequence[MatchCandidate],
    h2h_client: Optional[H2HClient],
    ledger: Optional[Ledger] = None,
    *,
    settings: Optional[Settings] = None,
) -> tuple[list[CleanLeg], list[tuple[MatchCandidate, str]], list[WatchItem]]:
    """
    Attach H2H reports and apply separation weighting.

    - Auto-PASS (keep) on 0/1-match or unverifiable H2H.
    - Strong separation (~65%+ across ≥4–5 meetings) is preferred.
    - Coin-flip H2H stays eligible for 2-folds but is watch-listed and must not
      stretch a ticket to chase higher total odds.
    - Adverse verified H2H + cold session form → hard reject.
    - Lopsided H2H vs cold form → watch list.
    """
    clean: list[CleanLeg] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    watch: list[WatchItem] = []

    min_meetings = settings.h2h_min_meetings if settings else 4
    strong_rate = settings.h2h_strong_win_rate if settings else 0.65
    coin_band = settings.h2h_coin_flip_band if settings else 0.10

    for c in candidates:
        report: Optional[H2HReport] = None
        if h2h_client is not None:
            report = h2h_client.verify(c.player_a, c.player_b, selection=c.selection)

        penalty = 0.0
        form_note = ""
        if ledger is not None:
            penalty = ledger.session_penalty_weight(c.selection)
            flags = ledger.get_player_flags(c.selection)
            if any(f.flag == "swept_0_3" for f in flags):
                form_note = "swept 0-3 earlier today"
            elif any(f.flag == "cold" for f in flags):
                form_note = "cold/collapsing same-day form"
            elif any(f.flag == "hot" for f in flags):
                form_note = "same-day hot (not chased — veto-only form policy)"

        # Auto-pass unverifiable / thin H2H — still a clean leg
        if report is None or report.auto_pass or not report.verified:
            clean.append(
                CleanLeg(
                    match=c,
                    h2h=report,
                    reason=(report.reason if report else "H2H skipped/auto-pass"),
                    session_penalty=penalty,
                    form_note=form_note,
                )
            )
            continue

        wins, losses, meetings, win_rate = h2h_selection_record(report, c.selection)
        strong = is_strong_h2h_separation(
            win_rate,
            meetings,
            min_meetings=min_meetings,
            strong_rate=strong_rate,
        )
        coin_flip = is_h2h_coin_flip(
            win_rate,
            meetings,
            min_meetings=min_meetings,
            coin_flip_band=coin_band,
        )

        # Verified adverse separation + cold/swept session form → reject
        if (
            win_rate is not None
            and meetings >= min_meetings
            and win_rate <= (1.0 - strong_rate)
            and penalty >= 1.5
        ):
            rejected.append(
                (
                    c,
                    f"H2H adverse ({wins}W-{losses}L, {win_rate:.0%}) + cold/swept session form",
                )
            )
            continue

        # Legacy soft reject: losses > wins with cold form (thin samples too)
        if losses > wins and penalty >= 1.5:
            rejected.append(
                (
                    c,
                    f"H2H adverse ({wins}W-{losses}L) + cold/swept session form",
                )
            )
            continue

        watch_reason = ""
        if strong and penalty >= 1.5:
            watch_reason = (
                f"Lopsided H2H ({wins}W-{losses}L, {win_rate:.0%}) vs cold same-day form"
            )
            watch.append(
                WatchItem(
                    match=c,
                    reason=watch_reason,
                    h2h_win_rate=win_rate,
                    h2h_meetings=meetings,
                    form_note=form_note,
                )
            )
        elif coin_flip:
            watch_reason = (
                f"Coin-flip H2H ({wins}W-{losses}L across {meetings}); "
                "do not stretch tickets with this leg"
            )
            watch.append(
                WatchItem(
                    match=c,
                    reason=watch_reason,
                    h2h_win_rate=win_rate,
                    h2h_meetings=meetings,
                    form_note=form_note,
                )
            )

        reason = report.reason
        if strong and win_rate is not None:
            reason = (
                f"Strong H2H separation ({wins}W-{losses}L, {win_rate:.0%} "
                f"across {meetings})"
            )
        elif coin_flip and win_rate is not None:
            reason = f"Coin-flip H2H ({wins}W-{losses}L across {meetings})"

        clean.append(
            CleanLeg(
                match=c,
                h2h=report,
                reason=reason,
                session_penalty=penalty,
                h2h_win_rate=win_rate,
                h2h_meetings=meetings,
                h2h_strong=strong,
                h2h_coin_flip=coin_flip,
                form_note=form_note,
                watch_reason=watch_reason,
            )
        )
    return clean, rejected, watch


def _combo_has_stretch_coin_flip(combo: Sequence[CleanLeg]) -> bool:
    """True when a 3+ fold is being padded with a coin-flip H2H leg."""
    if len(combo) < 3:
        return False
    return any(leg.h2h_coin_flip for leg in combo)


def _best_subset(
    legs: Sequence[CleanLeg],
    *,
    min_odds: float,
    preferred_odds: float,
    min_legs: int = 2,
    max_legs: int = 3,
    prefer_two_folds: bool = True,
) -> Optional[list[CleanLeg]]:
    """
    Find a subset of distinct legs with product odds in target band.

    Bukola 2026-12-12: prefer clean 2-folds that clear min_odds (3.00+) over
    stretching to a 3rd coin-flip leg just to chase preferred_odds (4.00+).
    """
    n = len(legs)
    if n < min_legs:
        return None

    # score tuple (higher is better):
    #   avoid_stretch: 1 if not padding with coin-flip, else 0
    #   two_fold_ok: 1 if size==2 and total>=min_odds (when prefer_two_folds)
    #   tier: 2 = preferred band, 1 = acceptable band
    #   -size: fewer legs better
    #   -distance_above_target
    #   strong_h2h_count
    #   -penalty
    best: Optional[list[CleanLeg]] = None
    best_score: tuple | None = None

    for size in range(min_legs, min(max_legs, n) + 1):
        for combo in combinations(legs, size):
            total = product_odds([leg.odds for leg in combo])
            penalty = sum(leg.session_penalty for leg in combo)
            strong_count = sum(1 for leg in combo if leg.h2h_strong)

            if total >= preferred_odds:
                tier = 2
                distance = total - preferred_odds
            elif total >= min_odds:
                tier = 1
                distance = total - min_odds
            else:
                continue

            stretch_coin = _combo_has_stretch_coin_flip(combo)
            # Hard skip: never stretch a ticket with a coin-flip leg when a
            # prefer_two_folds policy is active.
            if prefer_two_folds and stretch_coin:
                continue

            two_fold_ok = 1 if (prefer_two_folds and size == 2 and total >= min_odds) else 0
            avoid_stretch = 0 if stretch_coin else 1

            score = (
                avoid_stretch,
                two_fold_ok,
                tier if not (prefer_two_folds and size == 2) else max(tier, 2),
                -size,
                -distance,
                strong_count,
                -penalty,
            )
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
    max_legs = max(2, int(settings.max_acca_legs))

    while len(remaining) >= 2:
        subset = _best_subset(
            remaining,
            min_odds=settings.min_acca_odds,
            preferred_odds=settings.preferred_acca_odds,
            max_legs=max_legs,
            prefer_two_folds=settings.prefer_two_folds,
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

        if len(remaining) < 2:
            break
        peek = _best_subset(
            remaining,
            min_odds=settings.min_acca_odds,
            preferred_odds=settings.preferred_acca_odds,
            max_legs=max_legs,
            prefer_two_folds=settings.prefer_two_folds,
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
    watch_list: list[WatchItem] = []

    odds_ok, odds_rej = filter_odds(candidates, settings)
    rejected.extend(odds_rej)

    if ledger is not None:
        session_ok, session_rej = apply_session_learning(
            odds_ok,
            ledger,
            chase_same_day_streaks=settings.chase_same_day_streaks,
        )
        rejected.extend(session_rej)
    else:
        session_ok = list(odds_ok)

    clean, h2h_rej, h2h_watch = verify_legs_h2h(
        session_ok, h2h_client, ledger, settings=settings
    )
    rejected.extend(h2h_rej)
    watch_list.extend(h2h_watch)

    if len(clean) < 2:
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
            reason="Fewer than 2 clean legs qualify",
        )

    tickets = build_independent_accas(clean, settings)
    if not tickets:
        combined = product_odds([leg.odds for leg in clean])
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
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
        watch_list=watch_list,
        reason=f"{len(tickets)} independent acca(s) built from {len(clean)} clean legs",
    )
