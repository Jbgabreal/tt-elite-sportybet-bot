"""DOM tests for SportyBet Booking Code generation / Winner clicks (PR #9)."""

from __future__ import annotations

import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.sportybet_driver import SportyBetDriver
from tt_elite_bot.strategy import CleanLeg
from tests.conftest import make_match


TT_ELITE_PATH = "/ng/sport/tableTennis/sr:category:88/sr:tournament:36377/"

# Realistic 2-Way SportyBet rows: ID with whitespace/newlines, green odds buttons,
# nested m-outcome-odds spans (must not double-count Home).
SPORTYBET_MATCH_LIST_HTML = """
<!doctype html>
<html><head><title>TT Elite Series - SportyBet</title></head>
<body>
  <div class="wallet-balance" data-op="balance">NGN 25,000.00</div>
  <div id="match-list">
    <div class="m-table-row m-content-row match-row" data-game="13905">
      <div class="clock">18:30</div>
      <div class="game-id">ID:
        13905
      </div>
      <span class="home-team">Mucha, Grzegorz</span>
      <span class="away-team">Panczyk, Adrian</span>
      <div class="m-market">
        <button class="m-outcome odd" data-side="0">
          <span class="m-outcome-odds">1.54</span>
        </button>
        <button class="m-outcome odd" data-side="1">
          <span class="m-outcome-odds">1.90</span>
        </button>
        <button class="m-outcome odd locked" disabled data-side="x">
          <span class="m-outcome-odds">0.00</span>
        </button>
      </div>
    </div>
    <div class="m-table-row m-content-row match-row" data-game="33061">
      <div class="clock">19:00</div>
      <div class="game-id">ID: 33061</div>
      <span class="home-team">Sikon, Mateusz</span>
      <span class="away-team">Nowak, Piotr</span>
      <div class="m-market">
        <button class="m-outcome odd" data-side="0">
          <span class="m-outcome-odds">1.80</span>
        </button>
        <button class="m-outcome odd" data-side="1">
          <span class="m-outcome-odds">1.95</span>
        </button>
      </div>
    </div>
  </div>
  <div id="betslip" class="betslip">
    <button class="betslip-tab" id="betslip-tab">Betslip</button>
    <button class="cashout-tab" id="cashout-tab">Cashout</button>
    <div id="slip-legs"></div>
    <div class="bs-count" data-op="betslipCount">0</div>
    <button data-op="removeAll" id="remove-all">Remove All</button>
    <button id="book-a-bet">Book a Bet</button>
    <button id="place-bet">Place Bet</button>
    <input class="stake" placeholder="Stake" value="" />
    <div id="remove-confirm" style="display:none" class="modal confirm-modal">
      <div>Remove all selections?</div>
      <button id="remove-confirm-yes" class="btn-confirm">Yes</button>
    </div>
    <div id="booking-modal" style="display:none" class="booking-modal">
      <div class="booking-code" id="booking-code-value"></div>
      <button class="modal-close" id="booking-close">Close</button>
    </div>
  </div>
  <script>
    const slip = document.getElementById('slip-legs');
    const countEl = document.querySelector('[data-op="betslipCount"]');
    let pendingClear = false;
    function refreshCount() {
      countEl.textContent = String(slip.querySelectorAll('.bs-item').length);
    }
    function clearSlip() {
      slip.innerHTML = '';
      document.querySelectorAll('button.m-outcome.odd').forEach(b => {
        b.classList.remove('selected', 'active');
      });
      refreshCount();
    }
    document.querySelectorAll('button.m-outcome.odd:not([disabled])').forEach(btn => {
      btn.addEventListener('click', () => {
        btn.classList.add('selected', 'active');
        const side = btn.getAttribute('data-side');
        const row = btn.closest('.match-row');
        const home = row.querySelector('.home-team').textContent.trim();
        const away = row.querySelector('.away-team').textContent.trim();
        const odds = btn.querySelector('.m-outcome-odds').textContent.trim();
        const name = side === '1' ? away : home;
        const item = document.createElement('div');
        item.className = 'bs-item';
        const label = document.createElement('span');
        label.textContent = name + '\\n' + odds;
        item.appendChild(label);
        const x = document.createElement('button');
        x.className = 'bs-remove close';
        x.setAttribute('aria-label', 'remove');
        x.textContent = '×';
        x.addEventListener('click', (ev) => {
          ev.stopPropagation();
          item.remove();
          btn.classList.remove('selected', 'active');
          refreshCount();
        });
        item.appendChild(x);
        slip.appendChild(item);
        refreshCount();
      });
    });
    document.getElementById('book-a-bet').addEventListener('click', () => {
      const modal = document.getElementById('booking-modal');
      document.getElementById('booking-code-value').textContent = 'XK9P2M';
      modal.style.display = 'block';
    });
    document.getElementById('booking-close').addEventListener('click', () => {
      document.getElementById('booking-modal').style.display = 'none';
    });
    document.getElementById('remove-all').addEventListener('click', () => {
      // Mimic SportyBet NG: Remove All opens a confirm modal first.
      pendingClear = true;
      document.getElementById('remove-confirm').style.display = 'block';
    });
    document.getElementById('remove-confirm-yes').addEventListener('click', () => {
      if (pendingClear) {
        clearSlip();
        pendingClear = false;
      }
      document.getElementById('remove-confirm').style.display = 'none';
    });
  </script>
</body></html>
"""


