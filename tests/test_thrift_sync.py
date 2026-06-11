import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.service import GovernorServiceError, record_tool_call_data, start_run_data, status_data, sync_thrift_data


def _create_thrift_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE economy_events(
              id TEXT, ts TEXT, run_id TEXT, session_id TEXT, tool TEXT, target TEXT, path TEXT,
              args_json TEXT, profile TEXT, est_tokens INTEGER, chars INTEGER, result_size INTEGER,
              cache_hit INTEGER, success INTEGER, error TEXT, warnings_json TEXT, details_json TEXT, content_hash TEXT
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


class ThriftSyncTests(unittest.TestCase):
    def test_missing_db_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            with self.assertRaises(GovernorServiceError) as ctx:
                sync_thrift_data(root)
            self.assertEqual(ctx.exception.code, "thrift_db_not_found")

    def test_import_maps_fields_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = start_run_data(root, "task", "small_patch")
            db = root / "state" / "thrift" / "thrift.sqlite"
            _create_thrift_db(db)
            conn = sqlite3.connect(str(db))
            try:
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "INSERT INTO economy_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", now, "", "", "file_window", "README.md", "README.md", "{}", "balanced", 7, 0, 0, 0, 1, "", "[]", "{}", "hash1"),
                )
                conn.commit()
            finally:
                conn.close()
            first = sync_thrift_data(root)
            second = sync_thrift_data(root)
            self.assertEqual(first["imported"], 1)
            self.assertEqual(second["imported"], 0)
            status = status_data(root)
            self.assertEqual(status["usage"]["thrift_calls"], 1)
            self.assertEqual(status["usage"]["est_tokens"], 7)

    def test_explicit_thrift_db_outside_root_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside_tmp:
            root = Path(tmp)
            outside_db = Path(outside_tmp) / "thrift.sqlite"
            _create_thrift_db(outside_db)
            start_run_data(root, "task", "small_patch")
            with self.assertRaises(GovernorServiceError) as ctx:
                sync_thrift_data(root, thrift_sqlite=str(outside_db))
            self.assertEqual(ctx.exception.code, "thrift_db_not_found")

    def test_explicit_thrift_db_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside_tmp:
            root = Path(tmp)
            outside_db = Path(outside_tmp) / "thrift.sqlite"
            _create_thrift_db(outside_db)
            link = root / "linked-thrift.sqlite"
            os.symlink(str(outside_db), str(link))
            start_run_data(root, "task", "small_patch")
            with self.assertRaises(GovernorServiceError) as ctx:
                sync_thrift_data(root, thrift_sqlite="linked-thrift.sqlite")
            self.assertEqual(ctx.exception.code, "thrift_db_not_found")

    def test_default_thrift_db_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside_tmp:
            root = Path(tmp)
            outside_db = Path(outside_tmp) / "thrift.sqlite"
            _create_thrift_db(outside_db)
            link = root / "state" / "thrift" / "thrift.sqlite"
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside_db), str(link))
            start_run_data(root, "task", "small_patch")
            with self.assertRaises(GovernorServiceError) as ctx:
                sync_thrift_data(root)
            self.assertEqual(ctx.exception.code, "thrift_db_not_found")

    def test_sync_skips_existing_middleware_hash_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = start_run_data(root, "task", "small_patch")
            record_tool_call_data(
                root,
                "thrift.file_window",
                target="README.md",
                success=True,
                tokens=7,
                run_id=started["run_id"],
                input_hash="hash1",
            )
            db = root / "state" / "thrift" / "thrift.sqlite"
            _create_thrift_db(db)
            conn = sqlite3.connect(str(db))
            try:
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "INSERT INTO economy_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", now, "", "", "file_window", "README.md", "README.md", "{}", "balanced", 7, 0, 0, 0, 1, "", "[]", "{}", "hash1"),
                )
                conn.commit()
            finally:
                conn.close()
            synced = sync_thrift_data(root, run_id=started["run_id"])
            self.assertEqual(synced["imported"], 0)
            self.assertGreaterEqual(synced["skipped_duplicates"], 1)
            status = status_data(root, run_id=started["run_id"], record_check=False)
            self.assertEqual(status["usage"]["thrift_calls"], 1)
            self.assertEqual(status["usage"]["est_tokens"], 7)

    def test_sync_warns_when_session_filter_matches_zero_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = os.environ.get("AGENT_SUITE_SESSION_ID")
            os.environ["AGENT_SUITE_SESSION_ID"] = "suite-123"
            try:
                start_run_data(root, "task", "small_patch")
            finally:
                if old is None:
                    os.environ.pop("AGENT_SUITE_SESSION_ID", None)
                else:
                    os.environ["AGENT_SUITE_SESSION_ID"] = old
            db = root / "state" / "thrift" / "thrift.sqlite"
            _create_thrift_db(db)
            conn = sqlite3.connect(str(db))
            try:
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "INSERT INTO economy_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", now, "", "different-session", "file_window", "README.md", "README.md", "{}", "balanced", 7, 0, 0, 0, 1, "", "[]", "{}", "hash1"),
                )
                conn.commit()
            finally:
                conn.close()
            payload = sync_thrift_data(root)
            self.assertEqual(payload["imported"], 0)
            self.assertIn("warnings", payload)
            self.assertIn("suite-123", payload["warnings"][0])


if __name__ == "__main__":
    unittest.main()
