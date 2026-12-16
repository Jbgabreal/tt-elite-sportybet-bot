"""CLI entrypoint for tt-elite-sportybet-bot."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from tt_elite_bot.config import ExecutionMode, load_settings
from tt_elite_bot.guardrails import Guardrails
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.runner import Runner
from tt_elite_bot.sportybet_driver import SportyBetDriver


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tt-elite-bot",
        description=(
            "TT Elite SportyBet bot — booking-code dry-run by default; "
            "live placement requires MODE=live and --confirm-live."
        ),
    )
    p.add_argument(
        "--login",
        action="store_true",
        help="Open headed Chromium for one-time manual SportyBet sign-in",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Run a single scrape/strategy/book window",
    )
    p.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously",
    )
    p.add_argument(
        "--interval-minutes",
        type=int,
        default=None,
        help="Loop interval minutes (default from .env / 30)",
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help="Show Chromium window",
    )
    p.add_argument(
        "--confirm-live",
        action="store_true",
        help="Required together with MODE=live to place real-money bets",
    )
    p.add_argument(
        "--inspect-selectors",
        action="store_true",
        help="Probe SportyBet selectors and write a screenshot",
    )
    p.add_argument(
        "--reset-kill-switch",
        action="store_true",
        help="Clear 5R kill switch and consecutive-loss streak",
    )
    p.add_argument(
        "--settle-ticket",
        nargs=2,
        metavar=("TICKET_ID", "RESULT"),
        help="Mark a ticket settled: win|loss|void (updates 5R streak)",
    )
    p.add_argument(
        "--backfill-ticket-ids",
        action="store_true",
        help=(
            "Read-only: fill sportybet_ticket_id for open placeholder tickets "
            "from Bet History / Open Bets (never invents a booking code)"
        ),
    )
    p.add_argument(
        "--record-scoreline",
        nargs=6,
        metavar=("MATCH_ID", "PLAYER_A", "PLAYER_B", "WINNER", "SCORE_A", "SCORE_B"),
        help="Record a settled leg scoreline for session learning",
    )
    p.add_argument(
        "--web",
        action="store_true",
        help="Start local FastAPI dashboard (default http://127.0.0.1:8000)",
    )
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Dashboard bind host (default 127.0.0.1 — local only)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Dashboard bind port (default 8000)",
    )
    p.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not auto-open a browser when starting --web",
    )
    p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Debug logging",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    settings = load_settings()
    if args.headed:
        settings.headed = True

    # Mutual exclusivity soft-check
    actions = [
        args.login,
        args.once,
        args.loop,
        args.inspect_selectors,
        args.reset_kill_switch,
        bool(args.settle_ticket),
        bool(args.record_scoreline),
        args.web,
        args.backfill_ticket_ids,
    ]
    if sum(1 for a in actions if a) == 0:
        build_parser().print_help()
        return 2

    if args.web:
        from tt_elite_bot.web.server import run_web

        return run_web(
            host=args.host or "127.0.0.1",
            port=int(args.port or 8000),
            open_browser=not args.no_browser,
            settings=settings,
        )

    ledger = Ledger(settings.sqlite_path)
    guards = Guardrails(settings, ledger)

    if args.reset_kill_switch:
        guards.reset_kill_switch()
        print("Kill switch reset. Consecutive losses cleared.")
        return 0

    if args.backfill_ticket_ids:
        from tt_elite_bot.booking_code_capture import needs_ticket_id_backfill
        from tt_elite_bot.bet_history import ticket_display_label

        open_locals = [
            t
            for t in ledger.list_tickets(limit=200)
            if needs_ticket_id_backfill(t)
        ]
        if not open_locals:
            print("No open tickets need sportybet_ticket_id backfill.")
            return 0
        with SportyBetDriver(settings, headed=settings.headed) as driver:
            filled = driver.backfill_sportybet_ticket_ids(
                open_locals,
                navigate=True,
                return_to_tournament=True,
                activity_log=ledger.log_activity,
            )
        n = 0
        for local_id, sb_id in (filled or {}).items():
            if ledger.set_sportybet_ticket_id(local_id, sb_id):
                n += 1
                print(
                    f"Backfilled {ticket_display_label({'ticket_id': local_id})} "
                    f"→ sportybet_ticket_id={sb_id}"
                )
        print(f"Backfilled {n} ticket id(s); booking codes left missing.")
        return 0

    if args.settle_ticket:
        ticket_id, result = args.settle_ticket
        result = result.lower().strip()
        if result not in {"win", "loss", "void"}:
            print("RESULT must be win|loss|void", file=sys.stderr)
            return 2
        streak, tripped = guards.on_ticket_settled(ticket_id, result)
        print(f"Settled {ticket_id} as {result}. streak={streak} kill_switch={tripped}")
        if tripped:
            from tt_elite_bot.notifier import TelegramNotifier

            TelegramNotifier(settings).alert_kill_switch(
                streak, ledger.get_meta("kill_switch_reason") or ""
            )
        return 0

    if args.record_scoreline:
        match_id, pa, pb, winner, sa, sb = args.record_scoreline
        ledger.record_leg_scoreline(
            match_id=match_id,
            player_a=pa,
            player_b=pb,
            winner=winner,
            score_a=int(sa),
            score_b=int(sb),
        )
        print(f"Recorded scoreline {pa} vs {pb}: {sa}-{sb} (winner={winner})")
        return 0

    if args.login:
        settings.headed = True
        with SportyBetDriver(settings, headed=True) as driver:
            driver.login_interactive()
        print("Login session saved to", settings.user_data_dir)
        return 0

    if args.inspect_selectors:
        with SportyBetDriver(settings, headed=settings.headed) as driver:
            report = driver.inspect_selectors()
        print(json.dumps(report, indent=2))
        return 0

    if settings.mode == ExecutionMode.LIVE and not args.confirm_live:
        logging.getLogger(__name__).warning(
            "MODE=live but --confirm-live not set; forcing booking-code dry-run"
        )

    runner = Runner(
        settings,
        confirm_live=args.confirm_live,
        headed=settings.headed,
    )
    try:
        if args.once:
            report = runner.run_once()
            print(json.dumps(
                {
                    "status": report.status,
                    "messages": report.messages,
                    "booking_codes": report.booking_codes,
                    "strategy_status": report.strategy.status if report.strategy else None,
                    "reason": report.strategy.reason if report.strategy else None,
                },
                indent=2,
            ))
            return 0 if report.status in {"PASS", "QUALIFY", "OK"} else 1
        if args.loop:
            runner.run_loop(args.interval_minutes)
            return 0
    finally:
        runner.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
