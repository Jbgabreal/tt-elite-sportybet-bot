# Changelog

## Unreleased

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
- `placement_allowed` on lifecycle responses combines lifecycle + Guard flags +
  fail-closed balance freshness (never triggers a scan or bet).
- Localhost owner GET fallback includes `/api/lifecycle` (owner data only).
- Docs: `docs/AUTH_ADMIN.md`, `docs/architecture/API_CONTRACT.md`.
- Tests: `tests/test_activation_isolation.py`.

### Safety

- Paused / disabled / disconnected / pending customers remain blocked on
  dashboard auto-place, manual/test place, and CLI `Runner` live paths.
- Activation never starts a scan or places a bet.
- No schema migration in this slice (reuses `#49` `customers` table + flags).
