"""Unmask a hidden SportyBet balance (eye toggle off) before stake sizing.

Bukola, 2026-12-17: from 06:35 ET placement was paused because the SportyBet
balance was hidden (eye off) and the strict fail-closed balance rule (#45)
refuses to place without a numeric balance. The bot should click the eye
toggle inside the header balance widget, re-read, and continue; if the
balance is still unreadable it stays fail-closed.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from tt_elite_bot.balance_guard import (
    BALANCE_HIDDEN,
    classify_snapshot_issue,
    evaluate_balance_for_placement,
)
from tt_elite_bot.config import load_settings
from tt_elite_bot.guardrails import floor_percent_stake_to_100
from tt_elite_bot.sportybet_driver import SportyBetDriver

SHOWN = "NGN 181,347.99"
MASKED = "NGN ******"


def _header(balance_text: str, *, toggle_on: bool, unmask_works: bool = True) -> str:
    """SportyBet NG desktop header structure (from the public site bundle)."""
    return f"""<!doctype html><html><head><style>
      i {{ display:inline-block; width:16px; height:16px; }}
      button {{ display:inline-block; }}
    </style></head><body>
    <div id="j_page_header" class="s-header">
      <div class="m-login-bar m-login-bar-fix"><div class="m-info on">
        <div class="m-balance-gift-cluster"><div class="m-bablance-wrapper">
          <span class="m-text m-balance" id="j_balance">{balance_text}</span>
          <i class="m-icon-toggle{' on' if toggle_on else ''}" id="j_toggleBalance"></i>
          <i class="m-icon-refresh" id="j_refreshBalance"></i>
        </div></div>
        <a class="m-text m-deposit" href="#">Deposit</a>
        <div class="m-text m-history" id="j_betHistory"><span>Bet History</span></div>
        <div class="m-text m-userInfo" id="j_userInfo"><span>My Account</span></div>
      </div></div>
    </div>
    <!-- Decoys outside the balance widget: must never be clicked. -->
    <i class="m-icon-toggle" id="decoyOutside"></i>
    <div id="betslip" class="betslip">
      <i class="m-icon-toggle" id="decoySlip"></i>
      <button id="cashout">Cashout</button>
      <button id="deleteBet">Delete</button>
      <button id="place">Place Bet</button>
      <button id="book">Book a Bet</button>
    </div>
    <script>
      window.clicks = [];
      document.addEventListener('click', function (e) {{
        var t = e.target.closest('[id]');
        window.clicks.push(t ? t.id : e.target.tagName);
      }}, true);
      var tg = document.getElementById('j_toggleBalance');
      tg.addEventListener('click', function () {{
        if (!{str(unmask_works).lower()}) return;
        var shown = tg.classList.toggle('on');
        document.getElementById('j_balance').textContent = shown ? '{SHOWN}' : '{MASKED}';
      }});
    </script>
    </body></html>"""


@pytest.fixture
def chromium_page():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover
        pw.stop()
        pytest.skip(f"Chromium not available: {exc}")
    page = browser.new_page()
    yield page
    browser.close()
    pw.stop()


def _driver(tmp_path: Path, page) -> SportyBetDriver:
    settings = load_settings(
        sqlite_path=tmp_path / "t.db",
        artifacts_dir=tmp_path / "a",
        user_data_dir=tmp_path / "p",
        telegram_bot_token="",
        telegram_chat_id="",
        site_timezone="America/Toronto",
    )
    settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
    driver = SportyBetDriver(settings, headed=False)
    driver._page = page
    return driver


def _clicks(page) -> list[str]:
    return list(page.evaluate("window.clicks"))


class TestUnmaskHiddenBalance:
    def test_masked_then_unmask_succeeds_and_gate_allows(
        self, chromium_page, tmp_path
    ) -> None:
        chromium_page.set_content(_header(MASKED, toggle_on=False))
        driver = _driver(tmp_path, chromium_page)
        snap = driver.read_balance_and_bets(navigate=False)
        assert _clicks(chromium_page) == ["j_toggleBalance"]
        assert snap.readable is True
        assert snap.raw_text.strip() == SHOWN
        assert snap.available_ngn == pytest.approx(181_347.99)
        assert classify_snapshot_issue(snap) is None
        decision = evaluate_balance_for_placement(
            freshness="fresh", display_balance_ngn=None, snapshot=snap
        )
        assert decision.allowed is True
        assert decision.verified_balance_ngn == pytest.approx(181_347.99)
        # Stake rule unchanged: 5% of balance, rounded DOWN to nearest ₦100.
        assert floor_percent_stake_to_100(181_347.99 * 0.05) == 9_000

    def test_unmask_fails_stays_blocked(self, chromium_page, tmp_path, caplog) -> None:
        chromium_page.set_content(
            _header(MASKED, toggle_on=False, unmask_works=False)
        )
        driver = _driver(tmp_path, chromium_page)
        with caplog.at_level(logging.WARNING):
            snap = driver.read_balance_and_bets(navigate=False)
        clicks = _clicks(chromium_page)
        assert clicks and set(clicks) == {"j_toggleBalance"}
        assert len(clicks) <= SportyBetDriver.BALANCE_UNMASK_MAX_ATTEMPTS
        assert snap.readable is False
        assert classify_snapshot_issue(snap) == BALANCE_HIDDEN
        decision = evaluate_balance_for_placement(
            freshness="fresh", display_balance_ngn=181_347.99, snapshot=snap
        )
        assert decision.allowed is False
        assert decision.code == BALANCE_HIDDEN
        assert decision.verified_balance_ngn is None
        assert "balance hidden; unmask failed" in caplog.text

    def test_no_toggle_in_widget_stays_blocked_without_click(
        self, chromium_page, tmp_path, caplog
    ) -> None:
        html = _header(MASKED, toggle_on=False).replace(
            '<i class="m-icon-toggle" id="j_toggleBalance"></i>', ""
        )
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        with caplog.at_level(logging.WARNING):
            snap = driver.read_balance_and_bets(navigate=False)
        assert _clicks(chromium_page) == []
        assert snap.readable is False
        assert classify_snapshot_issue(snap) == BALANCE_HIDDEN
        assert "unmask failed" in caplog.text

    def test_already_unmasked_means_no_click(self, chromium_page, tmp_path) -> None:
        chromium_page.set_content(_header(SHOWN, toggle_on=True))
        driver = _driver(tmp_path, chromium_page)
        snap = driver.read_balance_and_bets(navigate=False)
        assert _clicks(chromium_page) == []
        assert snap.readable is True
        assert snap.available_ngn == pytest.approx(181_347.99)

    def test_click_scoped_to_balance_container(self, chromium_page, tmp_path) -> None:
        chromium_page.set_content(_header(MASKED, toggle_on=False))
        driver = _driver(tmp_path, chromium_page)
        eye = driver._locate_balance_eye_toggle()
        assert eye is not None
        assert eye.get_attribute("id") == "j_toggleBalance"
        assert eye.evaluate("e => !!e.closest('.m-bablance-wrapper')") is True
        driver.read_balance_and_bets(navigate=False)
        clicks = _clicks(chromium_page)
        assert clicks == ["j_toggleBalance"]
        for forbidden in (
            "j_refreshBalance",
            "decoyOutside",
            "decoySlip",
            "cashout",
            "deleteBet",
            "place",
            "book",
        ):
            assert forbidden not in clicks

    def test_labelled_control_inside_wrapper_never_clicked(
        self, chromium_page, tmp_path
    ) -> None:
        # Even if a toggle-looking node inside the wrapper had button text,
        # it must be refused.
        html = _header(MASKED, toggle_on=False).replace(
            '<i class="m-icon-toggle" id="j_toggleBalance"></i>',
            '<i class="m-icon-toggle" id="j_toggleBalance">Cashout</i>',
        )
        chromium_page.set_content(html)
        driver = _driver(tmp_path, chromium_page)
        snap = driver.read_balance_and_bets(navigate=False)
        assert "j_toggleBalance" not in _clicks(chromium_page)
        assert snap.readable is False
