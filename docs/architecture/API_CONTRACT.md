# API contract — customer-isolated dashboard + `/api/summary`

**Compatibility marker:** `customer_v1`  
**Headers (all `/api/*`):**

| Header | Value |
|---|---|
| `X-TT-Elite-API-Compatibility` | `customer_v1` |
| `X-TT-Elite-API-Legacy` | `0` for `/api/summary`; `1` for other `/api/*` routes |
| `X-TT-Elite-Customer` | Authenticated `customer_id` when resolved |

Owner localhost **GET** `/api/status`, `/api/summary`, `/api/history` (and other listed read routes) may omit a bearer and run as `owner`. **Writes always require** `Authorization: Bearer <token>`. Body/query `customer_id` is never trusted for auth.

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

All of the above send `X-TT-Elite-API-Legacy: 1`.

---

## Migration notes (API consumers)

1. Prefer `GET /api/summary` for operator / Wagerly read models.  
2. Treat `balance_freshness` / `balance_data_label` as authoritative for stale labelling — do not invent “verified” from aging data.  
3. When `reconciliation_pending` is non-empty, treat listed tickets as open for risk / duplicate decisions even if also present under settlements.  
4. Do not send credentials or cookies to any endpoint; none accept SportyBet passwords.  
5. After multi-user lands, expect `/api/customers/{id}/summary` and auth; today’s routes stay as legacy single-owner paths until removed in a later phase.
