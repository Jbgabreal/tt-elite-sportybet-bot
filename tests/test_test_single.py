"""Manual Test Single placement: API, ledger isolation, history visibility."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import authed_client

from tt_elite_bot.config import load_settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import AccaTicket, CleanLeg, StrategyResult, WatchItem
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import LIVE_CONFIRM_PHRASE, TEST_SINGLE_KIND
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match
from tests.test_web_api_smoke import FakeDriver


@pytest.fixture
def test_single_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MODE", "live")
    # Pin odds band so env MAX_LEG_ODDS=2.15 cannot widen the sweet spot.
    monkeypatch.delenv("MAX_LEG_ODDS", raising=False)
    monkeypatch.delenv("MIN_LEG_ODDS", raising=False)
    settings = load_settings(
        sqlite_path=tmp_path / "api.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        mode="live",
        min_leg_odds=1.45,
        max_leg_odds=1.99,
        telegram_bot_token="",
        telegram_chat_id="",
        site_timezone="America/Toronto",
    )
    state: dict = {"driver": None}

    def factory(s, headed=True):
        drv = state["driver"] or FakeDriver(s, headed=headed, book_code="TST001")
        drv.settings = s
        drv.headed = headed
        state["last"] = drv
        return drv

    service = DashboardService(settings, driver_factory=factory)
    app = create_app(settings, service=service)
    client = authed_client(app)
    return client, service, settings, state


def _enable_live(client: TestClient) -> None:
    res = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            "live_confirm_checkbox": True,
        },
    )
    assert res.status_code == 200
    assert res.json()["execution_mode"] == "live"
    assert res.json()["live_confirmed"] is True


def _inject_clean_leg(service: DashboardService, *, odds: float = 1.72) -> CleanLeg:
    match = make_match("Alice", "Bob", "Alice", odds, mid="m-test|a")
    leg = CleanLeg(match=match, reason="h2h strong", h2h_strong=True)
    result = StrategyResult(
        status="PASS",
        reason="1 clean leg",
        clean_legs=[leg],
        tickets=[],
        watch_list=[],
        rejected=[],
    )
    service.inject_scan_result_for_tests(result, balance_ngn=50_000.0)
    return leg


def test_test_single_requires_live_confirmed(test_single_env) -> None:
    client, service, _, _ = test_single_env
    _inject_clean_leg(service)
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False
    assert "live" in body["message"].lower()
    assert body["kind"] == TEST_SINGLE_KIND


def test_test_single_stake_validation(test_single_env) -> None:
    client, service, _, _ = test_single_env
    _enable_live(client)
    _inject_clean_leg(service)
    low = client.post("/api/test-single", json={"stake_ngn": 50})
    assert low.status_code == 422
    high = client.post("/api/test-single", json={"stake_ngn": 2500})
    assert high.status_code == 422


def test_test_single_places_and_records_history(test_single_env) -> None:
    client, service, _, state = test_single_env
    _enable_live(client)
    leg = _inject_clean_leg(service)
    state["driver"] = FakeDriver(
        service.effective_settings(), book_code="TST777"
    )

    before_daily = service.ledger.get_daily_stats()
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["kind"] == TEST_SINGLE_KIND
    assert body["booking_code"] == "TST777"
    assert body["stake_ngn"] == 600.0
    assert body["selection"] == leg.selection
    assert body["ticket_id"]
    assert getattr(state["last"], "last_min_total_odds", None) == 1.0
    assert getattr(state["last"], "last_place_stake", None) == 600.0

    # Does not trip daily-bet auto-place counter.
    after_daily = service.ledger.get_daily_stats()
    assert int(after_daily["bets_count"]) == int(before_daily["bets_count"])

    hist = client.get("/api/history")
    assert hist.status_code == 200
    tickets = hist.json()["tickets"]
    assert len(tickets) >= 1
    found = next(t for t in tickets if t["ticket_id"] == body["ticket_id"])
    assert found["mode"] == TEST_SINGLE_KIND
    assert found["kind"] == TEST_SINGLE_KIND
    assert found["booking_code"] == "TST777"
    assert found["stake_ngn"] == 600.0

    pnl = hist.json()["pnl"]
    assert "test_single" in pnl
    assert pnl["test_single"]["open_tickets"] >= 1


def test_test_single_settlement_skips_5r_and_daily_loss(test_single_env) -> None:
    client, service, settings, state = test_single_env
    _enable_live(client)
    _inject_clean_leg(service)
    state["driver"] = FakeDriver(service.effective_settings(), book_code="TSTLOSS")
    placed = client.post("/api/test-single", json={"stake_ngn": 600}).json()
    assert placed["ok"] is True
    tid = placed["ticket_id"]

    guards = Guardrails(settings, service.ledger)
    streak_before = service.ledger.get_consecutive_losses()
    loss_before = float(service.ledger.get_daily_stats()["loss_ngn"])
    streak, tripped = guards.on_ticket_settled(tid, "loss")
    assert tripped is False
    assert streak == streak_before
    assert float(service.ledger.get_daily_stats()["loss_ngn"]) == loss_before
    assert service.ledger.is_kill_switch_active() is False

    hist = client.get("/api/history").json()
    ticket = next(t for t in hist["tickets"] if t["ticket_id"] == tid)
    assert ticket["result"] == "loss"
    assert ticket["kind"] == TEST_SINGLE_KIND
    assert hist["pnl"]["test_single"]["losses"] >= 1


def test_test_single_falls_back_to_watch_list(test_single_env) -> None:
    client, service, _, state = test_single_env
    _enable_live(client)
    watch_match = make_match("Cara", "Dan", "Cara", 1.55, mid="m-watch|a")
    result = StrategyResult(
        status="PASS",
        reason="watch only",
        clean_legs=[],
        tickets=[],
        watch_list=[
            WatchItem(match=watch_match, reason="coin-flip H2H"),
        ],
        rejected=[],
    )
    service.inject_scan_result_for_tests(result)
    state["driver"] = FakeDriver(service.effective_settings(), book_code="WATCH1")
    res = client.post("/api/test-single", json={"stake_ngn": 100})
    body = res.json()
    assert body["ok"] is True
    assert body["selection"] == "Cara"
    assert body["booking_code"] == "WATCH1"


def test_watch_list_serializes_start_time(test_single_env) -> None:
    client, service, _, _ = test_single_env
    watch_match = make_match(
        "Kukawka", "Opp", "Kukawka", 1.59, mid="m-kuk|a", start="18:40"
    )
    service.inject_scan_result_for_tests(
        StrategyResult(
            status="PASS",
            reason="watch",
            clean_legs=[],
            tickets=[],
            watch_list=[WatchItem(match=watch_match, reason="coin-flip")],
            rejected=[],
        )
    )
    res = client.get("/api/scan/result")
    assert res.status_code == 200
    watch = res.json()["watch_list"]
    assert watch
    assert watch[0]["selection"] == "Kukawka"
    assert watch[0]["start_time"] == "18:40"


def test_test_single_enriches_missing_kickoff_from_candidates(test_single_env) -> None:
    """Watch legs without start_time still place after scrape kickoff lookup."""
    from dataclasses import replace

    client, service, _, state = test_single_env
    _enable_live(client)
    bare = replace(
        make_match("Kukawka", "Opp", "Kukawka", 1.59, mid="m-kuk|a"),
        start_time=None,
    )
    assert bare.start_time is None
    # Use default site-tz kickoff (not a fixed clock time) so CI isn't flaky.
    scraped = make_match("Kukawka", "Opp", "Kukawka", 1.59, mid="m-kuk|a")
    service.inject_scan_result_for_tests(
        StrategyResult(
            status="PASS",
            reason="watch no kickoff on item",
            clean_legs=[],
            tickets=[],
            watch_list=[WatchItem(match=bare, reason="weak H2H")],
            rejected=[],
        ),
        candidates=[scraped],
    )
    state["driver"] = FakeDriver(service.effective_settings(), book_code="KICK01")
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    body = res.json()
    assert body["ok"] is True, body
    assert body["selection"] == "Kukawka"
    assert body["booking_code"] == "KICK01"


def test_test_single_lists_no_kickoff_rejection(test_single_env) -> None:
    from dataclasses import replace

    client, service, _, _ = test_single_env
    _enable_live(client)
    bare = replace(
        make_match("Kukawka", "Opp", "Kukawka", 1.59, mid="m-kuk|a"),
        start_time=None,
    )
    service.inject_scan_result_for_tests(
        StrategyResult(
            status="PASS",
            reason="watch",
            clean_legs=[],
            tickets=[],
            watch_list=[WatchItem(match=bare, reason="weak H2H")],
            rejected=[],
        ),
        candidates=[],  # no scrape row to enrich from
    )
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    body = res.json()
    assert body["ok"] is False
    assert "Kukawka 1.59: no kickoff time" in body["message"]


def test_test_single_uses_serialized_watch_when_raw_cleared(test_single_env) -> None:
    client, service, _, state = test_single_env
    _enable_live(client)
    watch_match = make_match("Iwasyszyn", "X", "Iwasyszyn", 1.76, mid="m-iwa|a")
    service.inject_scan_result_for_tests(
        StrategyResult(
            status="PASS",
            reason="watch",
            clean_legs=[],
            tickets=[],
            watch_list=[WatchItem(match=watch_match, reason="coin-flip")],
            rejected=[],
        )
    )
    # Simulate process state where only the API scan payload remains.
    service._last_watch_items = []
    state["driver"] = FakeDriver(service.effective_settings(), book_code="SER001")
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    body = res.json()
    assert body["ok"] is True, body
    assert body["selection"] == "Iwasyszyn"


def test_test_single_busy_when_browser_locked(test_single_env) -> None:
    client, service, _, _ = test_single_env
    _enable_live(client)
    _inject_clean_leg(service)
    assert service._browser_lock.acquire(blocking=False)
    try:
        res = client.post("/api/test-single", json={"stake_ngn": 600})
        body = res.json()
        assert body["ok"] is False
        assert body["busy"] is True
        assert "browser" in body["message"].lower() or "wait" in body["message"].lower()
    finally:
        service._browser_lock.release()


def test_test_single_rejects_odds_outside_band(test_single_env) -> None:
    client, service, _, _ = test_single_env
    _enable_live(client)
    # Explicit far-future kickoff so rejection is odds-band, not buffer.
    from tests.conftest import _default_test_kickoff

    match = make_match(
        "Eve", "Fay", "Eve", 2.10, mid="m-bad|a", start=_default_test_kickoff()
    )
    leg = CleanLeg(match=match)
    service.inject_scan_result_for_tests(
        StrategyResult(
            status="PASS",
            reason="bad odds",
            clean_legs=[leg],
            tickets=[],
            watch_list=[],
            rejected=[],
        )
    )
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    body = res.json()
    assert body["ok"] is False
    assert "Eve" in body["message"] and "2.10" in body["message"]
    assert "odds" in body["message"].lower() or "sweet spot" in body["message"].lower()


def test_ledger_get_ticket_mode(tmp_path: Path) -> None:
    db = tmp_path / "mode.db"
    ledger = Ledger(db)
    ledger.record_open_ticket(
        "t1",
        booking_code="ABC",
        total_odds=1.8,
        stake_ngn=600,
        legs=[{"selection": "A", "odds": 1.8}],
        mode=TEST_SINGLE_KIND,
    )
    assert ledger.get_ticket_mode("t1") == TEST_SINGLE_KIND
    assert ledger.get_ticket_mode("missing") is None


def test_check_odds_drift_min_total_override(tmp_settings, ledger) -> None:
    settings = tmp_settings.model_copy(update={"mode": "live"})
    g = Guardrails(settings, ledger)
    match = make_match("A", "B", "A", 1.70, mid="m1")
    leg = CleanLeg(match=match)
    ticket = AccaTicket(legs=[leg], total_odds=1.70, stake_share=1.0)
    # Default min_acca 3.00 would reject a 1.70 single.
    bad = g.check_odds_drift(
        ticket.legs,
        slip_legs=[
            {"match_id": "m1", "selection": "A", "odds": 1.70},
        ],
        slip_total_odds=1.70,
        slip_stake=600,
        planned_stake=600,
    )
    assert bad.ok is False
    ok = g.check_odds_drift(
        ticket.legs,
        slip_legs=[
            {"match_id": "m1", "selection": "A", "odds": 1.70},
        ],
        slip_total_odds=1.70,
        slip_stake=600,
        planned_stake=600,
        min_total_odds=1.0,
    )
    assert ok.ok is True


def test_test_single_abort_releases_duplicate_lock(test_single_env) -> None:
    """Pre-confirm abort (place_clicked) must not block the next Test Single."""
    from tt_elite_bot.sportybet_driver import PlaceResult

    client, service, settings, state = test_single_env
    _enable_live(client)
    leg = _inject_clean_leg(service)

    class _AbortDriver(FakeDriver):
        def place_bet(self, legs, stake_ngn, **kwargs):
            return PlaceResult(
                placed=False,
                aborted=True,
                reason="odds-drift abort (pre-confirm)",
                reason_code="ODDS_DRIFT",
                place_clicked=True,
                drift_reasons=["Unexpected legs on slip"],
            )

    state["driver"] = _AbortDriver(service.effective_settings())
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    body = res.json()
    assert body["ok"] is False
    assert "aborted" in body["message"].lower()

    # Same selection must be lockable again.
    guards = Guardrails(service.effective_settings(), service.ledger)
    ticket = AccaTicket(
        legs=[leg], total_odds=float(leg.odds), stake_share=1.0, label="retry"
    )
    assert guards.check_and_lock_ticket(ticket, ticket_id="retry-ts").allowed


def test_test_single_success_keeps_duplicate_lock(test_single_env) -> None:
    client, service, _, state = test_single_env
    _enable_live(client)
    leg = _inject_clean_leg(service)
    state["driver"] = FakeDriver(service.effective_settings(), book_code="KEEP01")
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    assert res.json()["ok"] is True

    guards = Guardrails(service.effective_settings(), service.ledger)
    ticket = AccaTicket(
        legs=[leg], total_odds=float(leg.odds), stake_share=1.0, label="dup"
    )
    denied = guards.check_and_lock_ticket(ticket, ticket_id="dup-ts")
    assert denied.allowed is False


def test_test_single_exception_releases_duplicate_lock(test_single_env) -> None:
    client, service, _, state = test_single_env
    _enable_live(client)
    leg = _inject_clean_leg(service)

    class _BoomDriver(FakeDriver):
        def place_bet(self, legs, stake_ngn, **kwargs):
            raise RuntimeError("confirm overlay crashed")

    state["driver"] = _BoomDriver(service.effective_settings())
    res = client.post("/api/test-single", json={"stake_ngn": 600})
    assert res.json()["ok"] is False

    guards = Guardrails(service.effective_settings(), service.ledger)
    ticket = AccaTicket(
        legs=[leg], total_odds=float(leg.odds), stake_share=1.0, label="retry"
    )
    assert guards.check_and_lock_ticket(ticket, ticket_id="retry-ex").allowed
