"""
Mint a single-use auditor JWT for the scheduled settle/read routine.

Usage (token on stdout only — never logged):

    python -m tt_elite_bot.auditor_token

Windows audit routine (mint one token per HTTP call; jti is single-use)::

    python -m tt_elite_bot.auditor_token > "%TEMP%\\tt_elite_auditor.jwt"
    set /p AUDITOR_JWT=<"%TEMP%\\tt_elite_auditor.jwt"
    del "%TEMP%\\tt_elite_auditor.jwt"
    curl.exe -sS -X POST "http://127.0.0.1:8000/api/outcomes/settle" ^
      -H "Authorization: Bearer %AUDITOR_JWT%"
    set "AUDITOR_JWT="

Requires the same HMAC keys the engine uses (``WAGERLY_JWT_KEYS`` or
``.tt_elite_secrets.json`` next to the SQLite DB).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional, TextIO

from tt_elite_bot.config import load_settings
from tt_elite_bot.customer import OWNER_CUSTOMER_ID
from tt_elite_bot.jwt_auth import (
    AUDITOR_TOKEN_TTL_SECONDS,
    TokenAuthError,
    current_kid,
    load_jwt_keys,
    mint_auditor_token,
    secrets_file_path,
)


def _resolve_secret_and_kid(
    *,
    sqlite_path: Path,
    kid: Optional[str] = None,
) -> tuple[str, str]:
    secrets_path = secrets_file_path(sqlite_path)
    keys = load_jwt_keys(secrets_path=secrets_path)
    if not keys:
        raise TokenAuthError(
            "No JWT signing keys configured. Set WAGERLY_JWT_KEYS or "
            f"jwt_keys in {secrets_path.name}."
        )
    use_kid = current_kid(keys, preferred=kid)
    if not use_kid or use_kid not in keys:
        raise TokenAuthError("Unable to select a JWT signing kid")
    return keys[use_kid], use_kid


def mint_auditor_jwt_for_engine(
    *,
    sqlite_path: Optional[Path] = None,
    kid: Optional[str] = None,
    ttl_seconds: int = AUDITOR_TOKEN_TTL_SECONDS,
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
) -> str:
    """
    Mint an owner-scoped auditor JWT using the engine's signing keys.

    Does not log the token. Caller must print/pipe it carefully.
    """
    settings = load_settings() if sqlite_path is None else None
    db = Path(sqlite_path) if sqlite_path is not None else settings.sqlite_path
    secret, use_kid = _resolve_secret_and_kid(sqlite_path=db, kid=kid)
    iss = (issuer or os.environ.get("WAGERLY_JWT_ISSUER") or "wagerly").strip()
    aud = (
        audience or os.environ.get("WAGERLY_JWT_AUDIENCE") or "tt-elite-engine"
    ).strip()
    return mint_auditor_token(
        secret=secret,
        kid=use_kid,
        issuer=iss,
        audience=aud,
        ttl_seconds=ttl_seconds,
        customer_id=OWNER_CUSTOMER_ID,
    )


def main(argv: Optional[list[str]] = None, *, stdout: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tt_elite_bot.auditor_token",
        description=(
            "Mint a single-use auditor JWT (5-minute TTL, owner scope). "
            "Writes the raw token to stdout only — never to logs or disk."
        ),
    )
    parser.add_argument(
        "--sqlite-path",
        type=Path,
        default=None,
        help="SQLite path used to locate .tt_elite_secrets.json (default: settings)",
    )
    parser.add_argument(
        "--kid",
        default=None,
        help="Signing key id (default: WAGERLY_JWT_KID or first key)",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=AUDITOR_TOKEN_TTL_SECONDS,
        help=f"Token lifetime (max {AUDITOR_TOKEN_TTL_SECONDS})",
    )
    args = parser.parse_args(argv)
    try:
        token = mint_auditor_jwt_for_engine(
            sqlite_path=args.sqlite_path,
            kid=args.kid,
            ttl_seconds=args.ttl_seconds,
        )
    except TokenAuthError as exc:
        # Errors go to stderr; never echo partial tokens.
        print(f"auditor_token: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        print(f"auditor_token: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    # Raw token only — no trailing metadata, no logging.
    stdout.write(token)
    if not token.endswith("\n"):
        stdout.write("\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