@pytest.fixture(scope="module")
def chromium_browser():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover
        pw.stop()
        pytest.skip(f"Chromium not available: {exc}")
    yield browser
    browser.close()
    pw.stop()


@pytest.fixture
def sporty_page(chromium_browser, tmp_settings: Settings):
    """Fresh page loaded with SportyBet-like TT Elite HTML at the TT Elite URL."""
    context = chromium_browser.new_context()
    # Context-level routes so temp H2H tabs (new_page) share the same fixtures.
    context.route(
        "**/ng/sport/tableTennis/**",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body=SPORTYBET_MATCH_LIST_HTML,
        ),
    )
    context.route(
        "**/other-site/**",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body="<html><body><h1>ogtabletennis matches</h1></body></html>",
        ),
    )
    page = context.new_page()
    page.goto(
        "https://www.sportybet.com" + TT_ELITE_PATH,
        wait_until="domcontentloaded",
    )
    yield page, context
    context.close()


def _driver_on_page(
    tmp_settings: Settings, page, context
) -> SportyBetDriver:
    tmp_settings.sportybet_url = "https://www.sportybet.com" + TT_ELITE_PATH
    # Pin to Elite-only so missing-row cases do not navigate to Cup/combined.
    tmp_settings.tournament_ids = ["36377"]
    driver = SportyBetDriver(tmp_settings, headed=False)
    driver._page = page
    driver._context = context
    driver.assert_session_ok = lambda: None  # type: ignore[method-assign]
    driver.screenshot = lambda label: tmp_settings.artifacts_dir / f"{label}.png"  # type: ignore[method-assign]
    # Local HTML fixture URLs lack sr:tournament:… — treat as already on-page.
    driver._is_on_tournament_page = lambda *a, **k: True  # type: ignore[method-assign]
    tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
    return driver


def _tick_odds_on_page(page, game_id: str, side: int, new_odds: str) -> None:
    """Simulate a live odds tick on one Winner button."""
    page.evaluate(
        """([gameId, side, newOdds]) => {
          const row = document.querySelector(`[data-game="${gameId}"]`);
          const btn = row.querySelector(`button.m-outcome.odd[data-side="${side}"]`);
          btn.querySelector('.m-outcome-odds').textContent = newOdds;
        }""",
        [game_id, str(side), new_odds],
    )


