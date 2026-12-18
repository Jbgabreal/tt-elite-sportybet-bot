"""
Credential login for **non-owner** Wagerly customers (D10: live connection).

The owner (Bukola) keeps the manual ``--login`` flow and her existing
``.browser_profile``; this module refuses ``customer_id="owner"``.

Security rules:

* Phone / password / OTP are held only in local variables for the duration of
  one browser fill. They are never logged, persisted, echoed in responses, or
  written to the activity log / audit payloads.
* Each customer gets its own persistent Chromium profile (see
  ``customer.browser_profile_dir``) and its own browser lock.
* Sync Playwright is thread-affine, so every login runs on one dedicated
  worker thread per customer that owns the driver until the flow finishes,
  the OTP step expires, or it is cancelled.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from tt_elite_bot.customer import OWNER_CUSTOMER_ID, validate_customer_id

logger = logging.getLogger(__name__)

# Outcome states (stable API values).
STATE_SIGNED_IN = "signed_in"
STATE_OTP_REQUIRED = "otp_required"
STATE_INVALID_CREDENTIALS = "invalid_credentials"
STATE_INVALID_OTP = "invalid_otp"
STATE_BLOCKED = "blocked"  # captcha / unknown wall needing a human
STATE_BUSY = "busy"
STATE_EXPIRED = "otp_expired"
STATE_ERROR = "error"
STATE_IN_PROGRESS = "login_in_progress"  # start + poll: result not ready yet
STATE_CANCELLED = "cancelled"

# Outcomes that leave the customer disconnected with placement blocked.
FAILURE_STATES = frozenset(
    {STATE_INVALID_CREDENTIALS, STATE_BLOCKED, STATE_ERROR, STATE_EXPIRED, STATE_CANCELLED}
)
# Each HTTP call waits at most this long, then the caller polls GET status.
INITIAL_WAIT_SECONDS = 10.0

OTP_TTL_SECONDS = 300
STEP_TIMEOUT_SECONDS = 45.0  # Wagerly waits 55s (Vercel maxDuration 60s)

PHONE_INPUT_CANDIDATES = (
    "input[name='phone']",
    "input[name='mobile']",
    "input[type='tel']",
    "input[placeholder*='Mobile' i]",
    "input[placeholder*='Phone' i]",
)
PASSWORD_INPUT_CANDIDATES = (
    "input[type='password']",
    "input[name='password']",
)
SUBMIT_CANDIDATES = (
    "button:has-text('Log In')",
    "button:has-text('Login')",
    "button[type='submit']",
)
# Only inputs that are explicitly an OTP / SMS / verification-code field.
# The old broad ``input[placeholder*='code' i]`` / ``input[name*='code' i]``
# matched SportyBet's desktop betslip "Booking Code" box, which is visible on
# every page, so a normal login was reported as ``otp_required``.
OTP_INPUT_CANDIDATES = (
    "input[autocomplete='one-time-code']",
    "input[name*='otp' i]",
    "input[id*='otp' i]",
    "input[placeholder*='otp' i]",
    "input[aria-label*='otp' i]",
    "input[name*='verification' i]",
    "input[id*='verification' i]",
    "input[placeholder*='verification' i]",
    "input[aria-label*='verification' i]",
    "input[placeholder*='sms' i]",
    "input[aria-label*='sms' i]",
    "input[name*='sms' i]",
)
# Never treat these as an OTP field, whatever selector matched.
BOOKING_CODE_EXCLUSION_SELECTOR = (
    "[data-op='desktop-booking-code-input'], "
    "[placeholder*='booking' i], [name*='booking' i], [id*='booking' i], "
    "[aria-label*='booking' i], "
    "[class*='betslip' i] input, [id*='betslip' i] input, "
    "[data-op*='betslip' i] input, [data-op*='booking-code' i]"
)
OTP_CONFIRM_POLLS = 2  # consecutive OTP classifications required

CUSTOMER_LOGIN_HEADLESS_ENV = "TT_ELITE_CUSTOMER_LOGIN_HEADLESS"
OTP_SUBMIT_CANDIDATES = (
    "button:has-text('Verify')",
    "button:has-text('Confirm')",
    "button:has-text('Submit')",
    "button:has-text('Continue')",
    "button[type='submit']",
)
INVALID_CREDENTIALS_RE = re.compile(
    r"incorrect|invalid (?:mobile|phone|password|account)|wrong password|"
    r"not registered|does not exist|password.{0,20}(?:incorrect|wrong)",
    re.I,
)
INVALID_OTP_RE = re.compile(
    r"(?:invalid|incorrect|wrong|expired).{0,20}(?:code|otp)|"
    r"(?:code|otp).{0,20}(?:invalid|incorrect|wrong|expired)",
    re.I,
)
CAPTCHA_RE = re.compile(r"captcha|i'?m not a robot|verify you are human", re.I)


class CredentialLoginRefused(ValueError):
    """Login request rejected before any browser work (owner, bad input)."""


def normalize_ng_phone(raw: object) -> str:
    """Return SportyBet NG local mobile digits (``8012345678``) or raise."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("234"):
        digits = digits[3:]
    if digits.startswith("0"):
        digits = digits[1:]
    if not re.fullmatch(r"[789][01]\d{8}", digits):
        raise CredentialLoginRefused("phone must be a Nigerian mobile number")
    return digits


