# Patch Guard

Patch guard parses unified diff text and computes:

- changed file count
- added lines
- deleted lines
- total changed lines
- largest changed file by line count

Risk levels:

- `low`: within profile limits.
- `medium`: over configured limits but not catastrophic.
- `high`: read-only profile violated, or changes far beyond limits.

Diff metadata lines (`diff --git`, `---`, `+++`, hunk headers) are not counted as content changes.

Recommendations are short and actionable, intended for run-time governance checks.
