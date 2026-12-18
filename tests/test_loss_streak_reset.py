"""Reset Streak / manual override must survive the Bet History sync on Scan/Refresh."""
from __future__ import annotations

from pathlib import Path

from tt_elite_bot.config import ExecutionMode, Settings
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.web.schemas import DashboardSettingsUpdate
from tt_elite_bot.web.service import DashboardService


def _make_service(tmp_path: Path) -> DashboardService:
    settings = Settings(
        sqlite_path=tmp_path / "tt_elite.db",
        user_data_dir=tmp_path / "browser_profile",
        execution_mode=ExecutionMode.LIVE,
    )
    return DashboardService(settings)


def _trip_with_history(svc: DashboardService, raw: int = 5) -> None:
    """Simulate Bet History showing ``raw`` consecutive losses (kill switch trips)."""
    svc._apply_history_streak(raw, source="scan")
    assert svc.ledger.get_consecutive_losses() == raw
    assert svc.ledger.is_kill_switch_active() is True


def test_edge_a_reset_survives_scan_with_same_history(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "5"

    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False

    svc._apply_history_streak(5, source="refresh")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False


def test_edge_b_one_new_loss_after_reset_counts_as_one(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    svc._apply_history_streak(6, source="scan")
    assert svc.ledger.get_consecutive_losses() == 1
    assert svc.ledger.is_kill_switch_active() is False


def test_edge_c_five_new_losses_after_reset_trip_again(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    for raw, expected in ((7, 2), (8, 3), (9, 4)):
        svc._apply_history_streak(raw, source="scan")
        assert svc.ledger.get_consecutive_losses() == expected
        assert svc.ledger.is_kill_switch_active() is False
    svc._apply_history_streak(10, source="scan")
    assert svc.ledger.get_consecutive_losses() == 5
    assert svc.ledger.is_kill_switch_active() is True

    # Resetting again acknowledges all 10 raw losses.
    svc.reset_kill_switch()
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "10"
    svc._apply_history_streak(10, source="scan")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False


def test_edge_d_win_clears_offset_and_future_losses_count_normally(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    svc._apply_history_streak(0, source="scan")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "0"
    for raw in (1, 2, 3, 4):
        svc._apply_history_streak(raw, source="scan")
        assert svc.ledger.get_consecutive_losses() == raw
        assert svc.ledger.is_kill_switch_active() is False
    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 5
    assert svc.ledger.is_kill_switch_active() is True


def test_edge_e_explicit_resync_honours_raw_history(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    svc.update_settings(DashboardSettingsUpdate(sync_loss_streak=True))
    assert svc.ledger.get_dashboard_setting("sync_loss_streak_next") == "1"
    svc._apply_history_streak(5, source="refresh")
    assert svc.ledger.get_consecutive_losses() == 5
    assert svc.ledger.is_kill_switch_active() is True
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "0"
    assert svc.ledger.get_dashboard_setting("sync_loss_streak_next") == "0"


def test_edge_f_upgrade_without_recorded_history_uses_stored_streak(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    # Pre-upgrade state: streak 5 and kill switch on, no last_history_loss_streak.
    svc.ledger.set_consecutive_losses(5)
    svc.ledger.activate_kill_switch("5 consecutive losses")
    assert svc.ledger.get_meta("last_history_loss_streak") in (None, "0")
    svc.reset_kill_switch()
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "5"
    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False


def test_manual_override_below_history_is_kept(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.update_settings(DashboardSettingsUpdate(loss_streak_override=2))
    assert svc.ledger.get_consecutive_losses() == 2
    assert svc.ledger.is_kill_switch_active() is False
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "3"
    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 2
    assert svc.ledger.is_kill_switch_active() is False
    svc._apply_history_streak(6, source="scan")
    assert svc.ledger.get_consecutive_losses() == 3


def test_manual_override_to_zero_after_reset_keeps_baseline(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    # Stored streak is now 0; baseline must still come from raw history / offset.
    svc.update_settings(DashboardSettingsUpdate(loss_streak_override=0))
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "5"
    svc._apply_history_streak(5, source="refresh")
    assert svc.ledger.get_consecutive_losses() == 0


def test_manual_override_at_or_above_history_clears_offset(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    svc.update_settings(DashboardSettingsUpdate(loss_streak_override=5))
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "0"
    assert svc.ledger.get_consecutive_losses() == 5
    assert svc.ledger.is_kill_switch_active() is True


def test_no_reset_keeps_existing_behaviour(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    svc._apply_history_streak(3, source="scan")
    assert svc.ledger.get_consecutive_losses() == 3
    assert svc.ledger.is_kill_switch_active() is False
    svc._apply_history_streak(5, source="refresh")
    assert svc.ledger.get_consecutive_losses() == 5
    assert svc.ledger.is_kill_switch_active() is True
    svc._apply_history_streak(2, source="scan")
    assert svc.ledger.get_consecutive_losses() == 2
    assert svc.ledger.is_kill_switch_active() is False


def test_offset_is_customer_scoped(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    with customer_scope("habibat-test"):
        assert svc.ledger.get_meta("loss_streak_reset_offset") in (None, "0")
        svc._apply_history_streak(3, source="scan")
        assert svc.ledger.get_consecutive_losses() == 3
    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False


def test_stale_pending_resync_flag_does_not_undo_reset(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    # Flag left at 1 by an older build that never consumed it.
    svc.ledger.set_dashboard_setting("sync_loss_streak_next", "1")
    svc.reset_kill_switch()
    assert svc.ledger.get_dashboard_setting("sync_loss_streak_next") == "0"
    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 0
    assert svc.ledger.is_kill_switch_active() is False


def test_explicit_resync_requested_after_reset_is_honoured(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    _trip_with_history(svc, 5)
    svc.reset_kill_switch()
    svc.update_settings(DashboardSettingsUpdate(sync_loss_streak=True))
    svc._apply_history_streak(5, source="scan")
    assert svc.ledger.get_consecutive_losses() == 5
    assert svc.ledger.get_meta("loss_streak_reset_offset") == "0"