def normalize_otp(raw: object) -> str:
    code = re.sub(r"\s", "", str(raw or ""))
    if not re.fullmatch(r"\d{4,8}", code):
        raise CredentialLoginRefused("verification code must be 4-8 digits")
    return code


def mask_phone(digits: str) -> str:
    return f"***{digits[-4:]}" if len(digits) >= 4 else "***"


@dataclass
class LoginOutcome:
    state: str
    detail: str = ""
    balance_ngn: Optional[float] = None
    balance_readable: bool = False
    otp_expires_at: Optional[str] = None

    def public(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "detail": self.detail,
            "balance_ngn": self.balance_ngn if self.balance_readable else None,
            "otp_expires_at": self.otp_expires_at,
        }


# ---------------------------------------------------------------- page helpers


def _first_visible(page: Any, candidates: tuple[str, ...]) -> Any:
    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def customer_login_headed(env: Optional[dict[str, str]] = None) -> bool:
    """Customer login browser is headed unless TT_ELITE_CUSTOMER_LOGIN_HEADLESS is truthy."""
    source = os.environ if env is None else env
    raw = str(source.get(CUSTOMER_LOGIN_HEADLESS_ENV, "") or "").strip().lower()
    return raw not in ("1", "true", "yes", "on")


def _is_booking_code_input(el: Any) -> bool:
    """True for SportyBet's betslip Booking Code box (never an OTP field)."""
    try:
        return bool(
            el.evaluate(
                """(e, sel) => {
                    try { if (e.matches(sel)) return true; } catch (_) {}
                    const vals = ['placeholder', 'name', 'id', 'aria-label', 'data-op']
                        .map(a => (e.getAttribute(a) || '').toLowerCase());
                    if (vals.some(v => v.includes('booking'))) return true;
                    return !!e.closest(
                        '[class*="betslip" i], [id*="betslip" i], [data-op*="betslip" i], '
                        + '.m-betslip-search, [data-op*="booking-code" i]'
                    );
                }""",
                BOOKING_CODE_EXCLUSION_SELECTOR,
            )
        )
    except Exception:
        # Fall back to attribute reads when evaluate is unavailable.
        for attr in ("placeholder", "name", "id", "aria-label", "data-op"):
            try:
                val = el.get_attribute(attr)
            except Exception:
                val = None
            if val and "booking" in str(val).lower():
                return True
        try:
            data_op = el.get_attribute("data-op")
            if data_op and str(data_op) == "desktop-booking-code-input":
                return True
        except Exception:
            pass
        return False


