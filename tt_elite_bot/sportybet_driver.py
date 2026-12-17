"""Playwright page-object driver for SportyBet Nigeria (persistent Chromium profile)."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from tt_elite_bot.booking_code_capture import (
    DEFAULT_POST_PLACE_CODE_TIMEOUT_S,
    extract_booking_code_from_modal_text,
    is_strict_booking_code as _is_strict_booking_code,
    is_valid_booking_code as _is_valid_booking_code,
    redact_placement_modal_text,
    sanitize_booking_code as _sanitize_booking_code,
)
from tt_elite_bot.config import Settings
from tt_elite_bot.notifier import match_too_close_to_start
from tt_elite_bot.placement_gate import (
    REASON_LIFECYCLE_BLOCKED,
    lifecycle_placement_block,
)
from tt_elite_bot.placement import (
    REASON_INFRA_BUTTON,
    REASON_INFRA_LEG_COUNT,
    REASON_LEG_CONFLICT,
    REASON_LEG_LOCKED,
    REASON_ODDS_DRIFT,
    REASON_OK,
    REASON_SPORTYBET_DAILY_LIMIT,
    REASON_TOO_CLOSE,
    is_daily_limit_text,
    match_decline_text,
)
from tt_elite_bot.selectors import (
    DEFAULT_SELECTORS,
    SportyBetSelectors,
    locate_any,
)
from tt_elite_bot.strategy import (
    CleanLeg,
    MatchCandidate,
    live_odds_rejection_reason,
    match_key_for,
)
from tt_elite_bot.tournaments import (
    DEFAULT_TOURNAMENT_IDS,
    combined_listing_url,
    normalize_tournament_id,
    tournament_listing_url,
    tournament_name_for,
    tournament_refs,
)

logger = logging.getLogger(__name__)

# SportyBet TT Elite row text often looks like:
#   16:05
#   ID: 24350
#   Misiak, Mateusz
#   Maruszak, Piotr
_ROW_TIME_RE = re.compile(r"^(\d{1,2}:\d{2})(?:\s*[AP]M)?$", re.I)
_ROW_ID_RE = re.compile(r"^ID:\s*(\d+)\s*$", re.I)
_ODDS_ONLY_RE = re.compile(r"^\d+(?:\.\d+)?$")
_BET_HISTORY_URL = (
    "https://www.sportybet.com/ng/my_accounts/bet_history/sport_bets"
)


@dataclass(frozen=True)
class ParsedMatchRow:
    """Clean fields extracted from one SportyBet match row."""

    start_time: Optional[str]
    game_id: Optional[str]
    player_a: str
    player_b: str
    odds_a: Optional[float] = None
    odds_b: Optional[float] = None


def _clean_player_name(raw: str) -> str:
    """Collapse whitespace/newlines; never return a multiline name."""
    return " ".join((raw or "").split())


def parse_match_row_text(text: str) -> Optional[ParsedMatchRow]:
    """
    Rock-solid multiline fallback parser for SportyBet TT Elite rows.

    Extracts ``start_time`` (HH:MM), ``game_id`` (from ``ID: 24350``),
    ``player_a`` (Home, first name line after ID), and ``player_b`` (Away).
    Rejects rows where names are missing, equal, or still multiline.
    """
    if not text or not str(text).strip():
        return None
    lines = [ln.strip() for ln in str(text).splitlines() if ln.strip()]
    if len(lines) < 2:
        # Sometimes the DOM dumps a single blob with spaces instead of newlines
        # — still try ID / time tokens.
        lines = [ln for ln in re.split(r"\s{2,}|\t+", str(text).strip()) if ln.strip()]
    if len(lines) < 2:
        return None

    start_time: Optional[str] = None
    game_id: Optional[str] = None
    players: list[str] = []
    odds_found: list[float] = []

    for ln in lines:
        if start_time is None and _ROW_TIME_RE.match(ln):
            # Normalize to HH:MM (strip AM/PM if present)
            m = re.match(r"^(\d{1,2}:\d{2})", ln)
            start_time = m.group(1) if m else ln
            continue
        id_m = _ROW_ID_RE.match(ln)
        if id_m and game_id is None:
            game_id = id_m.group(1)
            continue
        if _ODDS_ONLY_RE.match(ln):
            try:
                odds_found.append(float(ln))
            except ValueError:
                pass
            continue
        # Skip obvious chrome / labels
        lower = ln.lower()
        if lower in {"winner", "1x2", "home", "away", "vs", "v"}:
            continue
        if lower.startswith("id:"):
            # Malformed ID line — still try to extract digits
            digits = re.search(r"(\d+)", ln)
            if digits and game_id is None:
                game_id = digits.group(1)
            continue
        name = _clean_player_name(ln)
        if not name or "\n" in name:
            continue
        # Avoid treating "16:05 ID: 24350 ..." as a player if somehow unsplit
        if _ROW_TIME_RE.match(name) or _ROW_ID_RE.match(name):
            continue
        players.append(name)

    if len(players) < 2:
        return None
    player_a, player_b = players[0], players[1]
    if not player_a or not player_b:
        return None
    if player_a.lower() == player_b.lower():
        return None
    if "\n" in player_a or "\n" in player_b:
        return None

    odds_a = odds_found[0] if len(odds_found) >= 1 else None
    odds_b = odds_found[1] if len(odds_found) >= 2 else None
    return ParsedMatchRow(
        start_time=start_time,
        game_id=game_id,
        player_a=player_a,
        player_b=player_b,
        odds_a=odds_a,
        odds_b=odds_b,
    )


def consecutive_loss_streak_from_results(results: list[str]) -> int:
    """
    Compute current consecutive-loss streak from newest→oldest settled results.

    ``results`` entries are ``won`` / ``lost`` / ``void`` (case-insensitive).
    Voids are skipped; counting stops at the first win.
    """
    streak = 0
    for raw in results:
        status = (raw or "").strip().lower()
        if status in {"void", "push", "cancelled", "canceled", "open", "pending"}:
            continue
        if status in {"lost", "loss", "lose", "l"}:
            streak += 1
            continue
        if status in {"won", "win", "w"}:
            break
        # Unknown labels: stop rather than inventing a streak
        break
    return streak


class SessionWallError(RuntimeError):
    """Raised when signed out, captcha, or OTP wall is detected."""

    def __init__(self, kind: str, detail: str = "") -> None:
        self.kind = kind
        super().__init__(f"Session wall ({kind}): {detail}")


class LegLockedError(RuntimeError):
    """Raised when a matched Winner row is locked / padlocked (betting closed)."""

    def __init__(
        self,
        leg: CleanLeg,
        detail: str = "",
        *,
        reason_code: str = REASON_LEG_LOCKED,
    ) -> None:
        self.leg = leg
        self.match_key = getattr(leg, "match_key", "") or ""
        self.reason_code = reason_code
        selection = getattr(leg, "selection", "") or "leg"
        prefix = reason_code or REASON_LEG_LOCKED
        msg = detail or f"{prefix}: locked selection for {selection}"
        if not msg.upper().startswith(prefix):
            msg = f"{prefix}: {msg}"
        super().__init__(msg)


class BrowserBusyError(RuntimeError):
    """Raised when the shared Chromium profile is already locked by another process."""


def humanize_playwright_error(exc: BaseException) -> str:
    """Turn noisy Playwright / Chromium errors into short operator-facing messages."""
    msg = str(exc) or type(exc).__name__
    lower = msg.lower()
    if (
        "existing browser session" in lower
        or "profile is already in use" in lower
        or "singletonlock" in lower
        or "user data directory is already in use" in lower
    ):
        return (
            "Chromium profile is already open (.browser_profile). "
            "Close every SportyBet/Chromium window started by this bot, "
            "then click Scan / Refresh / Login again. "
            "On Windows, also check Task Manager for leftover chrome.exe / chromium.exe."
        )
    if "notimplementederror" in type(exc).__name__.lower() or (
        not msg.strip() and type(exc).__name__ == "NotImplementedError"
    ):
        return (
            "Playwright failed to start a browser subprocess "
            "(Windows asyncio event-loop issue). "
            "Restart the dashboard with `python -m tt_elite_bot --web` "
            "(do not use --reload / multiple workers)."
        )
    if "target closed" in lower or "has been closed" in lower:
        return "Browser window was closed before the operation finished."
    # Truncate huge Chromium command-line dumps
    if len(msg) > 400:
        return msg[:400].rstrip() + "…"
    return msg


@dataclass
class BalanceSnapshot:
    available_ngn: float
    open_bets: int
    raw_text: str = ""
    # False when the SportyBet "show balance" eye is off / text is masked
    # or otherwise unparseable. Callers must not treat available_ngn as real.
    readable: bool = True
    # Fail-closed placement gate: only True after a complete, unambiguous read.
    verified: bool = True
    partial: bool = False
    ambiguous_account: bool = False
    # Machine cause when the read itself failed (BALANCE_READ_FAILED, …).
    read_error: Optional[str] = None


@dataclass
class BookResult:
    booking_code: str
    total_odds: float
    stake_ngn: float
    legs: list[dict[str, Any]]
    screenshot_path: Optional[Path] = None


@dataclass
class PlaceResult:
    placed: bool
    aborted: bool
    reason: str
    screenshot_path: Optional[Path] = None
    drift_reasons: list[str] | None = None
    # True once the Place Bet control was clicked (lock must be kept).
    place_clicked: bool = False
    # Machine reason code: LEG_CONFLICT / INFRA_* / ODDS_DRIFT / …
    reason_code: str = ""
    # match_keys implicated in a LEG_CONFLICT when identifiable.
    conflict_match_keys: list[str] | None = None
    # Live path: booking/share code from the post-place success modal (not Book Bet).
    booking_code: Optional[str] = None
    # SportyBet numeric Ticket Details ID when shown on the success modal.
    sportybet_ticket_id: Optional[str] = None
    # Betslip odds observed at placement (final pre-confirm read when available).
    slip_total_odds: Optional[float] = None
    slip_legs: list[dict[str, Any]] | None = None


@dataclass
class OpenBetLeg:
    """One selection scraped from an open/unsettled SportyBet ticket."""

    selection: str
    player_a: str = ""
    player_b: str = ""
    start_time: Optional[str] = None
    match_key: Optional[str] = None
    raw_text: str = ""
    # single | acca — inferred from how many matches appear on the card.
    bet_type: str = "single"
    ticket_fingerprint: str = ""


class SportyBetDriver:
    """
    Resilient driver using a persistent user_data_dir profile.
    NEVER automates login credentials — use login_interactive() once.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        selectors: Optional[SportyBetSelectors] = None,
        headed: Optional[bool] = None,
    ) -> None:
        self.settings = settings
        self.selectors = selectors or SportyBetSelectors.from_settings(settings)
        self.headed = settings.headed if headed is None else headed
        self._playwright = None
        self._context = None
        self._page = None

    # --- lifecycle ---

    def start(self) -> None:
        from playwright.sync_api import sync_playwright

        self.settings.ensure_dirs()
        playwright = None
        try:
            playwright = sync_playwright().start()
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.settings.user_data_dir),
                headless=not self.headed,
                viewport={"width": 1440, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:  # pragma: no cover - best effort cleanup
                    pass
            friendly = humanize_playwright_error(exc)
            lower = str(exc).lower()
            if (
                "existing browser session" in lower
                or "profile is already in use" in lower
                or "singletonlock" in lower
                or "user data directory is already in use" in lower
            ):
                raise BrowserBusyError(friendly) from exc
            raise RuntimeError(friendly) from exc

        self._playwright = playwright
        self._context = context
        self._page = (
            self._context.pages[0]
            if self._context.pages
            else self._context.new_page()
        )

    def stop(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        finally:
            self._context = None
            self._page = None
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                finally:
                    self._playwright = None

    def __enter__(self) -> "SportyBetDriver":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    @property
    def page(self):
        if self._page is None:
            raise RuntimeError("Driver not started")
        return self._page

    @property
    def tt_elite_url(self) -> str:
        """Primary SportyBet tournament listing URL (first configured id)."""
        ids = list(getattr(self.settings, "tournament_ids", None) or [])
        if ids:
            return tournament_listing_url(ids[0])
        return self.settings.sportybet_url

    def _configured_tournament_ids(self) -> list[str]:
        ids = list(getattr(self.settings, "tournament_ids", None) or [])
        return ids or list(DEFAULT_TOURNAMENT_IDS)

    def _page_url(self) -> str:
        try:
            return self.page.url or ""
        except Exception:
            return ""

    def _is_on_tt_elite_page(self, url: Optional[str] = None) -> bool:
        """True when the browser is on any configured TT tournament listing."""
        current = (url if url is not None else self._page_url()).lower()
        if "sportybet.com" not in current:
            return False
        target = (self.tt_elite_url or "").lower()
        if target and target.rstrip("/") in current.rstrip("/"):
            return True
        flattened = current.replace("_", "").replace("-", "")
        if "tabletennis" not in flattened:
            return False
        for tid in self._configured_tournament_ids():
            if tid and tid in current:
                return True
        return False

    def _is_on_tournament_page(
        self, tournament_id: object, url: Optional[str] = None
    ) -> bool:
        """True when the current URL contains ``tournament_id`` (incl. combined)."""
        tid = normalize_tournament_id(tournament_id)
        if not tid:
            return False
        current = (url if url is not None else self._page_url()).lower()
        return "sportybet.com" in current and tid in current

    def _url_contains_path(self, candidate: str, url: Optional[str] = None) -> bool:
        """True when ``url`` (default: current page) already includes ``candidate``."""
        current = (url if url is not None else self._page_url()).lower().rstrip("/")
        target = (candidate or "").lower().rstrip("/")
        if not current or not target:
            return False
        # Only one direction: a shorter Elite URL must not "contain" the combined
        # listing path (which embeds both tournament ids).
        return target in current

    def ensure_on_tournament_for_leg(
        self, leg: CleanLeg, *, force: bool = False
    ) -> None:
        """
        Navigate to ``leg.match.tournament_id`` listing when not already there.

        Skips navigation when the current URL already contains that tournament id
        (including SportyBet combined ``…/sr:tournament:A_sr:tournament:B/``).
        """
        tid = normalize_tournament_id(
            getattr(getattr(leg, "match", None), "tournament_id", "") or ""
        )
        if not tid:
            self.ensure_on_tt_elite_page(force=force)
            return
        if not force and self._is_on_tournament_page(tid):
            try:
                if self.page.locator(self.selectors.match_row).count() > 0:
                    return
            except Exception:
                pass
        target = tournament_listing_url(tid)
        logger.info(
            "Navigating to tournament %s for %s (was %s)",
            tid,
            getattr(leg, "selection", "") or "?",
            self._page_url() or "<unknown>",
        )
        self.goto_tournament(target)

    def _listing_urls_for_leg(self, leg: CleanLeg) -> list[str]:
        """Ordered listing URLs to search for ``leg`` (own → others → combined)."""
        primary = normalize_tournament_id(
            getattr(getattr(leg, "match", None), "tournament_id", "") or ""
        )
        urls: list[str] = []
        seen: set[str] = set()

        def _add(url: str) -> None:
            key = (url or "").strip().rstrip("/").lower()
            if not key or key in seen:
                return
            seen.add(key)
            urls.append(url.strip())

        if primary:
            _add(tournament_listing_url(primary))
        for tid in self._configured_tournament_ids():
            if tid and tid != primary:
                _add(tournament_listing_url(tid))
        configured = self._configured_tournament_ids()
        if len(configured) > 1:
            _add(combined_listing_url(configured))
        if not urls:
            _add(self.tt_elite_url)
        return urls

    def _wait_for_match_rows(self, *, timeout_ms: float = 12_000) -> int:
        """Wait until at least one match row is present; return the row count."""
        deadline = time.time() + max(0.5, timeout_ms / 1000.0)
        last_count = 0
        while time.time() < deadline:
            try:
                last_count = self.page.locator(self.selectors.match_row).count()
            except Exception:
                last_count = 0
            if last_count > 0:
                return last_count
            time.sleep(0.25)
        return last_count

    def goto_tournament(self, url: Optional[str] = None) -> None:
        """Navigate to a tournament listing URL and wait for match rows."""
        target = (url or self.tt_elite_url).strip()
        self.page.goto(target, wait_until="domcontentloaded")
        time.sleep(1.0)
        rows = self._wait_for_match_rows(timeout_ms=12_000)
        if rows <= 0:
            # Soft retry once — SportyBet SPA sometimes hydrates late.
            time.sleep(1.5)
            self._wait_for_match_rows(timeout_ms=8_000)

    def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
        """
        Guarantee the main Playwright page is on a configured TT listing.

        H2H rendered fetches and Bet History checks can leave the shared page on
        another URL. Call this at the start of booking / place flows.
        """
        if force or not self._is_on_tt_elite_page():
            logger.info(
                "Navigating back to TT tournament page (was %s)",
                self._page_url() or "<unknown>",
            )
            self.goto_tournament()
            return
        # Already on the right host/path — still wait for rows if the SPA is empty.
        if self.page.locator(self.selectors.match_row).count() <= 0:
            logger.info(
                "Tournament URL loaded but match rows missing; reloading (%s)",
                self._page_url(),
            )
            self.goto_tournament()

    # --- screenshots / inspect ---

    def screenshot(self, label: str) -> Path:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe = re.sub(r"[^a-zA-Z0-9_\-]+", "_", label)[:60]
        path = self.settings.artifacts_dir / f"{ts}_{safe}.png"
        self.settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(path), full_page=True)
        return path

    def _artifact_stamp(self, label: str, suffix: str) -> Path:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe = re.sub(r"[^a-zA-Z0-9_\-]+", "_", label)[:60]
        self.settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        return self.settings.artifacts_dir / f"{ts}_{safe}{suffix}"

    def dump_betslip_html(self, label: str = "book_bet_missing") -> Optional[Path]:
        """
        Persist betslip ``outerHTML`` (DOM text only) for INFRA_BUTTON forensics.

        Never touches cookies, localStorage, or credentials.
        """
        path = self._artifact_stamp(label, ".html")
        html = ""
        try:
            panel = self.page.locator(self.selectors.betslip_panel)
            if panel.count() > 0:
                html = panel.first.evaluate("el => el.outerHTML") or ""
        except Exception as exc:
            logger.debug("Betslip outerHTML capture skipped: %s", exc)
        if not html:
            try:
                # Narrow body snippet only — still no storage/cookies.
                html = self.page.locator("body").inner_html(timeout=2000) or ""
                html = f"<!-- fallback: body.innerHTML -->\n{html}"
            except Exception as exc:
                logger.warning("Failed to dump betslip/body HTML: %s", exc)
                return None
        try:
            path.write_text(html, encoding="utf-8")
            logger.info("Saved betslip HTML diagnostic: %s", path)
            return path
        except Exception as exc:
            logger.warning("Could not write betslip HTML artifact: %s", exc)
            return None

    def dump_element_outer_html(
        self, locator: Any, label: str, *, suffix: str = "_row"
    ) -> Optional[Path]:
        """Persist a single element's outerHTML (DOM text only; no credentials)."""
        path = self._artifact_stamp(label, f"{suffix}.html")
        try:
            html = locator.evaluate("el => el.outerHTML") or ""
        except Exception as exc:
            logger.debug("Element outerHTML capture skipped (%s): %s", label, exc)
            return None
        if not html:
            return None
        try:
            path.write_text(html, encoding="utf-8")
            logger.info("Saved element HTML diagnostic: %s", path)
            return path
        except Exception as exc:
            logger.warning("Could not write element HTML artifact: %s", exc)
            return None

    def save_placement_failure_artifacts(
        self,
        label: str,
        *,
        matched_row: Any = None,
    ) -> Path:
        """
        On any placement failure: screenshot + matched-row outerHTML + betslip HTML.

        Text/DOM only — never cookies, localStorage, or credentials.
        """
        shot = self.screenshot(label)
        if matched_row is not None:
            try:
                self.dump_element_outer_html(matched_row, label, suffix="_row")
            except Exception as exc:
                logger.debug("Matched-row HTML dump failed: %s", exc)
        try:
            self.dump_betslip_html(label)
        except Exception as exc:
            logger.debug("Betslip HTML dump failed: %s", exc)
        return shot

    def _save_book_bet_missing_artifacts(self) -> Path:
        """Screenshot + betslip HTML when the Book control cannot be resolved."""
        shot = self.screenshot("book_bet_missing")
        try:
            self.dump_betslip_html("book_bet_missing")
        except Exception as exc:
            logger.debug("book_bet_missing HTML dump failed: %s", exc)
        return shot

    def inspect_selectors(self) -> dict[str, Any]:
        """Probe which selectors currently match; helpful when SportyBet DOM drifts."""
        self.goto_tournament()
        report: dict[str, Any] = {"url": self.page.url, "matches": {}}
        for name, sel in self.selectors.as_dict().items():
            try:
                count = self.page.locator(sel).count()
            except Exception as exc:  # noqa: BLE001 — inspect helper
                report["matches"][name] = {"error": str(exc), "selector": sel}
            else:
                report["matches"][name] = {"count": count, "selector": sel}
        # Also probe composed multi-engine locators
        for name, factory in (
            ("balance_display", self.selectors.locate_balance),
            ("remove_all", self.selectors.locate_remove_all),
            ("book_a_bet_control", self.selectors.locate_book_a_bet),
            ("booking_code_value", self.selectors.locate_booking_code),
        ):
            try:
                count = factory(self.page).count()
            except Exception as exc:  # noqa: BLE001
                report["matches"][name] = {"error": str(exc), "selector": "composed"}
            else:
                report["matches"][name] = {
                    "count": count,
                    "selector": "composed(.or_)",
                }
        path = self.screenshot("inspect_selectors")
        report["screenshot"] = str(path)
        return report

    # --- session walls ---

    def _betslip_is_loading(self) -> bool:
        """True when the betslip panel shows a Loading spinner/overlay."""
        try:
            panel = self.page.locator(self.selectors.betslip_panel)
            if panel.count() == 0:
                # Also probe page-level Loading near betslip chrome.
                page_loading = self.page.get_by_text(
                    re.compile(r"^Loading\.?\.?\.?$", re.I)
                )
                if page_loading.count() > 0:
                    try:
                        return page_loading.first.is_visible()
                    except Exception:
                        return True
                return False
            first = panel.first
            try:
                text = (first.inner_text(timeout=800) or "").strip()
            except Exception:
                text = ""
            if re.search(r"\bloading\b", text, flags=re.I):
                return True
            spinner = first.locator(
                "[class*='loading'], [class*='Loading'], "
                "[class*='spinner'], [class*='Spinner'], "
                "[class*='m-loading'], [aria-busy='true']"
            )
            try:
                if spinner.count() > 0 and spinner.first.is_visible():
                    return True
            except Exception:
                if spinner.count() > 0:
                    return True
        except Exception as exc:
            logger.debug("Betslip loading probe skipped: %s", exc)
        return False

    def wait_for_betslip_loading(
        self, *, timeout_s: float = 12.0
    ) -> bool:
        """
        Wait until the betslip 'Loading...' spinner/overlay disappears.

        Returns True when ready (or no spinner seen); False on timeout.
        """
        deadline = time.time() + max(1.0, float(timeout_s))
        saw_loading = False
        while time.time() < deadline:
            loading = self._betslip_is_loading()
            if loading:
                saw_loading = True
                time.sleep(0.35)
                continue
            if saw_loading:
                # Brief settle after spinner clears.
                time.sleep(0.2)
            return True
        logger.warning(
            "Betslip still showing Loading after %.1fs; continuing cautiously",
            timeout_s,
        )
        return False

    def _header_looks_logged_in(self) -> bool:
        """True when header balance or My Account proves an authenticated session."""
        sel = self.selectors
        try:
            bal = sel.locate_balance(self.page)
            if bal.count() > 0:
                try:
                    if bal.first.is_visible():
                        return True
                except Exception:
                    return True
        except Exception:
            pass
        try:
            account = self.page.get_by_text(
                re.compile(r"^My Account$|^Account$", re.I)
            )
            if account.count() > 0:
                try:
                    if account.first.is_visible():
                        return True
                except Exception:
                    return True
        except Exception:
            pass
        return False

    def _header_looks_logged_out(self) -> bool:
        """
        True only when the header shows logged-out CTAs and no signed-in chrome.

        Requires Login and/or Register visible with no balance / My Account —
        never treat a greyed Loading betslip alone as signed out.
        """
        try:
            # Positive signed-in signals win even if a stray "Login" string exists.
            if self._header_looks_logged_in():
                return False

            login_visible = False
            try:
                login = self.page.locator(self.selectors.login_button)
                login_visible = login.count() > 0 and login.first.is_visible()
            except Exception:
                login_visible = False

            register_visible = False
            try:
                reg = self.page.get_by_text(
                    re.compile(r"^Register$|^Sign Up$", re.I)
                )
                register_visible = (
                    reg.count() > 0 and reg.first.is_visible()
                )
            except Exception:
                register_visible = False

            return bool(login_visible or register_visible)
        except Exception:
            return False

    def detect_session_wall(self) -> Optional[str]:
        """Return wall kind if signed out / captcha / OTP, else None."""
        # Never classify logout while the slip is still hydrating.
        self.wait_for_betslip_loading(timeout_s=12.0)
        # Balance / My Account while Loading was clearing → stay logged in.
        if self._header_looks_logged_in():
            # Still surface captcha/OTP if those walls are up.
            pass
        else:
            # If still loading after wait, do not invent a logout.
            if self._betslip_is_loading():
                logger.info(
                    "Betslip still Loading after wait; skipping signed-out check"
                )
                return None
        sel = self.selectors
        try:
            if self.page.locator(sel.captcha_wall).count() > 0:
                if self.page.locator(sel.captcha_wall).first.is_visible():
                    return "captcha"
        except Exception:
            pass
        try:
            if self.page.locator(sel.otp_wall).count() > 0:
                if self.page.locator(sel.otp_wall).first.is_visible():
                    return "otp"
        except Exception:
            pass
        # Login/Register CTAs visible while signed-in chrome missing → signed out
        try:
            if self._header_looks_logged_out():
                return "signed_out"
        except Exception:
            pass
        return None

    def assert_session_ok(self) -> None:
        """
        Abort on captcha/OTP/signed-out after the betslip finishes loading.

        On a signed-out signal, reload once and re-check the header before
        declaring LOGOUT. A Loading betslip alone must never count as logout;
        visible balance or My Account always counts as logged in.
        """
        self.wait_for_betslip_loading(timeout_s=12.0)
        if self._header_looks_logged_in() and not self._betslip_is_loading():
            # Fast path: authenticated chrome + slip ready — only captcha/OTP abort.
            wall = None
            sel = self.selectors
            try:
                if self.page.locator(sel.captcha_wall).count() > 0:
                    if self.page.locator(sel.captcha_wall).first.is_visible():
                        wall = "captcha"
            except Exception:
                pass
            if wall is None:
                try:
                    if self.page.locator(sel.otp_wall).count() > 0:
                        if self.page.locator(sel.otp_wall).first.is_visible():
                            wall = "otp"
                except Exception:
                    pass
            if wall is None:
                return
            label = f"session_wall_{wall}"
            self.screenshot(label)
            raise SessionWallError(wall, "Re-authenticate with --login")

        wall = self.detect_session_wall()
        if wall == "signed_out":
            # Never abort logout while balance / My Account is visible.
            if self._header_looks_logged_in():
                logger.info(
                    "Skipping LOGOUT: header balance / My Account still visible"
                )
                return
            logger.warning(
                "Possible signed-out state; reloading once before confirming LOGOUT"
            )
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=20000)
                time.sleep(1.0)
            except Exception as exc:
                logger.debug("Session re-check reload failed: %s", exc)
            self.wait_for_betslip_loading(timeout_s=12.0)
            if self._header_looks_logged_in():
                logger.info("Session restored after reload (balance/My Account)")
                return
            # After reload: confirm logout only from header Login/Register.
            # Still abort on captcha/OTP if those appear.
            wall = None
            sel = self.selectors
            try:
                if self.page.locator(sel.captcha_wall).count() > 0:
                    if self.page.locator(sel.captcha_wall).first.is_visible():
                        wall = "captcha"
            except Exception:
                pass
            if wall is None:
                try:
                    if self.page.locator(sel.otp_wall).count() > 0:
                        if self.page.locator(sel.otp_wall).first.is_visible():
                            wall = "otp"
                except Exception:
                    pass
            if wall is None and self._header_looks_logged_out():
                wall = "signed_out"
        if wall:
            label = "LOGOUT" if wall == "signed_out" else f"session_wall_{wall}"
            self.screenshot(label)
            raise SessionWallError(wall, "Re-authenticate with --login")

    # --- login (manual only) ---

    def login_interactive(self, wait_seconds: int = 300) -> None:
        """
        Open a visible Chromium window so the user signs in manually ONCE.
        Persists cookies/session into user_data_dir. Never captures passwords/OTPs.
        """
        if not self.headed:
            # Force headed for login
            self.stop()
            self.headed = True
            self.start()

        self.goto_tournament()
        logger.info(
            "Sign into SportyBet manually in the opened window. "
            "Waiting up to %ss for balance to appear...",
            wait_seconds,
        )
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            wall = self.detect_session_wall()
            if wall in {"captcha", "otp"}:
                logger.warning("Detected %s wall — complete it manually.", wall)
            # Success: balance visible and login CTA gone/hidden
            try:
                if self.selectors.locate_balance(self.page).count() > 0:
                    bal = self.read_balance_and_bets(navigate=False)
                    if bal.available_ngn >= 0 and wall != "signed_out":
                        # Extra check: prefer seeing a numeric balance
                        if bal.raw_text:
                            logger.info(
                                "Login session detected. Balance text: %s", bal.raw_text
                            )
                            self.screenshot("login_success")
                            return
            except Exception:
                pass
            time.sleep(2)
        self.screenshot("login_timeout")
        raise TimeoutError(
            "Timed out waiting for manual SportyBet login. "
            "Re-run --login and complete sign-in in the browser window."
        )

    # --- balance ---

    @staticmethod
    def is_balance_text_readable(text: str) -> bool:
        """
        True when wallet text looks like a real numeric balance.

        SportyBet's "show balance" eye-off state typically renders masked
        characters (**** / ••••) with no usable digits. Empty or
        non-numeric chrome must not be treated as ₦0.00.
        """
        raw = (text or "").strip()
        if not raw:
            return False
        if re.search(r"[*•●∙·]|x{3,}|\.{3,}", raw, flags=re.I):
            return False
        # Strip currency labels then require at least one digit token.
        cleaned = raw.replace(",", "").replace("₦", "").replace("NGN", "")
        cleaned = re.sub(r"[^\d.]", " ", cleaned)
        nums = re.findall(r"\d+(?:\.\d+)?", cleaned)
        return bool(nums)

    @staticmethod
    def _parse_ngn(text: str) -> float:
        cleaned = text.replace(",", "").replace("₦", "").replace("NGN", "")
        cleaned = re.sub(r"[^\d.]", " ", cleaned)
        nums = re.findall(r"\d+(?:\.\d+)?", cleaned)
        if not nums:
            return 0.0
        return float(nums[0])

    # Unmask hidden balance: bounded attempts and short waits.
    BALANCE_UNMASK_MAX_ATTEMPTS = 2
    BALANCE_UNMASK_WAIT_MS = 700

    @staticmethod
    def is_balance_text_masked(text: str) -> bool:
        """True when wallet text is the eye-off mask (e.g. ``NGN ******``)."""
        raw = (text or "").strip()
        if not raw:
            return False
        return bool(re.search(r"[*•●∙·]|x{3,}|\.{3,}", raw, flags=re.I))

    def _read_balance_raw(self) -> str:
        raw = ""
        loc = self.selectors.locate_balance(self.page)
        if loc.count() > 0:
            raw = loc.first.inner_text(timeout=5000)
        return raw

    def _locate_balance_eye_toggle(self) -> Optional[Any]:
        """
        Find the balance show/hide eye, strictly inside the header balance
        widget. Returns a single-element locator or None.

        Safety: candidates are searched only within a balance wrapper, must
        be the toggle (``#j_toggleBalance`` / ``i.m-icon-toggle``), must not be
        the refresh icon, and must carry no text (so a button labelled
        Cashout / Delete / Place / Book can never match). Ambiguous matches
        (more than one visible candidate in a wrapper) are skipped.
        """
        sel = self.selectors
        forbidden = re.compile(r"cash\s*out|delete|place|book|refresh", re.I)
        for widget_css in sel.balance_widget_css:
            try:
                widgets = self.page.locator(widget_css)
                n_widgets = widgets.count()
            except Exception:
                continue
            for wi in range(min(n_widgets, 3)):
                widget = widgets.nth(wi)
                for eye_css in sel.balance_eye_toggle_css:
                    try:
                        cands = widget.locator(eye_css)
                        visible = [
                            cands.nth(i)
                            for i in range(min(cands.count(), 5))
                            if cands.nth(i).is_visible()
                        ]
                    except Exception:
                        continue
                    if len(visible) != 1:
                        continue
                    el = visible[0]
                    try:
                        info = el.evaluate(
                            """e => ({
                                tag: e.tagName.toLowerCase(),
                                id: e.id || '',
                                cls: (e.getAttribute('class') || ''),
                                text: (e.textContent || '').trim(),
                                label: (e.getAttribute('aria-label') || '') + ' '
                                     + (e.getAttribute('title') || ''),
                                inWrapper: !!e.closest('.m-bablance-wrapper, .m-balance-gift-cluster'),
                                inBetslip: !!e.closest('#betslip, .betslip, .bet-slip, [class*="betslip"], [class*="cashout"], [class*="modal"]'),
                                clickableChild: !!e.querySelector('button, a, input')
                            })"""
                        )
                    except Exception:
                        continue
                    classes = str(info.get("cls", "")).split()
                    if not info.get("inWrapper") or info.get("inBetslip"):
                        continue
                    if info.get("clickableChild"):
                        continue
                    if info.get("id") == "j_refreshBalance" or "m-icon-refresh" in classes:
                        continue
                    if info.get("id") not in ("", "j_toggleBalance"):
                        continue
                    if info.get("id") != "j_toggleBalance" and "m-icon-toggle" not in classes:
                        continue
                    if info.get("tag") not in ("i", "span", "em", "svg"):
                        continue
                    if info.get("text"):
                        continue
                    if forbidden.search(str(info.get("label", ""))):
                        continue
                    return el
        return None

    def _unmask_balance_if_hidden(self, raw: str) -> str:
        """
        If the balance is masked (eye off), click the eye toggle inside the
        balance widget (bounded), re-reading after each click. Returns the
        latest raw text. Never raises; if still masked the caller stays
        fail-closed exactly as before.
        """
        if not self.is_balance_text_masked(raw) or self.is_balance_text_readable(raw):
            return raw
        attempts = 0
        for _ in range(self.BALANCE_UNMASK_MAX_ATTEMPTS):
            # Re-check before every click: the toggle flips state, so never
            # click again once the balance is showing.
            try:
                raw = self._read_balance_raw()
            except Exception:
                pass
            if not self.is_balance_text_masked(raw):
                break
            eye = self._locate_balance_eye_toggle()
            if eye is None:
                logger.warning(
                    "balance hidden; unmask failed (eye toggle not found in balance widget)"
                )
                return raw
            try:
                cls = (eye.get_attribute("class") or "").split()
            except Exception:
                cls = []
            if "on" in cls:
                # Toggle says "shown" but text is masked: state unclear, do
                # not click (a click could hide a balance that is showing).
                logger.warning(
                    "balance hidden; unmask skipped (toggle already marked shown)"
                )
                return raw
            attempts += 1
            try:
                eye.click(timeout=2000)
            except Exception as exc:
                logger.warning(
                    "balance hidden; unmask click failed (%s)", type(exc).__name__
                )
            try:
                self.page.wait_for_timeout(self.BALANCE_UNMASK_WAIT_MS)
            except Exception:
                pass
            try:
                raw = self._read_balance_raw()
            except Exception:
                pass
            if self.is_balance_text_readable(raw):
                logger.info(
                    "SportyBet balance was hidden; unmasked via eye toggle (attempt %s)",
                    attempts,
                )
                return raw
        if not self.is_balance_text_readable(raw):
            logger.warning("balance hidden; unmask failed")
        return raw

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        """
        Read wallet balance + open-bets count.

        By default navigates to the TT Elite URL first — a fresh persistent
        context opens on about:blank, where balance nodes never exist.

        When the balance node is masked/hidden, ``readable`` is False and
        ``available_ngn`` may be 0.0 — callers must not treat that as a
        successful observation.
        """
        if navigate:
            self.goto_tournament()
        self.assert_session_ok()
        raw = self._read_balance_raw()
        if not self.is_balance_text_readable(raw):
            raw = self._unmask_balance_if_hidden(raw)
        readable = self.is_balance_text_readable(raw)
        available = self._parse_ngn(raw) if readable else 0.0
        # Open bets count is best-effort SportyBet chrome scrape (often has
        # no digit on the tournament page — prefer ledger open tickets in
        # status/summary APIs).
        open_bets = 0
        try:
            open_loc = self.page.locator(self.selectors.open_bets)
            if open_loc.count() > 0:
                t = open_loc.first.inner_text(timeout=2000)
                m = re.search(r"(\d+)", t)
                if m:
                    open_bets = int(m.group(1))
        except Exception:
            pass
        return BalanceSnapshot(
            available_ngn=available,
            open_bets=open_bets,
            raw_text=raw,
            readable=readable,
        )

    # --- scrape ---

    def _read_distinct_odds_values(
        self, odds_btns, *, limit: int = 8
    ) -> list[float]:
        """
        Read numeric odds, skipping consecutive duplicates from nested DOM
        (e.g. ``div.m-outcome`` + inner ``span.m-outcome-odds`` both matching).
        """
        values: list[float] = []
        for j in range(min(odds_btns.count(), limit)):
            try:
                btn_txt = odds_btns.nth(j).inner_text(timeout=2000)
                nums = re.findall(r"\d+(?:\.\d+)?", btn_txt.replace(",", ""))
                if not nums:
                    continue
                val = float(nums[0])
                if values and abs(values[-1] - val) < 1e-9:
                    continue
                values.append(val)
            except Exception:
                continue
            if len(values) >= 2:
                break
        return values

    def _outcome_buttons(self, row):
        """
        Locator for the two Winner outcomes (Home then Away).

        Prefer container/button selectors that do not double-count nested odd
        spans. Fall back to the shared ``odds_button`` selector.
        """
        for sel in (
            "button[class*='odd']",
            "div.m-outcome",
            ".m-outcome",
            self.selectors.odds_button,
        ):
            loc = row.locator(sel)
            try:
                if loc.count() >= 2:
                    return loc
            except Exception:
                continue
        return row.locator(self.selectors.odds_button)

    def _extract_two_winner_odds(
        self, row
    ) -> tuple[Optional[float], Optional[float]]:
        """Read the two distinct Winner outcome buttons (Home=0, Away=1)."""
        for sel in (
            "button[class*='odd']",
            "div.m-outcome",
            ".m-outcome",
            self.selectors.odds_button,
        ):
            odds_btns = row.locator(sel)
            try:
                if odds_btns.count() < 2:
                    continue
            except Exception:
                continue
            values = self._read_distinct_odds_values(odds_btns)
            if len(values) >= 2:
                return values[0], values[1]
        return None, None

    def scrape_upcoming_matches(self) -> list[MatchCandidate]:
        """
        Scrape each configured tournament URL separately and merge candidates.

        Per-tournament navigation keeps ``tournament_id`` / ``tournament_name``
        reliable (combined SportyBet URLs do not expose which series a row is).
        """
        self.assert_session_ok()
        refs = tournament_refs(self._configured_tournament_ids())
        merged: list[MatchCandidate] = []
        seen: set[tuple[str, int]] = set()
        for ref in refs:
            logger.info(
                "Scraping %s (%s)", ref.tournament_name, ref.tournament_id
            )
            batch = self._scrape_tournament_listing(
                url=ref.url,
                tournament_id=ref.tournament_id,
                tournament_name=ref.tournament_name,
            )
            for cand in batch:
                key = (
                    str(cand.game_id or cand.match_id).strip().lower(),
                    int(cand.side_index),
                )
                if key in seen:
                    continue
                seen.add(key)
                merged.append(cand)
        self.screenshot("scrape_upcoming")
        return merged

    def _scrape_tournament_listing(
        self,
        *,
        url: str,
        tournament_id: str,
        tournament_name: str,
    ) -> list[MatchCandidate]:
        self.goto_tournament(url)
        self.assert_session_ok()

        tid = normalize_tournament_id(tournament_id) or tournament_id
        tname = tournament_name or tournament_name_for(tid)
        candidates: list[MatchCandidate] = []
        rows = self.page.locator(self.selectors.match_row)
        count = min(rows.count(), 80)
        for i in range(count):
            row = rows.nth(i)
            try:
                row_text = row.inner_text(timeout=2000)
                parsed = parse_match_row_text(row_text)

                player_a = ""
                player_b = ""
                start_time: Optional[str] = None
                game_id: Optional[str] = None

                # Prefer structured DOM nodes when they yield two *distinct* names
                names = row.locator(self.selectors.team_name)
                if names.count() >= 2:
                    raw_a = _clean_player_name(names.nth(0).inner_text(timeout=2000))
                    raw_b = _clean_player_name(names.nth(1).inner_text(timeout=2000))
                    if (
                        raw_a
                        and raw_b
                        and raw_a.lower() != raw_b.lower()
                        and "\n" not in raw_a
                        and "\n" not in raw_b
                    ):
                        player_a, player_b = raw_a, raw_b

                if parsed is not None:
                    start_time = parsed.start_time
                    game_id = parsed.game_id
                    if not player_a or not player_b:
                        player_a, player_b = parsed.player_a, parsed.player_b
                    elif player_a.lower() == player_b.lower():
                        player_a, player_b = parsed.player_a, parsed.player_b

                if not player_a or not player_b or player_a.lower() == player_b.lower():
                    logger.debug(
                        "Skipping row %s: could not parse distinct players from %r",
                        i,
                        (row_text or "")[:120],
                    )
                    continue

                # Kickoff from dedicated node if multiline parser missed it
                if not start_time:
                    tloc = row.locator(self.selectors.kickoff_time)
                    if tloc.count() > 0:
                        raw_t = _clean_player_name(tloc.first.inner_text(timeout=1000))
                        m = re.match(r"^(\d{1,2}:\d{2})", raw_t)
                        if m:
                            start_time = m.group(1)

                odd_a, odd_b = self._extract_two_winner_odds(row)
                if odd_a is None or odd_b is None:
                    if parsed and parsed.odds_a is not None and parsed.odds_b is not None:
                        odd_a, odd_b = parsed.odds_a, parsed.odds_b
                    else:
                        continue

                # Identity: prefer game_id so Home/Away share one fixture key.
                base_id = (
                    f"id:{game_id}"
                    if game_id
                    else f"{player_a}|{player_b}|{start_time or i}".lower()
                )

                candidates.append(
                    MatchCandidate(
                        match_id=base_id + "|a",
                        player_a=player_a,
                        player_b=player_b,
                        selection=player_a,
                        odds=odd_a,
                        start_time=start_time,
                        game_id=game_id,
                        side_index=0,
                        tournament_id=tid,
                        tournament_name=tname,
                    )
                )
                candidates.append(
                    MatchCandidate(
                        match_id=base_id + "|b",
                        player_a=player_a,
                        player_b=player_b,
                        selection=player_b,
                        odds=odd_b,
                        start_time=start_time,
                        game_id=game_id,
                        side_index=1,
                        tournament_id=tid,
                        tournament_name=tname,
                    )
                )
            except Exception as exc:
                logger.debug("Skipping row %s: %s", i, exc)
                continue

        return candidates

    # --- betslip hygiene ---

    def _click_first_visible(self, loc, *, timeout: float = 2500) -> bool:
        """Click the first visible match of ``loc``. Returns True on success."""
        try:
            count = loc.count()
        except Exception:
            return False
        for i in range(min(count, 12)):
            btn = loc.nth(i)
            try:
                if not btn.is_visible():
                    continue
                btn.click(timeout=timeout)
                return True
            except Exception:
                try:
                    btn.click(timeout=timeout, force=True)
                    return True
                except Exception:
                    continue
        return False

    def _dismiss_blocking_overlays(self) -> None:
        """Dismiss cookie/promo/banner overlays that can cover betslip controls."""
        try:
            loc = self.selectors.locate_overlay_dismiss(self.page)
            # Cap clicks so a sticky banner cannot loop forever.
            for _ in range(3):
                if loc.count() == 0:
                    break
                if not self._click_first_visible(loc, timeout=1200):
                    break
                time.sleep(0.2)
        except Exception as exc:
            logger.debug("Overlay dismiss skipped: %s", exc)

    def _ensure_multiple_tab(self) -> None:
        """Switch the betslip to Multiple when Singles/System would hide Book Bet."""
        try:
            tab = self.selectors.locate_multiple_tab(self.page)
            if tab.count() == 0:
                return
            # Already selected tabs often expose aria-selected / active class.
            first = tab.first
            try:
                selected = (
                    first.get_attribute("aria-selected") == "true"
                    or "active" in (first.get_attribute("class") or "").lower()
                )
            except Exception:
                selected = False
            if selected:
                return
            if self._click_first_visible(tab, timeout=2000):
                time.sleep(0.25)
                logger.debug("Switched betslip to Multiple tab")
        except Exception as exc:
            logger.debug("Multiple tab focus skipped: %s", exc)

    def _ensure_betslip_panel_ready(self) -> None:
        """
        Expand the betslip drawer and switch to the Betslip tab when needed.

        SportyBet Nigeria often collapses the slip or leaves Cashout / My Bets
        selected, which hides Remove All / Book Bet / Place Bet.
        """
        self._dismiss_blocking_overlays()

        # Prefer an explicit Betslip tab (vs Cashout / My Bets).
        try:
            tab = self.selectors.locate_betslip_tab(self.page)
            if tab.count() > 0:
                self._click_first_visible(tab, timeout=2000)
                time.sleep(0.2)
        except Exception as exc:
            logger.debug("Betslip tab focus skipped: %s", exc)

        self._ensure_multiple_tab()

        # If Remove All / Book Bet still hidden, try opening the drawer.
        try:
            remove = self.selectors.locate_remove_all(self.page)
            book = self.selectors.locate_book_a_bet(self.page)
            place = self.page.locator(self.selectors.place_bet)
            need_open = True
            for loc in (remove, book, place):
                try:
                    if loc.count() > 0 and loc.first.is_visible():
                        need_open = False
                        break
                except Exception:
                    continue
            if need_open:
                trigger = self.selectors.locate_betslip_trigger(self.page)
                if trigger.count() > 0:
                    self._click_first_visible(trigger, timeout=2000)
                    time.sleep(0.35)
                else:
                    # Fallback: click the count badge / panel chrome.
                    badge = self.selectors.locate_betslip_count(self.page)
                    if badge.count() > 0:
                        self._click_first_visible(badge, timeout=2000)
                        time.sleep(0.35)
                    else:
                        panel = self.page.locator(self.selectors.betslip_panel)
                        if panel.count() > 0:
                            self._click_first_visible(panel, timeout=2000)
                            time.sleep(0.35)
                self._ensure_multiple_tab()
        except Exception as exc:
            logger.debug("Betslip panel expand skipped: %s", exc)

    def _confirm_remove_all_dialog(self) -> bool:
        """Click Yes/OK/Confirm if a Remove All confirmation modal/popover appears."""
        try:
            loc = self.selectors.locate_remove_confirm(self.page)
            if loc.count() == 0:
                return False
            clicked = self._click_first_visible(loc, timeout=2000)
            if clicked:
                time.sleep(0.35)
            return clicked
        except Exception as exc:
            logger.debug("Remove-all confirm skipped: %s", exc)
            return False

    def _accept_changes_locator(self):
        """SportyBet NG: Accept Changes / Accept / Update Selections."""
        return self.page.get_by_text(
            re.compile(r"^Accept Changes$|^Accept$|^Update Selections$", re.I)
        )

    def _odds_change_prompt_visible(self) -> bool:
        """True when an odds-changed Accept control (or similar prompt) is shown."""
        try:
            loc = self._accept_changes_locator()
            if loc.count() > 0:
                try:
                    if loc.first.is_visible():
                        return True
                except Exception:
                    return True
        except Exception:
            pass
        try:
            prompt = self.page.get_by_text(
                re.compile(
                    r"odds?\s+(have\s+)?changed|odds\s+change|price\s+changed|"
                    r"accept\s+changes",
                    re.I,
                )
            )
            if prompt.count() > 0:
                try:
                    return prompt.first.is_visible()
                except Exception:
                    return True
        except Exception:
            pass
        return False

    def _accept_betslip_changes(self) -> bool:
        """Click Accept Changes when Unavailable/suspended/odds-changed rows show it."""
        try:
            loc = self._accept_changes_locator()
            if loc.count() == 0:
                return False
            clicked = self._click_first_visible(loc, timeout=2000)
            if clicked:
                time.sleep(0.35)
                logger.info("Clicked Accept Changes on betslip")
            return clicked
        except Exception as exc:
            logger.debug("Accept Changes skipped: %s", exc)
            return False

    def _validate_slip_bands_for_accept(
        self,
        legs: list[CleanLeg],
        slip_legs: list[dict[str, Any]],
        slip_total: float,
        *,
        min_total_odds: float | None = None,
    ) -> list[str]:
        """
        Accept-Changes gate: every live leg in 1.45–1.99 (hard 2.00+ cap)
        and combined total ≥ min_acca_odds. Does not apply scanned drift here —
        that remains the separate pre-confirm drift check.

        Pass ``min_total_odds`` (e.g. 1.0) for single-leg test placements.
        """
        reasons: list[str] = []
        min_total = (
            float(min_total_odds)
            if min_total_odds is not None
            else float(getattr(self.settings, "min_acca_odds", 3.0) or 3.0)
        )
        expected_by_sel = {
            (leg.selection or "").strip().lower(): leg for leg in legs
        }
        expected_by_id = {leg.match_id: leg for leg in legs}
        for slip in slip_legs:
            odds = float(slip.get("odds") or 0)
            selection = str(slip.get("selection") or "")
            match_id = str(slip.get("match_id") or "")
            expected = expected_by_id.get(match_id) or expected_by_sel.get(
                selection.strip().lower()
            )
            label = selection or (
                expected.selection if expected is not None else "?"
            )
            # Band / hard-cap only (no scanned-drift gate for Accept).
            band_reason = live_odds_rejection_reason(
                odds, self.settings, scanned_odds=None
            )
            if band_reason:
                reasons.append(f"{label}: {band_reason}")
        if float(slip_total or 0) < min_total:
            reasons.append(
                f"total odds {float(slip_total or 0):.2f} < min_acca_odds {min_total:.2f}"
            )
        return reasons

    def try_accept_odds_changes(
        self,
        legs: list[CleanLeg],
        *,
        min_total_odds: float | None = None,
    ) -> tuple[bool, Optional[PlaceResult]]:
        """
        Handle SportyBet odds-changed / Accept Changes during placement.

        Returns ``(accepted, abort)``:
        - ``(False, None)`` — no prompt visible
        - ``(True, None)`` — accepted; caller should continue / retry Place once
        - ``(False, PlaceResult)`` — prompt visible but live odds left the
          allowed band or total < 3.00; abort cleanly (not a success path)

        PR #20 wired Accept Changes into clear_betslip only; this path is for
        book/place.
        """
        if not self._odds_change_prompt_visible():
            return False, None

        slip_legs, slip_total, _slip_stake = self.read_betslip()
        for i, leg in enumerate(legs):
            if i < len(slip_legs):
                slip_legs[i]["match_id"] = leg.match_id
                if not slip_legs[i].get("selection"):
                    slip_legs[i]["selection"] = leg.selection

        reasons = self._validate_slip_bands_for_accept(
            legs,
            slip_legs,
            float(slip_total or 0),
            min_total_odds=min_total_odds,
        )
        if reasons:
            shot = self.save_placement_failure_artifacts("odds_change_reject")
            try:
                self.clear_betslip(require_empty=False)
            except Exception:
                pass
            return False, PlaceResult(
                placed=False,
                aborted=True,
                reason="odds-change abort: live odds no longer placeable",
                screenshot_path=shot,
                drift_reasons=reasons,
                reason_code=REASON_ODDS_DRIFT,
                place_clicked=False,
            )

        if not self._accept_betslip_changes():
            # Prompt text visible but click failed — treat as infra, not accept.
            shot = self.save_placement_failure_artifacts("odds_change_accept_failed")
            return False, PlaceResult(
                placed=False,
                aborted=True,
                reason="Accept Changes visible but could not click",
                screenshot_path=shot,
                reason_code=REASON_INFRA_BUTTON,
                place_clicked=False,
            )

        self.wait_for_betslip_loading(timeout_s=8.0)
        logger.info(
            "Accepted odds changes; legs still inside allowed band "
            "(total=%.2f)",
            float(slip_total or 0),
        )
        return True, None

    def _leg_looks_unavailable(self, leg_locator) -> bool:
        try:
            text = (leg_locator.inner_text(timeout=1000) or "").lower()
        except Exception:
            return False
        return any(
            token in text
            for token in ("unavailable", "suspended", "not available", "accept changes")
        )

    def _betslip_panel(self) -> Any | None:
        """First visible betslip panel locator, or None."""
        try:
            panel = self.page.locator(self.selectors.betslip_panel)
            if panel.count() <= 0:
                return None
            # Prefer a visible panel when several class fragments match.
            for i in range(min(panel.count(), 6)):
                cand = panel.nth(i)
                try:
                    if cand.is_visible():
                        return cand
                except Exception:
                    continue
            return panel.first
        except Exception:
            return None

    def _filter_visible_leg_rows(self, loc: Any) -> list[Any]:
        """Keep only visible rows outside the hidden print section."""
        rows: list[Any] = []
        try:
            n = loc.count()
        except Exception:
            return rows
        for i in range(min(n, 40)):
            row = loc.nth(i)
            try:
                # Exclude #j_betslips_print clones (display:none but still in DOM).
                in_print = row.evaluate(
                    """el => {
                        const print = el.closest(
                          '#j_betslips_print, [id*="betslips_print"]'
                        );
                        if (print) return true;
                        const style = window.getComputedStyle(el);
                        if (style && (style.display === 'none'
                            || style.visibility === 'hidden')) return true;
                        let p = el.parentElement;
                        while (p) {
                          const id = (p.id || '').toLowerCase();
                          if (id.includes('betslips_print')) return true;
                          const ps = window.getComputedStyle(p);
                          if (ps && ps.display === 'none') return true;
                          p = p.parentElement;
                        }
                        return false;
                    }"""
                )
                if in_print:
                    continue
                if not row.is_visible():
                    continue
            except Exception:
                # If evaluate fails, still require is_visible.
                try:
                    if not row.is_visible():
                        continue
                except Exception:
                    continue
            rows.append(row)
        return rows

    def _locate_betslip_leg_rows(self, panel: Any | None = None) -> Any:
        """
        Selection rows scoped to the live betslip panel.

        Prefer ``#j_betslip .m-list .m-item`` and never count hidden
        ``#j_betslips_print .m-bet-item`` clones (they double-count legs and
        trip pre-confirm odds-drift).
        """
        root = panel if panel is not None else self._betslip_panel()
        # Prefer SportyBet NG primary rows.
        for css in self.selectors.betslip_leg_primary_css:
            try:
                target = root.locator(css) if root is not None else self.page.locator(css)
                if target.count() > 0:
                    return target
            except Exception:
                continue
        if root is not None:
            try:
                relative = locate_any(
                    root, css=self.selectors.betslip_leg_relative_css
                )
                if relative.count() > 0:
                    return relative
            except Exception as exc:
                logger.debug("Relative betslip leg locate skipped: %s", exc)
            try:
                scoped = root.locator(self.selectors.betslip_leg)
                if scoped.count() > 0:
                    return scoped
            except Exception:
                pass
        return self.page.locator(self.selectors.betslip_leg)

    def _wait_betslip_count_change(
        self, previous: int, *, timeout_s: float = 2.5
    ) -> int:
        """Poll until the badge/row count differs from ``previous``."""
        deadline = time.time() + max(0.2, timeout_s)
        while time.time() < deadline:
            n = self._betslip_selection_count()
            if n != previous:
                return n
            time.sleep(0.15)
        return self._betslip_selection_count()

    def _click_betslip_row_remove(self, row: Any) -> bool:
        """
        Click the × / trash on one betslip selection row.

        Stays inside ``row`` so market-panel close icons are never clicked.
        """
        try:
            removers = self.selectors.locate_betslip_row_remove(row)
            if removers.count() > 0 and self._click_first_visible(
                removers, timeout=1800
            ):
                return True
        except Exception as exc:
            logger.debug("Row remove CSS skipped: %s", exc)

        # Plain × / x / ✕ text (SportyBet often renders a unicode close glyph).
        try:
            close_txt = row.get_by_text(re.compile(r"^[×x✕✖]$"))
            if close_txt.count() > 0 and self._click_first_visible(
                close_txt, timeout=1500
            ):
                return True
        except Exception as exc:
            logger.debug("Row × text remove skipped: %s", exc)

        # Last-resort: small svg/i icons in the row chrome (not market labels).
        try:
            icons = row.locator("svg, i")
            n = icons.count()
            # Prefer trailing icons (close sits top-right of the row).
            for i in range(n - 1, max(-1, n - 4), -1):
                icon = icons.nth(i)
                try:
                    if not icon.is_visible():
                        continue
                    icon.click(timeout=1200)
                    return True
                except Exception:
                    try:
                        icon.click(timeout=1200, force=True)
                        return True
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("Row icon remove skipped: %s", exc)
        return False

    def _remove_betslip_legs_individually(self, *, max_rounds: int = 12) -> int:
        """
        Click each row's × / trash until the slip is empty or stuck.

        Always scoped to the betslip panel (never the left market panel ×).
        Handles Unavailable / suspended rows via Accept Changes first.
        Re-counts after every click and waits for the badge to update.

        Returns the remaining selection count.
        """
        for _ in range(max_rounds):
            count_before = self._betslip_selection_count()
            if count_before <= 0:
                return 0

            # Stuck Unavailable rows often need Accept Changes before × works.
            self._accept_betslip_changes()
            panel = self._betslip_panel()

            removed = False
            try:
                legs = self._locate_betslip_leg_rows(panel)
                if legs.count() > 0:
                    row = legs.first
                    if self._leg_looks_unavailable(row):
                        self._accept_betslip_changes()
                    if self._click_betslip_row_remove(row):
                        removed = True
            except Exception as exc:
                logger.debug("Per-row betslip remove skipped: %s", exc)

            if not removed and panel is not None:
                # Panel-scoped removers (still never page-wide market ×).
                try:
                    removers = self.selectors.locate_betslip_leg_remove(
                        self.page, root=panel
                    )
                    if removers.count() > 0 and self._click_first_visible(
                        removers, timeout=2000
                    ):
                        removed = True
                except Exception as exc:
                    logger.debug("Panel-scoped leg remove skipped: %s", exc)

            if not removed:
                break

            self._wait_betslip_count_change(count_before)
        return self._betslip_selection_count()

    def _reload_for_betslip_clear(self) -> None:
        """Reload current page (or tournament) then re-open the betslip panel."""
        try:
            self.page.reload(wait_until="domcontentloaded")
            time.sleep(1.0)
        except Exception as exc:
            logger.info("Betslip clear reload failed (%s); trying tournament", exc)
            try:
                self.goto_tournament()
            except Exception as exc2:
                logger.warning("Tournament re-nav after clear reload failed: %s", exc2)
        try:
            self._close_booking_modal()
            self._ensure_betslip_panel_ready()
        except Exception as exc:
            logger.debug("Post-reload betslip prepare skipped: %s", exc)

    def _remove_all_visible(self) -> bool:
        """True when a Remove All / Clear All control is visible in the slip."""
        try:
            loc = self.selectors.locate_remove_all(self.page)
            if loc.count() <= 0:
                return False
            for i in range(min(loc.count(), 6)):
                try:
                    if loc.nth(i).is_visible():
                        return True
                except Exception:
                    continue
        except Exception:
            return False
        return False

    def clear_betslip(self, *, require_empty: bool = True) -> int:
        """
        Clear every selection from the SportyBet betslip and verify count == 0.

        Order: Accept Changes → Remove All **only if visible** → per-row ×
        inside the betslip panel (never market-panel close icons) → reload retry.

        Returns the final selection count (0 on success).
        Raises RuntimeError when ``require_empty`` and the slip cannot be cleared.
        """
        self._close_booking_modal()
        self._ensure_betslip_panel_ready()

        before = self._betslip_selection_count()
        if before <= 0:
            return 0

        last_error = ""

        def _clear_rounds(round_label: str) -> int:
            nonlocal last_error
            for attempt in range(3):
                try:
                    self._accept_betslip_changes()
                    self._ensure_betslip_panel_ready()
                    if self._remove_all_visible():
                        loc = self.selectors.locate_remove_all(self.page)
                        if not self._click_first_visible(loc, timeout=3000):
                            last_error = "Remove All present but not clickable"
                        else:
                            time.sleep(0.35)
                            self._confirm_remove_all_dialog()
                            time.sleep(0.35)
                    else:
                        last_error = "Remove All not visible; using per-row ×"
                except Exception as exc:
                    last_error = f"Remove All click failed: {exc}"
                    logger.info(
                        "clear_betslip Remove All attempt %s (%s): %s",
                        attempt + 1,
                        round_label,
                        exc,
                    )

                count = self._betslip_selection_count()
                if count <= 0:
                    logger.info(
                        "Betslip cleared to 0 (was %s) after attempt %s (%s)",
                        before,
                        attempt + 1,
                        round_label,
                    )
                    return 0

                # Primary clear path on modern SportyBet NG (no Remove All UI).
                count = self._remove_betslip_legs_individually()
                if count <= 0:
                    logger.info(
                        "Betslip cleared to 0 via per-row × (was %s) (%s)",
                        before,
                        round_label,
                    )
                    return 0
                last_error = (
                    f"after attempt {attempt + 1} ({round_label}) betslip still has "
                    f"{count} selection(s) (started with {before})"
                )
                logger.warning("clear_betslip incomplete: %s", last_error)
            return self._betslip_selection_count()

        final = _clear_rounds("initial")
        if final <= 0:
            return 0

        # Reload + one more clear cycle for sticky Unavailable rows.
        logger.warning(
            "Betslip still has %s selection(s); reloading page and retrying clear",
            final,
        )
        self._reload_for_betslip_clear()
        final = _clear_rounds("post-reload")
        if final <= 0:
            return 0

        msg = (
            f"Could not clear SportyBet betslip to 0 "
            f"(remaining={final}, started={before}); {last_error}; "
            f"page.url={self._page_url()!r}"
        )
        logger.error(msg)
        try:
            self.save_placement_failure_artifacts("clear_betslip_failed")
        except Exception as exc:
            logger.debug("clear_betslip failure artifacts skipped: %s", exc)
            self.screenshot("clear_betslip_failed")
        if require_empty:
            raise RuntimeError(msg)
        return final

    def _normalize_slip_match_text(self, text: str) -> str:
        return re.sub(r"\s+", " ", (text or "").lower()).strip()

    def _slip_entry_matches_leg(self, slip: dict[str, Any], leg: CleanLeg) -> bool:
        """True when a betslip row refers to the same match/selection as ``leg``."""
        raw = self._normalize_slip_match_text(
            str(slip.get("raw") or slip.get("selection") or "")
        )
        if not raw:
            return False
        sel = self._normalize_slip_match_text(leg.selection or "")
        a = self._normalize_slip_match_text(leg.match.player_a or "")
        b = self._normalize_slip_match_text(leg.match.player_b or "")
        game_id = (leg.match.game_id or "").strip()
        if game_id and re.search(rf"\bid\s*:?\s*{re.escape(game_id)}\b", raw):
            if sel and sel in raw:
                return True
            if a and b and a in raw and b in raw:
                return True
        if sel and sel in raw:
            # Prefer rows that also name the opponent / matchup.
            if (a and a in raw) or (b and b in raw) or (a and b and a in raw and b in raw):
                return True
            # Single-name slip lines (selection-only) still count.
            if a and b:
                # Reject if the other player's name is present without ours.
                other = b if sel == a else a if sel == b else ""
                if other and other in raw and sel not in raw:
                    return False
            return True
        if a and b and a in raw and b in raw:
            side = self._leg_side_index(leg)
            if side == 1 and ("away" in raw or b in raw):
                return True
            if side == 0 and ("home" in raw or a in raw):
                return True
        return False

    def betslip_already_has_legs(self, legs: Sequence[CleanLeg]) -> bool:
        """
        True when the open slip already contains exactly these selections.

        Used to skip clear + re-click when a prior attempt left the target leg
        (e.g. Test Single leftover Baron, Mariusz).
        """
        if not legs:
            return False
        try:
            self._ensure_betslip_panel_ready()
        except Exception:
            pass
        slip_legs, _, _ = self.read_betslip()
        if len(slip_legs) != len(legs):
            # Badge may count when row parse failed — fall back to badge only
            # when lengths already disagree.
            badge = self._betslip_selection_count()
            if badge != len(legs):
                return False
            if not slip_legs:
                return False
        remaining = list(slip_legs)
        for leg in legs:
            found_i: int | None = None
            for i, slip in enumerate(remaining):
                if self._slip_entry_matches_leg(slip, leg):
                    found_i = i
                    break
            if found_i is None:
                return False
            remaining.pop(found_i)
        return True

    def _prepare_betslip_for_legs(self, legs: list[CleanLeg]) -> bool:
        """
        Ensure the slip is ready for ``legs``.

        Returns True when existing selections were reused (no clear/re-add).

        Mixed-tournament accas add each leg from its own listing. If navigation
        clears the betslip, fall back to the combined listing URL and re-add.
        """
        if self.betslip_already_has_legs(legs):
            logger.info(
                "Betslip already has intended selection(s) (%s); "
                "skipping clear/re-add",
                len(legs),
            )
            return True
        self.clear_betslip(require_empty=True)
        tids = {
            normalize_tournament_id(
                getattr(getattr(leg, "match", None), "tournament_id", "") or ""
            )
            for leg in legs
        }
        tids.discard("")
        mixed = len(tids) > 1
        for i, leg in enumerate(legs):
            before = self._betslip_selection_count()
            self._click_selection(leg)
            time.sleep(0.3)
            self.wait_for_betslip_loading(timeout_s=10.0)
            after = self._betslip_selection_count()
            if mixed and i > 0 and after < before + 1:
                logger.warning(
                    "Betslip lost selections after navigating for mixed acca "
                    "(before=%s after=%s); falling back to combined listing",
                    before,
                    after,
                )
                self._readd_legs_via_combined_listing(legs)
                return False
        return False

    def _readd_legs_via_combined_listing(self, legs: Sequence[CleanLeg]) -> None:
        """Clear slip, open combined tournament page, re-add every leg."""
        ids = self._configured_tournament_ids()
        combined = combined_listing_url(ids)
        self.clear_betslip(require_empty=True)
        self.goto_tournament(combined)
        for leg in legs:
            # Already on combined page containing each tid — skip force-nav.
            self._click_selection(leg, allow_cross_tournament_fallback=True)
            time.sleep(0.3)
            self.wait_for_betslip_loading(timeout_s=10.0)

    def _booking_code_modal_visible(self) -> bool:
        """True when the Booking Code popup is still overlaying the page."""
        try:
            modal = self.selectors.locate_booking_modal(self.page)
            for i in range(min(modal.count(), 6)):
                try:
                    if modal.nth(i).is_visible():
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        # Fallback: Booking Code label + 6-char code chrome without panel click.
        try:
            label = self.page.get_by_text(
                re.compile(r"^Booking Code$|^Your Code$", re.I)
            )
            if label.count() > 0 and label.first.is_visible():
                return True
        except Exception:
            pass
        return False

    def _click_booking_modal_close_once(self) -> bool:
        """One dismiss attempt: modal × / Close / OK, else Escape."""
        modal = None
        try:
            modals = self.selectors.locate_booking_modal(self.page)
            for i in range(min(modals.count(), 4)):
                cand = modals.nth(i)
                try:
                    if cand.is_visible():
                        modal = cand
                        break
                except Exception:
                    continue
        except Exception:
            modal = None

        # Prefer close controls scoped inside the booking modal.
        if modal is not None:
            try:
                scoped = self.selectors.locate_booking_modal_close(
                    self.page, root=modal
                )
                if self._click_first_visible(scoped, timeout=1800):
                    return True
            except Exception as exc:
                logger.debug("Scoped booking-modal close skipped: %s", exc)
            try:
                x_btn = modal.get_by_text(re.compile(r"^[×x✕✖]$"))
                if self._click_first_visible(x_btn, timeout=1200):
                    return True
            except Exception:
                pass
            try:
                icons = modal.locator(
                    "[class*='close'], [class*='icon-close'], "
                    "button[aria-label*='close' i], svg"
                )
                if self._click_first_visible(icons, timeout=1200):
                    return True
            except Exception:
                pass

        try:
            loc = self.selectors.locate_booking_modal_close(self.page)
            if self._click_first_visible(loc, timeout=2000):
                return True
        except Exception as exc:
            logger.debug("Booking modal close via selector skipped: %s", exc)

        # Text fallback — avoid bare × which collides with betslip leg removes.
        try:
            close_txt = self.page.get_by_text(
                re.compile(r"^Close$|^OK$|^Done$|^Got it$", re.I)
            )
            if self._click_first_visible(close_txt, timeout=1500):
                return True
        except Exception as exc:
            logger.debug("Booking modal text close skipped: %s", exc)

        try:
            self.page.keyboard.press("Escape")
            return True
        except Exception:
            return False

    def _close_booking_modal(
        self,
        *,
        wait_for_stake: bool = False,
        timeout_s: float = 8.0,
    ) -> bool:
        """
        Dismiss the Booking Code modal if open.

        Retries Close/×/OK then Escape until the modal is gone. When
        ``wait_for_stake`` is True, also waits until the betslip stake input
        is visible again (modal no longer blocking Place Bet).
        """
        deadline = time.time() + max(1.0, float(timeout_s))
        while time.time() < deadline:
            if self._booking_code_modal_visible():
                self._click_booking_modal_close_once()
                time.sleep(0.25)
                continue

            if not wait_for_stake:
                return True
            # Modal gone — ensure stake field is interactable.
            try:
                sloc = self._locate_stake_input()
                if sloc is not None and sloc.count() > 0:
                    try:
                        if sloc.first.is_visible():
                            return True
                    except Exception:
                        return True
            except Exception:
                pass
            time.sleep(0.2)

        gone = not self._booking_code_modal_visible()
        if not gone:
            logger.warning(
                "Booking Code modal still visible after %.1fs dismiss attempts",
                timeout_s,
            )
            return False
        if wait_for_stake:
            try:
                sloc = self._locate_stake_input()
                if sloc is not None and sloc.count() > 0 and sloc.first.is_visible():
                    return True
            except Exception:
                pass
            logger.warning(
                "Booking modal closed but stake input not visible after %.1fs",
                timeout_s,
            )
            return False
        return True

    def _betslip_selection_count(self) -> int:
        """Best-effort count of selections currently in the betslip."""
        try:
            legs = self._locate_betslip_leg_rows()
            visible = self._filter_visible_leg_rows(legs)
            if visible:
                return len(visible)
        except Exception:
            pass
        try:
            badge = self.selectors.locate_betslip_count(self.page)
            if badge.count() > 0:
                raw = badge.first.inner_text(timeout=1000)
                nums = re.findall(r"\d+", raw or "")
                if nums:
                    return int(nums[0])
        except Exception:
            pass
        return 0

    def _locate_book_a_bet(self, *, timeout_ms: float = 6_000):
        """
        Resolve the Book Bet / Book a Bet control after preparing the betslip.

        Scrolls the slip into view and waits until a matching control is
        visible (and ideally enabled). Never returns the Place Bet button.
        """
        self._dismiss_blocking_overlays()
        self._ensure_betslip_panel_ready()
        try:
            panel = self.page.locator(self.selectors.betslip_panel)
            if panel.count() > 0:
                panel.first.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass

        loc = self.selectors.locate_book_a_bet(self.page)
        deadline = time.time() + max(0.5, timeout_ms / 1000.0)
        while time.time() < deadline:
            try:
                if loc.count() > 0:
                    first = loc.first
                    if first.is_visible():
                        try:
                            enabled = first.is_enabled()
                        except Exception:
                            enabled = True
                        if enabled:
                            return loc
                        # Visible but disabled — still return; caller may force-click.
                        return loc
            except Exception:
                pass
            time.sleep(0.25)
            # Re-prepare in case a promo re-covered the slip mid-wait.
            try:
                self._dismiss_blocking_overlays()
                self._ensure_multiple_tab()
            except Exception:
                pass
            loc = self.selectors.locate_book_a_bet(self.page)
        return loc

    def _locate_place_bet(self):
        """Resolve Place Bet after ensuring the betslip panel is visible."""
        self._ensure_betslip_panel_ready()
        try:
            loc = self.selectors.locate_place_bet(self.page)
            if loc.count() > 0:
                return loc
        except Exception:
            pass
        place = self.page.locator(self.selectors.place_bet)
        if place.count() == 0:
            place = self.page.locator(
                "button[data-op='desktop-betslip-place-bet-button']"
            )
        return place

    def _locate_confirm_bet(self):
        """Resolve the Confirm button on the 'About to pay' overlay."""
        try:
            loc = self.selectors.locate_confirm_bet(self.page)
            if loc.count() > 0:
                return loc
        except Exception:
            pass
        return self.page.locator(self.selectors.confirm_bet)

    def _row_matches_leg(self, row_text: str, leg: CleanLeg) -> bool:
        text = (row_text or "").lower()
        game_id = leg.match.game_id
        if game_id:
            # SportyBet renders ``ID: 13905`` with possible whitespace/newlines.
            if re.search(
                rf"id\s*:\s*{re.escape(str(game_id))}\b",
                text,
                re.I,
            ):
                return True
        # Fall back to both player names present
        a = (leg.match.player_a or "").lower()
        b = (leg.match.player_b or "").lower()
        if a and b and a in text and b in text:
            return True
        return False

    def _leg_side_index(self, leg: CleanLeg) -> int:
        """Resolve Winner side: 0 = player_a (Home), 1 = player_b (Away)."""
        side = int(getattr(leg.match, "side_index", 0) or 0)
        sel = (leg.selection or "").lower()
        if sel and sel == (leg.match.player_b or "").lower():
            return 1
        if sel and sel == (leg.match.player_a or "").lower():
            return 0
        return 0 if side <= 0 else 1

    def _outcome_button_is_clickable(self, btn) -> bool:
        """Skip locked / disabled Winner cells."""
        try:
            if btn.is_disabled():
                return False
        except Exception:
            pass
        try:
            cls = (btn.get_attribute("class") or "").lower()
            aria = (btn.get_attribute("aria-disabled") or "").lower()
            if aria in {"true", "1"}:
                return False
            if any(
                token in cls
                for token in (
                    "locked",
                    "disabled",
                    "suspend",
                    "unavailable",
                    "is-lock",
                    "m-lock",
                    "closed",
                )
            ):
                return False
        except Exception:
            pass
        try:
            # Padlock / lock icon inside the outcome cell.
            lock_icon = btn.locator(
                "[class*='lock'], [class*='Lock'], "
                "svg[class*='lock'], i[class*='lock'], "
                "[data-icon*='lock' i], [aria-label*='lock' i]"
            )
            if lock_icon.count() > 0:
                return False
        except Exception:
            pass
        try:
            if not btn.is_visible():
                return False
        except Exception:
            pass
        return True

    def _row_looks_locked(self, row) -> bool:
        """
        True when a matched match row has locked/suspended Winner cells.

        Detects padlock icons, locked/disabled/suspended classes, and greyed
        outcome cells with zero clickable odds buttons.
        """
        try:
            html = (row.evaluate("el => el.outerHTML") or "").lower()
        except Exception:
            try:
                html = (row.inner_html(timeout=1000) or "").lower()
            except Exception:
                html = ""
        lock_tokens = (
            "icon-lock",
            "icon_lock",
            "padlock",
            "m-lock",
            "is-locked",
            "is-lock",
            "locked",
            "suspend",
            "unavailable",
            "data-icon=\"lock\"",
            "aria-label=\"lock",
            "aria-label='lock",
        )
        has_lock_marker = any(token in html for token in lock_tokens)
        clickable = self._collect_clickable_outcomes(row)
        if len(clickable) == 0 and has_lock_marker:
            return True
        if len(clickable) == 0:
            # All outcome nodes disabled / greyed even without an explicit icon.
            try:
                outcomes = self._outcome_buttons(row)
                total = outcomes.count()
            except Exception:
                total = 0
            if total >= 2:
                disabled_n = 0
                for j in range(min(total, 6)):
                    btn = outcomes.nth(j)
                    if not self._outcome_button_is_clickable(btn):
                        disabled_n += 1
                if disabled_n >= 2:
                    return True
        return False

    def _assert_leg_far_enough_from_kickoff(self, leg: CleanLeg) -> None:
        """Re-check kickoff buffer immediately before clicking a leg."""
        min_minutes = int(
            getattr(self.settings, "min_minutes_to_start_for_placement", 2) or 0
        )
        if match_too_close_to_start(
            getattr(leg.match, "start_time", None),
            min_minutes=min_minutes,
            settings=self.settings,
        ):
            raise LegLockedError(
                leg,
                (
                    f"start_time={getattr(leg.match, 'start_time', None)!r} "
                    f"within {min_minutes}-minute placement buffer"
                ),
                reason_code=REASON_TOO_CLOSE,
            )

    def _collect_clickable_outcomes(self, row) -> list[tuple[int, Any, float]]:
        """
        Return ``[(locator_index, btn, odds_value), ...]`` for distinct Winner
        outcomes inside ``row``, using the same container preference order as
        ``scrape_upcoming_matches`` / ``_outcome_buttons``.
        """
        odds_btns = self._outcome_buttons(row)
        collected: list[tuple[int, Any, float]] = []
        prev_val: Optional[float] = None
        try:
            total = odds_btns.count()
        except Exception:
            return collected
        for j in range(min(total, 8)):
            btn = odds_btns.nth(j)
            try:
                if not self._outcome_button_is_clickable(btn):
                    continue
                btn_txt = btn.inner_text(timeout=1000)
                nums = re.findall(r"\d+(?:\.\d+)?", btn_txt.replace(",", ""))
                if not nums:
                    continue
                val = float(nums[0])
                # Nested ``m-outcome-odds`` spans duplicate the parent value.
                if prev_val is not None and abs(prev_val - val) < 1e-9:
                    continue
                collected.append((j, btn, val))
                prev_val = val
            except Exception:
                continue
            if len(collected) >= 2:
                break
        return collected

    def _button_looks_selected(self, btn) -> bool:
        try:
            cls = (btn.get_attribute("class") or "").lower()
            aria = (btn.get_attribute("aria-pressed") or "").lower()
            if aria in {"true", "1"}:
                return True
            return any(
                token in cls for token in ("selected", "active", "checked", "is-active")
            )
        except Exception:
            return False

    def _try_click_selection_on_current_page(
        self, leg: CleanLeg
    ) -> dict[str, Any]:
        """
        Attempt to click ``leg`` on the current listing page.

        Returns a dict with ``status`` in:
        ``ok`` | ``row_not_found`` | ``locked`` | ``click_failed``
        plus diagnostic fields. Raises ``RuntimeError`` only for live-odds
        band rejection (non-recoverable by changing listing page).
        """
        side = self._leg_side_index(leg)
        before_count = self._betslip_selection_count()

        rows = self.page.locator(self.selectors.match_row)
        try:
            row_count = rows.count()
        except Exception:
            row_count = 0

        found_row = False
        odds_found = 0
        last_click_error: Optional[str] = None
        matched_row: Any = None
        locked_matched = False

        for i in range(min(row_count, 80)):
            row = rows.nth(i)
            try:
                text = row.inner_text(timeout=1500)
            except Exception as exc:
                last_click_error = f"row[{i}] inner_text: {exc}"
                continue
            if not self._row_matches_leg(text, leg):
                continue
            found_row = True
            matched_row = row
            try:
                row.scroll_into_view_if_needed(timeout=3000)
            except Exception as exc:
                logger.debug("scroll_into_view_if_needed failed: %s", exc)

            outcomes = self._collect_clickable_outcomes(row)
            odds_found = len(outcomes)
            if odds_found < 2:
                if self._row_looks_locked(row):
                    locked_matched = True
                    last_click_error = (
                        f"row matched game_id={leg.match.game_id!r} but Winner "
                        f"cells are locked/padlocked (clickable={odds_found})"
                    )
                    break
                last_click_error = (
                    f"row matched game_id={leg.match.game_id!r} but only "
                    f"{odds_found} clickable odds button(s)"
                )
                continue

            # side_index is authoritative for *which* Winner button — but live
            # price must still clear Bukola bands / drift before we click.
            target_idx = side if 0 <= side < len(outcomes) else 0
            _j, btn, live_odds = outcomes[target_idx]
            band_reason = live_odds_rejection_reason(
                float(live_odds),
                self.settings,
                scanned_odds=leg.odds,
            )
            if band_reason:
                self.save_placement_failure_artifacts(
                    "place_odds_band_reject", matched_row=row
                )
                raise RuntimeError(
                    f"Live odds re-validation failed for {leg.selection} "
                    f"@ scanned {leg.odds:.2f} → live {float(live_odds):.2f} "
                    f"(game_id={leg.match.game_id}): {band_reason}"
                )
            try:
                btn.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            try:
                btn.click(timeout=3000)
            except Exception as exc:
                last_click_error = f"click failed (live_odds={live_odds}): {exc}"
                # Force-click fallback for stubborn overlays
                try:
                    btn.click(timeout=3000, force=True)
                except Exception as exc2:
                    last_click_error = (
                        f"force click failed (live_odds={live_odds}): {exc2}"
                    )
                    continue

            # Prefer betslip-count growth. Selected/active alone is insufficient when
            # stale legs already occupy the slip (count can stay flat).
            verified = False
            after_count = before_count
            looked_selected = False
            for _ in range(8):
                time.sleep(0.25)
                after_count = self._betslip_selection_count()
                looked_selected = self._button_looks_selected(btn)
                if after_count > before_count:
                    verified = True
                    break
                # Only accept selected-state when the slip was empty before click
                # (count locator can lag on the first leg). Never accept selected
                # alone when stale legs already occupy the slip.
                if looked_selected and before_count == 0:
                    verified = True
                    break
            if verified:
                if abs(live_odds - leg.odds) >= 0.02:
                    logger.info(
                        "Clicked side_index=%s for game_id=%s despite odds tick "
                        "%.2f → %.2f (still inside allowed bands)",
                        side,
                        leg.match.game_id,
                        leg.odds,
                        live_odds,
                    )
                return {
                    "status": "ok",
                    "found_row": True,
                    "odds_found": odds_found,
                    "row_count": row_count,
                    "matched_row": matched_row,
                    "side": side,
                    "last_click_error": None,
                }
            # Click appeared to land but slip did not update — treat as failure
            # and keep searching (rare duplicate ID rows).
            last_click_error = (
                f"clicked side_index={side} live_odds={live_odds} but betslip "
                f"count stayed {after_count} (was {before_count}) and button "
                f"{'marked' if looked_selected else 'not marked'} selected"
            )

        status = "row_not_found"
        if locked_matched or (found_row and odds_found == 0):
            if locked_matched or (
                matched_row is not None and self._row_looks_locked(matched_row)
            ):
                status = "locked"
            else:
                status = "click_failed"
        elif found_row:
            status = "click_failed"

        return {
            "status": status,
            "found_row": found_row,
            "odds_found": odds_found,
            "row_count": row_count,
            "matched_row": matched_row,
            "side": side,
            "last_click_error": last_click_error,
            "locked_matched": locked_matched,
        }

    def _click_selection(
        self,
        leg: CleanLeg,
        *,
        allow_cross_tournament_fallback: bool = True,
    ) -> None:
        """
        Click the exact Winner outcome button for this leg.

        Navigates to ``leg.match.tournament_id`` first (skipped when already on
        that listing / combined page). If the row is missing, searches the other
        configured tournament pages and the combined listing before failing.

        Locked / padlocked rows raise ``LegLockedError``. Kickoff buffer is
        re-checked immediately before click.
        """
        self._assert_leg_far_enough_from_kickoff(leg)

        urls = self._listing_urls_for_leg(leg)
        primary = urls[0] if urls else self.tt_elite_url
        tried: list[str] = []
        last_result: dict[str, Any] = {
            "status": "row_not_found",
            "found_row": False,
            "odds_found": 0,
            "row_count": 0,
            "matched_row": None,
            "side": self._leg_side_index(leg),
            "last_click_error": None,
        }

        # Prefer current page when it already contains the leg's tournament id
        # (or we are recovering on the combined listing).
        tid = normalize_tournament_id(
            getattr(getattr(leg, "match", None), "tournament_id", "") or ""
        )
        if tid and self._is_on_tournament_page(tid):
            tried.append(self._page_url() or primary)
            last_result = self._try_click_selection_on_current_page(leg)
            if last_result["status"] == "ok":
                return
            if last_result["status"] == "locked":
                detail = self._format_click_failure_detail(
                    leg, last_result, tried_urls=tried
                )
                self.save_placement_failure_artifacts(
                    "leg_locked", matched_row=last_result.get("matched_row")
                )
                raise LegLockedError(
                    leg, detail, reason_code=REASON_LEG_LOCKED
                )
        else:
            self.goto_tournament(primary)
            tried.append(primary)
            last_result = self._try_click_selection_on_current_page(leg)
            if last_result["status"] == "ok":
                return
            if last_result["status"] == "locked":
                detail = self._format_click_failure_detail(
                    leg, last_result, tried_urls=tried
                )
                self.save_placement_failure_artifacts(
                    "leg_locked", matched_row=last_result.get("matched_row")
                )
                raise LegLockedError(
                    leg, detail, reason_code=REASON_LEG_LOCKED
                )

        if not allow_cross_tournament_fallback:
            detail = self._format_click_failure_detail(
                leg, last_result, tried_urls=tried
            )
            self.save_placement_failure_artifacts(
                "place_click_failed", matched_row=last_result.get("matched_row")
            )
            raise RuntimeError(detail)

        # Row missing (or click failed) on the primary listing — search others.
        for url in urls[1:]:
            if any(self._url_contains_path(url, t) for t in tried):
                continue
            logger.info(
                "Selection row not found for game_id=%s on current page; "
                "trying listing %s",
                getattr(leg.match, "game_id", None),
                url,
            )
            self.goto_tournament(url)
            tried.append(url)
            last_result = self._try_click_selection_on_current_page(leg)
            if last_result["status"] == "ok":
                return
            if last_result["status"] == "locked":
                detail = self._format_click_failure_detail(
                    leg, last_result, tried_urls=tried
                )
                self.save_placement_failure_artifacts(
                    "leg_locked", matched_row=last_result.get("matched_row")
                )
                raise LegLockedError(
                    leg, detail, reason_code=REASON_LEG_LOCKED
                )

        detail = self._format_click_failure_detail(
            leg, last_result, tried_urls=tried
        )
        self.save_placement_failure_artifacts(
            "place_click_failed", matched_row=last_result.get("matched_row")
        )
        raise RuntimeError(detail)

    def _format_click_failure_detail(
        self,
        leg: CleanLeg,
        result: Mapping[str, Any],
        *,
        tried_urls: Sequence[str],
    ) -> str:
        page_url = self._page_url() or "<unknown>"
        found_row = bool(result.get("found_row"))
        detail = (
            f"Could not click selection for {leg.selection} @ {leg.odds}"
            + (f" (game_id={leg.match.game_id})" if leg.match.game_id else "")
            + f"; page.url={page_url!r}"
            + f"; row_found={found_row}"
            + f"; odds_buttons_in_row={result.get('odds_found', 0)}"
            + f"; match_rows_on_page={result.get('row_count', 0)}"
            + f"; side_index={result.get('side', self._leg_side_index(leg))}"
        )
        if tried_urls:
            detail += f"; tried_urls={list(tried_urls)!r}"
        last_click_error = result.get("last_click_error")
        if last_click_error:
            detail += f"; last_error={last_click_error}"
        return detail

    def read_betslip(self) -> tuple[list[dict[str, Any]], float, float]:
        """
        Return (legs, total_odds, stake).

        Counts only **visible** ``.m-list .m-item`` rows inside the live
        betslip (``#j_betslip``). Hidden ``#j_betslips_print`` clones are
        excluded — matching them previously double-counted legs and caused
        false pre-confirm odds-drift aborts.
        """
        legs: list[dict[str, Any]] = []
        items = self._locate_betslip_leg_rows()
        visible_rows = self._filter_visible_leg_rows(items)
        for item in visible_rows:
            try:
                text = item.inner_text(timeout=2000)
                odds = 0.0
                # Prefer SportyBet NG odds node.
                try:
                    odds_node = item.locator(self.selectors.betslip_odds)
                    if odds_node.count() > 0:
                        odds_txt = odds_node.first.inner_text(timeout=800)
                        odds_m = re.findall(
                            r"\d+\.\d+", (odds_txt or "").replace(",", "")
                        )
                        if odds_m:
                            odds = float(odds_m[-1])
                except Exception:
                    pass
                if not odds:
                    odds_m = re.findall(r"\d+\.\d+", (text or "").replace(",", ""))
                    odds = float(odds_m[-1]) if odds_m else 0.0

                selection = ""
                try:
                    team = item.locator(self.selectors.betslip_leg_team)
                    if team.count() > 0:
                        selection = (team.first.inner_text(timeout=800) or "").strip()
                except Exception:
                    selection = ""
                if not selection:
                    for line in (text or "").splitlines():
                        cleaned = line.strip()
                        if not cleaned:
                            continue
                        low = cleaned.lower()
                        if low in {
                            "home",
                            "away",
                            "winner",
                            "1",
                            "2",
                            "x",
                            "about to pay",
                        }:
                            continue
                        if _ODDS_ONLY_RE.match(cleaned.replace(",", "")):
                            continue
                        selection = cleaned
                        if " v " in low or "," in cleaned:
                            break
                if not selection and text:
                    selection = text.splitlines()[0].strip()
                legs.append(
                    {
                        "match_id": "",  # filled by caller if needed
                        "selection": selection,
                        "odds": odds,
                        "raw": text,
                    }
                )
            except Exception:
                continue

        total_odds = 1.0
        for leg in legs:
            total_odds *= float(leg["odds"]) or 1.0
        # Try dedicated total odds / potential-win-derived product fallback.
        try:
            tloc = self.page.locator(self.selectors.betslip_total_odds)
            if tloc.count() > 0:
                t = tloc.first.inner_text(timeout=2000)
                nums = re.findall(r"\d+(?:\.\d+)?", t.replace(",", ""))
                if nums:
                    total_odds = float(nums[-1])
        except Exception:
            pass

        stake = 0.0
        try:
            sloc = self._locate_stake_input()
            if sloc is not None and sloc.count() > 0:
                val = sloc.first.input_value(timeout=2000)
                stake = float(re.sub(r"[^\d.]", "", val) or 0)
        except Exception:
            pass
        # Confirm overlay "About to pay NGN 600.00" as stake fallback.
        if stake <= 0:
            try:
                money = self.page.locator(self.selectors.confirm_money)
                if money.count() > 0 and money.first.is_visible():
                    raw = money.first.inner_text(timeout=800) or ""
                    nums = re.findall(r"\d+(?:\.\d+)?", raw.replace(",", ""))
                    if nums:
                        stake = float(nums[-1])
            except Exception:
                pass

        return legs, round(total_odds, 4), stake

    def _locate_stake_input(self) -> Any | None:
        """Stake field scoped to the betslip panel when possible."""
        try:
            self._ensure_betslip_panel_ready()
        except Exception:
            pass
        panel = self._betslip_panel()
        try:
            if panel is not None:
                loc = self.selectors.locate_stake_input(self.page, root=panel)
                if loc.count() > 0:
                    return loc
                # Direct CSS fallback on the panel (comma list).
                loc2 = panel.locator(self.selectors.stake_input)
                if loc2.count() > 0:
                    return loc2
        except Exception as exc:
            logger.debug("Panel-scoped stake locate skipped: %s", exc)
        try:
            loc = self.selectors.locate_stake_input(self.page)
            if loc.count() > 0:
                return loc
        except Exception:
            pass
        try:
            loc = self.page.locator(self.selectors.stake_input)
            if loc.count() > 0:
                return loc
        except Exception:
            pass
        return None

    def _stake_error_text(self) -> str:
        """Visible ``.m-error-tips`` text under the stake block, else empty."""
        try:
            panel = self._betslip_panel()
            root = panel if panel is not None else self.page
            tips = root.locator(self.selectors.stake_error_tips)
            if tips.count() <= 0:
                return ""
            for i in range(min(tips.count(), 4)):
                tip = tips.nth(i)
                try:
                    if not tip.is_visible():
                        continue
                except Exception:
                    continue
                text = (tip.inner_text(timeout=800) or "").strip()
                if text:
                    return text
        except Exception as exc:
            logger.debug("Stake error-tips probe skipped: %s", exc)
        return ""

    def _read_potential_win(self) -> Optional[float]:
        """Best-effort Potential Win amount from the betslip footer."""
        try:
            panel = self._betslip_panel()
            root = panel if panel is not None else self.page
            # Prefer a numeric sibling near the Potential Win label.
            label = root.get_by_text(re.compile(r"Potential Win", re.I))
            if label.count() > 0:
                try:
                    block = label.first.locator("xpath=..")
                    text = block.inner_text(timeout=1000) or ""
                except Exception:
                    text = label.first.inner_text(timeout=1000) or ""
                nums = re.findall(r"\d[\d,]*(?:\.\d+)?", text.replace(",", ""))
                if nums:
                    return float(nums[-1])
            loc = root.locator(self.selectors.potential_win)
            if loc.count() > 0:
                text = loc.first.inner_text(timeout=1000) or ""
                nums = re.findall(r"\d[\d,]*(?:\.\d+)?", text.replace(",", ""))
                if nums:
                    return float(nums[-1])
        except Exception as exc:
            logger.debug("Potential Win read skipped: %s", exc)
        return None

    def set_stake(self, stake_ngn: float) -> Optional[float]:
        """
        Fill the SportyBet NG Vue stake input (``.m-stake #j_stake_* input``).

        Uses an integer string (no ``.00``), dispatches input/change/blur, then
        verifies ``input_value`` and that ``.m-error-tips`` is empty/hidden.
        Returns Potential Win when readable.

        Dismisses any leftover Booking Code modal first — it overlays the
        betslip and blocks the stake field after Book Bet.

        If the field rejects the value, retries **once** in the same placement;
        a second miss raises a transient error (not a day-long combo lock).
        """
        try:
            return self._set_stake_once(stake_ngn)
        except RuntimeError as exc:
            msg = str(exc)
            if "did not accept value" not in msg.lower():
                raise
            logger.warning("Stake input reject; retrying once in-place: %s", msg)
            time.sleep(0.35)
            try:
                return self._set_stake_once(stake_ngn)
            except RuntimeError as exc2:
                # Preserve wording so classify_place_failure → TRANSIENT.
                raise RuntimeError(str(exc2)) from exc2

    def _set_stake_once(self, stake_ngn: float) -> Optional[float]:
        """Single attempt to fill/verify the stake input."""
        self.wait_for_betslip_loading(timeout_s=8.0)
        self._close_booking_modal(wait_for_stake=True, timeout_s=8.0)
        sloc = self._locate_stake_input()
        if sloc is None or sloc.count() == 0:
            raise RuntimeError("Stake input not found")
        amount = str(int(round(float(stake_ngn))))
        el = sloc.first
        try:
            el.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        try:
            el.click(timeout=3000)
        except Exception:
            try:
                el.click(timeout=3000, force=True)
            except Exception as exc:
                logger.debug("Stake click soft-failed: %s", exc)

        # Prefer select-all + type so Vue watchers fire; fall back to JS set.
        typed_ok = False
        try:
            el.press("ControlOrMeta+a")
            el.type(amount, delay=15)
            typed_ok = True
        except Exception as exc:
            logger.debug("Stake type path skipped: %s", exc)

        if not typed_ok:
            try:
                el.fill(amount)
                typed_ok = True
            except Exception as exc:
                logger.debug("Stake fill path skipped: %s", exc)

        # Vue / custom input: set value + dispatch events explicitly.
        try:
            el.evaluate(
                """(node, value) => {
                    node.focus();
                    const proto = Object.getOwnPropertyDescriptor(
                        window.HTMLInputElement.prototype, 'value'
                    );
                    if (proto && proto.set) {
                        proto.set.call(node, value);
                    } else {
                        node.value = value;
                    }
                    node.dispatchEvent(new Event('input', { bubbles: true }));
                    node.dispatchEvent(new Event('change', { bubbles: true }));
                    node.blur();
                    node.dispatchEvent(new FocusEvent('blur', { bubbles: true }));
                }""",
                amount,
            )
        except Exception as exc:
            logger.debug("Stake JS value set skipped: %s", exc)
            try:
                el.press("Tab")
            except Exception:
                pass

        time.sleep(0.2)
        try:
            got_raw = el.input_value(timeout=2000) or ""
        except Exception:
            got_raw = ""
        got = re.sub(r"[^\d.]", "", got_raw)
        try:
            got_int = int(float(got)) if got else -1
        except ValueError:
            got_int = -1
        if got_int != int(amount):
            raise RuntimeError(
                f"Stake input did not accept value {amount!r} "
                f"(read back {got_raw!r})"
            )

        err = self._stake_error_text()
        if err:
            raise RuntimeError(f"Stake rejected: {err}")

        potential = self._read_potential_win()
        if potential is not None:
            logger.info(
                "Stake set to %s NGN (Potential Win ≈ %.2f)", amount, potential
            )
        else:
            logger.info("Stake set to %s NGN", amount)
        return potential

    def book_bet(
        self,
        legs: list[CleanLeg],
        stake_ngn: float = 0.0,
        *,
        navigate: bool = True,
        require_stake: bool = False,
    ) -> BookResult:
        """
        Dry-run Booking Code flow (places ZERO real money):

        ensure TT Elite page → clear slip ("Remove All") → click ONLY the
        qualifying legs' Winner odds buttons → click **"Book a Bet"** →
        extract the 6-char Booking Code → close modal → clear slip again.

        SportyBet does **not** require entering a stake to generate a Booking
        Code. Stake is only touched when ``require_stake=True`` (live place path
        callers should use ``place_bet`` instead).
        """
        if navigate:
            self.ensure_on_tt_elite_page(force=True)
        else:
            self.ensure_on_tt_elite_page(force=False)
        self.wait_for_betslip_loading(timeout_s=12.0)
        self.assert_session_ok()
        self._prepare_betslip_for_legs(legs)

        slip_count = self._betslip_selection_count()
        if slip_count < len(legs):
            self.save_placement_failure_artifacts("booking_leg_count_mismatch")
            raise RuntimeError(
                f"Betslip has {slip_count} selection(s) after clicking "
                f"{len(legs)} leg(s); page.url={self._page_url()!r}"
            )

        if require_stake:
            self.set_stake(stake_ngn)
            time.sleep(0.3)

        self.wait_for_betslip_loading(timeout_s=12.0)
        # Click Book Bet / Book a Bet (NEVER Place Bet; no stake required for codes)
        book_btn = self._locate_book_a_bet()
        visible = False
        try:
            visible = book_btn.count() > 0 and book_btn.first.is_visible()
        except Exception:
            visible = book_btn.count() > 0
        if not visible:
            self._save_book_bet_missing_artifacts()
            raise RuntimeError(
                f"Book a Bet button not found; page.url={self._page_url()!r}; "
                f"betslip_count={self._betslip_selection_count()}"
            )
        try:
            book_btn.first.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        try:
            book_btn.first.click(timeout=5000)
        except Exception:
            book_btn.first.click(timeout=5000, force=True)
        # Wait for the 6-char Booking Code to render in the modal.
        code = ""
        deadline = time.time() + 10.0
        while time.time() < deadline:
            code = self._read_booking_code()
            if _is_valid_booking_code(code):
                break
            time.sleep(0.35)

        slip_legs, total_odds, slip_stake = self.read_betslip()
        # Align match_ids from intended legs when possible
        for i, leg in enumerate(legs):
            if i < len(slip_legs):
                slip_legs[i]["match_id"] = leg.match_id
                slip_legs[i]["selection"] = leg.selection

        shot = self.screenshot(f"booking_{code or 'unknown'}")
        # Close the Booking Code popup so Place Bet / set_stake can see the slip.
        # Keep the captured code; do not require the modal for later placement.
        if not self._close_booking_modal(wait_for_stake=True, timeout_s=10.0):
            logger.warning(
                "Booking Code modal may still be blocking the betslip after capture"
            )
        try:
            self.clear_betslip(require_empty=False)
        except Exception as exc:
            logger.warning("Post-booking clear_betslip skipped: %s", exc)

        if not _is_valid_booking_code(code):
            try:
                self.dump_betslip_html("booking_code_missing")
            except Exception:
                pass
            raise RuntimeError(
                f"Failed to capture valid 6-char booking code (got {code!r})"
            )
        code = code.strip().upper()

        return BookResult(
            booking_code=code,
            total_odds=total_odds or 0.0,
            stake_ngn=slip_stake or stake_ngn,
            legs=slip_legs,
            screenshot_path=shot,
        )

    def generate_booking_code(
        self,
        legs: list[CleanLeg],
        stake_ngn: float = 0.0,
        *,
        navigate: bool = True,
        require_stake: bool = False,
    ) -> BookResult:
        """Alias for ``book_bet`` — dry-run Booking Code generation."""
        return self.book_bet(
            legs,
            stake_ngn,
            navigate=navigate,
            require_stake=require_stake,
        )

    # --- H2H browser fetch (Cloudflare-resistant) ---

    def fetch_url_text(self, url: str, *, timeout_ms: float = 12_000) -> Optional[str]:
        """
        GET ``url`` through the Playwright browser request context so Chromium
        headers/cookies are used (avoids raw-httpx Cloudflare 403s).
        """
        if self._context is None:
            return None
        try:
            resp = self._context.request.get(url, timeout=timeout_ms)
            status = getattr(resp, "status", 0) or 0
            if status in {403, 404, 429, 503} or status >= 400:
                logger.info(
                    "Browser H2H fetch %s → HTTP %s (unavailable)", url, status
                )
                return None
            body = resp.text()
            lower = (body or "").lower()
            if "just a moment" in lower or "cf-browser-verification" in lower:
                logger.info("Browser H2H fetch %s → Cloudflare challenge", url)
                return None
            return body
        except Exception as exc:
            logger.info("Browser H2H fetch error for %s: %s", url, exc)
            return None

    def fetch_rendered_page(
        self,
        url: str,
        *,
        timeout_ms: float = 45_000,
        settle_ms: float = 4_000,
        scroll: bool = True,
    ) -> Optional[str]:
        """
        Open ``url`` in a **temporary Playwright tab** and return rendered
        ``inner_text`` after JS hydration (needed for ogtabletennis matches board).

        Never hijacks the main SportyBet page — the temp tab is always closed.
        Returns None on CF challenges / errors.

        On failure sets ``self.last_rendered_fetch_error`` so H2H diagnostics can
        surface the real reason (missing page, Cloudflare, Playwright exception).
        """
        self.last_rendered_fetch_error: Optional[str] = None
        if self._context is None:
            self.last_rendered_fetch_error = "no_playwright_context"
            logger.warning(
                "Rendered H2H fetch %s → no Playwright context attached", url
            )
            return None

        temp_page = None
        try:
            temp_page = self._context.new_page()
            temp_page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            time.sleep(max(0.5, settle_ms / 1000.0))
            title = ""
            try:
                title = temp_page.title() or ""
            except Exception:
                title = ""
            if "just a moment" in title.lower():
                # Give Cloudflare a brief chance, then bail fail-closed.
                time.sleep(3.0)
                title = temp_page.title() or ""
                if "just a moment" in title.lower():
                    self.last_rendered_fetch_error = "cloudflare_challenge"
                    logger.warning(
                        "Rendered H2H fetch %s → Cloudflare challenge (title=%r)",
                        url,
                        title,
                    )
                    return None
            if scroll:
                try:
                    for _ in range(8):
                        temp_page.mouse.wheel(0, 2500)
                        time.sleep(0.25)
                except Exception:
                    pass
            text = temp_page.inner_text("body") or ""
            if "just a moment" in text.lower() and "wins" not in text.lower():
                self.last_rendered_fetch_error = "cloudflare_challenge_body"
                logger.warning("Rendered H2H fetch %s → challenge body", url)
                return None
            return text
        except Exception as exc:
            self.last_rendered_fetch_error = f"{type(exc).__name__}: {exc}"
            logger.warning("Rendered H2H fetch error for %s: %s", url, exc)
            return None
        finally:
            if temp_page is not None:
                try:
                    temp_page.close()
                except Exception as exc:
                    logger.debug("Temp H2H page close skipped: %s", exc)

    # --- bet history / loss streak ---

    def _click_bet_history_tab(self, label: str) -> bool:
        """Click Settled / Unsettled filter tab. Never clicks Cashout or Delete."""
        if re.search(r"cash\s*out|delete", label, flags=re.I):
            return False
        try:
            tab = self.page.get_by_text(re.compile(rf"^{re.escape(label)}$", re.I))
            if tab.count() > 0 and self._click_first_visible(tab, timeout=1500):
                time.sleep(0.8)
                return True
        except Exception:
            return False
        return False

    def _is_forbidden_history_control(self, label: str) -> bool:
        return bool(re.search(r"cash\s*out|delete", str(label or ""), flags=re.I))

    def _bet_history_card_locator(self):
        """
        Exact SportyBet Bet History order cards.

        Live DOM uses ``div.m-order-list`` per ticket. Broader selectors
        (``m-list-item``, ``div[class*='order']``) matched side-menu items and
        nested ``m-order-*`` children — the first 40 were all menu noise, so
        the body-text fallback never ran and list parse returned 0 rows.
        """
        return self.page.locator("div.m-order-list")

    def _bet_history_page_text(self) -> str:
        """Collect every ``div.m-order-list`` outerHTML; body fallback only if none."""
        chunks: list[str] = []
        found_cards = False
        try:
            cards = self._bet_history_card_locator()
            n = cards.count()
            for i in range(n):  # no 40-cap — all order cards
                try:
                    node = cards.nth(i)
                    html = ""
                    try:
                        html = node.evaluate("el => el.outerHTML")
                    except Exception:
                        html = ""
                    if html and isinstance(html, str) and "m-order-list" in html:
                        chunks.append(html)
                        found_cards = True
                        continue
                    text = ""
                    try:
                        raw = node.inner_text(timeout=1500)
                        text = raw.strip() if isinstance(raw, str) else ""
                    except Exception:
                        text = ""
                    if text:
                        chunks.append(
                            f'<div class="m-order-list"><div class="bet-item">{text}</div></div>'
                        )
                        found_cards = True
                except Exception:
                    continue
        except Exception:
            pass
        if not found_cards:
            try:
                body = self.page.locator("body").inner_text(timeout=5000)
                if isinstance(body, str) and body.strip():
                    chunks.append(body)
            except Exception:
                pass
        return "\n".join(chunks)

    def _bet_history_list_row_locators(self):
        """Locator for Bet History list rows (never Cashout/Delete buttons)."""
        return self._bet_history_card_locator()

    def _bet_history_date_filter_label(self) -> str:
        """Best-effort label of the current date filter (All Dates / Today / …)."""
        for label in ("All Dates", "Today", "Last 7 Days", "Last 7 days", "Recent"):
            try:
                node = self.page.get_by_text(
                    re.compile(rf"^{re.escape(label)}$", re.I)
                )
                if node.count() > 0:
                    return label
            except Exception:
                continue
        return "unknown"

    def _try_bet_history_date_filter(self) -> str:
        """
        Leave All Dates alone (Bukola: settled tickets appear under All Dates).

        Previously forced Today, which could hide same-day tickets when the
        site's "today" boundary disagreed with site_timezone. Returns the
        active filter label for logging.
        """
        label = self._bet_history_date_filter_label()
        logger.info("Bet History date filter left as: %s", label)
        return label

    def _save_bet_history_list_snapshot(self, *, page_number: int = 1) -> Optional[Path]:
        """
        Save a sanitized Bet History list HTML snapshot under artifacts/logs.

        Strips obvious balance / account / phone / email strings. Never clicks
        Delete or Cashout.
        """
        try:
            html = ""
            try:
                html = self.page.locator("body").inner_html(timeout=3000) or ""
            except Exception:
                html = self.page.content() or ""
            if not isinstance(html, str) or not html.strip():
                return None
            sanitized = re.sub(
                r"(?i)(balance|available|wallet|account\s*(?:id|no\.?|#)?|"
                r"phone|tel|email|mobile)\s*[:#]?\s*"
                r"(?:NGN|₦)?\s*[0-9A-Za-z@.+_\-]{3,}",
                r"\1: [redacted]",
                html,
            )
            # Keep Total Stake / Odds / Return figures for fixture building.
            logs_dir = Path(self.settings.artifacts_dir) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            path = self._artifact_stamp(
                f"bet_history_list_p{page_number}", ".html"
            )
            # Place under logs/ explicitly.
            path = logs_dir / path.name
            path.write_text(sanitized, encoding="utf-8")
            logger.info("Bet History list snapshot saved: %s", path)
            return path
        except Exception as exc:
            logger.info("Bet History list snapshot skipped: %s", exc)
            return None

    def _click_bet_history_page(self, page_number: int) -> bool:
        """Click numbered pagination (1..10). Never Cashout/Delete."""
        if page_number < 1:
            return False
        try:
            link = self.page.get_by_text(
                re.compile(rf"^{page_number}$"), exact=True
            )
            if link.count() > 0 and self._click_first_visible(link, timeout=1200):
                time.sleep(0.8)
                return True
        except Exception:
            return False
        return False

    def _open_bet_history_list_row(
        self,
        row_index: int,
        *,
        placed_hint: str = "",
        stake_ngn: Optional[float] = None,
        raw_text: str = "",
    ) -> bool:
        """
        Open a list row's Ticket Details. Never clicks Delete/Cashout.

        Prefer ``i.m-order-detail`` inside ``div.m-order-bar`` on the card;
        fall back to clicking the card, then placed/stake text.
        """
        try:
            rows = self._bet_history_list_row_locators()
            if 0 <= row_index < rows.count():
                node = rows.nth(row_index)
                # Live detail affordance.
                try:
                    detail = node.locator(
                        "i.m-order-detail, .m-order-bar i.m-order-detail"
                    )
                    if detail.count() > 0:
                        target = detail.first
                        if target.is_visible():
                            target.click(timeout=2500)
                            time.sleep(1.0)
                            return True
                except Exception as exc:
                    logger.debug(
                        "m-order-detail click failed for row %s: %s",
                        row_index,
                        exc,
                    )
                try:
                    label = node.inner_text(timeout=800)
                    label_s = label if isinstance(label, str) else ""
                    if (
                        self._is_forbidden_history_control(label_s)
                        and len(label_s) < 24
                    ):
                        return False
                except Exception:
                    pass
                node.click(timeout=2500)
                time.sleep(1.0)
                return True
        except Exception as exc:
            logger.debug("Open Bet History row %s by index failed: %s", row_index, exc)

        needles: list[str] = []
        if placed_hint:
            needles.append(placed_hint)
        if stake_ngn is not None:
            needles.append(f"{stake_ngn:,.2f}")
            needles.append(f"{stake_ngn:.2f}")
        if raw_text:
            m = re.search(
                r"([A-Z][A-Za-z'’\-, ]{2,40}\s(?:v|vs\.?)\s[A-Za-z'’\-, ]{2,40})",
                raw_text,
            )
            if m:
                needles.append(m.group(1)[:60])
        for needle in needles:
            if not needle or self._is_forbidden_history_control(needle):
                continue
            try:
                loc = self.page.get_by_text(needle, exact=False)
                for i in range(min(loc.count(), 6)):
                    node = loc.nth(i)
                    try:
                        if not node.is_visible():
                            continue
                        txt = node.inner_text(timeout=500)
                        if isinstance(txt, str) and self._is_forbidden_history_control(
                            txt
                        ):
                            continue
                        # Prefer climbing to the order card then detail icon.
                        try:
                            card = node.locator(
                                "xpath=ancestor::div[contains(@class,'m-order-list')]"
                            )
                            if card.count() > 0:
                                detail = card.first.locator("i.m-order-detail")
                                if detail.count() > 0 and detail.first.is_visible():
                                    detail.first.click(timeout=2500)
                                    time.sleep(1.0)
                                    return True
                                card.first.click(timeout=2500)
                                time.sleep(1.0)
                                return True
                        except Exception:
                            pass
                        node.click(timeout=2500)
                        time.sleep(1.0)
                        logger.info(
                            "Opened Bet History row via text fallback %r", needle
                        )
                        return True
                    except Exception:
                        continue
            except Exception:
                continue
        logger.info(
            "Could not open Bet History row index=%s placed=%r",
            row_index,
            placed_hint,
        )
        return False

    def _navigate_back_from_ticket_detail(self) -> None:
        """Return from Ticket Details to the Settled list (never Delete)."""
        for label in ("Back", "Bet History", "Sport Bets", "My Bets"):
            if self._is_forbidden_history_control(label):
                continue
            try:
                btn = self.page.get_by_text(
                    re.compile(rf"^{re.escape(label)}$", re.I)
                )
                if btn.count() > 0 and self._click_first_visible(btn, timeout=1200):
                    time.sleep(0.6)
                    return
            except Exception:
                continue
        try:
            self.page.go_back(wait_until="domcontentloaded")
            time.sleep(0.8)
        except Exception as exc:
            logger.debug("Ticket detail back navigation failed: %s", exc)

    def read_bet_history_tickets(
        self,
        *,
        views: Sequence[str] = ("Settled",),
        navigate: bool = True,
        return_to_tournament: bool = True,
        open_tickets: Optional[Sequence[dict[str, Any]]] = None,
        activity_log: Optional[Any] = None,
        require_settled: bool = True,
    ) -> list[Any]:
        """
        Read SportyBet Bet History tickets for open local tickets.

        Flow (Bukola):
        1. Start from open local tickets.
        2. Apply ``views`` filters (default Settled). When ``require_settled``
           is True and Settled was not clicked, fall back to Settled.
        3. Read list page 1; page further only while rows are newer than the
           oldest open ticket (cap ~3 pages).
        4. Pre-match list rows by placed time, type, surname set, stake.
        5. Open Ticket Details only for rows that match an open local ticket;
           confirm Game IDs / picks / odds there; navigate back after each.
        6. Never open unmatched rows. Never click Delete or Cashout.

        Always logs pass progress (filter, rows/page, per-ticket match reasons).
        """
        from tt_elite_bot.bet_history import (
            HistoryTicket,
            best_prematch_for_ticket,
            find_open_tickets_for_list_row,
            oldest_open_placed_at,
            parse_bet_history_list_rows,
            parse_bet_history_tickets,
            should_fetch_next_list_page,
            ticket_display_label,
        )

        def _alog(msg: str, *, level: str = "info") -> None:
            logger.info("%s", msg)
            if activity_log is None:
                return
            try:
                activity_log(str(msg), level=level, category="settle")
            except TypeError:
                try:
                    activity_log(str(msg), category="settle")
                except Exception:
                    pass
            except Exception:
                pass

        history_url = getattr(self.settings, "bet_history_url", None) or _BET_HISTORY_URL
        locals_open = [dict(t) for t in (open_tickets or []) if t]
        detail_tickets: list[HistoryTicket] = []
        seen_detail_ids: set[str] = set()
        try:
            if navigate:
                _alog(f"Bet History: opening {history_url}")
                self.page.goto(history_url, wait_until="domcontentloaded")
                time.sleep(1.5)
            else:
                _alog("Bet History: using current page (navigate=False)")
            self.assert_session_ok()
            settled_clicked = False
            clicked_filters: list[str] = []
            for label in views:
                if self._is_forbidden_history_control(str(label)):
                    continue
                if self._click_bet_history_tab(str(label)):
                    clicked_filters.append(str(label))
                    if re.search(r"settled", str(label), flags=re.I):
                        settled_clicked = True
            if require_settled and not settled_clicked:
                if self._click_bet_history_tab("Settled"):
                    clicked_filters.append("Settled")
                    settled_clicked = True
            date_label = self._try_bet_history_date_filter()
            _alog(
                "Bet History: filters clicked="
                f"{clicked_filters or ['(none)']} settled={settled_clicked} "
                f"date={date_label} open_locals={len(locals_open)}"
            )

            if not locals_open:
                combined = self._bet_history_page_text()
                list_rows = parse_bet_history_list_rows(combined)
                _alog(
                    f"Bet History: no open locals — list rows={len(list_rows)} "
                    "(status-only, no detail clicks)"
                )
                for row in list_rows:
                    if row.status in {"won", "lost", "void", "cashout"}:
                        detail_tickets.append(
                            HistoryTicket(
                                status=row.status,
                                stake_ngn=row.stake_ngn,
                                payout_ngn=row.payout_ngn,
                                placed_hint=row.placed_hint,
                                bet_type=row.bet_type,
                                raw_text=row.raw_text,
                            )
                        )
                for t in parse_bet_history_tickets(combined):
                    detail_tickets.append(t)
                return detail_tickets

            oldest = oldest_open_placed_at(
                locals_open, settings=self.settings
            )
            page_number = 1
            all_rows_for_diag: list[Any] = []
            while True:
                page_text = self._bet_history_page_text()
                if page_number == 1:
                    snap = self._save_bet_history_list_snapshot(
                        page_number=page_number
                    )
                    if snap is not None:
                        _alog(f"Bet History: list snapshot {snap}")
                rows = parse_bet_history_list_rows(page_text)
                all_rows_for_diag.extend(rows)
                _alog(
                    f"Bet History: page {page_number} parsed rows={len(rows)} "
                    f"dom_cards={self._bet_history_list_row_locators().count()}"
                )
                for row in rows:
                    matches = find_open_tickets_for_list_row(
                        row, locals_open, settings=self.settings
                    )
                    if len(matches) != 1:
                        if len(matches) > 1:
                            codes = [
                                ticket_display_label(m) for m in matches
                            ]
                            _alog(
                                "Bet History: ambiguous list row for "
                                f"{codes} — not opening "
                                f"placed={row.placed_hint!r} stake={row.stake_ngn}"
                            )
                        continue
                    hit = matches[0]
                    code = ticket_display_label(hit)
                    _alog(
                        f"Bet History: opening detail for {code} "
                        f"(placed={row.placed_hint!r} stake={row.stake_ngn})"
                    )
                    opened = self._open_bet_history_list_row(
                        row.row_index,
                        placed_hint=row.placed_hint,
                        stake_ngn=row.stake_ngn,
                        raw_text=row.raw_text,
                    )
                    if not opened:
                        _alog(
                            f"Bet History: FAILED to open detail for {code}",
                            level="warning",
                        )
                        continue
                    try:
                        detail_html = self._bet_history_page_text()
                        parsed = parse_bet_history_tickets(detail_html)
                        if not parsed:
                            _alog(
                                f"Bet History: detail opened for {code} but "
                                "parser found no Ticket Details",
                                level="warning",
                            )
                        for ticket in parsed:
                            tid = (ticket.ticket_id or "").strip()
                            if tid and tid in seen_detail_ids:
                                continue
                            if tid:
                                seen_detail_ids.add(tid)
                            detail_tickets.append(ticket)
                            _alog(
                                f"Bet History: detail ok id={tid or '?'} "
                                f"status={ticket.status} "
                                f"odds={ticket.total_odds} "
                                f"legs={len(ticket.legs)} "
                                f"games_ids="
                                f"{[lg.game_id for lg in ticket.legs]}"
                            )
                    finally:
                        self._navigate_back_from_ticket_detail()
                        # Restore the active filter tab after detail back-nav.
                        restore = (
                            "Settled"
                            if require_settled or settled_clicked
                            else (clicked_filters[0] if clicked_filters else "Unsettled")
                        )
                        if not self._is_forbidden_history_control(restore):
                            self._click_bet_history_tab(restore)

                if not should_fetch_next_list_page(
                    page_number=page_number,
                    rows=rows,
                    oldest_open=oldest,
                    settings=self.settings,
                ):
                    _alog(
                        f"Bet History: stop paging after page {page_number} "
                        f"(oldest_open={oldest.isoformat() if oldest else None})"
                    )
                    break
                page_number += 1
                if not self._click_bet_history_page(page_number):
                    _alog(
                        f"Bet History: pagination control for page "
                        f"{page_number} not found — stop"
                    )
                    break

            # Per open local: log best candidate row + match reasons.
            for ticket in locals_open:
                info = best_prematch_for_ticket(
                    ticket, all_rows_for_diag, settings=self.settings
                )
                if info is None:
                    _alog(
                        f"Bet History: {ticket_display_label(ticket)}: "
                        "no list rows to compare"
                    )
                else:
                    _alog(f"Bet History prematch: {info['summary']}")

            _alog(
                f"Bet History: done details={len(detail_tickets)} "
                f"ids={[t.ticket_id for t in detail_tickets]}"
            )
            return detail_tickets
        except Exception as exc:
            _alog(f"Bet History ticket scrape failed: {exc}", level="warning")
            return detail_tickets
        finally:
            if return_to_tournament:
                try:
                    self.goto_tournament()
                except Exception as exc:
                    logger.debug(
                        "Return to tournament after history skipped: %s", exc
                    )

    def read_bet_history_results(
        self, *, limit: int = 20, navigate: bool = True
    ) -> list[str]:
        """
        Read recent settled SportyBet tickets newest-first as
        ``won`` / ``lost`` / ``void`` labels (for loss-streak sync).

        Uses list-page statuses (no detail clicks) when no open tickets.
        """
        from tt_elite_bot.bet_history import history_results_newest_first

        tickets = self.read_bet_history_tickets(
            views=("Settled",),
            navigate=navigate,
            return_to_tournament=True,
            open_tickets=None,
        )
        return history_results_newest_first(tickets, limit=limit)

    def sync_loss_streak_from_history(
        self, *, limit: int = 20, navigate: bool = True
    ) -> int:
        """Return consecutive-loss streak derived from SportyBet Bet History."""
        results = self.read_bet_history_results(limit=limit, navigate=navigate)
        return consecutive_loss_streak_from_results(results)

    def read_open_bet_legs(
        self,
        *,
        candidates: Optional[list[MatchCandidate]] = None,
        navigate: bool = True,
    ) -> list[OpenBetLeg]:
        """
        Read open/unsettled bets from Bet History and return their selections.

        When ``candidates`` is provided, match selections to scan legs by player
        names and kickoff time, stamping ``match_key`` on each hit.
        """
        history_url = getattr(self.settings, "bet_history_url", None) or _BET_HISTORY_URL
        if navigate:
            try:
                # Prefer Unsettled / Open filter when SportyBet exposes it.
                self.page.goto(history_url, wait_until="domcontentloaded")
                time.sleep(1.5)
                for label in ("Unsettled", "Open", "Running", "Pending"):
                    try:
                        tab = self.page.get_by_text(
                            re.compile(rf"^{label}$", re.I)
                        )
                        if tab.count() > 0 and self._click_first_visible(
                            tab, timeout=1500
                        ):
                            time.sleep(0.8)
                            break
                    except Exception:
                        continue
            except Exception as exc:
                logger.warning("Open-bet history navigate failed: %s", exc)
                raise
        self.assert_session_ok()

        raw_blocks: list[str] = []
        try:
            cards = self.page.locator(
                "[class*='bet-item'], [class*='BetItem'], [class*='ticket'], "
                "[class*='order'], [class*='bet-card'], [class*='betCard']"
            )
            if cards.count() > 0:
                for i in range(min(cards.count(), 40)):
                    try:
                        t = cards.nth(i).inner_text(timeout=1500).strip()
                        if t:
                            raw_blocks.append(t)
                    except Exception:
                        continue
            if not raw_blocks:
                body = self.page.locator("body").inner_text(timeout=5000)
                # Split loosely on Open/Pending markers.
                parts = re.split(
                    r"\b(?:Open|Pending|Unsettled|Running)\b", body, flags=re.I
                )
                raw_blocks = [p.strip() for p in parts[1:] if p.strip()]
                if not raw_blocks and body.strip():
                    raw_blocks = [body]
        except Exception as exc:
            logger.info("Open bet scrape failed: %s", exc)
            return []

        open_legs = self._parse_open_bet_card_blocks(raw_blocks)
        if candidates:
            self._match_open_legs_to_candidates(open_legs, candidates)
        return open_legs

    @classmethod
    def _parse_open_bet_card_blocks(cls, raw_blocks: list[str]) -> list[OpenBetLeg]:
        """
        Parse Bet History card text into open legs.

        Singles (≤2 unique names): treat the two names as that fixture's pair.
        Accas (3+ names): emit one leg per selection name with **no** invented
        opponent pair — consecutive-name pairing created false keys like
        Baron|Glanowski from names that never play each other.
        """
        open_legs: list[OpenBetLeg] = []
        seen: set[str] = set()
        time_re = re.compile(r"\b(\d{1,2}:\d{2})(?:\s*[AP]M)?\b", re.I)
        # SportyBet TT names often look like "Last, First"
        name_re = re.compile(
            r"\b([A-Z][A-Za-z'’\-]+,\s*[A-Z][A-Za-z'’\-]+)\b"
        )

        for block in raw_blocks:
            lower = block.lower()
            # Skip clearly settled cards when the list is mixed.
            if re.search(r"\b(won|lost|void|settled)\b", lower) and not re.search(
                r"\b(open|pending|unsettled|running)\b", lower
            ):
                continue
            times = time_re.findall(block)
            names = [_clean_player_name(m) for m in name_re.findall(block)]
            uniq_names: list[str] = []
            for n in names:
                if n not in uniq_names:
                    uniq_names.append(n)
            if not uniq_names:
                continue

            booking = ""
            # Open-bet cards never show the share code reliably; require a
            # digit so UI words (TENNIS, SYSTEM, …) are not fingerprints.
            for m in re.finditer(r"\b([A-Z0-9]{6})\b", block.upper()):
                if _is_strict_booking_code(m.group(1)):
                    booking = m.group(1)
                    break

            n_matches = max(1, len(uniq_names) // 2) if len(uniq_names) >= 2 else 1
            card_bet_type = "single" if n_matches <= 1 else "acca"
            card_fp = booking or (
                f"{card_bet_type}:"
                + "|".join(n.lower() for n in uniq_names[:8])
            )
            name_times = cls._kickoffs_for_card_names(block, uniq_names, times)

            if card_bet_type == "single" and len(uniq_names) == 2:
                a, b = uniq_names[0], uniq_names[1]
                start_time = name_times.get(a) or name_times.get(b) or (
                    times[0] if times else None
                )
                for selection in (a, b):
                    key = f"{selection.lower()}|{start_time or ''}|{card_fp}"
                    if key in seen:
                        continue
                    seen.add(key)
                    open_legs.append(
                        OpenBetLeg(
                            selection=selection,
                            player_a=a,
                            player_b=b,
                            start_time=start_time,
                            raw_text=block[:400],
                            bet_type="single",
                            ticket_fingerprint=card_fp,
                        )
                    )
            elif card_bet_type == "single":
                start_time = name_times.get(uniq_names[0]) or (
                    times[0] if times else None
                )
                for selection in uniq_names:
                    key = f"{selection.lower()}|{start_time or ''}|{card_fp}"
                    if key in seen:
                        continue
                    seen.add(key)
                    open_legs.append(
                        OpenBetLeg(
                            selection=selection,
                            start_time=start_time,
                            raw_text=block[:400],
                            bet_type="single",
                            ticket_fingerprint=card_fp,
                        )
                    )
            else:
                # Acca: one selection per real name; never invent cross-pairs.
                for selection in uniq_names:
                    start_time = name_times.get(selection) or (
                        times[0] if times else None
                    )
                    key = f"{selection.lower()}|{start_time or ''}|{card_fp}"
                    if key in seen:
                        continue
                    seen.add(key)
                    open_legs.append(
                        OpenBetLeg(
                            selection=selection,
                            start_time=start_time,
                            raw_text=block[:400],
                            bet_type="acca",
                            ticket_fingerprint=card_fp,
                        )
                    )
        return open_legs

    @classmethod
    def _kickoffs_for_card_names(
        cls,
        block: str,
        names: list[str],
        times: list[str],
    ) -> dict[str, str]:
        """Map each card name to the nearest preceding HH:MM when possible."""
        if not names:
            return {}
        if not times:
            return {}
        time_spans = [
            (m.start(), m.group(1))
            for m in re.finditer(r"\b(\d{1,2}:\d{2})(?:\s*[AP]M)?\b", block, re.I)
        ]
        out: dict[str, str] = {}
        for name in names:
            # Prefer the last occurrence of the display name in the card.
            pos = block.lower().rfind(name.lower())
            if pos < 0:
                out[name] = times[0]
                continue
            preceding = [t for p, t in time_spans if p <= pos]
            out[name] = preceding[-1] if preceding else times[0]
        return out

    @staticmethod
    def _norm_name(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", (value or "").lower())

    @staticmethod
    def _kickoff_hhmm(value: Optional[str]) -> str:
        return (value or "").strip()[:5]

    def _candidate_matches_open_leg(
        self, leg: OpenBetLeg, cand: MatchCandidate
    ) -> bool:
        """
        True when ``cand`` is the same fixture as open ``leg``.

        Requires selection (or player) name match. When the open bet carries
        both players, the candidate pair must match. When both sides have a
        kickoff and they differ, never match — that was the Glanowski 11:05
        vs Schaniel 12:20 false block.
        """
        sel_n = self._norm_name(leg.selection)
        if not sel_n:
            return False
        names = {
            self._norm_name(cand.player_a),
            self._norm_name(cand.player_b),
            self._norm_name(cand.selection),
        }
        if sel_n not in names:
            return False
        # Player-pair agreement when the open card carried both names.
        if leg.player_a and leg.player_b:
            pair = {
                self._norm_name(leg.player_a),
                self._norm_name(leg.player_b),
            }
            cand_pair = {
                self._norm_name(cand.player_a),
                self._norm_name(cand.player_b),
            }
            if pair != cand_pair:
                return False
        leg_t = self._kickoff_hhmm(leg.start_time)
        cand_t = self._kickoff_hhmm(
            str(getattr(cand, "start_time", "") or "")
        )
        if leg_t and cand_t and leg_t != cand_t:
            return False
        return True

    def _match_open_legs_to_candidates(
        self,
        open_legs: list[OpenBetLeg],
        candidates: list[MatchCandidate],
    ) -> None:
        """
        Stamp match_key onto open legs that match scan candidates.

        Prefer game_id / exact kickoff. Never soft-match a same-name rematch
        at a different kickoff — leave unmatched so the caller can use a
        pair-key fallback without stamping an unrelated fixture id.

        Singles require an exact kickoff match when the bet carries a time;
        without a kickoff they are not mapped to an upcoming fixture id
        (finished/started singles must not block a later rematch).
        """
        for leg in open_legs:
            exact: list[MatchCandidate] = []
            unknown_time: list[MatchCandidate] = []
            for cand in candidates:
                if not self._candidate_matches_open_leg(leg, cand):
                    continue
                leg_t = self._kickoff_hhmm(leg.start_time)
                cand_t = self._kickoff_hhmm(
                    str(getattr(cand, "start_time", "") or "")
                )
                if leg_t and cand_t and leg_t == cand_t:
                    exact.append(cand)
                elif not leg_t or not cand_t:
                    unknown_time.append(cand)

            bet_kind = (getattr(leg, "bet_type", None) or "single").strip().lower()
            if bet_kind == "single":
                # Players + kickoff must agree. No unknown-time soft map onto
                # a later fixture of the same player (Glanowski→Schaniel).
                if self._kickoff_hhmm(leg.start_time):
                    pool = exact
                else:
                    pool = []
            else:
                # Acca selections: prefer exact kickoff; if no times, only
                # accept when the selection uniquely identifies one fixture.
                if exact:
                    pool = exact
                elif len(unknown_time) == 1:
                    pool = unknown_time
                else:
                    pool = []

            if not pool:
                continue
            # Prefer a candidate that already carries a SportyBet game_id.
            best = next(
                (c for c in pool if getattr(c, "game_id", None)),
                pool[0],
            )
            leg.match_key = match_key_for(best)
            if not leg.player_a:
                leg.player_a = best.player_a
            if not leg.player_b:
                leg.player_b = best.player_b

    @staticmethod
    def _first_booking_token(
        text: str, *, strict: bool = False
    ) -> str:
        """First 6-char booking token in ``text``, or ``\"\"``."""
        check = _is_strict_booking_code if strict else _is_valid_booking_code
        for m in re.finditer(r"\b([A-Z0-9]{6})\b", (text or "").upper()):
            if check(m.group(1)):
                return m.group(1)
        return ""

    @staticmethod
    def _locator_count(loc: Any, *, default: int = 0) -> int:
        """Best-effort Playwright ``count()``; safe under MagicMock pages."""
        try:
            n = loc.count()
            return int(n) if isinstance(n, int) else default
        except Exception:
            return default

    def _read_booking_code(self) -> str:
        """
        Extract a 6-char Booking Code from the booking/success modal.

        Prefer code nodes scoped to a visible modal (all-letter codes OK),
        then label-anchored modal/body text. Page-wide bare nodes only accept
        digit-containing tokens so chrome words (TENNIS, COPIED, …) never win.
        """
        # 1) Dedicated code node + label text inside visible modals.
        for locate_modal in (
            self.selectors.locate_booking_modal,
            self.selectors.locate_success_modal,
        ):
            try:
                modal = locate_modal(self.page)
                for i in range(min(self._locator_count(modal), 4)):
                    try:
                        root = modal.nth(i)
                        if not root.is_visible():
                            continue
                    except Exception:
                        continue
                    try:
                        loc = self.selectors.locate_booking_code(root)
                        for j in range(min(self._locator_count(loc), 4)):
                            try:
                                node_text = (
                                    loc.nth(j).inner_text(timeout=1500) or ""
                                ).strip()
                            except Exception:
                                continue
                            code = self._first_booking_token(node_text)
                            if code:
                                return code
                    except Exception:
                        pass
                    try:
                        text = root.inner_text(timeout=1500) or ""
                    except Exception:
                        text = ""
                    code = extract_booking_code_from_modal_text(text)
                    if code:
                        return code
            except Exception:
                pass

        # 2) Page-wide dedicated nodes — digit required (unscoped chrome).
        try:
            loc = self.selectors.locate_booking_code(self.page)
            for i in range(min(self._locator_count(loc), 8)):
                try:
                    node_text = (
                        loc.nth(i).inner_text(timeout=1500) or ""
                    ).strip()
                except Exception:
                    continue
                code = self._first_booking_token(node_text, strict=True)
                if code:
                    return code
        except Exception:
            pass

        # 3) Label-anchored body text (Booking Code / Share Code / …).
        try:
            body = self.page.locator("body").inner_text(timeout=3000) or ""
            code = extract_booking_code_from_modal_text(body)
            if code:
                return code
        except Exception:
            pass
        return ""

    def _stamp_slip_legs_from_expected(
        self, legs: Sequence[CleanLeg], slip_legs: list[dict[str, Any]]
    ) -> None:
        """Attach expected match_id/selection onto parsed slip rows in-place."""
        for i, leg in enumerate(legs):
            matched = None
            sel = (leg.selection or "").strip().lower()
            for s in slip_legs:
                hay = (
                    f"{s.get('selection', '')} {s.get('raw', '')}"
                ).lower()
                if sel and sel in hay:
                    matched = s
                    break
            if matched is None and i < len(slip_legs):
                matched = slip_legs[i]
            if matched is not None:
                matched["match_id"] = leg.match_id
                matched["selection"] = leg.selection
                if not matched.get("odds"):
                    matched["odds"] = leg.odds

    def _peek_header_balance(self) -> Optional[float]:
        """Read wallet balance without navigating or asserting session."""
        try:
            loc = self.selectors.locate_balance(self.page)
            if loc.count() <= 0:
                return None
            raw = loc.first.inner_text(timeout=2000)
            return self._parse_ngn(raw)
        except Exception:
            return None

    def _detect_place_success(self, *, before_balance: Optional[float] = None) -> bool:
        """True when betslip cleared, success toast/modal, or balance dropped."""
        try:
            toast = self.page.locator(self.selectors.success_toast)
            if toast.count() > 0:
                for i in range(min(toast.count(), 4)):
                    try:
                        if toast.nth(i).is_visible():
                            t = (toast.nth(i).inner_text(timeout=500) or "").lower()
                            if any(
                                k in t
                                for k in (
                                    "success",
                                    "placed",
                                    "accepted",
                                    "ticket",
                                )
                            ):
                                return True
                    except Exception:
                        continue
        except Exception:
            pass
        try:
            modal = self.selectors.locate_success_modal(self.page)
            for i in range(min(modal.count(), 4)):
                try:
                    if not modal.nth(i).is_visible():
                        continue
                    t = (modal.nth(i).inner_text(timeout=800) or "").lower()
                    if any(
                        k in t
                        for k in (
                            "bet successful",
                            "booking code",
                            "share",
                            "ticket",
                            "success",
                        )
                    ):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        try:
            if self._betslip_selection_count() == 0:
                # Confirm overlay should also be gone.
                overlay = self.selectors.locate_confirm_overlay(self.page)
                visible_overlay = False
                for i in range(min(overlay.count(), 3)):
                    try:
                        if overlay.nth(i).is_visible():
                            visible_overlay = True
                            break
                    except Exception:
                        continue
                if not visible_overlay:
                    return True
        except Exception:
            pass
        if before_balance is not None:
            try:
                after = self._peek_header_balance()
                if after is not None and after < before_balance - 0.5:
                    return True
            except Exception:
                pass
        return False

    def _success_modal_visible(self) -> bool:
        """True when a post-place success / share / booking modal is on screen."""
        try:
            modal = self.selectors.locate_success_modal(self.page)
            for i in range(min(modal.count(), 8)):
                try:
                    if modal.nth(i).is_visible():
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        try:
            if self._booking_code_modal_visible():
                return True
        except Exception:
            pass
        return False

    def _wait_for_success_modal(self, *, timeout_s: float) -> bool:
        """Poll until the success modal appears (or timeout). Does not close it."""
        deadline = time.time() + max(0.2, timeout_s)
        while time.time() < deadline:
            if self._success_modal_visible():
                return True
            time.sleep(0.2)
        return self._success_modal_visible()

    def _collect_post_place_modal_texts(self) -> list[str]:
        """Visible success-modal texts plus toast / booking-code node text."""
        texts: list[str] = []

        def _as_text(value: Any) -> str:
            return value if isinstance(value, str) else ""

        try:
            modal = self.selectors.locate_success_modal(self.page)
            for i in range(min(modal.count(), 8)):
                try:
                    node = modal.nth(i)
                    if not node.is_visible():
                        continue
                    text = _as_text(node.inner_text(timeout=1200))
                    if text.strip():
                        texts.append(text)
                except Exception:
                    continue
        except Exception:
            pass
        try:
            toast = self.page.locator(self.selectors.success_toast)
            for i in range(min(toast.count(), 4)):
                try:
                    t = _as_text(toast.nth(i).inner_text(timeout=800))
                    if t.strip():
                        texts.append(t)
                except Exception:
                    continue
        except Exception:
            pass
        # Code nodes only inside success/booking modals (not page chrome).
        try:
            modal = self.selectors.locate_success_modal(self.page)
            for i in range(min(modal.count(), 4)):
                try:
                    root = modal.nth(i)
                    if not root.is_visible():
                        continue
                    loc = self.selectors.locate_booking_code(root)
                    for j in range(min(loc.count(), 4)):
                        try:
                            node = loc.nth(j)
                            if not node.is_visible():
                                continue
                            t = _as_text(node.inner_text(timeout=800))
                            if t.strip():
                                texts.append(t)
                        except Exception:
                            continue
                except Exception:
                    continue
        except Exception:
            pass
        return texts

    def _read_post_place_booking_code(
        self, *, timeout_s: float = DEFAULT_POST_PLACE_CODE_TIMEOUT_S
    ) -> Optional[str]:
        """
        Read booking/share code from the post-Confirm success modal.

        Waits for the modal, then retries every variant until ``timeout_s``.
        Does not close the modal or navigate. Never returns sentinel words
        (LOGOUT, CANCEL, …). Returns None when the code cannot be found —
        the bet still counts as placed.
        """
        total = max(0.5, float(timeout_s))
        # Spend up to ~40% of the budget waiting for the modal to appear.
        wait_budget = min(8.0, total * 0.4)
        self._wait_for_success_modal(timeout_s=wait_budget)
        deadline = time.time() + total
        while time.time() < deadline:
            for text in self._collect_post_place_modal_texts():
                code = extract_booking_code_from_modal_text(text)
                if code:
                    return code
            # Dedicated booking-code nodes (same hooks as Book Bet modal).
            code = _sanitize_booking_code(self._read_booking_code())
            if code:
                return code
            # Page-level fallback near success labels (body may include chrome).
            try:
                body = self.page.locator("body").inner_text(timeout=1500) or ""
                if isinstance(body, str):
                    code = extract_booking_code_from_modal_text(body)
                    if code:
                        return code
            except Exception:
                pass
            time.sleep(0.25)
        return None

    def _dump_post_place_modal_forensics(
        self, label: str = "post_place_no_booking"
    ) -> None:
        """
        Screenshot + redacted modal text when booking-code capture fails.

        Masks the header balance area in the screenshot when feasible.
        Amounts in the text dump are redacted; codes/ids stay visible.
        """
        try:
            path = self._artifact_stamp(label, ".png")
            mask: list[Any] = []
            try:
                bal = self.selectors.locate_balance(self.page)
                for i in range(min(bal.count(), 4)):
                    try:
                        node = bal.nth(i)
                        if node.is_visible():
                            mask.append(node)
                    except Exception:
                        continue
            except Exception:
                pass
            try:
                # Playwright mask hides wallet digits in the forensic shot.
                self.page.screenshot(
                    path=str(path), full_page=True, mask=mask or None
                )
                logger.info("Post-place forensic screenshot saved: %s", path)
            except TypeError:
                # Older Playwright without mask= — plain screenshot.
                self.page.screenshot(path=str(path), full_page=True)
                logger.info("Post-place forensic screenshot saved: %s", path)
            except Exception as exc:
                logger.debug("Post-place forensic screenshot skipped: %s", exc)
                try:
                    self.screenshot(label)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("Post-place forensic screenshot skipped: %s", exc)
        try:
            path = self._artifact_stamp(label, ".txt")
            chunks: list[str] = []
            for i, text in enumerate(self._collect_post_place_modal_texts()):
                redacted = redact_placement_modal_text(text)
                if redacted.strip():
                    chunks.append(f"--- modal[{i}] ---\n{redacted}")
            try:
                body = self.page.locator("body").inner_text(timeout=1500)
                if isinstance(body, str) and body.strip():
                    chunks.append(
                        "--- body ---\n"
                        + redact_placement_modal_text(body[:4000])
                    )
            except Exception:
                pass
            if chunks:
                path.write_text("\n\n".join(chunks), encoding="utf-8")
                logger.info(
                    "Post-place modal forensics (amounts redacted) saved: %s",
                    path,
                )
                # Also emit a compact redacted preview into the activity log stream.
                preview = redact_placement_modal_text(
                    " | ".join(chunks)[:800]
                )
                logger.warning(
                    "Post-place booking code miss — modal text (redacted): %s",
                    preview,
                )
        except Exception as exc:
            logger.debug("Post-place modal text dump skipped: %s", exc)

    def _read_post_place_sportybet_ticket_id(
        self,
        *,
        timeout_s: float = 4.0,
        reject_ids: Optional[Sequence[str]] = None,
    ) -> Optional[str]:
        """
        Read numeric SportyBet Ticket Details ID from the success modal only.

        Never uses the loose ``ID: NNNN`` body scan (that grabbed listing
        fixture/game ids like 25296). Rejects any value in ``reject_ids``
        (typically the placed legs' game ids). Never clicks Delete.
        """
        from tt_elite_bot.bet_history import extract_sportybet_ticket_id_from_modal

        deadline = time.time() + max(0.5, timeout_s)
        rejected = [str(x).strip() for x in (reject_ids or []) if str(x).strip()]

        def _as_text(value: Any) -> str:
            return value if isinstance(value, str) else ""

        while time.time() < deadline:
            texts: list[str] = []
            try:
                modal = self.selectors.locate_success_modal(self.page)
                for i in range(min(modal.count(), 6)):
                    try:
                        node = modal.nth(i)
                        if node.is_visible():
                            texts.append(_as_text(node.inner_text(timeout=1000)))
                    except Exception:
                        continue
            except Exception:
                pass
            # Do NOT scan the full page body — fixture rows show ``ID: <game_id>``.
            for text in texts:
                tid = extract_sportybet_ticket_id_from_modal(
                    text, reject_ids=rejected
                )
                if tid:
                    return tid
                # Log when a candidate was rejected as a game id.
                loose = re.search(
                    r"Ticket\s*(?:Details\s*\(\s*)?ID\s*[:#)]?\s*(\d{4,})",
                    text or "",
                    flags=re.I,
                )
                if loose and loose.group(1).strip() in set(rejected):
                    logger.info(
                        "Ignoring SportyBet ticket id %s (equals a leg game id)",
                        loose.group(1).strip(),
                    )
            time.sleep(0.2)
        return None

    def _close_post_place_modal(self, *, timeout_s: float = 6.0) -> bool:
        """Dismiss the success / booking modal after capturing the code."""
        # Reuse booking-modal close path (same Close / × controls).
        closed = self._close_booking_modal(
            wait_for_stake=False, timeout_s=timeout_s
        )
        if closed:
            return True
        try:
            modal = self.selectors.locate_success_modal(self.page)
            for i in range(min(modal.count(), 4)):
                try:
                    node = modal.nth(i)
                    if not node.is_visible():
                        continue
                    close = self.selectors.locate_booking_modal_close(
                        self.page, root=node
                    )
                    if close.count() > 0 and close.first.is_visible():
                        close.first.click(timeout=2000)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        # Escape / click outside as last resort.
        try:
            self.page.keyboard.press("Escape")
            time.sleep(0.2)
        except Exception:
            pass
        return False

    def capture_ticket_id_from_history_fallback(
        self,
        *,
        legs: Sequence[Any],
        stake_ngn: float,
        total_odds: float,
        reject_ids: Optional[Sequence[str]] = None,
        return_to_tournament: bool = True,
    ) -> Optional[str]:
        """
        Read-only Bet History / Open Bets fallback for the SportyBet ticket ID.

        Matches on leg Game IDs + pick side, stake, total odds (and placement
        window via the shared matcher). Never invents a booking code. Never
        clicks Cashout, Delete, Place, Confirm, or Book a Bet.
        """
        from tt_elite_bot.booking_code_capture import match_history_for_ticket_id
        from tt_elite_bot.bet_history import pick_side_from_leg_payload

        # Build a synthetic local ticket dict for the matcher.
        leg_payloads: list[dict[str, Any]] = []
        for leg in legs or []:
            if isinstance(leg, dict):
                leg_payloads.append(dict(leg))
                continue
            # CleanLeg-like objects from placement.
            match = getattr(leg, "match", None)
            payload: dict[str, Any] = {
                "selection": getattr(leg, "selection", None)
                or getattr(match, "selection", None)
                or getattr(match, "player_a", None),
                "game_id": getattr(match, "game_id", None)
                or getattr(leg, "game_id", None),
                "match_id": getattr(match, "match_id", None)
                or getattr(leg, "match_id", None),
                "player_a": getattr(match, "player_a", None),
                "player_b": getattr(match, "player_b", None),
                "odds": getattr(leg, "odds", None)
                or getattr(match, "odds", None),
            }
            side = pick_side_from_leg_payload(payload)
            if side:
                payload["pick_side"] = side
            leg_payloads.append(payload)

        open_ticket: dict[str, Any] = {
            "legs": leg_payloads,
            "stake_ngn": float(stake_ngn or 0),
            "booking_odds": float(total_odds or 0),
            "total_odds": float(total_odds or 0),
            "status": "open",
            "mode": "live",
        }
        try:
            history = self.read_bet_history_tickets(
                views=("Unsettled", "Open", "Running", "Pending"),
                navigate=True,
                return_to_tournament=return_to_tournament,
                open_tickets=[open_ticket],
                require_settled=False,
            )
        except Exception as exc:
            logger.warning("History ticket-id fallback scrape failed: %s", exc)
            return None

        hit = match_history_for_ticket_id(
            open_ticket, history, settings=self.settings
        )
        if hit is None:
            return None
        tid = str(hit.ticket_id or "").strip()
        if not tid:
            return None
        rejected = {str(x).strip() for x in (reject_ids or []) if str(x).strip()}
        if tid in rejected:
            logger.info(
                "Ignoring History ticket id %s (equals a leg game id)", tid
            )
            return None
        return tid

    def backfill_sportybet_ticket_ids(
        self,
        open_tickets: Sequence[dict[str, Any]],
        *,
        navigate: bool = True,
        return_to_tournament: bool = True,
        activity_log: Optional[Any] = None,
    ) -> dict[str, str]:
        """
        Fill ``sportybet_ticket_id`` for open local tickets missing a booking
        code. Booking codes are never invented — History never shows them.

        Returns mapping of local ``ticket_id`` → SportyBet ticket id.
        Read-only: never Cashout / Delete / Place.
        """
        from tt_elite_bot.booking_code_capture import (
            match_history_for_ticket_id,
            needs_ticket_id_backfill,
        )
        from tt_elite_bot.bet_history import ticket_display_label

        targets = [
            dict(t)
            for t in (open_tickets or [])
            if isinstance(t, dict) and needs_ticket_id_backfill(t)
        ]
        if not targets:
            return {}

        def _alog(msg: str, *, level: str = "info") -> None:
            logger.info("%s", msg)
            if activity_log is None:
                return
            try:
                activity_log(str(msg), level=level, category="settle")
            except TypeError:
                try:
                    activity_log(str(msg), category="settle")
                except Exception:
                    pass
            except Exception:
                pass

        _alog(
            "Ticket-id backfill: "
            f"{len(targets)} open ticket(s) missing booking code + sportybet id "
            f"labels={[ticket_display_label(t) for t in targets[:12]]}"
        )
        try:
            history = self.read_bet_history_tickets(
                views=("Unsettled", "Open", "Running", "Pending"),
                navigate=navigate,
                return_to_tournament=return_to_tournament,
                open_tickets=targets,
                activity_log=activity_log,
                require_settled=False,
            )
        except Exception as exc:
            _alog(f"Ticket-id backfill scrape failed: {exc}", level="warning")
            return {}

        filled: dict[str, str] = {}
        for ticket in targets:
            local_id = str(ticket.get("ticket_id") or "").strip()
            if not local_id:
                continue
            hit = match_history_for_ticket_id(
                ticket, history, settings=self.settings
            )
            if hit is None:
                continue
            sb = str(hit.ticket_id or "").strip()
            if not sb:
                continue
            filled[local_id] = sb
            _alog(
                f"Ticket-id backfill: {ticket_display_label(ticket)} "
                f"→ sportybet_ticket_id={sb}"
            )
        return filled

    @staticmethod
    def _lifecycle_blocked_result(reason: str) -> "PlaceResult":
        return PlaceResult(
            placed=False,
            aborted=True,
            reason=f"placement blocked: {reason}",
            reason_code=REASON_LIFECYCLE_BLOCKED,
            place_clicked=False,
        )

    def _best_effort_clear_after_block(self) -> None:
        try:
            self.clear_betslip(require_empty=False)
        except Exception:
            pass

    def place_bet(
        self,
        legs: list[CleanLeg],
        stake_ngn: float,
        *,
        drift_checker,
        expected_total_odds: float,
        navigate: bool = True,
        min_total_odds: float | None = None,
    ) -> PlaceResult:
        """
        Live placement with pre-confirm odds-drift abort.
        drift_checker(expected_legs, slip_legs, slip_total_odds, slip_stake, planned_stake)
        → object with .ok and .reasons

        Pass ``min_total_odds`` (e.g. 1.0) for single-leg test placements that
        cannot clear the multi-leg acca floor.
        """
        # Lowest-layer lifecycle gate (pause / pending / disabled → no click).
        blocked = lifecycle_placement_block(self.settings)
        if blocked:
            return self._lifecycle_blocked_result(blocked)
        if navigate:
            self.ensure_on_tt_elite_page(force=True)
        else:
            self.ensure_on_tt_elite_page(force=False)
        self.wait_for_betslip_loading(timeout_s=12.0)
        self.assert_session_ok()
        # Order: prior Book Bet may have left a Booking Code modal up — dismiss
        # it before rebuilding the slip / filling stake / Place Bet.
        self._close_booking_modal(wait_for_stake=True, timeout_s=10.0)
        try:
            self._prepare_betslip_for_legs(legs)
        except LegLockedError as exc:
            shot = self.save_placement_failure_artifacts("leg_locked")
            try:
                self.clear_betslip(require_empty=False)
            except Exception:
                pass
            return PlaceResult(
                placed=False,
                aborted=True,
                reason=str(exc),
                screenshot_path=shot,
                reason_code=getattr(exc, "reason_code", None) or REASON_LEG_LOCKED,
                place_clicked=False,
                conflict_match_keys=[exc.match_key] if exc.match_key else None,
            )
        self.set_stake(stake_ngn)
        time.sleep(0.4)
        self.wait_for_betslip_loading(timeout_s=12.0)

        # Odds may have changed while the slip was building — Accept when still
        # inside the allowed band / min total (PR #20 only covered clear_betslip).
        accepted_pre, abort_pre = self.try_accept_odds_changes(
            legs, min_total_odds=min_total_odds
        )
        if abort_pre is not None:
            return abort_pre
        if accepted_pre:
            time.sleep(0.3)

        slip_legs, slip_total, slip_stake = self.read_betslip()
        self._stamp_slip_legs_from_expected(legs, slip_legs)
        # Track the latest betslip odds through Accept/Confirm so Telegram /
        # ledger can report the price actually played.
        played_legs = list(slip_legs or [])
        played_total = float(slip_total or 0.0) or None

        if len(slip_legs) != len(legs):
            shot = self.save_placement_failure_artifacts("place_bet_leg_count_mismatch")
            self.clear_betslip(require_empty=False)
            return PlaceResult(
                placed=False,
                aborted=True,
                reason=(
                    f"Betslip leg count mismatch: slip={len(slip_legs)} "
                    f"expected={len(legs)}"
                ),
                screenshot_path=shot,
                reason_code=REASON_INFRA_LEG_COUNT,
                place_clicked=False,
                drift_reasons=[
                    f"slip_legs={[s.get('selection') for s in slip_legs]}"
                ],
            )

        drift = drift_checker(
            legs,
            slip_legs=slip_legs,
            slip_total_odds=slip_total or expected_total_odds,
            slip_stake=slip_stake or stake_ngn,
            planned_stake=stake_ngn,
            min_total_odds=min_total_odds,
        )
        if not drift.ok:
            logger.warning(
                "Odds-drift abort: %s | slip=%s total=%.4f stake=%.2f",
                drift.reasons,
                [
                    {
                        "sel": s.get("selection"),
                        "odds": s.get("odds"),
                        "id": s.get("match_id"),
                    }
                    for s in slip_legs
                ],
                float(slip_total or 0),
                float(slip_stake or 0),
            )
            shot = self.save_placement_failure_artifacts("odds_drift_abort")
            self.clear_betslip(require_empty=False)
            return PlaceResult(
                placed=False,
                aborted=True,
                reason="odds-drift abort",
                screenshot_path=shot,
                drift_reasons=list(drift.reasons),
                reason_code=REASON_ODDS_DRIFT,
                place_clicked=False,
            )

        def _click_place_control() -> bool:
            place = self._locate_place_bet()
            if place.count() == 0:
                return False
            try:
                place.first.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            try:
                place.first.click(timeout=5000)
            except Exception:
                place.first.click(timeout=5000, force=True)
            return True

        # Confirm / Place Bet — re-check lifecycle right before the click.
        blocked = lifecycle_placement_block(self.settings)
        if blocked:
            self._best_effort_clear_after_block()
            return self._lifecycle_blocked_result(blocked)
        if not _click_place_control():
            shot = self.save_placement_failure_artifacts("place_bet_missing")
            self.clear_betslip(require_empty=False)
            return PlaceResult(
                placed=False,
                aborted=True,
                reason=(
                    f"Place/Confirm button not found; "
                    f"page.url={self._page_url()!r}; "
                    f"betslip_count={self._betslip_selection_count()}"
                ),
                screenshot_path=shot,
                reason_code=REASON_INFRA_BUTTON,
                place_clicked=False,
            )

        place_clicked = True
        time.sleep(0.8)

        # Post-Place odds-changed prompt: Accept (if still placeable) and retry
        # Place Bet once — never treat a successful Accept as failure.
        accepted_post, abort_post = self.try_accept_odds_changes(
            legs, min_total_odds=min_total_odds
        )
        if abort_post is not None:
            abort_post.place_clicked = True
            return abort_post
        if accepted_post:
            time.sleep(0.4)
            slip_legs_post, slip_total_post, _ = self.read_betslip()
            self._stamp_slip_legs_from_expected(legs, slip_legs_post)
            if slip_legs_post:
                played_legs = list(slip_legs_post)
            if slip_total_post:
                played_total = float(slip_total_post)
            blocked = lifecycle_placement_block(self.settings)
            if blocked:
                self._best_effort_clear_after_block()
                return self._lifecycle_blocked_result(blocked)
            if not _click_place_control():
                shot = self.save_placement_failure_artifacts(
                    "place_bet_missing_after_accept"
                )
                try:
                    self.clear_betslip(require_empty=False)
                except Exception:
                    pass
                return PlaceResult(
                    placed=False,
                    aborted=True,
                    reason=(
                        "Place/Confirm button not found after Accept Changes; "
                        f"page.url={self._page_url()!r}"
                    ),
                    screenshot_path=shot,
                    reason_code=REASON_INFRA_BUTTON,
                    place_clicked=True,
                )
            time.sleep(0.8)

        # Optional second confirm ("About to pay NGN …")
        balance_before = self._peek_header_balance()
        try:
            confirm = self._locate_confirm_bet()
            confirm_visible = False
            try:
                confirm_visible = (
                    confirm.count() > 0 and confirm.first.is_visible()
                )
            except Exception:
                confirm_visible = confirm.count() > 0
            if confirm_visible:
                # Re-check drift right before final confirm
                slip_legs2, slip_total2, slip_stake2 = self.read_betslip()
                self._stamp_slip_legs_from_expected(legs, slip_legs2)
                if slip_legs2:
                    played_legs = list(slip_legs2)
                if slip_total2:
                    played_total = float(slip_total2)
                # Accept Changes may appear again on the confirm step.
                accepted_confirm, abort_confirm = self.try_accept_odds_changes(
                    legs, min_total_odds=min_total_odds
                )
                if abort_confirm is not None:
                    abort_confirm.place_clicked = True
                    return abort_confirm
                if accepted_confirm:
                    slip_legs2, slip_total2, slip_stake2 = self.read_betslip()
                    self._stamp_slip_legs_from_expected(legs, slip_legs2)
                    if slip_legs2:
                        played_legs = list(slip_legs2)
                    if slip_total2:
                        played_total = float(slip_total2)
                drift2 = drift_checker(
                    legs,
                    slip_legs=slip_legs2 or slip_legs,
                    slip_total_odds=slip_total2 or slip_total,
                    slip_stake=slip_stake2 or slip_stake or stake_ngn,
                    planned_stake=stake_ngn,
                    min_total_odds=min_total_odds,
                )
                if not drift2.ok:
                    logger.warning(
                        "Pre-confirm odds-drift abort: %s | slip=%s "
                        "total=%.4f stake=%.2f",
                        drift2.reasons,
                        [
                            {
                                "sel": s.get("selection"),
                                "odds": s.get("odds"),
                                "id": s.get("match_id"),
                            }
                            for s in (slip_legs2 or slip_legs)
                        ],
                        float(slip_total2 or slip_total or 0),
                        float(slip_stake2 or slip_stake or 0),
                    )
                    shot = self.save_placement_failure_artifacts(
                        "odds_drift_abort_preconfirm"
                    )
                    self.clear_betslip(require_empty=False)
                    # Place was already clicked once — keep lock.
                    return PlaceResult(
                        placed=False,
                        aborted=True,
                        reason="odds-drift abort (pre-confirm)",
                        screenshot_path=shot,
                        drift_reasons=list(drift2.reasons),
                        reason_code=REASON_ODDS_DRIFT,
                        place_clicked=True,
                    )
                try:
                    confirm.first.click(timeout=5000)
                except Exception:
                    confirm.first.click(timeout=5000, force=True)
                time.sleep(0.8)
        except Exception as exc:
            logger.debug("Second confirm skipped: %s", exc)

        daily_limit = self._detect_place_daily_limit(legs)
        if daily_limit is not None:
            shot = self.save_placement_failure_artifacts(
                "place_bet_sportybet_daily_limit"
            )
            try:
                logs_dir = Path(self.settings.artifacts_dir) / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                log_shot = logs_dir / shot.name
                if shot.resolve() != log_shot.resolve():
                    log_shot.write_bytes(shot.read_bytes())
                    shot = log_shot
            except Exception as exc:
                logger.debug("Daily-limit screenshot copy to logs skipped: %s", exc)
            daily_limit.screenshot_path = shot
            try:
                self.clear_betslip(require_empty=False)
            except Exception as exc:
                logger.debug("Post-daily-limit clear_betslip skipped: %s", exc)
            return daily_limit

        conflict = self._detect_place_conflict(legs)
        if conflict is not None:
            shot = self.save_placement_failure_artifacts("place_bet_leg_conflict")
            conflict.screenshot_path = shot
            try:
                self.clear_betslip(require_empty=False)
            except Exception as exc:
                logger.debug("Post-conflict clear_betslip skipped: %s", exc)
            return conflict

        success = self._detect_place_success(before_balance=balance_before)
        # Live booking/share code lives ONLY on the post-Confirm success modal.
        # Do not close, clear, or navigate until the code is read or the
        # bounded timeout elapses. Never use Book a Bet after live Place.
        reject_game_ids: list[str] = []
        for leg in played_legs or []:
            if not isinstance(leg, dict):
                continue
            for key in ("game_id", "match_id"):
                raw = str(leg.get(key) or "").strip()
                if not raw:
                    continue
                m = re.match(r"^(?:id:)?(\d+)$", raw, flags=re.I)
                if m:
                    reject_game_ids.append(m.group(1))

        booking_code = self._read_post_place_booking_code(
            timeout_s=DEFAULT_POST_PLACE_CODE_TIMEOUT_S
        )
        # Ticket Details ID from the same modal (while still open).
        sportybet_ticket_id = self._read_post_place_sportybet_ticket_id(
            timeout_s=4.0, reject_ids=reject_game_ids
        )
        if booking_code:
            logger.info("Post-place booking code captured: %s", booking_code)
        else:
            logger.warning(
                "Post-place booking code not found after %.0fs — "
                "leaving booking_code missing (never invent a fake code); "
                "will try read-only ticket-id fallback from History/Open Bets",
                DEFAULT_POST_PLACE_CODE_TIMEOUT_S,
            )
            self._dump_post_place_modal_forensics("post_place_no_booking")
        if sportybet_ticket_id:
            logger.info(
                "Post-place SportyBet ticket id captured: %s",
                sportybet_ticket_id,
            )

        try:
            self._close_post_place_modal(timeout_s=6.0)
        except Exception as exc:
            logger.debug("Post-place modal close skipped: %s", exc)

        # Read-only History / Open Bets fallback: ticket ID only, never a code.
        if not sportybet_ticket_id:
            try:
                sportybet_ticket_id = self.capture_ticket_id_from_history_fallback(
                    legs=played_legs or [],
                    stake_ngn=float(stake_ngn or 0),
                    total_odds=float(played_total or expected_total_odds or 0),
                    reject_ids=reject_game_ids,
                )
            except Exception as exc:
                logger.warning(
                    "Post-place ticket-id History fallback failed: %s", exc
                )
            if sportybet_ticket_id:
                logger.info(
                    "Post-place SportyBet ticket id from History/Open Bets: %s",
                    sportybet_ticket_id,
                )

        shot = self.screenshot(
            "place_bet_done" if success else "place_bet_submitted"
        )
        try:
            self.clear_betslip(require_empty=False)
        except Exception as exc:
            logger.debug("Post-place clear_betslip skipped: %s", exc)
        return PlaceResult(
            placed=True,
            aborted=False,
            reason="submitted" if success else "submitted (success toast not seen)",
            screenshot_path=shot,
            reason_code=REASON_OK,
            place_clicked=place_clicked,
            booking_code=booking_code,
            sportybet_ticket_id=sportybet_ticket_id,
            slip_total_odds=played_total,
            slip_legs=played_legs or None,
        )

    def _read_place_feedback_text(self) -> str:
        """Best-effort toast / error / modal text after Place Bet."""
        chunks: list[str] = []
        try:
            toast = self.page.locator(self.selectors.success_toast)
            if toast.count() > 0:
                for i in range(min(toast.count(), 4)):
                    try:
                        t = toast.nth(i).inner_text(timeout=800).strip()
                        if t:
                            chunks.append(t)
                    except Exception:
                        continue
        except Exception:
            pass
        try:
            err = self.page.locator(
                "[class*='toast'], [class*='Toast'], [class*='error'], "
                "[class*='Error'], [class*='message'], [role='alert']"
            )
            for i in range(min(err.count(), 8)):
                try:
                    t = err.nth(i).inner_text(timeout=600).strip()
                    if t and t not in chunks:
                        chunks.append(t)
                except Exception:
                    continue
        except Exception:
            pass
        return "\n".join(chunks)

    def _save_daily_limit_text_artifact(self, feedback: str, label: str) -> Optional[Path]:
        """Persist raw SportyBet limit toast/modal text under artifacts/logs."""
        try:
            logs_dir = Path(self.settings.artifacts_dir) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            path = self._artifact_stamp(label, "_limit.txt")
            path = logs_dir / path.name
            path.write_text(feedback or "", encoding="utf-8")
            return path
        except Exception as exc:
            logger.warning("Could not write daily-limit text artifact: %s", exc)
            return None

    def _detect_place_daily_limit(
        self, legs: list[CleanLeg]
    ) -> Optional[PlaceResult]:
        """
        After Place click, detect SportyBet daily/account bet-limit rejection.

        Exact site copy is unknown — match generic limit/maximum/exceeded
        keywords, save raw text + screenshot artifacts, and return
        ``sportybet_daily_limit`` (no endless retry).
        """
        feedback = self._read_place_feedback_text()
        if not is_daily_limit_text(feedback):
            return None

        text_path = self._save_daily_limit_text_artifact(
            feedback, "place_bet_sportybet_daily_limit"
        )
        raw = (feedback or "").strip()
        reason = (
            f"{REASON_SPORTYBET_DAILY_LIMIT}: {raw[:400] or 'limit toast/modal'}"
        )
        if text_path is not None:
            reason = f"{reason} [text={text_path.name}]"
        logger.warning(
            "Place Bet declined with SportyBet daily/account limit: %s", reason
        )
        return PlaceResult(
            placed=False,
            aborted=True,
            reason=reason,
            reason_code=REASON_SPORTYBET_DAILY_LIMIT,
            place_clicked=True,
            conflict_match_keys=[leg.match_key for leg in legs],
        )

    def _detect_place_conflict(
        self, legs: list[CleanLeg]
    ) -> Optional[PlaceResult]:
        """
        After Place click, inspect toast/error text for decline patterns.

        Patterns are configurable via Settings.place_decline_patterns.
        Returns a LEG_CONFLICT PlaceResult when matched; else None.
        Daily/account limit text is handled by ``_detect_place_daily_limit``.
        """
        feedback = self._read_place_feedback_text()
        if is_daily_limit_text(feedback):
            # Prefer the dedicated daily-limit path (caller checks it first).
            return None
        patterns = self.settings.decline_patterns_list()
        if not match_decline_text(feedback, patterns=patterns or None):
            return None

        conflict_keys: list[str] = []
        lower = feedback.lower()
        for leg in legs:
            sel = (leg.selection or "").strip().lower()
            if sel and sel in lower:
                conflict_keys.append(leg.match_key)
            else:
                # Also match either player name appearing in the decline text.
                for name in (leg.match.player_a, leg.match.player_b):
                    token = (name or "").strip().lower()
                    if token and token in lower:
                        conflict_keys.append(leg.match_key)
                        break
        # If we cannot identify which leg, treat all ticket legs as conflicting.
        if not conflict_keys:
            conflict_keys = [leg.match_key for leg in legs]

        reason = f"LEG_CONFLICT: {feedback.strip()[:240] or 'decline toast'}"
        logger.warning("Place Bet declined with conflict: %s", reason)
        return PlaceResult(
            placed=False,
            aborted=True,
            reason=reason,
            reason_code=REASON_LEG_CONFLICT,
            place_clicked=True,
            conflict_match_keys=list(dict.fromkeys(conflict_keys)),
        )
