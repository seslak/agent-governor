# Changelog

## 0.5.1

- Added `maintenance_work` budget profile for repository/tooling hygiene workflows.
- Set maintenance defaults to read-heavy, execute-enabled, and patch-check-required with bounded write limits.
- Updated profile tests and gateway lifecycle coverage for `start_run(profile=\"maintenance_work\")`.

## 0.5.0

- Migrated Governor persistence to a SQLite run ledger (`state/governor/governor.sqlite` by default).
- Added normalized tables and indexes for `runs`, `run_events`, `run_tests`, and `run_patches`.
- Added expanded budget profiles and updated policy limits/threshold fields.
- Added queryable ledger APIs/actions:
  `recent_runs`, `get_run`, `search_runs`, `recent_events`, `search_events`, `get_event`.
- Added maintenance actions:
  `doctor`, `stale_runs`, `close_stale_runs_dry_run/apply`,
  `prune_old_events_dry_run/apply`, `export_jsonl`.
- Kept MCP as a single public gateway tool (`governor`) and routed all actions through gateway dispatch.
- Restored diagnostic stability state and repeated no-progress governance escalation on top of the SQLite backend.

## 0.4.1

### Changed

- Normalized default Agent Governor runtime state to `state/governor/`.
- Added `AGENT_GOVERNOR_STATE_DIR` override while keeping `AGENT_GOVERNOR_ROOT` for workspace-root resolution.

## 0.4.0

- Consolidated the public MCP surface to one gateway tool: `governor`.
- Moved governor MCP operations behind gateway actions.

## 0.3.1

- Added Copilot-safe schema sanitization for MCP tool input schemas.

## 0.3.0

- Added governor self-accounting for diagnostics (`patch_check`, `check_budget`, `status`).
- Added stability signaling: `stable`, `state_hash`, `consecutive_no_change`.
- Added repeated no-progress governance loop detection and escalation.

## 0.2.0

- Added stdio MCP server.
- Added MCP tools for run lifecycle, budget checks, patch checks, test recording, and status.
- Refactored shared governance operations into a reusable service layer.

## 0.1.0

- Initial release of Agent Governor.
- Added deterministic budget profiles and serialization.
- Added run ledger models and persistence helpers.
- Added patch guard diff analysis and budget-aware risk evaluation.
- Added test run recording and policy engine.
- Added CLI for init/start/event/record-test/patch-check/status/finish/reset.