def _first_visible_otp(page: Any) -> tuple[Any, Optional[str]]:
    """First visible genuine OTP input, skipping booking-code / betslip inputs.

    Returns ``(element, selector)``; selector is a constant, never page data.
    """
    for sel in OTP_INPUT_CANDIDATES:
        try:
            loc = page.locator(sel)
            n = int(loc.count())
        except Exception:
            continue
        for i in range(max(n, 0)):
            try:
                el = loc.nth(i) if hasattr(loc, "nth") else loc.first
                if not el.is_visible():
                    continue
            except Exception:
                continue
            if _is_booking_code_input(el):
                continue
            return el, sel
    return None, None


def _page_text(page: Any) -> str:
    try:
        return str(page.locator("body").inner_text(timeout=3000) or "")
    except Exception:
        return ""


def classify_page(driver: Any) -> str:
    """Classify the current SportyBet page after a login / OTP submit."""
    page = driver.page
    try:
        if driver._header_looks_logged_in():
            return STATE_SIGNED_IN
    except Exception:
        pass
    if _first_visible_otp(page)[0] is not None:
        text = _page_text(page)
        if INVALID_OTP_RE.search(text):
            return STATE_INVALID_OTP
        return STATE_OTP_REQUIRED
    text = _page_text(page)
    if CAPTCHA_RE.search(text):
        return STATE_BLOCKED
    if INVALID_CREDENTIALS_RE.search(text):
        return STATE_INVALID_CREDENTIALS
    return STATE_ERROR


def wait_for_outcome(driver: Any, *, timeout_s: float = 20.0, poll_s: float = 0.5) -> str:
    """Poll until the login result settles.

    ``otp_required`` / ``invalid_otp`` must be seen on OTP_CONFIRM_POLLS
    consecutive polls before it is returned, so a page still transitioning
    after the login submit is not reported as an SMS challenge. Signed-in,
    invalid-credentials and blocked results return immediately.
    """
    deadline = time.monotonic() + timeout_s
    last = classify_page(driver)
    otp_streak = 1 if last in (STATE_OTP_REQUIRED, STATE_INVALID_OTP) else 0
    while time.monotonic() < deadline:
        if last in (STATE_SIGNED_IN, STATE_INVALID_CREDENTIALS, STATE_BLOCKED):
            return last
        if last in (STATE_OTP_REQUIRED, STATE_INVALID_OTP) and otp_streak >= OTP_CONFIRM_POLLS:
            return last
        if last not in (STATE_ERROR, STATE_OTP_REQUIRED, STATE_INVALID_OTP):
            return last
        try:
            driver.page.wait_for_timeout(int(poll_s * 1000))
        except Exception:
            time.sleep(poll_s)
        last = classify_page(driver)
        if last in (STATE_OTP_REQUIRED, STATE_INVALID_OTP):
            otp_streak += 1
        else:
            otp_streak = 0
    return last


ALREADY_SIGNED_IN_WAIT_SECONDS = 8.0


def _logged_in(driver: Any) -> bool:
    try:
        return bool(driver._header_looks_logged_in())
    except Exception:
        return False


def wait_for_session_or_login_form(
    driver: Any, *, timeout_s: float = ALREADY_SIGNED_IN_WAIT_SECONDS, poll_s: float = 0.5
) -> str:
    """After navigation, wait briefly for the header to hydrate.

    Returns ``signed_in`` when the header shows an authenticated session,
    ``login_form`` when the login form / Login button is visible, else ``unknown``.
    """
    page = driver.page
    deadline = time.monotonic() + timeout_s
    while True:
        if _logged_in(driver):
            return "signed_in"
        if _first_visible(page, PASSWORD_INPUT_CANDIDATES) is not None:
            return "login_form"
        try:
            btn = page.locator(driver.selectors.login_button)
            if btn.count() > 0 and btn.first.is_visible():
                return "login_form"
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return "signed_in" if _logged_in(driver) else "unknown"
        try:
            page.wait_for_timeout(int(poll_s * 1000))
        except Exception:
            time.sleep(poll_s)


