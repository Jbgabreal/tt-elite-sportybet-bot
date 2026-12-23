# Changelog

## Unreleased

### Fixed — Delta sequential gate scoped to owned open live tickets

- Cause: `has_open_tickets()` treated every `status=open` ledger row as a
  blocker, so stale pre-Delta Gamma/Beta/Alpha (or paper) tickets permanently
  blocked Delta on `owner`. The gate also ran before 2-fold qualification, so
  0/1 clean-leg scans showed the sequential-gate message instead of the real
  clean-leg / no-acca PASS reason.
- Gate now uses `DeltaRecoveryStore.has_open_owned_tickets(modes={"live"})` and
  only fires after a qualifying Delta 2-fold is ready to place.
- Tests: `tests/test_delta_strategy.py`.

### Added — Delta strategy profile (Model A · ₦2,500 · 2-folds only)

- New per-customer `strategy_profile=delta` (display: Delta). Isolated from
  `alpha` / `beta` / `gamma` — Bukola can enable it on `habibat-test` only.
- Leg filtering matches Gamma: opponent same-day net must be `<= -1`, fail-closed
  when opponent form is unverified; odds band / H2H / own same-day vetoes unchanged.
- Places **2-fold accas only** (no singles), one ticket per scan cycle, combined
  odds `>= 2.00`.
- Sequential gate: skips placement while a **Delta-owned** open/unsettled *live*
  ledger ticket exists (fail-closed on uncertain settlement). Pre-Delta /
  non-Delta open rows are ignored. The gate only fires after a qualifying
  2-fold is ready to place — 0/1 clean-leg scans keep the normal PASS reason.
- Model A full-loss-recovery staking (`raw = (L + k·base) / (odds−1)`, ceil to
  ₦100). Durable SQLite meta (`delta_recovery_step`, `delta_cycle_lost_ngn`,
  `delta_base_target_ngn`, owned/processed ticket ids) with idempotent settlement
  sync. Insufficient balance skips placement (no partial stake) and alerts.
- 5R consecutive-loss kill switch is bypassed for `delta` only.
- Dashboard/API: profile dropdown, recovery state on status/settings, reset via
  `/api/delta-recovery/reset` or settings `reset_delta_recovery`.
- Tests: `tests/test_delta_strategy.py`.

### Fixed — customer login when the profile is already signed in to SportyBet

- Cause: retrying the Wagerly login for `habibat-test` (~16:00 ET, 2026-12-17)
  opened a customer profile that was already signed in from the earlier
  attempt. No login form was on the page, so `fill_credentials` failed with
  `TimeoutError` and Wagerly showed "Sign-in failed (TimeoutError)".
