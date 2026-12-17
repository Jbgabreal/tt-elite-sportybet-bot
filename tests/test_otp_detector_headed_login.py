"""OTP detection must ignore SportyBet's betslip Booking Code box; customer login browser headed by default.

Uses local HTML only (headless Chromium, no network, no SportyBet login).
"""

from __future__ import annotations

import pytest

from tt_elite_bot.credential_login import (
    STATE_ERROR,
    STATE_OTP_REQUIRED,
    STATE_SIGNED_IN,
    classify_page,
    customer_login_headed,
    fill_otp,
    wait_for_outcome,
)

BOOKING_CODE_BOX = (
    '<div class="m-betslip-search"><p>Or insert a booking code</p>'
    '<input type="input" name="" class="m-input" placeholder="Booking Code" '
    'data-op="desktop-booking-code-input"></div>'
)
LOGIN_FORM = (
    '<header><button>Login</button><button>Register</button></header>'
    '<input name="phone" placeholder="Mobile Number">'
    '<input type="password" name="psd" placeholder="Password">'
)


class _Driver:
    def __init__(self, page, logged_in: bool = False) -> None:
        self.page = page
        self._logged_in = logged_in

    def _header_looks_logged_in(self) -> bool:
        return self._logged_in


class _SeqDriver:
    """Driver whose logged-in state flips after N classifications."""

    def __init__(self, page, flip_after: int) -> None:
        self.page = page
        self.calls = 0
        self.flip_after = flip_after

    def _header_looks_logged_in(self) -> bool:
        self.calls += 1
        return self.calls > self.flip_after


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


def test_booking_code_box_does_not_trigger_otp(page) -> None:
    page.set_content(f"<body>{LOGIN_FORM}{BOOKING_CODE_BOX}</body>")
    assert page.locator("input[placeholder='Booking Code']").is_visible()
    assert classify_page(_Driver(page)) == STATE_ERROR
    assert wait_for_outcome(_Driver(page), timeout_s=1.0, poll_s=0.05) == STATE_ERROR


def test_booking_code_box_outside_betslip_container_is_excluded(page) -> None:
    page.set_content(
        '<body><input data-op="desktop-booking-code-input" placeholder="Booking Code">'
        '<input name="promo" placeholder="Booking code"></body>'
    )
    assert classify_page(_Driver(page)) == STATE_ERROR


def test_booking_code_box_with_signed_in_header_is_signed_in(page) -> None:
    page.set_content(f"<body>{BOOKING_CODE_BOX}</body>")
    assert classify_page(_Driver(page, logged_in=True)) == STATE_SIGNED_IN


GENUINE_OTP_INPUTS = [
    '<input autocomplete="one-time-code">',
    '<input name="otpCode" type="tel">',
    '<input placeholder="Enter OTP">',
    '<input aria-label="Verification code">',
    '<input placeholder="SMS code">',
    '<input name="verificationCode">',
]


@pytest.mark.parametrize("otp_html", GENUINE_OTP_INPUTS)
def test_genuine_otp_input_triggers_otp_required(page, otp_html: str) -> None:
    page.set_content(f"<body><p>Enter the code sent to your phone</p>{otp_html}{BOOKING_CODE_BOX}</body>")
    assert classify_page(_Driver(page)) == STATE_OTP_REQUIRED
    assert wait_for_outcome(_Driver(page), timeout_s=2.0, poll_s=0.05) == STATE_OTP_REQUIRED


def test_hidden_otp_input_does_not_trigger_otp(page) -> None:
    page.set_content(
        f'<body><input autocomplete="one-time-code" style="display:none">{BOOKING_CODE_BOX}</body>'
    )
    assert classify_page(_Driver(page)) == STATE_ERROR


def test_fill_otp_skips_booking_code_box(page) -> None:
    page.set_content(
        f'<body>{BOOKING_CODE_BOX}<input autocomplete="one-time-code" id="otp">'
        '<button>Verify</button></body>'
    )
    fill_otp(_Driver(page), "123456")
    assert page.locator("#otp").input_value() == "123456"
    assert page.locator("input[placeholder='Booking Code']").input_value() == ""


def test_wait_for_outcome_does_not_short_circuit_while_transitioning(page) -> None:
    # OTP-looking field visible briefly, then the header shows signed in.
    page.set_content('<body><input autocomplete="one-time-code"></body>')
    drv = _SeqDriver(page, flip_after=1)
    assert wait_for_outcome(drv, timeout_s=2.0, poll_s=0.05) == STATE_SIGNED_IN


def test_customer_login_headed_default_and_env_override() -> None:
    assert customer_login_headed({}) is True
    assert customer_login_headed({"TT_ELITE_CUSTOMER_LOGIN_HEADLESS": ""}) is True
    assert customer_login_headed({"TT_ELITE_CUSTOMER_LOGIN_HEADLESS": "0"}) is True
    for v in ("1", "true", "YES", "on"):
        assert customer_login_headed({"TT_ELITE_CUSTOMER_LOGIN_HEADLESS": v}) is False


def test_customer_login_headed_reads_process_env(monkeypatch) -> None:
    monkeypatch.delenv("TT_ELITE_CUSTOMER_LOGIN_HEADLESS", raising=False)
    assert customer_login_headed() is True
    monkeypatch.setenv("TT_ELITE_CUSTOMER_LOGIN_HEADLESS", "1")
    assert customer_login_headed() is False


def test_connection_login_launcher_uses_headed_helper() -> None:
    import inspect

    from tt_elite_bot.web import connection

    src = inspect.getsource(connection.ConnectionService._open_driver)
    assert "customer_login_headed()" in src
    assert "headed=settings.headed" not in src