def fill_credentials(driver: Any, phone_digits: str, password: str) -> bool:
    """Open the login form and submit phone + password (never logged).

    Returns ``False`` without touching any login input when the customer's
    profile is already signed in to SportyBet; ``True`` after submitting.
    """
    page = driver.page
    driver.goto_tournament()
    if wait_for_session_or_login_form(driver) == "signed_in":
        return False
    if _first_visible(page, PASSWORD_INPUT_CANDIDATES) is None:
        btn = page.locator(driver.selectors.login_button)
        if btn.count() == 0:
            raise RuntimeError("SportyBet login button not found")
        btn.first.click(timeout=8000)
        page.wait_for_timeout(800)
    phone_el = _first_visible(page, PHONE_INPUT_CANDIDATES)
    pwd_el = _first_visible(page, PASSWORD_INPUT_CANDIDATES)
    if phone_el is None or pwd_el is None:
        raise RuntimeError("SportyBet login form fields not found")
    phone_el.fill(phone_digits, timeout=5000)
    pwd_el.fill(password, timeout=5000)
    submit = _first_visible(page, SUBMIT_CANDIDATES)
    if submit is None:
        raise RuntimeError("SportyBet login submit button not found")
    submit.click(timeout=8000)
    return True


def fill_otp(driver: Any, code: str) -> None:
    page = driver.page
    el = _first_visible_otp(page)[0]
    if el is None:
        raise RuntimeError("SportyBet verification-code field not found")
    el.fill(code, timeout=5000)
    btn = _first_visible(page, OTP_SUBMIT_CANDIDATES)
    if btn is not None:
        btn.click(timeout=8000)
    else:
        el.press("Enter")


# ---------------------------------------------------------------- worker


@dataclass
class _Pending:
    customer_id: str
    inbox: "queue.Queue[tuple[str, Optional[str]]]"
    outbox: "queue.Queue[LoginOutcome]"
    thread: Optional[threading.Thread] = None
    expires_at: Optional[datetime] = None
    phone_mask: str = ""
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


