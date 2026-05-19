import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.budget import get_budget_profile
from agent_governor.ledger import append_event, new_run
from agent_governor.patch_guard import PatchGuardResult, PatchStats
from agent_governor.policy import compute_budget_usage, evaluate_budget, evaluate_run
from agent_governor.test_report import make_test_run, summarize_tests


class PolicyTests(unittest.TestCase):
    def test_under_budget_continue(self) -> None:
        profile = get_budget_profile("research_only")
        ledger = new_run("task", profile.name)
        append_event(ledger, "tool_call", {"tool": "thrift.file_window", "path": "README.md", "tokens": 20})
        usage = compute_budget_usage(ledger)
        decision = evaluate_budget(profile, usage)
        self.assertEqual(decision.action, "continue")

    def test_near_budget_escalates_warn_or_ask(self) -> None:
        profile = get_budget_profile("tiny_fix")
        ledger = new_run("task", profile.name)
        for _ in range(max(1, profile.max_tool_calls - 1)):
            append_event(ledger, "tool_call", {"tool": "thrift.file_window", "path": "a.py", "tokens": 1})
        append_event(ledger, "patch_check", {"ok": True})
        append_event(ledger, "test_run", {"exit_code": 0})
        usage = compute_budget_usage(ledger)
        decision = evaluate_budget(profile, usage)
        self.assertIn(decision.action, ("warn", "ask_confirmation", "stop"))

    def test_over_budget_stop(self) -> None:
        profile = get_budget_profile("tiny_fix")
        ledger = new_run("task", profile.name)
        for _ in range(profile.max_tool_calls + 1):
            append_event(ledger, "tool_call", {"tool": "any.tool"})
        usage = compute_budget_usage(ledger)
        decision = evaluate_budget(profile, usage)
        self.assertEqual(decision.action, "stop")

    def test_edit_disallowed_profile_stops(self) -> None:
        profile = get_budget_profile("architecture_review")
        ledger = new_run("task", profile.name)
        patch = PatchGuardResult(
            stats=PatchStats(1, 1, 0, 1, ["a.txt"], "a.txt", 1),
            risk="high",
            warnings=["edit not allowed"],
            recommendation="stop",
        )
        tests = summarize_tests([make_test_run("python -m unittest", 0)])
        decision = evaluate_run(profile, ledger, patch_result=patch, test_summary=tests)
        self.assertIn(decision.action, ("ask_confirmation", "stop"))

    def test_failed_tests_over_limit_stops(self) -> None:
        profile = get_budget_profile("small_patch")
        ledger = new_run("task", profile.name)
        tests = summarize_tests([make_test_run("a", 1) for _ in range(profile.max_failed_tests + 1)])
        decision = evaluate_run(profile, ledger, test_summary=tests)
        self.assertEqual(decision.action, "stop")


if __name__ == "__main__":
    unittest.main()
