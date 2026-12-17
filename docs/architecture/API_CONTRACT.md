# API contract — customer-isolated dashboard + `/api/summary`

**Compatibility marker:** `customer_v1`  
**Headers (all `/api/*`):**

| Header | Value |
|---|---|
| `X-TT-Elite-API-Compatibility` | `customer_v1` |
| `X-TT-Elite-API-Legacy` | `0` for `/api/summary`; `1` for other `/api/*` routes |
| `X-TT-Elite-Customer` | Authenticated `customer_id` when resolved |

Owner localhost **GET** `/api/status`, `/api/summary`, `/api/history` (and other listed read routes) may omit a bearer and run as `owner`. **Writes always require** `Authorization: Bearer <token>`. Body/query `customer_id` is never trusted for auth.

**Remote / tunnelled traffic** (proxy/`ngrok-*` headers, non-loopback `Host`, or non-loopback client): no localhost owner fallback; no opaque owner bearer; no auditor JWT; only Wagerly customer/admin JWTs on `TT_ELITE_REMOTE_PATH_ALLOWLIST` (see `docs/AUTH_ADMIN.md`). Non-allowlisted remote `/api/*` → **404**.

**Secrets policy:** Responses must never include credentials, cookies, tokens, passwords, `.env` values, browser profile paths as secret material, or Telegram bot tokens.

---

## `GET /api/summary` (preferred read model)

**Method:** GET only (POST/PUT/PATCH/DELETE → 405).  
**Side effects:** None (read-only; no writes on GET).  
**Auth (today):** localhost GET as `owner` without bearer; otherwise Bearer token.

### Response (`SummaryOut`)

| Field | Type | Notes |
|---|---|---|
| `data_source_at` | string (ISO 8601 UTC Z) | Snapshot build time |
| `session` | object | `status`, `balance_ngn`, `balance_observed_at`, `next_stake_ngn`, `open_bets` (ledger open count), `detail` |
| `balance_ngn` | number \| null | Last readable balance |
| `balance_observed_at` | string \| null | UTC ISO 8601 Z; set only on successful readable reads |
| `balance_freshness` | string | `fresh` \| `aging` \| `stale` \| `unavailable` |
| `balance_age_seconds` | number \| null | Age since `balance_observed_at` |
| `balance_data_label` | string | `observed` (fresh only); `observed_aging` / `observed_stale`; `unavailable`. Never `current` / `verified` when aging/stale/unavailable |
| `open_tickets` | array | Open ledger tickets (summary fields only) |
| `recent_settlements` | array | Recent settled tickets |
| `pnl` | object | `{ actual: {...}, paper: {...} }` — live vs dry-run kept separate |
| `last_history_read_at` | string \| null | Last successful SportyBet Bet History read |
| `reconciliation_pending` | array | Open-bets vs history mismatches (both observations preserved) |
| `customer_id` | string | Current owner id (default `owner`) |
| `api_compatibility` | string | `customer_v1` |
| `site_timezone` | string | Display timezone key |
| `site_timezone_abbr` | string | Abbreviation |

### Freshness bands (configurable)

| State | Default |
|---|---|
| `fresh` | age &lt; 30 minutes |
| `aging` | 30 ≤ age &lt; 60 minutes |
| `stale` | age ≥ 60 minutes |
| `unavailable` | never observed / unparseable timestamp |

Settings: `balance_fresh_minutes`, `balance_stale_minutes`.

### Reconciliation pending item

| Field | Notes |
|---|---|
| `id` | Row id |
| `customer_id` | Tenant |
| `match_tier` | `sportybet_ticket_id` \| `booking_code` \| `composite_key` |
| `sportybet_ticket_id` / `booking_code` / `composite_key` | Match keys |
| `local_ticket_id` | Local ledger id when known |
| `state` | Always `reconciliation_pending` while open |
| `open_bets_status` / `history_status` | Preserved observations |
| `created_at` / `updated_at` | UTC timestamps |

---

## Legacy / development routes (still supported)

| Method | Path | Role |
|---|---|---|
| GET | `/api/status` | Full dashboard status (settings, kill switch, scan, caps) |
| GET/PUT | `/api/settings` | Read/update dashboard + strategy |
| POST | `/api/login` | Open headed login (browser profile) |
| POST | `/api/refresh` | Refresh balance |
| POST | `/api/scan` | Start scan |
| GET | `/api/scan/status` | Scan progress |
| GET | `/api/scan/result` | Last scan result |
| POST | `/api/accas/{acca_id}/place` | Place one ticket |
| POST | `/api/test-single` | Test single placement |
| POST | `/api/kill-switch/reset` | Reset 5R halt |
| POST | `/api/telegram/test` | Telegram smoke |
| GET | `/api/history` | Tickets / scorelines / scans / PnL |
| GET | `/api/leg-stats` | Logged leg statistics |
| POST | `/api/outcomes/settle` | Settlement pass |
| GET | `/api/activity` | Activity log |
| POST | `/api/tickets/{ticket_id}/settle` | Manual settle |
| GET | `/api/lifecycle` | Own lifecycle / sync / placement_allowed |
| POST | `/api/lifecycle/pause` | Customer self-pause (`confirm=true`) |

All of the above send `X-TT-Elite-API-Legacy: 1` except where noted.

---

## Lifecycle & activation (Wagerly)

