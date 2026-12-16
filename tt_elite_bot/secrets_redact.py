"""Recursive secret redaction for API payloads and log-safe dumps."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

# Key substrings (case-insensitive) that mark secret-bearing fields.
_SECRET_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "set-cookie",
    "api_key",
    "apikey",
    "private_key",
    "signing_key",
    "bearer",
    "credential",
    "user_data_dir",
    "browser_profile",
    "profile_path",
    "profile_dir",
    "session_storage",
)

_REDACTED = "[REDACTED]"


def _key_is_secret(key: object) -> bool:
    text = str(key or "").strip().lower().replace("-", "_")
    if not text:
        return False
    return any(frag in text for frag in _SECRET_KEY_FRAGMENTS)


def redact_secrets(value: Any, *, _depth: int = 0) -> Any:
    """
    Return a deep copy of ``value`` with secret-looking keys/values scrubbed.

    Dicts: redact values whose keys look secret.
    Strings: leave alone unless they are nested under a secret key
    (callers pass the whole payload; leaf strings are not sniffed for tokens
    to avoid false positives on booking codes).
    """
    if _depth > 40:
        return _REDACTED
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            if _key_is_secret(k):
                out[k] = _REDACTED
            else:
                out[k] = redact_secrets(v, _depth=_depth + 1)
        return out
    if isinstance(value, list):
        return [redact_secrets(v, _depth=_depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(v, _depth=_depth + 1) for v in value)
    if isinstance(value, set):
        return {redact_secrets(v, _depth=_depth + 1) for v in value}
    return value


def payload_contains_secret(
    payload: object,
    *,
    known_secrets: Sequence[str] | None = None,
) -> bool:
    """
    True if ``payload`` still exposes a known secret value or unredacted
    secret-looking key after (or without) redaction.
    """
    secrets = [s for s in (known_secrets or []) if isinstance(s, str) and s.strip()]
    blob = str(payload)
    for s in secrets:
        if s and s in blob:
            return True
    # Walk structure for unredacted secret keys with non-redacted values.
    return _walk_has_leak(payload)


def _walk_has_leak(value: Any, *, _depth: int = 0) -> bool:
    if _depth > 40:
        return False
    if isinstance(value, Mapping):
        for k, v in value.items():
            if _key_is_secret(k):
                if v is not None and str(v) not in {"", _REDACTED}:
                    return True
            elif _walk_has_leak(v, _depth=_depth + 1):
                return True
        return False
    if isinstance(value, (list, tuple, set)):
        return any(_walk_has_leak(v, _depth=_depth + 1) for v in value)
    return False


def refuse_secret_leak(
    payload: object,
    *,
    known_secrets: Sequence[str] | None = None,
) -> None:
    """Raise ValueError if payload would leak secrets (caller maps to HTTP 500)."""
    redacted = redact_secrets(payload)
    if payload_contains_secret(redacted, known_secrets=known_secrets):
        raise ValueError("Refusing to leak secrets")
    # Also check raw known secret substrings against original dump.
    blob = str(payload)
    for s in known_secrets or ():
        if isinstance(s, str) and s.strip() and s in blob:
            raise ValueError("Refusing to leak secrets")
