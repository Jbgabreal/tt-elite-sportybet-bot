"""Pydantic models for the local dashboard API (never expose secrets)."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator
from tt_elite_bot.strategy_profiles import VALID_STRATEGY_PROFILES


class SessionStatusOut(BaseModel):
    status: str  # Signed In | Signed Out | Unknown
    balance_ngn: Optional[float] = None
    # Time the engine last successfully observed a readable SportyBet balance
    # (ISO 8601 UTC Z). Not a guarantee or settlement time.
    balance_observed_at: Optional[str] = None
    next_stake_ngn: Optional[float] = None
    # Bot ledger open-ticket count (not the flaky SportyBet chrome scrape).
    open_bets: int = 0
    detail: str = ""


class KillSwitchOut(BaseModel):
    active: bool
    streak: int
    max_streak: int
    reason: str = ""
    # True when Live Auto-Place is on (execution_mode=live + confirmed), so the
    # 5R policy will block scans/placement if/when the streak trips.
    enforced: bool = False
    note: str = (
        "5R halt is enforced in live automated mode only; "
        "dry-run still tracks the streak and shows this warning."
    )


class TelegramStatusOut(BaseModel):
    configured: bool
    # Never include the bot token.


class StrategySettingsOut(BaseModel):
    stake_pct: float = 0.025
    stake_mode: str = "percentage"
    fixed_stake_ngn: float = 0.0
    min_stake_ngn: float = 100.0
    max_stake_ngn: float = 50_000.0
    rounding_rule: str = "round_down_100"
    min_balance_ngn: float = 0.0
    floor_to_min_stake: bool = False
    banned_short_odds: float = 1.35
    min_leg_odds: float = 1.45
    max_leg_odds: float = 1.99
    # Disabled mid-band exclusion (min > max). Legacy 1.67–1.79 retired.
    excluded_odds_min: float = 0.0
    excluded_odds_max: float = -1.0
    max_negative_drift: float = 0.08
    min_acca_odds: float = 2.00
    preferred_acca_odds: float = 4.00
    prefer_two_folds: bool = True
    max_acca_legs: int = 3
    place_clean_singles: bool = True
    h2h_min_meetings: int = 4
    h2h_strong_win_rate: float = 0.65
    h2h_recent_window: int = 10
    h2h_extended_min_win_rate: float = 0.55
    all_time_h2h_min_meetings: int = 20
    min_all_time_h2h_win_rate: float = 0.52
    max_recent_decider_win_share: float = 0.5
    min_recent_decider_wins_sample: int = 3
    min_recent_h2h_set_win_rate: float = 0.58
    max_stale_h2h_days: int = 21
    stale_h2h_min_all_time_win_rate: float = 0.55
    chase_same_day_streaks: bool = False
    same_day_net_veto_max: int = -2
    same_day_hot_net_min: int = 2
    fade_cold_opp_net_max: int = -2
    same_day_form_fail_closed: bool = True
    max_consecutive_losses: int = 5
    # 0 = unlimited bot-side daily placements.
    max_daily_bets: int = 0
    # Optional daily profit stop (0 = off). America/Toronto day.
    daily_profit_target_pct: float = 0.0
    daily_profit_target_ngn: float = 0.0
    # Exclude legs already in open/unsettled SportyBet bets when building.
    skip_legs_in_open_bets: bool = True
    # Skip book/place when kickoff is within this many minutes of now.
    min_minutes_to_start_for_placement: int = 2
    # Ticket settlement: sportybet_then_pongdata | sportybet | pongdata
    settlement_source: str = "sportybet_then_pongdata"
    # Comma-separated SportyBet tournament ids (default TT Elite + TT Cup).
    tournament_ids: list[str] = Field(default_factory=lambda: ["36377", "32129"])

    @field_validator("tournament_ids", mode="before")
    @classmethod
    def _parse_tournament_ids(cls, value: object) -> list[str]:
        from tt_elite_bot.tournaments import parse_tournament_ids

        return parse_tournament_ids(value)


class LegBlockOut(BaseModel):
    match_key: str
    reason: str
    source: str
    created_at: str = ""
    expires_at: Optional[str] = None
    session_date: str = ""


class DeltaRecoveryOut(BaseModel):
    """Model A full-loss-recovery state for the ``delta`` strategy profile."""

    step: int = 1
    cycle_lost_ngn: float = 0.0
    base_target_ngn: float = 2500.0


class DashboardSettingsOut(BaseModel):
    strategy_profile: str = "alpha"
    auto_scan_enabled: bool = False
    auto_scan_interval_minutes: int = 30
    execution_mode: str = "dry_run"  # dry_run | live
    live_confirmed: bool = False
    customer_login_headed: bool = True
    telegram_clean_leg_alerts: bool = True
    # Comma-separated extra chats for live placement forwards (group ids negative).
    telegram_forward_chat_ids: str = ""
    # When False in live mode: customers skip accas; owner books + Telegram shares.
    place_accas: bool = True
    strategy: StrategySettingsOut = Field(default_factory=StrategySettingsOut)
    delta_recovery: Optional[DeltaRecoveryOut] = None


class DashboardSettingsUpdate(BaseModel):
    strategy_profile: Optional[str] = None
    auto_scan_enabled: Optional[bool] = None
    auto_scan_interval_minutes: Optional[int] = Field(default=None, ge=1, le=240)
    execution_mode: Optional[str] = None
    # Required when switching to live: must equal LIVE_CONFIRM_PHRASE
    live_confirm_phrase: Optional[str] = None
    live_confirm_checkbox: Optional[bool] = None
    customer_login_headed: Optional[bool] = None
    telegram_clean_leg_alerts: Optional[bool] = None
    telegram_forward_chat_ids: Optional[str] = None
    place_accas: Optional[bool] = None
    strategy: Optional[StrategySettingsOut] = None
    # Manual override for consecutive-loss streak (Settings sync).
    loss_streak_override: Optional[int] = Field(default=None, ge=0, le=50)
    # When true, next Refresh/Scan should pull streak from SportyBet Bet History.
    sync_loss_streak: Optional[bool] = None
    # Optional Model A base increment override (₦); applied when provided.
    delta_base_target_ngn: Optional[float] = Field(default=None, ge=100.0)
    # When true, reset Model A recovery to step=1 / cycle_lost=0.
    reset_delta_recovery: Optional[bool] = None

    @field_validator("strategy_profile")
    @classmethod
    def _validate_strategy_profile(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned not in VALID_STRATEGY_PROFILES:
            raise ValueError(f"strategy_profile must be one of {VALID_STRATEGY_PROFILES}")
        return cleaned


LIVE_CONFIRM_PHRASE = "ENABLE LIVE AUTO-PLACE"


class LegOut(BaseModel):
    match_id: str
    player_a: str
    player_b: str
    selection: str
    odds: float
    start_time: Optional[str] = None
    h2h_note: str = ""
    h2h_win_rate: Optional[float] = None
    h2h_meetings: int = 0
    h2h_strong: bool = False
    h2h_coin_flip: bool = False
    form_note: str = ""
    same_day_wins: Optional[int] = None
    same_day_losses: Optional[int] = None
    same_day_net: Optional[int] = None
    opp_same_day_wins: Optional[int] = None
    opp_same_day_losses: Optional[int] = None
    opp_same_day_net: Optional[int] = None
    fade_cold_opp: bool = False
    tournament_id: str = ""
    tournament_name: str = ""


class AccaOut(BaseModel):
    id: str
    label: str
    booking_code: Optional[str] = None
    total_odds: float
    stake_ngn: float
    stake_share: float
    legs: list[LegOut]
    bet_type: str = "acca"  # single | acca
    tournament_id: str = ""
    tournament_name: str = ""
    # Populated when Live Auto-Place submits during a scan.
    placed: bool = False
    ticket_id: Optional[str] = None
    place_mode: Optional[str] = None  # paper | dry_run | live
    place_message: str = ""


class WatchOut(BaseModel):
    match_id: str
    player_a: str
    player_b: str
    selection: str
    odds: float
    reason: str
    start_time: Optional[str] = None
    h2h_win_rate: Optional[float] = None
    h2h_meetings: int = 0
    form_note: str = ""
    opp_same_day_wins: Optional[int] = None
    opp_same_day_losses: Optional[int] = None
    opp_same_day_net: Optional[int] = None
    fade_cold_opp: bool = False


class ScanStatusOut(BaseModel):
    running: bool
    phase: str = "idle"
    message: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    last_status: Optional[str] = None
    pass_reason: Optional[str] = None


class ScanResultOut(BaseModel):
    status: str
    reason: str
    clean_legs: list[LegOut] = Field(default_factory=list)
    accas: list[AccaOut] = Field(default_factory=list)
    watch_list: list[WatchOut] = Field(default_factory=list)
    rejected: list[dict[str, Any]] = Field(default_factory=list)
    booking_codes: list[str] = Field(default_factory=list)


class PlaceBetRequest(BaseModel):
    confirmed: bool = False
    # Optional override; otherwise uses current dashboard settings / balance plan.
    stake_ngn: Optional[float] = None


class PlaceBetResponse(BaseModel):
    ok: bool
    dry_run: bool
    message: str
    booking_code: Optional[str] = None
    ticket_id: Optional[str] = None
    blocked_by_kill_switch: bool = False
    drift_reasons: list[str] = Field(default_factory=list)


# Manual one-leg placement to prove live click → Place Bet → confirm.
TEST_SINGLE_STAKE_MIN_NGN = 100.0
TEST_SINGLE_STAKE_MAX_NGN = 2000.0
TEST_SINGLE_DEFAULT_STAKE_NGN = 600.0
TEST_SINGLE_KIND = "test_single"


class TestSingleRequest(BaseModel):
    stake_ngn: float = Field(
        ...,
        ge=TEST_SINGLE_STAKE_MIN_NGN,
        le=TEST_SINGLE_STAKE_MAX_NGN,
        description="Required stake; hard-capped 100–2000 NGN",
    )
    match_id: Optional[str] = None
    selection: Optional[str] = None


class TestSingleResponse(BaseModel):
    ok: bool
    message: str
    booking_code: Optional[str] = None
    ticket_id: Optional[str] = None
    kind: str = TEST_SINGLE_KIND
    selection: Optional[str] = None
    odds: Optional[float] = None
    stake_ngn: Optional[float] = None
    match_id: Optional[str] = None
    busy: bool = False
    drift_reasons: list[str] = Field(default_factory=list)


class DailyCapsOut(BaseModel):
    """Daily bet-count + profit-target progress (America/Toronto calendar day)."""

    day: str = ""
    bets_count: int = 0
    max_daily_bets: int = 0
    bets_unlimited: bool = True
    start_of_day_balance_ngn: Optional[float] = None
    current_balance_ngn: Optional[float] = None
    day_profit_ngn: Optional[float] = None
    day_settled_pnl_ngn: float = 0.0
    daily_profit_target_pct: float = 0.0
    daily_profit_target_ngn: float = 0.0
    effective_profit_target_ngn: Optional[float] = None
    profit_target_reached: bool = False
    sportybet_daily_limit_hit: bool = False


class StatusOut(BaseModel):
    session: SessionStatusOut
    kill_switch: KillSwitchOut
    telegram: TelegramStatusOut
    settings: DashboardSettingsOut
    scan: ScanStatusOut
    auto_scan_next_at: Optional[str] = None
    balance_ngn: Optional[float] = None
    # Time the engine last successfully observed a readable SportyBet balance
    # (ISO 8601 UTC Z). Not a guarantee or settlement time.
    balance_observed_at: Optional[str] = None
    balance_freshness: str = "unavailable"
    balance_data_label: str = "unavailable"  # observed / observed_aging / …
    next_stake_ngn: Optional[float] = None
    # Fail-closed placement gate (live NEW placement only).
    placement_blocked: bool = False
    balance_block_code: Optional[str] = None
    balance_block_customer_reason: str = ""
    balance_block_admin_reason: str = ""
    leg_blocklist: list[LegBlockOut] = Field(default_factory=list)
    auto_place_paused: bool = False
    auto_place_pause_reason: str = ""
    daily_caps: DailyCapsOut = Field(default_factory=DailyCapsOut)
    delta_recovery: Optional[DeltaRecoveryOut] = None
    # User-facing clocks use SITE_TIMEZONE; storage remains UTC.
    site_timezone: str = "America/Toronto"
    site_timezone_abbr: str = "EST"


class SummaryTicketOut(BaseModel):
    ticket_id: str
    booking_code: Optional[str] = None
    sportybet_ticket_id: Optional[str] = None
    status: str = "open"
    result: Optional[str] = None
    stake_ngn: float = 0.0
    total_odds: float = 0.0
    mode: str = ""
    bet_type: str = ""
    placed_at: Optional[str] = None
    settled_at: Optional[str] = None
    legs: list[dict[str, Any]] = Field(default_factory=list)


class SummaryPnlOut(BaseModel):
    """Settled P&L kept separate for live/actual vs paper/dry-run."""

    actual: dict[str, Any] = Field(default_factory=dict)
    paper: dict[str, Any] = Field(default_factory=dict)


class ReconciliationPendingOut(BaseModel):
    """Open-bets vs history mismatch; never silently resolved."""

    id: int
    customer_id: str = "owner"
    match_tier: str = ""
    sportybet_ticket_id: Optional[str] = None
    booking_code: Optional[str] = None
    composite_key: str = ""
    local_ticket_id: Optional[str] = None
    state: str = "reconciliation_pending"
    open_bets_status: Optional[str] = None
    history_status: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class SummaryOut(BaseModel):
    """Atomic read-only snapshot for operators / external monitors."""

    data_source_at: str
    session: SessionStatusOut
    balance_ngn: Optional[float] = None
    # Time the engine last successfully observed a readable SportyBet balance
    # (ISO 8601 UTC Z). Not a guarantee or settlement time.
    balance_observed_at: Optional[str] = None
    balance_freshness: str = "unavailable"  # fresh | aging | stale | unavailable
    balance_age_seconds: Optional[float] = None
    # Never "current"/"verified" when aging/stale/unavailable.
    balance_data_label: str = "unavailable"
    # Fail-closed placement gate (live NEW placement only) — from #45.
    placement_blocked: bool = False
    balance_block_code: Optional[str] = None
    balance_block_customer_reason: str = ""
    balance_block_admin_reason: str = ""
    open_tickets: list[SummaryTicketOut] = Field(default_factory=list)
    recent_settlements: list[SummaryTicketOut] = Field(default_factory=list)
    pnl: SummaryPnlOut = Field(default_factory=SummaryPnlOut)
    last_history_read_at: Optional[str] = None
    reconciliation_pending: list[ReconciliationPendingOut] = Field(
        default_factory=list
    )
    customer_id: str = "owner"
    api_compatibility: str = "customer_v1"
    site_timezone: str = "America/Toronto"
    site_timezone_abbr: str = "EST"


class HistoryOut(BaseModel):
    tickets: list[dict[str, Any]]
    scorelines: list[dict[str, Any]]
    scans: list[dict[str, Any]]
    pnl: dict[str, Any]
    leg_stats: dict[str, Any] = Field(default_factory=dict)


class LegStatsSliceOut(BaseModel):
    count: int = 0
    settled: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: Optional[float] = None
    roi: Optional[float] = None


class LegStatsOut(BaseModel):
    logged_legs: int = 0
    qualified_legs: int = 0
    rejected_legs: int = 0
    settled_legs: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: Optional[float] = None
    implied_rate: Optional[float] = None
    roi: Optional[float] = None
    target_legs: int = 100
    progress_pct: float = 0.0
    by_fade_cold_opp: dict[str, Any] = Field(default_factory=dict)
    double_signal: dict[str, Any] = Field(default_factory=dict)
    by_tournament: dict[str, Any] = Field(default_factory=dict)


class ActivityOut(BaseModel):
    items: list[dict[str, Any]]


class MessageOut(BaseModel):
    ok: bool
    message: str


class SettleTicketRequest(BaseModel):
    result: str  # win | loss | void


class LifecycleOut(BaseModel):
    """Wagerly-facing customer lifecycle / activation snapshot."""

    customer_id: str
    lifecycle_state: Optional[str] = None
    # Explicit sync enum: connection_pending | connected_paused |
    # connected_active | disconnected | disabled | data_unavailable
    sync_state: str = "data_unavailable"
    # Coarse: pending | connected | disconnected | disabled | unavailable
    connection_state: str = "unavailable"
    placement_allowed: bool = False
    placement_block_reason: str = ""
    pause_reason: Optional[str] = None
    last_state_change_at: Optional[str] = None
    # Last successfully parsed balance; may be cached when freshness is not fresh.
    balance_ngn: Optional[float] = None
    balance_observed_at: Optional[str] = None
    balance_freshness: str = "unavailable"
    last_successful_engine_read_at: Optional[str] = None
    connection_ready: bool = False
    stake_reviewed: bool = False
    guard_reviewed: bool = False
    admin_activated: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    # Present on POST /api/lifecycle/pause (audit event id); omitted on GET.
    audit_reference: Optional[int] = None


class ActivateCustomerRequest(BaseModel):
    """Admin activation — requires explicit confirm=true."""

    confirm: bool = False


class CustomerPauseRequest(BaseModel):
    """Customer self-pause — requires explicit confirm=true."""

    confirm: bool = False
    reason: Optional[str] = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _sanitize_reason(cls, value: Optional[str]) -> Optional[str]:
        from tt_elite_bot.customer_lifecycle import sanitize_pause_reason

        return sanitize_pause_reason(value)


class CustomerReviewsRequest(BaseModel):
    """Admin-only review flag updates (connection / stake / Guard)."""

    connection_ready: Optional[bool] = None
    stake_reviewed: Optional[bool] = None
    guard_reviewed: Optional[bool] = None
