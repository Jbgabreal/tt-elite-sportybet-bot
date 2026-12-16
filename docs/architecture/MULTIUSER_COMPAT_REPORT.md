# Multi-user compatibility report (Phase A)

**Scope:** TT Elite / SportyBet engine as it runs today for a single owner (Bukola).  
**Date:** 2026-12-16  
**Goal:** Document single-user assumptions and risks before additive multi-user-ready work.  
**Live betting:** This report is observational. Phase B must not change strategy, scan, staking, placement, or settlement outcomes.

Target pipeline to design toward:

> Universal market scan → Versioned qualifying clean-leg set → Per-user eligibility dispatcher → Per-user balance and risk checks → Per-user isolated browser worker → Per-user placement → Per-user settlement reconciliation → Per-user ledger and notifications.

---

## 1. Current single-user assumptions

| Assumption | Evidence |
|---|---|
| One process-global `Settings` from `.env` | `tt_elite_bot/config.py` → `Settings`, `load_settings()` |
| One Chromium persistent profile | `Settings.user_data_dir` (default `.browser_profile`); `SportyBetDriver.start()` |
| One SQLite database | `Settings.sqlite_path` (default `data/tt_elite.db`); `Ledger(db_path)` |
| One Telegram bot + primary chat | `telegram_bot_token`, `telegram_chat_id`; commands accept only that chat |
| One `DashboardService` per app | `web/app.py` `create_app()` |
| Shared browser serialized in-process | `DashboardService._browser_lock` (“One shared Chromium profile”) |
| Stub tenant id unused by ledger rows | `Settings.customer_id = "owner"` (added for multi-user-ready tables) |

There is **no** request auth, **no** per-customer routing, and **no** `customer_id` column on legacy tables (`tickets`, `daily_stats`, etc.).

---

## 2. Global settings

**Env / pydantic** — `tt_elite_bot/config.py` `Settings(BaseSettings)` with `env_file=".env"`.

Notable fields: Telegram, execution mode, tournament ids, odds/H2H/stake/caps, `user_data_dir`, `sqlite_path`, settlement source, `skip_legs_in_open_bets`, balance freshness minutes, `customer_id`.

**SQLite `dashboard_settings`** — `Ledger.get/set/get_all_dashboard_setting(s)`.  
Keys written by `DashboardService._load_persisted_settings` / `update_settings`: auto-scan, `execution_mode`, `live_confirmed`, Telegram alert/forward overrides, `strategy_json`.

**Effective merge** — `DashboardService.effective_settings()` overlays DB strategy + mode onto `base_settings`.

---

## 3. Global SQLite tables

Created in `Ledger._init_schema`:

```
meta, tickets, leg_scorelines, player_session_flags, duplicate_locks,
daily_stats, dashboard_settings, activity_log, scan_history,
prematch_odds, scan_legs, same_day_form, leg_blocklist,
failed_combos, clean_leg_alerts,
reconciliation_observations, audit_events   # Phase B additive
```

Legacy ticket columns (ALTER, idempotent): `scan_odds`, `booking_odds`, `odds_drift`, `mode`, `outcome`, `bet_type`, `tournament_id`, `tournament_name`, `sportybet_ticket_id`.

All risk state (kill switch, consecutive losses, SoD balance, daily caps) is global via `meta` / `daily_stats`.

---

## 4. Browser session handling

| Piece | Where / how (never contents) |
|---|---|
| Profile directory | `Settings.user_data_dir` → Playwright `launch_persistent_context(user_data_dir=...)` in `SportyBetDriver.start()` |
| Cookie / session persist | Same Chromium persistent context on disk |
| Login | `SportyBetDriver.login_interactive()` — headed; waits for balance; does not capture passwords/OTPs |
| Collision | `BrowserBusyError` when profile SingletonLock is held |
| Dashboard open | `DashboardService.open_login()` under `_login_lock` + `_browser_lock` |

---

## 5. Strategy and scan flow

**CLI:** `Runner.run_once()` / `run_loop()` — scrape → `evaluate_window()` → `_handle_ticket()`.  
Note: CLI path does **not** sync open-bet exclusion.

**Dashboard:** `DashboardService.start_scan()` → `_run_scan_pipeline()`:

1. Balance read  
2. `driver.scrape_upcoming_matches()`  
3. Open-bets sync (`read_open_bet_legs` → `leg_blocklist` source `open_bet`)  
4. `evaluate_window()` (`strategy.py`)  
5. Live auto-place **or** dry-run book  

Strategy entry: `evaluate_window` → filter odds/drift → session learning → H2H → `build_clean_singles` / `build_independent_accas`.

---

## 6. Placement flow

