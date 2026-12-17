"""Customer login when the isolated profile is already signed in to SportyBet.

Local HTML only (headless Chromium, no network, no SportyBet login).
"""

from __future__ import annotations

import queue

import pytest

from tt_elite_bot.credential_login import (
    STATE_SIGNED_IN,
    CustomerLoginManager,
    LoginOutcome,
    fill_credentials,
)

SIGNED_IN_PAGE = (
    '<header><span class="balance">NGN 5,000.00</span><a>My Account</a></header>'
    '<div class="m-betslip-search"><input placeholder="Booking Code" '
    'data-op="desktop-booking-code-input"></div>'
)
LOGGED_OUT_PAGE = (
    '<header><button id="login">Login</button></header>'
    '<div id="form" style="display:none">'
    '<input type="tel" name="phone" placeholder="Mobile Number">'
    '<input type="password" name="psd" placeholder="Password">'
    '<button type="submit">Log In</button></div>'
    '<script>document.getElementById("login").onclick=function(){'
    'document.getElementById("form").style.display="block";};</script>'
)


class _Selectors:
    login_button = "#login"


class _Driver:
    def __init__(self, page, logged_in: bool) -> None:
        self.page = page
        self.selectors = _Selectors()
        self.logged_in = logged_in
        self.navigations = 0

    def goto_tournament(self, url=None) -> None:
        self.navigations += 1

    def _header_looks_logged_in(self) -> bool:
        return self.logged_in


class _LateDriver(_Driver):
    """Header reports signed in only after the first few checks (late hydration)."""

    def __init__(self, page, after: int) -> None:
        super().__init__(page, False)
        self.checks = 0
        self.after = after

    def _header_looks_logged_in(self) -> bool:
        self.checks += 1
        return self.checks > self.after


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    yield pg
    pg.close()


def test_already_signed_in_skips_login_form(page) -> None:
    page.set_content(SIGNED_IN_PAGE)
    drv = _Driver(page, logged_in=True)
    assert fill_credentials(drv, "8031234567", "pw-not-used") is False
    assert page.locator("input[type='password']").count() == 0


def test_late_header_hydration_still_detects_signed_in(page) -> None:
    page.set_content(SIGNED_IN_PAGE)
    drv = _LateDriver(page, after=2)
    assert fill_credentials(drv, "8031234567", "pw-not-used") is False


def test_logged_out_page_still_submits_login_form(page) -> None:
    page.set_content(LOGGED_OUT_PAGE)
    drv = _Driver(page, logged_in=False)
    assert fill_credentials(drv, "8031234567", "pw-not-used") is True
    assert page.locator("input[type='password']").input_value() == "pw-not-used"


def _manager(driver, events, signed_in_calls):
    from contextlib import contextmanager

    @contextmanager
    def open_driver(cid):
        yield driver

    def on_signed_in(cid, drv):
        signed_in_calls.append(cid)
        return LoginOutcome(STATE_SIGNED_IN, "Connected to SportyBet")

    return CustomerLoginManager(
        open_driver=open_driver,
        on_signed_in=on_signed_in,
        on_event=lambda cid, ev, detail: events.append((ev, detail)),
        initial_wait_s=15.0,
    )


def test_worker_already_signed_in_connects_without_timeout(page) -> None:
    page.set_content(SIGNED_IN_PAGE)
    drv = _Driver(page, logged_in=True)
    events: list = []
    calls: list = []
    mgr = _manager(drv, events, calls)
    out = mgr.start("cust_already", "08031234567", "pw-not-used")
    assert out.state == STATE_SIGNED_IN, out
    assert calls == ["cust_already"]
    assert ("connection.login_submitted", STATE_SIGNED_IN) in events


def test_worker_login_error_but_signed_in_connects(page) -> None:
    # Login button exists but cannot be used; session is signed in.
    page.set_content('<header><span>My Account</span></header><button id="login" disabled>Login</button>')
    drv = _LateDriver(page, after=100)  # not detected during the pre-check
    events: list = []
    calls: list = []
    mgr = _manager(drv, events, calls)
    # Make the header check succeed only when the error path re-checks.
    orig = drv._header_looks_logged_in

    def check():
        drv.checks += 1
        return drv.checks > 3

    drv._header_looks_logged_in = check  # type: ignore[method-assign]
    out = mgr.start("cust_late", "08031234567", "pw-not-used")
    assert out.state == STATE_SIGNED_IN, out
    assert calls == ["cust_late"]
