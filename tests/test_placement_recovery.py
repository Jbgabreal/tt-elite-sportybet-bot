"""Lock release, rebuild exclusion, 3-fold fallback, conflict, infra backoff."""

from __future__ import annotations

from tt_elite_bot.config import Settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.placement import (
    REASON_INFRA_STUCK_SLIP,
    REASON_LEG_CONFLICT,
    classify_place_failure,
    combo_signature,
    filter_clean_legs,
    infra_fingerprint,
    is_infrastructure_failure,
    match_decline_text,
    rebuild_tickets,
)
from tt_elite_bot.strategy import AccaTicket, CleanLeg, _best_subset, product_odds
from tests.conftest import make_match


def _leg(a: str, b: str, sel: str, odds: float, *, mid: str, gid: str) -> CleanLeg:
    # Default kickoff stays inside the site-tz ±12h window (see conftest).
    return CleanLeg(
        match=make_match(a, b, sel, odds, mid=mid, game_id=gid),
        reason="ok",
        h2h_strong=True,
    )


def _ticket_from_legs(*legs: CleanLeg) -> AccaTicket:
    return AccaTicket(
        legs=list(legs),
        total_odds=product_odds([leg.odds for leg in legs]),
        stake_share=1.0,
        label="t",
    )


class TestDuplicateLockRelease:
    def test_release_duplicate_lock_clears_rows(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        g = Guardrails(tmp_settings, ledger)
        t = _ticket_from_legs(
            _leg("A", "B", "A", 1.60, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.90, mid="m2", gid="2"),
        )
        assert g.check_and_lock_ticket(t, ticket_id="tid-1").allowed
        assert g.check_and_lock_ticket(t, ticket_id="tid-2").allowed is False

        released = ledger.release_duplicate_lock("tid-1")
        assert released >= 1
        assert g.check_and_lock_ticket(t, ticket_id="tid-3").allowed

    def test_preflight_can_skip_acquire(
        self, tmp_settings: Settings, ledger: Ledger
    ) -> None:
        from tt_elite_bot.config import ExecutionMode

        settings = tmp_settings.model_copy(update={"mode": ExecutionMode.LIVE})
        g = Guardrails(settings, ledger)
        t = _ticket_from_legs(
            _leg("A", "B", "A", 1.60, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.90, mid="m2", gid="2"),
        )
        pre = g.preflight(
            balance_ngn=10_000,
            ticket=t,
            confirm_live=True,
            ticket_id="x",
            require_live=True,
            acquire_lock=False,
        )
        assert pre.allowed
        # Soft check did not acquire — lock should succeed.
        assert g.check_and_lock_ticket(t, ticket_id="y").allowed


class TestRebuildExclusionAndThreeFoldFallback:
    def test_rebuild_excludes_blocklisted_keys(
        self, tmp_settings: Settings
    ) -> None:
        legs = [
            _leg("Panczyk, A", "X", "Panczyk, A", 1.54, mid="m1", gid="101"),
            _leg("Pelka, B", "Y", "Pelka, B", 1.70, mid="m2", gid="102"),
            _leg("Mucha, C", "Z", "Mucha, C", 1.80, mid="m3", gid="103"),
            _leg("Dytko, D", "W", "Dytko, D", 1.90, mid="m4", gid="104"),
        ]
        exclude = {legs[0].match_key, legs[1].match_key}
        tickets, available, _ = rebuild_tickets(
            legs, tmp_settings, exclude_keys=exclude, bet_type="acca"
        )
        assert all(leg.match_key not in exclude for leg in available)
        assert tickets  # Mucha 1.80 × Dytko 1.90 = 3.42
        used = {leg.match_key for t in tickets for leg in t.legs}
        assert not (used & exclude)

    def test_three_fold_fallback_when_no_two_fold_reaches_min(
        self, tmp_settings: Settings
    ) -> None:
        # Pairwise products stay under 3.00; 3-fold clears.
        legs = [
            _leg("Panczyk, A", "X", "Panczyk, A", 1.54, mid="m1", gid="201"),
            _leg("Mucha, C", "Z", "Mucha, C", 1.47, mid="m2", gid="202"),
            _leg("Dytko, D", "W", "Dytko, D", 1.75, mid="m3", gid="203"),
        ]
        # 1.54*1.47≈2.26, 1.54*1.75≈2.70, 1.47*1.75≈2.57; 3-fold≈3.96
        subset = _best_subset(
            legs,
            min_odds=3.00,
            preferred_odds=4.00,
            prefer_two_folds=True,
            max_legs=3,
        )
        assert subset is not None
        assert len(subset) == 3
        assert product_odds([leg.odds for leg in subset]) >= 3.00

    def test_failed_combo_signature_not_rebuilt(
        self, tmp_settings: Settings
    ) -> None:
        legs = [
            _leg("A", "B", "A", 1.80, mid="m1", gid="301"),
            _leg("C", "D", "C", 1.90, mid="m2", gid="302"),
            _leg("E", "F", "E", 1.70, mid="m3", gid="303"),
            _leg("G", "H", "G", 1.85, mid="m4", gid="304"),
        ]
        first = rebuild_tickets(
            legs, tmp_settings, exclude_keys=set(), bet_type="acca"
        )[0][0]
        sig = combo_signature(first)
        tickets, _, _ = rebuild_tickets(
            legs,
            tmp_settings,
            exclude_keys=set(),
            failed_combo_sigs={sig},
            bet_type="acca",
        )
        assert all(combo_signature(t) != sig for t in tickets)


class TestConflictHandling:
    def test_decline_patterns_match(self) -> None:
        assert match_decline_text("Selection already in your open bets")
        assert match_decline_text("Market unavailable / suspended")
        assert not match_decline_text("Bet placed successfully")

    def test_classify_leg_conflict(self) -> None:
        assert (
            classify_place_failure("LEG_CONFLICT: already in open bets")
            == REASON_LEG_CONFLICT
        )

    def test_blocklist_round_trip(self, ledger: Ledger) -> None:
        ledger.add_leg_block(
            "id:999",
            reason="open bet",
            source="open_bet",
            expires_at="2099-01-01T12:00:00",
        )
        ledger.add_leg_block(
            "id:998",
            reason="conflict",
            source="leg_conflict",
        )
        keys = ledger.get_blocked_match_keys()
        assert "id:999" in keys
        assert "id:998" in keys
        rows = ledger.get_leg_blocks()
        assert len(rows) >= 2


class TestInfrastructureBackoff:
    def test_infra_classification(self) -> None:
        code = classify_place_failure(
            "Could not clear SportyBet betslip to 0 (remaining=1)"
        )
        assert code == REASON_INFRA_STUCK_SLIP
        assert is_infrastructure_failure(code)

    def test_two_identical_infra_failures_pause_once(
        self, ledger: Ledger
    ) -> None:
        fp = infra_fingerprint(
            REASON_INFRA_STUCK_SLIP,
            "Could not clear SportyBet betslip to 0 (remaining=1)",
        )
        count1, paused1 = ledger.note_infra_failure(fp)
        assert count1 == 1
        assert paused1 is False
        count2, paused2 = ledger.note_infra_failure(fp)
        assert count2 == 2
        assert paused2 is True
        assert ledger.is_auto_place_paused()
        # Second pause call must not re-alert (returns False).
        count3, paused3 = ledger.note_infra_failure(fp)
        assert count3 >= 2
        assert paused3 is False

    def test_different_infra_resets_streak(self, ledger: Ledger) -> None:
        fp1 = infra_fingerprint(REASON_INFRA_STUCK_SLIP, "remaining=1")
        fp2 = infra_fingerprint("INFRA_BUTTON", "Place/Confirm button not found")
        ledger.note_infra_failure(fp1)
        count, paused = ledger.note_infra_failure(fp2)
        assert count == 1
        assert paused is False
        assert not ledger.is_auto_place_paused()


class TestFilterCleanLegs:
    def test_filter_by_exclude_keys(self) -> None:
        legs = [
            _leg("A", "B", "A", 1.6, mid="m1", gid="1"),
            _leg("C", "D", "C", 1.7, mid="m2", gid="2"),
        ]
        out = filter_clean_legs(legs, exclude_keys={legs[0].match_key})
        assert len(out) == 1
        assert out[0].match_key == legs[1].match_key


class TestProcessQualifyReleasesLock:
    """Locks must clear on every non-placed outcome; keep only when placed."""

    def _live_service(self, tmp_path):
        from tt_elite_bot.config import ExecutionMode, load_settings
        from tt_elite_bot.web.service import DashboardService

        settings = load_settings(
            mode="live",
            sqlite_path=tmp_path / "q.db",
            artifacts_dir=tmp_path / "a",
            user_data_dir=tmp_path / "p",
            telegram_bot_token="",
            telegram_chat_id="",
        )
        service = DashboardService(settings)
        service.ledger.set_dashboard_setting("execution_mode", "live")
        service._confirm_live = True
        guards = Guardrails(
            settings.model_copy(update={"mode": ExecutionMode.LIVE}),
            service.ledger,
        )
        ticket = _ticket_from_legs(
            _leg("A", "B", "A", 1.80, mid="m1", gid="401"),
            _leg("C", "D", "C", 1.90, mid="m2", gid="402"),
        )
        return service, guards, ticket

    def test_aborted_place_releases_lock(self, tmp_path) -> None:
        from tt_elite_bot.sportybet_driver import PlaceResult

        service, guards, ticket = self._live_service(tmp_path)

        class _Drv:
            def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
                return None

            def generate_booking_code(self, legs, stake_ngn, **kwargs):
                raise AssertionError("Live path must not call Book Bet")

            def place_bet(self, legs, stake_ngn, **kwargs):
                return PlaceResult(
                    placed=False,
                    aborted=True,
                    reason="Place/Confirm button not found",
                    reason_code="INFRA_BUTTON",
                    place_clicked=False,
                )

            def clear_betslip(self, *, require_empty: bool = True) -> int:
                return 0

        out, meta = service._process_qualify_ticket(
            driver=_Drv(),
            guards=guards,
            ticket=ticket,
            balance_ngn=20_000,
            live_auto=True,
            booking_codes=[],
        )
        assert out.placed is False
        assert meta["place_clicked"] is False
        assert guards.check_and_lock_ticket(ticket, ticket_id="retry").allowed

    def test_preconfirm_drift_abort_releases_lock_even_if_place_clicked(
        self, tmp_path
    ) -> None:
        """Real bug: Place clicked → pre-confirm drift → locks stuck forever."""
        from tt_elite_bot.sportybet_driver import PlaceResult

        service, guards, ticket = self._live_service(tmp_path)

        class _Drv:
            def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
                return None

            def generate_booking_code(self, legs, stake_ngn, **kwargs):
                raise AssertionError("Live path must not call Book Bet")

            def place_bet(self, legs, stake_ngn, **kwargs):
                return PlaceResult(
                    placed=False,
                    aborted=True,
                    reason="odds-drift abort (pre-confirm)",
                    reason_code="ODDS_DRIFT",
                    place_clicked=True,
                    drift_reasons=["Unexpected legs on slip"],
                )

            def clear_betslip(self, *, require_empty: bool = True) -> int:
                return 0

        out, meta = service._process_qualify_ticket(
            driver=_Drv(),
            guards=guards,
            ticket=ticket,
            balance_ngn=20_000,
            live_auto=True,
            booking_codes=[],
        )
        assert out.placed is False
        assert meta["place_clicked"] is True
        # Same combo must be retryable (locks released despite place_clicked).
        assert guards.check_and_lock_ticket(ticket, ticket_id="retry").allowed

    def test_successful_place_keeps_lock(self, tmp_path) -> None:
        from tt_elite_bot.sportybet_driver import PlaceResult

        service, guards, ticket = self._live_service(tmp_path)

        class _Drv:
            def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
                return None

            def generate_booking_code(self, legs, stake_ngn, **kwargs):
                raise AssertionError("Live path must not call Book Bet")

            def place_bet(self, legs, stake_ngn, **kwargs):
                return PlaceResult(
                    placed=True,
                    aborted=False,
                    reason="submitted",
                    reason_code="OK",
                    place_clicked=True,
                    booking_code="LV99A1",
                )

            def clear_betslip(self, *, require_empty: bool = True) -> int:
                return 0

        out, _meta = service._process_qualify_ticket(
            driver=_Drv(),
            guards=guards,
            ticket=ticket,
            balance_ngn=20_000,
            live_auto=True,
            booking_codes=[],
        )
        assert out.placed is True
        denied = guards.check_and_lock_ticket(ticket, ticket_id="dup")
        assert denied.allowed is False
        assert any("Duplicate-bet lock" in r for r in denied.reasons)

    def test_exception_after_lock_releases_lock(self, tmp_path) -> None:
        service, guards, ticket = self._live_service(tmp_path)

        class _Drv:
            def ensure_on_tt_elite_page(self, *, force: bool = False) -> None:
                return None

            def generate_booking_code(self, legs, stake_ngn, **kwargs):
                raise AssertionError("Live path must not call Book Bet")

            def place_bet(self, legs, stake_ngn, **kwargs):
                raise RuntimeError("browser crashed mid-confirm")

            def clear_betslip(self, *, require_empty: bool = True) -> int:
                return 0

        out, _meta = service._process_qualify_ticket(
            driver=_Drv(),
            guards=guards,
            ticket=ticket,
            balance_ngn=20_000,
            live_auto=True,
            booking_codes=[],
        )
        assert out.placed is False
        assert guards.check_and_lock_ticket(ticket, ticket_id="retry").allowed
