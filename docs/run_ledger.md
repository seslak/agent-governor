# Run Ledger

Agent Governor now uses SQLite as the primary run ledger backend.

Default state path:

- `state/governor/governor.sqlite`

Override path root with:

- `AGENT_GOVERNOR_STATE_DIR`

Legacy `.agent-governor` directories are tolerated but are no longer default storage.

Core tables:

- `runs`
- `run_events`
- `run_tests`
- `run_patches`

Main indexes include:

- `idx_runs_started_at`
- `idx_runs_profile`
- `idx_runs_status`
- `idx_run_events_run_id`
- `idx_run_events_ts`
- `idx_run_events_tool`
- `idx_run_events_namespace_action`
- `idx_run_events_path`
- `idx_run_events_success`
- `idx_run_events_include_salience`

Search behavior:

- Uses FTS5 virtual tables when available.
- Falls back to `LIKE` queries when FTS5 is unavailable.
# Retention

- `prune_old_events_*` removes old run events and cleans matching FTS rows.
- `prune_old_runs_*` removes finished runs and cascades through events, tests, patches, diagnostic state, and FTS tables.
- Active runs are never pruned by run-retention actions.
