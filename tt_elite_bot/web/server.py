"""Uvicorn launcher for the local dashboard (127.0.0.1 by default)."""

from __future__ import annotations

import logging
import threading
import time
import webbrowser
from typing import Optional

import uvicorn

from tt_elite_bot.config import Settings, load_settings
from tt_elite_bot.web.app import create_app

logger = logging.getLogger(__name__)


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
    settings = settings or load_settings()
    app = create_app(settings)

    url = f"http://{host}:{port}"
    logger.info("Starting TT Elite dashboard at %s", url)

    if open_browser:

        def _open() -> None:
            # Give uvicorn a moment to bind before opening.
            time.sleep(0.8)
            try:
                webbrowser.open(url)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Could not open browser: %s", exc)

        threading.Thread(target=_open, name="open-browser", daemon=True).start()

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
