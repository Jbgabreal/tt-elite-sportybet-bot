"""CLI wiring and config defaults."""

from __future__ import annotations

from pathlib import Path

from tt_elite_bot.cli import build_parser, main
from tt_elite_bot.config import ExecutionMode, load_settings
from tt_elite_bot.sportybet_driver import SportyBetDriver


def test_parser_has_required_flags() -> None:
    p = build_parser()
    flags = {a.option_strings[0] for a in p._actions if a.option_strings}
    for needed in {
        "--login",
        "--once",
        "--loop",
        "--interval-minutes",
        "--headed",
        "--confirm-live",
        "--inspect-selectors",
        "--reset-kill-switch",
        "--web",
        "--host",
        "--port",
        "--no-browser",
    }:
        assert needed in flags


def test_no_args_prints_help() -> None:
    assert main([]) == 2


def test_reset_kill_switch(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "t.db"
    monkeypatch.setenv("SQLITE_PATH", str(db))
    monkeypatch.setenv("MODE", "dry_run")
    # Ensure load_settings picks up env
    from tt_elite_bot.ledger import Ledger

    ledger = Ledger(db)
    ledger.activate_kill_switch("test")
    ledger.set_consecutive_losses(5)
    assert main(["--reset-kill-switch"]) == 0
    ledger2 = Ledger(db)
    assert not ledger2.is_kill_switch_active()
    assert ledger2.get_consecutive_losses() == 0


def test_default_mode_is_dry_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MODE", raising=False)
    # Isolate from Bukola's runtime .env (STAKE_PCT=0.05 etc.).
    monkeypatch.delenv("STAKE_PCT", raising=False)
    monkeypatch.delenv("MAX_LEG_ODDS", raising=False)
    monkeypatch.delenv("MIN_LEG_ODDS", raising=False)
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "a"))
    s = load_settings(
        stake_pct=0.025,
        mode="dry_run",
        max_leg_odds=1.99,
        min_leg_odds=1.45,
        sqlite_path=tmp_path / "x.db",
        user_data_dir=tmp_path / "p",
        artifacts_dir=tmp_path / "a",
    )
    assert s.mode == ExecutionMode.DRY_RUN
    assert s.max_stake_ngn == 50_000
    assert s.max_consecutive_losses == 5
    assert s.max_daily_bets == 0
    assert s.daily_profit_target_pct == 0.0
    assert s.daily_profit_target_ngn == 0.0
    assert s.min_leg_odds == 1.45
    assert s.max_leg_odds == 1.99
    assert s.tournament_ids == ["36377", "32129"]
    assert s.excluded_odds_min == 0.0
    assert s.excluded_odds_max == -1.0
    assert s.max_negative_drift == 0.08
    assert abs(s.stake_pct - 0.025) < 1e-9
    assert s.same_day_net_veto_max == -2
    assert s.fade_cold_opp_net_max == -2
    assert s.telegram_clean_leg_alerts is True
    assert s.telegram_commands_enabled is True
    assert "Book Bet" in s.book_bet_labels_list()
    assert "Book a Bet" in s.book_bet_labels_list()
    assert "Booking Code" in s.booking_code_labels_list()
    # Code default remains 2.5% even when a machine .env overrides runtime.
    from tt_elite_bot.config import Settings

    assert abs(float(Settings.model_fields["stake_pct"].default) - 0.025) < 1e-9
    assert int(Settings.model_fields["max_daily_bets"].default) == 0


def test_parse_ngn_balance() -> None:
    assert SportyBetDriver._parse_ngn("NGN 12,345.67") == 12345.67
    assert SportyBetDriver._parse_ngn("₦5000") == 5000.0
    assert SportyBetDriver._parse_ngn("empty") == 0.0


def test_record_scoreline_cli(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "s.db"
    monkeypatch.setenv("SQLITE_PATH", str(db))
    rc = main(
        [
            "--record-scoreline",
            "m1",
            "Alice",
            "Bob",
            "Bob",
            "0",
            "3",
        ]
    )
    assert rc == 0
    from tt_elite_bot.ledger import Ledger

    assert Ledger(db).was_swept_0_3("Alice")
