#!/usr/bin/env python3
"""Smoke test for agent-governor."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_governor
from agent_governor import append_event, get_budget_profile, make_test_run, new_run
from agent_governor.patch_guard import analyze_unified_diff, evaluate_patch
from agent_governor.policy import evaluate_run
from agent_governor.test_report import summarize_tests


def main() -> int:
    assert agent_governor.__version__ == "0.5.1"

    profile = get_budget_profile("small_patch")
    ledger = new_run("smoke task", profile.name)
    append_event(ledger, "tool_call", {"tool": "file_window", "path": "README.md"})

    diff = """diff --git a/demo.txt b/demo.txt
--- a/demo.txt
+++ b/demo.txt
@@ -1 +1 @@
-old
+new
"""
    stats = analyze_unified_diff(diff)
    patch = evaluate_patch(stats, profile)

    test_run = make_test_run("python -m unittest", 0, summary="tests passed")
    test_summary = summarize_tests([test_run])

    decision = evaluate_run(profile, ledger, patch_result=patch, test_summary=test_summary)

    assert patch.risk in ("low", "medium", "high")
    assert decision.action in ("continue", "warn", "stop", "ask_confirmation")
    print("OK: agent-governor smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
