"""Telegram Bot API notifier for qualifying acca alerts."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import AccaTicket, CleanLeg, StrategyResult

logger = logging.getLogger(__name__)


def load_zoneinfo(
    key: str,
    *,
    fallback_hours: int,
    fallback_label: str,
) -> tzinfo:
    """
    Resolve an IANA zone, or a fixed UTC offset when tzdata is missing.

    Windows Python often ships without system zoneinfo; ``tzdata`` (pip) fixes
    that, but a missing package must never crash dashboard import.
    """
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError as exc:
        logger.warning(
            "Timezone %s unavailable (%s); using fixed %s. "
            "Install the tzdata package for full IANA zones.",
            key,
            exc,
            fallback_label,
        )
        return timezone(timedelta(hours=fallback_hours))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "Timezone %s failed (%s); using fixed %s",
            key,
            exc,
            fallback_label,
        )
        return timezone(timedelta(hours=fallback_hours))


# Africa/Lagos is UTC+1 year-round (no DST). Toronto falls back to standard EST.
LAGOS_TZ = load_zoneinfo(
    "Africa/Lagos", fallback_hours=1, fallback_label="UTC+1 (WAT)"
)
TORONTO_TZ = load_zoneinfo(
    "America/Toronto", fallback_hours=-5, fallback_label="UTC-5 (EST)"
)
CLEAN_LEG_ODDS_RESEND_DELTA = 0.05
# Default kickoff buffer for clean-leg Telegram alerts (overridden by settings).
CLEAN_LEG_ALERT_START_BUFFER_MINUTES = 2.0
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def clean_leg_alert_key(leg: CleanLeg) -> str:
    """Stable session key: prefer game_id, else match_id, plus selection."""
    game_id = (leg.match.game_id or "").strip()
    match_id = (leg.match_id or "").strip()
    selection = (leg.selection or "").strip().lower()
    base = f"id:{game_id}" if game_id else (match_id or selection)
    return f"{base}|{selection}"


def _parse_hhmm(value: Optional[str]) -> Optional[tuple[int, int]]:
    text = (value or "").strip()
    if not text:
        return None
    m = _HHMM_RE.match(text[:5] if len(text) >= 5 and text[2] == ":" else text)
    if not m:
        # Also accept bare HH:MM elsewhere in the string.
        m2 = re.search(r"(\d{1,2}):(\d{2})", text)
        if not m2:
            return None
        hour, minute = int(m2.group(1)), int(m2.group(2))
    else:
        hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def kickoff_in_lagos(
    start_time: Optional[str],
    *,
    on_date: Optional[date] = None,
) -> Optional[datetime]:
    """Interpret SportyBet HH:MM as Africa/Lagos on the given (or today) date."""
    parsed = _parse_hhmm(start_time)
    if parsed is None:
        return None
    hour, minute = parsed
    day = on_date or datetime.now(LAGOS_TZ).date()
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=LAGOS_TZ)


def match_has_started(
    start_time: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> bool:
    """True when kickoff is known and ``now`` is at/after kickoff (Lagos)."""
    kickoff = kickoff_in_lagos(start_time)
    if kickoff is None:
        return False
    current = now.astimezone(LAGOS_TZ) if now else datetime.now(LAGOS_TZ)
    return current >= kickoff


def minutes_until_kickoff(
    start_time: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Minutes from ``now`` until Lagos kickoff; None when kickoff unknown."""
    kickoff = kickoff_in_lagos(start_time)
    if kickoff is None:
        return None
    current = now.astimezone(LAGOS_TZ) if now else datetime.now(LAGOS_TZ)
    return (kickoff - current).total_seconds() / 60.0


def match_too_close_to_start(
    start_time: Optional[str],
    *,
    min_minutes: float = 5.0,
    now: Optional[datetime] = None,
) -> bool:
    """
    True when kickoff is known and is within ``min_minutes`` of now (or past).

    Unknown kickoffs are treated as far enough away (do not block).
    """
    if min_minutes is None or float(min_minutes) <= 0:
        return match_has_started(start_time, now=now)
    remaining = minutes_until_kickoff(start_time, now=now)
    if remaining is None:
        return False
    return remaining <= float(min_minutes)


