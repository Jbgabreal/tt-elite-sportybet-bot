"""Odds filters, H2H-aware leg scoring, and accumulator builder (accas only).

Bukola 2026-12-12 strategy notes (tightened):
- Do not chase 1–2 match same-day streaks; same-day form is primarily a veto
  against players swept 0–3 or collapsing today.
- CLEAN legs require verified **recent** H2H with ≥65% win rate across ≥4
  meetings in the last-10 window. Coin-flip / weak / sub-threshold H2H never
  enters clean_legs or accas — watch-list only.
- Even a ≥65% last-10 run is demoted when all-time H2H is a career coin-flip
  (≥20 meetings below the all-time floor), recent wins are thin 3–2 deciders,
  or the recent run is stale vs a soft all-time record.
- Prefer clean 2-folds (3.00+) over stretching tickets.

Bukola 2026-12-13 trading-rule tightenings:
- Allowed odds bands only: 1.45–1.66 and 1.80–1.99 (exclude 1.67–1.79 trap;
  max_leg_odds 1.99 drops 2.00+ underdogs).
- Negative-drift veto: reject if current odds lengthened by ≥ +0.08 vs the
  earliest pre-match price observed for (game_id, side/player).
- Live-odds re-validation at booking/placement: same bands + drift gate.
- Same-day H2H loss veto + extended last-15 floor (≥55% when ≥15 meetings).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Optional, Sequence

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import (
    H2HClient,
    H2HMatch,
    H2HReport,
    names_match,
    recent_set_dominance,
    same_day_h2h_loss,
    selection_in_name,
)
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
    game_id: Optional[str] = None
    side_index: int = 0  # 0 = Home (Winner button 1), 1 = Away (Winner button 2)


def match_key_for(match: MatchCandidate) -> str:
    """
    Stable identity for a fixture (not a side).

    Prefer SportyBet ``game_id`` when present; otherwise a sorted player-pair key.
    Never use ``|a`` / ``|b`` side suffixes — those must not allow the same match
    into two accas or both sides into one ticket.
    """
    if match.game_id:
        return f"id:{str(match.game_id).strip()}"
    a = (match.player_a or "").strip().lower()
    b = (match.player_b or "").strip().lower()
    left, right = sorted([a, b])
    return f"pair:{left}|{right}"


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

    @property
    def match_key(self) -> str:
        return match_key_for(self.match)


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


def in_excluded_odds_band(
    odds: float, excluded_min: float, excluded_max: float
) -> bool:
    """True when odds fall in the configurable mid-band trap (inclusive)."""
    return excluded_min <= odds <= excluded_max


def in_sweet_spot(
    odds: float,
    min_odds: float,
    max_odds: float,
    *,
    excluded_min: Optional[float] = None,
    excluded_max: Optional[float] = None,
) -> bool:
    """
    Allowed odds bands: [min_odds, max_odds] minus the excluded mid-band.

    Default policy: 1.45–1.66 and 1.80–1.99 (exclude 1.67–1.79).
    """
    if not (min_odds <= odds <= max_odds):
        return False
    if (
        excluded_min is not None
        and excluded_max is not None
        and in_excluded_odds_band(odds, excluded_min, excluded_max)
    ):
        return False
    return True


def h2h_selection_record(
    report: H2HReport, selection: str
) -> tuple[int, int, int, Optional[float]]:
    """
    Return (wins, losses, meetings, win_rate) for selection in verified H2H.

    Uses the recent window (``report.matches`` when ``uses_recent``) as the
    primary sample — Bukola rule: prefer last-N H2H over stale all-time.
    """
    wins = sum(1 for m in report.matches if selection_in_name(selection, m.winner))
    losses = sum(1 for m in report.matches if selection_in_name(selection, m.loser))
    meetings = wins + losses
    if meetings <= 0 and report.uses_recent and report.recent_meetings > 0:
        # Aggregate recent fields when match rows failed name-matching.
        if selection_in_name(selection, report.player_a) or names_match(
            selection, report.player_a
        ):
            wins, losses = report.recent_wins_a, report.recent_wins_b
        elif selection_in_name(selection, report.player_b) or names_match(
            selection, report.player_b
        ):
            wins, losses = report.recent_wins_b, report.recent_wins_a
        meetings = wins + losses
    if meetings <= 0:
        return 0, 0, 0, None
    return wins, losses, meetings, wins / meetings


def h2h_all_time_record(
    report: H2HReport, selection: str
) -> tuple[Optional[int], Optional[int], int]:
    """Return (wins, losses, meetings) for selection in all-time aggregates."""
    meetings = int(report.meetings or 0)
    if meetings <= 0 or (report.wins_a + report.wins_b) <= 0:
        return None, None, meetings
    if selection_in_name(selection, report.player_a) or names_match(
        selection, report.player_a
    ):
        return report.wins_a, report.wins_b, meetings
    if selection_in_name(selection, report.player_b) or names_match(
        selection, report.player_b
    ):
        return report.wins_b, report.wins_a, meetings
    return None, None, meetings


def format_h2h_note(
    *,
    wins: int,
    losses: int,
    meetings: int,
    win_rate: float,
    report: Optional[H2HReport],
    selection: str,
    strong: bool,
) -> str:
    """
    Human-readable H2H note for clean legs / dashboard ``h2h_note``.

    When recent and all-time differ, show both, e.g.:
    ``Strong recent H2H (7W-3L, 70% in last 10; all-time 88W-91L / 179)``.
    When total meetings ≤ recent window, keep the compact form:
    ``Strong H2H separation (6W-1L, 86% across 7)``.
    """
    all_w = all_l = None
    all_n = 0
    uses_recent = bool(report and report.uses_recent and report.recent_meetings > 0)
    if report is not None:
        all_w, all_l, all_n = h2h_all_time_record(report, selection)

    if (
        strong
        and uses_recent
        and all_w is not None
        and all_l is not None
        and all_n > meetings
    ):
        return (
            f"Strong recent H2H ({wins}W-{losses}L, {win_rate:.0%} in last {meetings}; "
            f"all-time {all_w}W-{all_l}L / {all_n})"
        )
    if strong:
        return (
            f"Strong H2H separation ({wins}W-{losses}L, {win_rate:.0%} "
            f"across {meetings})"
        )
    if uses_recent and all_w is not None and all_l is not None and all_n > meetings:
        return (
            f"Coin-flip / weak recent H2H ({wins}W-{losses}L, {win_rate:.0%} "
            f"in last {meetings}; all-time {all_w}W-{all_l}L / {all_n})"
        )
    return (
        f"Coin-flip / weak H2H ({wins}W-{losses}L, {win_rate:.0%} across {meetings})"
    )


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


def all_time_h2h_floor_reason(
    report: H2HReport,
    selection: str,
    *,
    min_meetings: int,
    min_win_rate: float,
) -> Optional[str]:
    """
    Reject career coin-flip / negative all-time H2H once the sample is large.

    Example: ``all-time H2H below floor (88-91, 49%)``.
    """
    wins, losses, meetings = h2h_all_time_record(report, selection)
    if wins is None or losses is None or meetings < min_meetings:
        return None
    total = wins + losses
    if total <= 0:
        return None
    wr = wins / total
    if wr >= min_win_rate:
        return None
    return f"all-time H2H below floor ({wins}-{losses}, {wr:.0%})"


def recent_set_dominance_reason(
    report: H2HReport,
    selection: str,
    *,
    max_decider_win_share: float,
    min_decider_wins_sample: int,
    min_set_win_rate: float,
) -> Optional[str]:
    """
    Reject thin 3–2 decider edges / weak set margins when real scorelines exist.

    Gracefully no-ops when set scores are absent (aggregate-only sources).
    """
    set_wr, _sw, _sl, decider_share, decider_wins, scored_wins = recent_set_dominance(
        report.matches, selection
    )
    if (
        scored_wins >= min_decider_wins_sample
        and decider_share is not None
        and decider_share >= max_decider_win_share
    ):
        return (
            f"thin H2H set margin ({decider_wins}/{scored_wins} recent wins "
            f"were 3-2 deciders)"
        )
    if set_wr is not None and set_wr < min_set_win_rate:
        return (
            f"thin H2H set margin (recent set WR {set_wr:.0%} "
            f"< {min_set_win_rate:.0%} required)"
        )
    return None


def stale_recent_h2h_reason(
    report: H2HReport,
    selection: str,
    *,
    max_stale_days: int,
    min_all_time_win_rate: float,
) -> Optional[str]:
    """
    Flag a stale recent hot streak when all-time WR is still soft.

    Requires ``last_h2h_days_ago`` from dated PongData meetings.
    """
    days = report.last_h2h_days_ago
    if days is None or days <= max_stale_days:
        return None
    wins, losses, meetings = h2h_all_time_record(report, selection)
    if wins is None or losses is None or meetings <= 0:
        return None
    wr = wins / (wins + losses)
    if wr >= min_all_time_win_rate:
        return None
    return (
        f"stale recent H2H run (last meeting {days}d ago; "
        f"all-time {wins}-{losses}, {wr:.0%})"
    )


def _h2h_history_rows(report: H2HReport) -> list[H2HMatch]:
    """Prefer the wider lookback slice; fall back to the primary recent window."""
    if report.lookback_matches:
        return list(report.lookback_matches)
    return list(report.matches)


def same_day_h2h_loss_reason(
    report: H2HReport,
    selection: str,
    *,
    today=None,
) -> Optional[str]:
    """
    Reject when the selection already lost to this opponent earlier today.

    Example: ``same-day H2H loss to Przewlocki, Jacek (Dec 13, 2026)``.
    """
    loss = same_day_h2h_loss(
        _h2h_history_rows(report), selection, today=today
    )
    if loss is None:
        return None
    opponent = loss.winner
    when = loss.date or "today"
    return f"same-day H2H loss to {opponent} ({when})"


def extended_h2h_floor_reason(
    report: H2HReport,
    selection: str,
    *,
    window: int,
    min_win_rate: float,
) -> Optional[str]:
    """
    Reject a cherry-picked last-10 hot streak when the wider recent sample is weak.

    When ≥ ``window`` dated/individual meetings exist in lookback history,
    require win rate ≥ ``min_win_rate`` over that extended window
    (default last 15 ≥ 55%).
    """
    history = _h2h_history_rows(report)
    if len(history) < window:
        return None
    sample = history[:window]
    wins = sum(
        1
        for m in sample
        if selection_in_name(selection, m.winner) or names_match(selection, m.winner)
    )
    losses = sum(
        1
        for m in sample
        if selection_in_name(selection, m.loser) or names_match(selection, m.loser)
    )
    meetings = wins + losses
    if meetings < window:
        return None
    wr = wins / meetings
    if wr >= min_win_rate:
        return None
    return (
        f"extended H2H below floor ({wins}W-{losses}L, {wr:.0%} in last "
        f"{meetings}; < {min_win_rate:.0%} required)"
    )


def live_odds_rejection_reason(
    odds: float,
    settings: Settings,
    *,
    scanned_odds: Optional[float] = None,
) -> Optional[str]:
    """
    Booking/placement-time live-odds gate.

    Reject when live price leaves the allowed bands (1.45–1.66 / 1.80–1.99),
    enters the 1.67–1.79 dead zone, or drifts upward by ≥ max_negative_drift
    vs the scanned/qualified price.
    """
    excl_min = settings.excluded_odds_min
    excl_max = settings.excluded_odds_max
    if is_banned_short(odds, settings.banned_short_odds):
        return f"banned short-priced favorite trap odds={odds:.2f}"
    if in_excluded_odds_band(odds, excl_min, excl_max):
        return (
            f"excluded_odds_band {excl_min:.2f}-{excl_max:.2f} trap band "
            f"odds={odds:.2f}"
        )
    if not in_sweet_spot(
        odds,
        settings.min_leg_odds,
        settings.max_leg_odds,
        excluded_min=excl_min,
        excluded_max=excl_max,
    ):
        return (
            f"outside sweet spot [{settings.min_leg_odds}, {settings.max_leg_odds}] "
            f"(allowed {settings.min_leg_odds:.2f}-{excl_min - 0.01:.2f} / "
            f"{excl_max + 0.01:.2f}-{settings.max_leg_odds:.2f}) "
            f"odds={odds:.2f}"
        )
    if scanned_odds is not None:
        drift = round(float(odds) - float(scanned_odds), 4)
        max_drift = float(settings.max_negative_drift)
        if drift >= max_drift:
            return (
                f"negative_drift {scanned_odds:.2f} -> {odds:.2f} "
                f"(+{drift:.2f} >= {max_drift:.2f})"
            )
    return None


def filter_odds(
    candidates: Sequence[MatchCandidate], settings: Settings
) -> tuple[list[MatchCandidate], list[tuple[MatchCandidate, str]]]:
    kept: list[MatchCandidate] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    excl_min = settings.excluded_odds_min
    excl_max = settings.excluded_odds_max
    for c in candidates:
        if is_banned_short(c.odds, settings.banned_short_odds):
            rejected.append(
                (c, f"banned short-priced favorite trap odds={c.odds:.2f}")
            )
            continue
        if in_excluded_odds_band(c.odds, excl_min, excl_max):
            rejected.append(
                (
                    c,
                    f"excluded_odds_band {excl_min:.2f}-{excl_max:.2f} trap band "
                    f"odds={c.odds:.2f}",
                )
            )
            continue
        if not in_sweet_spot(
            c.odds,
            settings.min_leg_odds,
            settings.max_leg_odds,
            excluded_min=excl_min,
            excluded_max=excl_max,
        ):
            rejected.append(
                (
                    c,
                    f"outside sweet spot [{settings.min_leg_odds}, {settings.max_leg_odds}] "
                    f"(allowed {settings.min_leg_odds:.2f}-{excl_min - 0.01:.2f} / "
                    f"{excl_max + 0.01:.2f}-{settings.max_leg_odds:.2f}) "
                    f"odds={c.odds:.2f}",
                )
            )
            continue
        kept.append(c)
    return kept, rejected


def filter_negative_drift(
    candidates: Sequence[MatchCandidate],
    settings: Settings,
    ledger: Ledger,
) -> tuple[list[MatchCandidate], list[tuple[MatchCandidate, str]]]:
    """
    Sharp-money / negative-drift veto.

    Persist the earliest pre-match odds seen for each (game_id, side/player).
    If current odds have lengthened by >= max_negative_drift vs that earlier
    price (e.g. 1.59 → 1.71), auto-reject with reason ``negative_drift``.
    """
    kept: list[MatchCandidate] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    max_drift = float(settings.max_negative_drift)
    for c in candidates:
        game_id = (c.game_id or "").strip() or None
        if not game_id:
            # No stable SportyBet id — cannot track drift; keep the leg.
            kept.append(c)
            continue
        side_key = (c.selection or "").strip() or f"side:{c.side_index}"
        earliest = ledger.observe_prematch_odds(
            game_id=game_id,
            side_key=side_key,
            odds=c.odds,
            side_index=c.side_index,
            selection=c.selection,
        )
        drift = round(c.odds - earliest, 4)
        if drift >= max_drift:
            rejected.append(
                (
                    c,
                    f"negative_drift {earliest:.2f} -> {c.odds:.2f} "
                    f"(+{drift:.2f} >= {max_drift:.2f})",
                )
            )
            continue
        kept.append(c)
    return kept, rejected


def pick_best_side_per_match(
    candidates: Sequence[MatchCandidate],
    *,
    sweet_mid: float = 1.70,
) -> tuple[list[MatchCandidate], list[tuple[MatchCandidate, str]]]:
    """
    Legacy pre-H2H side picker (odds-mid heuristic).

    Prefer :func:`select_sides_after_h2h` — both sweet-spot sides must be
    H2H-evaluated before choosing one side per fixture.
    """
    best: dict[str, MatchCandidate] = {}
    discarded: list[tuple[MatchCandidate, str]] = []
    for c in candidates:
        key = match_key_for(c)
        prev = best.get(key)
        if prev is None:
            best[key] = c
            continue
        c_dist = abs(c.odds - sweet_mid)
        p_dist = abs(prev.odds - sweet_mid)
        take_new = c_dist < p_dist or (c_dist == p_dist and c.odds > prev.odds)
        if take_new:
            discarded.append(
                (
                    prev,
                    f"same-match side skipped (kept {c.selection} @ {c.odds:.2f})",
                )
            )
            best[key] = c
        else:
            discarded.append(
                (
                    c,
                    f"same-match side skipped (kept {prev.selection} @ {prev.odds:.2f})",
                )
            )
    return list(best.values()), discarded


def _side_rank(leg: CleanLeg) -> tuple:
    """Higher is better: H2H win rate, then lower odds inside the sweet spot."""
    wr = leg.h2h_win_rate if leg.h2h_win_rate is not None else -1.0
    meetings = leg.h2h_meetings
    strong = 1 if leg.h2h_strong else 0
    # Prefer higher win rate; tie-break by lower odds; then more meetings.
    return (strong, wr, meetings, -leg.odds)


def select_sides_after_h2h(
    clean: Sequence[CleanLeg],
) -> tuple[list[CleanLeg], list[tuple[MatchCandidate, str]]]:
    """
    Keep at most ONE qualifying side per fixture AFTER H2H evaluation.

    When both Home and Away cleared sweet-spot + H2H checks, prefer the side
    with higher H2H win rate; tie-break by lower odds. The non-selected side is
    recorded in ``rejected`` with an explicit reason.
    """
    best: dict[str, CleanLeg] = {}
    discarded: list[tuple[MatchCandidate, str]] = []
    for leg in clean:
        key = leg.match_key
        prev = best.get(key)
        if prev is None:
            best[key] = leg
            continue
        if _side_rank(leg) > _side_rank(prev):
            wr = leg.h2h_win_rate
            wr_txt = f"{wr:.0%}" if wr is not None else "n/a"
            discarded.append(
                (
                    prev.match,
                    (
                        f"same-match side skipped after H2H "
                        f"(kept {leg.selection} @ {leg.odds:.2f}, "
                        f"H2H {wr_txt} over {leg.h2h_meetings})"
                    ),
                )
            )
            best[key] = leg
        else:
            wr = prev.h2h_win_rate
            wr_txt = f"{wr:.0%}" if wr is not None else "n/a"
            discarded.append(
                (
                    leg.match,
                    (
                        f"same-match side skipped after H2H "
                        f"(kept {prev.selection} @ {prev.odds:.2f}, "
                        f"H2H {wr_txt} over {prev.h2h_meetings})"
                    ),
                )
            )
    return list(best.values()), discarded


def dedupe_rejected(
    rejected: Sequence[tuple[MatchCandidate, str]],
) -> list[tuple[MatchCandidate, str]]:
    """
    Each rejected *side* appears once (by match key + selection + reason).

    Must NOT collapse Home and Away of the same fixture — Side 2 diagnostics
    (e.g. Mucha @ 1.54 inside the sweet spot while Pyrek @ 2.20 is outside)
    have to remain visible in ``/api/scan/result``.
    """
    seen: set[tuple[str, str, str]] = set()
    out: list[tuple[MatchCandidate, str]] = []
    for match, reason in rejected:
        selection = (match.selection or "").strip().lower()
        key = (match_key_for(match), selection, reason)
        if key in seen:
            continue
        seen.add(key)
        out.append((match, reason))
    return out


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
    Attach H2H reports and apply a strict clean-leg separation gate.

    FAIL CLOSED (Bukola live-scan hard rule):
    - When an H2H client is wired, any unverifiable / failed lookup OR
      ``h2h_total < 2`` (0–1 meetings / auto_pass) is strictly REJECTED —
      never a clean leg, never in an acca. Scan status becomes PASS.
    - When ``h2h_client`` is None (unit tests / H2H disabled), verification is
      skipped and odds-qualified legs stay eligible.

    CLEAN legs (acca-eligible) require ALL of:
    - Odds already in sweet spot (caller filtered)
    - Verified H2H with ≥ ``h2h_min_meetings`` and win rate ≥ ``h2h_strong_win_rate``
    - No same-day H2H loss to this exact opponent
    - Extended recent floor (last ``h2h_lookback`` ≥ ``h2h_extended_min_win_rate``)
    - All-time H2H floor (when meetings ≥ ``all_time_h2h_min_meetings``)
    - Recent set-dominance / 3-2 decider guard when scorelines exist
    - Not a stale recent run vs soft all-time WR
    - Not vetoed earlier by a same-day 0–3 sweep

    Coin-flip / weak / sub-threshold verified H2H is watch-listed only —
    never appended to ``clean`` and never used in acca construction or the
    combined clean-legs odds product.
    Adverse verified H2H + cold session form → hard reject.
    Strong H2H vs cold form → clean + watch advisory.
    """
    clean: list[CleanLeg] = []
    rejected: list[tuple[MatchCandidate, str]] = []
    watch: list[WatchItem] = []

    min_meetings = settings.h2h_min_meetings if settings else 4
    strong_rate = settings.h2h_strong_win_rate if settings else 0.65
    all_time_min_meetings = (
        settings.all_time_h2h_min_meetings if settings else 20
    )
    min_all_time_wr = (
        settings.min_all_time_h2h_win_rate if settings else 0.52
    )
    max_decider_share = (
        settings.max_recent_decider_win_share if settings else 0.5
    )
    min_decider_sample = (
        settings.min_recent_decider_wins_sample if settings else 3
    )
    min_set_wr = (
        settings.min_recent_h2h_set_win_rate if settings else 0.58
    )
    max_stale_days = settings.max_stale_h2h_days if settings else 21
    stale_min_all_time_wr = (
        settings.stale_h2h_min_all_time_win_rate if settings else 0.55
    )
    extended_window = settings.h2h_lookback if settings else 15
    extended_min_wr = (
        settings.h2h_extended_min_win_rate if settings else 0.55
    )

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

        # No H2H client → skip verification (tests / explicit disable).
        if h2h_client is None:
            clean.append(
                CleanLeg(
                    match=c,
                    h2h=None,
                    reason="H2H skipped (no client)",
                    session_penalty=penalty,
                    form_note=form_note,
                )
            )
            continue

        # FAIL CLOSED: unverifiable / auto_pass / <2 meetings never become clean.
        h2h_total = report.match_count if report is not None else 0
        unverifiable = (
            report is None
            or report.auto_pass
            or not report.verified
            or h2h_total < 2
        )
        if unverifiable:
            detail = (
                report.reason
                if report and report.reason
                else "0/1-match H2H or unverifiable matchup"
            )
            rejected.append((c, f"H2H fail-closed: {detail}"))
            continue

        wins, losses, meetings, win_rate = h2h_selection_record(report, c.selection)
        strong = is_strong_h2h_separation(
            win_rate,
            meetings,
            min_meetings=min_meetings,
            strong_rate=strong_rate,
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

        # Strict gate: only strong H2H separation may enter clean_legs / accas.
        # Separation checks use the recent window when available (see
        # h2h_selection_record / report.uses_recent).
        if not strong:
            if meetings < min_meetings:
                watch_reason = (
                    f"Insufficient H2H sample ({meetings} meetings < {min_meetings})"
                )
            elif win_rate is not None:
                watch_reason = format_h2h_note(
                    wins=wins,
                    losses=losses,
                    meetings=meetings,
                    win_rate=win_rate,
                    report=report,
                    selection=c.selection,
                    strong=False,
                )
                # Keep the threshold cue for watch-list messaging.
                if "<" not in watch_reason:
                    watch_reason = (
                        f"{watch_reason} (< {strong_rate:.0%} required)"
                    )
            else:
                watch_reason = (
                    f"Weak / incomplete H2H ({wins}W-{losses}L across {meetings})"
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
            continue

        # Same-day H2H reversal: lost to this opponent earlier today → hard veto
        # (fires before other quality gates so Kotwica-style rematches never clean).
        same_day_reason = same_day_h2h_loss_reason(report, c.selection)
        if same_day_reason:
            rejected.append((c, same_day_reason))
            continue

        # Quality gates on top of a strong recent window (Dec 12 live false
        # positives: Wiza career parity; Sikon thin 3-2 deciders).
        floor_reason = all_time_h2h_floor_reason(
            report,
            c.selection,
            min_meetings=all_time_min_meetings,
            min_win_rate=min_all_time_wr,
        )
        if floor_reason:
            rejected.append((c, floor_reason))
            continue

        extended_reason = extended_h2h_floor_reason(
            report,
            c.selection,
            window=extended_window,
            min_win_rate=extended_min_wr,
        )
        if extended_reason:
            rejected.append((c, extended_reason))
            continue

        set_reason = recent_set_dominance_reason(
            report,
            c.selection,
            max_decider_win_share=max_decider_share,
            min_decider_wins_sample=min_decider_sample,
            min_set_win_rate=min_set_wr,
        )
        if set_reason:
            rejected.append((c, set_reason))
            continue

        stale_reason = stale_recent_h2h_reason(
            report,
            c.selection,
            max_stale_days=max_stale_days,
            min_all_time_win_rate=stale_min_all_time_wr,
        )
        if stale_reason:
            rejected.append((c, stale_reason))
            continue

        watch_reason = ""
        if penalty >= 1.5:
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

        reason = (
            format_h2h_note(
                wins=wins,
                losses=losses,
                meetings=meetings,
                win_rate=win_rate,
                report=report,
                selection=c.selection,
                strong=True,
            )
            if win_rate is not None
            else report.reason
        )

        clean.append(
            CleanLeg(
                match=c,
                h2h=report,
                reason=reason,
                session_penalty=penalty,
                h2h_win_rate=win_rate,
                h2h_meetings=meetings,
                h2h_strong=True,
                h2h_coin_flip=False,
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
            if _combo_has_duplicate_matches(combo):
                continue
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


def _combo_has_duplicate_matches(combo: Sequence[CleanLeg]) -> bool:
    keys = [leg.match_key for leg in combo]
    return len(keys) != len(set(keys))


def build_independent_accas(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
) -> list[AccaTicket]:
    """
    Build one or more independent accas with ZERO shared matches.

    Tracks ``used_match_keys`` (game_id or sorted player pair) so two accas can
    never share a fixture — even if side ``match_id`` suffixes differ.
    Split the 10% risk evenly across tickets when multiple are built.
    """
    remaining = sorted(clean_legs, key=lambda leg: leg.odds)
    tickets: list[AccaTicket] = []
    max_legs = max(2, int(settings.max_acca_legs))
    used_match_keys: set[str] = set()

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
        # Belt-and-suspenders: never allow two sides of one match in a ticket.
        if _combo_has_duplicate_matches(subset):
            # Drop the extra side(s) and retry with remaining unique keys only.
            remaining = _unique_match_legs(remaining)
            continue
        keys = {leg.match_key for leg in subset}
        used_match_keys.update(keys)
        tickets.append(
            AccaTicket(
                legs=subset,
                total_odds=product_odds([leg.odds for leg in subset]),
                stake_share=0.0,  # filled below
            )
        )
        remaining = [leg for leg in remaining if leg.match_key not in used_match_keys]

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


def _unique_match_legs(legs: Sequence[CleanLeg]) -> list[CleanLeg]:
    """Keep one CleanLeg per match_key (prefer stronger H2H win rate, then lower odds)."""
    best: dict[str, CleanLeg] = {}
    for leg in legs:
        key = leg.match_key
        prev = best.get(key)
        if prev is None:
            best[key] = leg
            continue
        if _side_rank(leg) > _side_rank(prev):
            best[key] = leg
    return list(best.values())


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

    # Pull today's 0–3 sweeps from pongdata before session-learning vetoes.
    if h2h_client is not None and ledger is not None:
        apply_sweeps = getattr(h2h_client, "apply_pongdata_session_sweeps", None)
        if callable(apply_sweeps):
            try:
                apply_sweeps(ledger, candidates)
            except Exception:
                pass

    odds_ok, odds_rej = filter_odds(candidates, settings)
    rejected.extend(odds_rej)

    if ledger is not None:
        drift_ok, drift_rej = filter_negative_drift(odds_ok, settings, ledger)
        rejected.extend(drift_rej)
        active_game_ids = [
            str(c.game_id).strip()
            for c in candidates
            if c.game_id and str(c.game_id).strip()
        ]
        try:
            ledger.cleanup_prematch_odds(keep_game_ids=active_game_ids or None)
        except Exception:
            pass
        session_ok, session_rej = apply_session_learning(
            drift_ok,
            ledger,
            chase_same_day_streaks=settings.chase_same_day_streaks,
        )
        rejected.extend(session_rej)
    else:
        session_ok = list(odds_ok)

    # Keep BOTH sweet-spot sides through H2H (fixture lookup is cached once).
    # Side selection happens AFTER H2H so favorite/stronger H2H is not discarded early.
    clean, h2h_rej, h2h_watch = verify_legs_h2h(
        session_ok, h2h_client, ledger, settings=settings
    )
    rejected.extend(h2h_rej)
    watch_list.extend(h2h_watch)

    clean, side_rej = select_sides_after_h2h(clean)
    rejected.extend(side_rej)
    rejected = dedupe_rejected(rejected)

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
