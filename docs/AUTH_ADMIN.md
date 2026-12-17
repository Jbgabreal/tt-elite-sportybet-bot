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
- Auditor role (`role=auditor`) is a tightly scoped local mint for the
  scheduled settle/read routine (owner data only). See **Auditor token**
  below.

### Token lifetime

`exp − iat` must not exceed `WAGERLY_JWT_MAX_TTL_SECONDS` (default **900** =
15 minutes). A token minted with a 10-year `exp` is rejected even if not yet
expired.

### `jti` replay (single-use)

Each `jti` is **single-use**. Wagerly (and the auditor CLI) must mint **one
fresh token per HTTP request** to the engine (do not reuse a JWT across calls).

The replay cache is **in-process memory** and is lost on dashboard restart.
After a restart, a previously used `jti` can succeed again until the token
expires within its TTL (same #49 trade-off). That is acceptable only because
tokens are short-lived (customer/admin ≤15 minutes by default; auditor ≤5
minutes). Do not raise the max TTL without revisiting this assumption.

## Owner localhost fallback

`ALLOW_LOCALHOST_OWNER_FALLBACK` (default **true**) keeps the current owner
install behaviour:

- Dashboard HTML on localhost (`GET /`) embeds the owner bearer token for
  `dashboard.js` writes, regardless of any other bearer presented — this
  predates the auditor role and is separate from `/api/*` auth.
- Unauthenticated localhost GETs of `/api/status`, `/api/summary`, `/api/history`
  (and a few other read paths) still return 200 as owner.
- Writes still require a bearer token.

Set `ALLOW_LOCALHOST_OWNER_FALLBACK=0` only when you intentionally tighten
local access.

## Remote / ngrok tunnel hardening

Traffic that reaches the engine through a tunnel or reverse proxy is classified
as **remote** (fail closed). Classification marks a request remote when any of:

1. A forwarding/proxy header is present (`X-Forwarded-*`, `X-Real-IP`,
   `Forwarded`, `Via`, or any `ngrok-*` header), **or**
2. The `Host` header hostname is not exactly `127.0.0.1` or `localhost`
   (optional `:port`), **or**
3. The TCP client address is not loopback.

For **remote** requests the engine:

- Never applies localhost owner GET fallback (even if
  `ALLOW_LOCALHOST_OWNER_FALLBACK=1`).
- Never embeds the owner bearer into `GET /` HTML (static JS has no token).
- Rejects opaque owner/dashboard bearer tokens with **403**.
- Rejects auditor JWTs with **403**.
- Accepts only Wagerly **customer** / **admin** JWTs on the remote path allowlist.
- Returns **404** for `/api/*` paths outside the allowlist.
- Optionally rate-limits per client IP (`TT_ELITE_REMOTE_RATE_LIMIT_PER_MINUTE`,
  default **120**; `0` disables).

### Default remote allowlist

Derived from Wagerly `src/server/engine/client.ts` + `admin-client.ts`, plus
customer pause (`POST /api/lifecycle/pause`) and admin pause. Paths that are
not implemented yet still belong on the allowlist — they 404 after the gate
until the matching endpoint lands.

| Method | Path |
|--------|------|
| GET/HEAD | `/api/status` |
| GET/HEAD | `/api/summary` |
| GET/HEAD | `/api/history` |
| GET/HEAD | `/api/activity` |
| GET/HEAD | `/api/lifecycle` |
| POST | `/api/lifecycle/pause` |
| GET/HEAD | `/api/admin/customers/{id}/lifecycle` |
| POST | `/api/admin/customers/{id}/reviews` |
| POST | `/api/admin/customers/{id}/activate` |
| POST | `/api/admin/customers/{id}/pause` |

Override with `TT_ELITE_REMOTE_PATH_ALLOWLIST` (comma-separated
`METHOD path`, `{id}` / `*` = one path segment):

```text
TT_ELITE_REMOTE_PATH_ALLOWLIST=GET /api/lifecycle,POST /api/lifecycle/pause,GET /api/admin/customers/*/lifecycle
```

Empty / unset → built-in default above. Local (non-remote) behaviour is
unchanged by this allowlist.

### Windows ngrok (static domain) + traffic policy

Keep the dashboard bound to loopback. Example static-domain forward:

```bat
ngrok http --url=YOUR_STATIC_DOMAIN.ngrok-free.app 127.0.0.1:8000 --traffic-policy-file=docs/examples/ngrok-traffic-policy.yml
```

The sample policy (`docs/examples/ngrok-traffic-policy.yml`) denies obvious
browser dashboard probes at the edge; the engine still enforces JWT + allowlist
for any request that reaches it. Prefer Wagerly server-side calls with
customer/admin JWTs over opening the HTML dashboard through the tunnel.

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
# Optional remote-tunnel overrides (empty allowlist env = built-in Wagerly default)
# TT_ELITE_REMOTE_PATH_ALLOWLIST=
TT_ELITE_REMOTE_RATE_LIMIT_PER_MINUTE=120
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

## Auditor token (scheduled settle / reads)

Local CLI mint for Bukola’s PC audit routine. Uses the **same** engine HMAC
keys (`WAGERLY_JWT_KEYS` / `.tt_elite_secrets.json`). Does **not** reopen any
unauthenticated route.

| Claim | Value |
|---|---|
| `role` | `auditor` |
| `customer_id` | `owner` only |
| TTL | **5 minutes** (`exp − iat` ≤ 300) — enforced at **mint and verify** |
| `jti` | unique per mint; **single-use** (replay → 401) |

### Allowed endpoints

| Method | Path |
|---|---|
| GET | `/api/status`, `/api/summary`, `/api/history`, `/api/activity`, `/api/lifecycle`, `/api/leg-stats` |
| POST | `/api/outcomes/settle` |

Everything else (placement, scans, settings, kill switch, admin, activation,
admin pause, customer self-pause, reviews, ticket settle, telegram,
login/refresh) → **403**.

`POST /api/outcomes/settle` behaves like the owner settle path (fail-closed;
no placement). An audit event `auditor.outcomes_settle` records
`actor=auditor` and the `jti` — never the raw JWT.

### Mint CLI

```bat
python -m tt_elite_bot.auditor_token
```

Writes the raw JWT to **stdout only** (never logs it, never writes it to disk
or the activity log). Errors go to stderr.

### Windows `curl.exe` sequence (no temp file; one fresh token per request)

`jti` is single-use — mint again for every HTTP call. Run these from the
**repo folder**: settings load `.env` and default `data/` relative to the
current working directory (`config.py`).

In a `.bat` file use `%%A`. At an interactive `cmd.exe` prompt use `%A`.
From PowerShell wrap the whole line in `cmd /c "..."`.

Settle (`.bat`):

```bat
cd /d C:\path\to\tt-elite-sportybet-bot
for /f "usebackq delims=" %%A in (`".venv\Scripts\python.exe" -m tt_elite_bot.auditor_token`) do @curl.exe -sS -X POST "http://127.0.0.1:8000/api/outcomes/settle" -H "Authorization: Bearer %%A"
```

GET read (`.bat`):

```bat
cd /d C:\path\to\tt-elite-sportybet-bot
for /f "usebackq delims=" %%A in (`".venv\Scripts\python.exe" -m tt_elite_bot.auditor_token`) do @curl.exe -sS "http://127.0.0.1:8000/api/status" -H "Authorization: Bearer %%A"
```

Interactive `cmd.exe` (single `%`):

```bat
cd /d C:\path\to\tt-elite-sportybet-bot
for /f "usebackq delims=" %A in (`".venv\Scripts\python.exe" -m tt_elite_bot.auditor_token`) do @curl.exe -sS -X POST "http://127.0.0.1:8000/api/outcomes/settle" -H "Authorization: Bearer %A"
```

Localhost owner GET fallback is **unchanged** (still no bearer for those GETs).
Settle still requires a bearer — the auditor JWT is the supported path for the
scheduled job.

**Notes (pre-existing / same as #49):** the `jti` replay cache is **in-process
memory**, so after a dashboard restart a replayed token can succeed until it
expires within its TTL. Also, `GET /` on localhost embeds the owner dashboard
bearer in HTML regardless of any auditor/customer bearer — that predates this
PR and is separate from `/api/*` auth.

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

### Wagerly sync enum (`sync_state`)

| `sync_state` | Meaning |
|---|---|
| `connection_pending` | Not connected yet (`connection_ready=false`) |
| `connected_paused` | Connected but not live (`paused` / `pending` with connection) |
| `connected_active` | Connected and `active` |
| `disconnected` | Explicit disconnect |
| `disabled` | Admin/system disabled |
| `data_unavailable` | Lifecycle row missing / unreadable |

`connection_state` is the coarse twin: `pending` \| `connected` \| `disconnected`
\| `disabled` \| `unavailable`.

### `placement_allowed` (lifecycle response)

Shares `DashboardService.evaluate_placement_allowed` with live place /
auto-place. `false` unless **all** of these hold:

1. Lifecycle state is `active` with connection + stake + Guard + admin flags set
   (missing customer row → fail closed).
2. Live dual-confirm: `execution_mode=live` and `live_confirmed`.
3. Kill switch / 5R halt is not active.
4. No persisted fail-closed balance placement block (`#45`).
5. A readable balance observation exists and freshness is **`fresh`**
   (`aging` / `stale` / `unavailable` → false; never refreshes SportyBet).

Reading lifecycle never refreshes SportyBet or places a bet. Remaining
differences vs every place-path check are listed in
`docs/architecture/API_CONTRACT.md`.

## Customer lifecycle API

### `GET /api/lifecycle`

- **Auth:** Bearer JWT/local token (or localhost owner GET fallback).
- **Scope:** token `customer_id` only — never body/query/header selection.
- **401** missing/invalid token (non-fallback). **403** scope spoof.

Example (abbreviated):

```json
{
  "customer_id": "cust_a",
  "lifecycle_state": "pending",
  "sync_state": "connection_pending",
  "connection_state": "pending",
  "placement_allowed": false,
  "placement_block_reason": "customer lifecycle state 'pending' blocks placement",
  "pause_reason": null,
  "last_state_change_at": "2026-12-17T00:00:00+00:00",
  "balance_observed_at": null,
  "balance_freshness": "unavailable",
  "last_successful_engine_read_at": null,
  "connection_ready": false,
  "stake_reviewed": false,
  "guard_reviewed": false,
  "admin_activated": false
}
```

### `POST /api/lifecycle/pause`

Customer self-pause (Wagerly app contract). Same lifecycle transition as
admin `POST /api/admin/customers/{id}/pause` (`state=paused`,
`admin_activated` cleared → `placement_allowed` false).

- **Auth:** Wagerly customer JWT (`role=customer`), owner bearer, or an admin
  JWT acting on **its own** `customer_id` claim. Auditor → **403**.
- **Scope:** token `customer_id` only — body / query / header `customer_id`
  is never trusted (query/header mismatch → 403; body field ignored).
- **Body:** `{ "confirm": true, "reason": optional string ≤200 chars,
  sanitised }`. Without `confirm=true` → **400**, no state change.
- **Idempotent:** already `paused` / `disabled` / `disconnected` → **200**
  with current snapshot; does not rewrite state or reactivate.
- **Response:** same shape as `GET /api/lifecycle` plus `audit_reference`
  (audit event id). Audit: `actor=customer`, `customer_id`, `jti` when
  present — never the raw token.
- **No customer resume / activate.** Resume stays admin-only:
  `POST /api/admin/customers/{id}/activate` with `confirm=true`.
- Auto-scan may keep running for a paused customer; live placement paths
  re-read lifecycle from the DB before each ticket and place nothing.

## Admin API (no secrets)

- `GET /api/admin/customers` — connection status (no passwords/cookies/paths)
- `GET /api/admin/customers/{id}`
- `GET /api/admin/customers/{id}/lifecycle` — full lifecycle snapshot
- `POST /api/admin/customers/{id}/reviews` — set `connection_ready` /
  `stake_reviewed` / `guard_reviewed` (body; at least one flag required).
  Does **not** set `admin_activated`.
- `POST /api/admin/customers/{id}/activate` — body `{ "confirm": true }`.
  Requires connection + stake + Guard reviews. Rejects with stable codes:
  `CONFIRM_REQUIRED`, `CONNECTION_INCOMPLETE`, `STAKE_NOT_REVIEWED`,
  `GUARD_NOT_REVIEWED`, `DISABLED`, `DISCONNECTED`, `ALREADY_ACTIVE`.
  **Never** starts a scan or places a bet.
- `POST /api/admin/customers/{id}/pause` — pause any customer (including
  owner). Prefer this for admins acting on others; self-pause uses
  `/api/lifecycle/pause`.
- `GET /api/admin/audit` — audit events (payloads redacted)

Every admin action writes an `audit_events` row (activation attempts include
actor, target, prerequisites, and `outcome` = `activated` \| `rejected`).

Local owner bearer tokens are **never** admin — use a JWT with `role=admin`.

## Owner post-merge steps

None required for the current single-owner Windows install: localhost fallback
defaults ON, owner is seeded `active` when missing, and existing
`.tt_elite_auth.json` / `.browser_profile` are unchanged.

Install dependency note: `PyJWT>=2.7.0` is in both `pyproject.toml` and
`requirements.txt` — run `pip install -r requirements.txt` (or reinstall the
package) so Windows does not hit `No module named jwt`.

### Wagerly follow-ups (consume these endpoints)

1. Mint one fresh HS256 JWT per request (≤15 min TTL; single-use `jti`).
2. Poll `GET /api/lifecycle` (customer token) for `sync_state` +
   `placement_allowed` instead of inventing connection UX from balance alone.
3. Admin UI: set reviews via `/reviews`, then `/activate` with `confirm=true`.
4. Map activation `rejection_code` values to operator copy.
5. Do **not** send `customer_id` in body/query to select another tenant.

### Before the first additional live customer

1. Configure `WAGERLY_JWT_KEYS` (or `.tt_elite_secrets.json`) on the PC.
2. Keep `ALLOW_LOCALHOST_OWNER_FALLBACK=1` until remote customer access is ready.
3. Provision the customer row, complete connection + reviews, activate via admin.
4. Confirm non-owner isolation tests pass against the deployed build.
5. Still do **not** connect a second live SportyBet profile until Wagerly and
   ops explicitly schedule that cutover.

## Live SportyBet connection for Wagerly customers (D10 / Wagerly D-084)

For **non-owner** customers only. The owner keeps the manual `--login` flow and `.browser_profile`.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/connection` | Status snapshot. Never opens a browser. |
| POST | `/api/connection/login` | Body `{phone, password}`. Returns `signed_in` / `otp_required` / `invalid_credentials` / `blocked` / `busy` / `error`. Limited to 5 attempts per 15 min per customer. |
| POST | `/api/connection/otp` | Body `{code}` (4–8 digits). The OTP step expires after 5 min. |
| POST | `/api/connection/refresh` | Re-reads the balance in the customer's own profile. |
| POST | `/api/connection/automation` | Body `{auto_scan_enabled, stake_pct 0.005–0.10, interval_minutes ≥10, live, live_confirm_phrase}`. Clears `stake_reviewed`, so an admin must re-review. |
| POST | `/api/connection/disconnect` | Body `{confirm:true, forget_session?}`. Stops automation, sets the state to `disconnected`, and optionally deletes only `.browser_profile_{cid}`. |

Rules:
- **Auth:** Wagerly customer JWT only. Owner, admin, auditor, opaque bearer and localhost fallback all get 403/401.
- **Secrets:** the phone, password and code are never logged, persisted, audited or returned.
- **Login worker:** one per customer, on a dedicated thread. It holds that customer's browser lock and Chromium profile until it signs in, fails, or the OTP step expires.
- **Signing in** sets `connection_ready`. Placement still needs admin `/reviews` + `/activate`, live dual-confirm and a fresh balance.
- **Auto-scan:** each connected customer gets their own thread, `tt-auto-scan-{cid}`, resumed on dashboard start. The owner thread is unchanged.
- **Telegram:** non-owner effective settings blank the token, chat and forward ids, so customer activity never reaches the owner's chat or group.
- **Selectors:** the login and OTP selectors in `credential_login.py` are heuristic and have not yet been run against live SportyBet. Supervise the first real connection.

### Pause enforcement and login hardening (Wagerly review pt475u)

- **Pause blocks every placement path.** `SportyBetDriver.place_bet` is the lowest common
  placement layer. It calls `placement_gate.lifecycle_placement_block` at the start and
  immediately before each Place/Confirm click, and fails closed: paused, pending,
  disabled, missing or unreadable lifecycle → no click, slip cleared, reason
  `LIFECYCLE_BLOCKED`. A pause during a running scan stops the remaining legs.
- **Start + poll login.** `POST /api/connection/login` and `/otp` wait at most 10 s and may
  return `login_in_progress`; poll `GET /api/connection` (`login.last_state`,
  `login.last_detail`). This keeps every Wagerly request well inside the Vercel 60 s cap.
- **Failed login fails closed.** `invalid_credentials`, `blocked`, `error`, `otp_expired` and
  `cancelled` clear the pending OTP and set the customer `disconnected` with placement
  blocked; a later successful login (plus admin activation and the customer's live
  confirmation) is required before real bets.
- **No credential echo.** Phone, password and SMS codes are never logged, persisted,
  audited or returned, including in 422 validation errors (field names only).