class CustomerLoginManager:
    """
    One login worker per non-owner customer.

    ``hooks`` bind ledger / lifecycle side effects without importing the service:

    * ``open_driver(customer_id)`` -> context manager yielding a started driver
      on the customer's own profile while holding that customer's browser lock
      (yields None when the lock is busy).
    * ``on_signed_in(customer_id, driver)`` -> LoginOutcome: read balance and
      record the observation in the customer's ledger + lifecycle.
    * ``on_event(customer_id, event, detail)``: redacted audit row.
    """

    def __init__(
        self,
        *,
        open_driver: Callable[[str], Any],
        on_signed_in: Callable[[str, Any], LoginOutcome],
        on_event: Callable[[str, str, str], None],
        on_failed: Optional[Callable[[str, str], None]] = None,
        otp_ttl_seconds: int = OTP_TTL_SECONDS,
        step_timeout_s: float = STEP_TIMEOUT_SECONDS,
        outcome_timeout_s: float = 20.0,
        initial_wait_s: float = INITIAL_WAIT_SECONDS,
    ) -> None:
        self._open_driver = open_driver
        self._on_signed_in = on_signed_in
        self._on_event = on_event
        self._on_failed = on_failed
        self._initial_wait = float(initial_wait_s)
        self._last: dict[str, dict[str, Any]] = {}
        self._otp_ttl = int(otp_ttl_seconds)
        self._step_timeout = float(step_timeout_s)
        self._outcome_timeout = float(outcome_timeout_s)
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    # -- public API

    def pending_state(self, customer_id: str) -> Optional[dict[str, Any]]:
        cid = validate_customer_id(customer_id)
        with self._lock:
            p = self._pending.get(cid)
            if p is None or not p.alive():
                return None
            return {
                "login_in_progress": True,
                "otp_pending": p.expires_at is not None,
                "otp_expires_at": p.expires_at.isoformat() if p.expires_at else None,
            }

    def last_outcome(self, customer_id: str) -> Optional[dict[str, Any]]:
        """Last finished/intermediate outcome (state + safe detail only)."""
        cid = validate_customer_id(customer_id)
        with self._lock:
            last = self._last.get(cid)
            return dict(last) if last else None

    def start(self, customer_id: str, phone: object, password: object) -> LoginOutcome:
        cid = self._refuse_owner(customer_id)
        phone_digits = normalize_ng_phone(phone)
        pwd = str(password or "")
        if not pwd or len(pwd) > 128:
            raise CredentialLoginRefused("password is required (max 128 characters)")
        with self._lock:
            existing = self._pending.get(cid)
            if existing is not None and existing.alive():
                return LoginOutcome(STATE_BUSY, "A sign-in for this account is already in progress")
            pending = _Pending(
                customer_id=cid,
                inbox=queue.Queue(),
                outbox=queue.Queue(),
                phone_mask=mask_phone(phone_digits),
            )
            pending.thread = threading.Thread(
                target=self._worker,
                args=(pending, phone_digits, pwd),
                name=f"sportybet-credential-login-{cid}",
                daemon=True,
            )
            self._pending[cid] = pending
            pending.thread.start()
        del pwd
        return self._await(pending)

    def submit_otp(self, customer_id: str, code: object) -> LoginOutcome:
        cid = self._refuse_owner(customer_id)
        otp = normalize_otp(code)
        with self._lock:
            p = self._pending.get(cid)
        if p is None or not p.alive() or p.expires_at is None:
            return LoginOutcome(STATE_EXPIRED, "No verification step is waiting; start sign-in again")
        self._drain(p)
        p.inbox.put(("otp", otp))
        del otp
        return self._await(p)

    def cancel(self, customer_id: str) -> bool:
        cid = validate_customer_id(customer_id)
        with self._lock:
            p = self._pending.get(cid)
        if p is None or not p.alive():
            return False
        p.inbox.put(("cancel", None))
        if p.thread is not None:
            p.thread.join(timeout=10)
        return True

    # -- internals

    @staticmethod
    def _refuse_owner(customer_id: str) -> str:
        cid = validate_customer_id(customer_id)
        if cid == OWNER_CUSTOMER_ID:
            raise CredentialLoginRefused(
                "owner account uses the manual dashboard login only"
            )
        return cid

    def _await(self, p: _Pending) -> LoginOutcome:
        # Start + poll: never hold an HTTP request longer than initial_wait.
        try:
            return p.outbox.get(timeout=min(self._initial_wait, self._step_timeout))
        except queue.Empty:
            return LoginOutcome(
                STATE_IN_PROGRESS, "Still signing in to SportyBet; check status shortly"
            )

    @staticmethod
    def _drain(p: _Pending) -> None:
        while True:
            try:
                p.outbox.get_nowait()
            except queue.Empty:
                return

    def _emit(self, p: _Pending, outcome: LoginOutcome) -> None:
        with self._lock:
            self._last[p.customer_id] = {
                "state": outcome.state,
                "detail": outcome.detail,
                "at": datetime.now(timezone.utc).isoformat(),
            }
        p.outbox.put(outcome)

    def _fail(self, p: _Pending, outcome: LoginOutcome) -> None:
        """Fail closed: clear pending OTP, mark disconnected, block placement."""
        p.expires_at = None
        if self._on_event is not None:
            try:
                self._on_event(p.customer_id, "connection.login_failed", outcome.detail)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("login failure audit hook error: %s", type(exc).__name__)
        if self._on_failed is not None:
            try:
                self._on_failed(p.customer_id, outcome.state)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("on_failed hook error: %s", type(exc).__name__)
        self._emit(p, outcome)

    def _finish(self, p: _Pending) -> None:
        with self._lock:
            if self._pending.get(p.customer_id) is p:
                self._pending.pop(p.customer_id, None)

    def _worker(self, p: _Pending, phone_digits: str, password: str) -> None:
        cid = p.customer_id
        try:
            with self._open_driver(cid) as driver:
                if driver is None:
                    self._emit(p, LoginOutcome(STATE_BUSY, "Another browser action is running for this account"))
                    return
                try:
                    submitted = fill_credentials(driver, phone_digits, password)
                except Exception:
                    # The session may have hydrated late: if the profile is now
                    # signed in, continue as connected instead of failing.
                    if _logged_in(driver):
                        submitted = False
                    else:
                        raise
                finally:
                    password = ""  # drop the reference as soon as it is typed
                if not submitted:
                    state = STATE_SIGNED_IN
                    logger.info(
                        "Customer login %s: profile already signed in; login form skipped", cid
                    )
                else:
                    state = wait_for_outcome(driver, timeout_s=self._outcome_timeout)
                self._on_event(cid, "connection.login_submitted", state)
                if state in (STATE_OTP_REQUIRED, STATE_INVALID_OTP):
                    try:
                        matched = _first_visible_otp(driver.page)[1]
                    except Exception:
                        matched = None
                    logger.info(
                        "Customer login %s: %s (otp selector %s)", cid, state, matched
                    )
                while True:
                    if state == STATE_SIGNED_IN:
                        self._emit(p, self._on_signed_in(cid, driver))
                        return
                    if state in (STATE_OTP_REQUIRED, STATE_INVALID_OTP):
                        p.expires_at = datetime.now(timezone.utc) + timedelta(seconds=self._otp_ttl)
                        self._emit(
                            p,
                            LoginOutcome(
                                STATE_OTP_REQUIRED if state == STATE_OTP_REQUIRED else STATE_INVALID_OTP,
                                "Enter the verification code SportyBet sent by SMS"
                                if state == STATE_OTP_REQUIRED
                                else "That code was not accepted; try again",
                                otp_expires_at=p.expires_at.isoformat(),
                            )
                        )
                        try:
                            cmd, value = p.inbox.get(timeout=self._otp_ttl)
                        except queue.Empty:
                            self._on_event(cid, "connection.otp_expired", "")
                            self._fail(p, LoginOutcome(STATE_EXPIRED, "The verification step expired; start sign-in again"))
                            return
                        if cmd != "otp" or not value:
                            self._on_event(cid, "connection.cancelled", "")
                            self._fail(p, LoginOutcome(STATE_CANCELLED, "Sign-in cancelled"))
                            return
                        fill_otp(driver, value)
                        value = None
                        state = wait_for_outcome(driver, timeout_s=self._outcome_timeout)
                        self._on_event(cid, "connection.otp_submitted", state)
                        continue
                    detail = {
                        STATE_INVALID_CREDENTIALS: "SportyBet rejected the phone number or password",
                        STATE_BLOCKED: "SportyBet asked for a captcha or extra check; finish sign-in manually on the engine PC",
                    }.get(state, "SportyBet sign-in result could not be confirmed")
                    self._fail(p, LoginOutcome(state, detail))
                    return
        except Exception as exc:  # never include exception text (may echo inputs)
            logger.warning("Credential login worker failed for %s: %s", cid, type(exc).__name__)
            try:
                self._on_event(cid, "connection.login_error", type(exc).__name__)
            except Exception:
                pass
            self._fail(p, LoginOutcome(STATE_ERROR, f"Sign-in failed ({type(exc).__name__})"))
        finally:
            p.expires_at = None
            self._finish(p)