def format_kickoff_line(start_time: Optional[str]) -> str:
    """Phone-friendly kickoff: Lagos plus Toronto when convertible."""
    kickoff = kickoff_in_lagos(start_time)
    if kickoff is None:
        raw = (start_time or "").strip()
        return f"Start: {raw}" if raw else "Start: unknown"
    lagos = kickoff.strftime("%H:%M WAT")
    toronto = kickoff.astimezone(TORONTO_TZ)
    # EST/EDT abbreviation from the zone.
    tor_label = toronto.strftime("%H:%M %Z")
    return f"Start: {lagos} / {tor_label}"


def format_h2h_summary(leg: CleanLeg) -> str:
    meetings = int(leg.h2h_meetings or 0)
    if leg.h2h_win_rate is not None:
        return f"H2H: {leg.h2h_win_rate:.0%} · {meetings} meetings"
    if meetings:
        return f"H2H: {meetings} meetings"
    return "H2H: n/a"


def format_same_day_net(leg: CleanLeg) -> str:
    if leg.same_day_net is None:
        return "Same-day net: n/a"
    wins = leg.same_day_wins
    losses = leg.same_day_losses
    if wins is not None and losses is not None:
        return f"Same-day net: {leg.same_day_net:+d} ({wins}W-{losses}L)"
    return f"Same-day net: {leg.same_day_net:+d}"


def format_clean_leg_block(leg: CleanLeg) -> str:
    lines = [
        f"• {leg.match.player_a} v {leg.match.player_b}",
        f"  {leg.selection} @ {leg.odds:.2f}",
        f"  {format_kickoff_line(leg.match.start_time)}",
        f"  {format_h2h_summary(leg)}",
        f"  {format_same_day_net(leg)}",
    ]
    if leg.fade_cold_opp:
        lines.append("  FADE COLD OPP")
    return "\n".join(lines)


def format_scan_ticket_note(
    *,
    status: str,
    reason: str = "",
    booking_codes: Optional[Sequence[str]] = None,
    tickets: Optional[int] = None,
) -> str:
    """One-line note: ticket formed/placed this scan, or PASS and why."""
    codes = [c for c in (booking_codes or []) if c]
    status_u = (status or "").strip().upper() or "PASS"
    why = (reason or "").strip()
    if codes:
        joined = ", ".join(codes)
        return f"Ticket this scan: booked/placed — {joined}"
    if status_u == "QUALIFY" and tickets:
        base = f"Ticket this scan: formed ({tickets} acca"
        base += "s)" if tickets != 1 else ")"
        return f"{base}" + (f" — {why}" if why else "")
    if status_u == "QUALIFY":
        return f"Ticket this scan: QUALIFY" + (f" — {why}" if why else "")
    if status_u == "PASS":
        return f"PASS" + (f" — {why}" if why else "")
    return f"{status_u}" + (f" — {why}" if why else "")


def format_clean_legs_message(
    legs: Sequence[CleanLeg],
    *,
    status: str,
    reason: str = "",
    booking_codes: Optional[Sequence[str]] = None,
    tickets: Optional[int] = None,
) -> str:
    header = "🤖 Klembet Bot — Clean leg(s)"
    blocks = [format_clean_leg_block(leg) for leg in legs]
    note = format_scan_ticket_note(
        status=status,
        reason=reason,
        booking_codes=booking_codes,
        tickets=tickets,
    )
    return "\n\n".join([header, *blocks, note])


def select_clean_legs_to_alert(
    legs: Sequence[CleanLeg],
    ledger: Ledger,
    *,
    odds_delta: float = CLEAN_LEG_ODDS_RESEND_DELTA,
    now: Optional[datetime] = None,
    session_date: Optional[str] = None,
    min_minutes_to_start: Optional[float] = None,
) -> list[CleanLeg]:
    """
    New clean legs for Telegram this scan.

    Skips started matches and legs within the placement kickoff buffer.
    Sends when never alerted this session, previously dropped out of clean
    (inactive), or odds moved by ``odds_delta``+.
    """
    buffer = (
        CLEAN_LEG_ALERT_START_BUFFER_MINUTES
        if min_minutes_to_start is None
        else float(min_minutes_to_start)
    )
    to_send: list[CleanLeg] = []
    for leg in legs:
        if match_has_started(leg.match.start_time, now=now):
            continue
        if match_too_close_to_start(
            leg.match.start_time, min_minutes=buffer, now=now
        ):
            continue
        key = clean_leg_alert_key(leg)
        prior = ledger.get_clean_leg_alert(key, session_date=session_date)
        if prior is None or not prior.get("active"):
            to_send.append(leg)
            continue
        try:
            last_odds = float(prior["last_odds"])
        except (TypeError, ValueError, KeyError):
            to_send.append(leg)
            continue
        if abs(float(leg.odds) - last_odds) >= odds_delta:
            to_send.append(leg)
    return to_send


