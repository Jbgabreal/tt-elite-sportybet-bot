"""Live Auto-Place, clear_betslip verification, and kill-switch status fixes."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tests.conftest import authed_client

from tt_elite_bot.config import load_settings
from tt_elite_bot.sportybet_driver import (
    BalanceSnapshot,
    BookResult,
    PlaceResult,
    SportyBetDriver,
)
from tt_elite_bot.strategy import AccaTicket, CleanLeg, MatchCandidate, verify_legs_h2h
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import LIVE_CONFIRM_PHRASE
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match
from tests.test_strategy_bukola_rules import FakeH2H, _strong_report


# ---------------------------------------------------------------------------
# Unit: clear_betslip helpers (no Playwright)
# ---------------------------------------------------------------------------


class TestClearBetslipUnit:
    def test_clear_betslip_verifies_zero_and_retries(
        self, tmp_settings, monkeypatch
    ) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        driver.screenshot = lambda label: tmp_settings.artifacts_dir / f"{label}.png"
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)

        counts = iter([3, 3, 2, 0])
        monkeypatch.setattr(
            driver, "_betslip_selection_count", lambda: next(counts, 0)
        )
        monkeypatch.setattr(driver, "_close_booking_modal", lambda: None)
        monkeypatch.setattr(driver, "_ensure_betslip_panel_ready", lambda: None)
        monkeypatch.setattr(driver, "_confirm_remove_all_dialog", lambda: True)
        monkeypatch.setattr(
            driver, "_remove_betslip_legs_individually", lambda **kwargs: 0
        )

        remove_loc = MagicMock()
        remove_loc.count.return_value = 1
        monkeypatch.setattr(
            driver.selectors, "locate_remove_all", lambda page: remove_loc
        )
        monkeypatch.setattr(driver, "_click_first_visible", lambda loc, **kw: True)

        assert driver.clear_betslip(require_empty=True) == 0

    def test_clear_betslip_raises_when_cannot_zero(
        self, tmp_settings, monkeypatch
    ) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        driver.screenshot = lambda label: tmp_settings.artifacts_dir / f"{label}.png"
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        driver._page_url = lambda: "https://www.sportybet.com/ng/sport/tableTennis/x"

        monkeypatch.setattr(driver, "_betslip_selection_count", lambda: 3)
        monkeypatch.setattr(driver, "_close_booking_modal", lambda: None)
        monkeypatch.setattr(driver, "_ensure_betslip_panel_ready", lambda: None)
        monkeypatch.setattr(driver, "_confirm_remove_all_dialog", lambda: False)
        monkeypatch.setattr(driver, "_accept_betslip_changes", lambda: False)
        monkeypatch.setattr(driver, "_reload_for_betslip_clear", lambda: None)
        monkeypatch.setattr(
            driver, "_remove_betslip_legs_individually", lambda **kwargs: 3
        )
        remove_loc = MagicMock()
        remove_loc.count.return_value = 1
        monkeypatch.setattr(
            driver.selectors, "locate_remove_all", lambda page: remove_loc
        )
        monkeypatch.setattr(driver, "_click_first_visible", lambda loc, **kw: True)

        with pytest.raises(RuntimeError, match="Could not clear SportyBet betslip"):
            driver.clear_betslip(require_empty=True)

    def test_clear_betslip_reloads_when_stuck(
        self, tmp_settings, monkeypatch
    ) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        driver.screenshot = lambda label: tmp_settings.artifacts_dir / f"{label}.png"
        tmp_settings.artifacts_dir.mkdir(parents=True, exist_ok=True)

        # First round stays stuck; after reload, clears to 0.
        counts = {"n": 0}

        def _count() -> int:
            counts["n"] += 1
            # initial before + 3 attempts + per-leg checks, then post-reload zeros
            return 0 if counts["n"] > 8 else 1

        reloads = {"n": 0}

        def _reload() -> None:
            reloads["n"] += 1

        monkeypatch.setattr(driver, "_betslip_selection_count", _count)
        monkeypatch.setattr(driver, "_close_booking_modal", lambda: None)
        monkeypatch.setattr(driver, "_ensure_betslip_panel_ready", lambda: None)
        monkeypatch.setattr(driver, "_confirm_remove_all_dialog", lambda: False)
        monkeypatch.setattr(driver, "_accept_betslip_changes", lambda: True)
        monkeypatch.setattr(driver, "_reload_for_betslip_clear", _reload)
        monkeypatch.setattr(
            driver, "_remove_betslip_legs_individually", lambda **kwargs: 1
        )
        remove_loc = MagicMock()
        remove_loc.count.return_value = 1
        monkeypatch.setattr(
            driver.selectors, "locate_remove_all", lambda page: remove_loc
        )
        monkeypatch.setattr(driver, "_click_first_visible", lambda loc, **kw: True)

        assert driver.clear_betslip(require_empty=True) == 0
        assert reloads["n"] == 1

    def test_clear_betslip_noop_when_already_empty(
        self, tmp_settings, monkeypatch
    ) -> None:
        driver = SportyBetDriver(tmp_settings, headed=False)
        driver._page = MagicMock()
        monkeypatch.setattr(driver, "_betslip_selection_count", lambda: 0)
        monkeypatch.setattr(driver, "_close_booking_modal", lambda: None)
        monkeypatch.setattr(driver, "_ensure_betslip_panel_ready", lambda: None)
        assert driver.clear_betslip() == 0


class TestCleanNotOnWatchlist:
    def test_strong_cold_leg_not_duplicated_on_watch(
        self, tmp_settings, ledger
    ) -> None:
        from tt_elite_bot.clock import now as clock_now

        ledger.upsert_player_flag(
            player="Lukaszewski, Mikolaj",
            session_date=clock_now().date().isoformat(),
            flag="cold",
            reason="stale flag",
            weight=1.5,
        )
        report = _strong_report(
            "Wos, Alan", "Lukaszewski, Mikolaj", "Lukaszewski, Mikolaj", wins=7, losses=1
        )
        client = FakeH2H({("Wos, Alan", "Lukaszewski, Mikolaj"): report})
        cands = [
            make_match(
                "Wos, Alan",
                "Lukaszewski, Mikolaj",
                "Lukaszewski, Mikolaj",
                1.55,
                mid="m1",
            )
        ]
        clean, _rejected, watch = verify_legs_h2h(
            cands, client, ledger, settings=tmp_settings  # type: ignore[arg-type]
        )
        assert any(leg.selection == "Lukaszewski, Mikolaj" for leg in clean)
        assert not any(
            w.match.selection == "Lukaszewski, Mikolaj" for w in watch
        )
        luk = next(leg for leg in clean if leg.selection == "Lukaszewski, Mikolaj")
        assert "Lopsided H2H" in (luk.watch_reason or "")


# ---------------------------------------------------------------------------
# Dashboard: kill_switch.enforced + live auto-place on scan
# ---------------------------------------------------------------------------


@dataclass
class TrackingFakeDriver:
    settings: Any
    headed: bool = True
    balance: float = 25_000.0
    candidates: list[MatchCandidate] = field(default_factory=list)
    book_code: str = "LV1234"
    place_calls: int = 0
    book_calls: int = 0
    place_aborted: bool = False
    clear_calls: int = 0

    def __enter__(self) -> "TrackingFakeDriver":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def goto_tournament(self) -> None:
        return None

    def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
        return None

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        return BalanceSnapshot(
            available_ngn=self.balance, open_bets=0, raw_text=f"NGN {self.balance}"
        )

    def scrape_upcoming_matches(self) -> list[MatchCandidate]:
        return list(self.candidates)

    def sync_loss_streak_from_history(
        self, *, limit: int = 20, navigate: bool = True
    ) -> int:
        return 0

    def read_open_bet_legs(self, *, candidates=None, navigate: bool = True):
        return []

    def fetch_url_text(self, url: str, *, timeout_ms: float = 12_000):
        return None

    def fetch_rendered_page(self, url: str, **kwargs):
        return None

    def clear_betslip(self, *, require_empty: bool = True) -> int:
        self.clear_calls += 1
        return 0

    def generate_booking_code(
        self, legs, stake_ngn=0.0, *, navigate: bool = True, require_stake: bool = False
    ) -> BookResult:
        self.book_calls += 1
        return BookResult(
            booking_code=self.book_code,
            total_odds=3.5,
            stake_ngn=stake_ngn,
            legs=[
                {
                    "match_id": leg.match_id,
                    "selection": leg.selection,
                    "odds": leg.odds,
                }
                for leg in legs
            ],
        )

    def place_bet(
        self,
        legs,
        stake_ngn,
        *,
        drift_checker,
        expected_total_odds: float,
        navigate: bool = True,
        min_total_odds: float | None = None,
    ) -> PlaceResult:
        self.place_calls += 1
        # Exercise drift checker the same way the real driver does.
        slip = [
            {
                "match_id": leg.match_id,
                "selection": leg.selection,
                "odds": leg.odds,
            }
            for leg in legs
        ]
        drift = drift_checker(
            legs,
            slip_legs=slip,
            slip_total_odds=expected_total_odds,
            slip_stake=stake_ngn,
            planned_stake=stake_ngn,
            min_total_odds=min_total_odds,
        )
        if not drift.ok or self.place_aborted:
            return PlaceResult(
                placed=False,
                aborted=True,
                reason="odds-drift abort",
                drift_reasons=list(drift.reasons) or ["forced"],
                place_clicked=False,
                reason_code="ODDS_DRIFT",
            )
        # Live path: booking code comes from the post-place success modal.
        return PlaceResult(
            placed=True,
            aborted=False,
            reason="submitted",
            place_clicked=True,
            reason_code="OK",
            booking_code=self.book_code,
        )


@pytest.fixture
def live_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "live.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MODE", "dry_run")
    settings = load_settings(
        sqlite_path=tmp_path / "live.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        mode="dry_run",
        telegram_bot_token="",
        telegram_chat_id="",
        site_timezone="America/Toronto",
    )
    state: dict[str, Any] = {"driver": None}

    def factory(s, headed=True):
        drv = state["driver"] or TrackingFakeDriver(s, headed=headed)
        drv.settings = s
        drv.headed = headed
        state["last"] = drv
        return drv

    service = DashboardService(settings, driver_factory=factory)
    # Bypass H2H fail-closed by injecting a runner-scan that returns QUALIFY
    # via evaluate_window with h2h_client=None is not used — instead patch
    # _run_scan_pipeline's evaluate path by providing candidates and forcing
    # strategy via a custom runner hook is heavy. Prefer calling
    # _process_qualify_ticket / start_scan with monkeypatched evaluate_window.
    app = create_app(settings, service=service)
    client = authed_client(app)
    return client, service, settings, state


def _two_leg_ticket() -> AccaTicket:
    # Deterministic future kickoffs (avoid fixed HH:MM that is past in site tz).
    from tests.conftest import _default_test_kickoff

    kick = _default_test_kickoff()
    return AccaTicket(
        legs=[
            CleanLeg(
                match=make_match(
                    "Wos, Alan",
                    "Other, Player",
                    "Wos, Alan",
                    1.80,
                    mid="m1",
                    game_id="11732",
                    start=kick,
                ),
                reason="ok",
            ),
            CleanLeg(
                match=make_match(
                    "Lukaszewski, Mikolaj",
                    "Foe, Player",
                    "Lukaszewski, Mikolaj",
                    1.90,
                    mid="m2",
                    start=kick,
                    game_id="11733",
                ),
                reason="ok",
            ),
        ],
        total_odds=3.42,
        stake_share=1.0,
        label="acca-1-of-1",
    )


class TestKillSwitchEnforcedInLiveMode:
    def test_enforced_true_when_live_even_if_not_tripped(self, live_env) -> None:
        client, service, _, _ = live_env
        # Enable live without activating kill switch.
        ok = client.put(
            "/api/settings",
            json={
                "execution_mode": "live",
                "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
                "live_confirm_checkbox": True,
            },
        )
        assert ok.status_code == 200
        status = client.get("/api/status").json()
        assert status["settings"]["execution_mode"] == "live"
        assert status["settings"]["live_confirmed"] is True
        assert status["kill_switch"]["active"] is False
        assert status["kill_switch"]["enforced"] is True

    def test_enforced_false_in_dry_run_even_when_active(self, live_env) -> None:
        client, service, _, _ = live_env
        service.ledger.activate_kill_switch("5 consecutive losses")
        service.ledger.set_consecutive_losses(5)
        status = client.get("/api/status").json()
        assert status["kill_switch"]["active"] is True
        assert status["kill_switch"]["enforced"] is False


class TestLiveAutoPlaceOnScan:
    def test_dry_run_scan_never_calls_place_bet(self, live_env, monkeypatch) -> None:
        client, service, _, state = live_env
        drv = TrackingFakeDriver(service.effective_settings())
        state["driver"] = drv
        ticket = _two_leg_ticket()

        from tt_elite_bot.strategy import StrategyResult

        def fake_eval(*args, **kwargs):
            return StrategyResult(
                status="QUALIFY",
                reason="test qualify",
                clean_legs=list(ticket.legs),
                tickets=[ticket],
                watch_list=[],
                rejected=[],
            )

        monkeypatch.setattr(
            "tt_elite_bot.web.service.evaluate_window", fake_eval
        )
        service.start_scan(background=False)
        assert drv.book_calls >= 1
        assert drv.place_calls == 0
        tickets = service.ledger.list_tickets()
        assert tickets
        assert all(t["mode"] == "paper" for t in tickets)

    def test_live_auto_place_calls_place_and_persists_live(
        self, live_env, monkeypatch
    ) -> None:
        client, service, _, state = live_env
        live = client.put(
            "/api/settings",
            json={
                "execution_mode": "live",
                "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
                "live_confirm_checkbox": True,
            },
        )
        assert live.status_code == 200

        drv = TrackingFakeDriver(service.effective_settings())
        state["driver"] = drv
        ticket = _two_leg_ticket()

        from tt_elite_bot.strategy import StrategyResult

        def fake_eval(*args, **kwargs):
            return StrategyResult(
                status="QUALIFY",
                reason="test qualify",
                clean_legs=list(ticket.legs),
                tickets=[ticket],
                watch_list=[],
                rejected=[],
            )

        monkeypatch.setattr(
            "tt_elite_bot.web.service.evaluate_window", fake_eval
        )
        service.start_scan(background=False)
        assert drv.book_calls == 0  # live never clicks Book Bet
        # Singles-first (#33): 2 clean legs → 2 singles + 1 acca.
        assert drv.place_calls == 3
        tickets = [t for t in service.ledger.list_tickets() if t["mode"] == "live"]
        assert len(tickets) == 3
        assert all(t["booking_code"] == "LV1234" for t in tickets)
        assert {t.get("bet_type") for t in tickets} == {"single", "acca"}
        result = service.get_scan_result()
        assert result.accas
        assert any(a.placed for a in result.accas)
        assert all(
            a.place_mode == "live" for a in result.accas if a.placed
        )

    def test_live_auto_place_idempotent_against_duplicate(
        self, live_env, monkeypatch
    ) -> None:
        client, service, _, state = live_env
        client.put(
            "/api/settings",
            json={
                "execution_mode": "live",
                "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
                "live_confirm_checkbox": True,
            },
        )
        drv = TrackingFakeDriver(service.effective_settings())
        state["driver"] = drv
        ticket = _two_leg_ticket()

        from tt_elite_bot.strategy import StrategyResult

        def fake_eval(*args, **kwargs):
            return StrategyResult(
                status="QUALIFY",
                reason="test qualify",
                clean_legs=list(ticket.legs),
                tickets=[ticket],
                watch_list=[],
                rejected=[],
            )

        monkeypatch.setattr(
            "tt_elite_bot.web.service.evaluate_window", fake_eval
        )
        service.start_scan(background=False)
        assert drv.place_calls == 3  # 2 singles + 1 acca

        # Second scan with the same match set must hit bet-type duplicate locks.
        service.start_scan(background=False)
        assert drv.place_calls == 3  # no additional live places
        live_tickets = [
            t for t in service.ledger.list_tickets() if t["mode"] == "live"
        ]
        assert len(live_tickets) == 3


class TestSerializeWatchDedupesClean:
    def test_watch_serializer_drops_clean_selections(self, live_env) -> None:
        _, service, _, _ = live_env
        from tt_elite_bot.strategy import StrategyResult, WatchItem

        leg = CleanLeg(
            match=MatchCandidate("m1", "A", "B", "A", 1.70, "12:00"),
            reason="strong",
        )
        watch_dup = WatchItem(
            match=MatchCandidate("m1", "A", "B", "A", 1.70, "12:00"),
            reason="Lopsided H2H vs cold same-day form",
        )
        watch_other = WatchItem(
            match=MatchCandidate("m2", "C", "D", "C", 1.80, "12:30"),
            reason="Coin-flip H2H",
        )
        result = StrategyResult(
            status="PASS",
            reason="test",
            clean_legs=[leg],
            tickets=[],
            watch_list=[watch_dup, watch_other],
            rejected=[],
        )
        out = service._serialize_watch(result)
        assert len(out) == 1
        assert out[0].selection == "C"
