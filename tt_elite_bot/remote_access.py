"""
Remote vs local request classification and tunnel hardening helpers.

Fail closed: any ambiguity (proxy headers, non-loopback Host/client, missing
client) is treated as remote. Localhost owner fallback and owner-token HTML
inject must never apply to remote traffic (e.g. ngrok → 127.0.0.1).
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Iterable, Optional

from fastapi import Request

# Loopback client hosts (TCP peer / TestClient).
_LOCAL_CLIENT_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

# Host header hostnames that may be treated as local (port stripped separately).
# ``testserver`` is Starlette TestClient's default Host when base_url is unset;
# only accepted as local when the peer is also ``testclient`` and no proxy headers.
_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_TESTCLIENT_HOSTNAMES = frozenset({"testserver"})

_FORWARDING_HEADERS = frozenset(
    {
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-forwarded-port",
        "x-real-ip",
        "forwarded",
        "via",
    }
)

# Default remote allowlist: Wagerly ``src/server/engine/*client*.ts`` routes
# plus customer pause (POST /api/lifecycle/pause) and admin pause.
# Paths that do not exist yet 404 after allowlist — that is intentional.
DEFAULT_REMOTE_ALLOWLIST: tuple[tuple[str, str], ...] = (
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
    ("POST", "/api/lifecycle/pause"),
    ("GET", "/api/admin/customers/{id}/lifecycle"),
    ("HEAD", "/api/admin/customers/{id}/lifecycle"),
    ("POST", "/api/admin/customers/{id}/reviews"),
    ("POST", "/api/admin/customers/{id}/activate"),
    ("POST", "/api/admin/customers/{id}/pause"),
    # D10 live SportyBet connection (customer JWT, non-owner only).
    ("GET", "/api/connection"),
    ("HEAD", "/api/connection"),
    ("POST", "/api/connection/login"),
    ("POST", "/api/connection/otp"),
    ("POST", "/api/connection/refresh"),
    ("POST", "/api/connection/automation"),
    ("POST", "/api/connection/disconnect"),
    # Customer notifications (read-only, customer JWT, own rows only).
    ("GET", "/api/connection/notifications"),
    ("HEAD", "/api/connection/notifications"),
)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def has_proxy_or_tunnel_headers(request: Request) -> bool:
    """True when forwarding/proxy or ngrok-* headers are present (non-empty)."""
    for name, value in request.headers.items():
        lname = name.lower()
        if not str(value or "").strip():
            continue
        if lname in _FORWARDING_HEADERS or lname.startswith("ngrok-"):
            return True
    return False


def host_header_hostname(request: Request) -> str:
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return ""
    # Strip port; IPv6 Host is ``[::1]:8000``.
    if host.startswith("["):
        end = host.find("]")
        if end > 0:
            return host[: end + 1]
        return host
    return host.split(":", 1)[0]


def client_host(request: Request) -> str:
    return ((request.client.host if request.client else "") or "").strip().lower()


def is_remote_request(request: Request) -> bool:
    """
    Classify request as remote (fail closed).

    Remote when any of:
    - forwarding / proxy / ``ngrok-*`` header is present
    - Host is not exactly ``127.0.0.1`` / ``localhost`` (optional ``:port``)
    - client IP is not loopback

    Starlette TestClient (``testclient`` + Host ``testserver``) with no proxy
    headers is treated as local so unit tests keep the owner-install path.
    """
    if has_proxy_or_tunnel_headers(request):
        return True

    hostname = host_header_hostname(request)
    peer = client_host(request)

    if peer not in _LOCAL_CLIENT_HOSTS:
        # Missing or non-loopback peer → remote.
        return True

    if not hostname:
        # No Host + loopback peer: treat as local (direct bind).
        return False

    if hostname in _LOCAL_HOSTNAMES:
        return False

    if peer == "testclient" and hostname in _TESTCLIENT_HOSTNAMES:
        return False

    return True


def _normalize_path(path: str) -> str:
    p = (path or "").strip() or "/"
    if len(p) > 1 and p.endswith("/"):
        p = p.rstrip("/")
    return p


def _pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """
    Convert allowlist pattern to regex.

    ``{id}`` and ``*`` match one customer-id-like path segment.
    """
    parts: list[str] = []
    for seg in _normalize_path(pattern).split("/"):
        if seg in {"{id}", "*"}:
            parts.append(r"[A-Za-z0-9_.:-]+")
        else:
            parts.append(re.escape(seg))
    return re.compile("^" + "/".join(parts) + "$")


def parse_remote_allowlist(
    raw: Optional[str] = None,
) -> frozenset[tuple[str, re.Pattern[str]]]:
    """
    Parse ``TT_ELITE_REMOTE_PATH_ALLOWLIST``.

    Format: comma-separated ``METHOD path`` entries, e.g.
    ``GET /api/lifecycle,POST /api/lifecycle/pause,GET /api/admin/customers/*/lifecycle``.

    Empty / unset → built-in Wagerly default.
    """
    text = raw if raw is not None else os.environ.get("TT_ELITE_REMOTE_PATH_ALLOWLIST")
    entries: list[tuple[str, str]]
    if text is None or str(text).strip() == "":
        entries = list(DEFAULT_REMOTE_ALLOWLIST)
    else:
        entries = []
        for chunk in str(text).split(","):
            item = chunk.strip()
            if not item:
                continue
            if " " in item:
                method, path = item.split(None, 1)
            elif ":" in item and not item.startswith("/"):
                # Also accept METHOD:/path
                method, path = item.split(":", 1)
            else:
                method, path = "GET", item
            entries.append((method.strip().upper(), path.strip()))

    compiled: set[tuple[str, re.Pattern[str]]] = set()
    for method, path in entries:
        compiled.add((method.upper(), _pattern_to_regex(path)))
    return frozenset(compiled)


def remote_path_allowed(
    method: str,
    path: str,
    allowlist: Optional[Iterable[tuple[str, re.Pattern[str]]]] = None,
) -> bool:
    """True when remote traffic may hit ``method`` + ``path``."""
    m = (method or "GET").upper()
    p = _normalize_path(path)
    rules = allowlist if allowlist is not None else parse_remote_allowlist()
    for rule_method, rule_re in rules:
        if rule_method != m:
            continue
        if rule_re.match(p):
            return True
    return False


def default_allowlist_summary() -> list[str]:
    """Human-readable default allowlist lines for docs/tests."""
    return [f"{m} {p}" for m, p in DEFAULT_REMOTE_ALLOWLIST]


class RemoteRateLimiter:
    """
    Simple per-IP fixed window limiter for remote requests.

    ``TT_ELITE_REMOTE_RATE_LIMIT_PER_MINUTE`` (default 120; ``0`` disables).
    """

    def __init__(self, *, limit_per_minute: Optional[int] = None) -> None:
        if limit_per_minute is None:
            limit_per_minute = _env_int("TT_ELITE_REMOTE_RATE_LIMIT_PER_MINUTE", 120)
        self.limit = max(0, int(limit_per_minute))
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}  # ip -> (window_start, count)

    def allow(self, ip: str) -> bool:
        if self.limit <= 0:
            return True
        key = (ip or "unknown").strip() or "unknown"
        now = int(time.time())
        window = now - (now % 60)
        with self._lock:
            start, count = self._windows.get(key, (window, 0))
            if start != window:
                start, count = window, 0
            count += 1
            self._windows[key] = (start, count)
            # Opportunistic prune when map grows.
            if len(self._windows) > 10_000:
                stale = [k for k, (w, _) in self._windows.items() if w < window - 120]
                for k in stale[:5000]:
                    self._windows.pop(k, None)
            return count <= self.limit


def rate_limit_client_key(request: Request) -> str:
    """Prefer first X-Forwarded-For hop when present; else peer host."""
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",", 1)[0].strip() or client_host(request) or "unknown"
    return client_host(request) or "unknown"
