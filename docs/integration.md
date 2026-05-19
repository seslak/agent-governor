# Integration

Agent Governor is standalone and now available through both CLI and MCP.

Recommended Copilot/MCP lifecycle:

1. `governor_start_run`
2. `governor_record_tool_call` after significant tool usage
3. `governor_patch_check` before finalizing code edits
4. `governor_record_test` after each meaningful test run
5. `governor_status` before deciding to continue or stop
6. `governor_finish_run` at end of run

Potential higher-level integrations:

- Thrift economy logs:
  - map tool activity into `RunEvent` records
  - evaluate budgets against real MCP usage
- Mnemo memory recording:
  - store final governance summary as candidate memory notes
- Agent Salience loop signals:
  - combine loop diagnostics with budget policy decisions
- Copilot prompt workflows:
  - enforce bounded sequencing around `governor_check_budget`/`governor_status`
- Extended MCP surface:
  - expose additional guardrails as optional tools over time

These integrations remain caller-driven. Agent Governor stays stdlib-only and deterministic.