def sync_clean_leg_alert_state(
    legs: Sequence[CleanLeg],
    ledger: Ledger,
    *,
    sent_legs: Optional[Sequence[CleanLeg]] = None,
    now: Optional[datetime] = None,
    session_date: Optional[str] = None,
    min_minutes_to_start: Optional[float] = None,
) -> None:
    """
    Keep session alert rows in sync with the current clean set.

    - Successfully sent legs: store odds + active.
    - Still-clean legs already alerted (not resent): keep active, leave odds.
    - Legs that left the clean set: deactivate so a later re-clean resends.
    - Never mark a failed/unsent new leg as alerted.
    """
    buffer = (
        CLEAN_LEG_ALERT_START_BUFFER_MINUTES
        if min_minutes_to_start is None
        else float(min_minutes_to_start)
    )
    sent_by_key = {
        clean_leg_alert_key(leg): leg for leg in (sent_legs or [])
    }
    current_keys: set[str] = set()
    for leg in legs:
        if match_has_started(leg.match.start_time, now=now):
            continue
        if match_too_close_to_start(
            leg.match.start_time, min_minutes=buffer, now=now
        ):
            continue
        key = clean_leg_alert_key(leg)
        current_keys.add(key)
        if key in sent_by_key:
            ledger.record_clean_leg_alert(
                key,
                selection=leg.selection,
                odds=float(leg.odds),
                session_date=session_date,
                sent=True,
            )
            continue
        prior = ledger.get_clean_leg_alert(key, session_date=session_date)
        if prior is not None and prior.get("active"):
            # Still clean + already alerted: keep active, leave last odds.
            ledger.record_clean_leg_alert(
                key,
                selection=leg.selection,
                odds=float(prior["last_odds"]),
                session_date=session_date,
                sent=False,
            )
    ledger.deactivate_clean_leg_alerts(
        except_keys=list(current_keys),
        session_date=session_date,
    )


