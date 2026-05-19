import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.ledger import (
    append_event,
    connect_database,
    database_path,
    default_state_dir,
    new_run,
)


class LedgerTests(unittest.TestCase):
    def test_default_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = (root / "state" / "governor").resolve()
            self.assertEqual(default_state_dir(root), expected)

    def test_state_dir_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = os.environ.get("AGENT_GOVERNOR_STATE_DIR")
            os.environ["AGENT_GOVERNOR_STATE_DIR"] = "custom-state-dir"
            try:
                expected = (root / "custom-state-dir").resolve()
                self.assertEqual(default_state_dir(root), expected)
            finally:
                if old is None:
                    os.environ.pop("AGENT_GOVERNOR_STATE_DIR", None)
                else:
                    os.environ["AGENT_GOVERNOR_STATE_DIR"] = old

    def test_connect_database_creates_sqlite_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with connect_database(root) as conn:
                tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("runs", tables)
                self.assertIn("run_events", tables)
                self.assertIn("run_tests", tables)
                self.assertIn("run_patches", tables)
                indexes = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn("idx_runs_started_at", indexes)
                self.assertIn("idx_run_events_run_id", indexes)
            self.assertTrue(database_path(root).exists())

    def test_in_memory_ledger_model_still_works(self) -> None:
        ledger = new_run("task", "small_patch")
        append_event(ledger, "tool_call", {"tool": "thrift.file_window", "path": "README.md"})
        self.assertEqual(ledger.status, "active")
        self.assertEqual(len(ledger.events), 1)


if __name__ == "__main__":
    unittest.main()
