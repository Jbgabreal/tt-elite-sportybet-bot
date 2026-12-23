"""
Wagerly live SportyBet connection API (D10) for **non-owner** customers.

Routes (customer JWT only; owner, admin and auditor tokens are refused):

| Method | Path | Purpose |
|---|---|---|
| GET  | /api/connection            | status snapshot (no browser work) |
| POST | /api/connection/login      | phone + password -> signed_in / otp_required / ... |
| POST | /api/connection/otp        | relay the SMS verification code |
| POST | /api/connection/refresh    | re-read balance in the customer's own profile |
| POST | /api/connection/automation | per-customer auto-scan / live / stake settings |
| POST | /api/connection/disconnect | cancel login, stop automation, mark disconnected |
| GET  | /api/connection/notifications | this customer's recent notifications from activity_log |

Passwords and codes never leave the request handler except as arguments to
the per-customer login worker; responses and audit rows never contain them.
"""

from __future__ import annotations

import shutil
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from tt_elite_bot.auth import CustomerContext, require_customer
from tt_elite_bot.credential_login import (
    STATE_SIGNED_IN,
    CredentialLoginRefused,
    CustomerLoginManager,
    LoginOutcome,
    customer_login_headed,
)
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.strategy_profiles import VALID_STRATEGY_PROFILES
from tt_elite_bot.web.customer_notifications import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    list_customer_notifications,
)
from tt_elite_bot.customer_lifecycle import (
    STATE_DISABLED,
    STATE_DISCONNECTED,
    STATE_PENDING,
)
from tt_elite_bot.customer_runtime import customer_scope
from tt_elite_bot.secrets_redact import redact_secrets
from tt_elite_bot.delta_recovery import DeltaRecoveryStore
from tt_elite_bot.web.schemas import (
    LIVE_CONFIRM_PHRASE,
    DashboardSettingsUpdate,
    SessionStatusOut,
)

LOGIN_ATTEMPTS_PER_WINDOW = 5
LOGIN_WINDOW_SECONDS = 15 * 60
MIN_STAKE_PCT = 0.005
MAX_STAKE_PCT = 0.10
MIN_INTERVAL_MINUTES = 10
MIN_CUSTOMER_STAKE_NGN = 10.0
VALID_STAKE_MODES = {"percentage", "fixed"}
VALID_ROUNDING_RULES = {
    "none",
    "round_nearest_50",
    "round_down_50",
    "round_up_50",
    "round_down_100",
}


class ConnectionLoginRequest(BaseModel):
    phone: str = Field(min_length=7, max_length=20)
    password: str = Field(min_length=1, max_length=128)

    def __repr__(self) -> str:  # never echo the password
        return "ConnectionLoginRequest(phone=***, password=***)"

    __str__ = __repr__


class ConnectionOtpRequest(BaseModel):
    code: str = Field(min_length=4, max_length=12)

    def __repr__(self) -> str:
        return "ConnectionOtpRequest(code=***)"

    __str__ = __repr__


