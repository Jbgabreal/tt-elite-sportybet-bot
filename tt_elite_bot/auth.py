"""
Customer authentication for the dashboard API.

Supports:
1. Local owner bearer tokens in ``.tt_elite_auth.json`` (gitignored).
2. Wagerly short-lived signed JWTs (iss/aud/customer_id/role/exp/iat/jti).
3. Optional localhost owner GET fallback (default ON for the owner install).

Remote / tunnelled traffic (ngrok, reverse proxies) never gets the localhost
owner fallback, never accepts opaque owner/dashboard bearer tokens, and never
accepts auditor JWTs — only Wagerly customer/admin JWTs on the remote allowlist.

``customer_id`` in body/query/headers is never trusted for authentication.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from fastapi import Header, HTTPException, Request

from tt_elite_bot.customer import (
    OWNER_CUSTOMER_ID,
    CustomerIdentityError,
    assert_customer_scope,
    validate_customer_id,
)
from tt_elite_bot.jwt_auth import (
    ROLE_ADMIN,
    ROLE_AUDITOR,
    TokenAuthError,
    WagerlyTokenVerifier,
    load_jwt_keys,
    secrets_file_path,
)
from tt_elite_bot.remote_access import is_remote_request

logger = logging.getLogger(__name__)

AUTH_FILENAME = ".tt_elite_auth.json"
HEADER_CUSTOMER = "X-TT-Elite-Customer"

# Localhost GET paths that may proceed as owner without a bearer token
# when ``allow_localhost_owner_fallback`` is enabled.
LOCALHOST_OWNER_READ_PREFIXES = (
    "/api/status",
    "/api/summary",
    "/api/history",
    "/api/leg-stats",
    "/api/activity",
    "/api/settings",
    "/api/scan/status",
    "/api/scan/result",
    "/api/lifecycle",
)

# Auditor JWT: owner-scoped read GETs + settle POST only. Everything else → 403.
# Exact path match (no admin, no placement, no settings/scan mutations).
AUDITOR_ALLOWED_EXACT: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/status"),
        ("HEAD", "/api/status"),
        ("GET", "/api/summary"),
        ("HEAD", "/api/summary"),
        ("GET", "/api/history"),
        ("HEAD", "/api/history"),
        ("GET", "/api/activity"),
        ("HEAD", "/api/activity"),
        ("GET", "/api/lifecycle"),
        ("HEAD", "/api/lifecycle"),
        # Outcomes / settlement reads (leg-stats + history already cover PnL).
        ("GET", "/api/leg-stats"),
        ("HEAD", "/api/leg-stats"),
        ("POST", "/api/outcomes/settle"),
    }
)


class AuthStoreError(RuntimeError):
    """Auth store unreadable or corrupt — refuse to silently recreate."""


@dataclass(frozen=True)
class CustomerContext:
    customer_id: str
    via: str  # bearer | jwt | localhost_get | internal
    is_admin: bool = False
    role: str = "customer"
    jti: Optional[str] = None

    @property
    def is_auditor(self) -> bool:
        return self.role == ROLE_AUDITOR


class AuthStore:
    """File-backed local bearer tokens keyed by customer_id."""

    def __init__(self, path: Path, *, allow_create: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict[str, Any] = {"tokens": {}}
        self._loaded_ok = False
        self._load(allow_create=allow_create)
        if allow_create:
            self.ensure_owner_token()

    def _load(self, *, allow_create: bool) -> None:
        if not self.path.is_file():
            self._loaded_ok = True
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # Fail loudly — never silently regenerate a corrupt store.
            logger.error(
                "Auth store unreadable at %s (%s). Refusing to recreate. "
                "Restore from backup or delete the file intentionally after "
                "rotating owner credentials.",
                self.path.name,
                type(exc).__name__,
            )
            raise AuthStoreError(
                f"Auth store unreadable: {self.path}. "
                "Restore a backup or remove the file deliberately; "
                "the engine will not recreate it automatically."
            ) from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("tokens"), dict):
            logger.error(
                "Auth store malformed at %s (expected object with tokens). "
                "Refusing to recreate.",
                self.path.name,
            )
            raise AuthStoreError(
                f"Auth store malformed: {self.path}. "
                "Restore a backup or fix the JSON manually."
            )
        self._data = raw
        self._loaded_ok = True

    def _save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def ensure_owner_token(self) -> str:
        if not self._loaded_ok:
            raise AuthStoreError("Auth store not loaded")
        tokens = self._data.setdefault("tokens", {})
        existing = tokens.get(OWNER_CUSTOMER_ID)
        if isinstance(existing, str) and len(existing) >= 24:
            return existing
        token = secrets.token_urlsafe(32)
        tokens[OWNER_CUSTOMER_ID] = token
        self._data["tokens"] = tokens
        self._save()
        logger.info("Ensured owner API token file at %s", self.path.name)
        return token

    def token_for(self, customer_id: str) -> Optional[str]:
        cid = validate_customer_id(customer_id)
        tok = (self._data.get("tokens") or {}).get(cid)
        return str(tok) if tok else None

    def customer_for_token(self, token: str) -> Optional[str]:
        needle = (token or "").strip()
        if not needle:
            return None
        for cid, tok in (self._data.get("tokens") or {}).items():
            if isinstance(tok, str) and secrets.compare_digest(tok, needle):
                try:
                    return validate_customer_id(cid)
                except CustomerIdentityError:
                    return None
        return None

    def mint_token(self, customer_id: str) -> str:
        """Create/rotate a local token for a customer (tests / owner)."""
        cid = validate_customer_id(customer_id)
        token = secrets.token_urlsafe(32)
        tokens = self._data.setdefault("tokens", {})
        tokens[cid] = token
        self._data["tokens"] = tokens
        self._save()
        return token


def auth_store_path(sqlite_path: Path | str) -> Path:
    return Path(sqlite_path).expanduser().resolve().parent / AUTH_FILENAME


def _client_is_localhost(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost", "testclient"}


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    return None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def build_wagerly_verifier(sqlite_path: Path | str) -> WagerlyTokenVerifier:
    secrets_path = secrets_file_path(sqlite_path)
    keys = load_jwt_keys(secrets_path=secrets_path)
    issuer = (os.environ.get("WAGERLY_JWT_ISSUER") or "wagerly").strip()
    audience = (os.environ.get("WAGERLY_JWT_AUDIENCE") or "tt-elite-engine").strip()
    return WagerlyTokenVerifier(keys=keys, issuer=issuer, audience=audience)


def resolve_customer_context(
    request: Request,
    store: AuthStore,
    *,
    authorization: Optional[str] = None,
    x_tt_elite_customer: Optional[str] = None,
    require_write_auth: bool = False,
    jwt_verifier: Optional[WagerlyTokenVerifier] = None,
    allow_localhost_owner_fallback: Optional[bool] = None,
) -> CustomerContext:
    """
    Resolve authenticated customer for an API request.

    Never trusts body/query ``customer_id``. Optional header
    ``X-TT-Elite-Customer`` must match the token's customer when present.
    Admin JWTs may set ``is_admin``; local owner bearer is never admin.
    """
    method = (request.method or "GET").upper()
    path = request.url.path or ""
    bearer = _extract_bearer(authorization)
    remote = is_remote_request(request)
    is_local = (not remote) and _client_is_localhost(request)
    is_read = method in {"GET", "HEAD", "OPTIONS"}
    q_cid = request.query_params.get("customer_id")

    if allow_localhost_owner_fallback is None:
        allow_localhost_owner_fallback = _env_bool(
            "ALLOW_LOCALHOST_OWNER_FALLBACK", True
        )
    # Never apply localhost owner fallback on tunnelled / remote traffic.
    if remote:
        allow_localhost_owner_fallback = False

    verifier = jwt_verifier
    if verifier is None:
        verifier = getattr(request.app.state, "jwt_verifier", None)

    if bearer:
        # Prefer local opaque owner/customer tokens first (dashboard inject).
        cid = store.customer_for_token(bearer)
        via = "bearer"
        is_admin = False
        role = "customer"
        jti: Optional[str] = None
        if cid and remote:
            # Opaque dashboard / owner bearer must never work through a tunnel.
            raise HTTPException(
                status_code=403,
                detail="local bearer tokens are not accepted on remote requests",
            )
        if not cid and verifier is not None and verifier.enabled:
            try:
                verified = verifier.verify(bearer)
            except TokenAuthError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            cid = verified.customer_id
            via = "jwt"
            is_admin = verified.role == ROLE_ADMIN
            role = verified.role
            jti = verified.jti
            if remote and role == ROLE_AUDITOR:
                raise HTTPException(
                    status_code=403,
                    detail="auditor tokens are not accepted on remote requests",
                )
        if not cid:
            raise HTTPException(status_code=401, detail="invalid or unknown token")
        try:
            # Never trust header/query to elevate — must match token identity.
            # Admins acting for themselves still match their customer_id claim.
            if x_tt_elite_customer:
                assert_customer_scope(cid, x_tt_elite_customer)
            if q_cid is not None and str(q_cid).strip() != "":
                assert_customer_scope(cid, q_cid)
        except CustomerIdentityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return CustomerContext(
            customer_id=cid,
            via=via,
            is_admin=is_admin,
            role=role,
            jti=jti,
        )

    # No bearer: optional localhost read-only GET as owner (never remote).
    allow_local_read = (
        allow_localhost_owner_fallback
        and is_local
        and is_read
        and not require_write_auth
        and not path.startswith("/api/admin")
        and any(
            path == p or path.startswith(p + "/") for p in LOCALHOST_OWNER_READ_PREFIXES
        )
    )
    if allow_local_read:
        try:
            if x_tt_elite_customer:
                assert_customer_scope(OWNER_CUSTOMER_ID, x_tt_elite_customer)
            if q_cid is not None and str(q_cid).strip() != "":
                assert_customer_scope(OWNER_CUSTOMER_ID, q_cid)
        except CustomerIdentityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return CustomerContext(
            customer_id=OWNER_CUSTOMER_ID, via="localhost_get", role="customer"
        )

    if method in {"POST", "PUT", "PATCH", "DELETE"} or require_write_auth:
        raise HTTPException(
            status_code=401,
            detail="Authorization Bearer token required for write operations",
        )

    if path.startswith("/api/"):
        raise HTTPException(status_code=401, detail="Authorization required")

    if allow_localhost_owner_fallback and is_local and is_read:
        return CustomerContext(
            customer_id=OWNER_CUSTOMER_ID, via="localhost_get", role="customer"
        )

    raise HTTPException(status_code=401, detail="Authorization required")


def auditor_route_allowed(method: str, path: str) -> bool:
    """True when an auditor JWT may call ``method path``."""
    m = (method or "GET").upper()
    p = (path or "").rstrip("/") or path
    if (m, p) in AUDITOR_ALLOWED_EXACT:
        return True
    # Exact table uses paths without trailing slash; accept trailing slash too.
    if p.endswith("/") and (m, p[:-1]) in AUDITOR_ALLOWED_EXACT:
        return True
    return False


def enforce_auditor_scope(ctx: CustomerContext, request: Request) -> None:
    """
    Auditor tokens are owner-data-only and limited to the allowlist.

    Violations → 403 (authenticated but wrong scope). Invalid/expired tokens
    are already 401 from verify.
    """
    if not ctx.is_auditor:
        return
    if ctx.customer_id != OWNER_CUSTOMER_ID:
        raise HTTPException(
            status_code=403,
            detail="auditor token is restricted to owner customer_id",
        )
    method = (request.method or "GET").upper()
    path = request.url.path or ""
    if not auditor_route_allowed(method, path):
        raise HTTPException(
            status_code=403,
            detail="auditor role not permitted for this endpoint",
        )


def require_customer(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_tt_elite_customer: Optional[str] = Header(default=None),
) -> CustomerContext:
    store: AuthStore = request.app.state.auth_store
    method = (request.method or "GET").upper()
    require_write = method in {"POST", "PUT", "PATCH", "DELETE"}
    allow_fallback = getattr(
        request.app.state, "allow_localhost_owner_fallback", True
    )
    ctx = resolve_customer_context(
        request,
        store,
        authorization=authorization,
        x_tt_elite_customer=x_tt_elite_customer,
        require_write_auth=require_write,
        jwt_verifier=getattr(request.app.state, "jwt_verifier", None),
        allow_localhost_owner_fallback=bool(allow_fallback),
    )
    # Customers must not hit admin namespace.
    path = request.url.path or ""
    if path.startswith("/api/admin") and not ctx.is_admin:
        raise HTTPException(status_code=403, detail="admin role required")
    # Auditor: tight allowlist (reads + outcomes settle); never admin.
    enforce_auditor_scope(ctx, request)
    request.state.customer = ctx
    return ctx


def require_admin(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_tt_elite_customer: Optional[str] = Header(default=None),
) -> CustomerContext:
    ctx = require_customer(
        request,
        authorization=authorization,
        x_tt_elite_customer=x_tt_elite_customer,
    )
    if ctx.is_auditor:
        raise HTTPException(status_code=403, detail="admin role required")
    if not ctx.is_admin:
        raise HTTPException(status_code=403, detail="admin role required")
    return ctx
