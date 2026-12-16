"""Strict fail-closed balance guard for NEW live placement (Bukola decision)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.balance_guard import (
    BALANCE_AGING_REFRESH_FAILED,
    BALANCE_AMBIGUOUS_ACCOUNT,
    BALANCE_HIDDEN,
    BALANCE_MISSING,
    BALANCE_PARTIAL_RESPONSE,
    BALANCE_READ_FAILED,
    BALANCE_STALE,
    BALANCE_UNPARSEABLE,
    BALANCE_UNREADABLE,
    BALANCE_UNVERIFIED,
    CUSTOMER_BALANCE_BLOCK_REASON,
    classify_snapshot_issue,
    evaluate_balance_for_placement,
)
from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.sportybet_driver import BalanceSnapshot
from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.service import DashboardService


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        sqlite_path=tmp_path / "fc.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        mode="dry_run",
        stake_pct=0.025,
    )


def _snap(**kwargs: Any) -> BalanceSnapshot:
    base = dict(
        available_ngn=0.0,
        open_bets=0,
        raw_text="",
        readable=True,
        verified=True,
        partial=False,
        ambiguous_account=False,
        read_error=None,
    )
    base.update(kwargs)
    return BalanceSnapshot(**base)


class _SeqDriver:
    """Driver that returns a sequence of balance snapshots."""

    def __init__(
        self,
        settings: Settings,
        *,
        snaps: list[BalanceSnapshot],
        raise_on: Optional[int] = None,
    ):
        self.settings = settings
        self.snaps = list(snaps)
        self.raise_on = raise_on
        self.reads = 0
        self.headed = True

    def __enter__(self) -> "_SeqDriver":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def goto_tournament(self) -> None:
        return None

    def read_balance_and_bets(self, *, navigate: bool = True) -> BalanceSnapshot:
        idx = self.reads
        self.reads += 1
        if self.raise_on is not None and idx == self.raise_on:
            raise RuntimeError("balance read boom")
        if idx < len(self.snaps):
            return self.snaps[idx]
        return self.snaps[-1]

    def sync_loss_streak_from_history(
        self, *, limit: int = 20, navigate: bool = True
    ) -> int:
        return 0


def _seed_fresh_balance(svc: DashboardService, amount: float = 50_000.0) -> None:
    good = _snap(
        available_ngn=amount,
        raw_text=f"NGN {amount:,.2f}",
        readable=True,
        verified=True,
    )
    assert svc._record_balance_observation(good) is True
    assert svc._balance_freshness()[0] == "fresh"


class TestClassifySnapshot:
    @pytest.mark.parametrize(
        "snap,code",
        [
            (_snap(readable=False, raw_text=""), BALANCE_MISSING),
            (_snap(readable=False, raw_text="****"), BALANCE_HIDDEN),
            (_snap(readable=False, raw_text="NGN ****"), BALANCE_HIDDEN),
            (_snap(readable=False, raw_text="••••"), BALANCE_HIDDEN),
            (_snap(readable=False, raw_text="Balance"), BALANCE_UNREADABLE),
            (
                # Digits present but marked unreadable/unparseable by driver.
                _snap(readable=False, raw_text="NGN 12.34.56"),
                BALANCE_UNPARSEABLE,
            ),
            (
                _snap(readable=True, verified=False, raw_text="NGN 1"),
                BALANCE_UNVERIFIED,
            ),
            (
                _snap(
                    readable=True,
                    partial=True,
                    raw_text="NGN 1",
                ),
                BALANCE_PARTIAL_RESPONSE,
            ),
            (
                _snap(
                    readable=True,
                    ambiguous_account=True,
                    raw_text="NGN 1",
                ),
                BALANCE_AMBIGUOUS_ACCOUNT,
            ),
            (
                _snap(
                    readable=False,
                    raw_text="",
                    read_error=BALANCE_READ_FAILED,
                ),
                BALANCE_READ_FAILED,
            ),
        ],
    )
    def test_blocked_case_codes(
        self, snap: BalanceSnapshot, code: str
    ) -> None:
        assert classify_snapshot_issue(snap) == code


class TestEvaluatePlacement:
    def test_stale_blocks_even_with_last_known(self) -> None:
        d = evaluate_balance_for_placement(
            freshness="stale",
            display_balance_ngn=239_000.0,
            snapshot=None,
        )
        assert d.allowed is False
        assert d.code == BALANCE_STALE
        assert d.customer_reason == CUSTOMER_BALANCE_BLOCK_REASON
        assert d.verified_balance_ngn is None
        assert d.display_balance_ngn == 239_000.0

    def test_unavailable_blocks(self) -> None:
        d = evaluate_balance_for_placement(
            freshness="unavailable",
            display_balance_ngn=None,
            snapshot=None,
        )
        assert d.allowed is False
        assert d.code == BALANCE_MISSING
        assert d.customer_reason == CUSTOMER_BALANCE_BLOCK_REASON

    def test_hidden_blocks_despite_fresh_display(self) -> None:
        d = evaluate_balance_for_placement(
            freshness="fresh",
            display_balance_ngn=50_000.0,
            snapshot=_snap(readable=False, raw_text="****"),
        )
        assert d.allowed is False
        assert d.code == BALANCE_HIDDEN
        assert d.verified_balance_ngn is None
        assert d.display_balance_ngn == 50_000.0

    def test_aging_needs_refresh(self) -> None:
        d = evaluate_balance_for_placement(
            freshness="aging",
            display_balance_ngn=10_000.0,
            snapshot=None,
        )
        assert d.allowed is False
        assert d.needs_refresh is True
        assert d.customer_reason == CUSTOMER_BALANCE_BLOCK_REASON

    def test_fresh_verified_allows(self) -> None:
        snap = _snap(
            available_ngn=12_345.0, raw_text="NGN 12345", readable=True
        )
        d = evaluate_balance_for_placement(
            freshness="fresh",
            display_balance_ngn=12_345.0,
            snapshot=snap,
        )
        assert d.allowed is True
        assert d.verified_balance_ngn == 12_345.0


class TestServiceGate:
    def test_each_block_code_surfaces(
        self, tmp_settings: Settings, request: pytest.FixtureRequest
    ) -> None:
        cases = [
            (
                BALANCE_MISSING,
                _snap(readable=False, raw_text=""),
            ),
            (
                BALANCE_HIDDEN,
                _snap(readable=False, raw_text="****"),
            ),
            (
                BALANCE_UNREADABLE,
                _snap(readable=False, raw_text="Wallet"),
            ),
            (
                BALANCE_UNPARSEABLE,
                _snap(readable=False, raw_text="NGN 12.34.56"),
            ),
            (
                BALANCE_UNVERIFIED,
                _snap(
                    available_ngn=1.0,
                    raw_text="NGN 1",
                    readable=True,
                    verified=False,
                ),
            ),
            (
                BALANCE_PARTIAL_RESPONSE,
                _snap(
                    available_ngn=1.0,
                    raw_text="NGN 1",
                    readable=True,
                    partial=True,
                ),
            ),
            (
                BALANCE_AMBIGUOUS_ACCOUNT,
                _snap(
                    available_ngn=1.0,
                    raw_text="NGN 1",
                    readable=True,
                    ambiguous_account=True,
                ),
            ),
            (
                BALANCE_READ_FAILED,
                _snap(
                    readable=False,
                    raw_text="",
                    read_error=BALANCE_READ_FAILED,
                ),
            ),
        ]
        for code, snap in cases:
            svc = DashboardService(tmp_settings)
            _seed_fresh_balance(svc, 80_000.0)
            decision = svc._ensure_verified_balance_for_placement(
                snapshot=snap, allow_refresh=False
            )
            assert decision.allowed is False, code
            assert decision.code == code
            assert decision.customer_reason == CUSTOMER_BALANCE_BLOCK_REASON
            assert decision.verified_balance_ngn is None
            # Last known still displayed, never used for sizing.
            assert svc._balance_ngn == 80_000.0
            pub = svc._placement_block_public()
            assert pub["placement_blocked"] is True
            assert pub["balance_block_code"] == code
            assert (
                pub["balance_block_customer_reason"]
                == CUSTOMER_BALANCE_BLOCK_REASON
            )

    def test_stale_blocks(self, tmp_settings: Settings) -> None:
        svc = DashboardService(tmp_settings)
        _seed_fresh_balance(svc, 40_000.0)
        old = (datetime.now(timezone.utc) - timedelta(minutes=90)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        svc._balance_observed_at = old
        svc.ledger.set_meta("balance_observed_at", old)
        decision = svc._ensure_verified_balance_for_placement(
            snapshot=None, allow_refresh=False
        )
        assert decision.allowed is False
        assert decision.code == BALANCE_STALE
        assert decision.customer_reason == CUSTOMER_BALANCE_BLOCK_REASON
        assert decision.display_balance_ngn == 40_000.0
        assert decision.verified_balance_ngn is None

    def test_aging_refresh_success_places(
        self, tmp_settings: Settings
    ) -> None:
        good = _snap(
            available_ngn=55_000.0,
            raw_text="NGN 55000",
            readable=True,
        )
        driver = _SeqDriver(tmp_settings, snaps=[good])
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: driver,
        )
        _seed_fresh_balance(svc, 50_000.0)
        aging = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        svc._balance_observed_at = aging
        svc.ledger.set_meta("balance_observed_at", aging)
        decision = svc._ensure_verified_balance_for_placement(
            driver=driver, snapshot=None, allow_refresh=True
        )
        assert decision.allowed is True
        assert decision.verified_balance_ngn == 55_000.0
        assert svc._balance_ngn == 55_000.0
        assert svc._placement_block_public()["placement_blocked"] is False

    def test_aging_refresh_fail_blocks(self, tmp_settings: Settings) -> None:
        hidden = _snap(readable=False, raw_text="****")
        driver = _SeqDriver(tmp_settings, snaps=[hidden])
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: driver,
        )
        _seed_fresh_balance(svc, 50_000.0)
        aging = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        svc._balance_observed_at = aging
        svc.ledger.set_meta("balance_observed_at", aging)
        decision = svc._ensure_verified_balance_for_placement(
            driver=driver, snapshot=None, allow_refresh=True
        )
        assert decision.allowed is False
        assert decision.code in {
            BALANCE_HIDDEN,
            BALANCE_AGING_REFRESH_FAILED,
        }
        assert decision.customer_reason == CUSTOMER_BALANCE_BLOCK_REASON
        assert decision.verified_balance_ngn is None
        # Last known preserved for display; not for sizing.
        assert svc._balance_ngn == 50_000.0

    def test_fresh_proceeds(self, tmp_settings: Settings) -> None:
        good = _snap(
            available_ngn=22_000.0, raw_text="NGN 22000", readable=True
        )
        svc = DashboardService(tmp_settings)
        decision = svc._ensure_verified_balance_for_placement(
            snapshot=good, allow_refresh=False
        )
        assert decision.allowed is True
        assert decision.verified_balance_ngn == 22_000.0

    def test_last_known_never_sizes_when_masked(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        _seed_fresh_balance(svc, 239_000.0)
        masked = _snap(readable=False, raw_text="****")
        decision = svc._ensure_verified_balance_for_placement(
            snapshot=masked, allow_refresh=False
        )
        assert decision.allowed is False
        assert decision.code == BALANCE_HIDDEN
        assert decision.verified_balance_ngn is None
        assert decision.display_balance_ngn == 239_000.0
        # Stake sizing must not use last known.
        guards_balance = decision.verified_balance_ngn
        assert guards_balance is None

    def test_no_blind_retry_on_block(self, tmp_settings: Settings) -> None:
        hidden = _snap(readable=False, raw_text="****")
        driver = _SeqDriver(tmp_settings, snaps=[hidden, hidden, hidden])
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: driver,
        )
        _seed_fresh_balance(svc)
        d1 = svc._ensure_verified_balance_for_placement(
            driver=driver, snapshot=hidden, allow_refresh=True
        )
        assert d1.allowed is False
        reads_after_first = driver.reads
        d2 = svc._ensure_verified_balance_for_placement(
            driver=driver, snapshot=hidden, allow_refresh=False
        )
        assert d2.allowed is False
        # allow_refresh=False → no extra driver reads (no blind retry loop).
        assert driver.reads == reads_after_first

    def test_masked_does_not_overwrite_balance_or_sod(
        self, tmp_settings: Settings
    ) -> None:
        snap = _snap(
            available_ngn=100_000.0, raw_text="NGN 100000", readable=True
        )
        svc = DashboardService(
            tmp_settings,
            driver_factory=lambda s, headed=True: _SeqDriver(
                s, snaps=[snap]
            ),
        )
        svc.refresh_balance()
        assert svc._balance_ngn == 100_000.0
        sod = svc.ledger.get_start_of_day_balance()
        observed = svc._balance_observed_at
        masked = _snap(readable=False, raw_text="****", available_ngn=0.0)
        assert svc._record_balance_observation(masked) is False
        assert svc._balance_ngn == 100_000.0
        assert svc._balance_observed_at == observed
        assert svc.ledger.get_start_of_day_balance() == sod

    def test_status_and_summary_surface_block(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        _seed_fresh_balance(svc, 9_000.0)
        svc._ensure_verified_balance_for_placement(
            snapshot=_snap(readable=False, raw_text="****"),
            allow_refresh=False,
        )
        client = TestClient(create_app(service=svc))
        for path in ("/api/status", "/api/summary"):
            data = client.get(path).json()
            assert data["placement_blocked"] is True
            assert data["balance_block_code"] == BALANCE_HIDDEN
            assert (
                data["balance_block_customer_reason"]
                == CUSTOMER_BALANCE_BLOCK_REASON
            )
            assert "BALANCE_HIDDEN" in data["balance_block_admin_reason"]
            # Last known still shown for context.
            assert data["balance_ngn"] == 9_000.0
            assert data["balance_observed_at"]
            assert data["balance_freshness"] == "fresh"
            # Not labelled as authorizing current/verified for placement.
            assert data.get("balance_data_label") == "observed"

    def test_customer_reason_exact_string(self) -> None:
        assert CUSTOMER_BALANCE_BLOCK_REASON == (
            "New placement paused because Wagerly could not verify "
            "your current balance."
        )


class TestUnaffectedPaths:
    """Scanning / alerts / settlement / open tickets still run while blocked."""

    def test_scan_status_fields_independent_of_block(
        self, tmp_settings: Settings
    ) -> None:
        svc = DashboardService(tmp_settings)
        _seed_fresh_balance(svc)
        svc._ensure_verified_balance_for_placement(
            snapshot=_snap(readable=False, raw_text="****"),
            allow_refresh=False,
        )
        # Settlement / history helpers still callable.
        assert svc.ledger.list_tickets(limit=10) == []
        split = svc.ledger.pnl_summary_split()
        assert "actual" in split and "paper" in split
        # Open-ticket read path (ledger) unaffected.
        svc.ledger.record_open_ticket(
            "t1",
            booking_code="ABC",
            total_odds=1.5,
            stake_ngn=100,
            legs=[{"selection": "A", "odds": 1.5}],
            mode="live",
            bet_type="single",
        )
        assert svc._ledger_open_ticket_count() == 1
        # Block still present after open-ticket work.
        assert svc._placement_block_public()["placement_blocked"] is True
