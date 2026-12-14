"""Clean-leg Telegram alerts: formatting, dedupe, odds move, PASS path."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.notifier import (
    CLEAN_LEG_ODDS_RESEND_DELTA,
    LAGOS_TZ,
    TelegramNotifier,
    clean_leg_alert_key,
    format_clean_legs_message,
    match_has_started,
    select_clean_legs_to_alert,
)
from tt_elite_bot.strategy import AccaTicket, CleanLeg, StrategyResult
from tests.conftest import make_match


def _leg(
    a: str = "Alpha, A",
    b: str = "Beta, B",
    sel: str | None = None,
    odds: float = 1.70,
    *,
    mid: str = "m1",
    game_id: str = "100",
    start: str = "23:59",
    h2h_wr: float = 0.70,
    h2h_n: int = 10,
    same_day_net: int | None = 2,
    fade: bool = False,
) -> CleanLeg:
    selection = sel or a
    return CleanLeg(
        match=make_match(
            a, b, selection, odds, mid=mid, game_id=game_id, start=start
        ),
        reason="ok",
        h2h_win_rate=h2h_wr,
        h2h_meetings=h2h_n,
        h2h_strong=True,
        same_day_wins=3 if same_day_net is not None else None,
        same_day_losses=1 if same_day_net is not None else None,
        same_day_net=same_day_net,
        fade_cold_opp=fade,
    )


def _notifier(
    settings: Settings, captured: list[dict]
) -> TelegramNotifier:
    settings.telegram_bot_token = "TOKEN"
    settings.telegram_chat_id = "123"
    settings.telegram_clean_leg_alerts = True

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return TelegramNotifier(settings, client=client)


def test_format_clean_legs_message_includes_required_fields() -> None:
    leg = _leg(fade=True, start="16:05")
    text = format_clean_legs_message(
        [leg],
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
    )
    assert text.startswith("🤖 Klembet Bot — Clean leg(s)")
    assert "Alpha, A v Beta, B" in text
    assert "Alpha, A @ 1.70" in text
    assert "WAT" in text
    assert "H2H: 70%" in text
    assert "10 meetings" in text
    assert "Same-day net: +2" in text
    assert "FADE COLD OPP" in text
    assert "PASS — Fewer than 2 clean legs qualify" in text


def test_match_has_started_uses_lagos_clock() -> None:
    now = datetime(2026, 12, 14, 16, 10, tzinfo=LAGOS_TZ)
    assert match_has_started("16:05", now=now) is True
    assert match_has_started("16:15", now=now) is False
    assert match_has_started(None, now=now) is False


def test_no_send_when_no_clean_legs(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    result = StrategyResult(
        status="PASS", reason="no legs", clean_legs=[]
    )
    assert notifier.alert_clean_legs(result, ledger) is False
    assert captured == []
    notifier.close()


def test_no_send_when_only_started_matches(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    now = datetime.now(LAGOS_TZ)
    started = (now - timedelta(minutes=5)).strftime("%H:%M")
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[_leg(start=started)],
    )
    assert notifier.alert_clean_legs(result, ledger, now=now) is False
    assert captured == []
    notifier.close()


def test_pass_still_sends_clean_legs(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    # Keep silent_on_pass True — clean-leg alerts are independent.
    tmp_settings.silent_on_pass = True
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=2)).strftime("%H:%M")
    leg = _leg(start=future)
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[leg],
    )
    assert notifier.alert_clean_legs(result, ledger) is True
    assert len(captured) == 1
    text = captured[0]["text"]
    assert "Klembet Bot — Clean leg(s)" in text
    assert "PASS — Fewer than 2 clean legs qualify" in text
    assert "Alpha, A v Beta, B" in text
    notifier.close()


def test_dedupe_across_scans(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=3)).strftime("%H:%M")
    leg = _leg(odds=1.70, start=future)
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[leg],
    )
    assert notifier.alert_clean_legs(result, ledger) is True
    assert len(captured) == 1

    # Same clean leg, same odds → no second send
    assert notifier.alert_clean_legs(result, ledger) is False
    assert len(captured) == 1

    key = clean_leg_alert_key(leg)
    row = ledger.get_clean_leg_alert(key)
    assert row is not None
    assert row["active"] is True
    assert abs(row["last_odds"] - 1.70) < 1e-9
    notifier.close()


def test_resend_on_odds_move(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=3)).strftime("%H:%M")
    first = _leg(odds=1.70, start=future)
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[first],
    )
    assert notifier.alert_clean_legs(result, ledger) is True

    # Move under threshold → still silent
    small = _leg(odds=1.70 + CLEAN_LEG_ODDS_RESEND_DELTA - 0.01, start=future)
    small_result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[small],
    )
    assert notifier.alert_clean_legs(small_result, ledger) is False
    assert len(captured) == 1

    # Move by 0.05+ → resend
    moved = _leg(odds=1.70 + CLEAN_LEG_ODDS_RESEND_DELTA, start=future)
    moved_result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[moved],
    )
    assert notifier.alert_clean_legs(moved_result, ledger) is True
    assert len(captured) == 2
    assert "@ 1.75" in captured[1]["text"]
    notifier.close()


def test_resend_after_drop_out_of_clean(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=3)).strftime("%H:%M")
    leg = _leg(start=future)
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[leg],
    )
    assert notifier.alert_clean_legs(result, ledger) is True

    empty = StrategyResult(status="PASS", reason="no legs", clean_legs=[])
    assert notifier.alert_clean_legs(empty, ledger) is False
    key = clean_leg_alert_key(leg)
    assert ledger.get_clean_leg_alert(key)["active"] is False

    # Same odds again after drop → resend
    assert notifier.alert_clean_legs(result, ledger) is True
    assert len(captured) == 2
    assert ledger.get_clean_leg_alert(key)["active"] is True
    notifier.close()


def test_failed_send_does_not_break_or_mark_sent(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    tmp_settings.telegram_bot_token = "TOKEN"
    tmp_settings.telegram_chat_id = "123"
    tmp_settings.telegram_clean_leg_alerts = True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"ok": False})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(tmp_settings, client=client)
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=3)).strftime("%H:%M")
    leg = _leg(start=future)
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[leg],
    )
    assert notifier.alert_clean_legs(result, ledger) is False
    assert ledger.get_clean_leg_alert(clean_leg_alert_key(leg)) is None
    notifier.close()


def test_setting_off_skips_send(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    tmp_settings.telegram_clean_leg_alerts = False
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=3)).strftime("%H:%M")
    result = StrategyResult(
        status="PASS",
        reason="Fewer than 2 clean legs qualify",
        clean_legs=[_leg(start=future)],
    )
    assert notifier.alert_clean_legs(result, ledger) is False
    assert captured == []
    notifier.close()


def test_qualify_note_mentions_booking_codes(
    tmp_settings: Settings, ledger: Ledger
) -> None:
    captured: list[dict] = []
    notifier = _notifier(tmp_settings, captured)
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=3)).strftime("%H:%M")
    legs = [
        _leg(a="A1", b="B1", mid="m1", game_id="1", start=future, odds=1.70),
        _leg(a="A2", b="B2", mid="m2", game_id="2", start=future, odds=1.80),
    ]
    ticket = AccaTicket(legs=legs, total_odds=3.06, stake_share=1.0, label="acca-1")
    result = StrategyResult(
        status="QUALIFY",
        reason="1 independent acca(s) built from 2 clean legs",
        clean_legs=legs,
        tickets=[ticket],
    )
    assert notifier.alert_clean_legs(
        result, ledger, booking_codes=["ABC123"]
    ) is True
    text = captured[0]["text"]
    assert "Ticket this scan: booked/placed — ABC123" in text
    notifier.close()


def test_select_uses_game_id_key(ledger: Ledger) -> None:
    future = (datetime.now(LAGOS_TZ) + timedelta(hours=2)).strftime("%H:%M")
    leg = _leg(mid="different-match-id", game_id="555", start=future)
    assert clean_leg_alert_key(leg).startswith("id:555|")
    chosen = select_clean_legs_to_alert([leg], ledger)
    assert chosen == [leg]


def test_toronto_conversion_present_in_kickoff_line() -> None:
    text = format_clean_legs_message(
        [_leg(start="16:05")],
        status="PASS",
        reason="x",
    )
    # Lagos 16:05 → Toronto 10:05 EST (winter) or 11:05 EDT (summer)
    assert "16:05 WAT" in text
    assert ZoneInfo("America/Toronto")  # import used / available
    assert "EST" in text or "EDT" in text
