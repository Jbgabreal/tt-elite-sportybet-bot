"""Application settings loaded from environment / .env."""

from __future__ import annotations

from enum import Enum
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tt_elite_bot.tournaments import (
    DEFAULT_TOURNAMENT_IDS,
    parse_tournament_ids,
    tournament_listing_url,
)


def parse_telegram_forward_chat_ids(raw: object) -> list[str]:
    """
    Parse comma-/space-separated Telegram chat ids (strings; keep leading '-').

    Empty / missing → []. Duplicates removed; order preserved.
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw]
    else:
        text = str(raw).strip()
        if not text:
            return []
        parts = [
            p.strip()
            for p in text.replace(";", ",").replace("|", ",").split(",")
            if p.strip()
        ]
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        # Allow " -5527750734 " and integer-like values; reject blanks.
        if not part or part in seen:
            continue
        # Drop accidental whitespace inside tokens.
        cleaned = part.replace(" ", "")
        if not cleaned:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


class ExecutionMode(str, Enum):
    DRY_RUN = "dry_run"
    LIVE = "live"


class Settings(BaseSettings):
    strategy_profile: str = "alpha"
    # Delta (Model A) full-loss-recovery base increment (₦). Per-customer
    # overrides live in ledger meta ``delta_base_target_ngn``.
    delta_base_target_ngn: float = 2500.0
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Extra Telegram chats for successful live placements only (comma-separated;
    # group ids are negative, e.g. -5527750734). Empty = no forwarding.
    telegram_forward_chat_ids: list[str] = Field(default_factory=list)
    # Alert when a scan finds new clean legs (even on PASS / no ticket).
    telegram_clean_leg_alerts: bool = True
    # Long-poll /scan /status /help while the local dashboard is running.
    telegram_commands_enabled: bool = True

    mode: ExecutionMode = ExecutionMode.DRY_RUN

    # Comma-separated via TOURNAMENT_IDS env (default: TT Elite + International TT Cup).
    tournament_ids: list[str] = Field(
        default_factory=lambda: list(DEFAULT_TOURNAMENT_IDS)
    )
    sportybet_url: str = Field(
        default_factory=lambda: tournament_listing_url(DEFAULT_TOURNAMENT_IDS[0])
    )

    min_leg_odds: float = 1.45
    max_leg_odds: float = 1.99
    banned_short_odds: float = 1.35
    # Mid-band exclusion (legacy 1.67–1.79 trap). Disabled when min > max.
    # Forensic audit v2: reopen continuous 1.45–1.99; keep fields for
    # backward-compatible settings JSON / env overrides.
    excluded_odds_min: float = 0.0
    excluded_odds_max: float = -1.0
    # Sharp-money warning: reject if current odds drifted upward by this
    # much vs the earliest pre-match price observed for (game_id, side).
    max_negative_drift: float = 0.08
    # Acca floor: combined odds must clear this (default 2.00 replaces 3.00+).
    min_acca_odds: float = 2.00
    preferred_acca_odds: float = 4.00

    # Prefer clean 2-folds (≥ min_acca_odds) over stretching to a 3rd coin-flip
    # leg just to chase preferred_acca_odds. When True, 3-folds are only used
    # if no 2-leg combo clears min_acca_odds.
    prefer_two_folds: bool = True
    max_acca_legs: int = 3
    # Place every clean leg as its own single (in addition to accas).
    place_clean_singles: bool = True

    # Real recent H2H separation required for clean_legs / accas:
    # ≥65% win rate across at least 4 meetings. Below that → watch_list only.
    # Prefer the recent window (last N meetings) over stale all-time H2H when
    # the source provides per-match history (e.g. pongdata List of meetings).
    h2h_min_meetings: int = 4
    h2h_strong_win_rate: float = 0.65
    h2h_recent_window: int = 10
    # Near coin-flips (< this gap from 0.50) are classified for messaging;
    # any verified H2H below h2h_strong_win_rate is excluded from clean_legs.
    h2h_coin_flip_band: float = 0.10
    # Extended recent floor (last ``h2h_lookback`` meetings): a cherry-picked
    # last-10 ≥65% run must not clean-qualify when the wider recent sample is
    # still a coin-flip / losing streak (e.g. Kotwica 7-3 last 10 but 8-7/7-8
    # over last 15). Applied only when ≥ h2h_lookback dated meetings exist.
    h2h_extended_min_win_rate: float = 0.55

    # All-time H2H floor: a ≥65% last-10 run alone must not clean-qualify a
    # career coin-flip / negative rivalry once the sample is large enough.
    # Soft 52% is intentional for healthy rivalries, but same-day H2H loss +
    # extended-window floor catch near-parity cases like Kotwica 22-19.
    all_time_h2h_min_meetings: int = 20
    min_all_time_h2h_win_rate: float = 0.52

    # Recent set-dominance / 3-2 decider guard (when real set scorelines exist).
    # Reject if ≥50% of scored recent wins were 3-2 deciders (sample ≥3 wins),
    # or if recent set win rate is below the floor when set totals are known.
    max_recent_decider_win_share: float = 0.5
    min_recent_decider_wins_sample: int = 3
    min_recent_h2h_set_win_rate: float = 0.58

    # Stale recent-run guard: old last meeting + soft all-time WR → reject.
    max_stale_h2h_days: int = 21
    stale_h2h_min_all_time_win_rate: float = 0.55

    # Same-day form: hard vetoes (first match / cold net) + soft hot ranking.
    # chase_same_day_streaks remains off — hot form is a ranking preference only.
    chase_same_day_streaks: bool = False
    # Reject when (today_wins - today_losses) <= this threshold (default -2).
    same_day_net_veto_max: int = -2
    # Soft ranking boost when same-day net >= this threshold (default +2).
    same_day_hot_net_min: int = 2
    # Soft fade signal when opponent same-day net <= this threshold (default -2).
    # Binary rank bit (same scale as hot form) — never a hard veto.
    fade_cold_opp_net_max: int = -2
    # Fail closed on unverifiable same-day form when H2H/PongData is wired.
    same_day_form_fail_closed: bool = True

    # Forensic audit v2: lower default bankroll risk while logging 100+ legs.
    stake_pct: float = 0.025
    stake_mode: str = "percentage"  # percentage | fixed
    fixed_stake_ngn: float = 0.0
    min_stake_ngn: float = 100.0
    max_stake_ngn: float = 50_000.0
    rounding_rule: str = "round_down_100"
    min_balance_ngn: float = 0.0
    floor_to_min_stake: bool = False

    max_consecutive_losses: int = 5
    # 0 / unset = unlimited bot-side daily placements (SportyBet may still cap).
    max_daily_bets: int = 0
    max_daily_loss_ngn: float = 100_000.0
    # Optional daily profit stop (0 = off). Either or both may be set.
    # Stop placing once realised day profit reaches the first configured target.
    daily_profit_target_pct: float = 0.0
    daily_profit_target_ngn: float = 0.0

    # Balance observation freshness for /api/summary (minutes since last
    # successful readable read). aging = [fresh, stale); stale = >= stale.
    balance_fresh_minutes: float = 30.0
    balance_stale_minutes: float = 60.0

    # Single-owner customer id used on new multi-user-ready tables until
    # real multi-tenant dispatch lands. Does not change live betting.
    customer_id: str = "owner"

    interval_minutes: int = 30
    headed: bool = False
    user_data_dir: Path = Path(".browser_profile")
    sqlite_path: Path = Path("data/tt_elite.db")
    artifacts_dir: Path = Path("artifacts")

    h2h_primary_base: str = "https://ogtabletennis.com/matches"
    h2h_secondary_base: str = "https://www.aiscore.com/head-to-head/table-tennis"
    h2h_tertiary_base: str = "https://scores24.live/en/table-tennis/h2h"
    # Fast plain-HTTP H2H + today's set scorelines (no Cloudflare). Preferred.
    h2h_pongdata_base: str = "https://pongdata.com"
    h2h_lookback: int = 15

    bet_history_url: str = (
        "https://www.sportybet.com/ng/my_accounts/bet_history/sport_bets"
    )

    # Ticket settlement source:
    # - sportybet_then_pongdata (default): Bet History is authoritative; PongData
    #   fills remaining open tickets / scan_legs and never overrides SportyBet
    # - sportybet: Bet History only
    # - pongdata: scorelines only (legacy)
    settlement_source: str = "sportybet_then_pongdata"

    silent_on_pass: bool = True

    # Exclude legs already present in the user's open/unsettled SportyBet bets
    # when building live auto-place combos (default on).
    skip_legs_in_open_bets: bool = True

    # Do not book/place (or alert as placeable) when kickoff is within this many
    # minutes of now. SportyBet locks Winner cells shortly before start.
    min_minutes_to_start_for_placement: int = 2

    # IANA zone for SportyBet HH:MM kickoff times as shown in the headed browser.
    # SportyBet renders start times in the machine's local zone (not Lagos).
    # Empty → detect local zone (fallback America/Toronto on Windows).
    site_timezone: str = ""

    # Configurable SportyBet Place-decline toast/error patterns (regex fragments).
    # Comma-separated via env PLACE_DECLINE_PATTERNS; empty uses built-in defaults.
    place_decline_patterns: str = (
        "already,duplicate,same selection,unavailable,suspended,"
        "not available,cannot be combined,conflict"
    )

    # Book / booking-code control labels (SportyBet NG has used both
    # "Book a Bet" and "Book Bet"). Comma-separated; matched case-insensitively
    # as whole labels inside the betslip (never Place Bet).
    book_bet_label_patterns: str = "Book Bet,Book a Bet,Booking Code,Book"
    # Labels near the 6-char code in the booking modal (for text extraction).
    booking_code_label_patterns: str = (
        "Booking Code,Book Code,Your Code,Code"
    )

    # Local dashboard defaults (also persisted via SQLite dashboard_settings).
    web_host: str = "127.0.0.1"
    web_port: int = 8000
    auto_scan_enabled: bool = False
    # Localhost owner GET fallback (env ALLOW_LOCALHOST_OWNER_FALLBACK; default ON).
    # Kept for the single-owner Windows install; disable only when tightening access.
    allow_localhost_owner_fallback: bool = True

    def decline_patterns_list(self) -> list[str]:
        raw = (self.place_decline_patterns or "").strip()
        if not raw:
            return []
        return [p.strip() for p in raw.split(",") if p.strip()]

    def book_bet_labels_list(self) -> list[str]:
        raw = (self.book_bet_label_patterns or "").strip()
        if not raw:
            return ["Book Bet", "Book a Bet", "Booking Code", "Book"]
        return [p.strip() for p in raw.split(",") if p.strip()]

    def booking_code_labels_list(self) -> list[str]:
        raw = (self.booking_code_label_patterns or "").strip()
        if not raw:
            return ["Booking Code", "Book Code", "Your Code", "Code"]
        return [p.strip() for p in raw.split(",") if p.strip()]

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("tournament_ids", mode="before")
    @classmethod
    def _normalize_tournament_ids(cls, value: object) -> list[str]:
        return parse_tournament_ids(value)

    @field_validator("telegram_forward_chat_ids", mode="before")
    @classmethod
    def _normalize_forward_chat_ids(cls, value: object) -> list[str]:
        return parse_telegram_forward_chat_ids(value)

    def tournament_ids_csv(self) -> str:
        return ",".join(self.tournament_ids or list(DEFAULT_TOURNAMENT_IDS))

    def telegram_forward_chat_ids_csv(self) -> str:
        return ",".join(self.telegram_forward_chat_ids or [])

    def ensure_dirs(self) -> None:
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    @property
    def is_live(self) -> bool:
        return self.mode == ExecutionMode.LIVE


def load_settings(**overrides: object) -> Settings:
    """Load settings, applying optional keyword overrides (useful in tests)."""
    settings = Settings(**overrides)  # type: ignore[arg-type]
    settings.ensure_dirs()
    try:
        from tt_elite_bot.notifier import configure_site_timezone

        configure_site_timezone(settings.site_timezone)
    except Exception:
        pass
    return settings
