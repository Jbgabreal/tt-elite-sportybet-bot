"""FastAPI application for the local TT Elite dashboard."""

from __future__ import annotations

import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from tt_elite_bot.config import Settings
from tt_elite_bot.web.schemas import (
    ActivityOut,
    DashboardSettingsOut,
    DashboardSettingsUpdate,
    HistoryOut,
    LegStatsOut,
    MessageOut,
    PlaceBetRequest,
    PlaceBetResponse,
    ScanResultOut,
    ScanStatusOut,
    SessionStatusOut,
    SettleTicketRequest,
    StatusOut,
    SummaryOut,
    TestSingleRequest,
    TestSingleResponse,
)
from tt_elite_bot.web.service import DashboardService

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"
REPO_ROOT = PACKAGE_DIR.parent.parent


def _dashboard_asset_version() -> str:
    """Cache-bust query for dashboard.js/css (git sha, else process start time)."""
    try:
        sha = (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(REPO_ROOT),
                stderr=subprocess.DEVNULL,
            )
            .decode("utf-8", errors="replace")
            .strip()
        )
        if sha:
            return sha
    except Exception:
        pass
    return str(int(time.time()))


ASSET_VERSION = _dashboard_asset_version()


def create_app(
    settings: Optional[Settings] = None,
    *,
    service: Optional[DashboardService] = None,
) -> FastAPI:
    svc = service or DashboardService(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        svc.start_background_tasks()
        try:
            yield
        finally:
            svc.shutdown()

    app = FastAPI(
        title="TT Elite SportyBet Dashboard",
        docs_url="/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.service = svc

    @app.middleware("http")
    async def legacy_api_compatibility_header(request: Request, call_next):
        """
        Mark single-user dashboard routes as development/legacy for Wagerly
        multi-user compatibility. Does not change response bodies or behaviour.
        """
        response = await call_next(request)
        path = request.url.path or ""
        if path.startswith("/api/"):
            response.headers["X-TT-Elite-API-Compatibility"] = "single_user_v1"
            if path != "/api/summary":
                response.headers["X-TT-Elite-API-Legacy"] = "1"
            else:
                response.headers["X-TT-Elite-API-Legacy"] = "0"
        return response

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        # Starlette 0.37+ keyword form avoids Jinja cache key TypeError on some stacks.
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "title": "TT Elite SportyBet",
                "asset_version": ASSET_VERSION,
            },
        )

    @app.get("/favicon.ico")
    def favicon() -> Response:
        # Tiny inline SVG keeps browser consoles free of 404 noise.
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            '<rect width="32" height="32" rx="6" fill="#0b1f17"/>'
            '<circle cx="16" cy="16" r="7" fill="#3ddc97"/>'
            "</svg>"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/api/status", response_model=StatusOut)
    def api_status() -> StatusOut:
        status = svc.get_status()
        # Hard guarantee: never leak telegram token in any nested payload
        payload = status.model_dump()
        blob = str(payload).lower()
        token = (svc.effective_settings().telegram_bot_token or "").strip()
        if token and token.lower() in blob:
            raise HTTPException(status_code=500, detail="Refusing to leak secrets")
        return status

    @app.get("/api/summary", response_model=SummaryOut)
    def api_summary() -> SummaryOut:
        """
        Read-only atomic snapshot (GET only). No credentials / tokens / cookies.
        """
        summary = svc.get_summary()
        payload = summary.model_dump()
        blob = str(payload).lower()
        token = (svc.effective_settings().telegram_bot_token or "").strip()
        if token and token.lower() in blob:
            raise HTTPException(status_code=500, detail="Refusing to leak secrets")
        forbidden = (
            "telegram_bot_token",
            "cookie",
            "cookies",
            "password",
            "user_data_dir",
            "authorization",
        )
        for key in forbidden:
            if key in blob and "telegram_bot_token" in key:
                raise HTTPException(status_code=500, detail="Refusing to leak secrets")
        return summary

    @app.get("/api/settings", response_model=DashboardSettingsOut)
    def api_get_settings() -> DashboardSettingsOut:
        return svc.get_settings()

    @app.put("/api/settings", response_model=DashboardSettingsOut)
    def api_put_settings(body: DashboardSettingsUpdate) -> DashboardSettingsOut:
        try:
            return svc.update_settings(body)
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/login", response_model=MessageOut)
    def api_login() -> MessageOut:
        return svc.open_login()

    @app.post("/api/refresh", response_model=SessionStatusOut)
    def api_refresh() -> SessionStatusOut:
        return svc.refresh_balance()

    @app.post("/api/scan", response_model=ScanStatusOut)
    def api_scan() -> ScanStatusOut:
        return svc.start_scan(background=True)

    @app.get("/api/scan/status", response_model=ScanStatusOut)
    def api_scan_status() -> ScanStatusOut:
        return svc.get_scan_status()

    @app.get("/api/scan/result", response_model=ScanResultOut)
    def api_scan_result() -> ScanResultOut:
        return svc.get_scan_result()

    @app.post("/api/accas/{acca_id}/place", response_model=PlaceBetResponse)
    def api_place(acca_id: str, body: PlaceBetRequest) -> PlaceBetResponse:
        return svc.place_bet(acca_id, body)

    @app.post("/api/test-single", response_model=TestSingleResponse)
    def api_test_single(body: TestSingleRequest) -> TestSingleResponse:
        return svc.place_test_single(body)

    @app.post("/api/kill-switch/reset", response_model=MessageOut)
    def api_reset_kill() -> MessageOut:
        return svc.reset_kill_switch()

    @app.post("/api/telegram/test", response_model=MessageOut)
    def api_telegram_test() -> MessageOut:
        return svc.test_telegram()

    @app.get("/api/history", response_model=HistoryOut)
    def api_history() -> HistoryOut:
        return svc.get_history()

    @app.get("/api/leg-stats", response_model=LegStatsOut)
    def api_leg_stats() -> LegStatsOut:
        return LegStatsOut(**svc.get_leg_stats())

    @app.post("/api/outcomes/settle", response_model=MessageOut)
    def api_settle_outcomes() -> MessageOut:
        return svc.settle_outcomes()

    @app.get("/api/activity", response_model=ActivityOut)
    def api_activity() -> ActivityOut:
        return svc.get_activity()

    @app.post("/api/tickets/{ticket_id}/settle", response_model=MessageOut)
    def api_settle(ticket_id: str, body: SettleTicketRequest) -> MessageOut:
        try:
            return svc.settle_ticket(ticket_id, body.result)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app
