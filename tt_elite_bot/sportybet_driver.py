"""Playwright page-object driver for SportyBet Nigeria (persistent Chromium profile)."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tt_elite_bot.config import Settings
from tt_elite_bot.selectors import DEFAULT_SELECTORS, SportyBetSelectors
from tt_elite_bot.strategy import CleanLeg, MatchCandidate

logger = logging.getLogger(__name__)


class SessionWallError(RuntimeError):
    """Raised when signed out, captcha, or OTP wall is detected."""

    def __init__(self, kind: str, detail: str = "") -> None:
        self.kind = kind
        super().__init__(f"Session wall ({kind}): {detail}")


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
        self.selectors = selectors or DEFAULT_SELECTORS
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

    def goto_tournament(self) -> None:
        """Navigate to the configured TT Elite Series URL and wait for DOM."""
        self.page.goto(self.settings.sportybet_url, wait_until="domcontentloaded")
        time.sleep(2)

    # --- screenshots / inspect ---

    def screenshot(self, label: str) -> Path:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe = re.sub(r"[^a-zA-Z0-9_\-]+", "_", label)[:60]
        path = self.settings.artifacts_dir / f"{ts}_{safe}.png"
        self.settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(path), full_page=True)
        return path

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

    def detect_session_wall(self) -> Optional[str]:
        """Return wall kind if signed out / captcha / OTP, else None."""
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
        # Login CTA visible while balance missing → signed out
        try:
            login_visible = (
                self.page.locator(sel.login_button).count() > 0
                and self.page.locator(sel.login_button).first.is_visible()
            )
            balance_visible = sel.locate_balance(self.page).count() > 0
            if login_visible and not balance_visible:
                return "signed_out"
        except Exception:
            pass
        return None

    def assert_session_ok(self) -> None:
        wall = self.detect_session_wall()
        if wall:
            self.screenshot(f"session_wall_{wall}")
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
    def _parse_ngn(text: str) -> float:
        cleaned = text.replace(",", "").replace("₦", "").replace("NGN", "")
        cleaned = re.sub(r"[^\d.]", " ", cleaned)
        nums = re.findall(r"\d+(?:\.\d+)?", cleaned)
        if not nums:
            return 0.0
        return float(nums[0])

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        """
        Read wallet balance + open-bets count.

        By default navigates to the TT Elite URL first — a fresh persistent
        context opens on about:blank, where balance nodes never exist.
        """
        if navigate:
            self.goto_tournament()
        self.assert_session_ok()
        raw = ""
        loc = self.selectors.locate_balance(self.page)
        if loc.count() > 0:
            raw = loc.first.inner_text(timeout=5000)
        available = self._parse_ngn(raw)
        # Open bets count is best-effort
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
            available_ngn=available, open_bets=open_bets, raw_text=raw
        )

    # --- scrape ---

    def scrape_upcoming_matches(self) -> list[MatchCandidate]:
        self.goto_tournament()
        self.assert_session_ok()

        candidates: list[MatchCandidate] = []
        rows = self.page.locator(self.selectors.match_row)
        count = min(rows.count(), 80)
        for i in range(count):
            row = rows.nth(i)
            try:
                names = row.locator(self.selectors.team_name)
                if names.count() < 2:
                    # Fallback: split row text lines
                    text = row.inner_text(timeout=2000)
                    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                    if len(lines) < 2:
                        continue
                    player_a, player_b = lines[0], lines[1]
                else:
                    player_a = names.nth(0).inner_text(timeout=2000).strip()
                    player_b = names.nth(1).inner_text(timeout=2000).strip()

                odds_btns = row.locator(self.selectors.odds_button)
                if odds_btns.count() < 2:
                    continue
                odd_a_txt = odds_btns.nth(0).inner_text(timeout=2000)
                odd_b_txt = odds_btns.nth(1).inner_text(timeout=2000)
                odd_a = float(
                    re.findall(r"\d+(?:\.\d+)?", odd_a_txt.replace(",", ""))[0]
                )
                odd_b = float(
                    re.findall(r"\d+(?:\.\d+)?", odd_b_txt.replace(",", ""))[0]
                )

                start_time = None
                tloc = row.locator(self.selectors.kickoff_time)
                if tloc.count() > 0:
                    start_time = tloc.first.inner_text(timeout=1000).strip()

                match_id = f"{player_a}|{player_b}|{start_time or i}".lower()

                # Emit both sides as candidates; strategy filters odds
                candidates.append(
                    MatchCandidate(
                        match_id=match_id + "|a",
                        player_a=player_a,
                        player_b=player_b,
                        selection=player_a,
                        odds=odd_a,
                        start_time=start_time,
                    )
                )
                candidates.append(
                    MatchCandidate(
                        match_id=match_id + "|b",
                        player_a=player_a,
                        player_b=player_b,
                        selection=player_b,
                        odds=odd_b,
                        start_time=start_time,
                    )
                )
            except Exception as exc:
                logger.debug("Skipping row %s: %s", i, exc)
                continue

        self.screenshot("scrape_upcoming")
        return candidates

    # --- betslip hygiene ---

    def clear_betslip(self) -> None:
        try:
            loc = self.selectors.locate_remove_all(self.page)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=3000)
                time.sleep(0.5)
        except Exception as exc:
            logger.debug("Remove All click skipped: %s", exc)

    def _click_selection(self, leg: CleanLeg) -> None:
        """Find the match row and click the outcome matching selection odds/name."""
        rows = self.page.locator(self.selectors.match_row)
        target = leg.selection.lower()
        for i in range(min(rows.count(), 80)):
            row = rows.nth(i)
            try:
                text = row.inner_text(timeout=1500).lower()
                if target not in text:
                    continue
                # Click the odds button whose text matches leg.odds closely
                odds_btns = row.locator(self.selectors.odds_button)
                for j in range(odds_btns.count()):
                    btn = odds_btns.nth(j)
                    btn_txt = btn.inner_text(timeout=1000)
                    nums = re.findall(r"\d+(?:\.\d+)?", btn_txt.replace(",", ""))
                    if not nums:
                        continue
                    if abs(float(nums[0]) - leg.odds) < 0.021:
                        # Prefer button near selection name index
                        btn.click(timeout=3000)
                        return
                # Fallback: click first/second based on which player
                if (
                    leg.selection.lower() == leg.match.player_a.lower()
                    and odds_btns.count() > 0
                ):
                    odds_btns.nth(0).click(timeout=3000)
                    return
                if odds_btns.count() > 1:
                    odds_btns.nth(1).click(timeout=3000)
                    return
            except Exception:
                continue
        raise RuntimeError(
            f"Could not click selection for {leg.selection} @ {leg.odds}"
        )

    def read_betslip(self) -> tuple[list[dict[str, Any]], float, float]:
        """Return (legs, total_odds, stake). Best-effort DOM parse."""
        legs: list[dict[str, Any]] = []
        items = self.page.locator(self.selectors.betslip_leg)
        for i in range(items.count()):
            item = items.nth(i)
            try:
                text = item.inner_text(timeout=2000)
                odds_m = re.findall(r"\d+\.\d+", text.replace(",", ""))
                odds = float(odds_m[-1]) if odds_m else 0.0
                legs.append(
                    {
                        "match_id": "",  # filled by caller if needed
                        "selection": text.splitlines()[0] if text else "",
                        "odds": odds,
                        "raw": text,
                    }
                )
            except Exception:
                continue

        total_odds = 1.0
        for leg in legs:
            total_odds *= float(leg["odds"]) or 1.0
        # Try dedicated total odds node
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
            sloc = self.page.locator(self.selectors.stake_input)
            if sloc.count() > 0:
                val = sloc.first.input_value(timeout=2000)
                stake = float(re.sub(r"[^\d.]", "", val) or 0)
        except Exception:
            pass

        return legs, round(total_odds, 4), stake

    def set_stake(self, stake_ngn: float) -> None:
        sloc = self.page.locator(self.selectors.stake_input)
        if sloc.count() == 0:
            raise RuntimeError("Stake input not found")
        sloc.first.fill("")
        sloc.first.fill(f"{stake_ngn:.2f}")

    def book_bet(
        self, legs: list[CleanLeg], stake_ngn: float, *, navigate: bool = True
    ) -> BookResult:
        """
        Dry-run booking code flow:
        clear slip → add legs → set stake → Book a Bet → capture 6-char code → clear slip.
        Places ZERO real money.
        """
        if navigate:
            self.goto_tournament()
        self.assert_session_ok()
        self.clear_betslip()
        for leg in legs:
            self._click_selection(leg)
            time.sleep(0.3)
        self.set_stake(stake_ngn)
        time.sleep(0.3)

        # Click Book a Bet
        book_btn = self.page.locator(self.selectors.book_a_bet)
        if book_btn.count() == 0:
            self.screenshot("book_bet_missing")
            raise RuntimeError("Book a Bet button not found")
        book_btn.first.click(timeout=5000)
        time.sleep(1.0)

        code = self._read_booking_code()
        slip_legs, total_odds, slip_stake = self.read_betslip()
        # Align match_ids from intended legs when possible
        for i, leg in enumerate(legs):
            if i < len(slip_legs):
                slip_legs[i]["match_id"] = leg.match_id
                slip_legs[i]["selection"] = leg.selection

        shot = self.screenshot(f"booking_{code or 'unknown'}")
        self.clear_betslip()

        if not code or len(code) != 6:
            raise RuntimeError(f"Failed to capture 6-char booking code (got {code!r})")

        return BookResult(
            booking_code=code,
            total_odds=total_odds or 0.0,
            stake_ngn=slip_stake or stake_ngn,
            legs=slip_legs,
            screenshot_path=shot,
        )

    def _read_booking_code(self) -> str:
        # Prefer dedicated node
        try:
            loc = self.selectors.locate_booking_code(self.page)
            if loc.count() > 0:
                text = loc.first.inner_text(timeout=3000).strip()
                m = re.search(r"\b([A-Z0-9]{6})\b", text.upper())
                if m:
                    return m.group(1)
        except Exception:
            pass
        # Fallback: scan page text
        try:
            body = self.page.locator("body").inner_text(timeout=3000)
            # Prefer codes near 'booking'
            near = re.search(
                r"booking(?:\s*code)?[^A-Z0-9]{0,20}([A-Z0-9]{6})",
                body,
                flags=re.I,
            )
            if near:
                return near.group(1).upper()
            m = re.search(r"\b([A-Z0-9]{6})\b", body.upper())
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    def place_bet(
        self,
        legs: list[CleanLeg],
        stake_ngn: float,
        *,
        drift_checker,
        expected_total_odds: float,
        navigate: bool = True,
    ) -> PlaceResult:
        """
        Live placement with pre-confirm odds-drift abort.
        drift_checker(expected_legs, slip_legs, slip_total_odds, slip_stake, planned_stake)
        → object with .ok and .reasons
        """
        if navigate:
            self.goto_tournament()
        self.assert_session_ok()
        self.clear_betslip()
        for leg in legs:
            self._click_selection(leg)
            time.sleep(0.3)
        self.set_stake(stake_ngn)
        time.sleep(0.4)

        slip_legs, slip_total, slip_stake = self.read_betslip()
        # Stamp expected match_ids onto slip legs by order / selection name
        for i, leg in enumerate(legs):
            matched = None
            for s in slip_legs:
                if leg.selection.lower() in str(s.get("selection", "")).lower():
                    matched = s
                    break
            if matched is None and i < len(slip_legs):
                matched = slip_legs[i]
            if matched is not None:
                matched["match_id"] = leg.match_id
                matched["selection"] = leg.selection
                # Prefer live odds from slip; keep expected if parse failed
                if not matched.get("odds"):
                    matched["odds"] = leg.odds

        drift = drift_checker(
            legs,
            slip_legs=slip_legs,
            slip_total_odds=slip_total or expected_total_odds,
            slip_stake=slip_stake or stake_ngn,
            planned_stake=stake_ngn,
        )
        if not drift.ok:
            shot = self.screenshot("odds_drift_abort")
            self.clear_betslip()
            return PlaceResult(
                placed=False,
                aborted=True,
                reason="odds-drift abort",
                screenshot_path=shot,
                drift_reasons=list(drift.reasons),
            )

        # Confirm / Place Bet
        place = self.page.locator(self.selectors.place_bet)
        if place.count() == 0:
            place = self.page.locator(self.selectors.confirm_bet)
        if place.count() == 0:
            shot = self.screenshot("place_bet_missing")
            self.clear_betslip()
            return PlaceResult(
                placed=False,
                aborted=True,
                reason="Place/Confirm button not found",
                screenshot_path=shot,
            )

        place.first.click(timeout=5000)
        time.sleep(0.8)
        # Optional second confirm
        try:
            confirm = self.page.locator(self.selectors.confirm_bet)
            if confirm.count() > 0 and confirm.first.is_visible():
                # Re-check drift right before final confirm
                slip_legs2, slip_total2, slip_stake2 = self.read_betslip()
                for i, leg in enumerate(legs):
                    if i < len(slip_legs2):
                        slip_legs2[i]["match_id"] = leg.match_id
                        slip_legs2[i]["selection"] = leg.selection
                drift2 = drift_checker(
                    legs,
                    slip_legs=slip_legs2 or slip_legs,
                    slip_total_odds=slip_total2 or slip_total,
                    slip_stake=slip_stake2 or slip_stake or stake_ngn,
                    planned_stake=stake_ngn,
                )
                if not drift2.ok:
                    shot = self.screenshot("odds_drift_abort_preconfirm")
                    self.clear_betslip()
                    return PlaceResult(
                        placed=False,
                        aborted=True,
                        reason="odds-drift abort (pre-confirm)",
                        screenshot_path=shot,
                        drift_reasons=list(drift2.reasons),
                    )
                confirm.first.click(timeout=5000)
        except Exception as exc:
            logger.debug("Second confirm skipped: %s", exc)

        shot = self.screenshot("place_bet_done")
        return PlaceResult(
            placed=True,
            aborted=False,
            reason="submitted",
            screenshot_path=shot,
        )
