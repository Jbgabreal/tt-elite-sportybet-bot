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
- Continuous allowed odds band 1.45–1.99 (hard 2.00+ cap). The former
  1.67–1.79 mid-band trap is retired (forensic audit v2).
- Negative-drift veto: reject if current odds lengthened by ≥ +0.08 vs the
  earliest pre-match price observed for (game_id, side/player).
- Live-odds re-validation at booking/placement: same band + drift gate.
- Same-day H2H loss veto + extended last-15 floor (≥55% when ≥15 meetings).

Bukola 2026-12-13 forensic audit v2:
- Hard veto first-match-of-day (0 completed matches / 0-0 today).
- Hard veto same-day net ≤ -2 (configurable).
- Soft ranking preference for same-day net ≥ +2.
- Prefer clean 2-folds; 3-folds only when 2 cannot clear min_acca_odds.

Bukola 2026-12-13 fade cold opponent:
- Soft ranking preference when opponent same-day net ≤ -2 (fade_cold_opp).
- Binary form-signal bit matching hot-form scale; double-signal (own hot +
  fade cold opp) ranks highest. Never loosens existing hard vetoes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Optional, Sequence

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import (
    H2HClient,
    H2HMatch,
    H2HReport,
    SameDayForm,
    names_match,
    recent_set_dominance,
    same_day_h2h_loss,
    selection_in_name,
)
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy_profiles import (
    NEGATIVE_OPPONENT_FORM_PROFILES,
    OPPONENT_FORM_PROFILES,
    normalize_strategy_profile,
)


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
    tournament_id: str = ""
    tournament_name: str = ""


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


def match_key_from_leg_payload(leg: dict) -> Optional[str]:
    """
    Fixture key for a ticket / open-bet leg dict.

    Prefers ``game_id``, then ``id:{n}`` stripped from ``match_id`` (ignoring
    ``|a`` / ``|b`` side suffixes), then a sorted player-pair key.
    """
    if not isinstance(leg, dict):
        return None
    gid = leg.get("game_id")
    if gid is not None and str(gid).strip():
        return f"id:{str(gid).strip()}"
    mid = str(leg.get("match_id") or "").strip()
    if mid:
        # ``id:27446|a`` / ``id:27446`` / bare numeric game id.
        m = re.match(r"^(?:id:)?(\d+)(?:\|[ab])?$", mid, flags=re.I)
        if m:
            return f"id:{m.group(1)}"
        if mid.lower().startswith("id:"):
            raw = mid.split("|", 1)[0][3:].strip()
            if raw:
                return f"id:{raw}"
    a = str(leg.get("player_a") or "").strip()
    b = str(leg.get("player_b") or "").strip()
    if a and b:
        return match_key_for(
            MatchCandidate(
                match_id=mid or f"open:{a}|{b}",
                player_a=a,
                player_b=b,
                selection=str(leg.get("selection") or a),
                odds=float(leg.get("odds") or 0.0),
                start_time=leg.get("start_time"),
                game_id=None,
            )
        )
    return None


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
    same_day_wins: Optional[int] = None
    same_day_losses: Optional[int] = None
    same_day_net: Optional[int] = None
    same_day_status: str = ""
    opp_same_day_wins: Optional[int] = None
    opp_same_day_losses: Optional[int] = None
    opp_same_day_net: Optional[int] = None
    opp_same_day_status: str = ""
    fade_cold_opp: bool = False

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


BET_TYPE_SINGLE = "single"
BET_TYPE_ACCA = "acca"


@dataclass
class AccaTicket:
    legs: list[CleanLeg]
    total_odds: float
    stake_share: float  # fraction of the stake_pct risk budget (1.0 = full % stake)
    label: str = ""
    bet_type: str = BET_TYPE_ACCA  # single | acca
    tournament_id: str = ""
    tournament_name: str = ""

    @property
    def match_ids(self) -> list[str]:
        return [leg.match_id for leg in self.legs]

    @property
    def is_single(self) -> bool:
        return (self.bet_type or BET_TYPE_ACCA) == BET_TYPE_SINGLE

    def ensure_tournament_tag(self) -> tuple[str, str]:
        """Derive mixed / single-tournament tag from legs; cache on the ticket."""
        if self.tournament_id and self.tournament_name:
            return self.tournament_id, self.tournament_name
        from tt_elite_bot.tournaments import tag_from_tournament_ids

        tid, tname = tag_from_tournament_ids(
            [getattr(leg.match, "tournament_id", "") for leg in self.legs]
        )
        self.tournament_id = tid
        self.tournament_name = tname
        return tid, tname


@dataclass
class WatchItem:
    match: MatchCandidate
    reason: str
    h2h_win_rate: Optional[float] = None
    h2h_meetings: int = 0
    form_note: str = ""
    opp_same_day_wins: Optional[int] = None
    opp_same_day_losses: Optional[int] = None
    opp_same_day_net: Optional[int] = None
    fade_cold_opp: bool = False


@dataclass
class RejectedItem:
    """
    Rejected candidate with optional same-day / fade-cold-opp forensic fields.

    Unpacks as ``(match, reason)`` so existing ``for m, r in rejected`` loops
    keep working.

    ``clean_outside_sweet_spot`` is display-only: the leg passed H2H / same-day
    form / drift gates but remains rejected solely for odds band — never enters
    ``clean_legs`` or accas.
    """

    match: MatchCandidate
    reason: str
    same_day_wins: Optional[int] = None
    same_day_losses: Optional[int] = None
    same_day_net: Optional[int] = None
    same_day_status: str = ""
    opp_same_day_wins: Optional[int] = None
    opp_same_day_losses: Optional[int] = None
    opp_same_day_net: Optional[int] = None
    opp_same_day_status: str = ""
    fade_cold_opp: bool = False
    h2h_note: str = ""
    h2h_win_rate: Optional[float] = None
    h2h_meetings: int = 0
    form_note: str = ""
    non_odds_reason: str = ""
    clean_outside_sweet_spot: bool = False

    def __iter__(self):
        yield self.match
        yield self.reason

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int):
        if index == 0 or index == -2:
            return self.match
        if index == 1 or index == -1:
            return self.reason
        raise IndexError("RejectedItem only supports indices 0 (match) and 1 (reason)")


@dataclass
class StrategyResult:
    status: str  # PASS | QUALIFY
    tickets: list[AccaTicket] = field(default_factory=list)
    clean_legs: list[CleanLeg] = field(default_factory=list)
    # Prefer RejectedItem; plain (match, reason) tuples still accepted.
    rejected: list = field(default_factory=list)
    watch_list: list[WatchItem] = field(default_factory=list)
    reason: str = ""


