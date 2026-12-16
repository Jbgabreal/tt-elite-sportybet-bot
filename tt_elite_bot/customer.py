"""
Customer identity, safe profile paths, and isolation helpers.

Owner (``customer_id="owner"``) keeps the existing ``Settings.user_data_dir``
browser profile path unchanged so a live SportyBet session is not logged out.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

OWNER_CUSTOMER_ID = "owner"

# Strict id: letters, digits, underscore, hyphen; 1–64 chars; no path chars.
_CUSTOMER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class CustomerIdentityError(ValueError):
    """Missing, invalid, or mismatched customer identity."""


def validate_customer_id(customer_id: object) -> str:
    """
    Return a normalised customer id or raise ``CustomerIdentityError``.

    Rejects empty, path traversal (``..``, ``/``, ``\\``), and unsafe chars.
    """
    if customer_id is None:
        raise CustomerIdentityError("missing customer_id")
    text = str(customer_id).strip()
    if not text:
        raise CustomerIdentityError("missing customer_id")
    if any(ch in text for ch in ("/", "\\", "\0")) or ".." in text:
        raise CustomerIdentityError("invalid customer_id")
    if not _CUSTOMER_ID_RE.match(text):
        raise CustomerIdentityError("invalid customer_id")
    return text


def is_owner(customer_id: object) -> bool:
    try:
        return validate_customer_id(customer_id) == OWNER_CUSTOMER_ID
    except CustomerIdentityError:
        return False


def browser_profile_dir(
    *,
    customer_id: str,
    owner_user_data_dir: Path | str,
) -> Path:
    """
    Persistent Chromium profile directory for ``customer_id``.

    Owner → exact existing ``owner_user_data_dir`` (never moved/renamed).
    Others → sibling ``{parent}/.browser_profile_{safe_id}`` (no shared cookies).
    """
    cid = validate_customer_id(customer_id)
    owner_dir = Path(owner_user_data_dir)
    if cid == OWNER_CUSTOMER_ID:
        return owner_dir
    parent = owner_dir.parent if owner_dir.parent.as_posix() not in {"", "."} else Path(".")
    return (parent / f".browser_profile_{cid}").resolve()


def assert_customer_scope(
    authenticated_id: str,
    claimed_id: Optional[object] = None,
) -> str:
    """
    Ensure request scope matches authenticated customer.

    ``claimed_id`` from body/query is ignored when None/empty; when present it
    must equal the authenticated id (spoof rejection).
    """
    auth = validate_customer_id(authenticated_id)
    if claimed_id is None or str(claimed_id).strip() == "":
        return auth
    claimed = validate_customer_id(claimed_id)
    if claimed != auth:
        raise CustomerIdentityError(
            "customer_id mismatch: body/query must not override auth scope"
        )
    return auth
