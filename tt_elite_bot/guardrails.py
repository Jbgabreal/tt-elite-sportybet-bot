"""Hard risk guardrails: mode, stake, kill-switch, daily caps, locks, odds-drift."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

from tt_elite_bot.config import ExecutionMode, Settings
from tt_elite_bot.delta_recovery import (
    DEFAULT_DELTA_BASE_TARGET_NGN,
    DeltaRecoveryStore,
    compute_delta_stake_ngn,
)
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import AccaTicket, CleanLeg, live_odds_rejection_reason
from tt_elite_bot.strategy_profiles import normalize_strategy_profile


VALID_STAKE_MODES = ("percentage", "fixed")
VALID_ROUNDING_RULES = (
    "none",
    "round_nearest_50",
    "round_down_50",
    "round_up_50",
    "round_down_100",
)


def apply_stake_rounding(raw_ngn: float, rule: str = "round_down_100") -> float:
    """Round a stake amount according to a configured rounding rule."""
    if raw_ngn is None or raw_ngn <= 0:
        return 0.0
    quantized = round(float(raw_ngn), 2)
    if quantized <= 0:
        return 0.0
    if rule == "none":
        return float(math.floor(quantized + 0.5))
    if rule == "round_nearest_50":
        return float(math.floor(quantized / 50.0 + 0.5) * 50)
    if rule == "round_down_50":
        return float(math.floor(quantized / 50.0) * 50)
    if rule == "round_up_50":
        return float(math.ceil(quantized / 50.0) * 50)
    return float(math.floor(quantized / 100.0) * 100)


def floor_percent_stake_to_100(raw_ngn: float) -> float:
    """
    Round a %-of-balance stake DOWN to the nearest ₦100.

    ``stake_ngn = floor(raw / 100) * 100`` where ``raw = balance * stake_pct
    [* share]``. Quantizes to 0.01 NGN first so float dust (e.g.
    ``0.05 * 200_000`` → ``9999.999…``) cannot chop an exact multiple by an
    extra ₦100.

    Example: 5% of ₦207,367.49 → raw 10,368.37 → ₦10,300.
    """
    if raw_ngn is None or raw_ngn <= 0:
        return 0.0
    quantized = round(float(raw_ngn), 2)
    if quantized <= 0:
        return 0.0
    return float(math.floor(quantized / 100.0) * 100)


@dataclass
class StakePlan:
    balance_ngn: float
    raw_stake_ngn: float
    stake_ngn: float
    capped: bool
    floored: bool  # True when rounded stake is below min_stake_ngn (do not place)
    share: float = 1.0


@dataclass
class DriftCheckResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)


@dataclass
class GuardDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    stake: Optional[StakePlan] = None


class Guardrails:
    def __init__(self, settings: Settings, ledger: Ledger) -> None:
        self.settings = settings
        self.ledger = ledger

    # --- mode ---

    def assert_live_allowed(self, confirm_live: bool) -> GuardDecision:
        if self.settings.mode != ExecutionMode.LIVE:
            return GuardDecision(
                allowed=False,
                reasons=[f"MODE={self.settings.mode.value}; live placement disabled"],
            )
        if not confirm_live:
            return GuardDecision(
                allowed=False,
                reasons=["Live placement requires --confirm-live CLI flag"],
            )
        return GuardDecision(allowed=True)

    def execution_is_dry_run(self, confirm_live: bool) -> bool:
        decision = self.assert_live_allowed(confirm_live)
        return not decision.allowed

    # --- kill switch ---

    def _is_owner_account(self) -> bool:
        from tt_elite_bot.customer import OWNER_CUSTOMER_ID

        return getattr(self.ledger, "customer_id", OWNER_CUSTOMER_ID) == OWNER_CUSTOMER_ID

    def _strategy_profile(self) -> str:
        return normalize_strategy_profile(
            getattr(self.settings, "strategy_profile", "alpha")
        )

    def is_delta_profile(self) -> bool:
        return self._strategy_profile() == "delta"

    def kill_switch_enforced(self) -> bool:
        """
        5R halt applies only to the owner's personal bot in automated live mode.

        Wagerly customer accounts are isolated from the owner's 5R kill switch
        and governed by per-customer lifecycle, pause, and Guard gates.
        The ``delta`` strategy profile never uses the 5R kill switch.
        """
        if self.is_delta_profile():
            return False
        if not self._is_owner_account():
            return False
        return self.settings.mode == ExecutionMode.LIVE

    def check_kill_switch(self, *, enforce: Optional[bool] = None) -> GuardDecision:
        """
        Return whether placement/scan may proceed under the 5R kill switch.

        Applies only to the owner account; non-owner Wagerly customers are
        never blocked by the personal 5R kill switch.
        ``delta`` always bypasses the 5R kill switch (no block, no trip).
        When ``enforce`` is None, enforcement follows ``settings.mode`` (live only).
        Pass ``enforce=True`` to force a hard check (tests / explicit callers).
        """
        if self.is_delta_profile():
            return GuardDecision(allowed=True)
        if not self._is_owner_account():
            return GuardDecision(allowed=True)
        should_enforce = self.kill_switch_enforced() if enforce is None else enforce
        if not should_enforce:
            return GuardDecision(allowed=True)
        if self.ledger.is_kill_switch_active():
            reason = self.ledger.get_meta("kill_switch_reason") or "kill switch active"
            return GuardDecision(allowed=False, reasons=[f"Kill switch active: {reason}"])
        return GuardDecision(allowed=True)

    def on_ticket_settled(self, ticket_id: str, result: str) -> tuple[int, bool]:
        """
        Settle a ticket and update streak / daily loss.

        ``mode=test_single`` tickets settle for P&L/history but do **not**
        feed the 5R streak or daily loss cap used by auto-place.
        ``delta`` skips 5R streak updates entirely and applies Model A recovery
        state transitions when the ticket is delta-owned.
        """
        mode = self.ledger.get_ticket_mode(ticket_id) or ""
        settled = self.ledger.settle_ticket(ticket_id, result)
        # Always attempt idempotent delta recovery for owned tickets so a
        # mid-cycle profile switch cannot strand Model A state.
        DeltaRecoveryStore(self.ledger).apply_settlement(
            ticket_id=ticket_id,
            result=result,
            stake_ngn=float(settled.stake_ngn or 0.0),
            require_owned=True,
        )
        if mode == "test_single":
            return self.ledger.get_consecutive_losses(), False
        if result == "loss":
            self.ledger.add_daily_loss(settled.stake_ngn)
        if self.is_delta_profile():
            # Delta never trips or advances the 5R kill-switch streak.
            return self.ledger.get_consecutive_losses(), False
        streak, tripped = self.ledger.apply_settlement_to_streak(
            result, self.settings.max_consecutive_losses
        )
        return streak, tripped

    def reset_kill_switch(self) -> None:
        self.ledger.reset_kill_switch()

    # --- stake ---

    def size_stake(
        self,
        balance_ngn: float,
        share: float = 1.0,
        *,
        total_odds: Optional[float] = None,
    ) -> StakePlan:
        """
        Size stake for a ticket.

        Owner account (customer_id == "owner") always uses the legacy rule:
        stake_pct of current live available NGN balance, split by share,
        capped by MAX_STAKE_NGN, then rounded DOWN to the nearest ₦100; never
        bumps a sub-₦100 result up to the minimum.

        Non-owner Wagerly customers use their configured customer stake
        settings (percentage or fixed mode, rounding rule, min/max stake,
        optional floor-up to min_stake_ngn, and min_balance_ngn).

        When ``strategy_profile == "delta"``, uses Model A full-loss recovery
        sizing from durable ledger state and ``total_odds`` (required for a
        non-zero stake). Round UP to the nearest ₦100.
        """
        if balance_ngn < 0:
            balance_ngn = 0.0
        share = max(0.0, min(1.0, share))

        if self.is_delta_profile():
            store = DeltaRecoveryStore(self.ledger)
            state = store.get_state()
            # Prefer persisted base; seed from settings when still at default meta.
            settings_base = float(
                getattr(self.settings, "delta_base_target_ngn", DEFAULT_DELTA_BASE_TARGET_NGN)
                or DEFAULT_DELTA_BASE_TARGET_NGN
            )
            if abs(state.base_target_ngn - DEFAULT_DELTA_BASE_TARGET_NGN) < 1e-9 and (
                abs(settings_base - DEFAULT_DELTA_BASE_TARGET_NGN) > 1e-9
            ):
                state = store.set_base_target(settings_base)
            odds = float(total_odds or 0.0)
            raw = 0.0
            stake = 0.0
            if odds > 1.0:
                stake = compute_delta_stake_ngn(
                    step=state.step,
                    cycle_lost_ngn=state.cycle_lost_ngn,
                    base_target_ngn=state.base_target_ngn,
                    odds=odds,
                )
                raw = (state.cycle_lost_ngn + state.step * state.base_target_ngn) / (
                    odds - 1.0
                )
            max_stake = float(getattr(self.settings, "max_stake_ngn", 50_000.0) or 0.0)
            capped = False
            if max_stake > 0 and stake > max_stake:
                stake = max_stake
                capped = True
            floored = stake < float(getattr(self.settings, "min_stake_ngn", 100.0) or 100.0)
            insufficient = balance_ngn <= 0 or stake <= 0 or balance_ngn < stake
            return StakePlan(
                balance_ngn=balance_ngn,
                raw_stake_ngn=round(float(raw), 2),
                stake_ngn=float(stake),
                capped=capped,
                floored=floored or insufficient,
                share=share,
            )

        if self._is_owner_account():
            raw = balance_ngn * self.settings.stake_pct * share
            raw_q = round(raw, 2)
            capped = False
            stake = raw_q
            if stake > self.settings.max_stake_ngn:
                stake = float(self.settings.max_stake_ngn)
                capped = True
            stake = floor_percent_stake_to_100(stake)
            floored = stake < float(self.settings.min_stake_ngn)
            return StakePlan(
                balance_ngn=balance_ngn,
                raw_stake_ngn=raw_q,
                stake_ngn=float(stake),
                capped=capped,
                floored=floored,
                share=share,
            )

        stake_mode = str(getattr(self.settings, "stake_mode", "percentage") or "percentage")
        fixed_stake = float(getattr(self.settings, "fixed_stake_ngn", 0.0) or 0.0)
        min_stake = float(getattr(self.settings, "min_stake_ngn", 100.0) or 0.0)
        max_stake = float(getattr(self.settings, "max_stake_ngn", 50_000.0) or 0.0)
        rounding_rule = str(getattr(self.settings, "rounding_rule", "round_down_100") or "round_down_100")
        min_balance = float(getattr(self.settings, "min_balance_ngn", 0.0) or 0.0)
        floor_to_min = bool(getattr(self.settings, "floor_to_min_stake", False))

        capped = False
        if stake_mode == "fixed":
            raw = fixed_stake * share
            raw_q = round(raw, 2)
            stake = apply_stake_rounding(raw_q, rounding_rule)
            if min_stake > 0 and stake < min_stake:
                stake = min_stake
            if max_stake > 0 and stake > max_stake:
                stake = max_stake
                capped = True
        else:
            raw = balance_ngn * self.settings.stake_pct * share
            raw_q = round(raw, 2)
            stake = apply_stake_rounding(raw_q, rounding_rule)
            if floor_to_min and min_stake > 0 and stake < min_stake:
                stake = min_stake
            if max_stake > 0 and stake > max_stake:
                stake = max_stake
                capped = True

        below_min = min_stake > 0 and stake < min_stake
        insufficient_bal = balance_ngn <= 0 or stake <= 0 or balance_ngn < stake
        below_min_bal = min_balance > 0 and balance_ngn < min_balance
        floored = below_min or insufficient_bal or below_min_bal
        return StakePlan(
            balance_ngn=balance_ngn,
            raw_stake_ngn=raw_q,
            stake_ngn=float(stake),
            capped=capped,
            floored=floored,
            share=share,
        )

    def stake_affordable(self, plan: StakePlan) -> bool:
        if self._is_owner_account():
            return plan.stake_ngn <= plan.balance_ngn and plan.balance_ngn > 0
        min_balance = float(getattr(self.settings, "min_balance_ngn", 0.0) or 0.0)
        if min_balance > 0 and plan.balance_ngn < min_balance:
            return False
        return plan.stake_ngn > 0 and plan.stake_ngn <= plan.balance_ngn and plan.balance_ngn > 0

    def below_min_stake_reason(self, plan: StakePlan) -> Optional[str]:
        """Human reason when stake cannot be placed due to min-stake or balance safety."""
        min_stake = float(self.settings.min_stake_ngn)
        if self.is_delta_profile():
            if plan.stake_ngn <= 0:
                return "Delta Model A stake is ₦0 (odds must be > 1.00)"
            if plan.balance_ngn <= 0 or plan.balance_ngn < plan.stake_ngn:
                return (
                    f"Insufficient balance ₦{plan.balance_ngn:,.2f} for delta stake "
                    f"₦{plan.stake_ngn:.0f} (Model A; no partial stake)"
                )
            if min_stake > 0 and plan.stake_ngn < min_stake:
                return (
                    f"Delta stake ₦{plan.stake_ngn:.0f} below minimum ₦{min_stake:.0f}"
                )
            return None
        if self._is_owner_account():
            if plan.stake_ngn >= min_stake:
                return None
            return (
                f"Stake ₦{plan.stake_ngn:.0f} below minimum ₦{min_stake:.0f} "
                f"after rounding ₦{plan.raw_stake_ngn:.2f} down to nearest ₦100 "
                f"(balance ₦{plan.balance_ngn:,.2f} × stake_pct × share={plan.share:g})"
            )

        min_balance = float(getattr(self.settings, "min_balance_ngn", 0.0) or 0.0)
        rounding_rule = str(getattr(self.settings, "rounding_rule", "round_down_100") or "round_down_100")
        if min_balance > 0 and plan.balance_ngn < min_balance:
            return (
                f"Balance ₦{plan.balance_ngn:,.2f} below minimum balance requirement "
                f"₦{min_balance:,.2f}"
            )
        if min_stake > 0 and plan.stake_ngn < min_stake:
            return (
                f"Stake ₦{plan.stake_ngn:.0f} below minimum ₦{min_stake:.0f} "
                f"after rounding ₦{plan.raw_stake_ngn:.2f} ({rounding_rule}) "
                f"(balance ₦{plan.balance_ngn:,.2f} × stake_pct × share={plan.share:g})"
            )
        if plan.stake_ngn <= 0 or plan.balance_ngn <= 0 or plan.balance_ngn < plan.stake_ngn:
            return (
                f"Insufficient balance ₦{plan.balance_ngn:,.2f} for stake "
                f"₦{plan.stake_ngn:.0f}"
            )
        return None

    # --- daily caps ---

    def check_daily_caps(
        self, *, balance_ngn: Optional[float] = None
    ) -> GuardDecision:
        """
        Bot-side daily placement gates.

        ``max_daily_bets`` of 0/None means unlimited. Profit targets are
        optional (0 = off). SportyBet's own account limit is handled
        separately via placement rejection detection.
        """
        from tt_elite_bot.notifier import site_session_date

        day = site_session_date(self.settings)
        stats = self.ledger.get_daily_stats(day=day)
        reasons: list[str] = []

        if self.ledger.is_sportybet_daily_limit_hit(day=day):
            reasons.append(
                "sportybet_daily_limit: SportyBet rejected a placement for a "
                "daily/account bet limit earlier today — not placing more bets"
            )

        max_bets = int(getattr(self.settings, "max_daily_bets", 0) or 0)
        if max_bets > 0 and int(stats["bets_count"]) >= max_bets:
            reasons.append(
                f"MAX_DAILY_BETS reached ({stats['bets_count']}/{max_bets})"
            )

        max_loss = float(getattr(self.settings, "max_daily_loss_ngn", 0) or 0)
        if max_loss > 0 and float(stats["loss_ngn"]) >= max_loss:
            reasons.append(
                f"MAX_DAILY_LOSS_NGN reached "
                f"({stats['loss_ngn']:.0f}/{max_loss:.0f})"
            )

        profit_reasons = self.check_profit_target(
            balance_ngn=balance_ngn, day=day
        ).reasons
        reasons.extend(profit_reasons)
        return GuardDecision(allowed=not reasons, reasons=reasons)

    def check_profit_target(
        self,
        *,
        balance_ngn: Optional[float] = None,
        day: Optional[str] = None,
    ) -> GuardDecision:
        """
        Stop new placements once day profit hits a configured target.

        Start-of-day balance = first successful balance read after local
        midnight America/Toronto (see Ledger.note_balance_observation).
        Profit = current_balance - start_of_day_balance. When both pct and
        NGN targets are set, stop at the first (minimum) reached.
        """
        from tt_elite_bot.notifier import site_session_date

        day = day or site_session_date(self.settings)
        pct = float(getattr(self.settings, "daily_profit_target_pct", 0) or 0)
        ngn = float(getattr(self.settings, "daily_profit_target_ngn", 0) or 0)
        if pct <= 0 and ngn <= 0:
            return GuardDecision(allowed=True)

        sod = self.ledger.get_start_of_day_balance(day=day)
        if sod is None or balance_ngn is None:
            # No SoD baseline yet — do not block; wait for first balance read.
            return GuardDecision(allowed=True)

        profit = float(balance_ngn) - float(sod)
        targets: list[tuple[str, float]] = []
        if pct > 0:
            targets.append((f"{pct * 100:.2f}% of SoD", float(sod) * pct))
        if ngn > 0:
            targets.append((f"₦{ngn:,.0f}", ngn))
        if not targets:
            return GuardDecision(allowed=True)

        # First configured target reached (min of enabled floors).
        label, threshold = min(targets, key=lambda t: t[1])
        if profit + 1e-9 >= threshold:
            return GuardDecision(
                allowed=False,
                reasons=[
                    f"DAILY_PROFIT_TARGET reached "
                    f"(profit ₦{profit:,.2f} ≥ {label} / ₦{threshold:,.2f}; "
                    f"SoD ₦{sod:,.2f})"
                ],
            )
        return GuardDecision(allowed=True)

    # --- duplicate lock ---

    def _ticket_lock_keys(
        self, ticket: AccaTicket
    ) -> tuple[list[str], list[str], Optional[str]]:
        """
        Exact-duplicate locks keyed by bet type.

        A placed single must not block that fixture inside an acca (and vice
        versa). Only the identical single or identical acca leg-set collides.
        """
        bet_type = getattr(ticket, "bet_type", None) or (
            "single" if len(ticket.legs) == 1 else "acca"
        )
        match_ids = ticket.match_ids
        pairs = [
            (leg.match.player_a, leg.match.player_b) for leg in ticket.legs
        ]
        start_times = [leg.match.start_time or "" for leg in ticket.legs]
        start_key = "|".join(start_times) if any(start_times) else None
        keys = [
            self.ledger.make_lock_key(
                match_ids, start_key, bet_type=bet_type
            ),
            self.ledger.make_lock_key(pairs, start_key, bet_type=bet_type),
        ]
        return keys, match_ids, start_key

    def check_and_lock_ticket(
        self,
        ticket: AccaTicket,
        *,
        ticket_id: Optional[str] = None,
    ) -> GuardDecision:
        keys, match_ids, start_key = self._ticket_lock_keys(ticket)
        for key in keys:
            if self.ledger.has_duplicate_lock(key):
                return GuardDecision(
                    allowed=False,
                    reasons=[f"Duplicate-bet lock hit: {key}"],
                )

        # Acquire both keys
        for key in keys:
            ok = self.ledger.acquire_duplicate_lock(
                key,
                match_ids=match_ids,
                start_time=start_key,
                ticket_id=ticket_id,
            )
            if not ok:
                return GuardDecision(
                    allowed=False,
                    reasons=[f"Duplicate-bet lock race: {key}"],
                )
        return GuardDecision(allowed=True)

    def release_ticket_lock(self, ticket_id: Optional[str]) -> int:
        """
        Release every duplicate_locks row for ``ticket_id``.

        Call on every non-placed outcome (abort, drift, confirm failure,
        exception). Keep locks only when the bet is confirmed placed.
        Safe no-op when ``ticket_id`` is empty or no rows exist.
        """
        if not ticket_id:
            return 0
        return self.ledger.release_duplicate_lock(ticket_id)

    # --- pre-confirm odds-drift abort ---

    def check_odds_drift(
        self,
        expected_legs: Sequence[CleanLeg],
        *,
        slip_legs: Sequence[dict],
        slip_total_odds: float,
        slip_stake: float,
        planned_stake: float,
        min_total_odds: Optional[float] = None,
    ) -> DriftCheckResult:
        """
        Abort without placing if:
        - any leg live odds leave the allowed band (1.45–1.99 by default)
          or hit a configured mid-band exclusion / banned short / ≥2.00
        - any leg drifted ≥ max_negative_drift vs the scanned qualified price
        - any leg odds <= banned_short_odds (1.35)
        - total odds < min_total_odds (default min_acca_odds, usually 2.00)
        - stake mismatches planned stake
        - unexpected legs present / missing expected legs

        Pass ``min_total_odds`` (e.g. 1.0) for single-leg test placements that
        cannot clear the multi-leg acca floor.
        """
        reasons: list[str] = []
        banned = self.settings.banned_short_odds
        min_total = (
            float(min_total_odds)
            if min_total_odds is not None
            else float(self.settings.min_acca_odds)
        )

        expected_ids = {leg.match_id for leg in expected_legs}
        slip_ids = {str(leg.get("match_id", "")) for leg in slip_legs}

        if expected_ids != slip_ids:
            reasons.append(
                f"Unexpected/missing legs: expected={sorted(expected_ids)} "
                f"slip={sorted(slip_ids)}"
            )

        expected_by_id = {leg.match_id: leg for leg in expected_legs}
        expected_by_sel = {
            (leg.selection or "").strip().lower(): leg for leg in expected_legs
        }

        for slip in slip_legs:
            odds = float(slip.get("odds", 0))
            selection = str(slip.get("selection", ""))
            match_id = str(slip.get("match_id", ""))
            expected = expected_by_id.get(match_id) or expected_by_sel.get(
                selection.strip().lower()
            )
            scanned = expected.odds if expected is not None else None
            band_reason = live_odds_rejection_reason(
                odds, self.settings, scanned_odds=scanned
            )
            if band_reason:
                reasons.append(
                    f"Live odds re-validation failed for "
                    f"{selection or (expected.selection if expected else '?')}: "
                    f"{band_reason}"
                )
                continue
            if odds <= banned:
                reasons.append(
                    f"Leg drifted to short price <= {banned}: "
                    f"{selection} @{odds}"
                )

        if slip_total_odds < min_total:
            reasons.append(
                f"Total odds drifted below {min_total}: {slip_total_odds}"
            )

        # Allow tiny float tolerance on stake
        if abs(slip_stake - planned_stake) > 0.51:
            reasons.append(
                f"Stake mismatch: slip={slip_stake} planned={planned_stake}"
            )

        return DriftCheckResult(ok=not reasons, reasons=reasons)

    # --- combined pre-placement gate ---

    def preflight(
        self,
        *,
        balance_ngn: float,
        ticket: AccaTicket,
        confirm_live: bool,
        ticket_id: Optional[str] = None,
        require_live: bool = False,
        acquire_lock: bool = True,
    ) -> GuardDecision:
        """
        Combined pre-placement gate.

        When ``acquire_lock`` is False, duplicate-lock checks still run (deny if
        already locked) but locks are not acquired — acquire just before the
        Place Bet click via ``check_and_lock_ticket``.
        """
        reasons: list[str] = []

        ks = self.check_kill_switch()
        if not ks.allowed:
            return ks

        daily = self.check_daily_caps(balance_ngn=balance_ngn)
        if not daily.allowed:
            return daily

        if require_live:
            live = self.assert_live_allowed(confirm_live)
            if not live.allowed:
                return live

        stake = self.size_stake(
            balance_ngn,
            share=ticket.stake_share,
            total_odds=float(getattr(ticket, "total_odds", 0.0) or 0.0),
        )
        below = self.below_min_stake_reason(stake)
        if below:
            return GuardDecision(allowed=False, reasons=[below], stake=stake)
        if not self.stake_affordable(stake):
            return GuardDecision(
                allowed=False,
                reasons=[
                    f"Stake {stake.stake_ngn} NGN not affordable on balance "
                    f"{balance_ngn} NGN"
                ],
                stake=stake,
            )

        if acquire_lock:
            lock = self.check_and_lock_ticket(ticket, ticket_id=ticket_id)
            if not lock.allowed:
                return GuardDecision(
                    allowed=False, reasons=lock.reasons, stake=stake
                )
        else:
            # Soft check: deny if already locked, but do not acquire yet.
            keys, _match_ids, _start_key = self._ticket_lock_keys(ticket)
            for key in keys:
                if self.ledger.has_duplicate_lock(key):
                    return GuardDecision(
                        allowed=False,
                        reasons=[f"Duplicate-bet lock hit: {key}"],
                        stake=stake,
                    )

        return GuardDecision(allowed=True, reasons=reasons, stake=stake)