def product_odds(odds: Sequence[float]) -> float:
    total = 1.0
    for o in odds:
        total *= o
    return round(total, 4)


def is_banned_short(odds: float, banned: float) -> bool:
    return odds <= banned


def excluded_odds_band_enabled(
    excluded_min: Optional[float], excluded_max: Optional[float]
) -> bool:
    """True when a mid-band exclusion is configured (min <= max)."""
    if excluded_min is None or excluded_max is None:
        return False
    return float(excluded_min) <= float(excluded_max)


def in_excluded_odds_band(
    odds: float, excluded_min: float, excluded_max: float
) -> bool:
    """True when odds fall in the configurable mid-band trap (inclusive)."""
    if not excluded_odds_band_enabled(excluded_min, excluded_max):
        return False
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
    Allowed odds band: [min_odds, max_odds], optionally minus a mid-band.

    Default forensic-v2 policy: continuous 1.45–1.99 (exclusion disabled).
    """
    if not (min_odds <= odds <= max_odds):
        return False
    if (
        excluded_odds_band_enabled(excluded_min, excluded_max)
        and in_excluded_odds_band(odds, float(excluded_min), float(excluded_max))
    ):
        return False
    return True


def _odds_band_label(
    min_odds: float,
    max_odds: float,
    *,
    excluded_min: Optional[float] = None,
    excluded_max: Optional[float] = None,
) -> str:
    if excluded_odds_band_enabled(excluded_min, excluded_max):
        return (
            f"allowed {min_odds:.2f}-{float(excluded_min) - 0.01:.2f} / "
            f"{float(excluded_max) + 0.01:.2f}-{max_odds:.2f}"
        )
    return f"allowed {min_odds:.2f}-{max_odds:.2f}"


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

    Reject when live price leaves the allowed band (1.45–1.99 by default),
    hits a configured mid-band exclusion, or drifts upward by
    ≥ max_negative_drift vs the scanned/qualified price.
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
        band = _odds_band_label(
            settings.min_leg_odds,
            settings.max_leg_odds,
            excluded_min=excl_min,
            excluded_max=excl_max,
        )
        return (
            f"outside sweet spot [{settings.min_leg_odds}, {settings.max_leg_odds}] "
            f"({band}) odds={odds:.2f}"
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
            band = _odds_band_label(
                settings.min_leg_odds,
                settings.max_leg_odds,
                excluded_min=excl_min,
                excluded_max=excl_max,
            )
            rejected.append(
                (
                    c,
                    f"outside sweet spot [{settings.min_leg_odds}, {settings.max_leg_odds}] "
                    f"({band}) odds={c.odds:.2f}",
                )
            )
            continue
        kept.append(c)
    return kept, rejected


def same_day_form_veto_reason(
    form: Optional[SameDayForm],
    *,
    net_veto_max: int = -2,
    fail_closed: bool = True,
) -> Optional[str]:
    """
    Hard same-day form vetoes (forensic audit v2).

    - First match of the day (verified 0-0) → reject
    - Same-day net <= net_veto_max (default -2) → reject
    - Explicit unknown / unverifiable → reject when fail_closed (do not
      invent a "has played today" record)
    - ``form is None`` (no provider / test FakeH2H) → no veto here; caller
      skips when no form record was loaded
    """
    if form is None:
        return None
    if not form.verified:
        if fail_closed:
            return "same-day form unverifiable (cannot confirm player has played today)"
        return None
    if form.meetings <= 0:
        return (
            "first match of the day (same-day record 0-0; "
            "0 completed matches today)"
        )
    if form.net <= net_veto_max:
        return (
            f"same-day cold form ({form.wins}W-{form.losses}L, "
            f"net {form.net:+d} <= {net_veto_max:+d})"
        )
    return None


def opponent_name_for(match: MatchCandidate) -> str:
    """Return the non-selected player for a candidate leg."""
    sel = (match.selection or "").strip().lower()
    a = (match.player_a or "").strip()
    b = (match.player_b or "").strip()
    if sel and sel == a.lower():
        return b
    if sel and sel == b.lower():
        return a
    # Fallback: treat player_b as opponent when selection is ambiguous.
    return b or a


def fade_cold_opp_flag(
    opp_form: Optional[SameDayForm],
    *,
    fade_net_max: int = -2,
) -> bool:
    """True when verified opponent same-day net <= fade_net_max (soft signal)."""
    if opp_form is None or not opp_form.verified:
        return False
    return opp_form.net <= fade_net_max


def fade_cold_opp_note(opp_form: SameDayForm) -> str:
    """Human-readable fade tag for form_note / dashboard badge."""
    return (
        f"FADE COLD OPP (opp {opp_form.wins}W-{opp_form.losses}L, "
        f"net {opp_form.net:+d})"
    )


def resolve_same_day_form(
    selection: str,
    *,
    ledger: Optional[Ledger] = None,
    h2h_client: Optional[H2HClient] = None,
) -> Optional[SameDayForm]:
    """Load cached same-day form from ledger, else ask H2H/PongData client."""
    if ledger is not None:
        cached = ledger.get_same_day_form(selection)
        if cached is not None:
            return SameDayForm(
                player=cached.player,
                wins=cached.wins,
                losses=cached.losses,
                status=cached.status,
            )
    if h2h_client is not None:
        getter = getattr(h2h_client, "same_day_form_for", None)
        if callable(getter):
            try:
                return getter(selection, ledger=ledger)
            except Exception:
                return SameDayForm(player=selection, status="unknown")
    return None


def as_rejected(
    match: MatchCandidate,
    reason: str,
    *,
    same_day_wins: Optional[int] = None,
    same_day_losses: Optional[int] = None,
    same_day_net: Optional[int] = None,
    same_day_status: str = "",
    opp_same_day_wins: Optional[int] = None,
    opp_same_day_losses: Optional[int] = None,
    opp_same_day_net: Optional[int] = None,
    opp_same_day_status: str = "",
    fade_cold_opp: bool = False,
    h2h_note: str = "",
    h2h_win_rate: Optional[float] = None,
    h2h_meetings: int = 0,
    form_note: str = "",
    non_odds_reason: str = "",
    clean_outside_sweet_spot: bool = False,
) -> RejectedItem:
    """Build a RejectedItem (forensic form / H2H fields optional)."""
    return RejectedItem(
        match=match,
        reason=reason,
        same_day_wins=same_day_wins,
        same_day_losses=same_day_losses,
        same_day_net=same_day_net,
        same_day_status=same_day_status,
        opp_same_day_wins=opp_same_day_wins,
        opp_same_day_losses=opp_same_day_losses,
        opp_same_day_net=opp_same_day_net,
        opp_same_day_status=opp_same_day_status,
        fade_cold_opp=fade_cold_opp,
        h2h_note=h2h_note,
        h2h_win_rate=h2h_win_rate,
        h2h_meetings=h2h_meetings,
        form_note=form_note,
        non_odds_reason=non_odds_reason,
        clean_outside_sweet_spot=clean_outside_sweet_spot,
    )


def is_outside_sweet_spot_reason(reason: str) -> bool:
    """True when the rejection reason is the odds sweet-spot band veto."""
    return "outside sweet spot" in (reason or "").lower()


def forensic_negative_drift_reason(
    match: MatchCandidate,
    settings: Settings,
    ledger: Optional[Ledger],
) -> Optional[str]:
    """
    Read-only negative-drift check for forensic enrichment.

    Does not call ``observe_prematch_odds`` (avoids polluting earliest prices for
    non-bettable outside-band sides). Uses an existing earliest row when present.
    """
    if ledger is None:
        return None
    game_id = (match.game_id or "").strip()
    if not game_id:
        return None
    side_key = (match.selection or "").strip() or f"side:{match.side_index}"
    earliest = ledger.get_earliest_prematch_odds(game_id=game_id, side_key=side_key)
    if earliest is None:
        return None
    drift = round(float(match.odds) - float(earliest), 4)
    max_drift = float(settings.max_negative_drift)
    if drift >= max_drift:
        return (
            f"negative_drift {earliest:.2f} -> {match.odds:.2f} "
            f"(+{drift:.2f} >= {max_drift:.2f})"
        )
    return None


def _rejected_side_key(match: MatchCandidate) -> tuple[str, str]:
    return (match_key_for(match), (match.selection or "").strip().lower())


def enrich_outside_sweet_spot_rejects(
    rejected: Sequence[Any],
    *,
    settings: Settings,
    ledger: Optional[Ledger] = None,
    h2h_client: Optional[H2HClient] = None,
) -> list[RejectedItem]:
    """
    Forensic-only enrichment for outside-sweet-spot rejects.

    Evaluates the same non-odds gates used for CLEAN legs (session sweep, drift,
    H2H dominance / quality, same-day form) and attaches summaries / a
    ``clean_outside_sweet_spot`` badge flag. Never promotes legs into
    ``clean_legs`` or accas. Skips work when ``h2h_client`` is None (tests /
    H2H disabled) so we do not invent a clean forensic label.
    """
    items = [normalize_rejected_item(item) for item in rejected]
    if h2h_client is None:
        return items

    outside_idxs = [
        i for i, item in enumerate(items) if is_outside_sweet_spot_reason(item.reason)
    ]
    if not outside_idxs:
        return items

    outside_matches = [items[i].match for i in outside_idxs]
    odds_reason_by_side = {
        _rejected_side_key(items[i].match): items[i].reason for i in outside_idxs
    }
    outcome: dict[tuple[str, str], RejectedItem] = {}

    def _odds_reason_for(match: MatchCandidate) -> str:
        return odds_reason_by_side.get(
            _rejected_side_key(match), "outside sweet spot"
        )

    # Session sweep veto (same hard gate as the betting path).
    if ledger is not None:
        session_ok, session_rej = apply_session_learning(
            outside_matches,
            ledger,
            chase_same_day_streaks=settings.chase_same_day_streaks,
        )
        for match, sess_reason in session_rej:
            outcome[_rejected_side_key(match)] = as_rejected(
                match,
                _odds_reason_for(match),
                form_note=sess_reason,
                non_odds_reason=sess_reason,
                clean_outside_sweet_spot=False,
            )
        candidates = list(session_ok)
    else:
        candidates = list(outside_matches)

    # Read-only drift check against any earlier observed price.
    drift_ok: list[MatchCandidate] = []
    for match in candidates:
        drift_reason = forensic_negative_drift_reason(match, settings, ledger)
        if drift_reason:
            outcome[_rejected_side_key(match)] = as_rejected(
                match,
                _odds_reason_for(match),
                non_odds_reason=drift_reason,
                clean_outside_sweet_spot=False,
            )
            continue
        drift_ok.append(match)

    # Reuse verify_legs_h2h so forensic gates stay identical to CLEAN evaluation.
    # Fixture H2H lookups hit the same in-memory cache as the betting path.
    forensic_clean, forensic_rej, forensic_watch = verify_legs_h2h(
        drift_ok, h2h_client, ledger, settings=settings
    )

    for leg in forensic_clean:
        outcome[_rejected_side_key(leg.match)] = as_rejected(
            leg.match,
            _odds_reason_for(leg.match),
            same_day_wins=leg.same_day_wins,
            same_day_losses=leg.same_day_losses,
            same_day_net=leg.same_day_net,
            same_day_status=leg.same_day_status,
            opp_same_day_wins=leg.opp_same_day_wins,
            opp_same_day_losses=leg.opp_same_day_losses,
            opp_same_day_net=leg.opp_same_day_net,
            opp_same_day_status=leg.opp_same_day_status,
            fade_cold_opp=leg.fade_cold_opp,
            h2h_note=leg.reason,
            h2h_win_rate=leg.h2h_win_rate,
            h2h_meetings=leg.h2h_meetings,
            form_note=leg.form_note,
            non_odds_reason="",
            clean_outside_sweet_spot=True,
        )

    for item in forensic_rej:
        rej = normalize_rejected_item(item)
        outcome[_rejected_side_key(rej.match)] = as_rejected(
            rej.match,
            _odds_reason_for(rej.match),
            same_day_wins=rej.same_day_wins,
            same_day_losses=rej.same_day_losses,
            same_day_net=rej.same_day_net,
            same_day_status=rej.same_day_status,
            opp_same_day_wins=rej.opp_same_day_wins,
            opp_same_day_losses=rej.opp_same_day_losses,
            opp_same_day_net=rej.opp_same_day_net,
            opp_same_day_status=rej.opp_same_day_status,
            fade_cold_opp=rej.fade_cold_opp,
            h2h_note=rej.h2h_note or rej.reason,
            h2h_win_rate=rej.h2h_win_rate,
            h2h_meetings=rej.h2h_meetings,
            form_note=rej.form_note,
            non_odds_reason=rej.reason,
            clean_outside_sweet_spot=False,
        )

    for watch in forensic_watch:
        outcome[_rejected_side_key(watch.match)] = as_rejected(
            watch.match,
            _odds_reason_for(watch.match),
            opp_same_day_wins=watch.opp_same_day_wins,
            opp_same_day_losses=watch.opp_same_day_losses,
            opp_same_day_net=watch.opp_same_day_net,
            fade_cold_opp=watch.fade_cold_opp,
            h2h_note=watch.reason,
            h2h_win_rate=watch.h2h_win_rate,
            h2h_meetings=watch.h2h_meetings,
            form_note=watch.form_note,
            non_odds_reason=watch.reason,
            clean_outside_sweet_spot=False,
        )

    out: list[RejectedItem] = []
    for i, item in enumerate(items):
        if i in outside_idxs:
            key = _rejected_side_key(item.match)
            out.append(outcome.get(key, item))
        else:
            out.append(item)
    return out


def serialize_rejected_dict(
    item: Any,
    *,
    odds_as_string: bool = True,
) -> dict[str, Any]:
    """API / ledger JSON shape for a rejected side (incl. forensic enrichment)."""
    rej = normalize_rejected_item(item)
    m = rej.match
    odds_val: Any = f"{m.odds:.2f}" if odds_as_string else round(float(m.odds), 2)
    return {
        "match_id": m.match_id,
        "match": f"{m.player_a} vs {m.player_b}",
        "selection": m.selection,
        "odds": odds_val,
        "start_time": m.start_time,
        "reason": rej.reason,
        "clean_outside_sweet_spot": bool(rej.clean_outside_sweet_spot),
        "h2h_note": rej.h2h_note or "",
        "h2h_win_rate": rej.h2h_win_rate,
        "h2h_meetings": int(rej.h2h_meetings or 0),
        "form_note": rej.form_note or "",
        "non_odds_reason": rej.non_odds_reason or "",
        "same_day_wins": rej.same_day_wins,
        "same_day_losses": rej.same_day_losses,
        "same_day_net": rej.same_day_net,
        "opp_same_day_wins": rej.opp_same_day_wins,
        "opp_same_day_losses": rej.opp_same_day_losses,
        "opp_same_day_net": rej.opp_same_day_net,
        "fade_cold_opp": bool(rej.fade_cold_opp),
    }


def normalize_rejected_item(item: Any) -> RejectedItem:
    """Accept RejectedItem or legacy ``(match, reason)`` tuple."""
    if isinstance(item, RejectedItem):
        return item
    if isinstance(item, tuple) and len(item) >= 2:
        return RejectedItem(match=item[0], reason=str(item[1]))
    raise TypeError(f"unsupported rejected item: {type(item)!r}")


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


def _side_rank(
    leg: CleanLeg,
    *,
    hot_net_min: int = 2,
    fade_net_max: int = -2,
) -> tuple:
    """
    Higher is better: form signals (hot + fade cold opp), strong H2H, win rate,
    then lower odds.

    Same-day net >= hot_net_min and fade_cold_opp (opp net <= fade_net_max) are
    soft ranking preferences only — never hard requirements. Double-signal
    (own hot + fade cold opp) ranks above a single signal.
    """
    wr = leg.h2h_win_rate if leg.h2h_win_rate is not None else -1.0
    meetings = leg.h2h_meetings
    strong = 1 if leg.h2h_strong else 0
    hot = (
        1
        if leg.same_day_net is not None and leg.same_day_net >= hot_net_min
        else 0
    )
    fade = (
        1
        if leg.fade_cold_opp
        or (
            leg.opp_same_day_net is not None
            and leg.opp_same_day_net <= fade_net_max
        )
        else 0
    )
    # Prefer more form signals; then higher win rate; tie-break by lower odds.
    return (hot + fade, strong, wr, meetings, -leg.odds)


def select_sides_after_h2h(
    clean: Sequence[CleanLeg],
    *,
    hot_net_min: int = 2,
    fade_net_max: int = -2,
) -> tuple[list[CleanLeg], list[RejectedItem]]:
    """
    Keep at most ONE qualifying side per fixture AFTER H2H evaluation.

    When both Home and Away cleared sweet-spot + H2H checks, prefer same-day
    form signals (hot / fade cold opp) then higher H2H win rate; tie-break by
    lower odds. The non-selected side is recorded in ``rejected``.
    """
    best: dict[str, CleanLeg] = {}
    discarded: list[RejectedItem] = []
    for leg in clean:
        key = leg.match_key
        prev = best.get(key)
        if prev is None:
            best[key] = leg
            continue
        if _side_rank(
            leg, hot_net_min=hot_net_min, fade_net_max=fade_net_max
        ) > _side_rank(
            prev, hot_net_min=hot_net_min, fade_net_max=fade_net_max
        ):
            wr = leg.h2h_win_rate
            wr_txt = f"{wr:.0%}" if wr is not None else "n/a"
            discarded.append(
                as_rejected(
                    prev.match,
                    (
                        f"same-match side skipped after H2H "
                        f"(kept {leg.selection} @ {leg.odds:.2f}, "
                        f"H2H {wr_txt} over {leg.h2h_meetings})"
                    ),
                    same_day_wins=prev.same_day_wins,
                    same_day_losses=prev.same_day_losses,
                    same_day_net=prev.same_day_net,
                    same_day_status=prev.same_day_status,
                    opp_same_day_wins=prev.opp_same_day_wins,
                    opp_same_day_losses=prev.opp_same_day_losses,
                    opp_same_day_net=prev.opp_same_day_net,
                    opp_same_day_status=prev.opp_same_day_status,
                    fade_cold_opp=prev.fade_cold_opp,
                )
            )
            best[key] = leg
        else:
            wr = prev.h2h_win_rate
            wr_txt = f"{wr:.0%}" if wr is not None else "n/a"
            discarded.append(
                as_rejected(
                    leg.match,
                    (
                        f"same-match side skipped after H2H "
                        f"(kept {prev.selection} @ {prev.odds:.2f}, "
                        f"H2H {wr_txt} over {prev.h2h_meetings})"
                    ),
                    same_day_wins=leg.same_day_wins,
                    same_day_losses=leg.same_day_losses,
                    same_day_net=leg.same_day_net,
                    same_day_status=leg.same_day_status,
                    opp_same_day_wins=leg.opp_same_day_wins,
                    opp_same_day_losses=leg.opp_same_day_losses,
                    opp_same_day_net=leg.opp_same_day_net,
                    opp_same_day_status=leg.opp_same_day_status,
                    fade_cold_opp=leg.fade_cold_opp,
                )
            )
    return list(best.values()), discarded


def dedupe_rejected(
    rejected: Sequence[Any],
) -> list[RejectedItem]:
    """
    Each rejected *side* appears once (by match key + selection + reason).

    Must NOT collapse Home and Away of the same fixture — Side 2 diagnostics
    (e.g. Mucha @ 1.54 inside the sweet spot while Pyrek @ 2.20 is outside)
    have to remain visible in ``/api/scan/result``.

    Accepts ``RejectedItem`` or legacy ``(match, reason)`` tuples.
    """
    seen: set[tuple[str, str, str]] = set()
    out: list[RejectedItem] = []
    for item in rejected:
        rej = normalize_rejected_item(item)
        selection = (rej.match.selection or "").strip().lower()
        key = (match_key_for(rej.match), selection, rej.reason)
        if key in seen:
            continue
        seen.add(key)
        out.append(rej)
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
) -> tuple[list[CleanLeg], list[RejectedItem], list[WatchItem]]:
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
    - Not first match of the day (verified same-day 0-0)
    - Same-day net not ≤ ``same_day_net_veto_max`` (default -2)
    - No same-day H2H loss to this exact opponent
    - Extended recent floor (last ``h2h_lookback`` ≥ ``h2h_extended_min_win_rate``)
    - All-time H2H floor (when meetings ≥ ``all_time_h2h_min_meetings``)
    - Recent set-dominance / 3-2 decider guard when scorelines exist
    - Not a stale recent run vs soft all-time WR
    - Not vetoed earlier by a same-day 0–3 sweep

    Soft ranking (never a hard veto):
    - Same-day net ≥ +2 (hot form)
    - Opponent same-day net ≤ ``fade_cold_opp_net_max`` (fade cold opp)

    Coin-flip / weak / sub-threshold verified H2H is watch-listed only —
    never appended to ``clean`` and never used in acca construction or the
    combined clean-legs odds product.
    Adverse verified H2H + cold session form → hard reject.
    Strong H2H vs cold form → clean with optional ``watch_reason`` advisory
    (never duplicated onto ``watch_list``).
    """
    clean: list[CleanLeg] = []
    rejected: list[RejectedItem] = []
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
    same_day_net_veto = (
        settings.same_day_net_veto_max if settings else -2
    )
    same_day_fail_closed = (
        settings.same_day_form_fail_closed if settings else True
    )
    fade_net_max = (
        settings.fade_cold_opp_net_max if settings else -2
    )
    # Apply same-day form hard vetoes only when an H2H/PongData client is wired
    # (unit tests with h2h_client=None skip, matching H2H fail-closed policy).
    apply_same_day_form = h2h_client is not None
    strategy_profile = normalize_strategy_profile(getattr(settings, "strategy_profile", "alpha"))

    for c in candidates:
        report: Optional[H2HReport] = None
        if h2h_client is not None:
            report = h2h_client.verify(c.player_a, c.player_b, selection=c.selection)

        penalty = 0.0
        form_note = ""
        same_day: Optional[SameDayForm] = None
        opp_form: Optional[SameDayForm] = None
        if apply_same_day_form:
            same_day = resolve_same_day_form(
                c.selection, ledger=ledger, h2h_client=h2h_client
            )
            opp_name = opponent_name_for(c)
            if opp_name:
                opp_form = resolve_same_day_form(
                    opp_name, ledger=ledger, h2h_client=h2h_client
                )

        same_day_wins = same_day.wins if same_day and same_day.verified else None
        same_day_losses = (
            same_day.losses if same_day and same_day.verified else None
        )
        same_day_net = same_day.net if same_day and same_day.verified else None
        same_day_status = (
            same_day.status
            if same_day is not None
            else ("skipped" if not apply_same_day_form else "unknown")
        )
        opp_same_day_wins = (
            opp_form.wins if opp_form and opp_form.verified else None
        )
        opp_same_day_losses = (
            opp_form.losses if opp_form and opp_form.verified else None
        )
        opp_same_day_net = (
            opp_form.net if opp_form and opp_form.verified else None
        )
        opp_same_day_status = (
            opp_form.status
            if opp_form is not None
            else ("skipped" if not apply_same_day_form else "unknown")
        )

        fade_cold = fade_cold_opp_flag(opp_form, fade_net_max=fade_net_max)

        def _rej(reason: str) -> RejectedItem:
            return as_rejected(
                c,
                reason,
                same_day_wins=same_day_wins,
                same_day_losses=same_day_losses,
                same_day_net=same_day_net,
                same_day_status=same_day_status,
                opp_same_day_wins=opp_same_day_wins,
                opp_same_day_losses=opp_same_day_losses,
                opp_same_day_net=opp_same_day_net,
                opp_same_day_status=opp_same_day_status,
                fade_cold_opp=fade_cold,
            )

        # Beta/Gamma/Delta add deliberately narrow hard vetoes. Alpha is unchanged.
        # Delta uses the same opponent-form rules as Gamma (net must be <= -1).
        if strategy_profile in OPPONENT_FORM_PROFILES:
            if opp_same_day_net is None:
                if same_day_fail_closed:
                    rejected.append(_rej(f"opponent same-day form unavailable [{strategy_profile}]"))
                    continue
            elif (
                (strategy_profile == "beta" and opp_same_day_net >= 1)
                or (
                    strategy_profile in NEGATIVE_OPPONENT_FORM_PROFILES
                    and opp_same_day_net >= 0
                )
            ):
                rejected.append(
                    _rej(
                        (
                            f"opponent in-form same-day (net +{opp_same_day_net} > 0) [beta]"
                            if strategy_profile == "beta"
                            else (
                                f"opponent not negative same-day "
                                f"(net {opp_same_day_net:+d} > -1) [{strategy_profile}]"
                            )
                        )
                    )
                )
                continue

        if ledger is not None:
            penalty = ledger.session_penalty_weight(c.selection)
            flags = ledger.get_player_flags(c.selection)
            if any(f.flag == "swept_0_3" for f in flags):
                form_note = "swept 0-3 earlier today"
            elif any(f.flag == "cold" for f in flags):
                form_note = "cold/collapsing same-day form"
            elif same_day is not None and same_day.verified and same_day.net >= 2:
                form_note = (
                    f"same-day hot {same_day.wins}W-{same_day.losses}L "
                    f"(soft ranking preference)"
                )
            elif any(f.flag == "hot" for f in flags):
                form_note = "same-day hot (ranking preference only)"
            elif same_day is not None and same_day.verified:
                form_note = (
                    f"same-day form {same_day.wins}W-{same_day.losses}L "
                    f"(net {same_day.net:+d})"
                )
        elif same_day is not None and same_day.verified and same_day.net >= 2:
            form_note = (
                f"same-day hot {same_day.wins}W-{same_day.losses}L "
                f"(soft ranking preference)"
            )
        elif same_day is not None and same_day.verified:
            form_note = (
                f"same-day form {same_day.wins}W-{same_day.losses}L "
                f"(net {same_day.net:+d})"
            )

        if fade_cold and opp_form is not None and opp_form.verified:
            fade_txt = fade_cold_opp_note(opp_form)
            form_note = f"{form_note} · {fade_txt}" if form_note else fade_txt

        # No H2H client → skip verification (tests / explicit disable).
        if h2h_client is None:
            clean.append(
                CleanLeg(
                    match=c,
                    h2h=None,
                    reason="H2H skipped (no client)",
                    session_penalty=penalty,
                    form_note=form_note,
                    same_day_wins=same_day_wins,
                    same_day_losses=same_day_losses,
                    same_day_net=same_day_net,
                    same_day_status=same_day_status,
                    opp_same_day_wins=opp_same_day_wins,
                    opp_same_day_losses=opp_same_day_losses,
                    opp_same_day_net=opp_same_day_net,
                    opp_same_day_status=opp_same_day_status,
                    fade_cold_opp=fade_cold,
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
            rejected.append(_rej(f"H2H fail-closed: {detail}"))
            continue

        # Hard same-day form vetoes (first match / cold net / unverifiable).
        # Only when a form record exists (ledger cache or PongData fetch).
        # Missing provider (unit-test FakeH2H) skips these gates.
        # Fade-cold-opp is NEVER a hard veto — own-player cold form only.
        if same_day is not None:
            form_veto = same_day_form_veto_reason(
                same_day,
                net_veto_max=same_day_net_veto,
                fail_closed=same_day_fail_closed,
            )
            if form_veto:
                rejected.append(_rej(form_veto))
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
                _rej(
                    f"H2H adverse ({wins}W-{losses}L, {win_rate:.0%}) + cold/swept session form"
                )
            )
            continue

        # Legacy soft reject: losses > wins with cold form (thin samples too)
        if losses > wins and penalty >= 1.5:
            rejected.append(
                _rej(
                    f"H2H adverse ({wins}W-{losses}L) + cold/swept session form"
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
                    opp_same_day_wins=opp_same_day_wins,
                    opp_same_day_losses=opp_same_day_losses,
                    opp_same_day_net=opp_same_day_net,
                    fade_cold_opp=fade_cold,
                )
            )
            continue

        # Same-day H2H reversal: lost to this opponent earlier today → hard veto
        # (fires before other quality gates so Kotwica-style rematches never clean).
        same_day_reason = same_day_h2h_loss_reason(report, c.selection)
        if same_day_reason:
            rejected.append(_rej(same_day_reason))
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
            rejected.append(_rej(floor_reason))
            continue

        extended_reason = extended_h2h_floor_reason(
            report,
            c.selection,
            window=extended_window,
            min_win_rate=extended_min_wr,
        )
        if extended_reason:
            rejected.append(_rej(extended_reason))
            continue

        set_reason = recent_set_dominance_reason(
            report,
            c.selection,
            max_decider_win_share=max_decider_share,
            min_decider_wins_sample=min_decider_sample,
            min_set_win_rate=min_set_wr,
        )
        if set_reason:
            rejected.append(_rej(set_reason))
            continue

        stale_reason = stale_recent_h2h_reason(
            report,
            c.selection,
            max_stale_days=max_stale_days,
            min_all_time_win_rate=stale_min_all_time_wr,
        )
        if stale_reason:
            rejected.append(_rej(stale_reason))
            continue

        # Advisory only — never duplicate a clean leg onto watch_list.
        watch_reason = ""
        if penalty >= 1.5:
            watch_reason = (
                f"Lopsided H2H ({wins}W-{losses}L, {win_rate:.0%}) vs cold same-day form"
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
                same_day_wins=same_day_wins,
                same_day_losses=same_day_losses,
                same_day_net=same_day_net,
                same_day_status=same_day_status,
                opp_same_day_wins=opp_same_day_wins,
                opp_same_day_losses=opp_same_day_losses,
                opp_same_day_net=opp_same_day_net,
                opp_same_day_status=opp_same_day_status,
                fade_cold_opp=fade_cold,
            )
        )
    return clean, rejected, watch


