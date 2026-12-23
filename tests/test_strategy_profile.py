from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.h2h import SameDayForm
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import verify_legs_h2h
from tests.conftest import make_match
from tests.test_strategy_bukola_rules import FakeH2H, _strong_report


def _client(opp_net: int | None) -> FakeH2H:
    candidate = make_match("A", "B", "A", 1.70)
    client = FakeH2H({("A", "B"): _strong_report("A", "B", "A", 7, 3)})
    forms = {
        "a": SameDayForm("A", wins=2, losses=0, status="verified"),
        "b": SameDayForm(
            "B",
            wins=max(opp_net or 0, 0),
            losses=max(-(opp_net or 0), 0),
            status="verified" if opp_net is not None else "unknown",
        ),
    }
    client.same_day_form_for = lambda player, ledger=None: forms[player.lower()]  # type: ignore[attr-defined]
    return client


def test_alpha_is_default_and_preserves_existing_selection(tmp_settings: Settings, ledger) -> None:
    assert tmp_settings.strategy_profile == "alpha"
    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)], _client(1), ledger, settings=tmp_settings
    )
    assert len(clean) == 1
    assert not rejected


def test_beta_rejects_positive_opponent_net(tmp_settings: Settings, ledger) -> None:
    settings = tmp_settings.model_copy(update={"strategy_profile": "beta"})
    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)], _client(1), ledger, settings=settings
    )
    assert not clean
    assert "[beta]" in rejected[0].reason
    assert "net +1" in rejected[0].reason


def test_beta_allows_zero_or_negative_opponent_net(tmp_settings: Settings, ledger) -> None:
    settings = tmp_settings.model_copy(update={"strategy_profile": "beta"})
    for net in (0, -1):
        clean, rejected, _ = verify_legs_h2h(
            [make_match("A", "B", "A", 1.70)], _client(net), ledger, settings=settings
        )
        assert len(clean) == 1
        assert not rejected


def test_beta_fails_closed_when_opponent_form_is_unavailable(tmp_settings: Settings, ledger) -> None:
    settings = tmp_settings.model_copy(update={"strategy_profile": "beta", "same_day_form_fail_closed": True})
    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)], _client(None), ledger, settings=settings
    )
    assert not clean
    assert "unavailable [beta]" in rejected[0].reason


def test_switching_back_to_alpha_restores_original_behavior(tmp_settings: Settings, ledger) -> None:
    beta = tmp_settings.model_copy(update={"strategy_profile": "beta"})
    alpha = tmp_settings.model_copy(update={"strategy_profile": "alpha"})
    beta_clean, _, _ = verify_legs_h2h([make_match("A", "B", "A", 1.70)], _client(1), ledger, settings=beta)
    alpha_clean, alpha_rejected, _ = verify_legs_h2h([make_match("A", "B", "A", 1.70)], _client(1), ledger, settings=alpha)
    assert not beta_clean
    assert len(alpha_clean) == 1
    assert not alpha_rejected


def test_strategy_profile_isolation(ledger) -> None:
    owner = ledger
    habibat = Ledger(ledger.db_path, customer_id="habibat-test")
    owner.set_dashboard_setting("strategy_profile", "beta")
    habibat.set_dashboard_setting("strategy_profile", "alpha")
    assert owner.get_dashboard_setting("strategy_profile") == "beta"
    assert habibat.get_dashboard_setting("strategy_profile") == "alpha"


def test_gamma_enforces_negative_opponent_form_from_persisted_browser_settings(tmp_path, tmp_settings, ledger) -> None:
    from tt_elite_bot.web.service import DashboardService

    svc = DashboardService(tmp_settings)
    svc.ledger.set_dashboard_setting("strategy_profile", "gamma")
    browser_settings = svc.settings_for_browser()
    assert browser_settings.strategy_profile == "gamma"

    for net in (0, 1):
        clean, rejected, _ = verify_legs_h2h(
            [make_match("A", "B", "A", 1.70)], _client(net), ledger,
            settings=browser_settings,
        )
        assert not clean and "[gamma]" in rejected[0].reason

    clean, rejected, _ = verify_legs_h2h(
        [make_match("A", "B", "A", 1.70)], _client(None), ledger,
        settings=browser_settings,
    )
    assert not clean and "opponent same-day form unavailable [gamma]" in rejected[0].reason

    for net in (-1, -2):
        clean, rejected, _ = verify_legs_h2h(
            [make_match("A", "B", "A", 1.70)], _client(net), ledger,
            settings=browser_settings,
        )
        assert len(clean) == 1 and not rejected


def test_strategy_api_models_accept_gamma_and_delta() -> None:
    from tt_elite_bot.web.connection import ConnectionAutomationRequest
    from tt_elite_bot.web.schemas import DashboardSettingsUpdate

    assert DashboardSettingsUpdate(strategy_profile="gamma").strategy_profile == "gamma"
    assert DashboardSettingsUpdate(strategy_profile="delta").strategy_profile == "delta"
    assert ConnectionAutomationRequest(
        auto_scan_enabled=True, strategy_profile="gamma", stake_pct=0.05
    ).strategy_profile == "gamma"
    assert ConnectionAutomationRequest(
        auto_scan_enabled=True, strategy_profile="delta", stake_pct=0.05
    ).strategy_profile == "delta"
