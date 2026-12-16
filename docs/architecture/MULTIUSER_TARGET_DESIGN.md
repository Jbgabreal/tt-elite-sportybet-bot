# Multi-user target design (design only)

**Status:** Design proposal for future Wagerly multi-customer support.  
**Do not implement in this phase:** multiple live customer accounts, production credential vault, browser worker pool, signup, Wagerly billing, Privy, cross-customer betting, or real multi-user placement.

This document describes the architecture the engine should evolve toward. Phase B only adds additive schemas/docs/tests and a reconciliation model that does not change live betting outcomes.

---

## Pipeline

```
Universal market scan
  → Versioned qualifying clean-leg set
  → Per-user eligibility dispatcher
  → Per-user balance and risk checks
  → Per-user isolated browser worker
  → Per-user placement
  → Per-user settlement reconciliation
  → Per-user ledger and notifications
```

---

## 1. User identity

- Stable `customer_id` (string) as the tenant key on every customer-owned record.
- External identity (Wagerly / Privy) maps 1:1 to `customer_id` outside this engine.
- Single-owner phase uses `customer_id = "owner"` (see `Settings.customer_id`).

---

## 2. Per-user settings

- Replace global `dashboard_settings` / process-global strategy knobs with `customer_settings(customer_id, key, value)`.
- Strategy, stake %, caps, profit targets, Telegram destinations, tournament prefs are per customer.
- No global customer settings remain in the target state.

**Proposed migration (additive, idempotent):**

```sql
CREATE TABLE IF NOT EXISTS customer_settings (
  customer_id TEXT NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (customer_id, key)
);
-- Later: copy current dashboard_settings rows into customer_id='owner'.
```

---

## 3. Per-user ledger

Every customer-owned row carries `customer_id`:

| Table | Migration note |
|---|---|
| `tickets` | `ADD COLUMN customer_id TEXT NOT NULL DEFAULT 'owner'` |
| `daily_stats` | composite PK `(customer_id, day)` or new table |
| `duplicate_locks` | include `customer_id` in lock key / column |
| `leg_blocklist` | add `customer_id`; scope UNIQUE |
| `scan_history` / `scan_legs` | add `customer_id` (scan may be universal; attribution optional) |
| `activity_log` | add `customer_id` |
| `meta` | either namespaced keys `owner:balance_observed_at` or `customer_meta` table |

**New tables (Phase B, already landed):**

- `reconciliation_observations` — `customer_id` NOT NULL DEFAULT `'owner'`
- `audit_events` — `customer_id` NOT NULL DEFAULT `'owner'`

Queries and APIs must filter by `customer_id`. Cross-customer joins for betting are forbidden.

---

## 4. Per-user browser profile (target rule)

**Hard isolation rules:**

1. One isolated browser profile directory per customer (e.g. `.browser_profiles/{customer_id}/`).  
2. No shared cookies.  
3. No shared session storage.  
4. No shared profile directory.  
5. Acquire a **per-customer lock** before login, balance read, placement, or settlement.  
6. A browser worker failure for one customer must not cancel or corrupt another customer’s worker.

Today’s single profile at `Settings.user_data_dir` maps to the owner only.

---

## 5. Per-user credentials

- SportyBet session lives only in that customer’s browser profile (never in API responses or git).  
- Future vault (out of scope): encrypted at rest, never logged, never returned by `/api/*`.  
- Telegram tokens may be engine-global or per-customer; chat destinations are per-customer.

---

## 6. Per-user session

- Session status (Signed In / Out), balance, `balance_observed_at` are per `customer_id`.  
- Freshness bands remain: fresh &lt; 30m, aging 30–60m, stale &gt; 60m, unavailable = never observed.  
- Aging/stale/unavailable must never be labelled “current” or “verified”.

---

## 7. Per-user locks

| Lock | Scope |
|---|---|
| Browser op lock | per `customer_id` |
| Scan placement lock | per `customer_id` (universal scan may be global) |
| `duplicate_locks` | per `customer_id` + bet-type + fixture set |
| Kill switch / daily caps | per `customer_id` |

---

## 8. Per-user notifications

- Telegram (or future channels) destinations stored per customer.  
- Command authorization checks the customer’s linked chat ids only.  
- Audit every notify attempt under `audit_events`.

---

## 9. Per-user audit events

Table `audit_events` (Phase B):

- `customer_id`, `event_type`, `subject_key`, `message`, `payload_json`, `created_at`
- Events include `reconciliation_pending`, future placement/settlement decisions, worker failures.

---

## 10. Worker queue

Target (not implemented):

- Queue of browser jobs: `{customer_id, kind: login|balance|place|settle, payload, idempotency_key}`  
- Workers pull jobs for one customer at a time; sticky affinity to that customer’s profile.  
- Failures retry with backoff; poison messages → audit + pause that customer only.

---

## 11. Universal scan result (versioned clean-leg set)

- One market scrape produces a **versioned** immutable clean-leg set:  
  `clean_leg_set_version`, `created_at`, tournament ids, legs JSON, hash.  
- Dispatchers consume a specific version so two customers deciding concurrently see the same market snapshot.  
- Scan itself does not place bets.

---

## 12. Dispatcher decision

For each `(customer_id, clean_leg_set_version)`:

1. Eligibility (mode live, kill switch, caps, open/pending exclusions).  
2. Balance + risk checks (fresh balance preferred; never stake from masked).  
3. Enqueue per-customer placement jobs for allowed tickets.  
4. Record decision audit (accept / skip + reason).

Masked-balance guard (from PR #45) stays: masked reads do not overwrite balance / SoD; placement uses last readable balance. Do not expand that policy here.

---

## 13. Reconciliation (Phase B behaviour)

Match tickets by:

1. Stable SportyBet ticket ID  
2. Booking code  
3. Deterministic composite key: customer + tournament + selection set + stake + placement time window  

If open bets and history disagree:

- Mark `reconciliation_pending`  
- Preserve both observations  
- Never silently resolve  
- Treat pending tickets as **open** for duplicate / leg exclusion  
- Record an `audit_events` row  

Settlement outcome paths remain unchanged.

---

## 14. API evolution

- Keep existing single-user endpoints working.  
- Mark them development/legacy (`X-TT-Elite-API-Legacy`, `api_compatibility`).  
- Future: `/api/customers/{customer_id}/summary` etc., authenticated.  
- See `API_CONTRACT.md`.