def _combo_has_stretch_coin_flip(combo: Sequence[CleanLeg]) -> bool:
    """True when a 3+ fold is being padded with a coin-flip H2H leg."""
    if len(combo) < 3:
        return False
    return any(leg.h2h_coin_flip for leg in combo)


def _score_subset(
    combo: Sequence[CleanLeg],
    *,
    min_odds: float,
    preferred_odds: float,
    prefer_two_folds: bool,
    hot_net_min: int = 2,
    fade_net_max: int = -2,
) -> Optional[tuple]:
    """Return ranking score for a combo, or None if it does not clear min_odds."""
    total = product_odds([leg.odds for leg in combo])
    size = len(combo)
    if total < min_odds:
        return None
    stretch_coin = _combo_has_stretch_coin_flip(combo)
    if prefer_two_folds and stretch_coin:
        return None
    if total >= preferred_odds:
        tier = 2
        distance = total - preferred_odds
    else:
        tier = 1
        distance = total - min_odds
    penalty = sum(leg.session_penalty for leg in combo)
    strong_count = sum(1 for leg in combo if leg.h2h_strong)
    hot_count = sum(
        1
        for leg in combo
        if leg.same_day_net is not None and leg.same_day_net >= hot_net_min
    )
    fade_count = sum(
        1
        for leg in combo
        if leg.fade_cold_opp
        or (
            leg.opp_same_day_net is not None
            and leg.opp_same_day_net <= fade_net_max
        )
    )
    # Combined soft form signals (hot + fade); double-signal legs contribute 2.
    form_signal_count = hot_count + fade_count
    two_fold_ok = 1 if (prefer_two_folds and size == 2) else 0
    avoid_stretch = 0 if stretch_coin else 1
    return (
        avoid_stretch,
        two_fold_ok,
        tier if not (prefer_two_folds and size == 2) else max(tier, 2),
        -size,
        form_signal_count,
        -distance,
        strong_count,
        -penalty,
    )


