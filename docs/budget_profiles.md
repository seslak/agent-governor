# Budget Profiles

Predefined profile names:

- `research_only`
- `analysis`
- `documentation_read`
- `documentation_write`
- `data_intake`
- `tiny_fix`
- `small_patch`
- `medium_refactor`
- `feature_work`
- `architecture_review`
- `debug_failure`
- `test_work`
- `exploratory_work`
- `general_work`
- `supervised_work`

Each profile defines limits and requirement toggles:

- `max_tool_calls`
- `max_thrift_calls`
- `max_mnemo_calls`
- `max_file_window_calls`
- `max_grep_calls`
- `max_rank_calls`
- `max_files_read`
- `max_files_changed`
- `max_lines_added`
- `max_lines_deleted`
- `max_tests`
- `max_failed_tests`
- `max_est_tokens`
- `allow_edit`
- `allow_execute`
- `require_patch_check`
- `require_tests`
- `require_memory_write`
- `warn_threshold_pct`
- `ask_user_threshold_pct`

Profiles with `allow_edit=false` and zero change budgets are intentionally read-only and escalate risk if edits are detected.
# Custom profiles

Create `state/governor/profiles.json` with:

```json
{
  "profiles": {
    "my_profile": {
      "base": "small_patch",
      "max_tool_calls": 12,
      "max_run_minutes": 30
    }
  }
}
```

Partial overrides inherit from `base` and shadow built-in names when the file is present.
