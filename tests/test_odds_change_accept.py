"""Odds-changed Accept Changes during placement (band + total gate)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tt_elite_bot.config import load_settings
from tt_elite_bot.placement import REASON_ODDS_DRIFT
from tt_elite_bot.sportybet_driver import SportyBetDriver
from tt_elite_bot.strategy import CleanLeg
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _leg(a: str, b: str, sel: str, odds: float, *, mid: str, gid: str) -> CleanLeg:
    return CleanLeg(
        match=make_match(a, b, sel, odds, mid=mid, game_id=gid, start="18:00"),
        reason="ok",
        h2h_strong=True,
    )


@pytest.fixture
def chromium_page():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            yield page
        finally:
            browser.close()


class TestMigrateKickoffBufferDefault:
    def test_persisted_five_migrates_to_two(self, tmp_path) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        data, changed = DashboardService._migrate_persisted_strategy(
            {
                "stake_pct": 0.05,
                "min_minutes_to_start_for_placement": 5,
                "max_leg_odds": 1.99,
            }
        )
        assert changed is True
        assert data["min_minutes_to_start_for_placement"] == 2
        # Custom stake must not be rewritten.
        assert data["stake_pct"] == 0.05

    def test_custom_buffer_preserved(self) -> None:
        data, changed = DashboardService._migrate_persisted_strategy(
            {
                "min_minutes_to_start_for_placement": 3,
                "max_leg_odds": 1.99,
            }
        )
        assert data["min_minutes_to_start_for_placement"] == 3
        # Other defaults may still fill missing keys.
        assert data.get("skip_legs_in_open_bets") is True


class TestAcceptOddsChangeValidation:
    def test_in_band_accepts(self, tmp_settings, monkeypatch) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        legs = [
            _leg("A", "B", "A", 1.55, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.95, mid="m2", gid="2"),
        ]
        monkeypatch.setattr(driver, "_odds_change_prompt_visible", lambda: True)
        monkeypatch.setattr(
            driver,
            "read_betslip",
            lambda: (
                [
                    {"selection": "A", "odds": 1.58, "match_id": "m1"},
                    {"selection": "C", "odds": 1.92, "match_id": "m2"},
                ],
                3.03,
                100.0,
            ),
        )
        monkeypatch.setattr(driver, "_accept_betslip_changes", lambda: True)
        monkeypatch.setattr(driver, "wait_for_betslip_loading", lambda **kw: True)
        accepted, abort = driver.try_accept_odds_changes(legs)
        assert accepted is True
        assert abort is None

    def test_out_of_band_aborts(self, tmp_settings, monkeypatch) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        legs = [
            _leg("A", "B", "A", 1.55, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.95, mid="m2", gid="2"),
        ]
        monkeypatch.setattr(driver, "_odds_change_prompt_visible", lambda: True)
        monkeypatch.setattr(
            driver,
            "read_betslip",
            lambda: (
                [
                    {"selection": "A", "odds": 2.05, "match_id": "m1"},
                    {"selection": "C", "odds": 1.90, "match_id": "m2"},
                ],
                3.90,
                100.0,
            ),
        )
        monkeypatch.setattr(
            driver,
            "save_placement_failure_artifacts",
            lambda *a, **k: tmp_settings.artifacts_dir / "x.png",
        )
        monkeypatch.setattr(driver, "clear_betslip", lambda **kw: 0)
        accepted, abort = driver.try_accept_odds_changes(legs)
        assert accepted is False
        assert abort is not None
        assert abort.reason_code == REASON_ODDS_DRIFT
        assert abort.placed is False

    def test_total_below_min_aborts(self, tmp_settings, monkeypatch) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        legs = [
            _leg("A", "B", "A", 1.50, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.50, mid="m2", gid="2"),
        ]
        monkeypatch.setattr(driver, "_odds_change_prompt_visible", lambda: True)
        monkeypatch.setattr(
            driver,
            "read_betslip",
            lambda: (
                [
                    {"selection": "A", "odds": 1.50, "match_id": "m1"},
                    {"selection": "C", "odds": 1.50, "match_id": "m2"},
                ],
                2.25,
                100.0,
            ),
        )
        monkeypatch.setattr(
            driver,
            "save_placement_failure_artifacts",
            lambda *a, **k: tmp_settings.artifacts_dir / "x.png",
        )
        monkeypatch.setattr(driver, "clear_betslip", lambda **kw: 0)
        accepted, abort = driver.try_accept_odds_changes(legs)
        assert accepted is False
        assert abort is not None
        assert abort.reason_code == REASON_ODDS_DRIFT
        assert any("min_acca_odds" in r for r in (abort.drift_reasons or []))

    def test_no_prompt_is_noop(self, tmp_settings, monkeypatch) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        monkeypatch.setattr(driver, "_odds_change_prompt_visible", lambda: False)
        accepted, abort = driver.try_accept_odds_changes([])
        assert accepted is False
        assert abort is None


class TestAcceptOddsChangeDom:
    def test_fixture_accept_control_and_place_retry(
        self, chromium_page, tmp_path
    ) -> None:
        settings = load_settings(
            sqlite_path=tmp_path / "t.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        html = (FIXTURES / "betslip_odds_changed_accept.html").read_text(
            encoding="utf-8"
        )
        chromium_page.set_content(html)
        driver = SportyBetDriver(settings, headed=False)
        driver._page = chromium_page

        assert driver._odds_change_prompt_visible() is True
        legs = [
            _leg("Pelka, Bartosz", "X", "Pelka, Bartosz", 1.55, mid="m1", gid="1"),
            _leg("Lamer, Jakub", "Y", "Lamer, Jakub", 1.95, mid="m2", gid="2"),
        ]
        accepted, abort = driver.try_accept_odds_changes(legs)
        assert abort is None
        assert accepted is True
        assert chromium_page.evaluate("() => document.body.dataset.accepted") == "1"
        assert driver._odds_change_prompt_visible() is False

        # Simulate Place → still placeable after accept.
        place = chromium_page.locator("#place-bet")
        place.click()
        assert chromium_page.evaluate("() => document.body.dataset.placeClicks") == "1"


class TestPlaceBetAcceptsOddsChange:
    def test_place_bet_retries_after_accept(self, tmp_settings, monkeypatch) -> None:
        """Full place_bet path: Accept after Place, retry Place once, succeed."""
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        legs = [
            _leg("A", "B", "A", 1.55, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.95, mid="m2", gid="2"),
        ]

        monkeypatch.setattr(driver, "ensure_on_tt_elite_page", lambda **kw: None)
        monkeypatch.setattr(driver, "wait_for_betslip_loading", lambda **kw: True)
        monkeypatch.setattr(driver, "assert_session_ok", lambda: None)
        monkeypatch.setattr(driver, "clear_betslip", lambda **kw: 0)
        monkeypatch.setattr(driver, "set_stake", lambda stake: None)
        monkeypatch.setattr(driver, "_click_selection", lambda leg: None)
        monkeypatch.setattr(
            driver,
            "read_betslip",
            lambda: (
                [
                    {"selection": "A", "odds": 1.55, "match_id": "m1"},
                    {"selection": "C", "odds": 1.95, "match_id": "m2"},
                ],
                3.02,
                100.0,
            ),
        )
        monkeypatch.setattr(
            driver,
            "screenshot",
            lambda label: tmp_settings.artifacts_dir / f"{label}.png",
        )
        monkeypatch.setattr(
            driver,
            "save_placement_failure_artifacts",
            lambda *a, **k: tmp_settings.artifacts_dir / "f.png",
        )
        monkeypatch.setattr(driver, "_detect_place_conflict", lambda legs: None)

        # First call (pre-Place): no prompt. Second (post-Place): accept once.
        accept_calls = {"n": 0}

        def _try_accept(legs_arg, *, min_total_odds=None):
            accept_calls["n"] += 1
            if accept_calls["n"] == 2:
                return True, None
            return False, None

        monkeypatch.setattr(driver, "try_accept_odds_changes", _try_accept)

        place_clicks = {"n": 0}

        class _PlaceLoc:
            def count(self):
                return 1

            @property
            def first(self):
                return self

            def scroll_into_view_if_needed(self, timeout=0):
                return None

            def click(self, timeout=0, force=False):
                place_clicks["n"] += 1

        monkeypatch.setattr(driver, "_locate_place_bet", lambda: _PlaceLoc())
        # confirm_bet not visible
        confirm = MagicMock()
        confirm.count.return_value = 0
        driver._page.locator = MagicMock(return_value=confirm)

        def _drift_ok(*args, **kwargs):
            return SimpleNamespace(ok=True, reasons=[])

        result = driver.place_bet(
            legs,
            100.0,
            drift_checker=_drift_ok,
            expected_total_odds=3.02,
            navigate=False,
        )
        assert result.placed is True
        assert result.place_clicked is True
        assert place_clicks["n"] == 2  # initial + retry after accept
        assert accept_calls["n"] >= 2
