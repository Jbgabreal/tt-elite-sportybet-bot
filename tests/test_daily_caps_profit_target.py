"""Daily bet cap, SportyBet limit detection, and profit-target gates."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from tt_elite_bot.config import Settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.notifier import site_session_date
from tt_elite_bot.placement import (
    REASON_DAILY_BET_CAP,
    REASON_PROFIT_TARGET,
    REASON_SPORTYBET_DAILY_LIMIT,
    classify_place_failure,
    is_daily_limit_text,
)
from tt_elite_bot.web.schemas import DailyCapsOut, StrategySettingsOut


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        sqlite_path=tmp_path / "daily.db",
        user_data_dir=tmp_path / "profile",
        artifacts_dir=tmp_path / "artifacts",
        site_timezone="America/Toronto",
        max_daily_bets=0,
        daily_profit_target_pct=0.0,
        daily_profit_target_ngn=0.0,
        max_daily_loss_ngn=100_000,
    )


@pytest.fixture
def ledger(settings: Settings) -> Ledger:
    return Ledger(settings.sqlite_path)


class TestMaxDailyBetsUnlimitedDefault:
    def test_settings_default_is_unlimited(self) -> None:
        assert int(Settings.model_fields["max_daily_bets"].default) == 0
        assert float(Settings.model_fields["daily_profit_target_pct"].default) == 0.0
        assert float(Settings.model_fields["daily_profit_target_ngn"].default) == 0.0

    def test_strategy_schema_defaults(self) -> None:
        out = StrategySettingsOut()
        assert out.max_daily_bets == 0
        assert out.daily_profit_target_pct == 0.0
        assert out.daily_profit_target_ngn == 0.0

    def test_zero_means_unlimited(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        settings.max_daily_bets = 0
        g = Guardrails(settings, ledger)
        for _ in range(25):
            ledger.increment_daily_bet(100)
        assert g.check_daily_caps().allowed

    def test_positive_cap_blocks(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        settings.max_daily_bets = 2
        g = Guardrails(settings, ledger)
        ledger.increment_daily_bet(100)
        ledger.increment_daily_bet(100)
        d = g.check_daily_caps()
        assert not d.allowed
        assert any("MAX_DAILY_BETS" in r for r in d.reasons)


class TestSportyBetDailyLimitDetection:
    def test_generic_limit_keywords(self) -> None:
        assert is_daily_limit_text("You have reached your daily bet limit")
        assert is_daily_limit_text("Maximum number of bets exceeded")
        assert is_daily_limit_text("Betting limit exceeded for today")
        assert is_daily_limit_text("Limit reached")
        assert not is_daily_limit_text("Bet placed successfully")
        assert not is_daily_limit_text("Selection already in your open bets")

    def test_classify_reason_code(self) -> None:
        assert (
            classify_place_failure(
                "sportybet_daily_limit: You have reached your daily bet limit"
            )
            == REASON_SPORTYBET_DAILY_LIMIT
        )
        assert (
            classify_place_failure("Maximum bets exceeded on your account")
            == REASON_SPORTYBET_DAILY_LIMIT
        )
        assert (
            classify_place_failure("MAX_DAILY_BETS reached (20/20)")
            == REASON_DAILY_BET_CAP
        )
        assert (
            classify_place_failure(
                "DAILY_PROFIT_TARGET reached (profit ₦5000 ≥ 5.00% of SoD)"
            )
            == REASON_PROFIT_TARGET
        )

    def test_mark_stops_further_preflight(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(settings, ledger)
        assert g.check_daily_caps().allowed
        first = ledger.mark_sportybet_daily_limit(detail="limit toast")
        assert first is True
        assert ledger.is_sportybet_daily_limit_hit()
        d = g.check_daily_caps()
        assert not d.allowed
        assert any("sportybet_daily_limit" in r for r in d.reasons)
        assert ledger.mark_sportybet_daily_limit(detail="again") is False


class TestProfitTarget:
    def test_off_by_default(self, settings: Settings, ledger: Ledger) -> None:
        g = Guardrails(settings, ledger)
        ledger.note_balance_observation(200_000)
        assert g.check_profit_target(balance_ngn=250_000).allowed

    def test_pct_target_stops_placing(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        settings.daily_profit_target_pct = 0.05
        g = Guardrails(settings, ledger)
        day = site_session_date(settings)
        ledger.note_balance_observation(200_000, day=day, settings=settings)
        assert g.check_profit_target(balance_ngn=205_000, day=day).allowed
        blocked = g.check_profit_target(balance_ngn=211_000, day=day)
        assert not blocked.allowed
        assert any("DAILY_PROFIT_TARGET" in r for r in blocked.reasons)

    def test_ngn_target_and_min_of_both(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        settings.daily_profit_target_pct = 0.10  # ₦20k on 200k SoD
        settings.daily_profit_target_ngn = 5_000  # lower → stop first
        g = Guardrails(settings, ledger)
        day = site_session_date(settings)
        ledger.note_balance_observation(200_000, day=day, settings=settings)
        blocked = g.check_profit_target(balance_ngn=205_500, day=day)
        assert not blocked.allowed

    def test_sod_balance_first_read_only(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        day = site_session_date(settings)
        assert ledger.get_start_of_day_balance(day=day) is None
        assert (
            ledger.note_balance_observation(100_000, day=day, settings=settings)
            == 100_000
        )
        assert (
            ledger.note_balance_observation(150_000, day=day, settings=settings)
            == 100_000
        )
        assert ledger.get_start_of_day_balance(day=day) == 100_000

    def test_once_per_day_alert(self, ledger: Ledger) -> None:
        assert ledger.claim_once_per_day_alert("max_daily_bets") is True
        assert ledger.claim_once_per_day_alert("max_daily_bets") is False
        assert ledger.claim_once_per_day_alert("daily_profit_target") is True

    def test_daily_progress_payload(
        self, settings: Settings, ledger: Ledger
    ) -> None:
        settings.max_daily_bets = 10
        settings.daily_profit_target_pct = 0.05
        day = site_session_date(settings)
        ledger.note_balance_observation(100_000, day=day, settings=settings)
        ledger.increment_daily_bet(500, day=day)
        progress = ledger.daily_progress(balance_ngn=103_000, settings=settings)
        out = DailyCapsOut(**progress)
        assert out.day == day
        assert out.bets_count == 1
        assert out.max_daily_bets == 10
        assert out.bets_unlimited is False
        assert out.start_of_day_balance_ngn == 100_000
        assert out.day_profit_ngn == 3_000
        assert out.effective_profit_target_ngn == 5_000
        assert out.profit_target_reached is False

    def test_site_session_date_toronto(self, settings: Settings) -> None:
        # 2026-03-15 03:30 UTC → still 2026-03-14 evening in Toronto (EDT/EST).
        when = datetime(2026, 3, 15, 3, 30, tzinfo=timezone.utc)
        assert site_session_date(settings, when=when) == "2026-03-14"
