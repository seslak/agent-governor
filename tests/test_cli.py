import io
import json
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor import __version__
from agent_governor.cli import build_parser, main as cli_main


def _parse_json(text: str) -> Optional[Dict]:
    raw = text.strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def run_cli(args: List[str], cwd: Path):
    old_cwd = Path.cwd()
    out = io.StringIO()
    err = io.StringIO()
    try:
        os.chdir(str(cwd))
        with redirect_stdout(out), redirect_stderr(err):
            code = int(cli_main(args))
    finally:
        os.chdir(str(old_cwd))
    return code, out.getvalue(), err.getvalue()


class CliTests(unittest.TestCase):
    def test_parser_has_expected_commands(self) -> None:
        parser = build_parser()
        action = next((item for item in parser._actions if item.__class__.__name__ == "_SubParsersAction"), None)  # pylint: disable=protected-access
        self.assertIsNotNone(action)
        names = set(action.choices.keys())
        for command in ["init", "profiles", "doctor", "version", "start", "event", "record-test", "patch-check", "check-budget", "status", "finish", "reset"]:
            self.assertIn(command, names)

    def test_doctor_and_version_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            code, out, _ = run_cli(["doctor"], cwd)
            self.assertEqual(code, 0)
            payload = _parse_json(out)
            self.assertIsNotNone(payload)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["version"], __version__)
            self.assertEqual(payload["state_dir"], str((cwd / "state" / "governor").resolve()))

            code_v, out_v, _ = run_cli(["version"], cwd)
            self.assertEqual(code_v, 0)
            payload_v = _parse_json(out_v)
            self.assertEqual(payload_v["version"], __version__)

    def test_profiles_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["profiles"], Path(tmp))
            self.assertEqual(code, 0)
            payload = _parse_json(out)
            self.assertTrue(payload["ok"])
            self.assertIn("tiny_fix", payload["profiles"])
            self.assertIn("research_only", payload["profiles"])

    def test_basic_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            code_start, out_start, _ = run_cli(["start", "--task", "task", "--profile", "small_patch"], cwd)
            self.assertEqual(code_start, 0)
            start_payload = _parse_json(out_start)
            self.assertTrue(start_payload["started"])

            code_event, out_event, _ = run_cli(["event", "--kind", "tool_call", "--data", '{"tool":"thrift.file_window","path":"README.md"}'], cwd)
            self.assertEqual(code_event, 0)
            event_payload = _parse_json(out_event)
            self.assertTrue(event_payload["appended"])

            code_test, out_test, _ = run_cli(["record-test", "--command", "python -m unittest", "--exit-code", "0", "--summary", "ok"], cwd)
            self.assertEqual(code_test, 0)
            test_payload = _parse_json(out_test)
            self.assertTrue(test_payload["recorded"])

            code_budget, out_budget, _ = run_cli(["check-budget"], cwd)
            self.assertEqual(code_budget, 0)
            budget_payload = _parse_json(out_budget)
            self.assertIn("decision", budget_payload)

            code_status, out_status, _ = run_cli(["status"], cwd)
            self.assertEqual(code_status, 0)
            status_payload = _parse_json(out_status)
            self.assertIn("decision", status_payload)

            code_finish, out_finish, _ = run_cli(["finish", "--status", "success"], cwd)
            self.assertEqual(code_finish, 0)
            finish_payload = _parse_json(out_finish)
            self.assertEqual(finish_payload["status"], "success")

    def test_event_data_nested_json_parses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_cli(["start", "--task", "task", "--profile", "small_patch"], cwd)
            code, out, _ = run_cli(["event", "--kind", "tool_call", "--data", '{"a":{"b":1},"s":"x,y"}'], cwd)
            self.assertEqual(code, 0)
            payload = _parse_json(out)
            self.assertTrue(payload["appended"])

    def test_event_data_invalid_json_errors_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_cli(["start", "--task", "task", "--profile", "small_patch"], cwd)
            code, _, err = run_cli(["event", "--kind", "tool_call", "--data", "{bad"], cwd)
            self.assertEqual(code, 2)
            payload = _parse_json(err)
            self.assertEqual(payload["error"], "invalid_event_data")

    def test_reset_requires_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_cli(["start", "--task", "task", "--profile", "small_patch"], cwd)
            code_fail, _, err_fail = run_cli(["reset"], cwd)
            self.assertNotEqual(code_fail, 0)
            payload_fail = _parse_json(err_fail)
            self.assertFalse(payload_fail["ok"])
            self.assertEqual(payload_fail["error"], "confirmation_required")

            code_ok, out_ok, _ = run_cli(["reset", "--yes"], cwd)
            self.assertEqual(code_ok, 0)
            payload_ok = _parse_json(out_ok)
            self.assertTrue(payload_ok["ok"])
            self.assertTrue(payload_ok["reset"])

    def test_status_and_budget_read_only_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_cli(["start", "--task", "task", "--profile", "small_patch"], cwd)
            code_status, out_status, _ = run_cli(["status", "--read-only"], cwd)
            code_budget, out_budget, _ = run_cli(["check-budget", "--read-only"], cwd)
            self.assertEqual(code_status, 0)
            self.assertEqual(code_budget, 0)
            self.assertTrue(_parse_json(out_status)["read_only"])
            self.assertTrue(_parse_json(out_budget)["read_only"])


if __name__ == "__main__":
    unittest.main()
