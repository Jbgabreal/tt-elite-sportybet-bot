# Authentication & admin (Wagerly bridge)

## Overview

The engine accepts short-lived HS256 JWTs from Wagerly’s authenticated backend
and local owner bearer tokens for the single-PC dashboard.

JWT claims required: `iss`, `aud`, `customer_id`, `role`, `exp`, `iat`, `jti`.

- **Only HS256** is supported (symmetric HMAC). Other algorithms are rejected.
- `customer_id` in body/query/headers is **never** trusted for auth.
- Expired, malformed, forged, wrong-issuer, wrong-audience, over-long lifetime,
  and replayed (`jti`) tokens are rejected with **401**.
- Scope violations return **403**.
- Admin role (`role=admin`) unlocks `/api/admin/*` only.

### Token lifetime

`exp − iat` must not exceed `WAGERLY_JWT_MAX_TTL_SECONDS` (default **900** =
15 minutes). A token minted with a 10-year `exp` is rejected even if not yet
expired.

### `jti` replay (single-use)

Each `jti` is **single-use**. Wagerly must mint **one fresh token per HTTP
request** to the engine (do not reuse a JWT across calls).

The replay cache is **in-process memory** and is lost on dashboard restart.
That is acceptable only because tokens are short-lived (≤15 minutes by
default): after a restart, a stolen pre-restart token is either expired or
within the short TTL window. Do not raise the max TTL without revisiting this
assumption.

## Owner localhost fallback

`ALLOW_LOCALHOST_OWNER_FALLBACK` (default **true**) keeps the current owner
install behaviour:

- Dashboard HTML on localhost injects the owner bearer token.
- Unauthenticated localhost GETs of `/api/status`, `/api/summary`, `/api/history`
  (and a few other read paths) still return 200 as owner.
- Writes still require a bearer token.

Set `ALLOW_LOCALHOST_OWNER_FALLBACK=0` only when you intentionally tighten
local access.

## Secrets (never commit)

| Secret | Where |
|--------|--------|
| Owner API bearer | `.tt_elite_auth.json` next to the SQLite DB (gitignored, mode 0600) |
| JWT signing keys | env `WAGERLY_JWT_KEYS` **or** `.tt_elite_secrets.json` (`jwt_keys`) |

Env examples (do not put real values in git):

```text
WAGERLY_JWT_KEYS={"k1":"<current-hmac-secret>","k0":"<previous-hmac-secret>"}
WAGERLY_JWT_KID=k1
WAGERLY_JWT_ISSUER=wagerly
WAGERLY_JWT_AUDIENCE=tt-elite-engine
WAGERLY_JWT_MAX_TTL_SECONDS=900
ALLOW_LOCALHOST_OWNER_FALLBACK=1
```

`.tt_elite_secrets.json` shape:

```json
{
  "jwt_keys": {
    "k1": "<current-hmac-secret>",
    "k0": "<previous-hmac-secret>"
  }
}
```

If `.tt_elite_auth.json` is unreadable or malformed, the engine **fails loudly**
and does **not** silently recreate it. Restore a backup or delete the file on
purpose after rotating the owner token.

## Key rotation procedure

1. Generate a new HMAC secret; add it under a new `kid` (e.g. `k2`) in
   `WAGERLY_JWT_KEYS` / `.tt_elite_secrets.json` **alongside** the current key.
2. Point Wagerly minting at the new kid (`WAGERLY_JWT_KID=k2`). Keep the old kid
   so in-flight tokens still verify.
3. Wait until all tokens signed with the old kid have expired (TTL + clock skew).
4. Remove the old kid from the key map.
5. Restart the dashboard process so it reloads keys from env/file.

Never log or commit signing secrets. API responses and logs run through a
recursive redactor (tokens, cookies, passwords, profile paths).

## Customer lifecycle

States: `pending`, `active`, `paused`, `disconnected`, `disabled`.

A new customer stays non-active until connection, stake review, Guard review,
and explicit admin activation. Only `active` may place bets (dashboard **and**
CLI `Runner` live paths, alongside the fail-closed balance guard).

On first migrate, the owner row is seeded as `active` if missing so the current
install is unchanged. An **explicit admin pause of the owner sticks** — later
ledger opens do not force the owner back to `active`.

The lifecycle migration takes a timestamped
`*.backup-lifecycle-YYYYMMDD-HHMMSS` copy before creating the `customers`
table (including when #48 isolation was already applied). Re-running an
already-applied migration does not back up again.

## Admin API (no secrets)

- `GET /api/admin/customers` — connection status (no passwords/cookies/paths)
- `GET /api/admin/customers/{id}`
- `POST /api/admin/customers/{id}/pause` — pause automation (including owner)
- `GET /api/admin/audit` — audit events (payloads redacted)

Every admin action writes an `audit_events` row.

## Owner post-merge steps

None required for the current single-owner Windows install: localhost fallback
defaults ON, owner is seeded `active` when missing, and existing
`.tt_elite_auth.json` / `.browser_profile` are unchanged.

Install dependency note: `PyJWT>=2.7.0` is in both `pyproject.toml` and
`requirements.txt` — run `pip install -r requirements.txt` (or reinstall the
package) so Windows does not hit `No module named jwt`.

Optional later (before a second real customer):

1. Configure `WAGERLY_JWT_KEYS` (or `.tt_elite_secrets.json`) on the PC.
2. Keep `ALLOW_LOCALHOST_OWNER_FALLBACK=1` until remote customer access is ready.
3. Ensure Wagerly mints one HS256 token per request with TTL ≤ 15 minutes.
