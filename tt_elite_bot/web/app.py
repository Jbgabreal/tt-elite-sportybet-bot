"""FastAPI application for the local TT Elite dashboard."""

from __future__ import annotations

import logging
import os
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from tt_elite_bot.auth import (
    AuthStore,
    AuthStoreError,
    CustomerContext,
    auth_store_path,
    build_wagerly_verifier,
    require_admin,
    require_customer,
)
from tt_elite_bot.config import Settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.customer_lifecycle import (
    STATE_PAUSED,
    connection_status_public,
    sanitize_pause_reason,
)
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.remote_access import (
    RemoteRateLimiter,
    is_remote_request,
    parse_remote_allowlist,
    rate_limit_client_key,
    remote_path_allowed,
)
from tt_elite_bot.secrets_redact import redact_secrets, refuse_secret_leak
from tt_elite_bot.web.schemas import (
    ActivateCustomerRequest,
    ActivityOut,
    CustomerPauseRequest,
    CustomerReviewsRequest,
    DashboardSettingsOut,
    DashboardSettingsUpdate,
    HistoryOut,
    LegStatsOut,
    LifecycleOut,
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

logger = logging.getLogger(__name__)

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


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _known_secrets(svc: DashboardService, store: AuthStore) -> list[str]:
    secrets: list[str] = []
    tok = (svc.base_settings.telegram_bot_token or "").strip()
    if tok:
        secrets.append(tok)
    owner = store.token_for(OWNER_CUSTOMER_ID)
    if owner:
        secrets.append(owner)
    # Never include profile path as a "known secret" substring check against
    # benign status text that happens to mention the folder name; the redactor
    # still strips profile-path *keys*.
    return secrets


def _guard_payload(payload: object, svc: DashboardService, store: AuthStore) -> None:
    try:
        refuse_secret_leak(payload, known_secrets=_known_secrets(svc, store))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def create_app(
    settings: Optional[Settings] = None,
    *,
    service: Optional[DashboardService] = None,
    auth_store: Optional[AuthStore] = None,
) -> FastAPI:
    svc = service or DashboardService(settings)
    try:
        store = auth_store or AuthStore(
            auth_store_path(svc.base_settings.sqlite_path)
        )
        # Ensure owner token exists (never logged).
        store.ensure_owner_token()
    except AuthStoreError:
        logger.exception("Auth store failed to load — refusing to start dashboard")
        raise

    # Env overrides Settings; default ON so the owner install is unchanged.
    allow_localhost_fallback = _env_bool(
        "ALLOW_LOCALHOST_OWNER_FALLBACK",
        bool(getattr(svc.base_settings, "allow_localhost_owner_fallback", True)),
    )
    jwt_verifier = build_wagerly_verifier(svc.base_settings.sqlite_path)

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
    app.state.jwt_verifier = jwt_verifier
    app.state.allow_localhost_owner_fallback = allow_localhost_fallback
    app.state.remote_allowlist = parse_remote_allowlist()
    app.state.remote_rate_limiter = RemoteRateLimiter()

    @app.middleware("http")
    async def remote_tunnel_gates(request: Request, call_next):
        """
        Fail-closed remote classification: path allowlist + optional rate limit.

        Local traffic is unchanged. Remote non-allowlisted paths → 404.
        """
        if is_remote_request(request):
            path = request.url.path or ""
            method = (request.method or "GET").upper()
            allowlist = getattr(request.app.state, "remote_allowlist", None)
            # Dashboard HTML/static are not on the Wagerly allowlist; remote
            # GET / must not embed the owner token (handled in the route).
            # Non-API remote paths: refuse with 403 (no token page) rather than
            # 404, so operators know the tunnel reached the engine.
            if path.startswith("/api/"):
                if not remote_path_allowed(method, path, allowlist):
                    return Response(status_code=404, content="Not Found")
                limiter: RemoteRateLimiter = getattr(
                    request.app.state, "remote_rate_limiter", None
                ) or RemoteRateLimiter()
                if not limiter.allow(rate_limit_client_key(request)):
                    return Response(
                        status_code=429,
                        content="Too Many Requests",
                        headers={"Retry-After": "60"},
                    )
            elif path in {"/", "/favicon.ico"} or path.startswith("/static"):
                # HTML/static: allowed through without owner-token inject.
                pass
            elif path.startswith("/docs") or path.startswith("/openapi"):
                return Response(status_code=404, content="Not Found")
            else:
                return Response(status_code=404, content="Not Found")
        return await call_next(request)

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

    def _audit_admin(
        ctx: CustomerContext,
        event_type: str,
        message: str,
        *,
        subject_key: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        # Admin actions are audited against the admin actor's customer_id
        # (or owner ledger when acting as admin JWT with admin customer_id).
        with customer_scope(ctx.customer_id):
            safe_payload = redact_secrets(dict(payload or {}))
            svc.ledger.record_audit_event(
                event_type,
                message,
                customer_id=ctx.customer_id,
                subject_key=subject_key,
                payload=safe_payload if isinstance(safe_payload, dict) else {},
            )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        # Localhost page load injects owner bearer for dashboard.js writes.
        # Token is never written to logs; never embedded for remote/tunnelled HTML.
        inject = ""
        if not is_remote_request(request):
            host = (request.client.host if request.client else "") or ""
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
        _guard_payload(payload, svc, store)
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
        _guard_payload(payload, svc, store)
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

    @app.post("/api/admin/scan-all")
    def api_admin_scan_all(
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        """Queue an isolated scan for every connected customer."""
        request.state.customer = ctx
        return svc.start_scan_all_customers()

    @app.post("/api/scan-all")
    def api_scan_all_local(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> dict[str, Any]:
        """Local owner-dashboard alias for the admin fan-out action."""
        if ctx.customer_id != OWNER_CUSTOMER_ID:
            raise HTTPException(status_code=403, detail="owner access required")
        request.state.customer = ctx
        return svc.start_scan_all_customers()

    @app.get("/api/scan-all/status")
    def api_scan_all_status(request: Request, ctx: CustomerContext = Depends(require_customer)) -> dict[str, Any]:
        if ctx.customer_id != OWNER_CUSTOMER_ID:
            raise HTTPException(status_code=403, detail="owner access required")
        request.state.customer = ctx
        return svc.scan_all_status()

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

    @app.post("/api/delta-recovery/reset", response_model=MessageOut)
    def api_reset_delta_recovery(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> MessageOut:
        request.state.customer = ctx
        with _with_customer(ctx):
            return svc.reset_delta_recovery()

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
            result = svc.settle_outcomes()
        # Auditor settle: record actor + jti only (never the raw token).
        if ctx.is_auditor:
            with customer_scope(ctx.customer_id):
                safe_payload = redact_secrets(
                    {
                        "actor": "auditor",
                        "role": ctx.role,
                        "jti": ctx.jti,
                        "customer_id": ctx.customer_id,
                        "outcome": "ok" if result.ok else "error",
                        "message": result.message,
                    }
                )
                svc.ledger.record_audit_event(
                    "auditor.outcomes_settle",
                    "Auditor settlement pass",
                    customer_id=ctx.customer_id,
                    subject_key=ctx.customer_id,
                    payload=safe_payload if isinstance(safe_payload, dict) else {},
                )
        return result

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

    @app.get("/api/lifecycle", response_model=LifecycleOut)
    def api_lifecycle(
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> LifecycleOut:
        """Authenticated customer reads own lifecycle / sync state only."""
        request.state.customer = ctx
        with _with_customer(ctx):
            payload = svc.lifecycle_snapshot(ctx.customer_id)
        _guard_payload(payload, svc, store)
        return LifecycleOut(**payload)

    @app.post("/api/lifecycle/pause", response_model=LifecycleOut)
    def api_lifecycle_pause(
        body: CustomerPauseRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> LifecycleOut:
        """
        Authenticated customer pauses **own** automation only.

        ``customer_id`` comes from the token (JWT / owner bearer) — never from
        body, query, or headers. Auditor → 403. No customer resume; admin
        ``/activate`` only. Same lifecycle transition as admin pause (#51).
        """
        request.state.customer = ctx
        if not bool(body.confirm):
            raise HTTPException(
                status_code=400,
                detail="confirm=true required to pause",
            )
        cid = ctx.customer_id
        safe_reason = sanitize_pause_reason(body.reason)
        with _with_customer(ctx):
            _row, changed = svc._lifecycle.pause_customer(
                cid,
                reason=safe_reason,
                idempotent=True,
            )
            snapshot = svc.lifecycle_snapshot(cid)
            audit_payload = redact_secrets(
                {
                    "actor": "customer",
                    "customer_id": cid,
                    "jti": ctx.jti,
                    "role": ctx.role,
                    "confirm": True,
                    "reason": safe_reason,
                    "changed": bool(changed),
                    "lifecycle_state": snapshot.get("lifecycle_state"),
                    "outcome": "paused" if changed else "unchanged",
                }
            )
            audit_id = svc.ledger.record_audit_event(
                "customer.pause",
                (
                    f"Customer paused automation for {cid}"
                    if changed
                    else f"Customer pause no-op for {cid}"
                ),
                customer_id=cid,
                subject_key=cid,
                payload=audit_payload if isinstance(audit_payload, dict) else {},
            )
        snapshot["audit_reference"] = int(audit_id)
        _guard_payload(snapshot, svc, store)
        return LifecycleOut(**snapshot)

    # ------------------------------------------------------------------ admin

    @app.get("/api/admin/customers")
    def admin_list_customers(
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        request.state.customer = ctx
        rows = [
            connection_status_public(r) for r in svc._lifecycle.list_customers()
        ]
        payload = {"customers": rows}
        _guard_payload(payload, svc, store)
        _audit_admin(
            ctx,
            "admin.list_customers",
            "Listed customer connection status",
            payload={"count": len(rows)},
        )
        return payload

    @app.get("/api/admin/customers/{customer_id}")
    def admin_get_customer(
        customer_id: str,
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        request.state.customer = ctx
        row = svc._lifecycle.get(customer_id)
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"customer '{customer_id}' not found"
            )
        payload = connection_status_public(row)
        _guard_payload(payload, svc, store)
        _audit_admin(
            ctx,
            "admin.get_customer",
            f"Viewed connection status for {customer_id}",
            subject_key=customer_id,
        )
        return payload

    @app.post("/api/admin/customers/{customer_id}/pause")
    def admin_pause_customer(
        customer_id: str,
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        request.state.customer = ctx
        # Same lifecycle transition as customer self-pause (state=paused,
        # admin_activated cleared). Admin is not idempotent on disabled/
        # disconnected — those still move to paused. Auto-scan off is
        # admin-only; customer self-pause may leave scanning on (no place).
        row, _changed = svc._lifecycle.pause_customer(
            customer_id,
            reason="paused by admin",
            idempotent=False,
        )
        with customer_scope(customer_id):
            try:
                svc.update_settings(
                    DashboardSettingsUpdate(auto_scan_enabled=False)
                )
            except Exception:
                logger.exception("Failed to disable auto-scan while pausing %s", customer_id)
        payload = connection_status_public(row)
        _guard_payload(payload, svc, store)
        _audit_admin(
            ctx,
            "admin.pause_customer",
            f"Paused automation for {customer_id}",
            subject_key=customer_id,
            payload={
                "customer_id": customer_id,
                "state": STATE_PAUSED,
                "is_owner": customer_id == OWNER_CUSTOMER_ID,
            },
        )
        return payload

    @app.get("/api/admin/customers/{customer_id}/lifecycle")
    def admin_customer_lifecycle(
        customer_id: str,
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        """Admin read of any customer's lifecycle snapshot."""
        request.state.customer = ctx
        if svc._lifecycle.get(customer_id) is None:
            raise HTTPException(
                status_code=404, detail=f"customer '{customer_id}' not found"
            )
        payload = svc.lifecycle_snapshot(customer_id)
        _guard_payload(payload, svc, store)
        _audit_admin(
            ctx,
            "admin.get_lifecycle",
            f"Viewed lifecycle for {customer_id}",
            subject_key=customer_id,
        )
        return payload

    @app.post("/api/admin/customers/{customer_id}/reviews")
    def admin_customer_reviews(
        customer_id: str,
        body: CustomerReviewsRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        """
        Admin-only review flag updates (connection / stake / Guard).

        Never sets ``admin_activated`` — that requires ``/activate``.
        Never changes lifecycle state (paused stays paused).
        Never starts a scan or places a bet. Unknown customer → 404.
        """
        request.state.customer = ctx
        if (
            body.connection_ready is None
            and body.stake_reviewed is None
            and body.guard_reviewed is None
        ):
            raise HTTPException(
                status_code=400,
                detail="at least one review flag must be provided",
            )
        before = svc._lifecycle.get(customer_id)
        if before is None:
            raise HTTPException(
                status_code=404, detail=f"customer '{customer_id}' not found"
            )
        row = svc._lifecycle.set_flags(
            customer_id,
            connection_ready=body.connection_ready,
            stake_reviewed=body.stake_reviewed,
            guard_reviewed=body.guard_reviewed,
        )
        payload = connection_status_public(row)
        _guard_payload(payload, svc, store)
        _audit_admin(
            ctx,
            "admin.set_reviews",
            f"Updated review flags for {customer_id}",
            subject_key=customer_id,
            payload={
                "customer_id": customer_id,
                "before": {
                    "connection_ready": bool(before.get("connection_ready")),
                    "stake_reviewed": bool(before.get("stake_reviewed")),
                    "guard_reviewed": bool(before.get("guard_reviewed")),
                    "state": before.get("state"),
                },
                "requested": body.model_dump(exclude_none=True),
                "after": {
                    "connection_ready": bool(row.get("connection_ready")),
                    "stake_reviewed": bool(row.get("stake_reviewed")),
                    "guard_reviewed": bool(row.get("guard_reviewed")),
                    "state": row.get("state"),
                },
                "outcome": "accepted",
            },
        )
        return payload

    @app.post("/api/admin/customers/{customer_id}/activate")
    def admin_activate_customer(
        customer_id: str,
        body: ActivateCustomerRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
    ) -> dict[str, Any]:
        """
        Admin activation — requires connection + stake + Guard reviews and
        ``confirm=true``. Never starts a scan or places a bet.
        """
        request.state.customer = ctx
        ok, code, detail = svc._lifecycle.activate_customer(
            customer_id, confirm=bool(body.confirm)
        )
        audit_payload = {
            "customer_id": customer_id,
            "actor": ctx.customer_id,
            "confirm": bool(body.confirm),
            "prerequisites": {
                "connection_ready": detail.get("connection_ready"),
                "stake_reviewed": detail.get("stake_reviewed"),
                "guard_reviewed": detail.get("guard_reviewed"),
                "lifecycle_state": detail.get("lifecycle_state")
                or detail.get("state"),
            },
            "outcome": "activated" if ok else "rejected",
            "rejection_code": code or None,
        }
        if ok:
            payload = connection_status_public(detail)
            _guard_payload(payload, svc, store)
            _audit_admin(
                ctx,
                "admin.activate_customer",
                f"Activated customer {customer_id}",
                subject_key=customer_id,
                payload=audit_payload,
            )
            return payload

        _audit_admin(
            ctx,
            "admin.activate_customer",
            f"Activation rejected for {customer_id}: {code}",
            subject_key=customer_id,
            payload=audit_payload,
        )
        raise HTTPException(
            status_code=400,
            detail={
                "rejection_code": code,
                "message": f"activation rejected: {code}",
                "prerequisites": audit_payload["prerequisites"],
            },
        )

    @app.get("/api/admin/audit")
    def admin_audit(
        request: Request,
        ctx: CustomerContext = Depends(require_admin),
        limit: int = 50,
        customer_id: Optional[str] = None,
    ) -> dict[str, Any]:
        request.state.customer = ctx
        # Use admin actor ledger scope, but allow filtering by subject customer.
        with customer_scope(ctx.customer_id):
            if customer_id:
                events = svc.ledger.list_audit_events(
                    customer_id=customer_id, limit=min(200, max(1, int(limit)))
                )
            else:
                # Cross-customer admin view: query via owner DB connection
                # by listing each known customer plus admin actor.
                events = []
                seen_ids: set[str] = set()
                for row in svc._lifecycle.list_customers():
                    cid = str(row.get("customer_id") or "")
                    if not cid or cid in seen_ids:
                        continue
                    seen_ids.add(cid)
                    events.extend(
                        svc.ledger.list_audit_events(
                            customer_id=cid, limit=min(50, max(1, int(limit)))
                        )
                    )
                # Include admin actor's own events (may not be in customers yet).
                if ctx.customer_id not in seen_ids:
                    events.extend(
                        svc.ledger.list_audit_events(
                            customer_id=ctx.customer_id,
                            limit=min(50, max(1, int(limit))),
                        )
                    )
                events.sort(key=lambda e: int(e.get("id") or 0), reverse=True)
                events = events[: min(200, max(1, int(limit)))]
        # Redact any accidental secret keys in payloads.
        safe_events = []
        for ev in events:
            safe = dict(ev)
            if isinstance(safe.get("payload"), dict):
                safe["payload"] = redact_secrets(safe["payload"])
            safe_events.append(safe)
        payload = {"events": safe_events}
        _guard_payload(payload, svc, store)
        _audit_admin(
            ctx,
            "admin.list_audit",
            "Listed audit events",
            payload={"limit": limit, "filter_customer_id": customer_id},
        )
        return payload

    # D10: Wagerly live SportyBet connection (non-owner customers only).
    from tt_elite_bot.web.connection import register_connection_routes

    register_connection_routes(app, svc)

    return app
