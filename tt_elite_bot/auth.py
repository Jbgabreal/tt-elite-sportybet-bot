"""
Local customer authentication for the dashboard API.

Design (owner compatibility):
- On first start, mint a random bearer token for ``owner`` and store it under
  the data directory as ``.tt_elite_auth.json`` (gitignored; never logged).
- Bundled dashboard HTML injects the owner token only for localhost page loads;
  ``dashboard.js`` sends ``Authorization: Bearer …`` on all API calls.
- Localhost **read-only GET** ``/api/status``, ``/api/summary``, ``/api/history``,
  ``/api/leg-stats``, ``/api/activity``, ``/api/settings``, ``/api/scan/*`` may
  run as ``owner`` without a bearer (curl-friendly audit). Writes always require
  a valid bearer.
- Telegram poller and auto-scan run in-process as ``owner`` (no HTTP).
- ``customer_id`` in body/query is never trusted for auth; mismatch → 403.
"""

from __future__ import annotations

import json
import logging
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

logger = logging.getLogger(__name__)

AUTH_FILENAME = ".tt_elite_auth.json"
HEADER_CUSTOMER = "X-TT-Elite-Customer"

# Localhost GET paths that may proceed as owner without a bearer token.
LOCALHOST_OWNER_READ_PREFIXES = (
    "/api/status",
    "/api/summary",
    "/api/history",
    "/api/leg-stats",
    "/api/activity",
    "/api/settings",
    "/api/scan/status",
    "/api/scan/result",
)


@dataclass(frozen=True)
class CustomerContext:
    customer_id: str
    via: str  # bearer | localhost_get | internal
    is_admin: bool = False


class AuthStore:
    """File-backed bearer tokens keyed by customer_id."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict[str, Any] = {"tokens": {}}
        self._load()
        self.ensure_owner_token()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Auth store unreadable; recreating owner token file")
            return
        if isinstance(raw, dict) and isinstance(raw.get("tokens"), dict):
            self._data = raw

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
        tokens = self._data.setdefault("tokens", {})
        existing = tokens.get(OWNER_CUSTOMER_ID)
        if isinstance(existing, str) and len(existing) >= 24:
            return existing
        token = secrets.token_urlsafe(32)
        tokens[OWNER_CUSTOMER_ID] = token
        self._data["tokens"] = tokens
        self._save()
        # Do not log the token value.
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
        """Create/rotate a token for a customer (tests / future signup)."""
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


def resolve_customer_context(
    request: Request,
    store: AuthStore,
    *,
    authorization: Optional[str] = None,
    x_tt_elite_customer: Optional[str] = None,
    require_write_auth: bool = False,
) -> CustomerContext:
    """
    Resolve authenticated customer for an API request.

    Never trusts body/query ``customer_id``. Optional header
    ``X-TT-Elite-Customer`` must match the token's customer when present.
    """
    method = (request.method or "GET").upper()
    path = request.url.path or ""
    bearer = _extract_bearer(authorization)
    is_local = _client_is_localhost(request)
    is_read = method in {"GET", "HEAD", "OPTIONS"}

    # Reject spoofing via query string early (body checked by callers if needed).
    q_cid = request.query_params.get("customer_id")
    if q_cid is not None and str(q_cid).strip() != "":
        # Query claim must match resolved auth below; stash for check.
        pass

    if bearer:
        cid = store.customer_for_token(bearer)
        if not cid:
            raise HTTPException(status_code=401, detail="invalid or unknown token")
        try:
            if x_tt_elite_customer:
                assert_customer_scope(cid, x_tt_elite_customer)
            if q_cid is not None and str(q_cid).strip() != "":
                assert_customer_scope(cid, q_cid)
        except CustomerIdentityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return CustomerContext(customer_id=cid, via="bearer")

    # No bearer: localhost read-only GET as owner (audit curl / page boot).
    allow_local_read = (
        is_local
        and is_read
        and not require_write_auth
        and any(path == p or path.startswith(p + "/") for p in LOCALHOST_OWNER_READ_PREFIXES)
    )
    # Also allow GET / exactly and static — not API writes.
    if allow_local_read or (is_local and is_read and path.startswith("/api/") and path in {
        "/api/status",
        "/api/summary",
        "/api/history",
        "/api/leg-stats",
        "/api/activity",
        "/api/settings",
        "/api/scan/status",
        "/api/scan/result",
    }):
        try:
            if x_tt_elite_customer:
                assert_customer_scope(OWNER_CUSTOMER_ID, x_tt_elite_customer)
            if q_cid is not None and str(q_cid).strip() != "":
                assert_customer_scope(OWNER_CUSTOMER_ID, q_cid)
        except CustomerIdentityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return CustomerContext(customer_id=OWNER_CUSTOMER_ID, via="localhost_get")

    if method in {"POST", "PUT", "PATCH", "DELETE"} or require_write_auth:
        raise HTTPException(
            status_code=401,
            detail="Authorization Bearer token required for write operations",
        )

    # Non-local unauthenticated API read
    if path.startswith("/api/"):
        raise HTTPException(status_code=401, detail="Authorization required")

    return CustomerContext(customer_id=OWNER_CUSTOMER_ID, via="localhost_get")


def require_customer(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_tt_elite_customer: Optional[str] = Header(default=None),
) -> CustomerContext:
    store: AuthStore = request.app.state.auth_store
    method = (request.method or "GET").upper()
    require_write = method in {"POST", "PUT", "PATCH", "DELETE"}
    ctx = resolve_customer_context(
        request,
        store,
        authorization=authorization,
        x_tt_elite_customer=x_tt_elite_customer,
        require_write_auth=require_write,
    )
    request.state.customer = ctx
    return ctx
