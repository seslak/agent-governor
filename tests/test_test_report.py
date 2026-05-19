import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.test_report import make_test_run, summarize_tests, test_run_from_dict, test_run_to_dict


class TestReportTests(unittest.TestCase):
    def test_exit_code_zero_passed(self) -> None:
        run = make_test_run("python -m unittest", 0)
        self.assertTrue(run.passed)

    def test_nonzero_failed(self) -> None:
        run = make_test_run("python -m unittest", 1)
        self.assertFalse(run.passed)

    def test_summarize_multiple_runs(self) -> None:
        runs = [
            make_test_run("a", 0),
            make_test_run("b", 1),
            make_test_run("c", 0),
        ]
        summary = summarize_tests(runs)
        self.assertEqual(summary.total_runs, 3)
        self.assertEqual(summary.failed_runs, 1)
        self.assertTrue(summary.latest_passed)

    def test_roundtrip_dict(self) -> None:
        run = make_test_run("cmd", 0, duration_seconds=1.2, summary="ok")
        payload = test_run_to_dict(run)
        restored = test_run_from_dict(payload)
        self.assertEqual(restored.command, "cmd")
        self.assertTrue(restored.passed)


if __name__ == "__main__":
    unittest.main()
