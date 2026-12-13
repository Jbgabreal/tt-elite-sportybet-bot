"""Telegram Bot API notifier for qualifying acca alerts."""

from __future__ import annotations

import logging
from typing import Optional

import httpx

from tt_elite_bot.config import Settings
from tt_elite_bot.strategy import AccaTicket, StrategyResult

logger = logging.getLogger(__name__)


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
    ) -> bool:
        """Booking Code + exact NGN stake at the top of qualifying alerts."""
        lines = [
            f"<b>BOOKING CODE: {booking_code}</b>",
            f"<b>STAKE: ₦{stake_ngn:,.2f}</b> (risk share={ticket.stake_share:.0%})",
            "",
            f"Mode: <code>{mode}</code>{' (DRY-RUN — zero money placed)' if dry_run else ''}",
            f"Total odds: <b>{ticket.total_odds:.2f}</b>",
            f"Ticket: {ticket.label}",
            "",
            "<b>Legs</b>:",
        ]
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
