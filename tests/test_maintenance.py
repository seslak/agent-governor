import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.ledger import connect_database, has_fts_table, upsert_event_fts, upsert_run_fts
from agent_governor.service import (
    GovernorServiceError,
    finish_run_data,
    maintenance_data,
    record_event_data,
    record_test_data,
    start_run_data,
)
from agent_governor.utils import make_run_id


class MaintenanceTests(unittest.TestCase):
    def test_export_jsonl_rejects_absolute_outside_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            outside = root.parent / "out.jsonl"
            with self.assertRaises(GovernorServiceError) as ctx:
                maintenance_data(root, "export_jsonl", export_path=str(outside))
            self.assertEqual(ctx.exception.code, "export_path_outside_root")
            self.assertFalse(outside.exists())

    def test_export_jsonl_rejects_parent_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            with self.assertRaises(GovernorServiceError):
                maintenance_data(root, "export_jsonl", export_path="../out.jsonl")

    def test_export_jsonl_rejects_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside_tmp:
            root = Path(tmp)
            outside = Path(outside_tmp)
            start_run_data(root, "task", "small_patch")
            link = root / "exports-link"
            os.symlink(str(outside), str(link), target_is_directory=True)
            with self.assertRaises(GovernorServiceError) as ctx:
                maintenance_data(root, "export_jsonl", export_path="exports-link/out.jsonl")
            self.assertEqual(ctx.exception.code, "export_path_outside_root")
            self.assertFalse((outside / "out.jsonl").exists())

    def test_export_jsonl_relative_inside_root_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            payload = maintenance_data(root, "export_jsonl", export_path="exports/out.jsonl")
            self.assertTrue(Path(payload["export_path"]).exists())

    def test_export_jsonl_default_path_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            payload = maintenance_data(root, "export_jsonl")
            self.assertEqual(Path(payload["export_path"]), root / "state" / "governor" / "runs.jsonl")

    def test_prune_old_events_removes_fts_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            record_event_data(root, "tool_call", {"tool": "thrift.file_window", "path": "README.md"})
            old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with connect_database(root) as conn:
                conn.execute("UPDATE run_events SET ts = ?", (old_ts,))
                before = conn.execute("SELECT COUNT(*) AS c FROM run_events").fetchone()["c"]
                self.assertGreater(before, 0)
            payload = maintenance_data(root, "prune_old_events_apply", confirm=True, prune_older_than_days=30)
            self.assertGreaterEqual(payload["deleted_count"], 1)
            with connect_database(root) as conn:
                after = conn.execute("SELECT COUNT(*) AS c FROM run_events").fetchone()["c"]
                self.assertEqual(after, 0)
                if has_fts_table(conn, "run_event_fts"):
                    self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_event_fts").fetchone()["c"], 0)

    def test_prune_dry_run_counts_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_run_data(root, "task", "small_patch")
            record_event_data(root, "tool_call", {"tool": "thrift.file_window", "path": "README.md"})
            old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with connect_database(root) as conn:
                conn.execute("UPDATE run_events SET ts = ?", (old_ts,))
            payload = maintenance_data(root, "prune_old_events_dry_run", prune_older_than_days=30)
            self.assertEqual(payload["count"], 1)
            with connect_database(root) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_events").fetchone()["c"], 1)

    def test_stale_runs_threshold_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = start_run_data(root, "stale", "small_patch", allow_parallel=True)
            fresh = start_run_data(root, "fresh", "small_patch", allow_parallel=True)
            old_ts = (datetime.now(timezone.utc) - timedelta(minutes=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with connect_database(root) as conn:
                conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (old_ts, stale["run_id"]))
            payload = maintenance_data(root, "stale_runs", stale_after_minutes=60)
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["stale_runs"][0]["run_id"], stale["run_id"])
            self.assertNotEqual(payload["stale_runs"][0]["run_id"], fresh["run_id"])

    def test_prune_old_runs_requires_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = start_run_data(root, "task", "small_patch")
            finish_run_data(root, status="success", run_id=run["run_id"])
            with self.assertRaises(GovernorServiceError) as ctx:
                maintenance_data(root, "prune_old_runs_apply", prune_runs_older_than_days=1)
            self.assertEqual(ctx.exception.code, "confirmation_required")

    def test_prune_old_runs_never_touches_active_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = start_run_data(root, "task", "small_patch")
            old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with connect_database(root) as conn:
                conn.execute("UPDATE runs SET started_at = ?, updated_at = ? WHERE run_id = ?", (old_ts, old_ts, run["run_id"]))
            payload = maintenance_data(root, "prune_old_runs_apply", confirm=True, prune_runs_older_than_days=90)
            self.assertEqual(payload["deleted_count"], 0)
            with connect_database(root) as conn:
                row = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run["run_id"],)).fetchone()
            self.assertEqual(str(row["status"]), "active")

    def test_prune_old_runs_cascades_all_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_run = start_run_data(root, "old", "small_patch")
            record_event_data(root, "memory_record", {"note": "old-event"}, run_id=old_run["run_id"])
            record_test_data(root, "python -m unittest", 1, summary="failed", run_id=old_run["run_id"])
            finish_run_data(root, status="failed", run_id=old_run["run_id"], final_summary="old")

            fresh_run = start_run_data(root, "fresh", "small_patch")
            finish_run_data(root, status="success", run_id=fresh_run["run_id"], final_summary="fresh")

            old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
            old_event_id = ""
            with connect_database(root) as conn:
                conn.execute(
                    "UPDATE runs SET started_at = ?, updated_at = ?, finished_at = ? WHERE run_id = ?",
                    (old_ts, old_ts, old_ts, old_run["run_id"]),
                )
                conn.execute(
                    "INSERT INTO run_patches(patch_id, run_id, ts, files_changed, lines_added, lines_deleted, risk_level, summary, diff_hash, data_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (make_run_id(), old_run["run_id"], old_ts, 1, 2, 1, "medium", "patch", "hash", "{}"),
                )
                conn.execute(
                    "INSERT INTO diagnostic_state(run_id, tool_name, state_hash, consecutive_no_change, state_payload_json, updated_at) VALUES(?,?,?,?,?,?)",
                    (old_run["run_id"], "governor_check_budget", "abc", 2, "{}", old_ts),
                )
                event_row = conn.execute(
                    "SELECT event_id, salience_text, query_text, result_summary, target, path FROM run_events WHERE run_id = ? LIMIT 1",
                    (old_run["run_id"],),
                ).fetchone()
                if event_row is not None and has_fts_table(conn, "run_event_fts"):
                    old_event_id = str(event_row["event_id"])
                    upsert_event_fts(
                        conn,
                        str(event_row["event_id"]),
                        old_run["run_id"],
                        str(event_row["salience_text"] or ""),
                        str(event_row["query_text"] or ""),
                        str(event_row["result_summary"] or ""),
                        str(event_row["target"] or ""),
                        str(event_row["path"] or ""),
                    )
                if has_fts_table(conn, "run_fts"):
                    upsert_run_fts(conn, old_run["run_id"], "old", "old")
            payload = maintenance_data(root, "prune_old_runs_apply", confirm=True, prune_runs_older_than_days=90)
            self.assertEqual(payload["deleted_count"], 1)
            with connect_database(root) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM runs WHERE run_id = ?", (old_run["run_id"],)).fetchone()["c"], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_events WHERE run_id = ?", (old_run["run_id"],)).fetchone()["c"], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_tests WHERE run_id = ?", (old_run["run_id"],)).fetchone()["c"], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_patches WHERE run_id = ?", (old_run["run_id"],)).fetchone()["c"], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM diagnostic_state WHERE run_id = ?", (old_run["run_id"],)).fetchone()["c"], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM runs WHERE run_id = ?", (fresh_run["run_id"],)).fetchone()["c"], 1)
                if has_fts_table(conn, "run_fts"):
                    self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_fts WHERE run_id = ?", (old_run["run_id"],)).fetchone()["c"], 0)
                if old_event_id and has_fts_table(conn, "run_event_fts"):
                    self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM run_event_fts WHERE event_id = ?", (old_event_id,)).fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main()