Auth rules match `docs/AUTH_ADMIN.md`: HS256 JWT (`iss`, `aud`, `customer_id`,
`role`, `iat`, `exp`, `jti`, `kid` header); 15-minute max TTL (auditor mint
uses **5 minutes**); single-use `jti`. `customer_id` is taken **only** from
the token (or admin path `{id}`). Body / query / header never select another
customer. **401** invalid/missing/expired/replayed/wrong-signature token;
**403** wrong scope, non-admin on `/api/admin/*`, or auditor outside its
allowlist.

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/api/lifecycle` | customer (or localhost owner GET) | Own snapshot only |
| POST | `/api/lifecycle/pause` | customer JWT / owner bearer / admin JWT (own claim only) | `{confirm: true, reason?}` → lifecycle snapshot + `audit_reference`; auditor 403; no customer resume |
| GET | `/api/admin/customers/{id}/lifecycle` | admin JWT | Any customer |
| POST | `/api/admin/customers/{id}/reviews` | admin JWT | `{connection_ready?, stake_reviewed?, guard_reviewed?}` |
| POST | `/api/admin/customers/{id}/activate` | admin JWT | `{confirm: true}`; audited; only resume path |
| POST | `/api/admin/customers/{id}/pause` | admin JWT | Blocks placement paths (any customer) |
| GET | `/api/admin/customers` | admin JWT | List connection status |
| GET | `/api/admin/audit` | admin JWT | Redacted audit events |

### Activation rejection codes (`400` detail.rejection_code)

`CONFIRM_REQUIRED` · `CONNECTION_INCOMPLETE` · `STAKE_NOT_REVIEWED` ·
`GUARD_NOT_REVIEWED` · `DISABLED` · `DISCONNECTED` · `ALREADY_ACTIVE`

### `sync_state` mapping

See `docs/AUTH_ADMIN.md` — distinguishes connection pending, connected+paused,
connected+active, disconnected, disabled, and data unavailable.

### `placement_allowed` (shared gate)

`GET /api/lifecycle` and admin lifecycle use
`DashboardService.evaluate_placement_allowed` — the same helper consulted by
live auto-place entry / mid-ticket rechecks (without a SportyBet refresh).

**Included (must all pass):**

| Check | Fail-closed behavior |
|---|---|
| Lifecycle | Missing row, non-`active`, or incomplete activation flags → false |
| Live mode | Requires `execution_mode=live` + `live_confirmed` |
| Kill switch / 5R | Active kill switch → false |
| Balance | Persisted balance block, missing observation, or freshness ≠ `fresh` (`aging` included) → false |

**Not included (still enforced only on the place path):**

- Daily stake / loss caps and profit-target halt (`Guardrails.check_daily_caps` / preflight)
- SportyBet account / daily bet limit fingerprint
- Duplicate locks, open-bet conflicts, kickoff buffer / too-close
- Auto-place infrastructure pause (`auto_place_paused`)
- Driver balance refresh under the browser lock (lifecycle is advisory on
  **cached** freshness only — an aging observation stays false until a
  successful refresh updates the cache)
- Manual dry-run booking-code paths that intentionally skip the live gate

Admin `GET/POST …/customers/{id}` for an unknown id returns **404** (reviews
never insert a pending row; lifecycle GET never returns null-shaped 200).

### Auditor role (`role=auditor`)

Local CLI: `python -m tt_elite_bot.auditor_token` (stdout JWT only). Owner
`customer_id` only. Does not reopen unauthenticated routes.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/status` · `/api/summary` · `/api/history` · `/api/activity` · `/api/lifecycle` · `/api/leg-stats` | Owner data |
| POST | `/api/outcomes/settle` | Same settle path as owner; audit `actor=auditor` + `jti` |

All other `/api/*` (including `POST /api/lifecycle/pause`) → **403**. Mint
**one JWT per request** (single-use `jti`). Auditor `exp − iat` must be ≤
**300s** at verify (not only at mint). Windows `curl.exe` sequence (no temp
file; run from repo folder): see `docs/AUTH_ADMIN.md` (Auditor token).

### Customer self-pause (`POST /api/lifecycle/pause`)

Fixed Wagerly contract: own-token pause only; `confirm=true` required;
optional sanitised `reason` (≤200). Idempotent on already
paused/disabled/disconnected. Writes one `customer.pause` audit row
(`actor=customer` + `jti`). Response = lifecycle snapshot +
`audit_reference`. Live placement (dashboard auto-place, auto-scan place
loop, manual/test-single, CLI `Runner`) re-reads lifecycle from the DB
before each ticket — a mid-scan pause stops further tickets. No customer
resume endpoint.

---

## Migration notes (API consumers)

1. Prefer `GET /api/summary` for operator / Wagerly read models; use
   `GET /api/lifecycle` for activation / connection UX.  
2. Treat `balance_freshness` / `balance_data_label` as authoritative for stale labelling — do not invent “verified” from aging data.  
3. When `reconciliation_pending` is non-empty, treat listed tickets as open for risk / duplicate decisions even if also present under settlements.  
4. Do not send credentials or cookies to any endpoint; none accept SportyBet passwords.  
5. Wagerly customer pause: call `POST /api/lifecycle/pause` with the customer
   JWT only — never select another tenant via body/query/header.  

5. After multi-user lands, expect `/api/customers/{id}/summary` and auth; today’s routes stay as legacy single-owner paths until removed in a later phase.
6. Mint **one JWT per request**; never reuse `jti`.
