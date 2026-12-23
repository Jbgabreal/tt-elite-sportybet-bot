"""Dashboard orchestration: settings, scan/login workers, safe status payloads."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from tt_elite_bot.balance_guard import (
    BALANCE_AGING_REFRESH_FAILED,
    BALANCE_READ_FAILED,
    CUSTOMER_BALANCE_BLOCK_REASON,
    BalancePlacementDecision,
    classify_snapshot_issue,
    decision_after_failed_aging_refresh,
    evaluate_balance_for_placement,
)
from tt_elite_bot.config import ExecutionMode, Settings, load_settings
from tt_elite_bot.delta_recovery import (
    DEFAULT_DELTA_BASE_TARGET_NGN,
    DeltaRecoveryStore,
    compute_delta_stake_ngn,
)
from tt_elite_bot.strategy_profiles import VALID_STRATEGY_PROFILES, normalize_strategy_profile
from tt_elite_bot.customer import OWNER_CUSTOMER_ID, validate_customer_id
from tt_elite_bot.credential_login import customer_login_headed
from tt_elite_bot.customer_runtime import (
    CustomerRuntimeRegistry,
    customer_scope,
    get_active_customer_id,
)
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.h2h import H2HClient
from tt_elite_bot.ledger import Ledger, acca_block_expires_at
from tt_elite_bot.notifier import (
    TelegramNotifier,
    format_site_iso,
    format_site_timestamp,
    match_too_close_to_start,
    site_session_date,
    site_timezone_abbr,
    site_tz_from_settings,
)
from tt_elite_bot.telegram_commands import TelegramCommandPoller
from tt_elite_bot.placement import (
    REASON_DAILY_BET_CAP,
    REASON_DUPLICATE_LOCK,
    REASON_LEG_CONFLICT,
    REASON_LEG_LOCKED,
    REASON_PASS_EXCLUDED,
    REASON_PAUSED,
    REASON_PLACE_FAILED,
    REASON_PREFLIGHT,
    REASON_PROFIT_TARGET,
    REASON_SPORTYBET_DAILY_LIMIT,
    REASON_TOO_CLOSE,
    REASON_TRANSIENT,
    TRANSIENT_SOFT_FAIL_LIMIT,
    classify_place_failure,
    combo_signature,
    excluded_leg_summary,
    format_locked_leg_alert,
    infra_fingerprint,
    is_infrastructure_failure,
    is_row_not_found_failure,
    is_transient_place_failure,
    rebuild_tickets,
    ticket_leg_labels,
)
from tt_elite_bot.sportybet_driver import (
    BrowserBusyError,
    LegLockedError,
    SessionWallError,
    SportyBetDriver,
    _sanitize_booking_code,
    humanize_playwright_error,
)
from tt_elite_bot.strategy import (
    BET_TYPE_ACCA,
    BET_TYPE_SINGLE,
    AccaTicket,
    CleanLeg,
    MatchCandidate,
    RejectedItem,
    StrategyResult,
    WatchItem,
    evaluate_window,
    live_odds_rejection_reason,
    match_key_for,
    match_key_from_leg_payload,
    serialize_evaluated_legs,
    serialize_rejected_dict,
)
from tt_elite_bot.web.schemas import (
    LIVE_CONFIRM_PHRASE,
    TEST_SINGLE_KIND,
    AccaOut,
    ActivityOut,
    DailyCapsOut,
    DashboardSettingsOut,
    DashboardSettingsUpdate,
    DeltaRecoveryOut,
    HistoryOut,
    KillSwitchOut,
    LegBlockOut,
    LegOut,
    MessageOut,
    PlaceBetRequest,
    PlaceBetResponse,
    ScanResultOut,
    ScanStatusOut,
    SessionStatusOut,
    StatusOut,
    StrategySettingsOut,
    ReconciliationPendingOut,
    SummaryOut,
    SummaryPnlOut,
    SummaryTicketOut,
    TelegramStatusOut,
    TestSingleRequest,
    TestSingleResponse,
    WatchOut,
)

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _site_iso(
    value: object,
    *,
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """Convert a stored/UTC timestamp to site-local ISO with offset for APIs."""
    return format_site_iso(value, settings=settings)


class DashboardService:
    """Process-local state for the FastAPI dashboard."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        driver_factory: Optional[Callable[..., SportyBetDriver]] = None,
        runner_scan: Optional[Callable[[], ScanResultOut]] = None,
    ) -> None:
        self.base_settings = settings or load_settings()
        try:
            from tt_elite_bot.notifier import configure_site_timezone

            configure_site_timezone(self.base_settings.site_timezone)
        except Exception:
            pass
        # Per-customer ledger + browser locks. Owner keeps existing profile dir.
        self._runtimes = CustomerRuntimeRegistry(
            self.base_settings.sqlite_path,
            self.base_settings.user_data_dir,
        )
        self._driver_factory = driver_factory or (
            lambda s, headed=True: SportyBetDriver(s, headed=headed)
        )
        self._runner_scan = runner_scan

        self._lock = threading.RLock()
        # Owner-only background auto-scan thread (not per-customer).
        self._auto_thread: Optional[threading.Thread] = None
        self._auto_stop = threading.Event()
        self._telegram_commands: Optional[TelegramCommandPoller] = None
        # Lifecycle store (shared SQLite; customer rows).
        from tt_elite_bot.customer_lifecycle import CustomerLifecycleStore

        self._lifecycle = CustomerLifecycleStore(self.base_settings.sqlite_path)

        with customer_scope(OWNER_CUSTOMER_ID):
            self._ensure_dash_defaults()
            self._load_persisted_settings()
            self.ledger.log_activity("Dashboard service started", category="system")

    @property
    def customer_id(self) -> str:
        return get_active_customer_id()

    @property
    def ledger(self) -> Ledger:
        return self._runtimes.get(self.customer_id).ledger

    @property
    def _dash(self):
        """Per-customer in-memory dashboard state (hydrated once from ledger)."""
        rt = self._runtimes.get(self.customer_id)
        self._ensure_dash_defaults(rt)
        if not rt.dash.settings_loaded:
            self._load_persisted_settings()
        return rt.dash

    def _ensure_dash_defaults(self, rt=None) -> None:
        rt = rt or self._runtimes.get(self.customer_id)
        d = rt.dash
        if d.session is None:
            d.session = SessionStatusOut(
                status="Unknown", detail="Not checked yet"
            )
            if rt.balance_ngn is not None:
                d.session = d.session.model_copy(
                    update={
                        "balance_ngn": rt.balance_ngn,
                        "balance_observed_at": rt.balance_observed_at,
                    }
                )
        if d.scan is None:
            d.scan = ScanStatusOut(running=False, phase="idle", message="Ready")
        if d.last_result is None:
            d.last_result = ScanResultOut(status="IDLE", reason="No scan yet")
        if not d.settings_loaded and d.auto_scan_interval == 30:
            d.auto_scan_interval = int(self.base_settings.interval_minutes)
            d.telegram_clean_leg_alerts = bool(
                self.base_settings.telegram_clean_leg_alerts
            )
            d.telegram_forward_chat_ids = list(
                getattr(self.base_settings, "telegram_forward_chat_ids", None) or []
            )

    def _settings_for_customer(self) -> Settings:
        """Base settings plus this customer's strategy overlay (no shared mutate)."""
        overlay = dict(self._dash.strategy_overrides or {})
        profile = self.ledger.get_dashboard_setting("strategy_profile", "alpha") or "alpha"
        overlay["strategy_profile"] = normalize_strategy_profile(profile)
        if not overlay:
            return self.base_settings
        return self.base_settings.model_copy(update=overlay)

    @property
    def _browser_lock(self) -> threading.Lock:
        """Per-customer browser op lock (owner profile never shared)."""
        return self._runtimes.get(self.customer_id).browser_lock

    @property
    def _scan_lock(self) -> threading.Lock:
        return self._dash.scan_lock

    @property
    def _login_lock(self) -> threading.Lock:
        return self._dash.login_lock

    @property
    def _session(self) -> SessionStatusOut:
        return self._dash.session

    @_session.setter
    def _session(self, value: SessionStatusOut) -> None:
        self._dash.session = value

    @property
    def _scan(self) -> ScanStatusOut:
        return self._dash.scan

    @_scan.setter
    def _scan(self, value: ScanStatusOut) -> None:
        self._dash.scan = value

    @property
    def _last_result(self) -> ScanResultOut:
        return self._dash.last_result

    @_last_result.setter
    def _last_result(self, value: ScanResultOut) -> None:
        self._dash.last_result = value

    @property
    def _last_clean_legs(self) -> list:
        return self._dash.last_clean_legs

    @_last_clean_legs.setter
    def _last_clean_legs(self, value: list) -> None:
        self._dash.last_clean_legs = value

    @property
    def _last_watch_items(self) -> list:
        return self._dash.last_watch_items

    @_last_watch_items.setter
    def _last_watch_items(self, value: list) -> None:
        self._dash.last_watch_items = value

    @property
    def _last_candidates(self) -> list:
        return self._dash.last_candidates

    @_last_candidates.setter
    def _last_candidates(self, value: list) -> None:
        self._dash.last_candidates = value

    @property
    def _pending_accas(self) -> dict:
        return self._dash.pending_accas

    @_pending_accas.setter
    def _pending_accas(self, value: dict) -> None:
        self._dash.pending_accas = value

    @property
    def _pending_stakes(self) -> dict:
        return self._dash.pending_stakes

    @_pending_stakes.setter
    def _pending_stakes(self, value: dict) -> None:
        self._dash.pending_stakes = value

    @property
    def _confirm_live(self) -> bool:
        return self._dash.confirm_live

    @_confirm_live.setter
    def _confirm_live(self, value: bool) -> None:
        self._dash.confirm_live = bool(value)

    @property
    def _auto_scan_enabled(self) -> bool:
        return self._dash.auto_scan_enabled

    @_auto_scan_enabled.setter
    def _auto_scan_enabled(self, value: bool) -> None:
        self._dash.auto_scan_enabled = bool(value)

    @property
    def _auto_scan_interval(self) -> int:
        return int(self._dash.auto_scan_interval)

    @_auto_scan_interval.setter
    def _auto_scan_interval(self, value: int) -> None:
        self._dash.auto_scan_interval = int(value)

    @property
    def _auto_scan_next_at(self) -> Optional[datetime]:
        return self._dash.auto_scan_next_at

    @_auto_scan_next_at.setter
    def _auto_scan_next_at(self, value: Optional[datetime]) -> None:
        self._dash.auto_scan_next_at = value

    @property
    def _telegram_clean_leg_alerts(self) -> bool:
        return self._dash.telegram_clean_leg_alerts

    @_telegram_clean_leg_alerts.setter
    def _telegram_clean_leg_alerts(self, value: bool) -> None:
        self._dash.telegram_clean_leg_alerts = bool(value)

    @property
    def _place_accas(self) -> bool:
        return bool(getattr(self._dash, "place_accas", True))

    @_place_accas.setter
    def _place_accas(self, value: bool) -> None:
        self._dash.place_accas = bool(value)

    @property
    def _telegram_forward_override_set(self) -> bool:
        return self._dash.telegram_forward_override_set

    @_telegram_forward_override_set.setter
    def _telegram_forward_override_set(self, value: bool) -> None:
        self._dash.telegram_forward_override_set = bool(value)

    @property
    def _telegram_forward_chat_ids(self) -> list[str]:
        return self._dash.telegram_forward_chat_ids

    @_telegram_forward_chat_ids.setter
    def _telegram_forward_chat_ids(self, value: list[str]) -> None:
        self._dash.telegram_forward_chat_ids = list(value or [])

    @property
    def _balance_ngn(self) -> Optional[float]:
        return self._runtimes.get(self.customer_id).balance_ngn

    @_balance_ngn.setter
    def _balance_ngn(self, value: Optional[float]) -> None:
        self._runtimes.get(self.customer_id).balance_ngn = value

    @property
    def _balance_observed_at(self) -> Optional[str]:
        return self._runtimes.get(self.customer_id).balance_observed_at

    @_balance_observed_at.setter
    def _balance_observed_at(self, value: Optional[str]) -> None:
        self._runtimes.get(self.customer_id).balance_observed_at = value

    def assert_placement_lifecycle_allowed(self) -> Optional[str]:
        """Return a block reason if lifecycle forbids placement, else None."""
        ok, reason = self._lifecycle.placement_allowed(self.customer_id)
        return None if ok else reason

    def evaluate_placement_allowed(
        self,
        customer_id: Optional[str] = None,
        *,
        include_balance: bool = True,
    ) -> tuple[bool, list[str]]:
        """
        Shared live-placement gate (lifecycle response + place/auto-place).

        Fail-closed. Checks, in order:
        1. Lifecycle row present, ``active``, and all four activation flags
        2. Live dual-confirm (``execution_mode=live`` + ``live_confirmed``)
        3. Kill switch / 5R halt
        4. When ``include_balance``: persisted balance block + cached freshness
           must be ``fresh`` with a readable observation (aging → false;
           never refreshes SportyBet)

        Does not check daily stake/loss caps, SportyBet account limits,
        duplicate locks, kickoff buffers, or auto-place infra pause — see
        ``docs/architecture/API_CONTRACT.md``.
        """
        cid = (customer_id or self.customer_id or "").strip() or self.customer_id
        reasons: list[str] = []
        life_ok, life_reason = self._lifecycle.placement_allowed(cid)
        if not life_ok:
            reasons.append(life_reason)

        freshness = "unavailable"
        observed: Optional[str] = None
        last_hist: Optional[str] = None
        with customer_scope(cid):
            settings_view = self.get_settings()
            live_mode = (
                settings_view.execution_mode == "live"
                and bool(settings_view.live_confirmed)
            )
            if not live_mode:
                reasons.append(
                    "live auto-place not enabled "
                    "(execution_mode=live + confirmed required)"
                )
            settings = self.effective_settings()
            # 5R kill switch is owner-only and never applies under delta.
            if (
                cid == OWNER_CUSTOMER_ID
                and normalize_strategy_profile(
                    getattr(settings, "strategy_profile", "alpha")
                )
                != "delta"
            ):
                guards = Guardrails(settings, self.ledger)
                ks = guards.check_kill_switch(enforce=True)
                if not ks.allowed:
                    reasons.append(
                        ks.reasons[0] if ks.reasons else "kill switch active"
                    )

            freshness, _age = self._balance_freshness(settings=settings)
            observed = self._balance_observed_at or self.ledger.get_meta(
                "balance_observed_at"
            )
            last_hist = self.ledger.get_meta("last_history_read_at")
            bal_block = self._placement_block_public()
            balance_ngn = self._balance_ngn

            if include_balance:
                if bal_block.get("placement_blocked"):
                    reasons.append(
                        str(
                            bal_block.get("balance_block_admin_reason")
                            or bal_block.get("balance_block_customer_reason")
                            or "balance placement blocked"
                        )
                    )
                # Aging requires a fresh refresh before placement (fail-closed).
                if (
                    balance_ngn is None
                    or not observed
                    or freshness != "fresh"
                ):
                    reasons.append(
                        f"balance freshness '{freshness}' blocks placement "
                        "(fail-closed)"
                    )

        # Stash freshness metadata for lifecycle_snapshot callers.
        self._last_placement_eval_meta = {
            "balance_ngn": balance_ngn,
            "balance_observed_at": observed,
            "balance_freshness": freshness,
            "last_history_read_at": last_hist,
        }
        return (not reasons), reasons

    def lifecycle_snapshot(
        self, customer_id: Optional[str] = None
    ) -> dict[str, Any]:
        """
        Build a Wagerly lifecycle payload for ``customer_id`` (default: self).

        ``placement_allowed`` uses :meth:`evaluate_placement_allowed` (same
        live gate as place/auto-place, cached balance only). Never triggers a
        scan or bet. Missing rows stay missing (no ensure) — callers that need
        a 404 must check before calling.
        """
        from tt_elite_bot.customer_lifecycle import build_lifecycle_payload

        cid = (customer_id or self.customer_id or "").strip() or self.customer_id
        row = self._lifecycle.get(cid)
        if row is None and cid == self.customer_id:
            # Provision pending/active row for the authenticated self only.
            from tt_elite_bot.customer_lifecycle import STATE_ACTIVE, STATE_PENDING

            row = self._lifecycle.ensure_customer(
                cid,
                state=STATE_ACTIVE if cid == OWNER_CUSTOMER_ID else STATE_PENDING,
            )

        placement_ok, block_reasons = self.evaluate_placement_allowed(cid)
        meta = getattr(self, "_last_placement_eval_meta", {}) or {}
        observed = meta.get("balance_observed_at")
        freshness = str(meta.get("balance_freshness") or "unavailable")
        last_hist = meta.get("last_history_read_at")

        last_engine = None
        for candidate in (observed, last_hist):
            text = str(candidate or "").strip()
            if not text:
                continue
            if last_engine is None or text > last_engine:
                last_engine = text

        return build_lifecycle_payload(
            row,
            customer_id=cid,
            placement_allowed=placement_ok,
            placement_block_reason="; ".join(block_reasons),
            balance_ngn=meta.get("balance_ngn"),
            balance_observed_at=observed,
            balance_freshness=freshness,
            last_successful_engine_read_at=last_engine,
        )

    def settings_for_browser(self, settings: Optional[Settings] = None) -> Settings:
        """Settings copy with this customer's isolated user_data_dir."""
        base = settings or self.effective_settings()
        profile = self._runtimes.profile_dir(self.customer_id)
        # customer_id travels with the browser settings so the driver-level
        # lifecycle gate (placement_gate) checks the right tenant.
        if Path(base.user_data_dir).resolve() == Path(profile).resolve():
            if getattr(base, "customer_id", None) == self.customer_id:
                return base
            return base.model_copy(update={"customer_id": self.customer_id})
        return base.model_copy(
            update={"user_data_dir": profile, "customer_id": self.customer_id}
        )

    # ------------------------------------------------------------------ settings

    def _strategy_from_settings(self, s: Settings) -> StrategySettingsOut:
        return StrategySettingsOut(
            stake_pct=s.stake_pct,
            stake_mode=str(getattr(s, "stake_mode", "percentage") or "percentage"),
            fixed_stake_ngn=float(getattr(s, "fixed_stake_ngn", 0.0) or 0.0),
            min_stake_ngn=float(getattr(s, "min_stake_ngn", 100.0) or 100.0),
            max_stake_ngn=float(getattr(s, "max_stake_ngn", 50_000.0) or 50_000.0),
            rounding_rule=str(getattr(s, "rounding_rule", "round_down_100") or "round_down_100"),
            min_balance_ngn=float(getattr(s, "min_balance_ngn", 0.0) or 0.0),
            floor_to_min_stake=bool(getattr(s, "floor_to_min_stake", False)),
            banned_short_odds=s.banned_short_odds,
            min_leg_odds=s.min_leg_odds,
            max_leg_odds=s.max_leg_odds,
            excluded_odds_min=s.excluded_odds_min,
            excluded_odds_max=s.excluded_odds_max,
            max_negative_drift=s.max_negative_drift,
            min_acca_odds=s.min_acca_odds,
            preferred_acca_odds=s.preferred_acca_odds,
            prefer_two_folds=s.prefer_two_folds,
            max_acca_legs=s.max_acca_legs,
            place_clean_singles=bool(getattr(s, "place_clean_singles", True)),
            h2h_min_meetings=s.h2h_min_meetings,
            h2h_strong_win_rate=s.h2h_strong_win_rate,
            h2h_recent_window=s.h2h_recent_window,
            h2h_extended_min_win_rate=s.h2h_extended_min_win_rate,
            all_time_h2h_min_meetings=s.all_time_h2h_min_meetings,
            min_all_time_h2h_win_rate=s.min_all_time_h2h_win_rate,
            max_recent_decider_win_share=s.max_recent_decider_win_share,
            min_recent_decider_wins_sample=s.min_recent_decider_wins_sample,
            min_recent_h2h_set_win_rate=s.min_recent_h2h_set_win_rate,
            max_stale_h2h_days=s.max_stale_h2h_days,
            stale_h2h_min_all_time_win_rate=s.stale_h2h_min_all_time_win_rate,
            chase_same_day_streaks=s.chase_same_day_streaks,
            same_day_net_veto_max=s.same_day_net_veto_max,
            same_day_hot_net_min=s.same_day_hot_net_min,
            fade_cold_opp_net_max=s.fade_cold_opp_net_max,
            same_day_form_fail_closed=s.same_day_form_fail_closed,
            max_consecutive_losses=s.max_consecutive_losses,
            max_daily_bets=int(getattr(s, "max_daily_bets", 0) or 0),
            daily_profit_target_pct=float(
                getattr(s, "daily_profit_target_pct", 0.0) or 0.0
            ),
            daily_profit_target_ngn=float(
                getattr(s, "daily_profit_target_ngn", 0.0) or 0.0
            ),
            skip_legs_in_open_bets=s.skip_legs_in_open_bets,
            min_minutes_to_start_for_placement=int(
                getattr(s, "min_minutes_to_start_for_placement", 2) or 2
            ),
            tournament_ids=list(
                getattr(s, "tournament_ids", None) or ["36377", "32129"]
            ),
        )

    def _strategy_update_dict(self, strat: StrategySettingsOut) -> dict:
        from tt_elite_bot.tournaments import parse_tournament_ids

        return {
            "stake_pct": strat.stake_pct,
            "stake_mode": str(getattr(strat, "stake_mode", "percentage") or "percentage"),
            "fixed_stake_ngn": float(getattr(strat, "fixed_stake_ngn", 0.0) or 0.0),
            "min_stake_ngn": float(getattr(strat, "min_stake_ngn", 100.0) or 100.0),
            "max_stake_ngn": float(getattr(strat, "max_stake_ngn", 50_000.0) or 50_000.0),
            "rounding_rule": str(getattr(strat, "rounding_rule", "round_down_100") or "round_down_100"),
            "min_balance_ngn": float(getattr(strat, "min_balance_ngn", 0.0) or 0.0),
            "floor_to_min_stake": bool(getattr(strat, "floor_to_min_stake", False)),
            "banned_short_odds": strat.banned_short_odds,
            "min_leg_odds": strat.min_leg_odds,
            "max_leg_odds": strat.max_leg_odds,
            "excluded_odds_min": strat.excluded_odds_min,
            "excluded_odds_max": strat.excluded_odds_max,
            "max_negative_drift": strat.max_negative_drift,
            "min_acca_odds": strat.min_acca_odds,
            "preferred_acca_odds": strat.preferred_acca_odds,
            "prefer_two_folds": strat.prefer_two_folds,
            "max_acca_legs": strat.max_acca_legs,
            "place_clean_singles": bool(
                getattr(strat, "place_clean_singles", True)
            ),
            "h2h_min_meetings": strat.h2h_min_meetings,
            "h2h_strong_win_rate": strat.h2h_strong_win_rate,
            "h2h_recent_window": strat.h2h_recent_window,
            "h2h_extended_min_win_rate": strat.h2h_extended_min_win_rate,
            "all_time_h2h_min_meetings": strat.all_time_h2h_min_meetings,
            "min_all_time_h2h_win_rate": strat.min_all_time_h2h_win_rate,
            "max_recent_decider_win_share": strat.max_recent_decider_win_share,
            "min_recent_decider_wins_sample": strat.min_recent_decider_wins_sample,
            "min_recent_h2h_set_win_rate": strat.min_recent_h2h_set_win_rate,
            "max_stale_h2h_days": strat.max_stale_h2h_days,
            "stale_h2h_min_all_time_win_rate": strat.stale_h2h_min_all_time_win_rate,
            "chase_same_day_streaks": strat.chase_same_day_streaks,
            "same_day_net_veto_max": strat.same_day_net_veto_max,
            "same_day_hot_net_min": strat.same_day_hot_net_min,
            "fade_cold_opp_net_max": strat.fade_cold_opp_net_max,
            "same_day_form_fail_closed": strat.same_day_form_fail_closed,
            "max_consecutive_losses": strat.max_consecutive_losses,
            "max_daily_bets": int(getattr(strat, "max_daily_bets", 0) or 0),
            "daily_profit_target_pct": float(
                getattr(strat, "daily_profit_target_pct", 0.0) or 0.0
            ),
            "daily_profit_target_ngn": float(
                getattr(strat, "daily_profit_target_ngn", 0.0) or 0.0
            ),
            "skip_legs_in_open_bets": strat.skip_legs_in_open_bets,
            "min_minutes_to_start_for_placement": int(
                getattr(strat, "min_minutes_to_start_for_placement", 2) or 2
            ),
            "settlement_source": str(
                getattr(strat, "settlement_source", "sportybet_then_pongdata")
                or "sportybet_then_pongdata"
            ).strip().lower(),
            "tournament_ids": parse_tournament_ids(
                getattr(strat, "tournament_ids", None)
            ),
        }

    def _apply_strategy_to_settings(
        self, s: Settings, strat: StrategySettingsOut
    ) -> Settings:
        return s.model_copy(
            update={
                **self._strategy_update_dict(strat),
                "mode": ExecutionMode.LIVE
                if self._confirm_live and s.mode == ExecutionMode.LIVE
                else (
                    ExecutionMode.LIVE
                    if self.ledger.get_dashboard_setting("execution_mode", "dry_run")
                    == "live"
                    else ExecutionMode.DRY_RUN
                ),
                "interval_minutes": self._auto_scan_interval,
                "telegram_clean_leg_alerts": self._telegram_clean_leg_alerts,
                "telegram_forward_chat_ids": self._resolved_forward_chat_ids(),
            }
        )

    def _resolved_forward_chat_ids(self) -> list[str]:
        if self._telegram_forward_override_set:
            return list(self._telegram_forward_chat_ids)
        return list(
            getattr(self.base_settings, "telegram_forward_chat_ids", None) or []
        )

    def effective_settings(self) -> Settings:
        with self._lock:
            mode = self.ledger.get_dashboard_setting("execution_mode", "dry_run")
            profile = self.ledger.get_dashboard_setting("strategy_profile", "alpha") or "alpha"
            profile = profile.strip().lower()
            profile = normalize_strategy_profile(profile)
            strat = self.get_settings().strategy
            updates: dict[str, Any] = {
                **self._strategy_update_dict(strat),
                "strategy_profile": profile,
                "mode": ExecutionMode.LIVE if mode == "live" else ExecutionMode.DRY_RUN,
                "interval_minutes": self._auto_scan_interval,
                "telegram_clean_leg_alerts": self._telegram_clean_leg_alerts,
                "telegram_forward_chat_ids": self._resolved_forward_chat_ids(),
            }
            # Delta: 2-fold accas only (no singles, never stretch to 3-folds).
            if profile == "delta":
                updates["place_clean_singles"] = False
                updates["max_acca_legs"] = 2
                updates["prefer_two_folds"] = True
                updates["min_acca_odds"] = max(
                    2.0, float(getattr(strat, "min_acca_odds", 2.0) or 2.0)
                )
            # D10: non-owner customers never use the owner's Telegram
            # bot/chat/group (no customer bets in Bukola's group).
            if self.customer_id != OWNER_CUSTOMER_ID:
                updates.update(
                    {
                        "telegram_bot_token": "",
                        "telegram_chat_id": "",
                        "telegram_forward_chat_ids": [],
                        "telegram_clean_leg_alerts": False,
                    }
                )
            return self.base_settings.model_copy(update=updates)

    @staticmethod
    def _migrate_persisted_strategy(data: dict) -> tuple[dict, bool]:
        """
        Normalize legacy dashboard strategy_json.

        - Clamp ``max_leg_odds`` above 1.99 back to 1.99
        - Disable retired 1.67–1.79 mid-band exclusion (forensic audit v2)
        - Migrate old default stake_pct 0.10 → 0.025 when still at that default
        - Migrate old default min_minutes_to_start_for_placement 5 → 2 when
          still exactly at that previous default
        - Fill missing forensic-v2 knobs with current defaults
        """
        out = dict(data)
        changed = False
        try:
            max_leg = float(out.get("max_leg_odds", 1.99))
        except (TypeError, ValueError):
            max_leg = 1.99
            out["max_leg_odds"] = 1.99
            changed = True
        if max_leg > 1.99 + 1e-9:
            out["max_leg_odds"] = 1.99
            changed = True

        # Retire 1.67–1.79 trap band → continuous 1.45–1.99.
        try:
            excl_min = float(out.get("excluded_odds_min", 0.0))
            excl_max = float(out.get("excluded_odds_max", -1.0))
        except (TypeError, ValueError):
            excl_min, excl_max = 0.0, -1.0
            out["excluded_odds_min"] = 0.0
            out["excluded_odds_max"] = -1.0
            changed = True
        legacy_trap = (
            abs(excl_min - 1.67) < 1e-9 and abs(excl_max - 1.79) < 1e-9
        )
        if legacy_trap:
            out["excluded_odds_min"] = 0.0
            out["excluded_odds_max"] = -1.0
            changed = True

        # Only rewrite stake_pct when still exactly the old 10% default.
        try:
            stake = float(out.get("stake_pct", 0.025))
        except (TypeError, ValueError):
            stake = 0.025
            out["stake_pct"] = 0.025
            changed = True
        if abs(stake - 0.10) < 1e-9:
            out["stake_pct"] = 0.025
            changed = True

        # Only rewrite kickoff buffer when still exactly the old 5-minute default.
        try:
            buffer_mins = int(out.get("min_minutes_to_start_for_placement", 2))
        except (TypeError, ValueError):
            buffer_mins = 2
            out["min_minutes_to_start_for_placement"] = 2
            changed = True
        if buffer_mins == 5:
            out["min_minutes_to_start_for_placement"] = 2
            changed = True

        defaults = {
            "excluded_odds_min": 0.0,
            "excluded_odds_max": -1.0,
            "max_negative_drift": 0.08,
            "h2h_extended_min_win_rate": 0.55,
            "h2h_recent_window": 10,
            "same_day_net_veto_max": -2,
            "same_day_hot_net_min": 2,
            "fade_cold_opp_net_max": -2,
            "same_day_form_fail_closed": True,
            "prefer_two_folds": True,
            "place_clean_singles": True,
            "stake_pct": 0.025,
            "stake_mode": "percentage",
            "fixed_stake_ngn": 0.0,
            "min_stake_ngn": 100.0,
            "max_stake_ngn": 50_000.0,
            "rounding_rule": "round_down_100",
            "min_balance_ngn": 0.0,
            "floor_to_min_stake": False,
            "skip_legs_in_open_bets": True,
            "min_minutes_to_start_for_placement": 2,
            "min_acca_odds": 2.00,
            "settlement_source": "sportybet_then_pongdata",
            "tournament_ids": ["36377", "32129"],
            "max_daily_bets": 0,
            "daily_profit_target_pct": 0.0,
            "daily_profit_target_ngn": 0.0,
        }
        for key, value in defaults.items():
            if key not in out:
                out[key] = value
                changed = True
        if "tournament_ids" in out:
            from tt_elite_bot.tournaments import parse_tournament_ids

            parsed = parse_tournament_ids(out.get("tournament_ids"))
            if list(out.get("tournament_ids") or []) != parsed:
                out["tournament_ids"] = parsed
                changed = True
        # Migrate old default acca floor 3.00 → 2.00 when still exactly 3.00.
        try:
            min_acca = float(out.get("min_acca_odds", 2.00))
        except (TypeError, ValueError):
            min_acca = 2.00
            out["min_acca_odds"] = 2.00
            changed = True
        if abs(min_acca - 3.00) < 1e-9:
            out["min_acca_odds"] = 2.00
            changed = True
        return out, changed

    def _load_persisted_settings(self) -> None:
        # Mark loaded first so nested property access does not recurse.
        d = self._runtimes.get(self.customer_id).dash
        d.settings_loaded = True
        raw = self.ledger.get_all_dashboard_settings()
        raw_profile = raw.get("strategy_profile")
        normalized_profile = normalize_strategy_profile(raw_profile)
        if raw_profile != normalized_profile:
            self.ledger.set_dashboard_setting("strategy_profile", normalized_profile)
        if raw.get("customer_login_headed") not in {"0", "1"}:
            self.ledger.set_dashboard_setting(
                "customer_login_headed", "1" if customer_login_headed() else "0"
            )
        self._auto_scan_enabled = raw.get("auto_scan_enabled", "0") == "1"
        try:
            self._auto_scan_interval = int(
                raw.get("auto_scan_interval_minutes", str(self.base_settings.interval_minutes))
            )
        except ValueError:
            self._auto_scan_interval = self.base_settings.interval_minutes
        self._confirm_live = raw.get("live_confirmed", "0") == "1"
        if "telegram_clean_leg_alerts" in raw:
            self._telegram_clean_leg_alerts = (
                raw.get("telegram_clean_leg_alerts", "1") == "1"
            )
        else:
            self._telegram_clean_leg_alerts = bool(
                self.base_settings.telegram_clean_leg_alerts
            )
        # Default True when unset so existing accounts keep live-acca behavior.
        if "place_accas" in raw:
            self._place_accas = raw.get("place_accas", "1") == "1"
        else:
            self._place_accas = True
        if "telegram_forward_chat_ids" in raw:
            from tt_elite_bot.config import parse_telegram_forward_chat_ids

            self._telegram_forward_override_set = True
            self._telegram_forward_chat_ids = parse_telegram_forward_chat_ids(
                raw.get("telegram_forward_chat_ids", "")
            )
        else:
            self._telegram_forward_override_set = False
            self._telegram_forward_chat_ids = list(
                getattr(self.base_settings, "telegram_forward_chat_ids", None)
                or []
            )
        if "strategy_json" in raw:
            try:
                data = json.loads(raw["strategy_json"])
                if not isinstance(data, dict):
                    raise TypeError("strategy_json must be an object")
                data, migrated = self._migrate_persisted_strategy(data)
                # Per-customer overlay — never mutate shared base_settings.
                d.strategy_overrides = dict(data)
                if migrated:
                    self.ledger.set_dashboard_setting(
                        "strategy_json", json.dumps(data)
                    )
                    logger.info(
                        "Migrated persisted strategy_json (clamped legacy "
                        "max_leg_odds / filled new Bukola knobs)"
                    )
            except (json.JSONDecodeError, TypeError, ValueError):
                logger.warning("Invalid persisted strategy_json; using defaults")

    def get_settings(self) -> DashboardSettingsOut:
        with self._lock:
            mode = self.ledger.get_dashboard_setting("execution_mode", "dry_run") or "dry_run"
            profile = self.ledger.get_dashboard_setting("strategy_profile", "alpha") or "alpha"
            profile = profile.strip().lower()
            profile = normalize_strategy_profile(profile)
            headed_raw = self.ledger.get_dashboard_setting(
                "customer_login_headed", "1" if customer_login_headed() else "0"
            )
            delta_payload = self._delta_recovery_payload()
            return DashboardSettingsOut(
                strategy_profile=profile,
                auto_scan_enabled=self._auto_scan_enabled,
                auto_scan_interval_minutes=self._auto_scan_interval,
                execution_mode=mode if mode in {"dry_run", "live"} else "dry_run",
                live_confirmed=self._confirm_live and mode == "live",
                customer_login_headed=headed_raw == "1",
                telegram_clean_leg_alerts=self._telegram_clean_leg_alerts,
                telegram_forward_chat_ids=",".join(
                    self._resolved_forward_chat_ids()
                ),
                place_accas=self._place_accas,
                strategy=self._strategy_from_settings(self._settings_for_customer()),
                delta_recovery=(
                    DeltaRecoveryOut(**delta_payload) if delta_payload else None
                ),
            )

    def _already_confirmed_live(self) -> bool:
        """True when this account is already in confirmed Live Auto-Place mode."""
        current_mode = (
            self.ledger.get_dashboard_setting("execution_mode", "dry_run") or "dry_run"
        ).strip().lower()
        if current_mode != "live":
            return False
        if self._confirm_live:
            return True
        return self.ledger.get_dashboard_setting("live_confirmed", "0") == "1"

    def update_settings(self, patch: DashboardSettingsUpdate) -> DashboardSettingsOut:
        with self._lock:
            # Validate dry_run → live confirmation BEFORE any other mutations so a
            # rejected switch never partially writes strategy_profile / etc.
            transitioning_into_live = False
            if patch.execution_mode is not None:
                mode = patch.execution_mode.strip().lower()
                if mode not in {"dry_run", "live"}:
                    raise ValueError("execution_mode must be dry_run or live")
                if mode == "live":
                    if not self._already_confirmed_live():
                        phrase_ok = (
                            (patch.live_confirm_phrase or "").strip()
                            == LIVE_CONFIRM_PHRASE
                        )
                        box_ok = bool(patch.live_confirm_checkbox)
                        if not (phrase_ok and box_ok):
                            raise PermissionError(
                                "Switching to Live Auto-Place requires typing "
                                f"'{LIVE_CONFIRM_PHRASE}' and checking the safety box"
                            )
                        transitioning_into_live = True
                # else: dry_run — no confirmation required

            if patch.strategy_profile is not None:
                profile = patch.strategy_profile.strip().lower()
                if profile not in VALID_STRATEGY_PROFILES:
                    raise ValueError(f"strategy_profile must be one of {VALID_STRATEGY_PROFILES}")
                self.ledger.set_dashboard_setting("strategy_profile", profile)
                self.ledger.log_activity(
                    f"Strategy profile switched to {profile.title()}",
                    category="settings",
                )

            if patch.customer_login_headed is not None:
                self.ledger.set_dashboard_setting(
                    "customer_login_headed", "1" if patch.customer_login_headed else "0"
                )
                self.ledger.log_activity(
                    "Customer SportyBet login browser: "
                    + ("headed" if patch.customer_login_headed else "headless"),
                    category="settings",
                )

            if patch.auto_scan_interval_minutes is not None:
                self._auto_scan_interval = patch.auto_scan_interval_minutes
                self.ledger.set_dashboard_setting(
                    "auto_scan_interval_minutes", str(self._auto_scan_interval)
                )

            if patch.strategy is not None:
                data = patch.strategy.model_dump()
                self._dash.strategy_overrides = dict(data)
                self.ledger.set_dashboard_setting(
                    "strategy_json",
                    json.dumps(data),
                )

            if patch.execution_mode is not None:
                mode = patch.execution_mode.strip().lower()
                if mode == "live":
                    if transitioning_into_live:
                        self._confirm_live = True
                        self.ledger.set_dashboard_setting("live_confirmed", "1")
                        self.ledger.set_dashboard_setting("execution_mode", "live")
                        self.ledger.log_activity(
                            "Execution mode set to LIVE AUTO-PLACE (explicit confirmation)",
                            level="warning",
                            category="settings",
                        )
                    # Already confirmed live: keep mode; do not re-log or re-demand phrase.
                else:
                    self._confirm_live = False
                    self.ledger.set_dashboard_setting("live_confirmed", "0")
                    self.ledger.set_dashboard_setting("execution_mode", "dry_run")
                    self.ledger.log_activity(
                        "Execution mode set to Dry-Run / Booking Code Only",
                        category="settings",
                    )

            if patch.auto_scan_enabled is not None:
                self._auto_scan_enabled = patch.auto_scan_enabled
                self.ledger.set_dashboard_setting(
                    "auto_scan_enabled", "1" if self._auto_scan_enabled else "0"
                )
                if self._auto_scan_enabled:
                    if self.customer_id == OWNER_CUSTOMER_ID:
                        self._ensure_auto_scan_thread()
                    else:
                        self._ensure_customer_auto_scan_thread(self.customer_id)
                    self._schedule_next_auto_scan()
                    self.ledger.log_activity(
                        f"Auto-scan ON every {self._auto_scan_interval} min",
                        category="settings",
                    )
                else:
                    self._auto_scan_next_at = None
                    self.ledger.log_activity("Auto-scan OFF", category="settings")

            if patch.telegram_clean_leg_alerts is not None:
                self._telegram_clean_leg_alerts = bool(
                    patch.telegram_clean_leg_alerts
                )
                self.ledger.set_dashboard_setting(
                    "telegram_clean_leg_alerts",
                    "1" if self._telegram_clean_leg_alerts else "0",
                )
                self.ledger.log_activity(
                    "Telegram clean-leg alerts "
                    + ("ON" if self._telegram_clean_leg_alerts else "OFF"),
                    category="settings",
                )

            if patch.place_accas is not None:
                self._place_accas = bool(patch.place_accas)
                self.ledger.set_dashboard_setting(
                    "place_accas",
                    "1" if self._place_accas else "0",
                )
                self.ledger.log_activity(
                    "Place acca bets "
                    + ("ON" if self._place_accas else "OFF (book/share only for owner)"),
                    category="settings",
                )

            if patch.telegram_forward_chat_ids is not None:
                from tt_elite_bot.config import parse_telegram_forward_chat_ids

                ids = parse_telegram_forward_chat_ids(patch.telegram_forward_chat_ids)
                self._telegram_forward_override_set = True
                self._telegram_forward_chat_ids = ids
                csv = ",".join(ids)
                self.ledger.set_dashboard_setting(
                    "telegram_forward_chat_ids", csv
                )
                self.ledger.log_activity(
                    "Telegram forward chat ids updated "
                    + (f"({len(ids)} chat(s))" if ids else "(cleared)"),
                    category="settings",
                )

            if patch.loss_streak_override is not None:
                streak = int(patch.loss_streak_override)
                # Baseline = raw Bet History streak last observed (fall back to the
                # stored streak if no history sync has run since the upgrade).
                baseline = max(
                    self._history_int_meta("last_history_loss_streak"),
                    self.ledger.get_consecutive_losses(),
                    self._history_int_meta("loss_streak_reset_offset"),
                )
                if streak < baseline:
                    # Keep the acknowledged losses out of future history syncs.
                    self.ledger.set_meta(
                        "loss_streak_reset_offset", str(baseline - streak)
                    )
                else:
                    self.ledger.set_meta("loss_streak_reset_offset", "0")
                if streak < baseline:
                    self.ledger.set_dashboard_setting("sync_loss_streak_next", "0")
                self.ledger.set_consecutive_losses(streak)
                # Manual override clears an active kill switch only when under max.
                max_streak = self.get_settings().strategy.max_consecutive_losses
                if streak < max_streak and self.ledger.is_kill_switch_active():
                    self.ledger.reset_kill_switch()
                    self.ledger.set_consecutive_losses(streak)
                elif streak >= max_streak and not self.ledger.is_kill_switch_active():
                    self.ledger.activate_kill_switch(
                        reason=(
                            f"Manual streak override {streak} "
                            f"(limit {max_streak})"
                        )
                    )
                self.ledger.log_activity(
                    f"Loss streak manually set to {streak}",
                    category="settings",
                )

            if patch.sync_loss_streak:
                self.ledger.set_dashboard_setting("sync_loss_streak_next", "1")
                self.ledger.log_activity(
                    "Loss streak sync from SportyBet Bet History requested",
                    category="settings",
                )

            store = DeltaRecoveryStore(self.ledger)
            if patch.delta_base_target_ngn is not None:
                state = store.set_base_target(float(patch.delta_base_target_ngn))
                self.ledger.log_activity(
                    f"Delta base target set to ₦{state.base_target_ngn:.0f}",
                    category="settings",
                )
            if patch.reset_delta_recovery:
                state = store.reset(
                    base_target_ngn=(
                        float(patch.delta_base_target_ngn)
                        if patch.delta_base_target_ngn is not None
                        else None
                    )
                )
                self.ledger.log_activity(
                    (
                        "Delta recovery reset via settings: "
                        f"step={state.step} cycle_lost=₦{state.cycle_lost_ngn:.0f} "
                        f"base=₦{state.base_target_ngn:.0f}"
                    ),
                    category="settings",
                )

            return self.get_settings()

    def _history_int_meta(self, key: str) -> int:
        """Read a per-customer integer meta value (missing/invalid -> 0)."""
        try:
            return max(0, int(self.ledger.get_meta(key, "0") or "0"))
        except (TypeError, ValueError):
            return 0

    def _apply_history_streak(self, streak: int, *, source: str) -> None:
        """Persist streak from Bet History and trip/clear owner kill switch as needed.

        Honours a reset baseline: after **Reset Streak** (or a manual override
        below the Bet History streak) the losses already acknowledged are stored
        in ``loss_streak_reset_offset`` and subtracted from the raw Bet History
        streak, so Scan/Refresh cannot bring the old streak straight back.
        """
        settings = self.effective_settings()
        max_streak = settings.max_consecutive_losses
        raw_streak = max(0, int(streak))
        self.ledger.set_meta("last_history_loss_streak", str(raw_streak))
        offset = self._history_int_meta("loss_streak_reset_offset")

        explicit_sync = (
            self.ledger.get_dashboard_setting("sync_loss_streak_next", "0") == "1"
        )
        if explicit_sync:
            # User asked to honour raw Bet History again.
            self.ledger.set_dashboard_setting("sync_loss_streak_next", "0")
            offset = 0
        elif offset > 0 and raw_streak < offset:
            # A win (raw 0) or a shorter run means the old losing run is over.
            offset = 0
        if offset != self._history_int_meta("loss_streak_reset_offset"):
            self.ledger.set_meta("loss_streak_reset_offset", str(offset))

        streak = max(0, raw_streak - offset)
        self.ledger.set_consecutive_losses(streak)
        delta_profile = (
            normalize_strategy_profile(
                getattr(settings, "strategy_profile", "alpha")
            )
            == "delta"
        )
        # Only the owner's personal bot uses the 5R Bet History kill switch.
        # Delta never trips or is blocked by 5R.
        if self.customer_id == OWNER_CUSTOMER_ID and not delta_profile:
            if streak >= max_streak:
                if not self.ledger.is_kill_switch_active():
                    self.ledger.activate_kill_switch(
                        reason=(
                            f"{streak} consecutive losses from SportyBet Bet History "
                            f"(limit {max_streak}) via {source}"
                        )
                    )
            elif self.ledger.is_kill_switch_active():
                # History says under limit — clear auto-tripped switch but keep streak.
                self.ledger.reset_kill_switch()
                self.ledger.set_consecutive_losses(streak)
        message = f"Synced loss streak={streak} from Bet History ({source})"
        if offset > 0:
            message = (
                f"Synced loss streak={streak} from Bet History "
                f"({source}; raw={raw_streak}, reset offset={offset})"
            )
        elif explicit_sync:
            message += " (explicit re-sync requested; reset baseline cleared)"
        self.ledger.log_activity(message, category="risk")

    # ------------------------------------------------------------------ status

    def _next_stake(self, balance: Optional[float]) -> Optional[float]:
        if balance is None:
            return None
        settings = self.effective_settings()
        guards = Guardrails(settings, self.ledger)
        # Delta stake depends on combined odds; preview at min_acca_odds floor.
        odds = None
        if guards.is_delta_profile():
            odds = float(getattr(settings, "min_acca_odds", 2.0) or 2.0)
        plan = guards.size_stake(balance, share=1.0, total_odds=odds)
        return plan.stake_ngn

    def _delta_recovery_payload(self) -> Optional[dict[str, Any]]:
        """Expose Model A state when on delta, or when a cycle is in progress."""
        store = DeltaRecoveryStore(self.ledger)
        state = store.get_state()
        profile = normalize_strategy_profile(
            self.ledger.get_dashboard_setting("strategy_profile", "alpha")
        )
        if profile == "delta" or state.step > 1 or state.cycle_lost_ngn > 0:
            return state.as_dict()
        return None

    def _ledger_open_ticket_count(self) -> int:
        return sum(
            1
            for t in self.ledger.list_tickets(limit=500)
            if str(t.get("status") or "") == "open"
        )

    def _session_for_status(self) -> SessionStatusOut:
        """Session payload with ledger open-ticket count + observed-at."""
        return self._session.model_copy(
            update={
                "balance_ngn": self._balance_ngn,
                "balance_observed_at": self._balance_observed_at,
                "next_stake_ngn": self._next_stake(self._balance_ngn),
                "open_bets": self._ledger_open_ticket_count(),
            }
        )

    def _record_balance_observation(
        self,
        bal: Any,
        *,
        settings: Optional[Settings] = None,
        detail: str = "",
    ) -> bool:
        """
        Apply a BalanceSnapshot only when readable.

        Masked / unparseable SportyBet balance text must not update
        ``balance_observed_at``, ``_balance_ngn``, or start-of-day balance.
        Returns True when the observation was accepted.
        """
        settings = settings or self.effective_settings()
        readable = bool(getattr(bal, "readable", True))
        raw = str(getattr(bal, "raw_text", "") or "")
        if not readable:
            self.ledger.log_activity(
                "Balance read ignored (masked/unparseable"
                f"{': ' + raw[:80] if raw else ''}) — "
                "balance_observed_at not updated",
                level="warning",
                category="session",
            )
            return False
        try:
            value = float(bal.available_ngn)
        except (TypeError, ValueError):
            return False
        observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self._balance_ngn = value
            self._balance_observed_at = observed_at
            self._session = self._session.model_copy(
                update={
                    "balance_ngn": value,
                    "balance_observed_at": observed_at,
                    "next_stake_ngn": self._next_stake(value),
                    "open_bets": self._ledger_open_ticket_count(),
                    "detail": detail or self._session.detail,
                }
            )
        self.ledger.set_meta("balance_observed_at", observed_at)
        self.ledger.set_meta("balance_ngn_last", f"{value:.4f}")
        # A verified numeric read supersedes any prior balance-read block
        # (for example BALANCE_UNREADABLE).  The block is balance-specific;
        # lifecycle, pause, and live-confirmation gates are evaluated separately.
        self._clear_placement_block()
        self._note_start_of_day_balance(value, settings=settings)
        return True

    def _mark_history_read(self) -> None:
        """Record last successful SportyBet Bet History read (UTC Z)."""
        when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.ledger.set_meta("last_bet_history_read_at", when)

    def _balance_freshness(
        self, *, settings: Optional[Settings] = None
    ) -> tuple[str, Optional[float]]:
        """
        Return (fresh|aging|stale|unavailable, age_seconds).

        Defaults: fresh < 30m, aging 30–60m, stale > 60m.
        """
        settings = settings or self.effective_settings()
        observed = self._balance_observed_at or self.ledger.get_meta(
            "balance_observed_at"
        )
        if not observed:
            return "unavailable", None
        try:
            raw = str(observed).replace("Z", "+00:00")
            when = datetime.fromisoformat(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except ValueError:
            return "unavailable", None
        age = (datetime.now(timezone.utc) - when.astimezone(timezone.utc)).total_seconds()
        fresh_m = float(getattr(settings, "balance_fresh_minutes", 30.0) or 30.0)
        stale_m = float(getattr(settings, "balance_stale_minutes", 60.0) or 60.0)
        if age < fresh_m * 60.0:
            return "fresh", age
        if age < stale_m * 60.0:
            return "aging", age
        return "stale", age

    @staticmethod
    def _balance_data_label(freshness: str) -> str:
        if freshness == "fresh":
            return "observed"
        if freshness in {"aging", "stale"}:
            return f"observed_{freshness}"
        return "unavailable"

    def _placement_block_public(self) -> dict[str, Any]:
        raw = self.ledger.get_meta("placement_balance_block_json") or ""
        if not raw:
            return {
                "placement_blocked": False,
                "balance_block_code": None,
                "balance_block_customer_reason": "",
                "balance_block_admin_reason": "",
            }
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            data = {}
        blocked = bool(data.get("blocked"))
        return {
            "placement_blocked": blocked,
            "balance_block_code": (str(data.get("code") or "").strip() or None),
            "balance_block_customer_reason": (
                str(data.get("customer_reason") or CUSTOMER_BALANCE_BLOCK_REASON)
                if blocked
                else ""
            ),
            "balance_block_admin_reason": (
                str(data.get("admin_reason") or "") if blocked else ""
            ),
        }

    def _persist_placement_block(
        self, decision: BalancePlacementDecision
    ) -> None:
        payload = {
            "blocked": not decision.allowed,
            "code": decision.code or "",
            "customer_reason": decision.customer_reason
            if not decision.allowed
            else "",
            "admin_reason": decision.admin_reason if not decision.allowed else "",
            "freshness": decision.freshness,
            "updated_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        }
        self.ledger.set_meta(
            "placement_balance_block_json", json.dumps(payload)
        )
        if not decision.allowed:
            self.ledger.log_activity(
                (
                    f"Placement blocked [{decision.code}]: "
                    f"{decision.admin_reason}"
                ),
                level="warning",
                category="place",
            )

    def _clear_placement_block(self) -> None:
        self.ledger.set_meta(
            "placement_balance_block_json",
            json.dumps(
                {
                    "blocked": False,
                    "code": "",
                    "customer_reason": "",
                    "admin_reason": "",
                    "updated_at": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                }
            ),
        )

    def _ensure_verified_balance_for_placement(
        self,
        *,
        settings: Optional[Settings] = None,
        driver: Any = None,
        snapshot: Any = None,
        allow_refresh: bool = True,
    ) -> BalancePlacementDecision:
        """
        Strict fail-closed gate for NEW live placement.

        Last-known balance is never used for stake sizing when the current
        read is bad, stale, unavailable, or an aging refresh fails.
        Scanning / alerts / settlement are unaffected by this gate.
        """
        settings = settings or self.effective_settings()
        display = self._balance_ngn
        freshness, _age = self._balance_freshness(settings=settings)

        # Prefer classifying the latest snapshot when provided.
        snap = snapshot
        snap_issue = classify_snapshot_issue(snap) if snap is not None else None

        if snap is not None and snap_issue is None:
            # Successful readable snapshot — record so freshness becomes fresh.
            self._record_balance_observation(snap, settings=settings)
            freshness, _age = self._balance_freshness(settings=settings)
            display = self._balance_ngn

        decision = evaluate_balance_for_placement(
            freshness=freshness,
            display_balance_ngn=display,
            snapshot=snap,
            snapshot_issue=snap_issue,
        )

        if decision.allowed:
            self._clear_placement_block()
            return decision

        if decision.needs_refresh and allow_refresh and driver is not None:
            self.ledger.log_activity(
                decision.warning
                or "Aging balance — refreshing before placement",
                level="warning",
                category="place",
            )
            try:
                refreshed = driver.read_balance_and_bets(navigate=False)
            except Exception as exc:
                logger.warning("Aging balance refresh failed: %s", exc)
                blocked = decision_after_failed_aging_refresh(
                    freshness=freshness,
                    display_balance_ngn=display,
                    refresh_issue=BALANCE_READ_FAILED,
                )
                self._persist_placement_block(blocked)
                return blocked
            refresh_issue = classify_snapshot_issue(refreshed)
            if refresh_issue is not None:
                blocked = decision_after_failed_aging_refresh(
                    freshness=freshness,
                    display_balance_ngn=display,
                    refresh_issue=refresh_issue,
                )
                self._persist_placement_block(blocked)
                return blocked
            if not self._record_balance_observation(refreshed, settings=settings):
                blocked = decision_after_failed_aging_refresh(
                    freshness=freshness,
                    display_balance_ngn=display,
                    refresh_issue=BALANCE_AGING_REFRESH_FAILED,
                )
                self._persist_placement_block(blocked)
                return blocked
            freshness2, _ = self._balance_freshness(settings=settings)
            decision2 = evaluate_balance_for_placement(
                freshness=freshness2,
                display_balance_ngn=self._balance_ngn,
                snapshot=refreshed,
                snapshot_issue=None,
            )
            if decision2.allowed:
                self._clear_placement_block()
                return decision2
            blocked = decision_after_failed_aging_refresh(
                freshness=freshness2,
                display_balance_ngn=self._balance_ngn,
                refresh_issue=decision2.code or BALANCE_AGING_REFRESH_FAILED,
            )
            self._persist_placement_block(blocked)
            return blocked

        if decision.needs_refresh and not allow_refresh:
            # Caller must refresh; surface as block until refresh runs.
            blocked = decision_after_failed_aging_refresh(
                freshness=freshness,
                display_balance_ngn=display,
                refresh_issue=BALANCE_AGING_REFRESH_FAILED,
            )
            self._persist_placement_block(blocked)
            return blocked

        self._persist_placement_block(decision)
        return decision

    def get_status(self) -> StatusOut:
        with self._lock:
            settings = self.get_settings()
            ks_active = self.ledger.is_kill_switch_active()
            streak = self.ledger.get_consecutive_losses()
            live_enforced = (
                settings.execution_mode == "live" and settings.live_confirmed
            )
            delta_profile = settings.strategy_profile == "delta"
            telegram = TelegramNotifier(self.effective_settings())
            configured = telegram.configured
            telegram.close()
            if delta_profile:
                note = (
                    "Delta profile: 5R consecutive-loss kill switch is bypassed; "
                    "Model A recovery staking + one open 2-fold at a time."
                )
                live_enforced = False
            else:
                note = (
                    "5R halt is active and enforced — scans and live placement blocked."
                    if live_enforced and ks_active
                    else (
                        "5R halt policy is enforced in Live Auto-Place "
                        "(execution_mode=live + confirmed); "
                        "dry-run still tracks the streak and shows warnings only."
                        if live_enforced
                        else (
                            "5R halt is enforced in live automated mode only; "
                            "dry-run still tracks the streak and shows this warning."
                        )
                    )
                )
            eff = self.effective_settings()
            scan = self._scan
            # Present scan / schedule clocks in SITE_TIMEZONE (UTC stays in DB).
            scan_out = scan.model_copy(
                update={
                    "started_at": _site_iso(scan.started_at, settings=eff)
                    or scan.started_at,
                    "finished_at": _site_iso(scan.finished_at, settings=eff)
                    or scan.finished_at,
                }
            )
            blocks = [
                LegBlockOut(
                    match_key=row["match_key"],
                    reason=row["reason"],
                    source=row["source"],
                    created_at=_site_iso(row.get("created_at"), settings=eff)
                    or (row.get("created_at") or ""),
                    expires_at=_site_iso(row.get("expires_at"), settings=eff)
                    or row.get("expires_at"),
                    session_date=row.get("session_date") or "",
                )
                for row in self.ledger.get_leg_blocks()
            ]
            progress = self.ledger.daily_progress(
                balance_ngn=self._balance_ngn, settings=eff
            )
            session = self._session_for_status()
            freshness, _age = self._balance_freshness(settings=eff)
            block = self._placement_block_public()
            return StatusOut(
                session=session,
                kill_switch=KillSwitchOut(
                    active=ks_active,
                    streak=streak,
                    max_streak=settings.strategy.max_consecutive_losses,
                    reason=self.ledger.get_meta("kill_switch_reason") or "",
                    # ``enforced`` means the 5R policy applies in this mode
                    # (live + confirmed), independent of whether it is currently
                    # tripped. ``active`` reports the trip state.
                    enforced=live_enforced,
                    note=note,
                ),
                telegram=TelegramStatusOut(configured=configured),
                settings=settings,
                scan=scan_out,
                auto_scan_next_at=_site_iso(self._auto_scan_next_at, settings=eff)
                or _iso(self._auto_scan_next_at),
                balance_ngn=self._balance_ngn,
                balance_observed_at=self._balance_observed_at,
                balance_freshness=freshness,
                balance_data_label=self._balance_data_label(freshness),
                next_stake_ngn=self._next_stake(self._balance_ngn),
                placement_blocked=bool(block["placement_blocked"]),
                balance_block_code=block["balance_block_code"],
                balance_block_customer_reason=str(
                    block["balance_block_customer_reason"] or ""
                ),
                balance_block_admin_reason=str(
                    block["balance_block_admin_reason"] or ""
                ),
                leg_blocklist=blocks,
                auto_place_paused=self.ledger.is_auto_place_paused(),
                auto_place_pause_reason=self.ledger.get_auto_place_pause_reason(),
                daily_caps=DailyCapsOut(**progress),
                delta_recovery=(
                    DeltaRecoveryOut(**delta_rec)
                    if (delta_rec := self._delta_recovery_payload())
                    else None
                ),
                site_timezone=(
                    str(getattr(eff, "site_timezone", "") or "").strip()
                    or getattr(site_tz_from_settings(eff), "key", "")
                    or "America/Toronto"
                ),
                site_timezone_abbr=site_timezone_abbr(settings=eff),
            )

    # ------------------------------------------------------------------ login / refresh

    def _browser_busy_message(self) -> str:
        return (
            "Another browser action is already running "
            "(Scan / Login / Refresh / Place). Wait for it to finish."
        )

    def open_login(self) -> MessageOut:
        if not self._login_lock.acquire(blocking=False):
            return MessageOut(ok=False, message="Login window already opening")

        cid = self.customer_id

        def _worker() -> None:
            with customer_scope(cid):
                self._open_login_worker()

        threading.Thread(target=_worker, name="sportybet-login", daemon=True).start()
        return MessageOut(
            ok=True,
            message="Opening headed Chromium — sign in manually (OTP/captcha OK). "
            "Never enter your SportyBet password in this dashboard.",
        )

    def _open_login_worker(self) -> None:
        # Acquire browser lock on THIS thread (Lock ownership is thread-local).
        if not self._browser_lock.acquire(blocking=False):
            with self._lock:
                self._session = SessionStatusOut(
                    status="Unknown", detail=self._browser_busy_message()
                )
            self._login_lock.release()
            return
        try:
            settings = self.settings_for_browser(
                self.effective_settings().model_copy(update={"headed": True})
            )
            self.ledger.log_activity(
                "Opening SportyBet headed login browser", category="session"
            )
            with self._driver_factory(settings, headed=True) as driver:
                driver.login_interactive()
                try:
                    bal = driver.read_balance_and_bets(navigate=False)
                    with self._lock:
                        self._session = SessionStatusOut(
                            status="Signed In",
                            detail="Session saved to persistent Chromium profile",
                        )
                    if not self._record_balance_observation(
                        bal,
                        settings=settings,
                        detail="Session saved to persistent Chromium profile",
                    ):
                        with self._lock:
                            self._session = self._session.model_copy(
                                update={
                                    "status": "Signed In",
                                    "detail": (
                                        "Session saved; balance masked/unreadable"
                                    ),
                                    "open_bets": self._ledger_open_ticket_count(),
                                }
                            )
                except SessionWallError as exc:
                    with self._lock:
                        self._session = SessionStatusOut(
                            status="Signed Out"
                            if exc.kind == "signed_out"
                            else "Unknown",
                            detail=str(exc),
                        )
            self.ledger.log_activity(
                "Login interactive finished", category="session"
            )
        except Exception as exc:
            logger.exception("Login failed")
            friendly = humanize_playwright_error(exc)
            self.ledger.log_activity(
                f"Login failed: {friendly}", level="error", category="session"
            )
            with self._lock:
                self._session = SessionStatusOut(
                    status="Unknown", detail=f"Login error: {friendly}"
                )
        finally:
            self._browser_lock.release()
            self._login_lock.release()

    def refresh_balance(self) -> SessionStatusOut:
        settings = self.settings_for_browser()
        if not self._browser_lock.acquire(blocking=False):
            sess = SessionStatusOut(
                status="Unknown", detail=self._browser_busy_message()
            )
            with self._lock:
                self._session = sess
            return sess
        try:
            with self._driver_factory(settings, headed=settings.headed) as driver:
                # read_balance_and_bets navigates to the tournament page first
                bal = driver.read_balance_and_bets(navigate=True)
                # Always sync consecutive-loss streak from SportyBet Bet History
                # on Refresh so the dashboard matches the real account (e.g. 3/5).
                try:
                    streak = driver.sync_loss_streak_from_history(navigate=True)
                    self._apply_history_streak(streak, source="refresh")
                    self._mark_history_read()
                    # Return to tournament page after history navigation
                    driver.goto_tournament()
                except Exception as exc:
                    logger.warning("Bet history streak sync on refresh failed: %s", exc)
                    self.ledger.log_activity(
                        f"Bet history streak sync failed: {exc}",
                        level="warning",
                        category="risk",
                    )
                detail = (
                    f"Balance refreshed; loss streak="
                    f"{self.ledger.get_consecutive_losses()}"
                )
                with self._lock:
                    self._session = SessionStatusOut(
                        status="Signed In",
                        detail=detail,
                        open_bets=self._ledger_open_ticket_count(),
                    )
                if self._record_balance_observation(
                    bal, settings=settings, detail=detail
                ):
                    self.ledger.log_activity(
                        f"Balance refreshed: ₦{float(bal.available_ngn):,.2f}",
                        category="session",
                    )
                else:
                    with self._lock:
                        self._session = self._session.model_copy(
                            update={
                                "status": "Signed In",
                                "detail": (
                                    "Balance masked/unreadable; "
                                    "previous observation kept; "
                                    f"loss streak="
                                    f"{self.ledger.get_consecutive_losses()}"
                                ),
                            }
                        )
                    self.ledger.log_activity(
                        "Balance refresh skipped — masked/unparseable balance text",
                        level="warning",
                        category="session",
                    )
                with self._lock:
                    return self._session_for_status()
        except SessionWallError as exc:
            sess = SessionStatusOut(
                status="Signed Out" if exc.kind == "signed_out" else "Unknown",
                detail=str(exc),
            )
            with self._lock:
                self._session = sess
                self._balance_ngn = None
            self.ledger.log_activity(str(exc), level="warning", category="session")
            return sess
        except (BrowserBusyError, RuntimeError) as exc:
            friendly = humanize_playwright_error(exc)
            sess = SessionStatusOut(
                status="Unknown", detail=f"Refresh error: {friendly}"
            )
            with self._lock:
                self._session = sess
            self.ledger.log_activity(
                f"Refresh failed: {friendly}", level="error", category="session"
            )
            return sess
        except Exception as exc:
            logger.exception("Refresh failed")
            friendly = humanize_playwright_error(exc)
            sess = SessionStatusOut(
                status="Unknown", detail=f"Refresh error: {friendly}"
            )
            with self._lock:
                self._session = sess
            self.ledger.log_activity(
                f"Refresh failed: {friendly}", level="error", category="session"
            )
            return sess
        finally:
            self._browser_lock.release()

    # ------------------------------------------------------------------ scan

    def get_scan_status(self) -> ScanStatusOut:
        with self._lock:
            return self._scan.model_copy()

    def get_scan_result(self) -> ScanResultOut:
        with self._lock:
            return self._last_result.model_copy(deep=True)

    def _set_scan(self, **kwargs: Any) -> None:
        with self._lock:
            self._scan = self._scan.model_copy(update=kwargs)

    def _serialize_leg(self, leg: CleanLeg) -> LegOut:
        return LegOut(
            match_id=leg.match_id,
            player_a=leg.match.player_a,
            player_b=leg.match.player_b,
            selection=leg.selection,
            odds=leg.odds,
            start_time=leg.match.start_time,
            h2h_note=leg.reason,
            h2h_win_rate=leg.h2h_win_rate,
            h2h_meetings=leg.h2h_meetings,
            h2h_strong=leg.h2h_strong,
            h2h_coin_flip=leg.h2h_coin_flip,
            form_note=leg.form_note,
            same_day_wins=leg.same_day_wins,
            same_day_losses=leg.same_day_losses,
            same_day_net=leg.same_day_net,
            opp_same_day_wins=leg.opp_same_day_wins,
            opp_same_day_losses=leg.opp_same_day_losses,
            opp_same_day_net=leg.opp_same_day_net,
            fade_cold_opp=bool(leg.fade_cold_opp),
            tournament_id=getattr(leg.match, "tournament_id", "") or "",
            tournament_name=getattr(leg.match, "tournament_name", "") or "",
        )

    @staticmethod
    def _legs_payload_with_booking(
        ticket: AccaTicket, book_legs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Merge scan-time metadata with SportyBet booking odds per leg."""
        payload: list[dict[str, Any]] = []
        for i, leg in enumerate(ticket.legs):
            booked = book_legs[i] if i < len(book_legs) else {}
            scan_odds = float(leg.odds)
            try:
                booking_odds = float(booked.get("odds") or scan_odds)
            except (TypeError, ValueError):
                booking_odds = scan_odds
            payload.append(
                {
                    "match_id": leg.match_id,
                    "game_id": leg.match.game_id,
                    "player_a": leg.match.player_a,
                    "player_b": leg.match.player_b,
                    "selection": leg.selection,
                    "side_index": int(getattr(leg.match, "side_index", 0) or 0),
                    "odds": scan_odds,
                    "scan_odds": scan_odds,
                    "booking_odds": booking_odds,
                    "odds_drift": round(booking_odds - scan_odds, 4),
                    "start_time": leg.match.start_time,
                    "h2h_note": leg.reason,
                    "same_day_wins": leg.same_day_wins,
                    "same_day_losses": leg.same_day_losses,
                    "same_day_net": leg.same_day_net,
                    "opp_same_day_wins": leg.opp_same_day_wins,
                    "opp_same_day_losses": leg.opp_same_day_losses,
                    "opp_same_day_net": leg.opp_same_day_net,
                    "fade_cold_opp": bool(leg.fade_cold_opp),
                    "tournament_id": getattr(leg.match, "tournament_id", "") or "",
                    "tournament_name": getattr(leg.match, "tournament_name", "") or "",
                }
            )
        return payload

    def _serialize_ticket(
        self,
        ticket: AccaTicket,
        *,
        acca_id: str,
        stake_ngn: float,
        booking_code: Optional[str] = None,
        placed: bool = False,
        ticket_id: Optional[str] = None,
        place_mode: Optional[str] = None,
        place_message: str = "",
    ) -> AccaOut:
        bet_type = getattr(ticket, "bet_type", None) or (
            "single" if len(ticket.legs) == 1 else "acca"
        )
        tid, tname = ticket.ensure_tournament_tag()
        return AccaOut(
            id=acca_id,
            label=ticket.label,
            booking_code=booking_code,
            total_odds=ticket.total_odds,
            stake_ngn=stake_ngn,
            stake_share=ticket.stake_share,
            legs=[self._serialize_leg(leg) for leg in ticket.legs],
            bet_type=bet_type,
            tournament_id=tid,
            tournament_name=tname,
            placed=placed,
            ticket_id=ticket_id,
            place_mode=place_mode,
            place_message=place_message,
        )

    def _serialize_watch(self, result: StrategyResult) -> list[WatchOut]:
        # Safety net: a clean/acca-eligible selection must never also appear
        # on watch_list (UI quirk: same player in both clean_legs + watch).
        clean_keys = {
            (
                (leg.match_id or "").strip().lower(),
                (leg.selection or "").strip().lower(),
            )
            for leg in result.clean_legs
        }
        clean_sels = {
            (leg.selection or "").strip().lower()
            for leg in result.clean_legs
            if (leg.selection or "").strip()
        }
        out: list[WatchOut] = []
        for w in result.watch_list:
            key = (
                (w.match.match_id or "").strip().lower(),
                (w.match.selection or "").strip().lower(),
            )
            sel = (w.match.selection or "").strip().lower()
            if key in clean_keys or (sel and sel in clean_sels):
                continue
            out.append(
                WatchOut(
                    match_id=w.match.match_id,
                    player_a=w.match.player_a,
                    player_b=w.match.player_b,
                    selection=w.match.selection,
                    odds=w.match.odds,
                    reason=w.reason,
                    start_time=w.match.start_time,
                    h2h_win_rate=w.h2h_win_rate,
                    h2h_meetings=w.h2h_meetings,
                    form_note=w.form_note,
                    opp_same_day_wins=w.opp_same_day_wins,
                    opp_same_day_losses=w.opp_same_day_losses,
                    opp_same_day_net=w.opp_same_day_net,
                    fade_cold_opp=bool(w.fade_cold_opp),
                )
            )
        return out

    def _is_live_auto_place(self) -> bool:
        """True when live dual-confirm + lifecycle + kill switch allow place."""
        ok, _reasons = self.evaluate_placement_allowed(include_balance=False)
        return ok

    def _best_effort_clear_slip(self, driver: Any, *, context: str) -> None:
        try:
            driver.clear_betslip(require_empty=False)
        except Exception as exc:
            logger.warning("Best-effort clear_betslip after %s failed: %s", context, exc)

    def _ticket_still_before_kickoff_buffer(self, ticket: AccaTicket) -> bool:
        """True when every leg is still outside the placement kickoff buffer."""
        settings = self.effective_settings()
        buffer = float(
            getattr(settings, "min_minutes_to_start_for_placement", 2) or 0
        )
        for leg in ticket.legs:
            start = getattr(getattr(leg, "match", None), "start_time", None)
            if match_too_close_to_start(
                start,
                min_minutes=buffer,
                settings=settings,
            ):
                return False
        return bool(ticket.legs)

    def _block_acca_legs(
        self,
        ticket: AccaTicket,
        *,
        booking_code: str = "",
        ticket_id: Optional[str] = None,
        source: str = "placed_acca",
        conflict_bucket: Optional[set[str]] = None,
    ) -> None:
        """
        Persist per-leg acca blocks so a fixture in an open/unsettled acca
        cannot enter another acca on a later scan (singles stay eligible).
        """
        from tt_elite_bot.bet_history import ticket_display_label

        settings = self.effective_settings()
        code = ticket_display_label(
            {"booking_code": booking_code, "ticket_id": ticket_id}
        )
        for leg in ticket.legs:
            if conflict_bucket is not None:
                conflict_bucket.add(leg.match_key)
            expires = acca_block_expires_at(
                getattr(leg.match, "start_time", None),
                settings=settings,
            )
            self.ledger.add_leg_block(
                leg.match_key,
                reason=f"Open acca {code}: {leg.selection}",
                source=source,
                expires_at=expires,
                bet_type=BET_TYPE_ACCA,
            )
            self.ledger.log_activity(
                f"Acca excluded: {leg.selection} (open acca {code})",
                level="info",
                category="place",
            )

    def _seed_open_acca_blocks_from_tickets(self) -> int:
        """
        Seed ``open_bet`` acca blocks from our own open tickets.

        Covers tickets placed before a deploy (e.g. T8050N) when Bet History
        scrape misses or mis-pairs legs. Each leg is keyed by its own
        ``game_id`` / fixture id — never by cross-card name pairs.

        Also includes ``reconciliation_pending`` tickets (treated as open for
        duplicate prevention even if local status is already settled).
        """
        settings = self.effective_settings()
        customer_id = self.customer_id
        seeded = 0
        for ticket in self.ledger.tickets_treated_as_open_for_exclusion(
            customer_id=customer_id, limit=200
        ):
            legs = list(ticket.get("legs") or [])
            kind = str(ticket.get("bet_type") or "").strip().lower()
            if not kind:
                kind = "single" if len(legs) <= 1 else BET_TYPE_ACCA
            if kind != BET_TYPE_ACCA or len(legs) < 2:
                continue
            code = (
                str(ticket.get("booking_code") or "").strip()
                or str(ticket.get("ticket_id") or "").strip()
                or "ticket"
            )
            pending = (
                str(ticket.get("status") or "").strip().lower()
                == "reconciliation_pending"
                or str(ticket.get("ticket_id") or "")
                in self.ledger.reconciliation_pending_ticket_ids(
                    customer_id=customer_id
                )
            )
            for leg in legs:
                if not isinstance(leg, dict):
                    continue
                key = match_key_from_leg_payload(leg)
                if not key:
                    continue
                selection = str(leg.get("selection") or "").strip() or key
                expires = acca_block_expires_at(
                    leg.get("start_time"),
                    settings=settings,
                )
                reason_prefix = (
                    "Reconciliation-pending acca"
                    if pending
                    else f"Open acca {code}"
                )
                self.ledger.add_leg_block(
                    key,
                    reason=f"{reason_prefix}: {selection}",
                    source="open_bet",
                    expires_at=expires,
                    bet_type=BET_TYPE_ACCA,
                )
                self.ledger.log_activity(
                    f"Acca excluded: {selection} (open ticket {code})",
                    level="info",
                    category="scan",
                )
                seeded += 1
        if seeded:
            self.ledger.log_activity(
                f"Seeded {seeded} open-acca block(s) from tickets table",
                category="scan",
            )
        seeded += self._seed_exclusion_from_reconciliation_pending()
        return seeded

    def _seed_exclusion_from_reconciliation_pending(self) -> int:
        """
        Treat reconciliation_pending tickets as open for leg exclusion.

        Prevents duplicate placement while open-bets vs history disagree.
        Does not change settlement outcomes.
        """
        settings = self.effective_settings()
        customer_id = self.customer_id
        pending_ids = self.ledger.reconciliation_pending_ticket_ids(
            customer_id=customer_id
        )
        if not pending_ids:
            return 0
        seeded = 0
        for ticket in self.ledger.tickets_treated_as_open_for_exclusion(
            customer_id=customer_id, limit=200
        ):
            tid = str(ticket.get("ticket_id") or "")
            if tid not in pending_ids and str(
                ticket.get("status") or ""
            ).strip().lower() != "reconciliation_pending":
                continue
            legs = list(ticket.get("legs") or [])
            kind = str(ticket.get("bet_type") or "").strip().lower()
            if not kind:
                kind = "single" if len(legs) <= 1 else BET_TYPE_ACCA
            code = (
                str(ticket.get("booking_code") or "").strip()
                or tid
                or "pending"
            )
            for leg in legs:
                if not isinstance(leg, dict):
                    continue
                key = match_key_from_leg_payload(leg)
                if not key:
                    continue
                selection = str(leg.get("selection") or "").strip() or key
                expires = None
                if kind == BET_TYPE_ACCA:
                    expires = acca_block_expires_at(
                        leg.get("start_time"),
                        settings=settings,
                    )
                self.ledger.add_leg_block(
                    key,
                    reason=(
                        f"Reconciliation-pending {kind} {code}: {selection}"
                    ),
                    source="open_bet",
                    expires_at=expires,
                    bet_type=kind if kind in {"single", BET_TYPE_ACCA} else "single",
                )
                seeded += 1
        if seeded:
            self.ledger.log_activity(
                f"Seeded {seeded} reconciliation-pending exclusion block(s)",
                category="scan",
            )
        return seeded

    def _log_acca_block_exclusions(self, exclude_keys: set[str]) -> None:
        """Log typed acca blocks that will keep legs out of this rebuild."""
        if not exclude_keys:
            return
        for row in self.ledger.get_leg_blocks():
            if (row.get("bet_type") or "").strip().lower() != BET_TYPE_ACCA:
                continue
            mk = str(row.get("match_key") or "")
            if mk not in exclude_keys:
                continue
            reason = str(row.get("reason") or "open acca")
            self.ledger.log_activity(
                f"Acca excluded: {mk} ({reason})",
                level="info",
                category="place",
            )

    def _note_start_of_day_balance(
        self, balance_ngn: float, *, settings: Optional[Settings] = None
    ) -> Optional[float]:
        """Capture first balance after America/Toronto midnight as SoD baseline."""
        settings = settings or self.effective_settings()
        day = site_session_date(settings)
        prior = self.ledger.get_start_of_day_balance(day=day)
        sod = self.ledger.note_balance_observation(
            balance_ngn, day=day, settings=settings
        )
        if prior is None and sod is not None:
            self.ledger.log_activity(
                f"Start-of-day balance set for {day}: ₦{sod:,.2f} "
                f"(first balance read after America/Toronto midnight)",
                category="risk",
            )
        return sod

    def _alert_daily_gate_once(
        self,
        *,
        kind: str,
        reason_code: str,
        detail: str,
        legs: Optional[list[str]] = None,
    ) -> None:
        """Activity-log every hit; Telegram at most once per site day per kind."""
        self.ledger.log_activity(
            detail,
            level="warning",
            category="place",
        )
        if not self.ledger.claim_once_per_day_alert(kind):
            return
        self._alert_placement(
            reason_code=reason_code,
            detail=detail,
            legs=legs,
            next_action="scanning continues; no new placements today",
        )

    def _alert_placement(
        self,
        *,
        reason_code: str,
        detail: str,
        legs: Optional[list[str]] = None,
        next_action: str = "",
    ) -> None:
        try:
            TelegramNotifier(self.effective_settings()).alert_placement_issue(
                reason_code=reason_code,
                detail=detail,
                legs=legs,
                next_action=next_action,
            )
        except Exception as exc:
            logger.warning("Placement alert failed: %s", exc)

    def _process_qualify_ticket(
        self,
        *,
        driver: Any,
        guards: Guardrails,
        ticket: AccaTicket,
        balance_ngn: float,
        live_auto: bool,
        booking_codes: list[str],
        forward_telegram: bool = False,
    ) -> tuple[AccaOut, dict[str, Any]]:
        """
        Dry-run: Book Bet only → capture booking code → paper ticket.
        Never clicks Place Bet.

        Live Auto-Place: preflight (no lock) → acquire lock → add legs →
        set stake → Place Bet → Confirm → read booking/share code from the
        success modal → persist LIVE ticket. Book Bet is never used live
        unless ``live_auto`` is False (paper book path), e.g. owner with
        ``place_accas=False``.
        Duplicate locks are released on every non-placed outcome (abort,
        drift, failure, exception) and kept only when the bet is placed.

        ``forward_telegram`` forces group forwarding for paper bookings
        (owner place_accas=off while still in live mode).

        Returns ``(AccaOut, place_meta)`` where place_meta has reason_code,
        place_clicked, conflict_match_keys, combo_signature.
        """
        # Each single/acca is sized from the full stake_pct of current balance
        # (delta uses Model A recovery sizing against combined odds).
        plan = guards.size_stake(
            balance_ngn,
            share=1.0,
            total_odds=float(getattr(ticket, "total_odds", 0.0) or 0.0),
        )
        bet_type = getattr(ticket, "bet_type", None) or (
            "single" if len(ticket.legs) == 1 else "acca"
        )
        delta_mode = guards.is_delta_profile()
        # Singles cannot clear the multi-leg acca odds floor.
        min_total = 1.0 if bet_type == "single" else None
        acca_id = str(uuid.uuid4())
        code: Optional[str] = None
        booking_odds: Optional[float] = None
        book_legs: list[dict[str, Any]] = []
        placed = False
        ticket_id: Optional[str] = None
        place_mode = "live" if live_auto else "paper"
        place_message = ""
        reason_code = ""
        place_clicked = False
        conflict_keys: list[str] = []
        lock_acquired = False
        sig = combo_signature(ticket)

        def _meta() -> dict[str, Any]:
            return {
                "reason_code": reason_code,
                "place_clicked": place_clicked,
                "conflict_match_keys": list(conflict_keys),
                "combo_signature": sig,
            }

        below_min = guards.below_min_stake_reason(plan)
        if below_min:
            place_message = below_min
            reason_code = REASON_PREFLIGHT
            self.ledger.log_activity(
                f"Skipped {ticket.label}: {place_message}",
                level="warning",
                category="place",
            )
            if delta_mode and (
                "insufficient balance" in place_message.lower()
                or "delta stake" in place_message.lower()
            ):
                self._alert_placement(
                    reason_code=REASON_PREFLIGHT,
                    detail=place_message,
                    legs=ticket_leg_labels(ticket),
                    next_action="wait for balance / settlement; no partial stake",
                )
            return (
                self._serialize_ticket(
                    ticket,
                    acca_id=acca_id,
                    stake_ngn=plan.stake_ngn,
                    booking_code=None,
                    placed=False,
                    ticket_id=None,
                    place_mode=place_mode,
                    place_message=place_message,
                ),
                _meta(),
            )

        if live_auto:
            ticket_id = str(uuid.uuid4())
            pre = guards.preflight(
                balance_ngn=balance_ngn,
                ticket=ticket,
                confirm_live=True,
                ticket_id=ticket_id,
                require_live=True,
                acquire_lock=False,
            )
            if not pre.allowed or pre.stake is None:
                place_message = "; ".join(pre.reasons) or "preflight denied"
                if any("sportybet_daily_limit" in r.lower() for r in pre.reasons):
                    reason_code = REASON_SPORTYBET_DAILY_LIMIT
                elif any("max_daily_bets" in r.lower() for r in pre.reasons):
                    reason_code = REASON_DAILY_BET_CAP
                elif any("daily_profit_target" in r.lower() for r in pre.reasons):
                    reason_code = REASON_PROFIT_TARGET
                elif any("Duplicate" in r for r in pre.reasons):
                    reason_code = REASON_DUPLICATE_LOCK
                else:
                    reason_code = REASON_PREFLIGHT
                skip_msg = (
                    f"Live auto-place skipped for {ticket.label}: {place_message}"
                )
                if reason_code in {
                    REASON_DAILY_BET_CAP,
                    REASON_PROFIT_TARGET,
                    REASON_SPORTYBET_DAILY_LIMIT,
                }:
                    alert_kind = {
                        REASON_DAILY_BET_CAP: "max_daily_bets",
                        REASON_PROFIT_TARGET: "daily_profit_target",
                        REASON_SPORTYBET_DAILY_LIMIT: "sportybet_daily_limit",
                    }[reason_code]
                    self._alert_daily_gate_once(
                        kind=alert_kind,
                        reason_code=reason_code,
                        detail=skip_msg,
                        legs=ticket_leg_labels(ticket),
                    )
                else:
                    self.ledger.log_activity(
                        skip_msg,
                        level="warning",
                        category="place",
                    )
                    self._alert_placement(
                        reason_code=reason_code,
                        detail=place_message,
                        legs=ticket_leg_labels(ticket),
                        next_action="rebuild or skip",
                    )
                return (
                    self._serialize_ticket(
                        ticket,
                        acca_id=acca_id,
                        stake_ngn=plan.stake_ngn,
                        booking_code=None,
                        placed=False,
                        ticket_id=None,
                        place_mode="live",
                        place_message=place_message,
                    ),
                    _meta(),
                )
            plan = pre.stake

        try:
            # Always re-assert TT Elite page before clicking —
            # H2H / Bet History must never leave us stranded.
            driver.ensure_on_tt_elite_page()

            if not live_auto:
                # Dry-Run / Booking Code Only: Book Bet, never Place Bet.
                book = driver.generate_booking_code(ticket.legs, plan.stake_ngn)
                code = _sanitize_booking_code(book.booking_code) or book.booking_code
                booking_odds = float(book.total_odds or ticket.total_odds)
                book_legs = list(book.legs or [])
                if code:
                    booking_codes.append(code)
                legs_payload = self._legs_payload_with_booking(ticket, book_legs)
                ticket_id = str(uuid.uuid4())
                self.ledger.record_open_ticket(
                    ticket_id,
                    booking_code=code,
                    total_odds=ticket.total_odds,
                    stake_ngn=plan.stake_ngn,
                    legs=legs_payload,
                    scan_odds=ticket.total_odds,
                    booking_odds=booking_odds,
                    mode="paper",
                    bet_type=bet_type,
                )
                # Paper/dry-run bookings do not advance Model A recovery.
                if forward_telegram:
                    place_message = (
                        f"Booking code {code} captured "
                        f"(paper {bet_type}; live place skipped)"
                    )
                    alert_mode = "paper"
                    alert_dry_run = False
                else:
                    place_message = (
                        f"Booking code {code} captured (dry-run {bet_type})"
                    )
                    alert_mode = "dry_run"
                    alert_dry_run = True
                try:
                    TelegramNotifier(self.effective_settings()).alert_booking(
                        booking_code=code or "unknown",
                        stake_ngn=plan.stake_ngn,
                        ticket=ticket,
                        mode=alert_mode,
                        dry_run=alert_dry_run,
                        played_legs=book_legs,
                        played_total_odds=booking_odds,
                        forward=True if forward_telegram else None,
                    )
                except Exception as exc:
                    logger.warning("Telegram dry-run booking alert failed: %s", exc)
                return (
                    self._serialize_ticket(
                        ticket,
                        acca_id=acca_id,
                        stake_ngn=plan.stake_ngn,
                        booking_code=code,
                        placed=False,
                        ticket_id=ticket_id,
                        place_mode="paper",
                        place_message=place_message,
                    ),
                    _meta(),
                )

            # LIVE: no Book Bet — Place → Confirm → success-modal code.
            # Acquire duplicate lock only immediately before Place Bet.
            assert ticket_id is not None
            lock = guards.check_and_lock_ticket(ticket, ticket_id=ticket_id)
            if not lock.allowed:
                place_message = "; ".join(lock.reasons) or "duplicate lock denied"
                reason_code = REASON_DUPLICATE_LOCK
                self._best_effort_clear_slip(driver, context="duplicate-lock deny")
                self.ledger.log_activity(
                    place_message, level="warning", category="place"
                )
                self._alert_placement(
                    reason_code=reason_code,
                    detail=place_message,
                    legs=ticket_leg_labels(ticket),
                    next_action="rebuild with exclusions",
                )
                return (
                    self._serialize_ticket(
                        ticket,
                        acca_id=acca_id,
                        stake_ngn=plan.stake_ngn,
                        booking_code=None,
                        placed=False,
                        ticket_id=None,
                        place_mode="live",
                        place_message=place_message,
                    ),
                    _meta(),
                )
            lock_acquired = True

            def _drift(expected_legs, **kwargs):
                if min_total is not None:
                    kwargs.setdefault("min_total_odds", min_total)
                return guards.check_odds_drift(expected_legs, **kwargs)

            place = driver.place_bet(
                ticket.legs,
                plan.stake_ngn,
                drift_checker=_drift,
                expected_total_odds=ticket.total_odds,
                navigate=False,
                min_total_odds=min_total,
            )
            place_clicked = bool(getattr(place, "place_clicked", False))
            reason_code = (
                getattr(place, "reason_code", None)
                or classify_place_failure(place.reason or "")
            )
            conflict_keys = list(getattr(place, "conflict_match_keys", None) or [])

            if place.aborted or not place.placed:
                drift_reasons = list(getattr(place, "drift_reasons", None) or [])
                place_message = f"Live place aborted: {place.reason}"
                if drift_reasons:
                    place_message += f" ({'; '.join(drift_reasons)})"
                self.ledger.log_activity(
                    place_message, level="warning", category="place"
                )
                # Lock release is handled in finally (even if Place was clicked).
                self._best_effort_clear_slip(driver, context="place abort")
                return (
                    self._serialize_ticket(
                        ticket,
                        acca_id=acca_id,
                        stake_ngn=plan.stake_ngn,
                        booking_code=None,
                        placed=False,
                        ticket_id=None,
                        place_mode="live",
                        place_message=place_message,
                    ),
                    _meta(),
                )

            code = _sanitize_booking_code(
                getattr(place, "booking_code", None)
            )
            if code:
                booking_codes.append(code)
            slip_legs = list(getattr(place, "slip_legs", None) or [])
            try:
                booking_odds = float(
                    getattr(place, "slip_total_odds", None) or ticket.total_odds
                )
            except (TypeError, ValueError):
                booking_odds = float(ticket.total_odds)
            legs_payload = self._legs_payload_with_booking(ticket, slip_legs)
            sb_tid = str(
                getattr(place, "sportybet_ticket_id", None) or ""
            ).strip() or None
            self.ledger.record_open_ticket(
                ticket_id,
                booking_code=code,
                total_odds=float(booking_odds or ticket.total_odds),
                stake_ngn=plan.stake_ngn,
                legs=legs_payload,
                scan_odds=ticket.total_odds,
                booking_odds=booking_odds,
                mode="live",
                bet_type=bet_type,
                sportybet_ticket_id=sb_tid,
            )
            if delta_mode:
                DeltaRecoveryStore(self.ledger).mark_owned_ticket(ticket_id)
            self.ledger.increment_daily_bet(plan.stake_ngn)
            self.ledger.reset_infra_failure_streak()
            placed = True
            reason_code = "OK"
            from tt_elite_bot.bet_history import ticket_display_label
            from tt_elite_bot.booking_code_capture import (
                booking_code_missing_log_line,
            )

            code_display = ticket_display_label(
                {
                    "booking_code": code,
                    "ticket_id": ticket_id,
                }
            )
            if code:
                place_message = (
                    f"LIVE {bet_type} placed — code {code_display} "
                    f"odds={booking_odds:.2f} stake=₦{plan.stake_ngn:.0f}"
                )
            else:
                place_message = booking_code_missing_log_line(
                    bet_type=str(bet_type or ""),
                    local_ticket_id=str(ticket_id or ""),
                    sportybet_ticket_id=sb_tid,
                )
            try:
                notifier = TelegramNotifier(self.effective_settings())
                if code:
                    notifier.alert_booking(
                        booking_code=code,
                        stake_ngn=plan.stake_ngn,
                        ticket=ticket,
                        mode="live",
                        dry_run=False,
                        played_legs=slip_legs,
                        played_total_odds=booking_odds,
                    )
                else:
                    # Owner chat only — never invent a code; nothing to group.
                    notifier.alert_booking_code_missing(
                        sportybet_ticket_id=sb_tid,
                        local_ticket_id=str(ticket_id or ""),
                        bet_type=str(bet_type or ""),
                    )
            except Exception as exc:
                logger.warning("Telegram live alert failed: %s", exc)
            if code:
                self.ledger.log_activity(
                    f"LIVE auto-placed {bet_type} {code_display} "
                    f"stake=₦{plan.stake_ngn:.2f} odds={booking_odds:.2f} "
                    f"for {ticket.label}",
                    level="warning",
                    category="place",
                )
            else:
                self.ledger.log_activity(
                    place_message,
                    level="warning",
                    category="place",
                )
            return (
                self._serialize_ticket(
                    ticket,
                    acca_id=acca_id,
                    stake_ngn=plan.stake_ngn,
                    booking_code=code,
                    placed=placed,
                    ticket_id=ticket_id,
                    place_mode="live",
                    place_message=place_message,
                ),
                _meta(),
            )
        except LegLockedError as exc:
            logger.warning(
                "Locked/too-close leg during %s for %s: %s",
                "live auto-place" if live_auto else "booking",
                ticket.label,
                exc,
            )
            place_message = str(exc)
            reason_code = (
                getattr(exc, "reason_code", None)
                or classify_place_failure(place_message)
            )
            if exc.match_key:
                conflict_keys = [exc.match_key]
            self._best_effort_clear_slip(driver, context="leg locked")
            self.ledger.log_activity(
                f"LEG_LOCKED for {ticket.label}: {exc}",
                level="warning",
                category="place",
            )
            return (
                self._serialize_ticket(
                    ticket,
                    acca_id=acca_id,
                    stake_ngn=plan.stake_ngn,
                    booking_code=code,
                    placed=False,
                    ticket_id=None,
                    place_mode=place_mode,
                    place_message=place_message,
                ),
                _meta(),
            )
        except Exception as exc:
            logger.warning(
                "%s during scan failed for %s: %s",
                "Live auto-place" if live_auto else "generate_booking_code",
                ticket.label,
                exc,
            )
            place_message = str(exc)
            reason_code = classify_place_failure(place_message)
            self._best_effort_clear_slip(driver, context="qualify exception")
            self.ledger.log_activity(
                (
                    f"{'Live auto-place' if live_auto else 'Booking code'} "
                    f"failed for {ticket.label}: {exc}"
                ),
                level="warning",
                category="scan",
            )
            return (
                self._serialize_ticket(
                    ticket,
                    acca_id=acca_id,
                    stake_ngn=plan.stake_ngn,
                    booking_code=code,
                    placed=False,
                    ticket_id=None,
                    place_mode=place_mode,
                    place_message=place_message,
                ),
                _meta(),
            )
        finally:
            # Keep locks only when the bet was confirmed placed.
            if lock_acquired and not placed and ticket_id:
                try:
                    guards.release_ticket_lock(ticket_id)
                except Exception as exc:
                    logger.warning(
                        "Failed to release duplicate lock for %s: %s",
                        ticket_id,
                        exc,
                    )

    def _live_rebuild_place_loop(
        self,
        *,
        driver: Any,
        guards: Guardrails,
        settings: Settings,
        clean_legs: list[CleanLeg],
        balance_ngn: float,
        open_bet_keys: set[str],
        booking_codes: list[str],
        open_single_keys: Optional[set[str]] = None,
    ) -> tuple[
        list[AccaOut],
        dict[str, AccaTicket],
        dict[str, float],
        list[str],
        str,
        str,
    ]:
        """
        Live placement: all clean singles first, then accas (≥ min_acca_odds).

        Re-reads balance before each bet. Exact-duplicate locks are bet-type
        keyed so an open/placed single does not block that leg in an acca.
        Rebuilds remaining accas after dropping conflicting acca legs.

        ``delta``: 2-fold accas only, one ticket per cycle, and sequential
        gating (skip while a Delta-owned open/unsettled *live* ticket exists —
        only after a qualifying 2-fold is ready to place).
        """
        placed_out: list[AccaOut] = []
        pending: dict[str, AccaTicket] = {}
        stakes: dict[str, float] = {}
        single_conflicts: set[str] = set(open_single_keys or ())
        acca_conflicts: set[str] = set()
        skip_open = bool(getattr(settings, "skip_legs_in_open_bets", True))
        # Legacy untyped open keys only apply to singles.
        if skip_open:
            single_conflicts |= set(open_bet_keys or ())
        last_reason = "No qualifying singles/accas after rebuilds"
        status = "PASS"
        placed_any = False
        delta_mode = (
            normalize_strategy_profile(
                getattr(settings, "strategy_profile", "alpha")
            )
            == "delta"
        )

        def _refresh_balance_for_place() -> Optional[float]:
            """
            Re-read balance before each live bet (fail-closed).

            Returns verified balance for sizing, or None to stop placement
            (masked/stale/failed — never fall back to last-known for sizing).
            Does not blind-retry; caller exits the place loop.
            """
            nonlocal balance_ngn
            from tt_elite_bot.sportybet_driver import BalanceSnapshot

            try:
                bal = driver.read_balance_and_bets(navigate=False)
            except Exception as exc:
                logger.warning("Balance re-read before place failed: %s", exc)
                bal = BalanceSnapshot(
                    available_ngn=0.0,
                    open_bets=0,
                    raw_text="",
                    readable=False,
                    verified=False,
                    read_error=BALANCE_READ_FAILED,
                )
            decision = self._ensure_verified_balance_for_placement(
                settings=settings,
                driver=driver,
                snapshot=bal,
                allow_refresh=True,
            )
            if not decision.allowed or decision.verified_balance_ngn is None:
                return None
            balance_ngn = float(decision.verified_balance_ngn)
            return balance_ngn

        def _handle_failure(
            ticket: AccaTicket,
            acca_out: AccaOut,
            meta: dict[str, Any],
            *,
            bet_type: str,
        ) -> bool:
            """Return True if auto-place should pause."""
            reason_code = str(meta.get("reason_code") or "")
            detail = acca_out.place_message or reason_code or "placement failed"
            sig = str(meta.get("combo_signature") or combo_signature(ticket))
            self.ledger.log_activity(
                f"Place failed [{reason_code}] {ticket.label}: {detail}",
                level="warning",
                category="place",
            )
            conflict_bucket = (
                single_conflicts if bet_type == BET_TYPE_SINGLE else acca_conflicts
            )
            next_action = "continue"
            if reason_code == REASON_SPORTYBET_DAILY_LIMIT or (
                REASON_SPORTYBET_DAILY_LIMIT in (detail or "").lower()
            ):
                reason_code = REASON_SPORTYBET_DAILY_LIMIT
                self.ledger.mark_sportybet_daily_limit(detail=detail)
                self.ledger.remember_failed_combo(sig, reason=reason_code)
                next_action = (
                    "stop placing for the rest of the America/Toronto day; "
                    "scanning and alerts continue"
                )
                self._alert_daily_gate_once(
                    kind="sportybet_daily_limit",
                    reason_code=reason_code,
                    detail=(
                        f"SportyBet daily/account limit — not placing further "
                        f"bets today. Raw: {detail[:400]}"
                    ),
                    legs=ticket_leg_labels(ticket),
                )
                return False
            if reason_code in {REASON_LEG_LOCKED, REASON_TOO_CLOSE}:
                locked_keys = list(
                    meta.get("conflict_match_keys")
                    or [leg.match_key for leg in ticket.legs]
                )
                dropped_name = ""
                for leg in ticket.legs:
                    if leg.match_key in locked_keys:
                        dropped_name = leg.selection
                        break
                if not dropped_name and ticket.legs:
                    dropped_name = ticket.legs[0].selection
                for key in locked_keys:
                    conflict_bucket.add(key)
                    self.ledger.add_leg_block(
                        key,
                        reason=detail[:200],
                        source="leg_locked",
                        bet_type=bet_type,
                    )
                self.ledger.remember_failed_combo(sig, reason=reason_code)
                next_action = "drop locked/too-close leg and continue"
                detail = format_locked_leg_alert(
                    selection=dropped_name,
                    reason_code=reason_code,
                    next_action="continuing",
                )
            elif reason_code == REASON_LEG_CONFLICT or meta.get(
                "conflict_match_keys"
            ):
                for key in meta.get("conflict_match_keys") or [
                    leg.match_key for leg in ticket.legs
                ]:
                    conflict_bucket.add(key)
                    self.ledger.add_leg_block(
                        key,
                        reason=detail[:200],
                        source="leg_conflict",
                        bet_type=bet_type,
                    )
                self.ledger.remember_failed_combo(sig, reason=reason_code)
                next_action = "block conflicting legs and continue"
            elif is_infrastructure_failure(reason_code):
                # Infra (stuck slip / missing button / leg count): pause streak
                # only — do NOT day-lock the combo so Balcar/Strejc-style
                # browser-close failures can retry next scan.
                fp = infra_fingerprint(reason_code, detail)
                count, newly_paused = self.ledger.note_infra_failure(fp)
                soft = self.ledger.note_combo_soft_fail(sig, reason=detail)
                if soft < TRANSIENT_SOFT_FAIL_LIMIT:
                    next_action = (
                        f"infra failure {count}/2 — retry next scan "
                        f"(soft {soft}/{TRANSIENT_SOFT_FAIL_LIMIT}, "
                        "combo not day-blocked)"
                    )
                else:
                    self.ledger.remember_failed_combo(
                        sig, reason=reason_code or detail
                    )
                    next_action = (
                        f"infra failure {count}/2 — day-block after "
                        f"{TRANSIENT_SOFT_FAIL_LIMIT} soft retries"
                    )
                if newly_paused:
                    self._alert_placement(
                        reason_code=REASON_PAUSED,
                        detail=(
                            f"Paused after consecutive infrastructure failures: {detail}"
                        ),
                        legs=ticket_leg_labels(ticket),
                        next_action="manual clear / resume next session",
                    )
                    return True
            elif is_transient_place_failure(reason_code, detail) and (
                reason_code == REASON_TRANSIENT
                or is_row_not_found_failure(detail)
                or self._ticket_still_before_kickoff_buffer(ticket)
            ):
                # Browser closed / cancelled scan / timeout / stake miss /
                # row-not-found: soft-retry next scan; day-lock only after cap.
                soft = self.ledger.note_combo_soft_fail(sig, reason=detail)
                if soft < TRANSIENT_SOFT_FAIL_LIMIT:
                    next_action = (
                        f"transient [{reason_code or REASON_TRANSIENT}] — "
                        f"retry next scan "
                        f"(soft {soft}/{TRANSIENT_SOFT_FAIL_LIMIT}, "
                        "combo not day-blocked)"
                    )
                else:
                    self.ledger.remember_failed_combo(
                        sig, reason=reason_code or detail
                    )
                    next_action = (
                        "remember failed combo after transient retry cap"
                    )
            else:
                # Genuine rejections (odds drift, unknown hard PLACE_FAILED).
                self.ledger.remember_failed_combo(sig, reason=reason_code or detail)
                next_action = "remember failed combo and continue"

            self._alert_placement(
                reason_code=reason_code or "PLACE_FAILED",
                detail=detail,
                legs=ticket_leg_labels(ticket),
                next_action=next_action,
            )
            return False

        # --- Singles first -------------------------------------------------
        if bool(getattr(settings, "place_clean_singles", True)):
            exclude = set(
                self.ledger.get_blocked_match_keys(bet_type=BET_TYPE_SINGLE)
            )
            exclude |= single_conflicts
            failed_sigs = self.ledger.get_failed_combo_signatures()
            singles, _, _ = rebuild_tickets(
                clean_legs,
                settings,
                exclude_keys=exclude,
                failed_combo_sigs=failed_sigs,
                bet_type=BET_TYPE_SINGLE,
            )
            for ticket in singles:
                if self.ledger.is_auto_place_paused():
                    last_reason = (
                        "Auto-placement paused: "
                        + (
                            self.ledger.get_auto_place_pause_reason()
                            or "infra backoff"
                        )
                    )
                    break
                # Mid-loop gate (runner.py:158): lifecycle + kill switch.
                # Already-placed tickets are never re-clicked.
                life_block = self.assert_placement_lifecycle_allowed()
                if life_block:
                    last_reason = life_block
                    status = "PASS"
                    break
                ks_mid = guards.check_kill_switch(enforce=True)
                if not ks_mid.allowed:
                    last_reason = (
                        ks_mid.reasons[0]
                        if ks_mid.reasons
                        else "kill switch active"
                    )
                    status = "PASS"
                    break
                bal = _refresh_balance_for_place()
                if bal is None:
                    block = self._placement_block_public()
                    last_reason = (
                        str(block.get("balance_block_admin_reason") or "")
                        or CUSTOMER_BALANCE_BLOCK_REASON
                    )
                    status = "PASS"
                    break
                self.ledger.log_activity(
                    (
                        f"Live single: {ticket.label} "
                        f"odds={ticket.total_odds:.2f} bal=₦{bal:.2f}"
                    ),
                    level="info",
                    category="place",
                )
                acca_out, meta = self._process_qualify_ticket(
                    driver=driver,
                    guards=guards,
                    ticket=ticket,
                    balance_ngn=bal,
                    live_auto=True,
                    booking_codes=booking_codes,
                )
                pending[acca_out.id] = ticket
                stakes[acca_out.id] = acca_out.stake_ngn
                placed_out.append(acca_out)
                if acca_out.placed:
                    placed_any = True
                    # Exact duplicate: also block this fixture for further singles.
                    for leg in ticket.legs:
                        single_conflicts.add(leg.match_key)
                        self.ledger.add_leg_block(
                            leg.match_key,
                            reason=f"Placed single: {leg.selection}",
                            source="placed_single",
                            bet_type=BET_TYPE_SINGLE,
                        )
                else:
                    if _handle_failure(
                        ticket, acca_out, meta, bet_type=BET_TYPE_SINGLE
                    ):
                        last_reason = (
                            self.ledger.get_auto_place_pause_reason()
                            or acca_out.place_message
                        )
                        break

        # --- Accas second --------------------------------------------------
        # place_accas=False: non-owner customers skip accas entirely; owner
        # still builds/books the qualifying acca (paper) and Telegram-shares.
        place_accas = bool(self._place_accas)
        is_owner = self.customer_id == OWNER_CUSTOMER_ID
        book_accas_only = (not place_accas) and is_owner
        skip_accas = (not place_accas) and (not is_owner)
        if skip_accas:
            self.ledger.log_activity(
                "place_accas=OFF: skipping accas for non-owner customer "
                f"(customer_id={self.customer_id})",
                level="info",
                category="place",
            )
        max_acca_rounds = 0 if skip_accas else max(3, len(clean_legs))
        booked_any = False
        for _round in range(max_acca_rounds):
            if self.ledger.is_auto_place_paused():
                break
            exclude = set(
                self.ledger.get_blocked_match_keys(bet_type=BET_TYPE_ACCA)
            )
            exclude |= acca_conflicts
            # Open singles must NOT exclude legs from accas.
            self._log_acca_block_exclusions(exclude)
            failed_sigs = self.ledger.get_failed_combo_signatures()
            tickets, available, _ = rebuild_tickets(
                clean_legs,
                settings,
                exclude_keys=exclude,
                failed_combo_sigs=failed_sigs,
                bet_type=BET_TYPE_ACCA,
            )
            if not tickets:
                if not placed_any and not booked_any:
                    last_reason = (
                        f"PASS_EXCLUDED: no acca ≥{settings.min_acca_odds:.2f} "
                        f"from {len(available)} available legs"
                    )
                break
            # Delta sequential gate: only after a qualifying 2-fold exists, and
            # only for Delta-owned open *live* tickets (ignore pre-Delta /
            # Gamma/Beta/Alpha / stale paper rows in ``tickets``).
            if delta_mode and DeltaRecoveryStore(self.ledger).has_open_owned_tickets(
                modes={"live"}
            ):
                last_reason = (
                    "Delta sequential gate: open/unsettled ticket still pending "
                    "(wait for Bet History settlement before next 2-fold)"
                )
                self.ledger.log_activity(
                    last_reason,
                    level="info",
                    category="place",
                )
                return (
                    placed_out,
                    pending,
                    stakes,
                    booking_codes,
                    "PASS",
                    last_reason,
                )
            ticket = tickets[0]
            life_block = self.assert_placement_lifecycle_allowed()
            if life_block:
                last_reason = life_block
                status = "PASS"
                break
            ks_mid = guards.check_kill_switch(enforce=True)
            if not ks_mid.allowed:
                last_reason = (
                    ks_mid.reasons[0]
                    if ks_mid.reasons
                    else "kill switch active"
                )
                status = "PASS"
                break
            bal = _refresh_balance_for_place()
            if bal is None:
                block = self._placement_block_public()
                last_reason = (
                    str(block.get("balance_block_admin_reason") or "")
                    or CUSTOMER_BALANCE_BLOCK_REASON
                )
                status = "PASS"
                break
            if book_accas_only:
                self.ledger.log_activity(
                    (
                        f"Book-only acca (place_accas=OFF): {ticket.label} "
                        f"legs={ticket_leg_labels(ticket)} "
                        f"odds={ticket.total_odds:.2f} bal=₦{bal:.2f}"
                    ),
                    level="info",
                    category="place",
                )
                acca_out, meta = self._process_qualify_ticket(
                    driver=driver,
                    guards=guards,
                    ticket=ticket,
                    balance_ngn=bal,
                    live_auto=False,
                    booking_codes=booking_codes,
                    forward_telegram=True,
                )
            else:
                self.ledger.log_activity(
                    (
                        f"Live acca: {ticket.label} "
                        f"legs={ticket_leg_labels(ticket)} "
                        f"odds={ticket.total_odds:.2f} bal=₦{bal:.2f}"
                    ),
                    level="info",
                    category="place",
                )
                acca_out, meta = self._process_qualify_ticket(
                    driver=driver,
                    guards=guards,
                    ticket=ticket,
                    balance_ngn=bal,
                    live_auto=True,
                    booking_codes=booking_codes,
                )
            pending[acca_out.id] = ticket
            stakes[acca_out.id] = acca_out.stake_ngn
            placed_out.append(acca_out)
            if acca_out.placed:
                placed_any = True
                # Persist acca leg blocks so later scans cannot reuse these
                # fixtures in another acca (singles remain eligible).
                self._block_acca_legs(
                    ticket,
                    booking_code=acca_out.booking_code or "",
                    ticket_id=getattr(acca_out, "ticket_id", None),
                    source="placed_acca",
                    conflict_bucket=acca_conflicts,
                )
                if delta_mode:
                    last_reason = (
                        f"Delta: placed one 2-fold acca ({ticket.label}); "
                        "waiting for settlement before next ticket"
                    )
                    break
                continue
            if book_accas_only and acca_out.booking_code:
                # Paper-booked owner acca: block re-booking same combo / legs.
                booked_any = True
                self._block_acca_legs(
                    ticket,
                    booking_code=acca_out.booking_code or "",
                    ticket_id=getattr(acca_out, "ticket_id", None),
                    source="placed_acca",
                    conflict_bucket=acca_conflicts,
                )
                if delta_mode:
                    break
                continue
            if _handle_failure(ticket, acca_out, meta, bet_type=BET_TYPE_ACCA):
                last_reason = (
                    self.ledger.get_auto_place_pause_reason()
                    or acca_out.place_message
                )
                break
            # Delta places at most one 2-fold attempt per scan cycle.
            if delta_mode:
                break

        if placed_any or booked_any:
            status = "QUALIFY"
            n_ok = sum(1 for a in placed_out if a.placed)
            n_booked = sum(
                1
                for a in placed_out
                if (not a.placed) and a.booking_code and (a.place_mode == "paper")
            )
            if book_accas_only and n_booked:
                summary = (
                    f"LIVE placed {n_ok} single(s); "
                    f"booked {n_booked} acca(s) (place_accas=OFF)"
                )
            else:
                summary = (
                    f"LIVE placed {n_ok}/{len(placed_out)} ticket(s) "
                    f"(singles then accas)"
                )
            # Preserve mid-loop stop reason (admin pause / KS / lifecycle).
            stop = (last_reason or "").strip()
            stop_l = stop.lower()
            if stop and any(
                key in stop_l
                for key in (
                    "paused",
                    "placement blocked",
                    "kill switch",
                    "lifecycle",
                    "auto-placement paused",
                )
            ):
                last_reason = f"{summary}; stopped early: {stop}"
            else:
                last_reason = summary
        elif placed_out:
            status = "PASS"
            last_reason = last_reason or "No tickets placed this scan"
        else:
            status = "PASS"

        return placed_out, pending, stakes, booking_codes, status, last_reason

    def _run_scan_pipeline(self) -> ScanResultOut:
        settings = self.settings_for_browser()
        guards = Guardrails(settings, self.ledger)

        # 5R halt blocks scans only in live automated mode.
        ks = guards.check_kill_switch()
        if not ks.allowed:
            msg = ks.reasons[0]
            self.ledger.log_activity(msg, level="error", category="scan")
            return ScanResultOut(status="HALT", reason=msg)

        if self._runner_scan is not None:
            return self._runner_scan()

        h2h = H2HClient(
            primary_base=settings.h2h_primary_base,
            secondary_base=settings.h2h_secondary_base,
            tertiary_base=settings.h2h_tertiary_base,
            pongdata_base=settings.h2h_pongdata_base,
            lookback=settings.h2h_lookback,
            recent_window=settings.h2h_recent_window,
            slug_cache_path=self.ledger.db_path.parent
            / "pongdata_player_slugs.json",
        )
        try:
            self._set_scan(phase="browser", message="Opening SportyBet…")
            with self._driver_factory(settings, headed=settings.headed) as driver:
                # Same wiring as runner.py: Playwright for ogtt backup;
                # pongdata.com is preferred over plain HTTP (no Cloudflare).
                h2h.set_browser_fetch(driver.fetch_url_text)
                h2h.set_rendered_fetch(driver.fetch_rendered_page)
                logger.info(
                    "H2H fetchers wired for dashboard scan "
                    "(browser=%s rendered=%s pongdata=%s)",
                    h2h.browser_fetch is not None,
                    h2h.rendered_fetch is not None,
                    h2h.pongdata_base,
                )

                self._set_scan(phase="balance", message="Reading balance…")
                try:
                    bal = driver.read_balance_and_bets()
                except SessionWallError as exc:
                    with self._lock:
                        self._session = SessionStatusOut(
                            status="Signed Out"
                            if exc.kind == "signed_out"
                            else "Unknown",
                            detail=str(exc),
                        )
                    return ScanResultOut(status="ABORT_SESSION", reason=str(exc))

                # Sync consecutive-loss streak from SportyBet Bet History on Scan.
                self._set_scan(phase="history", message="Syncing Bet History streak…")
                try:
                    streak = driver.sync_loss_streak_from_history(navigate=True)
                    self._apply_history_streak(streak, source="scan")
                    self._mark_history_read()
                    driver.goto_tournament()
                except Exception as exc:
                    logger.warning("Bet history streak sync on scan failed: %s", exc)
                    self.ledger.log_activity(
                        f"Bet history streak sync failed: {exc}",
                        level="warning",
                        category="risk",
                    )

                detail = (
                    f"OK; loss streak={self.ledger.get_consecutive_losses()}"
                )
                with self._lock:
                    self._session = SessionStatusOut(
                        status="Signed In",
                        detail=detail,
                        open_bets=self._ledger_open_ticket_count(),
                    )
                if not self._record_balance_observation(
                    bal, settings=settings, detail=detail
                ):
                    with self._lock:
                        self._session = self._session.model_copy(
                            update={
                                "status": "Signed In",
                                "detail": (
                                    "Balance masked/unreadable; "
                                    "previous observation kept; "
                                    f"loss streak="
                                    f"{self.ledger.get_consecutive_losses()}"
                                ),
                                "open_bets": self._ledger_open_ticket_count(),
                            }
                        )

                # Re-check kill switch after history sync (may have tripped).
                # Still only enforced when execution_mode is live.
                ks_after = guards.check_kill_switch()
                if not ks_after.allowed:
                    msg = ks_after.reasons[0]
                    self.ledger.log_activity(msg, level="error", category="scan")
                    return ScanResultOut(status="HALT", reason=msg)

                self._set_scan(
                    phase="scrape",
                    message="Scraping configured TT tournaments…",
                )
                candidates = driver.scrape_upcoming_matches()
                with self._lock:
                    self._last_candidates = list(candidates)

                # Open-bet legs: best-effort; scan continues if this fails.
                # Typed by bet_type so an open single does not block accas.
                open_bet_keys: set[str] = set()
                open_single_keys: set[str] = set()
                try:
                    self._set_scan(
                        phase="open_bets", message="Reading open/unsettled bets…"
                    )
                    open_legs: list[Any] = []
                    try:
                        open_legs = driver.read_open_bet_legs(
                            candidates=candidates, navigate=True
                        )
                    except Exception as scrape_exc:
                        # Still clear + seed from tickets so pre-deploy open
                        # accas (T8050N) stay blocked when History scrape dies.
                        logger.warning(
                            "read_open_bet_legs failed; continuing with "
                            "ticket-seeded blocks: %s",
                            scrape_exc,
                        )
                        self.ledger.log_activity(
                            f"Open-bet leg read failed (scan continues): {scrape_exc}",
                            level="warning",
                            category="scan",
                        )
                    # Drop prior open_bet rows (incl. stale soft-matched singles
                    # like Glanowski→Schaniel) then rewrite from this sync.
                    cleared = self.ledger.clear_leg_blocks(source="open_bet")
                    if cleared:
                        self.ledger.log_activity(
                            f"Cleared {cleared} stale open-bet block(s) before sync",
                            category="scan",
                        )
                    # Tickets table is source-of-truth for our open accas
                    # (covers pre-deploy tickets Bet History may miss).
                    self._seed_open_acca_blocks_from_tickets()
                    for ob in open_legs:
                        ob_type = (
                            getattr(ob, "bet_type", None) or "single"
                        ).strip().lower()
                        key = ob.match_key
                        if not key and ob.selection:
                            # Pair-key fallback only for real single cards that
                            # carried both players — never invent cross-pairs
                            # from multi-leg acca name lists.
                            if (
                                ob_type == "single"
                                and ob.player_a
                                and ob.player_b
                            ):
                                key = match_key_for(
                                    MatchCandidate(
                                        match_id=f"open:{ob.selection}",
                                        player_a=ob.player_a,
                                        player_b=ob.player_b,
                                        selection=ob.selection,
                                        odds=0.0,
                                        start_time=ob.start_time,
                                    )
                                )
                        if key:
                            expires = None
                            if ob.start_time:
                                expires = f"{datetime.now().date().isoformat()}T{ob.start_time}:00"
                            if ob_type == "single":
                                open_single_keys.add(key)
                                open_bet_keys.add(key)
                                self.ledger.add_leg_block(
                                    key,
                                    reason=f"Open single: {ob.selection}",
                                    source="open_bet",
                                    expires_at=expires,
                                    bet_type="single",
                                )
                            else:
                                # Acca open bets: block each leg for further
                                # accas (not singles), and remember the combo
                                # fingerprint for exact-ticket dedupe.
                                code = (
                                    getattr(ob, "ticket_fingerprint", "") or ""
                                ).strip() or "open"
                                expires_acca = (
                                    acca_block_expires_at(
                                        ob.start_time,
                                        settings=settings,
                                    )
                                    or expires
                                )
                                self.ledger.add_leg_block(
                                    key,
                                    reason=(
                                        f"Open acca {code}: {ob.selection}"
                                    ),
                                    source="open_bet",
                                    expires_at=expires_acca,
                                    bet_type=BET_TYPE_ACCA,
                                )
                                self.ledger.log_activity(
                                    (
                                        f"Acca excluded: {ob.selection} "
                                        f"(open acca {code})"
                                    ),
                                    level="info",
                                    category="scan",
                                )
                                fp = getattr(ob, "ticket_fingerprint", "") or ""
                                if fp:
                                    self.ledger.remember_failed_combo(
                                        f"acca:{fp}",
                                        reason=f"Open acca: {ob.selection}",
                                    )
                    driver.goto_tournament()
                except Exception as exc:
                    logger.warning("read_open_bet_legs failed; continuing scan: %s", exc)
                    self.ledger.log_activity(
                        f"Open-bet leg read failed (scan continues): {exc}",
                        level="warning",
                        category="scan",
                    )
                    try:
                        driver.goto_tournament()
                    except Exception:
                        pass

                self._set_scan(
                    phase="strategy",
                    message=f"Evaluating {settings.strategy_profile.title()} strategy window…",
                )
                self.ledger.log_activity(
                    f"Strategy evaluation started · profile={settings.strategy_profile}",
                    category="scan",
                )
                result = evaluate_window(
                    candidates,
                    settings,
                    ledger=self.ledger,
                    h2h_client=h2h,
                )

                accas: list[AccaOut] = []
                booking_codes: list[str] = []
                pending: dict[str, AccaTicket] = {}
                stakes: dict[str, float] = {}
                status = result.status
                reason = result.reason

                live_auto = self._is_live_auto_place()
                if live_auto and self.ledger.is_auto_place_paused():
                    pause_reason = self.ledger.get_auto_place_pause_reason()
                    status = "PASS"
                    reason = (
                        f"Auto-placement paused for this session: {pause_reason}"
                    )
                    self.ledger.log_activity(
                        reason, level="warning", category="place"
                    )
                elif live_auto and result.clean_legs:
                    phase_msg = "Live Auto-Place: rebuild & place (up to 3 attempts)…"
                    self._set_scan(phase="book", message=phase_msg)
                    # Fail-closed: never size/place from last-known when the
                    # current read is masked/stale/unavailable. Scan/alerts continue.
                    gate = self._ensure_verified_balance_for_placement(
                        settings=settings,
                        driver=driver,
                        snapshot=bal,
                        allow_refresh=True,
                    )
                    if not gate.allowed or gate.verified_balance_ngn is None:
                        status = "PASS"
                        reason = (
                            gate.admin_reason
                            or CUSTOMER_BALANCE_BLOCK_REASON
                        )
                        self.ledger.log_activity(
                            reason, level="warning", category="place"
                        )
                        accas, pending, stakes = [], {}, {}
                    else:
                        place_balance = float(gate.verified_balance_ngn)
                        accas, pending, stakes, booking_codes, status, reason = (
                            self._live_rebuild_place_loop(
                                driver=driver,
                                guards=guards,
                                settings=settings,
                                clean_legs=result.clean_legs,
                                balance_ngn=place_balance,
                                open_bet_keys=open_bet_keys,
                                booking_codes=booking_codes,
                                open_single_keys=open_single_keys,
                            )
                        )
                    with self._lock:
                        self._pending_accas = pending
                        self._pending_stakes = stakes
                elif result.status == "QUALIFY":
                    phase_msg = "Building booking codes (singles then accas)…"
                    self._set_scan(phase="book", message=phase_msg)
                    # Dry-run: rebuild with bet-type-scoped open-bet exclusions
                    # so an open single still joins an acca.
                    skip_open = bool(
                        getattr(settings, "skip_legs_in_open_bets", True)
                    )
                    single_exclude = set(
                        self.ledger.get_blocked_match_keys(
                            bet_type=BET_TYPE_SINGLE
                        )
                    )
                    if skip_open:
                        single_exclude |= set(open_single_keys or ())
                        single_exclude |= set(open_bet_keys or ())
                    acca_exclude = set(
                        self.ledger.get_blocked_match_keys(
                            bet_type=BET_TYPE_ACCA
                        )
                    )
                    self._log_acca_block_exclusions(acca_exclude)
                    failed_sigs = self.ledger.get_failed_combo_signatures()
                    dry_tickets: list[AccaTicket] = []
                    if bool(getattr(settings, "place_clean_singles", True)):
                        singles, _, _ = rebuild_tickets(
                            result.clean_legs,
                            settings,
                            exclude_keys=single_exclude,
                            failed_combo_sigs=failed_sigs,
                            bet_type=BET_TYPE_SINGLE,
                        )
                        dry_tickets.extend(singles)
                    acca_tickets, _, _ = rebuild_tickets(
                        result.clean_legs,
                        settings,
                        exclude_keys=acca_exclude,
                        failed_combo_sigs=failed_sigs,
                        bet_type=BET_TYPE_ACCA,
                    )
                    dry_tickets.extend(acca_tickets)
                    balance_now = (
                        float(bal.available_ngn)
                        if getattr(bal, "readable", True)
                        else float(self._balance_ngn or 0.0)
                    )
                    for ticket in dry_tickets:
                        bet_type_peek = getattr(ticket, "bet_type", None) or (
                            "single" if len(ticket.legs) == 1 else "acca"
                        )
                        if bet_type_peek == BET_TYPE_ACCA and any(
                            leg.match_key in acca_exclude for leg in ticket.legs
                        ):
                            continue
                        if bet_type_peek == BET_TYPE_SINGLE and any(
                            leg.match_key in single_exclude for leg in ticket.legs
                        ):
                            continue
                        try:
                            snap = driver.read_balance_and_bets(navigate=False)
                            if self._record_balance_observation(
                                snap, settings=settings
                            ):
                                balance_now = float(snap.available_ngn)
                        except Exception:
                            pass
                        acca_out, _meta = self._process_qualify_ticket(
                            driver=driver,
                            guards=guards,
                            ticket=ticket,
                            balance_ngn=balance_now,
                            live_auto=False,
                            booking_codes=booking_codes,
                        )
                        pending[acca_out.id] = ticket
                        stakes[acca_out.id] = acca_out.stake_ngn
                        accas.append(acca_out)
                        # Exact-duplicate: block this single fixture for more
                        # singles in this scan (accas stay eligible).
                        bet_type = getattr(ticket, "bet_type", None) or (
                            "single" if len(ticket.legs) == 1 else "acca"
                        )
                        if bet_type == BET_TYPE_SINGLE and acca_out.booking_code:
                            for leg in ticket.legs:
                                single_exclude.add(leg.match_key)
                                self.ledger.add_leg_block(
                                    leg.match_key,
                                    reason=f"Booked single: {leg.selection}",
                                    source="placed_single",
                                    bet_type=BET_TYPE_SINGLE,
                                )
                        elif bet_type == BET_TYPE_ACCA and acca_out.booking_code:
                            self._block_acca_legs(
                                ticket,
                                booking_code=acca_out.booking_code or "",
                                ticket_id=getattr(acca_out, "ticket_id", None),
                                source="placed_acca",
                                conflict_bucket=acca_exclude,
                            )

                    if accas:
                        status = "QUALIFY"
                        reason = (
                            f"Dry-run booked {len(accas)} ticket(s) "
                            f"(singles then accas)"
                        )
                    else:
                        status = "PASS"
                        reason = "No singles/accas booked after open-bet filters"

                    with self._lock:
                        self._pending_accas = pending
                        self._pending_stakes = stakes

                clean_legs = [self._serialize_leg(leg) for leg in result.clean_legs]
                watch = self._serialize_watch(result)
                rejected = [
                    serialize_rejected_dict(item, odds_as_string=True)
                    for item in result.rejected
                ]
                out = ScanResultOut(
                    status=status,
                    reason=reason,
                    clean_legs=clean_legs,
                    accas=accas,
                    watch_list=watch,
                    rejected=rejected,
                    booking_codes=booking_codes,
                )
                with self._lock:
                    self._last_clean_legs = list(result.clean_legs)
                    self._last_watch_items = list(result.watch_list)
                evaluated = serialize_evaluated_legs(result)
                self.ledger.record_scan(
                    status=out.status,
                    reason=out.reason,
                    booking_codes=booking_codes,
                    tickets=[a.model_dump() for a in accas],
                    watch=[w.model_dump() for w in watch],
                    clean_legs=[leg.model_dump() for leg in clean_legs],
                    rejected=rejected,
                    evaluated_legs=evaluated,
                    source="web",
                )
                # Settlement: SportyBet Bet History primary, PongData fallback.
                try:
                    self._run_settlement_pass(
                        settings=settings,
                        driver=driver,
                        candidates=candidates,
                    )
                except Exception as exc:
                    logger.info("outcome settlement skipped: %s", exc)
                self.ledger.log_activity(
                    f"Scan {out.status}: {out.reason}",
                    category="scan",
                    payload={
                        "booking_codes": booking_codes,
                        "logged_legs": len(evaluated),
                    },
                )
                self._maybe_alert_clean_legs(
                    result,
                    status=out.status,
                    reason=out.reason,
                    booking_codes=booking_codes,
                )
                return out
        finally:
            h2h.close()

    def _maybe_alert_clean_legs(
        self,
        result: StrategyResult,
        *,
        status: str,
        reason: str,
        booking_codes: Optional[list[str]] = None,
    ) -> None:
        """Best-effort clean-leg Telegram alert; never raises into the scan."""
        try:
            TelegramNotifier(self.effective_settings()).alert_clean_legs(
                result,
                self.ledger,
                status=status,
                reason=reason,
                booking_codes=booking_codes or [],
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Clean-leg alert hook failed: %s", exc, exc_info=True)

    def start_scan(self, *, background: bool = True) -> ScanStatusOut:
        if not self._scan_lock.acquire(blocking=False):
            status = self.get_scan_status()
            if not status.running:
                return status.model_copy(
                    update={"message": "Scan already in progress"}
                )
            return status

        cid = self.customer_id

        def _worker() -> None:
            with customer_scope(cid):
                self._scan_worker_body()

        if background:
            threading.Thread(target=_worker, name="tt-scan", daemon=True).start()
            return self.get_scan_status()

        try:
            _worker()
        except Exception:
            # _worker already handles + releases
            pass
        return self.get_scan_status()

    def _scan_worker_body(self) -> None:
        # Acquire browser lock on THIS thread (Lock ownership is thread-local).
        if not self._browser_lock.acquire(blocking=False):
            self._set_scan(
                running=False,
                phase="error",
                message=self._browser_busy_message(),
                last_status="ERROR",
                finished_at=_iso(_utc_now()),
            )
            with self._lock:
                self._last_result = ScanResultOut(
                    status="ERROR", reason=self._browser_busy_message()
                )
            self._scan_lock.release()
            return

        started = _utc_now()
        profile = self.ledger.get_dashboard_setting("strategy_profile", "alpha") or "alpha"
        self._set_scan(
            running=True,
            phase="starting",
            message=f"Scan started · Strategy {profile.title()}",
            started_at=_iso(started),
            finished_at=None,
            last_status=None,
            pass_reason=None,
        )
        try:
            result = self._run_scan_pipeline()
            with self._lock:
                self._last_result = result
            self._set_scan(
                running=False,
                phase="done",
                message=result.reason or result.status,
                finished_at=_iso(_utc_now()),
                last_status=result.status,
                pass_reason=result.reason if result.status == "PASS" else None,
            )
        except Exception as exc:
            logger.exception("Scan failed")
            friendly = humanize_playwright_error(exc)
            if not friendly.strip():
                friendly = (
                    f"{type(exc).__name__}: browser/runtime failure "
                    "(see dashboard activity log)"
                )
            self.ledger.log_activity(
                f"Scan failed: {friendly}", level="error", category="scan"
            )
            fail = ScanResultOut(status="ERROR", reason=friendly)
            with self._lock:
                self._last_result = fail
            self._set_scan(
                running=False,
                phase="error",
                message=friendly,
                finished_at=_iso(_utc_now()),
                last_status="ERROR",
            )
        finally:
            self._browser_lock.release()
            self._scan_lock.release()
            if self._auto_scan_enabled:
                self._schedule_next_auto_scan()

    # ------------------------------------------------------------------ place bet

    @staticmethod
    def _watch_item_as_clean_leg(item: WatchItem) -> CleanLeg:
        return CleanLeg(
            match=item.match,
            reason=item.reason or "watch_list",
            h2h_win_rate=item.h2h_win_rate,
            h2h_meetings=int(item.h2h_meetings or 0),
            form_note=item.form_note or "",
            opp_same_day_wins=item.opp_same_day_wins,
            opp_same_day_losses=item.opp_same_day_losses,
            opp_same_day_net=item.opp_same_day_net,
            fade_cold_opp=bool(item.fade_cold_opp),
        )

    @staticmethod
    def _watch_out_as_clean_leg(item: WatchOut) -> CleanLeg:
        """Rebuild a leg from the serialized scan result (API / UI shape)."""
        match = MatchCandidate(
            match_id=item.match_id,
            player_a=item.player_a,
            player_b=item.player_b,
            selection=item.selection,
            odds=float(item.odds),
            start_time=item.start_time,
        )
        return CleanLeg(
            match=match,
            reason=item.reason or "watch_list",
            h2h_win_rate=item.h2h_win_rate,
            h2h_meetings=int(item.h2h_meetings or 0),
            form_note=item.form_note or "",
            opp_same_day_wins=item.opp_same_day_wins,
            opp_same_day_losses=item.opp_same_day_losses,
            opp_same_day_net=item.opp_same_day_net,
            fade_cold_opp=bool(item.fade_cold_opp),
        )

    def _lookup_kickoff_from_candidates(
        self,
        *,
        match_id: str,
        selection: str = "",
    ) -> Optional[str]:
        """Find HH:MM kickoff on the latest scrape by match_id (or selection)."""
        want_id = (match_id or "").strip().lower()
        want_sel = (selection or "").strip().lower()
        with self._lock:
            candidates = list(self._last_candidates)
        for cand in candidates:
            st = (cand.start_time or "").strip()
            if not st:
                continue
            if want_id and (cand.match_id or "").strip().lower() == want_id:
                return st
        if want_sel:
            for cand in candidates:
                st = (cand.start_time or "").strip()
                if not st:
                    continue
                if (cand.selection or "").strip().lower() == want_sel:
                    return st
        return None

    def _enrich_leg_kickoff(self, leg: CleanLeg) -> CleanLeg:
        """Attach kickoff from the scrape when the leg is missing start_time."""
        if (leg.match.start_time or "").strip():
            return leg
        found = self._lookup_kickoff_from_candidates(
            match_id=leg.match_id, selection=leg.selection or ""
        )
        if not found:
            return leg
        return CleanLeg(
            match=replace(leg.match, start_time=found),
            h2h=leg.h2h,
            reason=leg.reason,
            session_penalty=leg.session_penalty,
            h2h_win_rate=leg.h2h_win_rate,
            h2h_meetings=leg.h2h_meetings,
            h2h_strong=leg.h2h_strong,
            h2h_coin_flip=leg.h2h_coin_flip,
            form_note=leg.form_note,
            watch_reason=leg.watch_reason,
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

    @staticmethod
    def _format_test_single_reject(leg: CleanLeg, reason: str) -> str:
        return f"{leg.selection} {float(leg.odds):.2f}: {reason}"

    def _leg_placeable_for_test_single(
        self, leg: CleanLeg, settings: Settings
    ) -> Optional[str]:
        """Return a rejection reason, or None when the leg may be placed."""
        band = live_odds_rejection_reason(
            float(leg.odds), settings, scanned_odds=None
        )
        if band:
            return band
        kickoff = (leg.match.start_time or "").strip()
        if not kickoff:
            return "no kickoff time"
        buffer = int(
            getattr(settings, "min_minutes_to_start_for_placement", 2) or 2
        )
        if match_too_close_to_start(
            kickoff,
            min_minutes=float(buffer),
            settings=settings,
        ):
            return f"kickoff within {buffer} min (start={kickoff})"
        return None

    def _test_single_leg_pool(self) -> tuple[list[CleanLeg], list[CleanLeg]]:
        """Clean + watch legs from the latest scan (raw + serialized fallback)."""
        with self._lock:
            clean = list(self._last_clean_legs)
            watch_items = list(self._last_watch_items)
            watch_out = list(self._last_result.watch_list or [])

        watch_legs = [self._watch_item_as_clean_leg(w) for w in watch_items]
        if not watch_legs and watch_out:
            # Fallback when in-memory WatchItems were cleared but API result remains.
            watch_legs = [self._watch_out_as_clean_leg(w) for w in watch_out]
        return clean, watch_legs

    def _pick_test_single_leg(
        self,
        req: TestSingleRequest,
        settings: Settings,
    ) -> tuple[Optional[CleanLeg], str]:
        """
        Resolve the single leg to place.

        Explicit match_id/selection wins; otherwise top clean leg, then best
        watch-list leg (lowest odds still inside the allowed band). Missing
        kickoff is filled from the latest scrape by match_id when possible.
        """
        clean, watch_legs = self._test_single_leg_pool()
        want_id = (req.match_id or "").strip()
        want_sel = (req.selection or "").strip().lower()

        def _evaluate(leg: CleanLeg) -> tuple[CleanLeg, Optional[str]]:
            enriched = self._enrich_leg_kickoff(leg)
            return enriched, self._leg_placeable_for_test_single(enriched, settings)

        if want_id or want_sel:
            pool = list(clean) + list(watch_legs)
            matched = False
            for leg in pool:
                if want_id and leg.match_id != want_id:
                    continue
                if want_sel and (leg.selection or "").strip().lower() != want_sel:
                    continue
                matched = True
                enriched, reason = _evaluate(leg)
                if reason:
                    return None, (
                        "Selected leg not placeable: "
                        + self._format_test_single_reject(enriched, reason)
                    )
                return enriched, ""
            if not matched:
                return None, "No matching leg in latest scan (clean or watch list)"

        rejections: list[str] = []
        for leg in clean:
            enriched, reason = _evaluate(leg)
            if reason is None:
                return enriched, ""
            rejections.append(self._format_test_single_reject(enriched, reason))

        placeable_watch: list[CleanLeg] = []
        for leg in watch_legs:
            enriched, reason = _evaluate(leg)
            if reason is None:
                placeable_watch.append(enriched)
            else:
                rejections.append(self._format_test_single_reject(enriched, reason))
        if placeable_watch:
            placeable_watch.sort(key=lambda lg: float(lg.odds))
            return placeable_watch[0], ""

        if not clean and not watch_legs:
            return None, "No scan result yet — run Scan Now first"
        detail = "; ".join(rejections) if rejections else "no candidates"
        return None, f"No placeable clean or watch-list leg — {detail}"

    def place_test_single(self, req: TestSingleRequest) -> TestSingleResponse:
        """
        Manual one-leg live placement to prove click → Place Bet → confirm.

        Requires dashboard Live Auto-Place (execution_mode=live + confirmed).
        Reuses the shared browser lock / ``driver.place_bet`` path. Does **not**
        size stake via stake_pct, increment daily bets, or feed 5R / daily loss.
        """
        settings_view = self.get_settings()
        live_mode = (
            settings_view.execution_mode == "live"
            and bool(settings_view.live_confirmed)
        )
        if not live_mode:
            return TestSingleResponse(
                ok=False,
                message=(
                    "Test Single only runs when Live Auto-Place is on "
                    "(execution_mode=live + confirmed). Nothing was placed."
                ),
                stake_ngn=float(req.stake_ngn),
            )

        life_block = self.assert_placement_lifecycle_allowed()
        if life_block:
            return TestSingleResponse(
                ok=False,
                message=life_block,
                stake_ngn=float(req.stake_ngn),
            )

        if self._scan.running or self._scan_lock.locked():
            return TestSingleResponse(
                ok=False,
                busy=True,
                message="Scan is running — wait for it to finish, then retry.",
                stake_ngn=float(req.stake_ngn),
            )

        settings = self.effective_settings()
        # Force live MODE for the driver session (dashboard gate already checked).
        settings = settings.model_copy(update={"mode": ExecutionMode.LIVE})
        leg, pick_err = self._pick_test_single_leg(req, settings)
        if leg is None:
            return TestSingleResponse(
                ok=False,
                message=pick_err or "No placeable leg",
                stake_ngn=float(req.stake_ngn),
            )

        stake = float(req.stake_ngn)
        ticket = AccaTicket(
            legs=[leg],
            total_odds=float(leg.odds),
            stake_share=1.0,
            label=f"TEST SINGLE · {leg.selection} @ {leg.odds:.2f}",
        )
        ticket_id = str(uuid.uuid4())
        guards = Guardrails(settings, self.ledger)
        # Single-leg totals cannot clear min_acca_odds (3.00) — override floor.
        min_total = 1.0
        settings = self.settings_for_browser(settings)

        if not self._browser_lock.acquire(blocking=False):
            return TestSingleResponse(
                ok=False,
                busy=True,
                message=self._browser_busy_message(),
                stake_ngn=stake,
                match_id=leg.match_id,
                selection=leg.selection,
                odds=float(leg.odds),
            )

        lock_acquired = False
        placed_ok = False
        try:
            with self._driver_factory(settings, headed=True) as driver:
                # LIVE test single: no Book Bet — Place → Confirm → success modal.
                legs_payload = self._legs_payload_with_booking(ticket, [])
                booking_odds = float(ticket.total_odds)

                lock = guards.check_and_lock_ticket(ticket, ticket_id=ticket_id)
                if not lock.allowed:
                    self._best_effort_clear_slip(
                        driver, context="test single lock"
                    )
                    msg = "; ".join(lock.reasons) or "duplicate lock denied"
                    return TestSingleResponse(
                        ok=False,
                        message=msg,
                        stake_ngn=stake,
                        match_id=leg.match_id,
                        selection=leg.selection,
                        odds=float(leg.odds),
                    )
                lock_acquired = True

                def _drift(expected_legs, **kwargs):
                    kwargs.setdefault("min_total_odds", min_total)
                    return guards.check_odds_drift(expected_legs, **kwargs)

                place = driver.place_bet(
                    ticket.legs,
                    stake,
                    drift_checker=_drift,
                    expected_total_odds=ticket.total_odds,
                    navigate=True,
                    min_total_odds=min_total,
                )
                if place.aborted or not place.placed:
                    drift_reasons = list(getattr(place, "drift_reasons", None) or [])
                    msg = f"Test Single aborted: {place.reason}"
                    if drift_reasons:
                        msg += f" ({'; '.join(drift_reasons)})"
                    self._best_effort_clear_slip(
                        driver, context="test single abort"
                    )
                    self.ledger.log_activity(
                        msg, level="warning", category="place"
                    )
                    self._alert_placement(
                        reason_code=getattr(place, "reason_code", None)
                        or classify_place_failure(place.reason or ""),
                        detail=msg,
                        legs=ticket_leg_labels(ticket),
                        next_action="retry Test Single",
                    )
                    return TestSingleResponse(
                        ok=False,
                        message=msg,
                        stake_ngn=stake,
                        match_id=leg.match_id,
                        selection=leg.selection,
                        odds=float(leg.odds),
                        drift_reasons=drift_reasons,
                    )

                code = _sanitize_booking_code(
                    getattr(place, "booking_code", None)
                )
                from tt_elite_bot.bet_history import ticket_display_label
                from tt_elite_bot.booking_code_capture import (
                    booking_code_missing_log_line,
                )

                code_display = ticket_display_label(
                    {"booking_code": code, "ticket_id": ticket_id}
                )
                slip_legs = list(getattr(place, "slip_legs", None) or [])
                try:
                    booking_odds = float(
                        getattr(place, "slip_total_odds", None) or ticket.total_odds
                    )
                except (TypeError, ValueError):
                    booking_odds = float(ticket.total_odds)
                legs_payload = self._legs_payload_with_booking(ticket, slip_legs)
                sb_tid = str(
                    getattr(place, "sportybet_ticket_id", None) or ""
                ).strip() or None

                # Record as test_single — visible in /api/history, settles for
                # P&L, but does NOT increment daily bets or feed 5R / daily loss.
                self.ledger.record_open_ticket(
                    ticket_id,
                    booking_code=code,
                    total_odds=float(booking_odds or ticket.total_odds),
                    stake_ngn=stake,
                    legs=legs_payload,
                    scan_odds=ticket.total_odds,
                    booking_odds=booking_odds,
                    mode=TEST_SINGLE_KIND,
                    sportybet_ticket_id=sb_tid,
                )
                placed_ok = True
                notifier = TelegramNotifier(settings)
                if code:
                    notifier.alert_booking(
                        booking_code=code,
                        stake_ngn=stake,
                        ticket=ticket,
                        mode=TEST_SINGLE_KIND,
                        dry_run=False,
                        kind=TEST_SINGLE_KIND,
                        played_legs=slip_legs,
                        played_total_odds=booking_odds,
                    )
                else:
                    notifier.alert_booking_code_missing(
                        sportybet_ticket_id=sb_tid,
                        local_ticket_id=str(ticket_id or ""),
                        bet_type="single",
                    )
                    self.ledger.log_activity(
                        booking_code_missing_log_line(
                            bet_type="single",
                            local_ticket_id=str(ticket_id or ""),
                            sportybet_ticket_id=sb_tid,
                        ),
                        level="warning",
                        category="place",
                    )
                self.ledger.log_activity(
                    (
                        f"TEST SINGLE placed {code_display} "
                        f"stake=₦{stake:.2f} {leg.selection} @ {leg.odds:.2f}"
                    ),
                    level="warning",
                    category="place",
                )
                return TestSingleResponse(
                    ok=True,
                    message=(
                        f"TEST SINGLE placed — code {code_display} "
                        f"₦{stake:.0f} on {leg.selection} @ {leg.odds:.2f}"
                    ),
                    booking_code=code,
                    ticket_id=ticket_id,
                    stake_ngn=stake,
                    match_id=leg.match_id,
                    selection=leg.selection,
                    odds=float(leg.odds),
                )
        except SessionWallError as exc:
            return TestSingleResponse(
                ok=False,
                message=f"Session wall: {exc}",
                stake_ngn=stake,
                match_id=leg.match_id,
                selection=leg.selection,
                odds=float(leg.odds),
            )
        except Exception as exc:
            logger.exception("Test Single place failed")
            return TestSingleResponse(
                ok=False,
                message=humanize_playwright_error(exc),
                stake_ngn=stake,
                match_id=leg.match_id,
                selection=leg.selection,
                odds=float(leg.odds),
            )
        finally:
            if lock_acquired and not placed_ok:
                try:
                    guards.release_ticket_lock(ticket_id)
                except Exception as exc:
                    logger.warning(
                        "Failed to release duplicate lock for %s: %s",
                        ticket_id,
                        exc,
                    )
            self._browser_lock.release()

    def place_bet(self, acca_id: str, req: PlaceBetRequest) -> PlaceBetResponse:
        if not req.confirmed:
            return PlaceBetResponse(
                ok=False,
                dry_run=True,
                message="Confirmation required — review legs/odds/stake in the modal",
            )

        with self._lock:
            ticket = self._pending_accas.get(acca_id)
            stake = self._pending_stakes.get(acca_id)
            settings_view = self.get_settings()

        if ticket is None or stake is None:
            return PlaceBetResponse(
                ok=False,
                dry_run=True,
                message="Unknown or expired acca — run Scan Now again",
            )

        if req.stake_ngn is not None:
            stake = req.stake_ngn

        settings = self.effective_settings()
        guards = Guardrails(settings, self.ledger)

        live_mode = (
            settings_view.execution_mode == "live" and settings_view.live_confirmed
        )
        dry_run = not live_mode
        confirm_live = live_mode

        if live_mode:
            life_block = self.assert_placement_lifecycle_allowed()
            if life_block:
                return PlaceBetResponse(
                    ok=False, dry_run=True, message=life_block
                )

        # 5R halt blocks automated live placement only; dry-run booking codes
        # and recommendations still proceed (streak remains visible in status).
        if live_mode:
            ks = guards.check_kill_switch(enforce=True)
            if not ks.allowed:
                self.ledger.log_activity(
                    f"Place blocked by kill switch: {ks.reasons[0]}",
                    level="error",
                    category="place",
                )
                return PlaceBetResponse(
                    ok=False,
                    dry_run=True,
                    message=ks.reasons[0],
                    blocked_by_kill_switch=True,
                )

        if live_mode:
            decision = guards.assert_live_allowed(confirm_live=True)
            if not decision.allowed:
                return PlaceBetResponse(
                    ok=False,
                    dry_run=True,
                    message="; ".join(decision.reasons),
                )

        ticket_id = str(uuid.uuid4())
        # Live placement: fail-closed balance gate before sizing/preflight.
        # Dry-run booking codes still use last-known for paper stake display.
        verified_balance = self._balance_ngn or 0.0
        if live_mode:
            # Defer the verified read to the browser section below so we can
            # refresh under the browser lock; pre-check aging/stale/missing now.
            prelim = self._ensure_verified_balance_for_placement(
                settings=settings,
                snapshot=None,
                allow_refresh=False,
            )
            if (
                not prelim.allowed
                and not prelim.needs_refresh
            ):
                return PlaceBetResponse(
                    ok=False,
                    dry_run=True,
                    message=(
                        f"{CUSTOMER_BALANCE_BLOCK_REASON} "
                        f"[{prelim.code}] {prelim.admin_reason}"
                    ),
                )

        pre = guards.preflight(
            balance_ngn=verified_balance,
            ticket=ticket,
            confirm_live=confirm_live,
            ticket_id=ticket_id,
            require_live=live_mode,
            acquire_lock=False,
        )
        if not pre.allowed or pre.stake is None:
            msg = "; ".join(pre.reasons) or "preflight denied"
            return PlaceBetResponse(ok=False, dry_run=dry_run, message=msg)

        stake = pre.stake.stake_ngn
        lock_acquired = False
        placed_ok = False
        browser_settings = self.settings_for_browser(settings)

        if not self._browser_lock.acquire(blocking=False):
            return PlaceBetResponse(
                ok=False, dry_run=dry_run, message=self._browser_busy_message()
            )
        try:
            with self._driver_factory(browser_settings, headed=True) as driver:
                if live_mode:
                    try:
                        snap = driver.read_balance_and_bets(navigate=True)
                    except Exception as exc:
                        from tt_elite_bot.sportybet_driver import BalanceSnapshot

                        logger.warning(
                            "Balance read before manual place failed: %s", exc
                        )
                        snap = BalanceSnapshot(
                            available_ngn=0.0,
                            open_bets=0,
                            raw_text="",
                            readable=False,
                            verified=False,
                            read_error=BALANCE_READ_FAILED,
                        )
                    gate = self._ensure_verified_balance_for_placement(
                        settings=settings,
                        driver=driver,
                        snapshot=snap,
                        allow_refresh=True,
                    )
                    if not gate.allowed or gate.verified_balance_ngn is None:
                        return PlaceBetResponse(
                            ok=False,
                            dry_run=True,
                            message=(
                                f"{CUSTOMER_BALANCE_BLOCK_REASON} "
                                f"[{gate.code}] {gate.admin_reason}"
                            ),
                        )
                    verified_balance = float(gate.verified_balance_ngn)
                    # Re-size stake from the verified balance (never last-known).
                    re_pre = guards.preflight(
                        balance_ngn=verified_balance,
                        ticket=ticket,
                        confirm_live=True,
                        ticket_id=ticket_id,
                        require_live=True,
                        acquire_lock=False,
                    )
                    if not re_pre.allowed or re_pre.stake is None:
                        msg = "; ".join(re_pre.reasons) or "preflight denied"
                        return PlaceBetResponse(
                            ok=False, dry_run=True, message=msg
                        )
                    stake = re_pre.stake.stake_ngn
                if dry_run:
                    # Dry-Run only: Book Bet → capture code — never Place Bet.
                    book = driver.generate_booking_code(
                        ticket.legs, stake, navigate=True
                    )
                    code = (
                        _sanitize_booking_code(book.booking_code)
                        or book.booking_code
                    )
                    legs_payload = self._legs_payload_with_booking(
                        ticket, list(book.legs or [])
                    )
                    booking_odds = float(book.total_odds or ticket.total_odds)
                    self.ledger.record_open_ticket(
                        ticket_id,
                        booking_code=code,
                        total_odds=ticket.total_odds,
                        stake_ngn=stake,
                        legs=legs_payload,
                        scan_odds=ticket.total_odds,
                        booking_odds=booking_odds,
                        mode="dry_run",
                    )
                    self.ledger.increment_daily_bet(stake)
                    TelegramNotifier(settings).alert_booking(
                        booking_code=code or "unknown",
                        stake_ngn=stake,
                        ticket=ticket,
                        mode="dry_run",
                        dry_run=True,
                        played_legs=list(book.legs or []),
                        played_total_odds=booking_odds,
                    )
                    self.ledger.log_activity(
                        f"Dry-run booked {code} stake=₦{stake:.2f}",
                        category="place",
                    )
                    return PlaceBetResponse(
                        ok=True,
                        dry_run=True,
                        message=(
                            f"Booking code {code} captured — "
                            "no money placed (Dry-Run mode)"
                        ),
                        booking_code=code,
                        ticket_id=ticket_id,
                    )

                # LIVE: no Book Bet — Place → Confirm → success-modal code.
                lock = guards.check_and_lock_ticket(ticket, ticket_id=ticket_id)
                if not lock.allowed:
                    self._best_effort_clear_slip(driver, context="manual place lock")
                    msg = "; ".join(lock.reasons) or "duplicate lock denied"
                    self._alert_placement(
                        reason_code=REASON_DUPLICATE_LOCK,
                        detail=msg,
                        legs=ticket_leg_labels(ticket),
                        next_action="choose a different combo",
                    )
                    return PlaceBetResponse(
                        ok=False, dry_run=False, message=msg
                    )
                lock_acquired = True

                def _drift(expected_legs, **kwargs):
                    return guards.check_odds_drift(expected_legs, **kwargs)

                place = driver.place_bet(
                    ticket.legs,
                    stake,
                    drift_checker=_drift,
                    expected_total_odds=ticket.total_odds,
                    navigate=True,
                )
                if place.aborted or not place.placed:
                    drift_reasons = list(getattr(place, "drift_reasons", None) or [])
                    msg = f"Live place aborted: {place.reason}"
                    if drift_reasons:
                        msg += f" ({'; '.join(drift_reasons)})"
                    self._best_effort_clear_slip(driver, context="manual place abort")
                    self.ledger.log_activity(msg, level="warning", category="place")
                    self._alert_placement(
                        reason_code=getattr(place, "reason_code", None)
                        or classify_place_failure(place.reason or ""),
                        detail=msg,
                        legs=ticket_leg_labels(ticket),
                        next_action="review slip / retry",
                    )
                    return PlaceBetResponse(
                        ok=False,
                        dry_run=False,
                        message=msg,
                        drift_reasons=drift_reasons,
                    )

                code = _sanitize_booking_code(
                    getattr(place, "booking_code", None)
                )
                from tt_elite_bot.bet_history import ticket_display_label
                from tt_elite_bot.booking_code_capture import (
                    booking_code_missing_log_line,
                )

                code_display = ticket_display_label(
                    {"booking_code": code, "ticket_id": ticket_id}
                )
                slip_legs = list(getattr(place, "slip_legs", None) or [])
                try:
                    booking_odds = float(
                        getattr(place, "slip_total_odds", None) or ticket.total_odds
                    )
                except (TypeError, ValueError):
                    booking_odds = float(ticket.total_odds)
                legs_payload = self._legs_payload_with_booking(ticket, slip_legs)
                sb_tid = str(
                    getattr(place, "sportybet_ticket_id", None) or ""
                ).strip() or None
                self.ledger.record_open_ticket(
                    ticket_id,
                    booking_code=code,
                    total_odds=float(booking_odds or ticket.total_odds),
                    stake_ngn=stake,
                    legs=legs_payload,
                    scan_odds=ticket.total_odds,
                    booking_odds=booking_odds,
                    mode="live",
                    sportybet_ticket_id=sb_tid,
                )
                placed_ok = True
                self.ledger.increment_daily_bet(stake)
                notifier = TelegramNotifier(settings)
                if code:
                    notifier.alert_booking(
                        booking_code=code,
                        stake_ngn=stake,
                        ticket=ticket,
                        mode="live",
                        dry_run=False,
                        played_legs=slip_legs,
                        played_total_odds=booking_odds,
                    )
                    self.ledger.log_activity(
                        f"LIVE placed {code_display} stake=₦{stake:.2f}",
                        level="warning",
                        category="place",
                    )
                    msg = f"Live bet placed — code {code_display}"
                else:
                    notifier.alert_booking_code_missing(
                        sportybet_ticket_id=sb_tid,
                        local_ticket_id=str(ticket_id or ""),
                        bet_type=str(
                            getattr(ticket, "bet_type", None) or "live"
                        ),
                    )
                    miss = booking_code_missing_log_line(
                        bet_type=str(
                            getattr(ticket, "bet_type", None) or "live"
                        ),
                        local_ticket_id=str(ticket_id or ""),
                        sportybet_ticket_id=sb_tid,
                    )
                    self.ledger.log_activity(
                        miss, level="warning", category="place"
                    )
                    msg = miss
                return PlaceBetResponse(
                    ok=True,
                    dry_run=False,
                    message=msg,
                    booking_code=code,
                    ticket_id=ticket_id,
                )
        except SessionWallError as exc:
            return PlaceBetResponse(
                ok=False, dry_run=dry_run, message=f"Session wall: {exc}"
            )
        except Exception as exc:
            logger.exception("Place bet failed")
            return PlaceBetResponse(
                ok=False,
                dry_run=dry_run,
                message=humanize_playwright_error(exc),
            )
        finally:
            if lock_acquired and not placed_ok:
                try:
                    guards.release_ticket_lock(ticket_id)
                except Exception as exc:
                    logger.warning(
                        "Failed to release duplicate lock for %s: %s",
                        ticket_id,
                        exc,
                    )
            self._browser_lock.release()

    # ------------------------------------------------------------------ misc actions

    def reset_kill_switch(self) -> MessageOut:
        settings = self.effective_settings()
        # Record the losses being acknowledged so the next Bet History sync on
        # Scan/Refresh does not restore them. Fall back to the stored streak when
        # no history sync has been recorded yet (engine upgraded mid-streak).
        baseline = max(
            self._history_int_meta("last_history_loss_streak"),
            self.ledger.get_consecutive_losses(),
        )
        Guardrails(settings, self.ledger).reset_kill_switch()
        self.ledger.set_meta("loss_streak_reset_offset", str(baseline))
        # A reset is the latest instruction: drop any pending explicit re-sync
        # (possibly left over from before this fix, when the flag was never read).
        self.ledger.set_dashboard_setting("sync_loss_streak_next", "0")
        self.ledger.log_activity(
            "Kill switch / loss streak reset"
            + (
                f" (Bet History losses acknowledged: {baseline}; "
                "only newer losses will count)"
                if baseline > 0
                else ""
            ),
            category="risk",
        )
        return MessageOut(ok=True, message="Kill switch cleared; streak reset to 0")

    def reset_delta_recovery(
        self, *, base_target_ngn: Optional[float] = None
    ) -> MessageOut:
        """Manual reset of Model A recovery state (step=1, lost=0)."""
        store = DeltaRecoveryStore(self.ledger)
        state = store.reset(base_target_ngn=base_target_ngn)
        msg = (
            "Delta recovery reset: step=1, cycle_lost=₦0, "
            f"base_target=₦{state.base_target_ngn:.0f}"
        )
        self.ledger.log_activity(msg, category="risk")
        return MessageOut(ok=True, message=msg)

    def test_telegram(self) -> MessageOut:
        settings = self.effective_settings()
        notifier = TelegramNotifier(settings)
        try:
            if not notifier.configured:
                return MessageOut(
                    ok=False,
                    message="Telegram not configured (set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID in .env)",
                )
            ok = notifier.send(
                "✅ <b>TT Elite dashboard</b>\nTest alert from local web UI."
            )
            self.ledger.log_activity(
                "Telegram test " + ("sent" if ok else "failed"),
                level="info" if ok else "error",
                category="telegram",
            )
            return MessageOut(
                ok=ok,
                message="Test alert sent" if ok else "Telegram send failed",
            )
        finally:
            notifier.close()

    def settle_ticket(self, ticket_id: str, result: str) -> MessageOut:
        result = result.lower().strip()
        if result not in {"win", "loss", "void"}:
            raise ValueError("result must be win|loss|void")
        settings = self.effective_settings()
        guards = Guardrails(settings, self.ledger)
        streak, tripped = guards.on_ticket_settled(ticket_id, result)
        msg = f"Settled {ticket_id} as {result}. streak={streak}"
        if tripped:
            msg += " — KILL SWITCH TRIPPED"
            TelegramNotifier(settings).alert_kill_switch(
                streak, self.ledger.get_meta("kill_switch_reason") or ""
            )
        self.ledger.log_activity(msg, category="settle")
        return MessageOut(ok=True, message=msg)

    def _localize_history_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Rewrite common timestamp keys to site-local ISO (UTC stays in DB)."""
        settings = self.effective_settings()
        out = dict(row)
        for key in (
            "created_at",
            "placed_at",
            "settled_at",
            "expires_at",
            "started_at",
            "finished_at",
        ):
            if key in out and out[key]:
                raw = out[key]
                localized = _site_iso(raw, settings=settings)
                if localized:
                    out[key] = localized
                    out[f"{key}_display"] = format_site_timestamp(
                        raw, settings=settings, with_date=False
                    )
        return out

    def get_history(self) -> HistoryOut:
        return HistoryOut(
            tickets=[
                self._localize_history_row(t) for t in self.ledger.list_tickets()
            ],
            scorelines=[
                self._localize_history_row(s)
                for s in self.ledger.list_scorelines()
            ],
            scans=[
                self._localize_history_row(s) for s in self.ledger.list_scans()
            ],
            pnl=self.ledger.pnl_summary(),
            leg_stats=self.ledger.logged_leg_stats(),
        )

    @staticmethod
    def _summary_ticket(row: dict[str, Any]) -> SummaryTicketOut:
        return SummaryTicketOut(
            ticket_id=str(row.get("ticket_id") or ""),
            booking_code=row.get("booking_code"),
            sportybet_ticket_id=row.get("sportybet_ticket_id"),
            status=str(row.get("status") or ""),
            result=row.get("result"),
            stake_ngn=float(row.get("stake_ngn") or 0),
            total_odds=float(row.get("total_odds") or 0),
            mode=str(row.get("mode") or ""),
            bet_type=str(row.get("bet_type") or ""),
            placed_at=row.get("placed_at"),
            settled_at=row.get("settled_at"),
            legs=list(row.get("legs") or []),
        )

    def get_summary(self) -> SummaryOut:
        """
        One atomic, read-only operator snapshot under the service lock.

        Built from a single consistent read — not several API calls stitched
        at different moments. Never includes credentials, cookies, tokens,
        session files, or Telegram secrets.
        """
        with self._lock:
            eff = self.effective_settings()
            customer_id = self.customer_id
            data_source_at = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            freshness, age = self._balance_freshness(settings=eff)
            block = self._placement_block_public()
            tickets = list(self.ledger.list_tickets(limit=200))
            open_tickets = [
                self._summary_ticket(t)
                for t in tickets
                if str(t.get("status") or "") == "open"
            ]
            recent_settlements = [
                self._summary_ticket(t)
                for t in tickets
                if str(t.get("status") or "") == "settled"
            ][:20]
            split = self.ledger.pnl_summary_split()
            session = self._session_for_status()
            pending_rows = self.ledger.list_reconciliation_pending(
                customer_id=customer_id, limit=50
            )
            pending = [
                ReconciliationPendingOut(
                    id=int(r["id"]),
                    customer_id=str(r.get("customer_id") or customer_id),
                    match_tier=str(r.get("match_tier") or ""),
                    sportybet_ticket_id=r.get("sportybet_ticket_id"),
                    booking_code=r.get("booking_code"),
                    composite_key=str(r.get("composite_key") or ""),
                    local_ticket_id=r.get("local_ticket_id"),
                    state=str(r.get("state") or "reconciliation_pending"),
                    open_bets_status=r.get("open_bets_status"),
                    history_status=r.get("history_status"),
                    created_at=r.get("created_at"),
                    updated_at=r.get("updated_at"),
                )
                for r in pending_rows
            ]
            return SummaryOut(
                data_source_at=data_source_at,
                session=session,
                balance_ngn=self._balance_ngn,
                balance_observed_at=self._balance_observed_at,
                balance_freshness=freshness,
                balance_age_seconds=age,
                balance_data_label=self._balance_data_label(freshness),
                placement_blocked=bool(block["placement_blocked"]),
                balance_block_code=block["balance_block_code"],
                balance_block_customer_reason=str(
                    block["balance_block_customer_reason"] or ""
                ),
                balance_block_admin_reason=str(
                    block["balance_block_admin_reason"] or ""
                ),
                open_tickets=open_tickets,
                recent_settlements=recent_settlements,
                pnl=SummaryPnlOut(
                    actual=dict(split.get("actual") or {}),
                    paper=dict(split.get("paper") or {}),
                ),
                last_history_read_at=self.ledger.get_meta(
                    "last_bet_history_read_at"
                ),
                reconciliation_pending=pending,
                customer_id=customer_id,
                api_compatibility="customer_v1",
                site_timezone=(
                    str(getattr(eff, "site_timezone", "") or "").strip()
                    or getattr(site_tz_from_settings(eff), "key", "")
                    or "America/Toronto"
                ),
                site_timezone_abbr=site_timezone_abbr(settings=eff),
            )

    def get_leg_stats(self) -> dict[str, Any]:
        return self.ledger.logged_leg_stats()

    def _run_settlement_pass(
        self,
        *,
        settings: Optional[Settings] = None,
        driver: Any = None,
        candidates: Optional[list[MatchCandidate]] = None,
    ) -> dict[str, Any]:
        """
        Settle open tickets: SportyBet Bet History first, PongData fallback.

        PongData never overrides a SportyBet result. Also resets today's
        pre-kickoff false scan_legs outcomes (one-time) and reopens premature
        ticket settlements.
        """
        settings = settings or self.effective_settings()
        source = str(
            getattr(settings, "settlement_source", "sportybet_then_pongdata")
            or "sportybet_then_pongdata"
        ).strip().lower()
        summary: dict[str, Any] = {
            "sportybet_tickets": 0,
            "sportybet_legs": 0,
            "pongdata_tickets": 0,
            "pongdata_legs": 0,
            "reopened": 0,
            "prekickoff_reset": 0,
        }

        try:
            summary["prekickoff_reset"] = (
                self.ledger.reset_pre_kickoff_scan_leg_outcomes(
                    settings=settings
                )
            )
        except Exception as exc:
            logger.info("pre-kickoff scan_legs reset skipped: %s", exc)

        reopened = self.ledger.reopen_prematurely_settled_tickets(
            settings=settings
        )
        summary["reopened"] = len(reopened)
        for item in reopened:
            self.ledger.log_activity(
                (
                    "Reopened premature settlement: "
                    f"{item.get('booking_code') or item.get('ticket_id')} "
                    f"was {item.get('result')} at {item.get('settled_at')} "
                    f"before kickoff {item.get('earliest_kickoff')}"
                ),
                level="warning",
                category="settle",
            )

        use_sporty = source in {
            "sportybet",
            "sportybet_then_pongdata",
            "sportybet_pongdata_fallback",
        }
        use_pong = source in {
            "pongdata",
            "sportybet_then_pongdata",
            "sportybet_pongdata_fallback",
        }

        if use_sporty:
            hist: list[Any] = []
            owned_driver = False
            active = driver
            try:
                if active is None:
                    active = self._driver_factory(
                        self.settings_for_browser(settings),
                        headed=settings.headed,
                    )
                    active.__enter__()
                    owned_driver = True
                reader = getattr(active, "read_bet_history_tickets", None)
                if callable(reader):
                    from tt_elite_bot.bet_history import ticket_display_label

                    open_locals = [
                        t
                        for t in self.ledger.list_tickets(limit=200)
                        if str(t.get("status") or "").lower() == "open"
                    ]
                    self.ledger.log_activity(
                        (
                            "SportyBet Bet History pass starting: "
                            f"open_locals={len(open_locals)} "
                            f"labels="
                            f"{[ticket_display_label(t) for t in open_locals[:12]]}"
                        ),
                        category="settle",
                    )
                    # Ticket-id-only backfill for placeholders missing a
                    # booking code (History never shows the share code).
                    backfill_fn = getattr(
                        active, "backfill_sportybet_ticket_ids", None
                    )
                    if callable(backfill_fn):
                        try:
                            filled = backfill_fn(
                                open_locals,
                                navigate=True,
                                return_to_tournament=False,
                                activity_log=self.ledger.log_activity,
                            )
                            for local_id, sb_id in (filled or {}).items():
                                if self.ledger.set_sportybet_ticket_id(
                                    local_id, sb_id
                                ):
                                    self.ledger.log_activity(
                                        (
                                            "Backfilled sportybet_ticket_id="
                                            f"{sb_id} for "
                                            f"{ticket_display_label({'ticket_id': local_id})}"
                                        ),
                                        category="settle",
                                    )
                            # Refresh open locals after backfill so settlement
                            # matching can use newly stored ticket ids.
                            if filled:
                                open_locals = [
                                    t
                                    for t in self.ledger.list_tickets(limit=200)
                                    if str(t.get("status") or "").lower()
                                    == "open"
                                ]
                        except Exception as exc:
                            logger.info(
                                "sportybet ticket-id backfill skipped: %s", exc
                            )
                    # Open-local-first: only open Ticket Details for list rows
                    # that soft-match an open local ticket (never Delete/Cashout).
                    try:
                        hist = reader(
                            views=("Settled",),
                            navigate=True,
                            return_to_tournament=True,
                            open_tickets=open_locals,
                            activity_log=self.ledger.log_activity,
                        )
                    except TypeError:
                        # Older driver stubs in tests may lack new kwargs.
                        try:
                            hist = reader(
                                views=("Settled",),
                                navigate=True,
                                return_to_tournament=True,
                                open_tickets=open_locals,
                            )
                        except TypeError:
                            hist = reader(
                                views=("Settled",),
                                navigate=True,
                                return_to_tournament=True,
                            )
                else:
                    self.ledger.log_activity(
                        "SportyBet Bet History pass skipped: driver has no reader",
                        level="warning",
                        category="settle",
                    )
                hist_n = len(hist) if hist else 0
                if hist is not None and callable(reader):
                    # Successful history scrape (even empty) counts as a read.
                    self._mark_history_read()
                if hist:
                    sporty = self.ledger.settle_tickets_from_sportybet(
                        hist, settings=settings
                    )
                    summary["sportybet_tickets"] = int(
                        sporty.get("tickets") or 0
                    )
                    summary["sportybet_legs"] = int(
                        sporty.get("scan_legs") or 0
                    )
                    self.ledger.log_activity(
                        (
                            "SportyBet settlement: "
                            f"details_read={hist_n} "
                            f"tickets={summary['sportybet_tickets']} "
                            f"legs={summary['sportybet_legs']} "
                            f"unmatched={sporty.get('unmatched', 0)} "
                            f"ids="
                            f"{[getattr(h, 'ticket_id', None) for h in hist[:12]]}"
                        ),
                        category="settle",
                    )
                else:
                    self.ledger.log_activity(
                        (
                            "SportyBet settlement: no Ticket Details collected "
                            f"(details_read=0; check Bet History prematch logs)"
                        ),
                        level="warning",
                        category="settle",
                    )
            except Exception as exc:
                logger.info("SportyBet settlement skipped: %s", exc)
                self.ledger.log_activity(
                    f"SportyBet settlement failed (fallback continues): {exc}",
                    level="warning",
                    category="settle",
                )
            finally:
                if owned_driver and active is not None:
                    try:
                        active.__exit__(None, None, None)
                    except Exception:
                        pass

        if use_pong:
            try:
                shared = self.ledger.settle_from_shared_customer_outcomes(
                    source_customer_id=OWNER_CUSTOMER_ID,
                    session_date=site_session_date(settings),
                )
                if shared.get("tickets") or shared.get("scan_legs"):
                    self.ledger.log_activity(
                        "Applied shared admin outcomes: "
                        f"tickets={shared.get('tickets', 0)} "
                        f"legs={shared.get('scan_legs', 0)}",
                        category="settle",
                    )
            except Exception as exc:
                logger.info("Shared customer outcome fan-out skipped: %s", exc)
            try:
                # Match outcomes are authoritative shared facts. Import the
                # admin/owner result into this customer's ledger, then settle
                # only tickets and scan legs belonging to this customer.
                imported = self.ledger.import_shared_scorelines(
                    source_customer_id=OWNER_CUSTOMER_ID,
                    session_date=site_session_date(settings),
                )
                if imported:
                    self.ledger.log_activity(
                        f"Imported {imported} shared admin scoreline(s)",
                        category="settle",
                    )
            except Exception as exc:
                logger.info("Shared scoreline import skipped: %s", exc)
            try:
                cands = list(
                    candidates
                    if candidates is not None
                    else (self._last_candidates or [])
                )
                h2h = H2HClient(
                    primary_base=settings.h2h_primary_base,
                    secondary_base=settings.h2h_secondary_base,
                    tertiary_base=settings.h2h_tertiary_base,
                    pongdata_base=settings.h2h_pongdata_base,
                    lookback=settings.h2h_lookback,
                    recent_window=settings.h2h_recent_window,
                )
                h2h.apply_pongdata_session_sweeps(self.ledger, cands)
            except Exception as exc:
                logger.info("PongData open-ticket sweeps skipped: %s", exc)
            try:
                pong = self.ledger.settle_outcomes_from_scorelines(
                    settings=settings
                )
                summary["pongdata_tickets"] = int(pong.get("tickets") or 0)
                summary["pongdata_legs"] = int(pong.get("scan_legs") or 0)
                if summary["pongdata_tickets"] or summary["pongdata_legs"]:
                    self.ledger.log_activity(
                        (
                            "PongData fallback settlement: "
                            f"legs={summary['pongdata_legs']} "
                            f"tickets={summary['pongdata_tickets']}"
                        ),
                        category="settle",
                    )
            except Exception as exc:
                logger.info("PongData settlement skipped: %s", exc)

        # Idempotent Model A recovery updates for delta-owned tickets settled
        # via SportyBet / PongData paths (bypass on_ticket_settled).
        try:
            applied = self.ledger.sync_delta_recovery_from_settled_tickets()
            summary["delta_recovery_applied"] = int(applied)
            if applied:
                state = DeltaRecoveryStore(self.ledger).get_state()
                self.ledger.log_activity(
                    (
                        f"Delta recovery synced for {applied} ticket(s): "
                        f"step={state.step} cycle_lost=₦{state.cycle_lost_ngn:.0f}"
                    ),
                    category="settle",
                )
        except Exception as exc:
            logger.info("Delta recovery sync skipped: %s", exc)

        return summary

    def settle_outcomes(self) -> MessageOut:
        """Settle today's tickets: SportyBet Bet History, then PongData."""
        settings = self.effective_settings()
        with self._lock:
            cands = list(self._last_candidates or [])
        summary = self._run_settlement_pass(
            settings=settings, driver=None, candidates=cands
        )
        msg = (
            "Settled "
            f"sportybet_tickets={summary.get('sportybet_tickets', 0)} "
            f"pongdata_tickets={summary.get('pongdata_tickets', 0)} "
            f"legs={int(summary.get('sportybet_legs', 0)) + int(summary.get('pongdata_legs', 0))}"
        )
        if summary.get("reopened"):
            msg += f"; reopened_premature={summary['reopened']}"
        if summary.get("prekickoff_reset"):
            msg += f"; prekickoff_reset={summary['prekickoff_reset']}"
        self.ledger.log_activity(msg, category="settle")
        return MessageOut(ok=True, message=msg)

    def get_activity(self, limit: int = 100) -> ActivityOut:
        settings = self.effective_settings()
        items: list[dict[str, Any]] = []
        for row in self.ledger.list_activity(limit=limit):
            item = dict(row)
            raw = item.get("created_at")
            localized = _site_iso(raw, settings=settings)
            if localized:
                item["created_at"] = localized
            item["created_at_display"] = format_site_timestamp(
                raw, settings=settings, with_date=False
            )
            items.append(item)
        return ActivityOut(items=items)

    # ------------------------------------------------------------------ auto-scan

    def _schedule_next_auto_scan(self) -> None:
        with self._lock:
            self._auto_scan_next_at = _utc_now() + timedelta(
                minutes=max(1, self._auto_scan_interval)
            )

    def _ensure_auto_scan_thread(self) -> None:
        if self._auto_thread and self._auto_thread.is_alive():
            return
        self._auto_stop.clear()

        def _loop() -> None:
            # Auto-scan always runs as owner (in-process; Bukola's machine).
            with customer_scope(OWNER_CUSTOMER_ID):
                while not self._auto_stop.is_set():
                    if not self._auto_scan_enabled:
                        self._auto_stop.wait(2.0)
                        continue
                    now = _utc_now()
                    next_at = self._auto_scan_next_at
                    if next_at is None:
                        self._schedule_next_auto_scan()
                        continue
                    if now >= next_at:
                        if not self._scan.running:
                            self.ledger.log_activity(
                                "Auto-scan triggered", category="scan"
                            )
                            self.start_scan(background=True)
                        self._schedule_next_auto_scan()
                    self._auto_stop.wait(2.0)

        self._auto_thread = threading.Thread(
            target=_loop, name="tt-auto-scan", daemon=True
        )
        self._auto_thread.start()

    def _ensure_customer_auto_scan_thread(self, customer_id: str) -> None:
        """D10: per-customer auto-scan loop for a non-owner Wagerly customer.

        Runs entirely inside that customer's scope (own ledger, settings,
        browser profile + lock). Never touches the owner thread or session.
        Placement inside the scan still requires lifecycle ``active`` +
        live dual-confirm + fresh balance (``evaluate_placement_allowed``).
        """
        cid = validate_customer_id(customer_id)
        if cid == OWNER_CUSTOMER_ID:
            raise ValueError("owner uses the owner auto-scan thread")
        threads = self.__dict__.setdefault("_customer_auto_threads", {})
        existing = threads.get(cid)
        if existing is not None and existing.is_alive():
            return
        self._auto_stop.clear()

        def _loop() -> None:
            with customer_scope(cid):
                while not self._auto_stop.is_set():
                    if not self._auto_scan_enabled:
                        self._auto_stop.wait(2.0)
                        continue
                    next_at = self._auto_scan_next_at
                    if next_at is None:
                        self._schedule_next_auto_scan()
                        continue
                    if _utc_now() >= next_at:
                        if not self._scan.running:
                            self.ledger.log_activity(
                                "Auto-scan triggered (customer)", category="scan"
                            )
                            self.start_scan(background=True)
                        self._schedule_next_auto_scan()
                    self._auto_stop.wait(2.0)

        t = threading.Thread(
            target=_loop, name=f"tt-auto-scan-{cid}", daemon=True
        )
        threads[cid] = t
        t.start()

    def start_scan_all_customers(self) -> dict[str, Any]:
        """Queue one scan for every connected, non-disabled customer.

        Each scan still runs in that customer's isolated runtime/browser and
        ledger; this only provides an admin fan-out trigger.
        """
        queued: list[str] = []
        skipped: list[dict[str, str]] = []
        for row in self._lifecycle.list_customers():
            cid = str(row.get("customer_id") or "").strip()
            if not cid or cid == OWNER_CUSTOMER_ID:
                continue
            if row.get("state") in ("disabled", "disconnected", "paused"):
                skipped.append({"customer_id": cid, "reason": str(row.get("state"))})
                continue
            if not row.get("connection_ready"):
                skipped.append({"customer_id": cid, "reason": "not_connected"})
                continue
            try:
                with customer_scope(cid):
                    self.ledger.log_activity("Admin scan-all queued", category="scan")
                    self.start_scan(background=True)
                queued.append(cid)
            except Exception as exc:
                skipped.append({"customer_id": cid, "reason": str(exc)[:160]})
        return {"queued": queued, "skipped": skipped}

    def scan_all_status(self) -> dict[str, Any]:
        items = []
        for row in self._lifecycle.list_customers():
            cid = str(row.get("customer_id") or "").strip()
            if not cid or cid == OWNER_CUSTOMER_ID:
                continue
            try:
                with customer_scope(cid):
                    status = self.get_scan_status().model_dump()
                items.append({"customer_id": cid, **status})
            except Exception as exc:
                items.append({"customer_id": cid, "running": False, "phase": "error", "message": str(exc)[:160]})
        return {"items": items}

    def start_background_tasks(self) -> None:
        with customer_scope(OWNER_CUSTOMER_ID):
            if self._auto_scan_enabled:
                self._ensure_auto_scan_thread()
                if self._auto_scan_next_at is None:
                    self._schedule_next_auto_scan()
            self._ensure_telegram_commands()
        # D10: resume persisted auto-scan for connected non-owner customers.
        try:
            rows = self._lifecycle.list_customers()
        except Exception:
            rows = []
        for row in rows:
            cid = str(row.get("customer_id") or "")
            if not cid or cid == OWNER_CUSTOMER_ID:
                continue
            if row.get("state") in ("disabled", "disconnected"):
                continue
            if not row.get("connection_ready"):
                continue
            try:
                with customer_scope(cid):
                    if self._auto_scan_enabled:
                        self._ensure_customer_auto_scan_thread(cid)
                        if self._auto_scan_next_at is None:
                            self._schedule_next_auto_scan()
            except Exception:
                logger.exception("Customer auto-scan resume failed for %s", cid)

    def _ensure_telegram_commands(self) -> None:
        """Start (or no-op restart) the Telegram getUpdates long-poller."""
        # Poller is owner-scoped; ledger property resolves via ContextVar.
        if self._telegram_commands is None:
            self._telegram_commands = TelegramCommandPoller(self, self.ledger)
        self._telegram_commands.start()

    def shutdown(self) -> None:
        self._auto_stop.set()
        if self._telegram_commands is not None:
            try:
                self._telegram_commands.stop()
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Telegram command poller stop failed: %s", exc)
        with customer_scope(OWNER_CUSTOMER_ID):
            self.ledger.log_activity(
                "Dashboard service stopped", category="system"
            )

    # ------------------------------------------------------------------ test helpers

    def inject_scan_result_for_tests(
        self,
        result: StrategyResult,
        *,
        balance_ngn: float = 10_000.0,
        candidates: Optional[list[MatchCandidate]] = None,
    ) -> ScanResultOut:
        """Build pending accas from a StrategyResult without Playwright."""
        settings = self.effective_settings()
        guards = Guardrails(settings, self.ledger)
        accas: list[AccaOut] = []
        pending: dict[str, AccaTicket] = {}
        stakes: dict[str, float] = {}
        for ticket in result.tickets:
            acca_id = str(uuid.uuid4())
            plan = guards.size_stake(balance_ngn, share=ticket.stake_share)
            pending[acca_id] = ticket
            stakes[acca_id] = plan.stake_ngn
            accas.append(
                self._serialize_ticket(
                    ticket, acca_id=acca_id, stake_ngn=plan.stake_ngn
                )
            )
        # Default upcoming list = matches already present on the result.
        if candidates is None:
            seen: dict[str, MatchCandidate] = {}
            for leg in result.clean_legs:
                seen[leg.match_id] = leg.match
            for w in result.watch_list:
                seen[w.match.match_id] = w.match
            for item in result.rejected:
                try:
                    rej = item if isinstance(item, RejectedItem) else None
                    if rej is None and isinstance(item, tuple) and item:
                        m = item[0]
                        if isinstance(m, MatchCandidate):
                            seen[m.match_id] = m
                    elif rej is not None:
                        seen[rej.match.match_id] = rej.match
                except Exception:
                    pass
            candidates = list(seen.values())
        with self._lock:
            self._pending_accas = pending
            self._pending_stakes = stakes
            self._balance_ngn = balance_ngn
            self._last_clean_legs = list(result.clean_legs)
            self._last_watch_items = list(result.watch_list)
            self._last_candidates = list(candidates)
            rejected = [
                serialize_rejected_dict(item, odds_as_string=True)
                for item in result.rejected
            ]
            out = ScanResultOut(
                status=result.status,
                reason=result.reason,
                clean_legs=[self._serialize_leg(leg) for leg in result.clean_legs],
                accas=accas,
                watch_list=self._serialize_watch(result),
                rejected=rejected,
            )
            self._last_result = out
            self._scan = self._scan.model_copy(
                update={
                    "running": False,
                    "phase": "done",
                    "message": result.reason or result.status,
                    "finished_at": _iso(_utc_now()),
                    "last_status": result.status,
                    "pass_reason": result.reason if result.status == "PASS" else None,
                }
            )
        return out

    def set_pending_ticket_for_tests(
        self, acca_id: str, ticket: AccaTicket, stake_ngn: float
    ) -> None:
        with self._lock:
            self._pending_accas[acca_id] = ticket
            self._pending_stakes[acca_id] = stake_ngn
