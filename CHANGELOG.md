# Changelog

## Unreleased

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
