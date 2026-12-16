"""Orchestrates scrape → strategy → guardrails → book/place → notify."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from tt_elite_bot.balance_guard import (
    CUSTOMER_BALANCE_BLOCK_REASON,
    classify_snapshot_issue,
    evaluate_balance_for_placement,
    freshness_from_observed_at,
)
from tt_elite_bot.config import Settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_lifecycle import CustomerLifecycleStore
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.h2h import H2HClient
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.notifier import TelegramNotifier
from tt_elite_bot.sportybet_driver import (
    SessionWallError,
    SportyBetDriver,
    _sanitize_booking_code,
)
from tt_elite_bot.strategy import AccaTicket, StrategyResult, evaluate_window

logger = logging.getLogger(__name__)


@dataclass
class RunReport:
    status: str
    strategy: Optional[StrategyResult] = None
    messages: list[str] | None = None
    booking_codes: list[str] | None = None


class Runner:
    def __init__(
        self,
        settings: Settings,
        *,
        confirm_live: bool = False,
        headed: Optional[bool] = None,
    ) -> None:
        self.settings = settings
        self.confirm_live = confirm_live
        self.headed = settings.headed if headed is None else headed
        self.ledger = Ledger(settings.sqlite_path)
        self.guardrails = Guardrails(settings, self.ledger)
        self.notifier = TelegramNotifier(settings)
        self._lifecycle = CustomerLifecycleStore(settings.sqlite_path)

    def close(self) -> None:
        self.notifier.close()

    def _customer_id(self) -> str:
        return (
            str(getattr(self.settings, "customer_id", "") or "").strip()
            or OWNER_CUSTOMER_ID
        )

    def assert_placement_lifecycle_allowed(self) -> Optional[str]:
        """Return a block reason if lifecycle forbids placement, else None."""
        ok, reason = self._lifecycle.placement_allowed(self._customer_id())
        return None if ok else reason

    def run_once(self) -> RunReport:
        messages: list[str] = []
        booking_codes: list[str] = []

        dry_run = self.guardrails.execution_is_dry_run(self.confirm_live)
        mode_label = "dry_run" if dry_run else "live"

        # 5R halt only blocks automated live runs; dry-run still recommends.
        ks = self.guardrails.check_kill_switch()
        if not ks.allowed:
            msg = ks.reasons[0]
            logger.error(msg)
            self.notifier.alert_error("Kill switch", msg)
            return RunReport(status="HALT", messages=[msg])

        daily = self.guardrails.check_daily_caps()
        if not daily.allowed:
            msg = "; ".join(daily.reasons)
            logger.error(msg)
            return RunReport(status="HALT", messages=[msg])

        # Lifecycle gate for live placement (same as dashboard paths).
        if not dry_run:
            life_block = self.assert_placement_lifecycle_allowed()
            if life_block:
                logger.error(life_block)
                return RunReport(status="HALT", messages=[life_block])

        h2h = H2HClient(
            primary_base=self.settings.h2h_primary_base,
            secondary_base=self.settings.h2h_secondary_base,
            tertiary_base=self.settings.h2h_tertiary_base,
            pongdata_base=self.settings.h2h_pongdata_base,
            lookback=self.settings.h2h_lookback,
            recent_window=self.settings.h2h_recent_window,
            slug_cache_path=self.settings.sqlite_path.parent
            / "pongdata_player_slugs.json",
        )

        try:
            with SportyBetDriver(
                self.settings, headed=self.headed
            ) as driver:
                # Wire Playwright fetchers for ogtt backup (pongdata is plain HTTP).
                h2h.set_browser_fetch(driver.fetch_url_text)
                h2h.set_rendered_fetch(driver.fetch_rendered_page)
                logger.info(
                    "H2H fetchers wired (browser=%s rendered=%s pongdata=%s)",
                    h2h.browser_fetch is not None,
                    h2h.rendered_fetch is not None,
                    h2h.pongdata_base,
                )

                try:
                    balance = driver.read_balance_and_bets()
                except SessionWallError as exc:
                    self.notifier.alert_session_wall(exc.kind, str(exc))
                    return RunReport(status="ABORT_SESSION", messages=[str(exc)])

                try:
                    candidates = driver.scrape_upcoming_matches()
                except SessionWallError as exc:
                    self.notifier.alert_session_wall(exc.kind, str(exc))
                    return RunReport(status="ABORT_SESSION", messages=[str(exc)])

                result = evaluate_window(
                    candidates,
                    self.settings,
                    ledger=self.ledger,
                    h2h_client=h2h,
                )
                messages.append(result.reason)
                self._record_scan_audit(result)

                if result.status == "PASS":
                    self.notifier.maybe_alert_pass(result)
                    self._maybe_alert_clean_legs(result, booking_codes=[])
                    return RunReport(
                        status="PASS", strategy=result, messages=messages
                    )

                for ticket in result.tickets:
                    place_balance = float(balance.available_ngn or 0.0)
                    if not dry_run:
                        # Re-check lifecycle alongside the fail-closed balance
                        # guard so a mid-run admin pause still blocks place.
                        life_block = self.assert_placement_lifecycle_allowed()
                        if life_block:
                            messages.append(life_block)
                            logger.warning(life_block)
                            break
                        # Fail-closed: never size live stakes from a masked /
                        # stale / unverified balance (display last-known only).
                        observed = self.ledger.get_meta("balance_observed_at")
                        freshness, _ = freshness_from_observed_at(
                            observed,
                            fresh_minutes=float(
                                getattr(
                                    self.settings, "balance_fresh_minutes", 30.0
                                )
                                or 30.0
                            ),
                            stale_minutes=float(
                                getattr(
                                    self.settings, "balance_stale_minutes", 60.0
                                )
                                or 60.0
                            ),
                        )
                        last_known = self.ledger.get_meta("balance_ngn_last")
                        display = None
                        try:
                            display = (
                                float(last_known) if last_known else None
                            )
                        except (TypeError, ValueError):
                            display = None
                        issue = classify_snapshot_issue(balance)
                        if issue is None and bool(
                            getattr(balance, "readable", True)
                        ):
                            # Persist successful observation like the dashboard.
                            from datetime import datetime, timezone

                            now = datetime.now(timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            )
                            self.ledger.set_meta("balance_observed_at", now)
                            self.ledger.set_meta(
                                "balance_ngn_last",
                                f"{float(balance.available_ngn):.4f}",
                            )
                            freshness = "fresh"
                            display = float(balance.available_ngn)
                        gate = evaluate_balance_for_placement(
                            freshness=freshness,
                            display_balance_ngn=display,
                            snapshot=balance,
                            snapshot_issue=issue,
                        )
                        if gate.needs_refresh:
                            try:
                                balance = driver.read_balance_and_bets()
                            except SessionWallError as exc:
                                self.notifier.alert_session_wall(
                                    exc.kind, str(exc)
                                )
                                return RunReport(
                                    status="ABORT_SESSION",
                                    strategy=result,
                                    messages=messages + [str(exc)],
                                    booking_codes=booking_codes,
                                )
                            issue = classify_snapshot_issue(balance)
                            if issue is None and bool(
                                getattr(balance, "readable", True)
                            ):
                                from datetime import datetime, timezone

                                now = datetime.now(timezone.utc).strftime(
                                    "%Y-%m-%dT%H:%M:%SZ"
                                )
                                self.ledger.set_meta(
                                    "balance_observed_at", now
                                )
                                self.ledger.set_meta(
                                    "balance_ngn_last",
                                    f"{float(balance.available_ngn):.4f}",
                                )
                                freshness = "fresh"
                                display = float(balance.available_ngn)
                                gate = evaluate_balance_for_placement(
                                    freshness=freshness,
                                    display_balance_ngn=display,
                                    snapshot=balance,
                                    snapshot_issue=None,
                                )
                            else:
                                gate = evaluate_balance_for_placement(
                                    freshness=freshness,
                                    display_balance_ngn=display,
                                    snapshot=balance,
                                    snapshot_issue=issue,
                                )
                        if (
                            not gate.allowed
                            or gate.verified_balance_ngn is None
                        ):
                            msg = (
                                f"{CUSTOMER_BALANCE_BLOCK_REASON} "
                                f"[{gate.code}] {gate.admin_reason}"
                            )
                            messages.append(msg)
                            logger.warning(msg)
                            # Do not blind-retry placement; continue scan path.
                            break
                        place_balance = float(gate.verified_balance_ngn)
                    report = self._handle_ticket(
                        driver=driver,
                        ticket=ticket,
                        balance_ngn=place_balance,
                        dry_run=dry_run,
                        mode_label=mode_label,
                    )
                    messages.extend(report.messages or [])
                    booking_codes.extend(report.booking_codes or [])
                    # Refresh balance for next independent ticket share
                    try:
                        balance = driver.read_balance_and_bets()
                    except SessionWallError as exc:
                        self.notifier.alert_session_wall(exc.kind, str(exc))
                        self._maybe_alert_clean_legs(
                            result, booking_codes=booking_codes
                        )
                        return RunReport(
                            status="ABORT_SESSION",
                            strategy=result,
                            messages=messages + [str(exc)],
                            booking_codes=booking_codes,
                        )

                self._maybe_alert_clean_legs(result, booking_codes=booking_codes)
                return RunReport(
                    status="QUALIFY",
                    strategy=result,
                    messages=messages,
                    booking_codes=booking_codes,
                )
        finally:
            h2h.close()

    def _maybe_alert_clean_legs(
        self,
        result: StrategyResult,
        *,
        booking_codes: Optional[list[str]] = None,
    ) -> None:
        """Best-effort clean-leg Telegram alert; never raises into the scan."""
        try:
            self.notifier.alert_clean_legs(
                result,
                self.ledger,
                status=result.status,
                reason=result.reason,
                booking_codes=booking_codes or [],
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Clean-leg alert hook failed: %s", exc, exc_info=True)

    def _record_scan_audit(self, result: StrategyResult) -> None:
        """Persist PASS/QUALIFY window summary for later odds-band audits."""
        from tt_elite_bot.strategy import serialize_evaluated_legs

        clean_legs = [
            {
                "match": f"{leg.match.player_a} vs {leg.match.player_b}",
                "selection": leg.selection,
                "odds": round(float(leg.odds), 2),
                "reason": leg.reason,
                "h2h_win_rate": leg.h2h_win_rate,
                "h2h_meetings": leg.h2h_meetings,
                "h2h_strong": leg.h2h_strong,
                "same_day_wins": leg.same_day_wins,
                "same_day_losses": leg.same_day_losses,
                "same_day_net": leg.same_day_net,
                "opp_same_day_wins": leg.opp_same_day_wins,
                "opp_same_day_losses": leg.opp_same_day_losses,
                "opp_same_day_net": leg.opp_same_day_net,
                "fade_cold_opp": bool(leg.fade_cold_opp),
                "form_note": leg.form_note,
            }
            for leg in result.clean_legs
        ]
        from tt_elite_bot.strategy import serialize_rejected_dict

        rejected = [
            serialize_rejected_dict(item, odds_as_string=False)
            for item in result.rejected
        ]
        watch = [
            {
                "match_id": w.match.match_id,
                "match": f"{w.match.player_a} vs {w.match.player_b}",
                "selection": w.match.selection,
                "odds": round(float(w.match.odds), 2),
                "start_time": w.match.start_time,
                "reason": w.reason,
                "h2h_win_rate": w.h2h_win_rate,
                "h2h_meetings": w.h2h_meetings,
            }
            for w in result.watch_list
        ]
        tickets = [
            {
                "label": t.label,
                "total_odds": round(float(t.total_odds), 2),
                "legs": [
                    {
                        "selection": leg.selection,
                        "odds": round(float(leg.odds), 2),
                    }
                    for leg in t.legs
                ],
            }
            for t in result.tickets
        ]
        try:
            self.ledger.record_scan(
                status=result.status,
                reason=result.reason,
                booking_codes=[],
                tickets=tickets,
                watch=watch,
                clean_legs=clean_legs,
                rejected=rejected,
                evaluated_legs=serialize_evaluated_legs(result),
                source="cli",
            )
            reopened = self.ledger.reopen_prematurely_settled_tickets(
                settings=self.settings
            )
            for item in reopened:
                logger.warning(
                    "Reopened premature settlement: %s was %s at %s before kickoff %s",
                    item.get("booking_code") or item.get("ticket_id"),
                    item.get("result"),
                    item.get("settled_at"),
                    item.get("earliest_kickoff"),
                )
            try:
                self.ledger.reset_pre_kickoff_scan_leg_outcomes(
                    settings=self.settings
                )
            except Exception:
                pass
            # CLI path: PongData fallback (SportyBet History needs a live browser).
            self.ledger.settle_outcomes_from_scorelines(settings=self.settings)
        except Exception as exc:
            logger.warning("scan audit persistence failed: %s", exc)

    def _handle_ticket(
        self,
        *,
        driver: SportyBetDriver,
        ticket: AccaTicket,
        balance_ngn: float,
        dry_run: bool,
        mode_label: str,
    ) -> RunReport:
        ticket_id = str(uuid.uuid4())
        messages: list[str] = []
        codes: list[str] = []

        decision = self.guardrails.preflight(
            balance_ngn=balance_ngn,
            ticket=ticket,
            confirm_live=self.confirm_live,
            ticket_id=ticket_id,
            require_live=not dry_run,
            acquire_lock=False,
        )
        if not decision.allowed or decision.stake is None:
            msg = "; ".join(decision.reasons) or "preflight denied"
            messages.append(msg)
            logger.warning("Ticket skipped: %s", msg)
            return RunReport(status="SKIP", messages=messages)

        stake = decision.stake.stake_ngn
        lock_acquired = False
        placed_ok = False

        def _legs_payload(book_legs: list) -> list[dict]:
            payload: list[dict] = []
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
                        "odds": scan_odds,
                        "scan_odds": scan_odds,
                        "booking_odds": booking_odds,
                        "odds_drift": round(booking_odds - scan_odds, 4),
                        "start_time": leg.match.start_time,
                        "same_day_wins": leg.same_day_wins,
                        "same_day_losses": leg.same_day_losses,
                        "same_day_net": leg.same_day_net,
                        "opp_same_day_wins": leg.opp_same_day_wins,
                        "opp_same_day_losses": leg.opp_same_day_losses,
                        "opp_same_day_net": leg.opp_same_day_net,
                        "fade_cold_opp": bool(leg.fade_cold_opp),
                        "tournament_id": getattr(leg.match, "tournament_id", "")
                        or "",
                        "tournament_name": getattr(leg.match, "tournament_name", "")
                        or "",
                    }
                )
            return payload

        try:
            if dry_run:
                # Dry-Run only: Book Bet → capture code — never Place Bet.
                book = driver.generate_booking_code(ticket.legs, stake)
                code = (
                    _sanitize_booking_code(book.booking_code) or book.booking_code
                )
                if code:
                    codes.append(code)
                booking_odds = float(book.total_odds or ticket.total_odds)
                bet_type = getattr(ticket, "bet_type", None) or (
                    "single" if len(ticket.legs) == 1 else "acca"
                )
                self.ledger.record_open_ticket(
                    ticket_id,
                    booking_code=code,
                    total_odds=ticket.total_odds,
                    stake_ngn=stake,
                    legs=_legs_payload(list(book.legs or [])),
                    scan_odds=ticket.total_odds,
                    booking_odds=booking_odds,
                    mode="dry_run",
                    bet_type=bet_type,
                )
                self.ledger.increment_daily_bet(stake)
                self.notifier.alert_booking(
                    booking_code=code or "unknown",
                    stake_ngn=stake,
                    ticket=ticket,
                    mode=mode_label,
                    dry_run=True,
                    played_legs=list(book.legs or []),
                    played_total_odds=booking_odds,
                )
                messages.append(
                    f"Booked {code} stake=₦{stake:.2f} odds={ticket.total_odds:.2f}"
                )
            else:
                # LIVE: no Book Bet — Place → Confirm → success-modal code.
                lock = self.guardrails.check_and_lock_ticket(
                    ticket, ticket_id=ticket_id
                )
                if not lock.allowed:
                    msg = "; ".join(lock.reasons) or "duplicate lock denied"
                    messages.append(msg)
                    try:
                        driver.clear_betslip(require_empty=False)
                    except Exception:
                        pass
                    self.notifier.alert_error("Duplicate lock", msg)
                    return RunReport(
                        status="SKIP", messages=messages, booking_codes=codes
                    )
                lock_acquired = True

                def _drift(expected_legs, **kwargs):
                    return self.guardrails.check_odds_drift(expected_legs, **kwargs)

                place = driver.place_bet(
                    ticket.legs,
                    stake,
                    drift_checker=_drift,
                    expected_total_odds=ticket.total_odds,
                )
                if place.aborted or not place.placed:
                    msg = f"Live place aborted: {place.reason} {place.drift_reasons}"
                    messages.append(msg)
                    try:
                        driver.clear_betslip(require_empty=False)
                    except Exception:
                        pass
                    self.notifier.alert_error("Odds-drift abort", msg)
                    return RunReport(
                        status="ABORT_DRIFT", messages=messages, booking_codes=codes
                    )

                code = _sanitize_booking_code(
                    getattr(place, "booking_code", None)
                )
                from tt_elite_bot.bet_history import ticket_display_label
                from tt_elite_bot.booking_code_capture import (
                    booking_code_missing_log_line,
                )

                if code:
                    codes.append(code)
                slip_legs = list(getattr(place, "slip_legs", None) or [])
                try:
                    booking_odds = float(
                        getattr(place, "slip_total_odds", None) or ticket.total_odds
                    )
                except (TypeError, ValueError):
                    booking_odds = float(ticket.total_odds)
                bet_type = getattr(ticket, "bet_type", None) or (
                    "single" if len(ticket.legs) == 1 else "acca"
                )
                sb_tid = str(
                    getattr(place, "sportybet_ticket_id", None) or ""
                ).strip() or None
                self.ledger.record_open_ticket(
                    ticket_id,
                    booking_code=code,
                    total_odds=float(booking_odds or ticket.total_odds),
                    stake_ngn=stake,
                    legs=_legs_payload(slip_legs),
                    scan_odds=ticket.total_odds,
                    booking_odds=booking_odds,
                    mode="live",
                    bet_type=bet_type,
                    sportybet_ticket_id=sb_tid,
                )
                placed_ok = True
                self.ledger.increment_daily_bet(stake)
                code_display = ticket_display_label(
                    {"booking_code": code, "ticket_id": ticket_id}
                )
                if code:
                    self.notifier.alert_booking(
                        booking_code=code,
                        stake_ngn=stake,
                        ticket=ticket,
                        mode=mode_label,
                        dry_run=False,
                        played_legs=slip_legs,
                        played_total_odds=booking_odds,
                    )
                    messages.append(
                        f"LIVE placed ticket {ticket_id} code={code_display} "
                        f"stake=₦{stake:.2f}"
                    )
                else:
                    self.notifier.alert_booking_code_missing(
                        sportybet_ticket_id=sb_tid,
                        local_ticket_id=str(ticket_id or ""),
                        bet_type=str(bet_type or ""),
                    )
                    miss = booking_code_missing_log_line(
                        bet_type=str(bet_type or ""),
                        local_ticket_id=str(ticket_id or ""),
                        sportybet_ticket_id=sb_tid,
                    )
                    self.ledger.log_activity(
                        miss, level="warning", category="place"
                    )
                    messages.append(miss)
        except SessionWallError as exc:
            try:
                driver.clear_betslip(require_empty=False)
            except Exception:
                pass
            self.notifier.alert_session_wall(exc.kind, str(exc))
            return RunReport(status="ABORT_SESSION", messages=[str(exc)], booking_codes=codes)
        except Exception as exc:
            logger.exception("Ticket handling failed")
            try:
                driver.clear_betslip(require_empty=False)
            except Exception:
                pass
            self.notifier.alert_error("Ticket error", str(exc))
            return RunReport(status="ERROR", messages=[str(exc)], booking_codes=codes)
        finally:
            # Keep locks only when the bet was confirmed placed.
            if lock_acquired and not placed_ok:
                try:
                    self.guardrails.release_ticket_lock(ticket_id)
                except Exception as exc:
                    logger.warning(
                        "Failed to release duplicate lock for %s: %s",
                        ticket_id,
                        exc,
                    )

        return RunReport(status="OK", messages=messages, booking_codes=codes)

    def run_loop(self, interval_minutes: Optional[int] = None) -> None:
        interval = interval_minutes or self.settings.interval_minutes
        logger.info("Starting loop every %s minutes", interval)
        while True:
            try:
                report = self.run_once()
                logger.info("Window result: %s %s", report.status, report.messages)
            except Exception:
                logger.exception("run_once failed")
                self.notifier.alert_error("Runner crash", "See local logs")
            time.sleep(max(60, int(interval * 60)))