def _best_subset(
    legs: Sequence[CleanLeg],
    *,
    min_odds: float,
    preferred_odds: float,
    min_legs: int = 2,
    max_legs: int = 3,
    prefer_two_folds: bool = True,
    hot_net_min: int = 2,
    fade_net_max: int = -2,
) -> Optional[list[CleanLeg]]:
    """
    Find a subset of distinct legs with product odds in target band.

    When ``prefer_two_folds`` is True, try clean 2-folds that clear
    ``min_odds`` first; only fall back to 3-folds when no 2-leg combo works.
    Never pad with a coin-flip 3rd leg under that policy.
    """
    n = len(legs)
    if n < min_legs:
        return None

    def _search(size_cap: int) -> Optional[list[CleanLeg]]:
        best: Optional[list[CleanLeg]] = None
        best_score: tuple | None = None
        for size in range(min_legs, min(size_cap, n) + 1):
            for combo in combinations(legs, size):
                if _combo_has_duplicate_matches(combo):
                    continue
                score = _score_subset(
                    combo,
                    min_odds=min_odds,
                    preferred_odds=preferred_odds,
                    prefer_two_folds=prefer_two_folds,
                    hot_net_min=hot_net_min,
                    fade_net_max=fade_net_max,
                )
                if score is None:
                    continue
                if best_score is None or score > best_score:
                    best = list(combo)
                    best_score = score
        return best

    if prefer_two_folds:
        two = _search(2)
        if two is not None:
            return two
        # Only stretch to 3+ when no clean 2-fold clears min_odds.
        return _search(max_legs)
    return _search(max_legs)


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
    Each acca is sized independently (stake_share=1.0) from current balance.
    """
    remaining = sorted(clean_legs, key=lambda leg: leg.odds)
    tickets: list[AccaTicket] = []
    max_legs = max(2, int(settings.max_acca_legs))
    hot_net_min = int(getattr(settings, "same_day_hot_net_min", 2))
    fade_net_max = int(getattr(settings, "fade_cold_opp_net_max", -2))
    used_match_keys: set[str] = set()

    while len(remaining) >= 2:
        subset = _best_subset(
            remaining,
            min_odds=settings.min_acca_odds,
            preferred_odds=settings.preferred_acca_odds,
            max_legs=max_legs,
            prefer_two_folds=settings.prefer_two_folds,
            hot_net_min=hot_net_min,
            fade_net_max=fade_net_max,
        )
        if not subset:
            break
        # Belt-and-suspenders: never allow two sides of one match in a ticket.
        if _combo_has_duplicate_matches(subset):
            # Drop the extra side(s) and retry with remaining unique keys only.
            remaining = _unique_match_legs(
                remaining, hot_net_min=hot_net_min, fade_net_max=fade_net_max
            )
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
            hot_net_min=hot_net_min,
            fade_net_max=fade_net_max,
        )
        if not peek:
            break

    if not tickets:
        return []

    # Each acca is sized independently from current balance (share=1.0).
    for i, ticket in enumerate(tickets):
        ticket.stake_share = 1.0
        ticket.bet_type = BET_TYPE_ACCA
        ticket.label = f"acca-{i + 1}-of-{len(tickets)}"
        ticket.ensure_tournament_tag()
    return tickets


def build_clean_singles(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
) -> list[AccaTicket]:
    """One single ticket per clean placeable leg (full stake_pct each)."""
    if not bool(getattr(settings, "place_clean_singles", True)):
        return []
    tickets: list[AccaTicket] = []
    for i, leg in enumerate(clean_legs):
        ticket = AccaTicket(
            legs=[leg],
            total_odds=float(leg.odds),
            stake_share=1.0,
            label=f"single-{i + 1}-{leg.selection}",
            bet_type=BET_TYPE_SINGLE,
        )
        ticket.ensure_tournament_tag()
        tickets.append(ticket)
    return tickets


def build_session_tickets(
    clean_legs: Sequence[CleanLeg],
    settings: Settings,
) -> list[AccaTicket]:
    """
    Singles first (every clean leg), then independent accas (product ≥ min_acca_odds).

    A leg may appear in both a single and an acca. Accas never share fixtures
    with each other.
    """
    singles = build_clean_singles(clean_legs, settings)
    accas = build_independent_accas(clean_legs, settings)
    return list(singles) + list(accas)


def _unique_match_legs(
    legs: Sequence[CleanLeg],
    *,
    hot_net_min: int = 2,
    fade_net_max: int = -2,
) -> list[CleanLeg]:
    """Keep one CleanLeg per match_key (prefer form signals / stronger H2H / lower odds)."""
    best: dict[str, CleanLeg] = {}
    for leg in legs:
        key = leg.match_key
        prev = best.get(key)
        if prev is None:
            best[key] = leg
            continue
        if _side_rank(
            leg, hot_net_min=hot_net_min, fade_net_max=fade_net_max
        ) > _side_rank(
            prev, hot_net_min=hot_net_min, fade_net_max=fade_net_max
        ):
            best[key] = leg
    return list(best.values())


def serialize_evaluated_legs(result: StrategyResult) -> list[dict]:
    """
    Flatten clean + rejected (+ watch) legs for forensic SQLite logging.

    Includes SportyBet scan odds, same-day W–L/net (own + opponent),
    fade_cold_opp, H2H summary, match ids, and kickoff time so passed/vetoed
    legs can be backtested later.
    """
    rows: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(
        match: MatchCandidate,
        *,
        status: str,
        rejection_reason: Optional[str] = None,
        h2h_summary: str = "",
        h2h_win_rate: Optional[float] = None,
        h2h_meetings: Optional[int] = None,
        same_day_wins: Optional[int] = None,
        same_day_losses: Optional[int] = None,
        same_day_net: Optional[int] = None,
        same_day_status: str = "",
        opp_same_day_wins: Optional[int] = None,
        opp_same_day_losses: Optional[int] = None,
        opp_same_day_net: Optional[int] = None,
        opp_same_day_status: str = "",
        fade_cold_opp: bool = False,
        form_note: str = "",
        non_odds_reason: str = "",
        clean_outside_sweet_spot: bool = False,
    ) -> None:
        key = (match_key_for(match), (match.selection or "").lower(), status)
        if key in seen:
            return
        seen.add(key)
        rows.append(
            {
                "match_id": match.match_id,
                "game_id": match.game_id,
                "player_a": match.player_a,
                "player_b": match.player_b,
                "selection": match.selection,
                "side_index": match.side_index,
                "start_time": match.start_time,
                "scan_odds": round(float(match.odds), 4),
                "odds": round(float(match.odds), 4),
                "status": status,
                "rejection_reason": rejection_reason,
                "h2h_summary": h2h_summary,
                "h2h_win_rate": h2h_win_rate,
                "h2h_meetings": h2h_meetings,
                "same_day_wins": same_day_wins,
                "same_day_losses": same_day_losses,
                "same_day_net": same_day_net,
                "same_day_status": same_day_status,
                "opp_same_day_wins": opp_same_day_wins,
                "opp_same_day_losses": opp_same_day_losses,
                "opp_same_day_net": opp_same_day_net,
                "opp_same_day_status": opp_same_day_status,
                "fade_cold_opp": 1 if fade_cold_opp else 0,
                "form_note": form_note,
                "non_odds_reason": non_odds_reason,
                "clean_outside_sweet_spot": 1 if clean_outside_sweet_spot else 0,
                "tournament_id": getattr(match, "tournament_id", "") or "",
                "tournament_name": getattr(match, "tournament_name", "") or "",
            }
        )

    for leg in result.clean_legs:
        _add(
            leg.match,
            status="clean",
            h2h_summary=leg.reason,
            h2h_win_rate=leg.h2h_win_rate,
            h2h_meetings=leg.h2h_meetings,
            same_day_wins=leg.same_day_wins,
            same_day_losses=leg.same_day_losses,
            same_day_net=leg.same_day_net,
            same_day_status=leg.same_day_status,
            opp_same_day_wins=leg.opp_same_day_wins,
            opp_same_day_losses=leg.opp_same_day_losses,
            opp_same_day_net=leg.opp_same_day_net,
            opp_same_day_status=leg.opp_same_day_status,
            fade_cold_opp=leg.fade_cold_opp,
        )
    for item in result.rejected:
        rej = normalize_rejected_item(item)
        _add(
            rej.match,
            status="rejected",
            rejection_reason=rej.reason,
            h2h_summary=rej.h2h_note or rej.non_odds_reason or "",
            h2h_win_rate=rej.h2h_win_rate,
            h2h_meetings=rej.h2h_meetings or None,
            same_day_wins=rej.same_day_wins,
            same_day_losses=rej.same_day_losses,
            same_day_net=rej.same_day_net,
            same_day_status=rej.same_day_status,
            opp_same_day_wins=rej.opp_same_day_wins,
            opp_same_day_losses=rej.opp_same_day_losses,
            opp_same_day_net=rej.opp_same_day_net,
            opp_same_day_status=rej.opp_same_day_status,
            fade_cold_opp=rej.fade_cold_opp,
            form_note=rej.form_note,
            non_odds_reason=rej.non_odds_reason,
            clean_outside_sweet_spot=bool(rej.clean_outside_sweet_spot),
        )
    for item in result.watch_list:
        _add(
            item.match,
            status="watch",
            rejection_reason=item.reason,
            h2h_summary=item.reason,
            h2h_win_rate=item.h2h_win_rate,
            h2h_meetings=item.h2h_meetings,
            opp_same_day_wins=item.opp_same_day_wins,
            opp_same_day_losses=item.opp_same_day_losses,
            opp_same_day_net=item.opp_same_day_net,
            fade_cold_opp=item.fade_cold_opp,
        )
    return rows


def evaluate_window(
    candidates: Sequence[MatchCandidate],
    settings: Settings,
    *,
    ledger: Optional[Ledger] = None,
    h2h_client: Optional[H2HClient] = None,
) -> StrategyResult:
    """Full selection pipeline for one scrape window."""
    rejected: list = []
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
    # Odds-band rejects stay out of clean_legs / accas. Enrich outside-sweet-spot
    # rows forensically AFTER the betting H2H pass so fixture caches are warm.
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

    hot_net_min = int(getattr(settings, "same_day_hot_net_min", 2))
    fade_net_max = int(getattr(settings, "fade_cold_opp_net_max", -2))
    clean, side_rej = select_sides_after_h2h(
        clean, hot_net_min=hot_net_min, fade_net_max=fade_net_max
    )
    rejected.extend(side_rej)
    rejected = dedupe_rejected(rejected)
    # Display-only: label outside-sweet-spot rejects that would otherwise be CLEAN.
    rejected = enrich_outside_sweet_spot_rejects(
        rejected,
        settings=settings,
        ledger=ledger,
        h2h_client=h2h_client,
    )

    place_singles = bool(getattr(settings, "place_clean_singles", True))
    if not clean:
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
            reason="No clean legs qualify",
        )
    if not place_singles and len(clean) < 2:
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
            reason="Fewer than 2 clean legs qualify",
        )

    # Kickoff buffer: do not build booking/placement tickets from legs that
    # start within min_minutes_to_start_for_placement of now.
    from tt_elite_bot.placement import filter_legs_ready_for_placement

    placeable = filter_legs_ready_for_placement(clean, settings)
    if not placeable:
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
            reason=(
                f"No clean legs outside the "
                f"{int(getattr(settings, 'min_minutes_to_start_for_placement', 2) or 2)}"
                f"-minute kickoff buffer "
                f"(0 placeable of {len(clean)} clean)"
            ),
        )
    if not place_singles and len(placeable) < 2:
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
            reason=(
                f"Fewer than 2 clean legs outside the "
                f"{int(getattr(settings, 'min_minutes_to_start_for_placement', 2) or 2)}"
                f"-minute kickoff buffer "
                f"({len(placeable)} placeable of {len(clean)} clean)"
            ),
        )

    tickets = build_session_tickets(placeable, settings)
    if not tickets:
        combined = product_odds([leg.odds for leg in placeable]) if placeable else 0.0
        return StrategyResult(
            status="PASS",
            clean_legs=clean,
            rejected=rejected,
            watch_list=watch_list,
            reason=(
                f"No singles/accas from {len(placeable)} placeable clean legs "
                f"(combined={combined:.2f}, min_acca={settings.min_acca_odds:.2f})"
            ),
        )

    n_singles = sum(1 for t in tickets if t.is_single)
    n_accas = len(tickets) - n_singles
    return StrategyResult(
        status="QUALIFY",
        tickets=tickets,
        clean_legs=clean,
        rejected=rejected,
        watch_list=watch_list,
        reason=(
            f"{n_singles} single(s) + {n_accas} acca(s) from {len(clean)} clean legs"
        ),
    )
