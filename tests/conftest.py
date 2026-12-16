"""Shared fixtures."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import MatchCandidate


def authed_client(app: Any) -> TestClient:
    """
    TestClient with owner Bearer so write routes succeed.

    Mirrors the localhost dashboard HTML injecting the owner token.
    """
    store = app.state.auth_store
    token = store.ensure_owner_token()
    return TestClient(
        app, headers={"Authorization": f"Bearer {token}"}
    )


def _default_test_kickoff() -> str:
    """
    Kickoff ~3h ahead of local wall clock, staying on today's calendar day.

    Site-tz midnight rollover treats clocks >12h ahead as "yesterday", and
    ``session_date`` pinning treats a post-midnight HH:MM as already past.
    Prefer same-day 23:50 when ``now + 3h`` would cross midnight.
    """
    now = datetime.now().astimezone()
    target = now + timedelta(hours=3)
    if target.date() != now.date():
        end = now.replace(hour=23, minute=50, second=0, microsecond=0)
        target = end if end > now + timedelta(minutes=20) else now + timedelta(minutes=20)
        if target.date() != now.date():
            target = end
    return target.strftime("%H:%M")


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return load_settings(
        mode="dry_run",
        sqlite_path=tmp_path / "test.db",
        artifacts_dir=tmp_path / "artifacts",
        user_data_dir=tmp_path / "profile",
        telegram_bot_token="",
        telegram_chat_id="",
        min_leg_odds=1.45,
        max_leg_odds=1.99,
        banned_short_odds=1.35,
        excluded_odds_min=0.0,
        excluded_odds_max=-1.0,
        max_negative_drift=0.08,
        min_acca_odds=3.00,
        preferred_acca_odds=4.00,
        stake_pct=0.025,
        same_day_net_veto_max=-2,
        same_day_hot_net_min=2,
        fade_cold_opp_net_max=-2,
        same_day_form_fail_closed=True,
        min_stake_ngn=100,
        max_stake_ngn=50_000,
        max_consecutive_losses=5,
        max_daily_bets=0,
        max_daily_loss_ngn=100_000,
        site_timezone="America/Toronto",
    )


@pytest.fixture
def ledger(tmp_settings: Settings) -> Ledger:
    return Ledger(tmp_settings.sqlite_path)


def make_match(
    a: str,
    b: str,
    selection: str,
    odds: float,
    *,
    # Default stays inside the site-tz ±12h rollover window (see _default_test_kickoff).
    start: str | None = None,
    mid: str | None = None,
    game_id: str | None = None,
    side_index: int | None = None,
    tournament_id: str = "36377",
    tournament_name: str = "TT Elite Series",
) -> MatchCandidate:
    match_id = mid or f"{a}|{b}|{selection}|{odds}".lower()
    if side_index is None:
        side_index = 0 if selection == a else 1
    return MatchCandidate(
        match_id=match_id,
        player_a=a,
        player_b=b,
        selection=selection,
        odds=odds,
        start_time=_default_test_kickoff() if start is None else start,
        game_id=game_id,
        side_index=side_index,
        tournament_id=tournament_id,
        tournament_name=tournament_name,
    )
