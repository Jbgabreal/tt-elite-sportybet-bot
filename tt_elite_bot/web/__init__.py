"""Local FastAPI dashboard for TT Elite SportyBet bot."""

from tt_elite_bot.web.app import create_app
from tt_elite_bot.web.server import run_web

__all__ = ["create_app", "run_web"]