class ConnectionAutomationRequest(BaseModel):
    auto_scan_enabled: bool
    stake_pct: float = Field(ge=MIN_STAKE_PCT, le=MAX_STAKE_PCT)
    interval_minutes: int = Field(default=20, ge=MIN_INTERVAL_MINUTES, le=240)
    live: bool = False
    live_confirm_phrase: Optional[str] = None
    stake_mode: Optional[str] = None
    fixed_stake_ngn: Optional[float] = Field(default=None, ge=0.0)
    min_stake_ngn: Optional[float] = Field(default=None, ge=MIN_CUSTOMER_STAKE_NGN)
    max_stake_ngn: Optional[float] = Field(default=None, ge=0.0)
    rounding_rule: Optional[str] = None
    min_balance_ngn: Optional[float] = Field(default=None, ge=0.0)
    floor_to_min_stake: Optional[bool] = None
    strategy_profile: Optional[str] = None
    place_accas: Optional[bool] = None
    # Optional Model A base increment (₦); persisted without resetting step/cycle_lost.
    delta_base_target_ngn: Optional[float] = Field(default=None, ge=100.0)

    @field_validator("strategy_profile")
    @classmethod
    def _validate_strategy_profile(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned not in VALID_STRATEGY_PROFILES:
            raise ValueError(f"strategy_profile must be one of {VALID_STRATEGY_PROFILES}")
        return cleaned

    @field_validator("stake_mode")
    @classmethod
    def _validate_stake_mode(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned not in VALID_STAKE_MODES:
            raise ValueError(f"stake_mode must be one of {sorted(VALID_STAKE_MODES)}")
        return cleaned

    @field_validator("rounding_rule")
    @classmethod
    def _validate_rounding_rule(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned not in VALID_ROUNDING_RULES:
            raise ValueError(
                f"rounding_rule must be one of {sorted(VALID_ROUNDING_RULES)}"
            )
        return cleaned


class ConnectionDisconnectRequest(BaseModel):
    confirm: bool = False
    forget_session: bool = False


class _LoginRateLimiter:
    def __init__(self, limit: int, window_s: int) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def allow(self, cid: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits.setdefault(cid, deque())
            while q and now - q[0] > self.window_s:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


class ConnectionService:
    """Glue between the DashboardService and the credential login worker."""

    def __init__(self, svc: Any) -> None:
        self.svc = svc
        self.rate = _LoginRateLimiter(LOGIN_ATTEMPTS_PER_WINDOW, LOGIN_WINDOW_SECONDS)
        self.logins = CustomerLoginManager(
            open_driver=self._open_driver,
            on_signed_in=self._on_signed_in,
            on_event=self._audit,
            on_failed=self._on_failed,
        )

    # -- hooks (run on the login worker thread)

    @contextmanager
    def _open_driver(self, cid: str) -> Iterator[Any]:
        with customer_scope(cid):
            lock = self.svc._runtimes.get(cid).browser_lock
            if not lock.acquire(blocking=False):
                yield None
                return
            try:
                with self.svc._lock:
                    self.svc._session = SessionStatusOut(
                        status="Unknown", detail="Signing in to SportyBet…"
                    )
                settings = self.svc.settings_for_browser(self.svc.effective_settings())
                assert Path(settings.user_data_dir).resolve() != Path(
                    self.svc.base_settings.user_data_dir
                ).resolve(), "customer profile must never be the owner profile"
                with self.svc._driver_factory(
                        settings,
                        headed=self.svc._runtimes.get(OWNER_CUSTOMER_ID).ledger.get_dashboard_setting(
                            "customer_login_headed", "1" if customer_login_headed() else "0"
                        ) == "1",
                    ) as driver:
                    yield driver
            finally:
                lock.release()

    def _on_signed_in(self, cid: str, driver: Any) -> LoginOutcome:
        with customer_scope(cid):
            readable = False
            balance: Optional[float] = None
            try:
                bal = driver.read_balance_and_bets(navigate=True)
                settings = self.svc.settings_for_browser(self.svc.effective_settings())
                readable = bool(
                    self.svc._record_balance_observation(
                        bal, settings=settings, detail="Signed in via Wagerly"
                    )
                )
                if readable:
                    balance = float(bal.available_ngn)
            except Exception:
                readable = False
            with self.svc._lock:
                self.svc._session = SessionStatusOut(
                    status="Signed In",
                    detail="Signed in via Wagerly"
                    + ("" if readable else "; balance masked/unreadable"),
                    balance_ngn=balance,
                )
            store = self.svc._lifecycle
            row = store.ensure_customer(cid)
            if row.get("state") == STATE_DISCONNECTED:
                store.set_state(cid, STATE_PENDING, clear_admin_activated=True)
            store.set_flags(cid, connection_ready=True)
            self.svc.ledger.log_activity(
                "SportyBet connected via Wagerly", category="session"
            )
            return LoginOutcome(
                STATE_SIGNED_IN,
                "Connected to SportyBet",
                balance_ngn=balance,
                balance_readable=readable,
            )

    def _on_failed(self, cid: str, state: str) -> None:
        """Failed / expired / cancelled login → disconnected, placement blocked."""
        if cid == OWNER_CUSTOMER_ID:
            return
        with customer_scope(cid):
            store = self.svc._lifecycle
            store.ensure_customer(cid)
            store.set_state(cid, STATE_DISCONNECTED, clear_admin_activated=True)
            store.set_flags(cid, connection_ready=False)
            try:
                self.svc.update_settings(
                    DashboardSettingsUpdate(auto_scan_enabled=False, execution_mode="dry_run")
                )
            except Exception:
                pass
            with self.svc._lock:
                self.svc._session = SessionStatusOut(
                    status="Signed Out", detail="SportyBet sign-in did not complete"
                )

    def _audit(self, cid: str, event: str, detail: str) -> None:
        with customer_scope(cid):
            safe_detail = re.sub(r"(?i)(password|passcode|otp|verification code)\s*[:=]?\s*\S+", r"\1 [REDACTED]", str(detail or ""))
            safe_detail = re.sub(r"\b\d{7,}\b", "[REDACTED_PHONE_OR_CODE]", safe_detail)
            payload = redact_secrets({"actor": "wagerly", "outcome": safe_detail})
            self.svc.ledger.record_audit_event(
                event,
                f"{event} for {cid}",
                customer_id=cid,
                subject_key=cid,
                payload=payload if isinstance(payload, dict) else {},
            )
            if event == "connection.login_failed":
                self.svc.ledger.log_activity(
                    f"SportyBet login failed: {safe_detail or 'unspecified failure'}",
                    level="warning", category="session",
                )

    # -- read model

    def snapshot(self, cid: str) -> dict[str, Any]:
        with customer_scope(cid):
            self.svc._lifecycle.ensure_customer(cid)
            life = self.svc.lifecycle_snapshot(cid)
            settings = self.svc.get_settings()
            with self.svc._lock:
                sess = self.svc._session
                bal = self.svc._balance_ngn
            pending = self.logins.pending_state(cid) or {
                "login_in_progress": False,
                "otp_pending": False,
                "otp_expires_at": None,
            }
            last = self.logins.last_outcome(cid) or {}
            pending = {
                **pending,
                "last_state": last.get("state"),
                "last_detail": last.get("detail"),
                "last_at": last.get("at"),
            }
            freshness = life.get("balance_freshness") or "unavailable"
            delta_base = float(
                DeltaRecoveryStore(self.svc.ledger).get_state().base_target_ngn
            )
            return {
                "customer_id": cid,
                "session_status": getattr(sess, "status", "Unknown"),
                "session_detail": getattr(sess, "detail", ""),
                "login": pending,
                "balance_ngn": bal if freshness != "unavailable" else None,
                "balance_observed_at": life.get("balance_observed_at"),
                "balance_freshness": freshness,
                "lifecycle": {
                    k: life.get(k)
                    for k in (
                        "lifecycle_state",
                        "sync_state",
                        "connection_state",
                        "connection_ready",
                        "stake_reviewed",
                        "guard_reviewed",
                        "admin_activated",
                        "placement_allowed",
                        "placement_block_reason",
                    )
                },
                "automation": {
                    "auto_scan_enabled": bool(settings.auto_scan_enabled),
                    "interval_minutes": int(settings.auto_scan_interval_minutes),
                    "execution_mode": settings.execution_mode,
                    "live_confirmed": bool(settings.live_confirmed),
                    "stake_pct": float(settings.strategy.stake_pct),
                    "stake_mode": str(settings.strategy.stake_mode),
                    "fixed_stake_ngn": float(settings.strategy.fixed_stake_ngn),
                    "min_stake_ngn": float(settings.strategy.min_stake_ngn),
                    "max_stake_ngn": float(settings.strategy.max_stake_ngn),
                    "rounding_rule": str(settings.strategy.rounding_rule),
                    "min_balance_ngn": float(settings.strategy.min_balance_ngn),
                    "floor_to_min_stake": bool(settings.strategy.floor_to_min_stake),
                    "place_accas": bool(getattr(settings, "place_accas", True)),
                    "delta_base_target_ngn": delta_base,
                },
            }


def _require_wagerly_customer(ctx: CustomerContext) -> str:
    if ctx.customer_id == OWNER_CUSTOMER_ID:
        raise HTTPException(
            status_code=403,
            detail="owner SportyBet session is managed on the engine PC only",
        )
    if ctx.via != "jwt" or ctx.role != "customer" or ctx.is_admin:
        raise HTTPException(status_code=403, detail="Wagerly customer token required")
    return ctx.customer_id


def register_connection_routes(app: FastAPI, svc: Any) -> ConnectionService:
    conn = ConnectionService(svc)
    svc._connection = conn

    from fastapi.exceptions import RequestValidationError
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.responses import JSONResponse

    @app.exception_handler(RequestValidationError)
    async def _validation_without_inputs(request: Request, exc: RequestValidationError):
        # FastAPI's default 422 echoes the submitted body ("input"): never for
        # the connection routes (phone / password / SMS code).
        if (request.url.path or "").startswith("/api/connection"):
            fields = sorted(
                {str(err.get("loc", ["", ""])[-1]) for err in exc.errors() if err.get("loc")}
            )
            return JSONResponse(
                status_code=422, content={"detail": "invalid request", "fields": fields}
            )
        return await request_validation_exception_handler(request, exc)

    def _guard(payload: dict[str, Any]) -> dict[str, Any]:
        safe = redact_secrets(payload)
        return safe if isinstance(safe, dict) else {}

    @app.get("/api/connection")
    def api_connection(
        request: Request, ctx: CustomerContext = Depends(require_customer)
    ) -> dict[str, Any]:
        cid = _require_wagerly_customer(ctx)
        return _guard(conn.snapshot(cid))

    @app.post("/api/connection/login")
    def api_connection_login(
        body: ConnectionLoginRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> dict[str, Any]:
        cid = _require_wagerly_customer(ctx)
        row = svc._lifecycle.ensure_customer(cid)
        if row.get("state") == STATE_DISABLED:
            raise HTTPException(status_code=409, detail="customer is disabled")
        if not conn.rate.allow(cid):
            raise HTTPException(status_code=429, detail="too many sign-in attempts; wait 15 minutes")
        try:
            outcome = conn.logins.start(cid, body.phone, body.password)
        except CredentialLoginRefused as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        finally:
            body.password = ""
        return _guard({**outcome.public(), "connection": conn.snapshot(cid)})

    @app.post("/api/connection/otp")
    def api_connection_otp(
        body: ConnectionOtpRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> dict[str, Any]:
        cid = _require_wagerly_customer(ctx)
        try:
            outcome = conn.logins.submit_otp(cid, body.code)
        except CredentialLoginRefused as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        finally:
            body.code = ""
        return _guard({**outcome.public(), "connection": conn.snapshot(cid)})

    @app.post("/api/connection/refresh")
    def api_connection_refresh(
        request: Request, ctx: CustomerContext = Depends(require_customer)
    ) -> dict[str, Any]:
        cid = _require_wagerly_customer(ctx)
        if conn.logins.pending_state(cid):
            raise HTTPException(status_code=409, detail="sign-in in progress")
        row = svc._lifecycle.get(cid) or {}
        if not row.get("connection_ready"):
            raise HTTPException(status_code=409, detail="connect SportyBet first")
        with customer_scope(cid):
            svc.refresh_balance()
        return _guard(conn.snapshot(cid))

    @app.post("/api/connection/automation")
    def api_connection_automation(
        body: ConnectionAutomationRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> dict[str, Any]:
        cid = _require_wagerly_customer(ctx)
        row = svc._lifecycle.get(cid) or {}
        if body.auto_scan_enabled and not row.get("connection_ready"):
            raise HTTPException(status_code=409, detail="connect SportyBet first")
        if body.live and (body.live_confirm_phrase or "").strip() != LIVE_CONFIRM_PHRASE:
            raise HTTPException(status_code=400, detail="live requires the confirmation phrase")
        with customer_scope(cid):
            prev_strat = svc.get_settings().strategy
            updates: dict[str, Any] = {"stake_pct": float(body.stake_pct)}
            custom_stake_supplied = any(
                v is not None
                for v in (
                    body.stake_mode,
                    body.fixed_stake_ngn,
                    body.min_stake_ngn,
                    body.max_stake_ngn,
                    body.rounding_rule,
                    body.min_balance_ngn,
                    body.floor_to_min_stake,
                )
            )
            if body.stake_mode is not None:
                updates["stake_mode"] = body.stake_mode
            if body.fixed_stake_ngn is not None:
                updates["fixed_stake_ngn"] = float(body.fixed_stake_ngn)
            if body.min_stake_ngn is not None:
                updates["min_stake_ngn"] = float(body.min_stake_ngn)
            if body.max_stake_ngn is not None:
                updates["max_stake_ngn"] = float(body.max_stake_ngn)
            if body.rounding_rule is not None:
                updates["rounding_rule"] = body.rounding_rule
            if body.min_balance_ngn is not None:
                updates["min_balance_ngn"] = float(body.min_balance_ngn)
            if body.floor_to_min_stake is not None:
                updates["floor_to_min_stake"] = bool(body.floor_to_min_stake)
            elif custom_stake_supplied:
                updates["floor_to_min_stake"] = True

            strat = prev_strat.model_copy(update=updates)
            if strat.max_stake_ngn > 0 and strat.max_stake_ngn < strat.min_stake_ngn:
                raise HTTPException(
                    status_code=400,
                    detail="max_stake_ngn cannot be below min_stake_ngn",
                )
            patch = DashboardSettingsUpdate(
                strategy_profile=body.strategy_profile,
                auto_scan_interval_minutes=int(body.interval_minutes),
                execution_mode="live" if body.live else "dry_run",
                live_confirm_phrase=LIVE_CONFIRM_PHRASE if body.live else None,
                live_confirm_checkbox=True if body.live else None,
                strategy=strat,
                auto_scan_enabled=bool(body.auto_scan_enabled),
                telegram_clean_leg_alerts=False,
                place_accas=body.place_accas,
                delta_base_target_ngn=body.delta_base_target_ngn,
            )
            svc.update_settings(patch)
            stake_changed = (
                abs(float(strat.stake_pct) - float(prev_strat.stake_pct)) > 1e-9
                or strat.stake_mode != prev_strat.stake_mode
                or abs(float(strat.fixed_stake_ngn) - float(prev_strat.fixed_stake_ngn)) > 1e-9
                or abs(float(strat.min_stake_ngn) - float(prev_strat.min_stake_ngn)) > 1e-9
                or abs(float(strat.max_stake_ngn) - float(prev_strat.max_stake_ngn)) > 1e-9
                or strat.rounding_rule != prev_strat.rounding_rule
                or abs(float(strat.min_balance_ngn) - float(prev_strat.min_balance_ngn)) > 1e-9
                or bool(strat.floor_to_min_stake) != bool(prev_strat.floor_to_min_stake)
            )
            if stake_changed:
                svc._lifecycle.set_flags(cid, stake_reviewed=False)
            conn._audit(
                cid,
                "connection.automation_updated",
                f"auto_scan={body.auto_scan_enabled} live={body.live} "
                f"stake_pct={body.stake_pct} mode={strat.stake_mode} "
                f"min_stake={strat.min_stake_ngn} rounding={strat.rounding_rule} "
                f"floor_to_min={strat.floor_to_min_stake} interval={body.interval_minutes} "
                f"place_accas={svc.get_settings().place_accas}",
            )
        return _guard(conn.snapshot(cid))

    @app.post("/api/connection/disconnect")
    def api_connection_disconnect(
        body: ConnectionDisconnectRequest,
        request: Request,
        ctx: CustomerContext = Depends(require_customer),
    ) -> dict[str, Any]:
        cid = _require_wagerly_customer(ctx)
        if not body.confirm:
            raise HTTPException(status_code=400, detail="confirm=true required")
        conn.logins.cancel(cid)
        with customer_scope(cid):
            svc.update_settings(
                DashboardSettingsUpdate(auto_scan_enabled=False, execution_mode="dry_run")
            )
            svc._lifecycle.set_state(cid, STATE_DISCONNECTED, clear_admin_activated=True)
            svc._lifecycle.set_flags(cid, connection_ready=False)
            with svc._lock:
                svc._session = SessionStatusOut(status="Signed Out", detail="Disconnected via Wagerly")
            if body.forget_session:
                lock = svc._runtimes.get(cid).browser_lock
                if not lock.acquire(blocking=False):
                    raise HTTPException(status_code=409, detail="browser busy; try again")
                try:
                    profile = Path(svc._runtimes.profile_dir(cid)).resolve()
                    owner = Path(svc.base_settings.user_data_dir).resolve()
                    if profile != owner and profile.name == f".browser_profile_{cid}" and profile.is_dir():
                        shutil.rmtree(profile, ignore_errors=True)
                finally:
                    lock.release()
            conn._audit(cid, "connection.disconnected", f"forget_session={body.forget_session}")
        return _guard(conn.snapshot(cid))

    @app.get("/api/connection/notifications")
    def api_connection_notifications(
        request: Request,
        limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
        ctx: CustomerContext = Depends(require_customer),
    ) -> dict[str, Any]:
        # Read-only. Strictly scoped to the authenticated customer's own
        # activity_log rows (ledger bound to auth.customer_id).
        cid = _require_wagerly_customer(ctx)
        ledger = svc._runtimes.get(cid).ledger
        items = list_customer_notifications(ledger, cid, limit)
        return _guard(
            {
                "customer_id": cid,
                "notifications": items,
                "limit": int(limit),
            }
        )

    return conn
