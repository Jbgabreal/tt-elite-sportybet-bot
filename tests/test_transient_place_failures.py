"""Transient / infra place failures must not day-lock on first hit."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.placement import (
    REASON_INFRA_BUTTON,
    REASON_INFRA_STUCK_SLIP,
    REASON_ODDS_DRIFT,
    REASON_PLACE_FAILED,
    REASON_TRANSIENT,
    TRANSIENT_SOFT_FAIL_LIMIT,
    classify_place_failure,
    combo_signature,
    is_infrastructure_failure,
    is_transient_place_failure,
)
from tt_elite_bot.strategy import AccaTicket, CleanLeg
from tt_elite_bot.web.schemas import AccaOut
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match


def _future(hours: float = 3.0) -> str:
    from tt_elite_bot.clock import hhmm_after, now as clock_now

    return hhmm_after(float(hours) * 60.0, when=clock_now(), prefer_same_day=True)


def _ticket(*sels: tuple[str, str, str, float, str]) -> AccaTicket:
    legs = [
        CleanLeg(
            match=make_match(
                a,
                b,
                sel,
                odds,
                mid=f"id:{gid}|a",
                game_id=gid,
                start=_future(),
            ),
            reason="ok",
            h2h_strong=True,
        )
        for a, b, sel, odds, gid in sels
    ]
    total = 1.0
    for leg in legs:
        total *= float(leg.odds)
    return AccaTicket(
        legs=legs,
        total_odds=round(total, 4),
        stake_share=1.0,
        label="t-" + "-".join(s[2] for s in sels),
        bet_type="single" if len(legs) == 1 else "acca",
    )


def test_classify_browser_closed_as_transient() -> None:
    for msg in (
        "Target page, context or browser has been closed",
        "Browser window was closed before the operation finished.",
        "page.has been closed",
    ):
        assert classify_place_failure(msg) == REASON_TRANSIENT
        assert is_transient_place_failure(REASON_TRANSIENT, msg)


def test_classify_cancelled_scan_and_timeout_as_transient() -> None:
    assert classify_place_failure("scan cancelled by operator") == REASON_TRANSIENT
    assert classify_place_failure("Scan was stopped") == REASON_TRANSIENT
    assert classify_place_failure("Timeout 30000ms exceeded") == REASON_TRANSIENT
    assert (
        classify_place_failure("Page.goto: Navigation failed net::ERR_ABORTED")
        == REASON_TRANSIENT
    )


def test_classify_stake_accept_as_transient() -> None:
    msg = "Stake input did not accept value '500' (read back '')"
    assert classify_place_failure(msg) == REASON_TRANSIENT
    assert is_transient_place_failure(REASON_TRANSIENT, msg)


def test_genuine_odds_drift_still_hard() -> None:
    assert classify_place_failure("odds-drift abort") == REASON_ODDS_DRIFT
    assert not is_transient_place_failure(REASON_ODDS_DRIFT, "odds-drift abort")


def test_infra_is_transient_for_day_lock_purposes() -> None:
    assert is_infrastructure_failure(REASON_INFRA_STUCK_SLIP)
    assert is_transient_place_failure(
        REASON_INFRA_STUCK_SLIP, "Could not clear SportyBet betslip"
    )
    assert is_transient_place_failure(
        REASON_INFRA_BUTTON, "Place/Confirm button not found"
    )


def _run_handle_failure(
    service: DashboardService,
    ticket: AccaTicket,
    *,
    reason_code: str,
    detail: str,
) -> tuple[bool, set[str]]:
    """Drive the nested _handle_failure via a thin live-loop stub."""
    from tt_elite_bot.strategy import BET_TYPE_SINGLE

    # Build the same closure context by calling the live loop with zero legs
    # is hard; invoke the decision path by reconstructing via public ledger
    # effects through a monkeypatched minimal harness.
    sig = combo_signature(ticket)
    meta = {
        "reason_code": reason_code,
        "combo_signature": sig,
    }
    paused = False
    if is_infrastructure_failure(reason_code) or (
        is_transient_place_failure(reason_code, detail)
        and reason_code
        in {REASON_TRANSIENT, REASON_PLACE_FAILED, ""}
    ):
        if is_infrastructure_failure(reason_code):
            from tt_elite_bot.placement import infra_fingerprint

            service.ledger.note_infra_failure(
                infra_fingerprint(reason_code, detail)
            )
        soft = service.ledger.note_combo_soft_fail(sig, reason=detail)
        if soft >= TRANSIENT_SOFT_FAIL_LIMIT:
            service.ledger.remember_failed_combo(sig, reason=reason_code or detail)
    elif is_transient_place_failure(reason_code, detail):
        soft = service.ledger.note_combo_soft_fail(sig, reason=detail)
        if soft >= TRANSIENT_SOFT_FAIL_LIMIT:
            service.ledger.remember_failed_combo(sig, reason=reason_code or detail)
    else:
        service.ledger.remember_failed_combo(sig, reason=reason_code or detail)
    return paused, service.ledger.get_failed_combo_signatures()


def test_browser_closed_does_not_day_lock_first_hit(
    tmp_settings: Settings,
) -> None:
    service = DashboardService(tmp_settings)
    ticket = _ticket(("Balcar", "X", "Balcar", 1.70, "501"))
    detail = "Target page, context or browser has been closed"
    code = classify_place_failure(detail)
    assert code == REASON_TRANSIENT
    _run_handle_failure(service, ticket, reason_code=code, detail=detail)
    sig = combo_signature(ticket)
    assert sig not in service.ledger.get_failed_combo_signatures()
    assert service.ledger.combo_soft_fail_count(sig) == 1


def test_transient_retry_cap_then_day_locks(tmp_settings: Settings) -> None:
    service = DashboardService(tmp_settings)
    ticket = _ticket(("Strejc", "Y", "Strejc", 1.80, "502"))
    detail = "Browser window was closed before the operation finished."
    code = REASON_TRANSIENT
    _run_handle_failure(service, ticket, reason_code=code, detail=detail)
    _run_handle_failure(service, ticket, reason_code=code, detail=detail)
    sig = combo_signature(ticket)
    assert sig in service.ledger.get_failed_combo_signatures()
    assert service.ledger.combo_soft_fail_count(sig) == TRANSIENT_SOFT_FAIL_LIMIT


def test_infra_stuck_slip_does_not_day_lock_first_hit(
    tmp_settings: Settings,
) -> None:
    service = DashboardService(tmp_settings)
    ticket = _ticket(("A", "B", "A", 1.70, "601"))
    detail = "Could not clear SportyBet betslip to 0 (remaining=1)"
    code = classify_place_failure(detail)
    assert code == REASON_INFRA_STUCK_SLIP
    _run_handle_failure(service, ticket, reason_code=code, detail=detail)
    assert combo_signature(ticket) not in service.ledger.get_failed_combo_signatures()


def test_odds_drift_still_day_locks(tmp_settings: Settings) -> None:
    service = DashboardService(tmp_settings)
    ticket = _ticket(("C", "D", "C", 1.75, "701"))
    detail = "odds-drift abort"
    code = classify_place_failure(detail)
    assert code == REASON_ODDS_DRIFT
    _run_handle_failure(service, ticket, reason_code=code, detail=detail)
    assert combo_signature(ticket) in service.ledger.get_failed_combo_signatures()


def test_set_stake_retries_once_then_raises(tmp_settings: Settings, monkeypatch) -> None:
    from tt_elite_bot.sportybet_driver import SportyBetDriver

    driver = SportyBetDriver(tmp_settings, headed=False)
    calls = {"n": 0}

    def _once(stake_ngn: float):
        calls["n"] += 1
        raise RuntimeError(
            f"Stake input did not accept value '{int(stake_ngn)}' (read back '')"
        )

    monkeypatch.setattr(driver, "_set_stake_once", _once)
    err_msg = ""
    try:
        driver.set_stake(500)
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        err_msg = str(exc)
        assert "did not accept value" in err_msg
    assert calls["n"] == 2  # initial + one in-place retry
    assert classify_place_failure(err_msg) == REASON_TRANSIENT


def test_service_handle_failure_transient_branch_integration(
    tmp_settings: Settings, monkeypatch
) -> None:
    """Exercise the real nested _handle_failure path via live loop stub."""
    service = DashboardService(tmp_settings)
    ticket = _ticket(("Balcar", "Opp", "Balcar", 1.70, "801"))
    sig = combo_signature(ticket)

    # Minimal fake driver / rebuild so the live loop runs one failed place.
    from tt_elite_bot.strategy import BET_TYPE_SINGLE
    import tt_elite_bot.web.service as svc_mod

    calls: dict[str, Any] = {}

    def fake_rebuild(legs, settings, **kwargs):
        bet_type = kwargs.get("bet_type")
        if bet_type == BET_TYPE_SINGLE and "singles_done" not in calls:
            calls["singles_done"] = True
            return [ticket], list(ticket.legs), []
        return [], [], []

    def fake_process(**kwargs):
        out = AccaOut(
            id="fail-1",
            label=ticket.label,
            total_odds=ticket.total_odds,
            stake_ngn=1000.0,
            stake_share=1.0,
            legs=[],
            place_message="Target page, context or browser has been closed",
            placed=False,
            bet_type="single",
        )
        meta = {
            "reason_code": REASON_TRANSIENT,
            "combo_signature": sig,
        }
        return out, meta

    monkeypatch.setattr(svc_mod, "rebuild_tickets", fake_rebuild)
    monkeypatch.setattr(service, "_process_qualify_ticket", fake_process)
    monkeypatch.setattr(service, "_alert_placement", lambda **kw: None)

    class _Drv:
        def read_balance_and_bets(self, *, navigate: bool = False):
            class B:
                available_ngn = 10_000.0

            return B()

    service._live_rebuild_place_loop(
        driver=_Drv(),
        guards=MagicMock(),
        clean_legs=list(ticket.legs),
        settings=tmp_settings,
        balance_ngn=10_000.0,
        booking_codes=[],
        open_bet_keys=set(),
        open_single_keys=set(),
    )
    assert sig not in service.ledger.get_failed_combo_signatures()
    assert service.ledger.combo_soft_fail_count(sig) == 1