class TestClickSelectionByGameId:
    def test_click_side_index_0_by_game_id(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Mucha, Grzegorz",
                1.54,
                mid="id:13905|a",
                game_id="13905",
                side_index=0,
            )
        )
        driver._click_selection(leg)
        assert page.locator(".bs-item").count() == 1
        assert "Mucha, Grzegorz" in page.locator(".bs-item").first.inner_text()
        assert page.locator(
            '[data-game="13905"] button.m-outcome.odd[data-side="0"].selected'
        ).count() == 1

    def test_click_side_index_1_by_game_id_live_error_leg(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        """Click Away by game_id + side_index (fixture away @ 1.90 in upper band)."""
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Panczyk, Adrian",
                1.90,
                mid="id:13905|b",
                game_id="13905",
                side_index=1,
            )
        )
        driver._click_selection(leg)
        assert page.locator(".bs-item").count() == 1
        text = page.locator(".bs-item").first.inner_text()
        assert "Panczyk, Adrian" in text

    def test_odds_tick_does_not_fail_click(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        # Scrape saw 1.54; live market ticked to 1.52 before click.
        _tick_odds_on_page(page, "13905", 0, "1.52")
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Mucha, Grzegorz",
                1.54,
                mid="id:13905|a",
                game_id="13905",
                side_index=0,
            )
        )
        driver._click_selection(leg)
        assert page.locator(".bs-item").count() == 1
        assert "1.52" in page.locator(".bs-item").first.inner_text()

    def test_former_dead_zone_tick_1_66_to_1_69_allowed(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        """Forensic v2: 1.69 is inside continuous 1.45–1.99 (trap retired)."""
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        _tick_odds_on_page(page, "13905", 0, "1.69")
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Mucha, Grzegorz",
                1.66,
                mid="id:13905|a",
                game_id="13905",
                side_index=0,
            )
        )
        driver._click_selection(leg)
        assert page.locator(".bs-item").count() == 1

    def test_ceiling_tick_to_2_00_aborts_click(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        """Hard 2.00+ cap still aborts Winner click at booking time."""
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        _tick_odds_on_page(page, "13905", 0, "2.05")
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Mucha, Grzegorz",
                1.90,
                mid="id:13905|a",
                game_id="13905",
                side_index=0,
            )
        )
        with pytest.raises(RuntimeError) as excinfo:
            driver._click_selection(leg)
        msg = str(excinfo.value)
        assert "Live odds re-validation failed" in msg
        assert "2.05" in msg
        assert page.locator(".bs-item").count() == 0

    def test_rich_diagnostics_when_game_missing(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        leg = CleanLeg(
            match=make_match(
                "Ghost, Player",
                "Missing, Opponent",
                "Ghost, Player",
                1.60,
                mid="id:99999|a",
                game_id="99999",
                side_index=0,
            )
        )
        with pytest.raises(RuntimeError) as excinfo:
            driver._click_selection(leg)
        msg = str(excinfo.value)
        assert "game_id=99999" in msg
        assert "page.url=" in msg
        assert "row_found=False" in msg
        assert "match_rows_on_page=" in msg


class TestEnsureOnTtElitePage:
    def test_navigates_back_when_page_was_moved_away(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        # Simulate H2H / Bet History leaving the shared page elsewhere.
        page.goto(
            "https://www.sportybet.com/other-site/matches",
            wait_until="domcontentloaded",
        )
        assert "other-site" in page.url
        driver.ensure_on_tt_elite_page()
        assert "36377" in page.url or "tableTennis" in page.url
        assert page.locator(driver.selectors.match_row).count() >= 2

    def test_fetch_rendered_page_uses_temp_tab_not_main(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        main_url = page.url
        text = driver.fetch_rendered_page(
            "https://www.sportybet.com/other-site/matches",
            settle_ms=200,
            scroll=False,
        )
        assert text is not None
        assert "ogtabletennis" in text.lower() or "matches" in text.lower()
        # Main SportyBet page must be untouched.
        assert page.url == main_url
        assert page.locator(driver.selectors.match_row).count() >= 2


class TestClearBetslipVerified:
    def test_clear_betslip_handles_confirm_and_zeros_count(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        # Seed 3 stale selections (mirrors live failure: count stayed 3).
        for game_id, side in (("13905", 0), ("13905", 1), ("33061", 0)):
            page.locator(
                f'[data-game="{game_id}"] button.m-outcome.odd[data-side="{side}"]'
            ).click()
        assert page.locator(".bs-item").count() == 3
        assert driver._betslip_selection_count() == 3

        remaining = driver.clear_betslip(require_empty=True)
        assert remaining == 0
        assert page.locator(".bs-item").count() == 0
        assert page.locator("#remove-confirm").is_visible() is False

    def test_clear_betslip_falls_back_to_per_item_remove(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        page.locator(
            '[data-game="13905"] button.m-outcome.odd[data-side="0"]'
        ).click()
        page.locator(
            '[data-game="33061"] button.m-outcome.odd[data-side="0"]'
        ).click()
        assert page.locator(".bs-item").count() == 2

        # Break Remove All so per-item × fallback must run.
        page.evaluate("document.getElementById('remove-all').remove()")
        remaining = driver.clear_betslip(require_empty=True)
        assert remaining == 0
        assert page.locator(".bs-item").count() == 0


class TestGenerateBookingCodeFullFlow:
    def test_full_booking_code_clears_betslip(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        # Acca-like: Mucha @ 1.54 (home of 13905) + Sikon @ 1.80 (home of 33061)
        # — mirrors the live QUALIFY shape (two Winner legs → Book a Bet).
        legs = [
            CleanLeg(
                match=make_match(
                    "Mucha, Grzegorz",
                    "Panczyk, Adrian",
                    "Mucha, Grzegorz",
                    1.54,
                    mid="id:13905|a",
                    game_id="13905",
                    side_index=0,
                )
            ),
            CleanLeg(
                match=make_match(
                    "Sikon, Mateusz",
                    "Nowak, Piotr",
                    "Sikon, Mateusz",
                    1.80,
                    mid="id:33061|a",
                    game_id="33061",
                    side_index=0,
                )
            ),
        ]
        result = driver.generate_booking_code(legs, stake_ngn=0.0, navigate=False)
        assert result.booking_code == "XK9P2M"
        assert len(result.booking_code) == 6
        # Remove All must have cleared the slip after capture.
        assert page.locator(".bs-item").count() == 0
        assert page.locator("#booking-modal").is_visible() is False

    def test_booking_survives_prior_navigation_away(
        self, sporty_page, tmp_settings: Settings
    ) -> None:
        page, context = sporty_page
        driver = _driver_on_page(tmp_settings, page, context)
        page.goto(
            "https://www.sportybet.com/other-site/matches",
            wait_until="domcontentloaded",
        )
        legs = [
            CleanLeg(
                match=make_match(
                    "Mucha, Grzegorz",
                    "Panczyk, Adrian",
                    "Panczyk, Adrian",
                    1.90,
                    mid="id:13905|b",
                    game_id="13905",
                    side_index=1,
                )
            ),
        ]
        result = driver.generate_booking_code(legs, navigate=True)
        assert result.booking_code == "XK9P2M"
        assert "sportybet.com" in page.url
        assert "36377" in page.url or "tableTennis" in page.url


class TestRowMatchWhitespace:
    def test_id_with_newline_matches(self, tmp_settings: Settings) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Panczyk, Adrian",
                1.54,
                game_id="13905",
                side_index=1,
            )
        )
        row_text = "18:30\nID:\n  13905\nMucha, Grzegorz\nPanczyk, Adrian\n1.54\n1.90"
        assert driver._row_matches_leg(row_text, leg) is True

    def test_player_name_fallback(self, tmp_settings: Settings) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        leg = CleanLeg(
            match=make_match(
                "Mucha, Grzegorz",
                "Panczyk, Adrian",
                "Mucha, Grzegorz",
                1.54,
                game_id=None,
                side_index=0,
            )
        )
        assert (
            driver._row_matches_leg(
                "Mucha, Grzegorz vs Panczyk, Adrian 1.54 2.00", leg
            )
            is True
        )