- `fill_credentials` now navigates, waits briefly (up to 8 s) for the header to
  hydrate, and returns `False` without touching any login input when
  `_header_looks_logged_in()` is true. The worker then reports `signed_in`, so
  the existing signed-in path reads the balance (including the PR #58 unmask)
  and marks the customer connected.
- If filling the login form raises but the profile is signed in by then, the
  worker also continues as `signed_in` instead of failing.
- No phone number, password or code is logged.
- Tests: `tests/test_already_logged_in_profile.py`.

### Fixed — false SMS verification prompt on customer login; headed customer login browser

- Cause: customer login (`habibat-test`, 2026-12-17 ~15:18 ET) showed
  "Enter the verification code SportyBet sent by SMS" right after submitting
  phone + password. The OTP selectors included `input[placeholder*='code' i]`
  and `input[name*='code' i]`, which match SportyBet's desktop betslip
  **Booking Code** input (`data-op="desktop-booking-code-input"`), visible on
  every page.
- `tt_elite_bot/credential_login.py`: OTP detection now only accepts inputs
  explicitly marked as OTP / SMS / verification code (including
  `autocomplete='one-time-code'`). The Booking Code box, any input whose
  placeholder/name/id/aria-label/data-op contains "booking", and inputs inside
  betslip containers are excluded. `fill_otp` uses the same filtered lookup.
- `wait_for_outcome` requires `otp_required` / `invalid_otp` on two consecutive
  polls before returning it, so a page still transitioning after login submit
  is not reported as an SMS challenge. Signed-in, invalid-credentials and
  blocked results still return immediately. Timeouts and fail-closed behaviour
  unchanged; no phone, password or code is logged.
- A safe log line records the matched OTP selector (a constant) when an OTP
  step is reported.
- Customer login browser (`web/connection.py`) now launches **headed** by
  default so the sign-in can be watched on the engine PC. Set
  `TT_ELITE_CUSTOMER_LOGIN_HEADLESS=1` to force headless. Owner browser settings
  are unchanged.
- Tests: `tests/test_otp_detector_headed_login.py`.

### Fixed — unmask a hidden SportyBet balance (eye off) before staking

- Cause: from 06:35 ET on 2026-12-17 the live bot placed nothing because the
  SportyBet balance was hidden (eye icon off, shows `NGN ******`). The strict
  fail-closed balance rule (#45) correctly refuses to place without a numeric
  balance.
- `SportyBetDriver.read_balance_and_bets` now, when the balance text is masked,
  clicks the balance show/hide eye **inside the header balance widget** (up to 2
  attempts, 700 ms wait each), re-reading before and after each click, and
  continues with the fresh read. Because every balance read before staking
  (scan start, per-bet re-read, aging refresh, manual/dashboard refresh) goes
  through this method, all of them benefit.
- Selectors are scoped to `.m-bablance-wrapper` (SportyBet's spelling) /
  `#j_page_header`: `#j_toggleBalance`, then `i.m-icon-toggle`. The candidate must
  be the toggle, not `#j_refreshBalance`, carry no text, and not sit in the
  betslip or a modal. If the toggle already has class `on`, it is not clicked.
- If the balance is still unreadable, behaviour is unchanged: fail closed
  (`BALANCE_HIDDEN`), logged as `balance hidden; unmask failed`.
- Stake rule unchanged: 5% of balance, rounded down to the nearest ₦100.
- Tests: `tests/test_unmask_hidden_balance.py`.

### Added — live SportyBet connection for non-owner Wagerly customers (D10)

- `credential_login.py`: per-customer credential login + SMS/OTP relay worker. The owner is refused, and secrets are never stored or logged.
- `web/connection.py`: customer-JWT `/api/connection` routes (status, login, otp, refresh, automation, disconnect), added to the default remote allowlist.
- Per-customer auto-scan thread for non-owner customers. Non-owner Telegram is stripped.
- Tests: `tests/test_live_connection.py` and `tests/test_pause_and_live_hardening.py`.

### Fixed — customer pause now blocks every new-placement path (fail closed)

- New `placement_gate.lifecycle_placement_block`: `SportyBetDriver.place_bet` checks the
  customer lifecycle (`placement_allowed`) at the start and again right before each
  Place/Confirm click. Paused, pending, disabled, missing or unreadable lifecycle
  aborts, clears the slip and returns `LIFECYCLE_BLOCKED`. This covers auto-scan
  (owner and `tt-auto-scan-{cid}`), manual/dashboard placement, test singles and the CLI
  `Runner`, because they all place through the driver.
- `settings_for_browser` now carries `customer_id` so the gate checks the right tenant.
- The owner row is seeded `active`, so the owner's behaviour only changes when she is paused.

### Changed — live login hardening

- Login and OTP use start + poll: each request waits at most 10 s, then returns
  `login_in_progress`; `GET /api/connection` reports `login.last_state`. Every
  browser step has a 45 s timeout and the OTP expires after 300 s.
- Failed, timed-out or cancelled login clears the pending OTP, leaves the customer
  `disconnected` (admin activation cleared, auto-scan off, dry run) and audits
  `connection.login_failed`.
- `/api/connection*` validation errors return field names only, never input values.
  Phone hints are no longer returned.

### Fixed — kickoff fixture clock near midnight

- Tests no longer clamp sample kickoffs to a fixed `23:50` wall string (that
  tripped the live 2-minute placement buffer around 23:49 local).
- Injectable `tt_elite_bot.clock` seam (`now` / `freeze_time` /
  `TT_ELITE_FAKE_NOW`); kickoff guards and ledger/session “now” helpers use it
  when a clock is not passed explicitly. Default remains the real wall clock.
  Placement buffer threshold unchanged.
- Sample kickoffs are relative to the injected clock (`hhmm_after`, typically
  +30 min). Suite is stable under faked 23:49 / 23:59 / 00:01 without changing
  the OS clock.

### Added — customer self-pause (`POST /api/lifecycle/pause`)

- Authenticated customer (Wagerly JWT `role=customer`, owner bearer, or admin
  JWT on its own claim) pauses **own** automation only; auditor → 403.
- Body `{confirm: true, reason?}` (reason ≤200, sanitised). Without confirm →
  400 and no change. `customer_id` never taken from body/query/headers.
- Same lifecycle transition as admin pause (`paused`, `admin_activated`
  cleared). Idempotent for already paused/disabled/disconnected.
- Response: lifecycle snapshot + `audit_reference`; audit `actor=customer`
  + `jti` (never the raw token). No customer resume — admin `/activate` only.
- Placement paths continue to re-read lifecycle from the DB before each
  ticket (dashboard auto-place, auto-scan place loop, manual/test-single,
  CLI Runner). Docs: `API_CONTRACT.md`, `AUTH_ADMIN.md`.

### Added — auditor JWT for scheduled settle / reads

- `role=auditor` in the Wagerly HS256 scheme: owner-scoped GET reads
  (`status`, `summary`, `history`, `activity`, `lifecycle`, `leg-stats`) plus
  `POST /api/outcomes/settle` only; all other routes → 403.
- CLI `python -m tt_elite_bot.auditor_token` mints a 5-minute single-use JWT to
  stdout (never logged / never written to disk by the CLI). Windows `curl.exe`
  uses an in-memory `for /f` pipe (no temp file); run from the repo folder.
- Verify rejects auditor tokens with `exp − iat` > 300s (not only mint clamp).
- Settle records audit `actor=auditor` + `jti` (not the raw token).
- Localhost owner GET fallback unchanged; settle still requires a bearer.

### Added — activation sync & non-owner isolation (UQ-053 / UQ-054)

- `GET /api/lifecycle` — authenticated customer reads own lifecycle / sync snapshot.
- `GET /api/admin/customers/{id}/lifecycle` — admin read of any customer.
- `POST /api/admin/customers/{id}/activate` — admin activation with prerequisite
  checks (`confirm=true`, connection complete, stake reviewed, Guard reviewed)
  and audited accept/reject outcomes.
- `POST /api/admin/customers/{id}/reviews` — admin-only review flag updates
  (connection / stake / Guard); audited; never auto-activates.
- Wagerly `sync_state` enum: `connection_pending`, `connected_paused`,
  `connected_active`, `disconnected`, `disabled`, `data_unavailable`.
- `placement_allowed` on lifecycle responses shares
  `evaluate_placement_allowed` with the live place gate (lifecycle flags,
  live dual-confirm, kill switch / 5R, fail-closed balance including
  `aging` → false). Never triggers a scan or bet.
- Startup migration `owner_review_flags_v1`: if owner is `active` with
  `admin_activated=1` but missing stake/guard reviews, backfill those flags
  (DB backup + system audit; never touches non-owner rows).
- Localhost owner GET fallback includes `/api/lifecycle` (owner data only).
- Docs: `docs/AUTH_ADMIN.md`, `docs/architecture/API_CONTRACT.md`.
- Tests: `tests/test_activation_isolation.py`.

### Safety

- Paused / disabled / disconnected / pending customers remain blocked on
  dashboard auto-place, manual/test place, and CLI `Runner` live paths.
- `/pause` clears `admin_activated`; only `/activate` with `confirm=true`
  may return a customer to `active`. Reviews / `set_flags` never change
  lifecycle state.
- Auto-place re-checks the placement gate before each ticket (pause mid-scan
  stops further tickets; already-placed tickets are not re-clicked).
- Admin unknown customer id → 404 on lifecycle GET and reviews (no pending
  row insert).
- Activation never starts a scan or places a bet.
