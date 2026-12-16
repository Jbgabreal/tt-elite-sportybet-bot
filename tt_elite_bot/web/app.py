"""FastAPI application for the local TT Elite dashboard."""

from __future__ import annotations

import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from tt_elite_bot.auth import (
    AuthStore,
    CustomerContext,
    auth_store_path,
    require_customer,
)
from tt_elite_bot.config import Settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_runtime import customer_scope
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


def _refuse_secret_leak(payload: object, token: str) -> None:
    blob = str(payload).lower()
    tok = (token or "").strip()
    if tok and tok.lower() in blob:
        raise HTTPException(status_code=500, detail="Refusing to leak secrets")
    for needle in (
        "telegram_bot_token",
        "\"password\"",
        "authorization",
        "cookie",
    ):
        if needle in blob and needle == "telegram_bot_token":
            raise HTTPException(status_code=500, detail="Refusing to leak secrets")


def create_app(
    settings: Optional[Settings] = None,
    *,
    service: Optional[DashboardService] = None,
    auth_store: Optional[AuthStore] = None,
) -> FastAPI:
    svc = service or DashboardService(settings)
    store = auth_store or AuthStore(
        auth_store_path(svc.base_settings.sqlite_path)
    )
    # Ensure owner token exists (never logged).
    store.ensure_owner_token()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        with customer_scope(OWNER_CUSTOMER_ID):
            svc.start_background_tasks()
        try:
            yield
        finally:
            with customer_scope(OWNER_CUSTOMER_ID):
                svc.shutdown()

    app = FastAPI(
        title="TT Elite SportyBet Dashboard",
        docs_url="/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.service = svc
    app.state.auth_store = store

    @app.middleware("http")
    async def api_headers_and_customer_bind(request: Request, call_next):
        """
        Compatibility headers + bind authenticated customer for the request.
        Auth dependency also runs on routes; middleware handles static/HTML.
        """
        response = await call_next(request)
        path = request.url.path or ""
        if path.startswith("/api/"):
            response.headers["X-TT-Elite-API-Compatibility"] = "customer_v1"
            response.headers["X-TT-Elite-API-Legacy"] = (
                "0" if path == "/api/summary" else "1"
            )
            ctx = getattr(request.state, "customer", None)
            if ctx is not None:
                response.headers["X-TT-Elite-Customer"] = ctx.customer_id
        return response

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

    def _with_customer(ctx: CustomerContext):
        return customer_scope(ctx.customer_id)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        # Localhost page load injects owner bearer for dashboard.js writes.
        # Token is never written to logs; only embedded for 127.0.0.1 HTML.
        host = (request.client.host if request.client else "") or ""
        inject = ""
        if host in {"127.0.0.1", "::1", "localhost", "testclient"}:
            inject = store.token_for(OWNER_CUSTOMER_ID) or store.ensure_owner_token()
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "title": "TT Elite SportyBet",
                "asset_version": ASSET_VERSION,
                "owner_api_token": inject,
                "owner_customer_id": OWNER_CUSTOMER_ID,
            },
        )

    @app.get("/favicon.ico")
    def favicon() -> Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            '<rect width="32" height="32" rx="6" fill="#0b1f17"/>'
            '<circle cx="16" cy="16" r="7" fill="#3ddc97"/>'
            "</svg>"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/api/status", response_model=StatusOut)
    def api_status(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> StatusOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            status = svc.get_status()
        payload = status.model_dump()
        _refuse_secret_leak(
            payload, svc.effective_settings().telegram_bot_token or ""
        )
        return status

    @app.get("/api/summary", response_model=SummaryOut)
    def api_summary(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> SummaryOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            summary = svc.get_summary()
        payload = summary.model_dump()
        _refuse_secret_leak(
            payload, svc.effective_settings().telegram_bot_token or ""
        )
        return summary

    @app.get("/api/settings", response_model=DashboardSettingsOut)
    def api_get_settings(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> DashboardSettingsOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.get_settings()

    @app.put("/api/settings", response_model=DashboardSettingsOut)
    def api_put_settings(
        body: DashboardSettingsUpdate,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> DashboardSettingsOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            try:
                return svc.update_settings(body)
            except PermissionError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/login", response_model=MessageOut)
    def api_login(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> MessageOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.open_login()

    @app.post("/api/refresh", response_model=SessionStatusOut)
    def api_refresh(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> SessionStatusOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.refresh_balance()

    @app.post("/api/scan", response_model=ScanStatusOut)
    def api_scan(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> ScanStatusOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.start_scan(background=True)

    @app.get("/api/scan/status", response_model=ScanStatusOut)
    def api_scan_status(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> ScanStatusOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.get_scan_status()

    @app.get("/api/scan/result", response_model=ScanResultOut)
    def api_scan_result(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> ScanResultOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.get_scan_result()

    @app.post("/api/accas/{acca_id}/place", response_model=PlaceBetResponse)
    def api_place(
        acca_id: str,
        body: PlaceBetRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> PlaceBetResponse:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.place_bet(acca_id, body)

    @app.post("/api/test-single", response_model=TestSingleResponse)
    def api_test_single(
        body: TestSingleRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> TestSingleResponse:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.place_test_single(body)

    @app.post("/api/kill-switch/reset", response_model=MessageOut)
    def api_reset_kill(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> MessageOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.reset_kill_switch()

    @app.post("/api/telegram/test", response_model=MessageOut)
    def api_telegram_test(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> MessageOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.test_telegram()

    @app.get("/api/history", response_model=HistoryOut)
    def api_history(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> HistoryOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.get_history()

    @app.get("/api/leg-stats", response_model=LegStatsOut)
    def api_leg_stats(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> LegStatsOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return LegStatsOut(**svc.get_leg_stats())

    @app.post("/api/outcomes/settle", response_model=MessageOut)
    def api_settle_outcomes(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> MessageOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.settle_outcomes()

    @app.get("/api/activity", response_model=ActivityOut)
    def api_activity(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> ActivityOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.get_activity()

    @app.post("/api/tickets/{ticket_id}/settle", response_model=MessageOut)
    def api_settle(
        ticket_id: str,
        body: SettleTicketRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> MessageOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            try:
                return svc.settle_ticket(ticket_id, body.result)
            except (ValueError, KeyError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app
