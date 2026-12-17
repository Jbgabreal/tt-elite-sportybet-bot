"""
Wagerly authentication bridge: short-lived signed customer tokens.

Tokens are HS256 JWTs with claims:
  iss, aud, customer_id, role, exp, iat, jti

Signing keys load from env ``WAGERLY_JWT_KEYS`` (JSON object kid→secret) or a
gitignored secrets file. Key rotation keeps a current kid plus previous kids.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import jwt

from tt_elite_bot.customer import (
    OWNER_CUSTOMER_ID,
    CustomerIdentityError,
    validate_customer_id,
)

logger = logging.getLogger(__name__)

DEFAULT_ISSUER = "wagerly"
DEFAULT_AUDIENCE = "tt-elite-engine"
ROLE_CUSTOMER = "customer"
ROLE_ADMIN = "admin"
ROLE_AUDITOR = "auditor"
ALLOWED_ROLES = frozenset({ROLE_CUSTOMER, ROLE_ADMIN, ROLE_AUDITOR})
# Maximum accepted token lifetime (exp − iat). Configurable via
# WAGERLY_JWT_MAX_TTL_SECONDS or WagerlyTokenVerifier(max_ttl_seconds=...).
DEFAULT_MAX_TOKEN_TTL_SECONDS = 15 * 60
# Auditor CLI mints short-lived single-use tokens (≤ this TTL).
AUDITOR_TOKEN_TTL_SECONDS = 5 * 60


class TokenAuthError(Exception):
    """Invalid, expired, forged, wrong-iss/aud, or replayed token."""


@dataclass(frozen=True)
class VerifiedToken:
    customer_id: str
    role: str
    jti: str
    kid: str
    claims: dict[str, Any]


class JtiReplayCache:
    """In-memory jti replay cache with TTL eviction."""

    def __init__(self, *, max_entries: int = 50_000) -> None:
        self._max = max(100, int(max_entries))
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}

    def seen_or_add(self, jti: str, *, exp: float) -> bool:
        """
        Return True if ``jti`` was already seen (replay).
        Otherwise record it until ``exp`` and return False.
        """
        now = time.time()
        with self._lock:
            self._evict(now)
            if jti in self._seen:
                return True
            self._seen[jti] = float(exp)
            if len(self._seen) > self._max:
                # Drop oldest expiry first.
                for key, _ in sorted(self._seen.items(), key=lambda kv: kv[1])[
                    : len(self._seen) - self._max
                ]:
                    self._seen.pop(key, None)
            return False

    def _evict(self, now: float) -> None:
        expired = [k for k, exp in self._seen.items() if exp <= now]
        for k in expired:
            self._seen.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


def load_jwt_keys(
    *,
    env_json: Optional[str] = None,
    secrets_path: Optional[Path] = None,
) -> dict[str, str]:
    """
    Load kid→secret map.

    Preference: ``env_json`` (or env WAGERLY_JWT_KEYS) then secrets file JSON
    under key ``jwt_keys``.
    """
    raw = (env_json if env_json is not None else os.environ.get("WAGERLY_JWT_KEYS", "")).strip()
    if raw:
        data = json.loads(raw)
        if not isinstance(data, dict) or not data:
            raise TokenAuthError("WAGERLY_JWT_KEYS must be a non-empty JSON object")
        return {str(k): str(v) for k, v in data.items() if str(v)}
    if secrets_path and Path(secrets_path).is_file():
        blob = json.loads(Path(secrets_path).read_text(encoding="utf-8"))
        keys = blob.get("jwt_keys") if isinstance(blob, dict) else None
        if isinstance(keys, dict) and keys:
            return {str(k): str(v) for k, v in keys.items() if str(v)}
    return {}


def current_kid(keys: dict[str, str], *, preferred: Optional[str] = None) -> Optional[str]:
    if preferred and preferred in keys:
        return preferred
    env_kid = (os.environ.get("WAGERLY_JWT_KID") or "").strip()
    if env_kid and env_kid in keys:
        return env_kid
    if not keys:
        return None
    return sorted(keys.keys())[0]


def _max_ttl_from_env(default: int = DEFAULT_MAX_TOKEN_TTL_SECONDS) -> int:
    raw = (os.environ.get("WAGERLY_JWT_MAX_TTL_SECONDS") or "").strip()
    if not raw:
        return int(default)
    try:
        return max(1, int(raw))
    except ValueError:
        return int(default)


class WagerlyTokenVerifier:
    """Verify Wagerly-issued customer/admin JWTs with rotation + jti replay."""

    def __init__(
        self,
        *,
        keys: dict[str, str],
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        replay_cache: Optional[JtiReplayCache] = None,
        leeway_seconds: int = 5,
        max_ttl_seconds: Optional[int] = None,
    ) -> None:
        self.keys = dict(keys)
        self.issuer = issuer
        self.audience = audience
        self.replay = replay_cache or JtiReplayCache()
        self.leeway = max(0, int(leeway_seconds))
        self.max_ttl_seconds = (
            int(max_ttl_seconds)
            if max_ttl_seconds is not None
            else _max_ttl_from_env()
        )

    @property
    def enabled(self) -> bool:
        return bool(self.keys)

    def verify(self, token: str) -> VerifiedToken:
        if not self.keys:
            raise TokenAuthError("JWT verification keys not configured")
        raw = (token or "").strip()
        if not raw or raw.count(".") != 2:
            raise TokenAuthError("malformed token")
        try:
            header = jwt.get_unverified_header(raw)
        except jwt.PyJWTError as exc:
            raise TokenAuthError("malformed token header") from exc
        kid = str(header.get("kid") or "").strip()
        if kid and kid in self.keys:
            secret = self.keys[kid]
        elif not kid and len(self.keys) == 1:
            kid = next(iter(self.keys))
            secret = self.keys[kid]
        elif kid:
            raise TokenAuthError("unknown signing key id")
        else:
            # Try all keys (rotation without kid).
            last_err: Exception | None = None
            for try_kid, try_secret in self.keys.items():
                try:
                    return self._decode(raw, try_secret, try_kid)
                except TokenAuthError as exc:
                    last_err = exc
            raise TokenAuthError(str(last_err) if last_err else "invalid signature")
        return self._decode(raw, secret, kid)

    def _decode(self, raw: str, secret: str, kid: str) -> VerifiedToken:
        try:
            claims = jwt.decode(
                raw,
                secret,
                algorithms=["HS256"],
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway,
                options={
                    "require": ["exp", "iat", "iss", "aud", "jti", "customer_id", "role"],
                },
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenAuthError("token expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise TokenAuthError("wrong audience") from exc
        except jwt.InvalidIssuerError as exc:
            raise TokenAuthError("wrong issuer") from exc
        except jwt.InvalidSignatureError as exc:
            raise TokenAuthError("invalid signature") from exc
        except jwt.MissingRequiredClaimError as exc:
            raise TokenAuthError("missing required claim") from exc
        except jwt.PyJWTError as exc:
            raise TokenAuthError("malformed or invalid token") from exc

        try:
            customer_id = validate_customer_id(claims.get("customer_id"))
        except CustomerIdentityError as exc:
            raise TokenAuthError("invalid customer_id claim") from exc
        role = str(claims.get("role") or "").strip().lower()
        if role not in ALLOWED_ROLES:
            raise TokenAuthError("invalid role claim")
        jti = str(claims.get("jti") or "").strip()
        if not jti:
            raise TokenAuthError("missing jti")
        exp = float(claims.get("exp") or 0)
        iat = float(claims.get("iat") or 0)
        lifetime = exp - iat
        if lifetime <= 0:
            raise TokenAuthError("invalid token lifetime")
        if lifetime > float(self.max_ttl_seconds):
            raise TokenAuthError(
                f"token lifetime exceeds maximum ({self.max_ttl_seconds}s)"
            )
        # Auditor tokens are capped at 5 minutes even when the global max TTL
        # is higher (mint-time clamp alone is not enough — reject at verify).
        if role == ROLE_AUDITOR and lifetime > float(AUDITOR_TOKEN_TTL_SECONDS):
            raise TokenAuthError(
                f"auditor token lifetime exceeds maximum "
                f"({AUDITOR_TOKEN_TTL_SECONDS}s)"
            )
        if self.replay.seen_or_add(jti, exp=exp):
            raise TokenAuthError("token replay rejected")
        return VerifiedToken(
            customer_id=customer_id,
            role=role,
            jti=jti,
            kid=kid,
            claims=dict(claims),
        )


def mint_test_token(
    *,
    customer_id: str,
    role: str = ROLE_CUSTOMER,
    secret: str,
    kid: str = "k1",
    issuer: str = DEFAULT_ISSUER,
    audience: str = DEFAULT_AUDIENCE,
    ttl_seconds: int = 300,
    jti: Optional[str] = None,
    iat: Optional[int] = None,
) -> str:
    """Mint a HS256 token for tests (never used for owner localhost file tokens)."""
    import secrets as _secrets

    now = int(time.time()) if iat is None else int(iat)
    cid = validate_customer_id(customer_id)
    role_norm = str(role or "").strip().lower()
    if role_norm not in ALLOWED_ROLES:
        raise TokenAuthError(f"invalid role for mint: {role}")
    payload = {
        "iss": issuer,
        "aud": audience,
        "customer_id": cid,
        "role": role_norm,
        "iat": now,
        "exp": now + int(ttl_seconds),
        "jti": jti or _secrets.token_urlsafe(16),
    }
    return jwt.encode(payload, secret, algorithm="HS256", headers={"kid": kid})


def mint_auditor_token(
    *,
    secret: str,
    kid: str = "k1",
    issuer: str = DEFAULT_ISSUER,
    audience: str = DEFAULT_AUDIENCE,
    ttl_seconds: int = AUDITOR_TOKEN_TTL_SECONDS,
    customer_id: str = OWNER_CUSTOMER_ID,
    jti: Optional[str] = None,
    iat: Optional[int] = None,
) -> str:
    """
    Mint a single-use auditor JWT for the scheduled settle/read routine.

    Always role=auditor. Default ``customer_id`` is owner (owner-data scope).
    TTL is capped at ``AUDITOR_TOKEN_TTL_SECONDS`` (5 minutes).
    """
    ttl = min(int(ttl_seconds), AUDITOR_TOKEN_TTL_SECONDS)
    if ttl < 1:
        raise TokenAuthError("auditor TTL must be at least 1 second")
    return mint_test_token(
        customer_id=customer_id,
        role=ROLE_AUDITOR,
        secret=secret,
        kid=kid,
        issuer=issuer,
        audience=audience,
        ttl_seconds=ttl,
        jti=jti,
        iat=iat,
    )


def secrets_file_path(sqlite_path: Path | str) -> Path:
    return Path(sqlite_path).expanduser().resolve().parent / ".tt_elite_secrets.json"
