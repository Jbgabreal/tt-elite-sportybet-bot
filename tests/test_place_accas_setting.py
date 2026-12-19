"""Per-account place_accas setting: API persistence + live placement behavior."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.config import ExecutionMode, load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_lifecycle import STATE_ACTIVE
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.jwt_auth import ROLE_CUSTOMER, mint_test_token
from tt_elite_bot.notifier import TelegramNotifier
from tt_elite_bot.sportybet_driver import BookResult, PlaceResult
from tt_elite_bot.strategy import (
    BET_TYPE_ACCA,
    BET_TYPE_SINGLE,
    AccaTicket,
    CleanLeg,
    product_odds,
)
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.schemas import DashboardSettingsUpdate
from tt_elite_bot.web.service import DashboardService
from tests.conftest import authed_client, make_match


def _leg(a: str, b: str, sel: str, odds: float, *, mid: str, gid: str) -> CleanLeg:
    return CleanLeg(
        match=make_match(a, b, sel, odds, mid=mid, game_id=gid),
        reason="ok",
        h2h_strong=True,
    )


def _ticket(*legs: CleanLeg, label: str = "t", bet_type: str = BET_TYPE_ACCA) -> AccaTicket:
    return AccaTicket(
        legs=list(legs),
        total_odds=product_odds([leg.odds for leg in legs]),
        stake_share=1.0,
        label=label,
        bet_type=bet_type,
    )


def _svc(tmp_path: Path, cid: str = OWNER_CUSTOMER_ID) -> DashboardService:
    settings = load_settings(
        mode="live",
        sqlite_path=tmp_path / f"{cid}.db",
        artifacts_dir=tmp_path / "a",
        user_data_dir=tmp_path / "p",
        telegram_bot_token="TOKEN",
        telegram_chat_id="123",
        telegram_forward_chat_ids=["-5527750734"],
    )
    svc = DashboardService(settings)
    with customer_scope(cid):
        svc.ledger.set_dashboard_setting("execution_mode", "live")
        svc.ledger.set_dashboard_setting("live_confirmed", "1")
        svc._confirm_live = True
    return svc


def _activate(svc: DashboardService, cid: str) -> None:
    life = svc._lifecycle
    life.ensure_customer(cid)
    life.set_flags(
        cid,
        connection_ready=True,
        stake_reviewed=True,
        guard_reviewed=True,
    )
    ok, code, _ = life.activate_customer(cid, confirm=True)
    assert ok, code
    assert life.get(cid).get("state") == STATE_ACTIVE


class _TrackingDriver:
    def __init__(self) -> None:
        self.book_calls = 0
        self.place_calls = 0
        self.booked_labels: list[int] = []
        self.placed_labels: list[int] = []

    def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
        return None

    def clear_betslip(self, *, require_empty: bool = True) -> int:
        return 0

    def read_balance_and_bets(self, *, navigate: bool = True):
        return MagicMock(
            available_ngn=20_000.0,
            open_bets=0,
            raw_text="20000",
            readable=True,
            verified=True,
            read_error=None,
        )

    def generate_booking_code(self, legs, stake_ngn=0.0, **kwargs) -> BookResult:
        self.book_calls += 1
        self.booked_labels.append(len(legs))
        return BookResult(
            booking_code="BKACCA",
            total_odds=product_odds([float(leg.odds) for leg in legs]),
            stake_ngn=float(stake_ngn or 0),
            legs=[
                {
                    "match_id": leg.match_id,
                    "selection": leg.selection,
                    "odds": leg.odds,
                }
                for leg in legs
            ],
        )

    def place_bet(self, legs, stake_ngn, **kwargs) -> PlaceResult:
        self.place_calls += 1
        self.placed_labels.append(len(legs))
        return PlaceResult(
            placed=True,
            aborted=False,
            reason="submitted",
            place_clicked=True,
            reason_code="OK",
            booking_code="LVSING",
        )


class TestPlaceAccasDefaultAndApi:
    def test_default_place_accas_true_when_unset(self, tmp_path: Path) -> None:
        svc = _svc(tmp_path)
        with customer_scope(OWNER_CUSTOMER_ID):
            settings = svc.get_settings()
            assert settings.place_accas is True
            assert svc.ledger.get_dashboard_setting("place_accas") is None
            status = svc.get_status()
            assert status.settings.place_accas is True

    def test_settings_api_persists_place_accas(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
        settings = load_settings(
            sqlite_path=tmp_path / "api.db",
            user_data_dir=tmp_path / "p",
            artifacts_dir=tmp_path / "a",
        )
        svc = DashboardService(settings)
        app = create_app(service=svc)
        client = authed_client(app)

        get1 = client.get("/api/settings")
        assert get1.status_code == 200
        assert get1.json()["place_accas"] is True

        put = client.put("/api/settings", json={"place_accas": False})
        assert put.status_code == 200
        assert put.json()["place_accas"] is False
        assert svc.ledger.get_dashboard_setting("place_accas") == "0"

        get2 = client.get("/api/settings")
        assert get2.json()["place_accas"] is False

        status = client.get("/api/status")
        assert status.status_code == 200
        assert status.json()["settings"]["place_accas"] is False

        # Fresh service reloads persisted value.
        svc2 = DashboardService(settings)
        with customer_scope(OWNER_CUSTOMER_ID):
            assert svc2.get_settings().place_accas is False


class TestConnectionPlaceAccas:
    @pytest.fixture
    def conn_env(self, tmp_path: Path, monkeypatch):
        secret = "test-hmac-secret-key-32bytes-min!!"
        monkeypatch.setenv("WAGERLY_JWT_KEYS", json.dumps({"k1": secret}))
        monkeypatch.setenv("WAGERLY_JWT_KID", "k1")
        monkeypatch.setenv("ALLOW_LOCALHOST_OWNER_FALLBACK", "1")
        settings = load_settings(
            sqlite_path=tmp_path / "conn.db",
            user_data_dir=tmp_path / ".browser_profile",
            artifacts_dir=tmp_path / "artifacts",
        )
        svc = DashboardService(settings)
        app = create_app(service=svc)
        client = TestClient(app)

        def headers(cid: str) -> dict[str, str]:
            tok = mint_test_token(
                secret=secret, kid="k1", customer_id=cid, role=ROLE_CUSTOMER
            )
            return {"Authorization": f"Bearer {tok}"}

        return svc, client, headers

    def test_connection_snapshot_and_automation_preserve_stake_reviewed(
        self, conn_env
    ) -> None:
        svc, client, headers = conn_env
        cid = "habibat-accas"
        svc._lifecycle.ensure_customer(cid)
        svc._lifecycle.set_flags(
            cid, connection_ready=True, stake_reviewed=True, guard_reviewed=True
        )

        snap = client.get("/api/connection", headers=headers(cid))
        assert snap.status_code == 200
        assert snap.json()["automation"]["place_accas"] is True

        base = {
            "auto_scan_enabled": False,
            "stake_pct": 0.05,
            "interval_minutes": 20,
            "live": False,
            "stake_mode": "percentage",
            "fixed_stake_ngn": 0.0,
            "min_stake_ngn": 50.0,
            "max_stake_ngn": 5000.0,
            "rounding_rule": "round_down_50",
            "min_balance_ngn": 50.0,
            "floor_to_min_stake": True,
        }
        # First POST may clear stake_reviewed due to stake change from defaults.
        r1 = client.post(
            "/api/connection/automation",
            json={**base, "place_accas": False},
            headers=headers(cid),
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["automation"]["place_accas"] is False

        svc._lifecycle.set_flags(cid, stake_reviewed=True)
        # Toggling only place_accas must not clear stake_reviewed.
        r2 = client.post(
            "/api/connection/automation",
            json={**base, "place_accas": True, "interval_minutes": 20},
            headers=headers(cid),
        )
        assert r2.status_code == 200
        assert r2.json()["automation"]["place_accas"] is True
        assert r2.json()["lifecycle"]["stake_reviewed"] is True

        # place_accas=False again without stake change keeps stake_reviewed.
        r3 = client.post(
            "/api/connection/automation",
            json={**base, "place_accas": False},
            headers=headers(cid),
        )
        assert r3.status_code == 200
        assert r3.json()["automation"]["place_accas"] is False
        assert r3.json()["lifecycle"]["stake_reviewed"] is True

        with customer_scope(cid):
            assert svc.get_settings().place_accas is False


class TestPlaceAccasLiveBehavior:
    def _run_loop(
        self,
        svc: DashboardService,
        *,
        cid: str,
        place_accas: bool,
        driver: _TrackingDriver,
        singles: list[AccaTicket],
        accas: list[AccaTicket],
        monkeypatch: pytest.MonkeyPatch,
        telegram_capture: list[dict] | None = None,
    ) -> tuple[list[Any], str, str]:
        from tt_elite_bot.balance_guard import BalancePlacementDecision

        clean_legs = [leg for t in singles + accas for leg in t.legs]
        # Deduplicate by match_key for clean_legs list.
        seen: set[str] = set()
        unique_legs: list[CleanLeg] = []
        for leg in clean_legs:
            if leg.match_key in seen:
                continue
            seen.add(leg.match_key)
            unique_legs.append(leg)

        def fake_rebuild(
            clean,
            settings,
            *,
            exclude_keys,
            failed_combo_sigs=None,
            now=None,
            bet_type=None,
        ):
            kind = (bet_type or "").strip().lower()
            if kind == BET_TYPE_SINGLE:
                left = [
                    t
                    for t in singles
                    if all(leg.match_key not in exclude_keys for leg in t.legs)
                ]
                return left, list(clean), exclude_keys
            left = [
                t
                for t in accas
                if all(leg.match_key not in exclude_keys for leg in t.legs)
            ]
            return left, list(clean), exclude_keys

        monkeypatch.setattr(
            "tt_elite_bot.web.service.rebuild_tickets", fake_rebuild
        )
        monkeypatch.setattr(
            svc,
            "_ensure_verified_balance_for_placement",
            lambda **_k: BalancePlacementDecision(
                allowed=True,
                needs_refresh=False,
                code="",
                customer_reason="",
                admin_reason="",
                freshness="fresh",
                display_balance_ngn=20_000.0,
                verified_balance_ngn=20_000.0,
            ),
        )

        if telegram_capture is not None:

            def handler(request: httpx.Request) -> httpx.Response:
                telegram_capture.append(json.loads(request.content.decode()))
                return httpx.Response(200, json={"ok": True})

            client = httpx.Client(transport=httpx.MockTransport(handler))

            def fake_notifier(settings):
                return TelegramNotifier(settings, client=client)

            monkeypatch.setattr(
                "tt_elite_bot.web.service.TelegramNotifier", fake_notifier
            )

        with customer_scope(cid):
            svc.update_settings(DashboardSettingsUpdate(place_accas=place_accas))
            svc._confirm_live = True
            svc.ledger.set_dashboard_setting("execution_mode", "live")
            svc.ledger.set_dashboard_setting("live_confirmed", "1")
            guards = Guardrails(
                svc.effective_settings().model_copy(
                    update={"mode": ExecutionMode.LIVE}
                ),
                svc.ledger,
            )
            # Real kill-switch / stake sizing via Guardrails; only soft-mock KS.
            # Use real Guardrails for stake; wrap check_kill_switch.
            real_ks = guards.check_kill_switch

            def ks(*, enforce: bool = False):
                out = real_ks(enforce=enforce)
                return out

            guards.check_kill_switch = ks  # type: ignore[method-assign]
            settings = svc.effective_settings().model_copy(
                update={"place_clean_singles": True, "min_acca_odds": 2.0}
            )
            placed_out, _pending, _stakes, _codes, status, reason = (
                svc._live_rebuild_place_loop(
                    driver=driver,
                    guards=guards,
                    settings=settings,
                    clean_legs=unique_legs,
                    balance_ngn=20_000.0,
                    open_bet_keys=set(),
                    booking_codes=[],
                )
            )
        return placed_out, status, reason

    def test_default_true_places_singles_and_accas_live(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _svc(tmp_path)
        driver = _TrackingDriver()
        single = _ticket(
            _leg("A", "B", "A", 1.70, mid="s1", gid="1"),
            label="single-1",
            bet_type=BET_TYPE_SINGLE,
        )
        acca = _ticket(
            _leg("C", "D", "C", 1.80, mid="a1", gid="2"),
            _leg("E", "F", "E", 1.90, mid="a2", gid="3"),
            label="acca-1",
            bet_type=BET_TYPE_ACCA,
        )
        placed, status, reason = self._run_loop(
            svc,
            cid=OWNER_CUSTOMER_ID,
            place_accas=True,
            driver=driver,
            singles=[single],
            accas=[acca],
            monkeypatch=monkeypatch,
        )
        assert driver.place_calls == 2  # single + acca
        assert driver.book_calls == 0
        assert status == "QUALIFY"
        assert any(a.placed and a.bet_type == BET_TYPE_SINGLE for a in placed)
        assert any(a.placed and a.bet_type == BET_TYPE_ACCA for a in placed)
        tickets = svc.ledger.list_tickets()
        assert any(t.get("mode") == "live" and t.get("bet_type") == "acca" for t in tickets)

    def test_non_owner_false_places_singles_skips_accas(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cid = "cust_no_acca"
        svc = _svc(tmp_path / "cust", cid=OWNER_CUSTOMER_ID)
        # Re-init under shared db with customer scope.
        settings = load_settings(
            mode="live",
            sqlite_path=tmp_path / "cust.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        svc = DashboardService(settings)
        _activate(svc, cid)
        driver = _TrackingDriver()
        single = _ticket(
            _leg("A", "B", "A", 1.70, mid="s1", gid="1"),
            label="single-1",
            bet_type=BET_TYPE_SINGLE,
        )
        acca = _ticket(
            _leg("C", "D", "C", 1.80, mid="a1", gid="2"),
            _leg("E", "F", "E", 1.90, mid="a2", gid="3"),
            label="acca-1",
            bet_type=BET_TYPE_ACCA,
        )
        placed, status, reason = self._run_loop(
            svc,
            cid=cid,
            place_accas=False,
            driver=driver,
            singles=[single],
            accas=[acca],
            monkeypatch=monkeypatch,
        )
        assert driver.place_calls == 1
        assert driver.placed_labels == [1]
        assert driver.book_calls == 0
        assert all(a.bet_type == BET_TYPE_SINGLE for a in placed)
        assert not any(a.bet_type == BET_TYPE_ACCA for a in placed)
        assert status == "QUALIFY"
        with customer_scope(cid):
            activity = " ".join(
                str(row.get("message") or row.get("detail") or "")
                for row in svc.ledger.list_activity(limit=80)
            ).lower()
        assert "place_accas=off" in activity or "skipping accas" in activity

    def test_owner_false_places_singles_books_acca_and_forwards_telegram(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _svc(tmp_path)
        driver = _TrackingDriver()
        telegram_capture: list[dict] = []
        single = _ticket(
            _leg("A", "B", "A", 1.70, mid="s1", gid="1"),
            label="single-1",
            bet_type=BET_TYPE_SINGLE,
        )
        acca = _ticket(
            _leg("C", "D", "C", 1.80, mid="a1", gid="2"),
            _leg("E", "F", "E", 1.90, mid="a2", gid="3"),
            label="acca-1",
            bet_type=BET_TYPE_ACCA,
        )
        placed, status, reason = self._run_loop(
            svc,
            cid=OWNER_CUSTOMER_ID,
            place_accas=False,
            driver=driver,
            singles=[single],
            accas=[acca],
            monkeypatch=monkeypatch,
            telegram_capture=telegram_capture,
        )
        assert driver.place_calls == 1
        assert driver.placed_labels == [1]
        assert driver.book_calls == 1
        assert driver.booked_labels == [2]
        assert status == "QUALIFY"
        assert "place_accas=OFF" in reason or "booked" in reason.lower()

        single_out = next(a for a in placed if a.bet_type == BET_TYPE_SINGLE)
        acca_out = next(a for a in placed if a.bet_type == BET_TYPE_ACCA)
        assert single_out.placed is True
        assert single_out.place_mode == "live"
        assert acca_out.placed is False
        assert acca_out.place_mode == "paper"
        assert acca_out.booking_code == "BKACCA"

        tickets = svc.ledger.list_tickets()
        live_accas = [
            t
            for t in tickets
            if t.get("bet_type") == "acca" and t.get("mode") == "live"
        ]
        paper_accas = [
            t
            for t in tickets
            if t.get("bet_type") == "acca" and t.get("mode") == "paper"
        ]
        assert not live_accas
        assert paper_accas
        assert paper_accas[0]["booking_code"] == "BKACCA"

        chat_ids = [p["chat_id"] for p in telegram_capture]
        # Personal alert + group forward for the booked acca (and live single).
        assert "123" in chat_ids
        assert "-5527750734" in chat_ids
        fwd_accas = [
            p
            for p in telegram_capture
            if p["chat_id"] == "-5527750734" and "BKACCA" in p.get("text", "")
        ]
        assert fwd_accas, "expected group forward for booked acca code"
        fwd = fwd_accas[0]
        assert "STAKE:" not in fwd["text"]
        assert "₦" not in fwd["text"]
        assert "Booking code: <code>BKACCA</code>" in fwd["text"]
        assert "<b>ACCA</b>" in fwd["text"]
        # Owner personal alert for the paper-booked acca.
        main_accas = [
            p
            for p in telegram_capture
            if p["chat_id"] == "123" and "BKACCA" in p.get("text", "")
        ]
        assert main_accas
        assert "STAKE:" in main_accas[0]["text"]
