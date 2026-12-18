from __future__ import annotations

from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.web.connection import ConnectionService
from tt_elite_bot.web.schemas import DashboardSettingsUpdate
from tt_elite_bot.web.service import DashboardService


def test_customer_login_browser_setting_persists_without_restart(tmp_settings):
    service = DashboardService(tmp_settings)
    with customer_scope("owner"):
        assert service.get_settings().customer_login_headed is True
        service.update_settings(DashboardSettingsUpdate(customer_login_headed=False))
        assert service.get_settings().customer_login_headed is False
        service.update_settings(DashboardSettingsUpdate(customer_login_headed=True))
        assert service.get_settings().customer_login_headed is True


def test_login_failure_detail_is_redacted_and_logged(tmp_settings):
    service = DashboardService(tmp_settings)
    connection = ConnectionService(service)
    with customer_scope("owner"):
        connection._audit(
            "owner",
            "connection.login_failed",
            "password=secret123 otp=123456 phone 2348012345678",
        )
        row = service.ledger.list_activity(limit=1)[0]
        assert "secret123" not in str(row)
        assert "123456" not in str(row)
        assert "2348012345678" not in str(row)
        assert "SportyBet login failed" in str(row)
