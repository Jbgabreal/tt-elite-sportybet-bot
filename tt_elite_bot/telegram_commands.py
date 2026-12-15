"""Telegram long-poll remote commands for the local dashboard (no webhooks)."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional, Protocol

import httpx

from tt_elite_bot.ledger import Ledger
from tt_elite_bot.notifier import escape_html, format_booking_code_line, html_to_plain

logger = logging.getLogger(__name__)

OFFSET_META_KEY = "telegram_updates_offset"
SCAN_COOLDOWN_SECONDS = 60
HELP_TEXT = (
    "Klembet Bot commands:\n"
    "/scan — run Scan Now (same as the dashboard)\n"
    "/status — balance, mode, auto-scan, last scan\n"
    "/help — list commands"
)
_CMD_RE = re.compile(r"^/([a-zA-Z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s|$)")


class TelegramCommandService(Protocol):
    """Minimal dashboard surface used by the poller."""

    def start_scan(self, *, background: bool = True) -> Any: ...

    def get_scan_status(self) -> Any: ...

    def get_scan_result(self) -> Any: ...

    def get_status(self) -> Any: ...

    def effective_settings(self) -> Any: ...


def parse_command(text: str) -> Optional[str]:
    """Return normalized command name (e.g. ``scan``) or None."""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return None
    m = _CMD_RE.match(raw)
    if not m:
        return None
    return m.group(1).lower()


def format_scan_result_summary(result: Any) -> str:
    """Phone-friendly summary after a remote /scan finishes."""
    status = str(getattr(result, "status", "") or "UNKNOWN")
    reason = str(getattr(result, "reason", "") or "").strip()
    lines = [f"<b>Scan result: {escape_html(status)}</b>"]
    if reason:
        lines.append(escape_html(reason))

    clean_legs = list(getattr(result, "clean_legs", None) or [])
    if clean_legs:
        lines.append("")
        lines.append("<b>Clean legs</b>:")
        for leg in clean_legs:
            lines.append(
                f"• {escape_html(leg.player_a)} v {escape_html(leg.player_b)}: "
                f"{escape_html(leg.selection)} @ {float(leg.odds):.2f}"
            )
    else:
        lines.append("")
        lines.append("Clean legs: none")

    accas = list(getattr(result, "accas", None) or [])
    booking_codes = list(getattr(result, "booking_codes", None) or [])
    if accas:
        lines.append("")
        lines.append("<b>Tickets</b>:")
        for acca in accas:
            code = str(getattr(acca, "booking_code", None) or "").strip()
            stake = float(getattr(acca, "stake_ngn", 0) or 0)
            total = float(getattr(acca, "total_odds", 0) or 0)
            label = getattr(acca, "label", "") or "acca"
            placed = bool(getattr(acca, "placed", False))
            bit = f"{escape_html(label)} @ {total:.2f}"
            if code:
                bit += f" · <code>{escape_html(code)}</code>"
            if stake:
                bit += f" · stake ₦{stake:,.2f}"
            if placed:
                bit += " · placed"
            lines.append(f"• {bit}")
    elif booking_codes:
        lines.append("")
        for code in booking_codes:
            if str(code).strip():
                lines.append(format_booking_code_line(code))
    elif status.upper() == "PASS":
        lines.append("")
        lines.append(
            f"PASS — {escape_html(reason)}" if reason else "PASS"
        )

    return "\n".join(lines)


def format_status_reply(status: Any) -> str:
    """Compact /status reply from dashboard StatusOut."""
    settings = getattr(status, "settings", None)
    session = getattr(status, "session", None)
    scan = getattr(status, "scan", None)

    balance = getattr(status, "balance_ngn", None)
    if balance is None and session is not None:
        balance = getattr(session, "balance_ngn", None)
    open_bets = int(getattr(session, "open_bets", 0) or 0) if session else 0

    mode = "dry-run"
    live_auto = False
    auto_scan = False
    if settings is not None:
        exec_mode = str(getattr(settings, "execution_mode", "dry_run") or "dry_run")
        live_confirmed = bool(getattr(settings, "live_confirmed", False))
        live_auto = exec_mode == "live" and live_confirmed
        mode = "live" if live_auto else "dry-run"
        auto_scan = bool(getattr(settings, "auto_scan_enabled", False))

    last_status = getattr(scan, "last_status", None) if scan else None
    finished_at = getattr(scan, "finished_at", None) if scan else None
    pass_reason = getattr(scan, "pass_reason", None) if scan else None
    running = bool(getattr(scan, "running", False)) if scan else False

    if running:
        last_line = "Last scan: running now"
    elif last_status:
        when = finished_at or "unknown time"
        detail = pass_reason or getattr(scan, "message", "") or ""
        last_line = f"Last scan: {last_status} @ {when}"
        if detail:
            last_line += f" — {detail}"
    else:
        last_line = "Last scan: none yet"

    bal_txt = f"₦{float(balance):,.2f}" if balance is not None else "unknown"
    return (
        "<b>Klembet Bot — status</b>\n"
        f"Balance: {bal_txt}\n"
        f"Mode: {mode}\n"
        f"Auto-Scan: {'ON' if auto_scan else 'OFF'}\n"
        f"Live Auto-Place: {'ON' if live_auto else 'OFF'}\n"
        f"Open bets: {open_bets}\n"
        f"{last_line}"
    )


class TelegramCommandPoller:
    """
    Background long-poller for Telegram Bot API ``getUpdates``.

    Only processes messages from the configured ``telegram_chat_id``. Failures
    never raise out of the loop — the poller backs off and retries.
    """

    def __init__(
        self,
        service: TelegramCommandService,
        ledger: Ledger,
        *,
        client: Optional[httpx.Client] = None,
        poll_timeout: float = 25.0,
        scan_cooldown_seconds: float = SCAN_COOLDOWN_SECONDS,
        wait_poll_seconds: float = 1.0,
        scan_wait_timeout: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.service = service
        self.ledger = ledger
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=poll_timeout + 10.0)
        self.poll_timeout = poll_timeout
        self.scan_cooldown_seconds = scan_cooldown_seconds
        self.wait_poll_seconds = wait_poll_seconds
        self.scan_wait_timeout = scan_wait_timeout
        self._clock = clock
        self._sleep = sleeper

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_scan_cmd_at: Optional[float] = None
        self._backoff = 1.0

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="tt-telegram-commands",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        if self._owns_client:
            try:
                self.client.close()
            except Exception:  # pragma: no cover - best effort
                pass

    # ------------------------------------------------------------------ public helpers (tests)

    def get_offset(self) -> int:
        raw = self.ledger.get_meta(OFFSET_META_KEY, "0") or "0"
        try:
            return max(0, int(raw))
        except ValueError:
            return 0

    def set_offset(self, offset: int) -> None:
        self.ledger.set_meta(OFFSET_META_KEY, str(max(0, int(offset))))

    def handle_update(self, update: dict[str, Any]) -> None:
        """Process one Telegram update and advance the persisted offset."""
        update_id = int(update.get("update_id") or 0)
        try:
            message = update.get("message") or update.get("edited_message")
            if isinstance(message, dict):
                self._handle_message(message)
        finally:
            # Always advance offset so ignored / failed commands are not replayed.
            if update_id:
                current = self.get_offset()
                nxt = update_id + 1
                if nxt > current:
                    self.set_offset(nxt)

    def handle_command(self, command: str, *, chat_id: str) -> str:
        """
        Dispatch a normalized command and return the immediate reply text.

        For ``/scan``, may also send a follow-up result summary via Telegram.
        """
        if command == "help":
            return HELP_TEXT
        if command == "status":
            return format_status_reply(self.service.get_status())
        if command == "scan":
            return self._handle_scan()
        return (
            f"Unknown command /{command}. Send /help for the list."
        )

    # ------------------------------------------------------------------ internals

    def _settings(self) -> Any:
        return self.service.effective_settings()

    def _commands_enabled(self) -> bool:
        settings = self._settings()
        if not getattr(settings, "telegram_commands_enabled", True):
            return False
        token = (getattr(settings, "telegram_bot_token", "") or "").strip()
        chat = str(getattr(settings, "telegram_chat_id", "") or "").strip()
        return bool(token and chat)

    def _expected_chat_id(self) -> str:
        return str(getattr(self._settings(), "telegram_chat_id", "") or "").strip()

    def _bot_token(self) -> str:
        return (getattr(self._settings(), "telegram_bot_token", "") or "").strip()

    def reply(self, text: str) -> bool:
        """Send a Telegram message (HTML, with plain-text fallback)."""
        token = self._bot_token()
        chat_id = self._expected_chat_id()
        if not token or not chat_id:
            logger.warning("Telegram commands: not configured; reply skipped")
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        attempts: list[tuple[Optional[str], str]] = [
            ("HTML", text),
            (None, html_to_plain(text)),
        ]
        last_exc: Optional[BaseException] = None
        for mode, body in attempts:
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": body,
                "disable_notification": False,
            }
            if mode:
                payload["parse_mode"] = mode
            try:
                resp = self.client.post(url, json=payload, timeout=20.0)
                resp.raise_for_status()
                try:
                    data = resp.json()
                except Exception:
                    data = {"ok": True}
                if isinstance(data, dict) and data.get("ok") is False:
                    raise httpx.HTTPError(
                        f"Telegram API ok=false: {data.get('description') or data}"
                    )
                if mode is None:
                    logger.warning(
                        "Telegram command reply HTML failed; plain-text fallback ok"
                    )
                return True
            except httpx.HTTPError as exc:
                last_exc = exc
                continue
        logger.error("Telegram command reply failed: %s", last_exc)
        return False

    def _forward_chat_ids(self) -> set[str]:
        from tt_elite_bot.config import parse_telegram_forward_chat_ids

        return set(
            parse_telegram_forward_chat_ids(
                getattr(self._settings(), "telegram_forward_chat_ids", None)
            )
        )

    def _handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", "")).strip()
        expected = self._expected_chat_id()
        # Forward chats never authorize commands (defense in depth vs main-only).
        if chat_id and chat_id in self._forward_chat_ids():
            logger.warning(
                "Telegram command ignored from forward chat_id=%s", chat_id
            )
            return
        if not expected or chat_id != expected:
            logger.warning(
                "Telegram command ignored from chat_id=%s (expected %s)",
                chat_id,
                expected or "<unset>",
            )
            return

        if not self._commands_enabled():
            return

        text = str(message.get("text") or "").strip()
        command = parse_command(text)
        if not command:
            return

        try:
            reply = self.handle_command(command, chat_id=chat_id)
            if reply:
                self.reply(reply)
        except Exception as exc:  # pragma: no cover - defensive
            logger.error(
                "Telegram command /%s failed: %s", command, exc, exc_info=True
            )
            try:
                self.reply(f"Command /{command} failed: {exc}")
            except Exception:
                pass

    def _handle_scan(self) -> str:
        status = self.service.get_scan_status()
        if getattr(status, "running", False):
            return "Scan already running"

        now = self._clock()
        with self._lock:
            last = self._last_scan_cmd_at
            if last is not None and (now - last) < self.scan_cooldown_seconds:
                wait = int(self.scan_cooldown_seconds - (now - last)) + 1
                return f"Scan rate-limited — try again in {wait}s"
            self._last_scan_cmd_at = now

        prior_finished = getattr(status, "finished_at", None)

        # Same code path as POST /api/scan (dashboard Scan Now).
        started = self.service.start_scan(background=True)
        msg = str(getattr(started, "message", "") or "").lower()
        if (not getattr(started, "running", False)) and "already" in msg:
            return "Scan already running"

        threading.Thread(
            target=self._wait_and_report_scan,
            kwargs={"prior_finished_at": prior_finished},
            name="tt-telegram-scan-wait",
            daemon=True,
        ).start()
        return "Scan started"

    def _wait_and_report_scan(
        self, *, prior_finished_at: Optional[str] = None
    ) -> None:
        deadline = self._clock() + self.scan_wait_timeout
        seen_running = False
        try:
            while self._clock() < deadline and not self._stop.is_set():
                status = self.service.get_scan_status()
                if getattr(status, "running", False):
                    seen_running = True
                else:
                    finished_at = getattr(status, "finished_at", None)
                    finished_new = (
                        finished_at is not None
                        and finished_at != prior_finished_at
                    )
                    if seen_running or finished_new:
                        result = self.service.get_scan_result()
                        self.reply(format_scan_result_summary(result))
                        return
                self._sleep(self.wait_poll_seconds)
            self.reply("Scan still running — check the dashboard for the result.")
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Telegram scan wait/report failed: %s", exc, exc_info=True)

    def _run_loop(self) -> None:
        logger.info("Telegram command poller started")
        while not self._stop.is_set():
            try:
                if not self._commands_enabled():
                    self._backoff = 1.0
                    self._stop.wait(5.0)
                    continue
                updates = self._fetch_updates()
                self._backoff = 1.0
                for update in updates:
                    if self._stop.is_set():
                        break
                    try:
                        self.handle_update(update)
                    except Exception as exc:
                        logger.error(
                            "Telegram update handling failed: %s",
                            exc,
                            exc_info=True,
                        )
            except Exception as exc:
                logger.error(
                    "Telegram getUpdates failed (backing off %.1fs): %s",
                    self._backoff,
                    exc,
                )
                self._stop.wait(self._backoff)
                self._backoff = min(60.0, self._backoff * 2.0)
        logger.info("Telegram command poller stopped")

    def _fetch_updates(self) -> list[dict[str, Any]]:
        token = self._bot_token()
        if not token:
            return []
        offset = self.get_offset()
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        params = {
            "offset": offset,
            "timeout": int(self.poll_timeout),
            "allowed_updates": '["message"]',
        }
        resp = self.client.get(url, params=params, timeout=self.poll_timeout + 10.0)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"getUpdates not ok: {data}")
        result = data.get("result") or []
        return [u for u in result if isinstance(u, dict)]
