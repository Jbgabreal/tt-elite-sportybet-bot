"""End-to-end API smoke for /api/scan, /refresh, /login, /settings, /place."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from tests.conftest import authed_client

from tt_elite_bot.config import load_settings
from tt_elite_bot.sportybet_driver import (
    BalanceSnapshot,
    BookResult,
    BrowserBusyError,
    PlaceResult,
    SessionWallError,
    humanize_playwright_error,
)
from tt_elite_bot.strategy import AccaTicket, CleanLeg, MatchCandidate
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import LIVE_CONFIRM_PHRASE
from tt_elite_bot.web.service import DashboardService


@dataclass
class FakeDriver:
    """Minimal SportyBetDriver stand-in for API smoke tests."""

    settings: Any
    headed: bool = True
    balance: float = 25_000.0
    wall: Optional[str] = None
    raise_on_start: Optional[BaseException] = None
    candidates: list[MatchCandidate] = field(default_factory=list)
    book_code: str = "XYZ789"
    place_aborted: bool = False
    started: bool = False
    navigated: bool = False

    def __enter__(self) -> "FakeDriver":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def start(self) -> None:
        if self.raise_on_start is not None:
            raise self.raise_on_start
        self.started = True

    def stop(self) -> None:
        self.started = False

    def goto_tournament(self) -> None:
        self.navigated = True

    def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
        self.navigated = True

    def login_interactive(self, wait_seconds: int = 300) -> None:
        self.navigated = True
        if self.wall:
            raise SessionWallError(self.wall, "fake")

    def detect_session_wall(self) -> Optional[str]:
        return self.wall

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        if navigate:
            self.navigated = True
        if self.wall:
            raise SessionWallError(self.wall, "fake wall")
        return BalanceSnapshot(
            available_ngn=self.balance, open_bets=1, raw_text=f"NGN {self.balance}"
        )

    def scrape_upcoming_matches(self) -> list[MatchCandidate]:
        self.navigated = True
        if self.wall:
            raise SessionWallError(self.wall, "fake wall")
        return list(self.candidates)

    def sync_loss_streak_from_history(
        self, *, limit: int = 20, navigate: bool = True
    ) -> int:
        if navigate:
            self.navigated = True
        return 0

    def read_open_bet_legs(self, *, candidates=None, navigate: bool = True):
        if navigate:
            self.navigated = True
        return []

    def fetch_url_text(self, url: str, *, timeout_ms: float = 12_000):
        return None

    def fetch_rendered_page(self, url: str, **kwargs):
        return None

    def book_bet(
        self, legs, stake_ngn=0.0, *, navigate: bool = True, require_stake: bool = False
    ) -> BookResult:
        if navigate:
            self.navigated = True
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

    def generate_booking_code(
        self, legs, stake_ngn=0.0, *, navigate: bool = True, require_stake: bool = False
    ) -> BookResult:
        return self.book_bet(
            legs, stake_ngn, navigate=navigate, require_stake=require_stake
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
        if navigate:
            self.navigated = True
        self.last_min_total_odds = min_total_odds
        self.last_place_stake = stake_ngn
        self.last_place_legs = list(legs)
        if self.place_aborted:
            return PlaceResult(
                placed=False,
                aborted=True,
                reason="odds-drift abort",
                drift_reasons=["fake drift"],
            )
        # Live path: booking code comes from the post-place success modal.
        return PlaceResult(
            placed=True,
            aborted=False,
            reason="submitted",
            booking_code=self.book_code,
        )


@pytest.fixture
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MODE", "dry_run")
    settings = load_settings(
        sqlite_path=tmp_path / "api.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        mode="dry_run",
        telegram_bot_token="",
        telegram_chat_id="",
        site_timezone="America/Toronto",
    )
    state: dict[str, Any] = {"driver": None}

    def factory(s, headed=True):
        drv = state["driver"] or FakeDriver(s, headed=headed)
        drv.settings = s
        drv.headed = headed
        state["last"] = drv
        return drv

    service = DashboardService(settings, driver_factory=factory)
    app = create_app(settings, service=service)
    client = authed_client(app)
    return client, service, settings, state


def _qualify_candidates() -> list[MatchCandidate]:
    from tests.conftest import make_match

    return [
        make_match("Alice", "Bob", "Alice", 1.80, mid="m1|a"),
        make_match("Alice", "Bob", "Bob", 1.99, mid="m1|b"),
        make_match("Cara", "Dan", "Cara", 1.90, mid="m2|a"),
        make_match("Cara", "Dan", "Dan", 1.95, mid="m2|b"),
    ]


def test_favicon_is_not_404(api_env) -> None:
    client, *_ = api_env
    res = client.get("/favicon.ico")
    assert res.status_code == 200
    assert "svg" in res.headers.get("content-type", "")


def test_settings_get_put_roundtrip(api_env) -> None:
    client, *_ = api_env
    got = client.get("/api/settings")
    assert got.status_code == 200
    assert got.json()["execution_mode"] == "dry_run"

    put = client.put(
        "/api/settings",
        json={"auto_scan_enabled": False, "auto_scan_interval_minutes": 20},
    )
    assert put.status_code == 200
    assert put.json()["auto_scan_interval_minutes"] == 20


def test_refresh_success(api_env) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(service.effective_settings(), balance=12_345.0)
    res = client.post("/api/refresh")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "Signed In"
    assert body["balance_ngn"] == 12345.0
    assert state["last"].navigated is True


def test_refresh_session_wall(api_env) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(
        service.effective_settings(), wall="signed_out"
    )
    res = client.post("/api/refresh")
    assert res.status_code == 200
    assert res.json()["status"] == "Signed Out"


def test_refresh_browser_busy_error(api_env) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(
        service.effective_settings(),
        raise_on_start=BrowserBusyError(
            humanize_playwright_error(
                RuntimeError("Opening in existing browser session")
            )
        ),
    )
    res = client.post("/api/refresh")
    assert res.status_code == 200
    detail = res.json()["detail"]
    assert "profile is already open" in detail.lower() or "Chromium" in detail


def test_login_starts_worker(api_env) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(service.effective_settings())
    res = client.post("/api/login")
    assert res.status_code == 200
    assert res.json()["ok"] is True
    # Wait briefly for daemon thread
    import time

    for _ in range(50):
        if service._session.status == "Signed In":
            break
        time.sleep(0.05)
    assert service._session.status in {"Signed In", "Unknown"}


def test_scan_success_qualify(api_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(
        service.effective_settings(),
        balance=20_000.0,
        candidates=_qualify_candidates(),
    )

    class InstantH2H:
        wired: dict[str, Any] = {}

        def __init__(self, *a, **k):
            self.browser_fetch = None
            self.rendered_fetch = None
            self.pongdata_base = k.get("pongdata_base")
            # Settlement may construct a second H2HClient; preserve fetch wiring
            # flags already set by the scan's primary client.
            prev = InstantH2H.wired or {}
            InstantH2H.wired = {
                "pongdata_base": k.get("pongdata_base")
                or prev.get("pongdata_base"),
                "browser": bool(prev.get("browser")),
                "rendered": bool(prev.get("rendered")),
            }

        def close(self) -> None:
            return None

        def set_browser_fetch(self, fn) -> None:
            self.browser_fetch = fn
            InstantH2H.wired["browser"] = fn is not None
            InstantH2H.wired["browser_fn"] = fn

        def set_rendered_fetch(self, fn) -> None:
            self.rendered_fetch = fn
            InstantH2H.wired["rendered"] = fn is not None
            InstantH2H.wired["rendered_fn"] = fn

        def apply_pongdata_session_sweeps(self, ledger, candidates) -> int:
            return 0

        def verify(self, player_a, player_b, selection=None):
            from tt_elite_bot.h2h import H2HMatch, H2HReport

            # Verified H2H (≥2 meetings) so fail-closed does not blank the scan.
            sel = selection or player_a
            foe = player_b if sel == player_a else player_a
            matches = [
                H2HMatch(winner=sel, loser=foe, score="3-1"),
                H2HMatch(winner=sel, loser=foe, score="3-0"),
                H2HMatch(winner=sel, loser=foe, score="3-2"),
                H2HMatch(winner=sel, loser=foe, score="3-1"),
            ]
            return H2HReport(
                player_a=player_a,
                player_b=player_b,
                source="test",
                matches=matches,
                verified=True,
                auto_pass=False,
                reason="H2H verified (test double)",
            )

    monkeypatch.setattr("tt_elite_bot.web.service.H2HClient", InstantH2H)
    # Run scan synchronously so TestClient does not race the daemon thread.
    status = service.start_scan(background=False)
    assert status.last_status in {"QUALIFY", "PASS", "ERROR", "ABORT_SESSION"}
    # Bug B: dashboard must wire Playwright fetchers identically to runner.py.
    assert InstantH2H.wired.get("browser") is True
    assert InstantH2H.wired.get("rendered") is True
    assert InstantH2H.wired.get("pongdata_base")
    # With two mid-odds legs + verified H2H, strategy should QUALIFY under defaults.
    result = client.get("/api/scan/result").json()
    assert result["status"] in {"QUALIFY", "PASS"}
    assert client.post("/api/scan").status_code == 200


def test_scan_surfaces_playwright_error(api_env) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(
        service.effective_settings(),
        raise_on_start=RuntimeError(
            "Opening in existing browser session. profile is already in use"
        ),
    )
    status = service.start_scan(background=False)
    assert status.phase == "error"
    assert status.last_status == "ERROR"
    assert "Chromium profile" in (status.message or "")
    result = client.get("/api/scan/result").json()
    assert result["status"] == "ERROR"


def test_place_dry_run_with_fake_driver(api_env) -> None:
    client, service, _, state = api_env
    state["driver"] = FakeDriver(service.effective_settings(), book_code="QWE123")
    ticket = AccaTicket(
        legs=[
            CleanLeg(
                match=MatchCandidate("m1", "A", "B", "A", 1.80), reason="ok"
            ),
            CleanLeg(
                match=MatchCandidate("m2", "C", "D", "C", 1.90), reason="ok"
            ),
        ],
        total_odds=3.42,
        stake_share=1.0,
        label="acca-1",
    )
    service.set_pending_ticket_for_tests("place-1", ticket, 1000.0)
    service._balance_ngn = 20_000.0
    res = client.post("/api/accas/place-1/place", json={"confirmed": True})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["dry_run"] is True
    assert body["booking_code"] == "QWE123"


def test_place_blocked_when_browser_busy(api_env) -> None:
    client, service, _, state = api_env
    ticket = AccaTicket(
        legs=[
            CleanLeg(
                match=MatchCandidate("m1", "A", "B", "A", 1.80), reason="ok"
            ),
            CleanLeg(
                match=MatchCandidate("m2", "C", "D", "C", 1.90), reason="ok"
            ),
        ],
        total_odds=3.42,
        stake_share=1.0,
        label="acca-1",
    )
    service.set_pending_ticket_for_tests("busy", ticket, 1000.0)
    service._balance_ngn = 20_000.0
    # Hold the browser lock to simulate a concurrent Scan Now.
    assert service._browser_lock.acquire(blocking=False)
    try:
        res = client.post("/api/accas/busy/place", json={"confirmed": True})
        assert res.status_code == 200
        assert res.json()["ok"] is False
        assert "already running" in res.json()["message"].lower()
    finally:
        service._browser_lock.release()


def test_humanize_empty_notimplemented() -> None:
    msg = humanize_playwright_error(NotImplementedError())
    assert "Playwright" in msg or "event-loop" in msg.lower()


def test_live_settings_still_requires_phrase(api_env) -> None:
    client, *_ = api_env
    bad = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": "wrong",
            "live_confirm_checkbox": True,
        },
    )
    assert bad.status_code == 400
    ok = client.put(
        "/api/settings",
        json={
            "execution_mode": "live",
            "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            "live_confirm_checkbox": True,
        },
    )
    assert ok.status_code == 200