**Guardrails** (`guardrails.py`): `preflight`, `check_and_lock_ticket`, `release_ticket_lock`, `check_odds_drift`, `size_stake`, kill switch, daily caps.

**Duplicate locks** (`ledger.duplicate_locks`): bet-type-prefixed keys via `acquire_duplicate_lock` / `release_duplicate_lock`.

**Paths:** CLI `_handle_ticket`; live `_live_rebuild_place_loop` / `_process_qualify_ticket`; manual `place_bet`; `place_test_single`.

Lock is acquired immediately before Place Bet and released on abort.

---

## 7. Settlement flow

`DashboardService._run_settlement_pass`:

1. Reset pre-kickoff false scan_leg outcomes  
2. Reopen premature settlements  
3. SportyBet Bet History → `ledger.settle_tickets_from_sportybet` → `bet_history.match_history_ticket`  
4. PongData fallback → `settle_outcomes_from_scorelines` (never overrides SportyBet)

Matching today: exact (game_id, pick_side) set + stake/odds + placement-time tie-break; persisted `sportybet_ticket_id` wins when unique.

Phase B adds an **additive** reconciliation layer (open-bets vs history mismatch → `reconciliation_pending`) that does **not** change settlement outcomes.

---

## 8. Telegram identity

| Role | Code |
|---|---|
| Primary alerts | `TelegramNotifier` → `telegram_chat_id` |
| Live forward | `telegram_forward_chat_ids` |
| Commands | `TelegramCommandPoller` — only expected primary chat |
| Offset | ledger `meta.telegram_updates_offset` |

Token/chat come from env; forward list can be overridden in `dashboard_settings`.

---

## 9. Ledger ownership

- No `customer_id` on `tickets`, `daily_stats`, `scan_legs`, etc.  
- Ownership = SportyBet session in the browser profile + the single DB file.  
- New tables `reconciliation_observations` and `audit_events` carry `customer_id` (default `"owner"`).

---

## 10. Locks and concurrency

**In-process (`DashboardService`):** `_lock`, `_scan_lock`, `_login_lock`, `_browser_lock`.

**Cross-run:** SQLite `duplicate_locks`; Chromium SingletonLock on `user_data_dir`.

No multi-tenant lock hierarchy.

---

## 11. Current API routes

See `docs/architecture/API_CONTRACT.md`. Summary:

| Method | Path |
|---|---|
| GET | `/api/status`, `/api/summary`, `/api/settings`, `/api/scan/status`, `/api/scan/result`, `/api/history`, `/api/leg-stats`, `/api/activity` |
| PUT | `/api/settings` |
| POST | `/api/login`, `/api/refresh`, `/api/scan`, `/api/accas/{id}/place`, `/api/test-single`, `/api/kill-switch/reset`, `/api/telegram/test`, `/api/outcomes/settle`, `/api/tickets/{id}/settle` |

No auth. Default bind `127.0.0.1:8000`. Legacy routes marked via `X-TT-Elite-API-Legacy` / `api_compatibility`.

---

## 12. Credential and cookie storage (WHERE / HOW only)

| Item | Location |
|---|---|
| Telegram token, chat ids, paths, strategy knobs | `.env` via pydantic `Settings` (template `.env.example`) |
| SportyBet login session | Chromium persistent profile at `USER_DATA_DIR` / `Settings.user_data_dir` |
| Dashboard overrides | SQLite `dashboard_settings` |
| Runtime risk flags | SQLite `meta` |

Code never automates password entry. API handlers refuse token leakage in `/api/status` and `/api/summary`.

---

## 13. Test coverage

~40 test modules covering strategy, guardrails, placement/betslip, open-bet/acca blocks, settlement, Telegram, web API, kickoff/timezone, multi-tournament, ledger, CLI.  
Until Phase B: no multi-tenant isolation tests. Phase B adds reconciliation, summary/stale, customer_id scoping, and no-secret-leakage tests.

---

## 14. Risks if two users ran at once (today)

1. **Shared Chromium profile** — SingletonLock / `BrowserBusyError`, or interleaved UI if somehow forced.  
2. **Shared SQLite** — tickets, caps, kill switch, locks, blocklists collide; settlement may match the wrong ticket.  
3. **Shared Telegram** — mixed alerts; command offset races; either user can `/scan`.  
4. **Shared dashboard settings** — one user’s live mode / strategy affects the other.  
5. **Open-bet exclusion** — reads *this* SportyBet account only; wrong exclusions if DB/profile mismatched.  
6. **No API auth** — any local client can place/settle/change settings.  
7. **Legacy tables lack `customer_id`** — no data isolation even if env differed.

**Top risks for Wagerly multi-user:** shared browser profile, shared ledger without tenant keys, global kill-switch/caps, unauthenticated write APIs.
