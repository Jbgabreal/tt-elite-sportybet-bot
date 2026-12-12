"""Uvicorn launcher for the local dashboard (127.0.0.1 by default)."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from typing import Optional

import uvicorn

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.web.app import create_app

logger = logging.getLogger(__name__)


def ensure_windows_event_loop_policy() -> None:
    """
    On Windows, Playwright's sync API needs a ProactorEventLoop so
    ``asyncio.create_subprocess_exec`` works. Older uvicorn / --reload paths
    can install a SelectorEventLoop policy and surface an empty
    ``NotImplementedError`` when Chromium starts.
    """
    if sys.platform != "win32":
        return
    try:
        policy_cls = asyncio.WindowsProactorEventLoopPolicy  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - non-Windows stubs
        return
    current = asyncio.get_event_loop_policy()
    if isinstance(current, policy_cls):
        return
    asyncio.set_event_loop_policy(policy_cls())
    logger.info("Installed WindowsProactorEventLoopPolicy for Playwright")


def run_web(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    open_browser: bool = True,
    settings: Optional[Settings] = None,
) -> int:
    """
    Start the FastAPI dashboard bound to host:port.

    Defaults to 127.0.0.1 for local-only access. Optionally opens the system
    browser once the server is listening.
    """
    ensure_windows_event_loop_policy()
    settings = settings or load_settings()
    app = create_app(settings)

    url = f"http://{host}:{port}"
    logger.info("Starting TT Elite dashboard at %s", url)

    if open_browser:

        def _open() -> None:
            # Give uvicorn a moment to bind before opening.
            time.sleep(0.8)
            try:
                webbrowser_open(url)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Could not open browser: %s", exc)

        threading.Thread(target=_open, name="open-browser", daemon=True).start()

    # Pass the app object (not an import string) so uvicorn stays single-process
    # with no --reload. That keeps Windows on ProactorEventLoop and avoids
    # fighting over the shared .browser_profile lock.
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        access_log=True,
    )
    server = uvicorn.Server(config)
    server.run()
    return 0


def webbrowser_open(url: str) -> None:
    import webbrowser

    webbrowser.open(url)
