# Concepts

Agent Governor is a deterministic governance layer for local coding-agent runs.

- Governance: explicit measurement and decision rules around an agent run.
- Budget profile: a named contract that defines limits for steps, tool calls, file reads/changes, and test runs.
- Run ledger: timestamped run record with events (tool calls, file reads, test runs, patch metadata).
- Patch guard: diff-size analysis that warns when change scope exceeds the selected profile.
- Policy decision: deterministic recommendation based on budget usage, patch risk, and test outcomes.
- Stop/continue recommendation: final action hint for the caller (`continue`, `warn`, `ask_confirmation`, `stop`).

Typical flow:

`task -> profile -> ledger events -> patch stats -> test summary -> policy decision -> final run summary`

The package does not execute agent actions. It only records, evaluates, and recommends.

Common CLI checkpoint sequence:

- `python -m agent_governor start --task "fix thrift prompt loop" --profile small_patch`
- `python -m agent_governor check-budget`
- `python -m agent_governor patch-check`
- `python -m agent_governor record-test --command "python -m unittest" --exit-code 0`
- `python -m agent_governor status`
- `python -m agent_governor finish --status success`

`finish --result success` is accepted as an alias for `finish --status success`.
# Patch stats

`check_budget` computes patch stats live from `git diff` at call time. Stored `run_patches` rows are historical records and are not reused as the authoritative diff state for budget checks.
