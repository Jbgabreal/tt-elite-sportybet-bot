"""Per-leg tournament navigation for Cup / mixed placements."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from tt_elite_bot.config import Settings
from tt_elite_bot.placement import (
    REASON_PLACE_FAILED,
    classify_place_failure,
    combo_signature,
    is_row_not_found_failure,
)
from tt_elite_bot.sportybet_driver import SportyBetDriver
from tt_elite_bot.strategy import AccaTicket, CleanLeg
from tt_elite_bot.tournaments import (
    TOURNAMENT_TT_CUP,
    TOURNAMENT_TT_ELITE,
    combined_listing_url,
    tournament_listing_url,
)
from tt_elite_bot.web.service import DashboardService
from tests.conftest import make_match


def _future_start(hours: float = 3.0) -> str:
    from tt_elite_bot.clock import hhmm_after, now as clock_now

    return hhmm_after(float(hours) * 60.0, when=clock_now(), prefer_same_day=True)


def _leg(
    *,
    a: str,
    b: str,
    sel: str,
    odds: float,
    mid: str,
    gid: str,
    tournament_id: str,
    tournament_name: str,
) -> CleanLeg:
    return CleanLeg(
        match=make_match(
            a,
            b,
            sel,
            odds,
            mid=mid,
            game_id=gid,
            start=_future_start(),
            tournament_id=tournament_id,
            tournament_name=tournament_name,
        ),
        reason="ok",
        h2h_strong=True,
    )


def _cup_leg() -> CleanLeg:
    return _leg(
        a="Jamrich, Robert",
        b="Other, Player",
        sel="Jamrich, Robert",
        odds=1.70,
        mid="cup|29274|a",
        gid="29274",
        tournament_id=TOURNAMENT_TT_CUP,
        tournament_name="International TT Cup",
    )


def _elite_leg() -> CleanLeg:
    return _leg(
        a="Alice",
        b="Bob",
        sel="Alice",
        odds=1.80,
        mid="elite|100|a",
        gid="100",
        tournament_id=TOURNAMENT_TT_ELITE,
        tournament_name="TT Elite Series",
    )


class _FakePage:
    def __init__(self, url: str) -> None:
        self.url = url

    def locator(self, _sel: str) -> Any:
        class _Loc:
            def count(self) -> int:
                return 2

        return _Loc()


def _driver_with_nav_tracking(
    tmp_settings: Settings,
) -> tuple[SportyBetDriver, list[str]]:
    tmp_settings.tournament_ids = [TOURNAMENT_TT_ELITE, TOURNAMENT_TT_CUP]
    driver = SportyBetDriver(tmp_settings, headed=False)
    gotos: list[str] = []
    # Start on Elite listing (the buggy live state).
    driver._page = _FakePage(tournament_listing_url(TOURNAMENT_TT_ELITE))  # type: ignore[assignment]
    driver._context = object()  # type: ignore[assignment]

    def _goto(url: Optional[str] = None) -> None:
        target = (url or driver.tt_elite_url).strip()
        gotos.append(target)
        driver._page.url = target  # type: ignore[union-attr]

    driver.goto_tournament = _goto  # type: ignore[method-assign]
    driver._assert_leg_far_enough_from_kickoff = lambda leg: None  # type: ignore[method-assign]
    driver.save_placement_failure_artifacts = (  # type: ignore[method-assign]
        lambda *a, **k: tmp_settings.artifacts_dir / "x.png"
    )
    driver._betslip_selection_count = lambda: 0  # type: ignore[method-assign]
    return driver, gotos


def test_cup_single_navigates_from_elite_page(tmp_settings: Settings) -> None:
    driver, gotos = _driver_with_nav_tracking(tmp_settings)
    cup = _cup_leg()
    clicks: list[str] = []

    def _try(leg: CleanLeg) -> dict[str, Any]:
        clicks.append(driver._page_url())
        if TOURNAMENT_TT_CUP in driver._page_url():
            return {
                "status": "ok",
                "found_row": True,
                "odds_found": 2,
                "row_count": 5,
                "matched_row": None,
                "side": 0,
                "last_click_error": None,
            }
        return {
            "status": "row_not_found",
            "found_row": False,
            "odds_found": 0,
            "row_count": 13,
            "matched_row": None,
            "side": 0,
            "last_click_error": None,
        }

    driver._try_click_selection_on_current_page = _try  # type: ignore[method-assign]
    driver._click_selection(cup)
    assert tournament_listing_url(TOURNAMENT_TT_CUP) in gotos
    assert any(TOURNAMENT_TT_CUP in u for u in clicks)


def test_already_on_cup_page_skips_navigation(tmp_settings: Settings) -> None:
    driver, gotos = _driver_with_nav_tracking(tmp_settings)
    driver._page.url = tournament_listing_url(TOURNAMENT_TT_CUP)  # type: ignore[union-attr]
    cup = _cup_leg()

    def _try(leg: CleanLeg) -> dict[str, Any]:
        return {
            "status": "ok",
            "found_row": True,
            "odds_found": 2,
            "row_count": 4,
            "matched_row": None,
            "side": 0,
            "last_click_error": None,
        }

    driver._try_click_selection_on_current_page = _try  # type: ignore[method-assign]
    driver._click_selection(cup)
    assert gotos == []


def test_fallback_searches_other_tournament_pages(tmp_settings: Settings) -> None:
    driver, gotos = _driver_with_nav_tracking(tmp_settings)
    elite = _elite_leg()
    seen_urls: list[str] = []

    def _try(leg: CleanLeg) -> dict[str, Any]:
        url = driver._page_url()
        seen_urls.append(url)
        if TOURNAMENT_TT_CUP in url and TOURNAMENT_TT_ELITE in url:
            return {
                "status": "ok",
                "found_row": True,
                "odds_found": 2,
                "row_count": 20,
                "matched_row": None,
                "side": 0,
                "last_click_error": None,
            }
        return {
            "status": "row_not_found",
            "found_row": False,
            "odds_found": 0,
            "row_count": 10,
            "matched_row": None,
            "side": 0,
            "last_click_error": None,
        }

    driver._try_click_selection_on_current_page = _try  # type: ignore[method-assign]
    # Start off any tournament listing so we navigate to primary first.
    driver._page.url = "https://www.sportybet.com/ng/other"  # type: ignore[union-attr]
    driver._click_selection(elite)
    combined = combined_listing_url([TOURNAMENT_TT_ELITE, TOURNAMENT_TT_CUP])
    assert tournament_listing_url(TOURNAMENT_TT_ELITE) in gotos
    assert tournament_listing_url(TOURNAMENT_TT_CUP) in gotos
    assert combined in gotos
    assert any(TOURNAMENT_TT_CUP in u and TOURNAMENT_TT_ELITE in u for u in seen_urls)


def test_mixed_acca_uses_combined_when_slip_clears(
    tmp_settings: Settings,
) -> None:
    driver, gotos = _driver_with_nav_tracking(tmp_settings)
    elite = _elite_leg()
    cup = _cup_leg()
    counts = {"n": 0}
    readd_calls: list[int] = []

    def _count() -> int:
        return counts["n"]

    def _click(leg: CleanLeg, *, allow_cross_tournament_fallback: bool = True) -> None:
        # First (Elite) leg lands; Cup navigation wipes the slip.
        if getattr(leg.match, "tournament_id", "") == TOURNAMENT_TT_CUP:
            counts["n"] = 0
            return
        counts["n"] = 1

    def _readd(legs) -> None:
        legs_list = list(legs)
        readd_calls.append(len(legs_list))
        counts["n"] = len(legs_list)
        gotos.append(combined_listing_url(driver._configured_tournament_ids()))

    driver._betslip_selection_count = _count  # type: ignore[method-assign]
    driver._click_selection = _click  # type: ignore[method-assign]
    driver.clear_betslip = lambda **kw: None  # type: ignore[method-assign]
    driver.wait_for_betslip_loading = lambda **kw: None  # type: ignore[method-assign]
    driver.betslip_already_has_legs = lambda legs: False  # type: ignore[method-assign]
    driver._readd_legs_via_combined_listing = _readd  # type: ignore[method-assign]

    assert driver._prepare_betslip_for_legs([elite, cup]) is False
    assert readd_calls == [2]
    assert any(TOURNAMENT_TT_CUP in u and TOURNAMENT_TT_ELITE in u for u in gotos)


def test_row_not_found_allows_one_soft_retry(tmp_settings: Settings) -> None:
    detail = (
        "Could not click selection for Jamrich, Robert @ 1.7 "
        "(game_id=29274); page.url='…/sr:tournament:36377/'; "
        "row_found=False; match_rows_on_page=13"
    )
    assert is_row_not_found_failure(detail)
    assert classify_place_failure(detail) == REASON_PLACE_FAILED

    ticket = AccaTicket(
        legs=[_cup_leg()],
        total_odds=1.7,
        stake_share=1.0,
        label="single-2-Jamrich, Robert",
        bet_type="single",
    )
    sig = combo_signature(ticket)
    service = DashboardService(tmp_settings)
    assert service._ticket_still_before_kickoff_buffer(ticket) is True
    db = service.ledger

    # First soft fail: not day-blocked.
    assert db.note_combo_soft_fail(sig, reason=detail) == 1
    assert not db.is_failed_combo(sig)
    assert sig not in db.get_failed_combo_signatures()

    # Second soft fail → permanent day block (mirrors service branch).
    assert db.note_combo_soft_fail(sig, reason=detail) == 2
    db.remember_failed_combo(sig, reason=REASON_PLACE_FAILED)
    assert sig in db.get_failed_combo_signatures()
