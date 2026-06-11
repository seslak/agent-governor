import os
import sqlite3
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
    ensure_schema,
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

    def test_unique_run_seq_index_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with connect_database(root) as conn:
                indexes = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_run_events_run_seq", indexes)

    def test_schema_repair_deduplicates_existing_seqs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = database_path(root)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                conn.executescript(
                    """
                    CREATE TABLE runs(
                      run_id TEXT PRIMARY KEY,
                      task TEXT,
                      profile TEXT,
                      status TEXT,
                      decision TEXT,
                      risk_level TEXT,
                      started_at TEXT,
                      updated_at TEXT,
                      finished_at TEXT,
                      duration_ms INTEGER,
                      tool_call_count INTEGER,
                      nexus_call_count INTEGER,
                      thrift_call_count INTEGER,
                      mnemo_call_count INTEGER,
                      router_call_count INTEGER,
                      governor_call_count INTEGER,
                      edit_count INTEGER,
                      execute_count INTEGER,
                      test_count INTEGER,
                      failed_test_count INTEGER,
                      files_read_count INTEGER,
                      files_changed_count INTEGER,
                      lines_added INTEGER,
                      lines_deleted INTEGER,
                      est_tokens_total INTEGER,
                      result_size_total INTEGER,
                      warning_count INTEGER,
                      error_count INTEGER,
                      final_summary TEXT,
                      tags_json TEXT,
                      data_json TEXT
                    );
                    CREATE TABLE run_events(
                      event_id TEXT PRIMARY KEY,
                      run_id TEXT NOT NULL,
                      seq INTEGER,
                      ts TEXT,
                      namespace TEXT,
                      action TEXT,
                      tool_name TEXT,
                      event_type TEXT,
                      target TEXT,
                      path TEXT,
                      symbol TEXT,
                      query_text TEXT,
                      params_summary TEXT,
                      result_summary TEXT,
                      success INTEGER,
                      decision TEXT,
                      risk_level TEXT,
                      est_tokens INTEGER,
                      result_size INTEGER,
                      input_hash TEXT,
                      output_hash TEXT,
                      duration_ms INTEGER,
                      error_code TEXT,
                      error_message TEXT,
                      salience_text TEXT,
                      include_in_salience INTEGER,
                      data_json TEXT
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        "run-1",
                        "task",
                        "small_patch",
                        "active",
                        "continue",
                        "low",
                        "2026-01-01T00:00:00Z",
                        "2026-01-01T00:00:00Z",
                        None,
                        None,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        "",
                        "[]",
                        "{}",
                    ),
                )
                conn.execute(
                    "INSERT INTO run_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "run-1", 1, "2026-01-01T00:00:00Z", "", "", "", "memory_record", "", "", "", "", "", "", 1, "", "", 0, 0, "", "", None, "", "", "", 0, "{}"),
                )
                conn.execute(
                    "INSERT INTO run_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e2", "run-1", 1, "2026-01-01T00:00:01Z", "", "", "", "memory_record", "", "", "", "", "", "", 1, "", "", 0, 0, "", "", None, "", "", "", 0, "{}"),
                )
                ensure_schema(conn)
                rows = conn.execute("SELECT seq FROM run_events WHERE run_id = 'run-1' ORDER BY ts ASC, rowid ASC").fetchall()
                indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_run_events_run_seq'").fetchall()}
            finally:
                conn.close()
            self.assertEqual([int(row[0]) for row in rows], [1, 2])
            self.assertIn("idx_run_events_run_seq", indexes)


if __name__ == "__main__":
    unittest.main()