class TelegramNotifier:
    def __init__(
        self,
        settings: Settings,
        *,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.settings = settings
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=20.0)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    @property
    def configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def send(self, text: str, *, silent: bool = False) -> bool:
        if not self.configured:
            logger.warning("Telegram not configured; message skipped")
            return False
        url = (
            f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        )
        payload = {
            "chat_id": self.settings.telegram_chat_id,
            "text": text,
            "disable_notification": silent,
            "parse_mode": "HTML",
        }
        try:
            resp = self.client.post(url, json=payload)
            resp.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            logger.error("Telegram send failed: %s", exc)
            return False

    def alert_session_wall(self, kind: str, detail: str = "") -> bool:
        msg = (
            f"🚨 <b>TT Elite — session wall</b>\n"
            f"Kind: <code>{kind}</code>\n"
            f"{detail}\n"
            f"Action: aborting. Re-run <code>--login</code> manually."
        )
        return self.send(msg)

    def alert_kill_switch(self, streak: int, reason: str) -> bool:
        msg = (
            f"🛑 <b>TT Elite — 5R KILL SWITCH</b>\n"
            f"Consecutive losses: <b>{streak}</b>\n"
            f"Reason: {reason}\n"
            f"Resume only with <code>--reset-kill-switch</code>."
        )
        return self.send(msg)

    def alert_booking(
        self,
        *,
        booking_code: str,
        stake_ngn: float,
        ticket: AccaTicket,
        mode: str,
        dry_run: bool,
        kind: Optional[str] = None,
    ) -> bool:
        """Booking Code + exact NGN stake at the top of qualifying alerts."""
        is_test = (kind or mode or "").strip().lower() == "test_single"
        lines: list[str] = []
        if is_test:
            lines.append("<b>TEST SINGLE</b>")
            lines.append("")
        lines.extend(
            [
                f"<b>BOOKING CODE: {booking_code}</b>",
                (
                    f"<b>STAKE: ₦{stake_ngn:,.2f}</b>"
                    if is_test
                    else (
                        f"<b>STAKE: ₦{stake_ngn:,.2f}</b> "
                        f"(risk share={ticket.stake_share:.0%})"
                    )
                ),
                "",
                (
                    f"Mode: <code>test_single</code> (manual live proof — real money)"
                    if is_test
                    else (
                        f"Mode: <code>{mode}</code>"
                        f"{' (DRY-RUN — zero money placed)' if dry_run else ''}"
                    )
                ),
                f"Total odds: <b>{ticket.total_odds:.2f}</b>",
                f"Ticket: {ticket.label}",
                "",
                "<b>Legs</b>:",
            ]
        )
        for leg in ticket.legs:
            lines.append(
                f"• {leg.selection} @ {leg.odds:.2f} "
                f"({leg.match.player_a} vs {leg.match.player_b})"
            )
        return self.send("\n".join(lines))

    def maybe_alert_pass(self, result: StrategyResult) -> bool:
        if self.settings.silent_on_pass:
            return False
        return self.send(f"PASS window: {result.reason}", silent=True)

    def alert_clean_legs(
        self,
        result: StrategyResult,
        ledger: Ledger,
        *,
        status: Optional[str] = None,
        reason: Optional[str] = None,
        booking_codes: Optional[Sequence[str]] = None,
        now: Optional[datetime] = None,
        session_date: Optional[str] = None,
    ) -> bool:
        """
        Notify on new clean legs for this session (PASS or QUALIFY).

        Never raises — failures are logged and return False so scans continue.
        Sends nothing when there are no new clean legs to report.
        """
        try:
            if not getattr(self.settings, "telegram_clean_leg_alerts", True):
                return False
            legs = list(result.clean_legs or [])
            buffer = float(
                getattr(
                    self.settings,
                    "min_minutes_to_start_for_placement",
                    CLEAN_LEG_ALERT_START_BUFFER_MINUTES,
                )
                or CLEAN_LEG_ALERT_START_BUFFER_MINUTES
            )
            to_send = select_clean_legs_to_alert(
                legs,
                ledger,
                now=now,
                session_date=session_date,
                min_minutes_to_start=buffer,
            )
            sent_legs: list[CleanLeg] = []
            sent_ok = False
            if to_send:
                text = format_clean_legs_message(
                    to_send,
                    status=status or result.status,
                    reason=reason if reason is not None else result.reason,
                    booking_codes=booking_codes,
                    tickets=len(result.tickets or []),
                )
                sent_ok = self.send(text)
                if sent_ok:
                    sent_legs = list(to_send)
                else:
                    logger.error(
                        "Clean-leg Telegram alert send failed; scan continues"
                    )

            sync_clean_leg_alert_state(
                legs,
                ledger,
                sent_legs=sent_legs,
                now=now,
                session_date=session_date,
                min_minutes_to_start=buffer,
            )
            return sent_ok
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Clean-leg Telegram alert failed: %s", exc, exc_info=True)
            return False

    def alert_error(self, title: str, detail: str) -> bool:
        return self.send(f"⚠️ <b>{title}</b>\n{detail}")

    def alert_placement_issue(
        self,
        *,
        reason_code: str,
        detail: str,
        legs: Optional[list[str]] = None,
        next_action: str = "",
    ) -> bool:
        """Alert on failed / skipped / paused live auto-placement."""
        lines = [
            f"⚠️ <b>TT Elite — placement {reason_code}</b>",
            detail.strip() or reason_code,
        ]
        if legs:
            lines.append("")
            lines.append("<b>Legs</b>:")
            for leg in legs:
                lines.append(f"• {leg}")
        if next_action:
            lines.append("")
            lines.append(f"<b>Next</b>: {next_action}")
        return self.send("\n".join(lines))
