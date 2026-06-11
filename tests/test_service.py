import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.ledger import append_event, connect_database, new_run
from agent_governor.patch_guard import PatchStats
from agent_governor.service import (
    GovernorServiceError,
    _apply_governance_escalation,
    _detect_repeated_governance_loop,
    _insert_event,
    _ledger_from_db,
    _require_run_row,
    _resolve_finish_status,
    _set_run_fields,
    _update_diagnostic_state,
    check_budget_data,
    finish_run_data,
    get_run_data,
    maintenance_data,
    patch_check_data,
    recent_events_data,
    recent_runs_data,
    record_event_data,
    record_test_data,
    record_tool_call_data,
    search_events_data,
    search_runs_data,
    start_run_data,
    stats_data,
    status_data,
)


class _JsonExtractFallbackConnection:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._conn.__exit__(exc_type, exc_val, exc_tb)

    def execute(self, sql, params=()):
        if "json_extract(data_json, '$.session_id')" in sql:
            raise sqlite3.OperationalError("json_extract unavailable")
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class ServiceTests(unittest.TestCase):
    def _iso_ago(self, *, days: int = 0, minutes: int = 0) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days, minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _start(self, root: Path, task: str = "task", profile: str = "small_patch", allow_parallel: bool = False):
        return start_run_data(root, task, profile, allow_parallel=allow_parallel)

    def test_consecutive_no_change_forces_stop(self) -> None:
        decision = _apply_governance_escalation(
            {"action": "continue", "risk": "low", "warnings": [], "recommendation": ""},
            {"stable": True, "state_hash": "abc", "consecutive_no_change": 3},
            False,
        )
        self.assertEqual(decision["action"], "stop")

    def test_loop_detected_warns(self) -> None:
        decision = _apply_governance_escalation(
            {"action": "continue", "risk": "low", "warnings": [], "recommendation": ""},
            {"stable": True, "state_hash": "abc", "consecutive_no_change": 2},
            True,
        )
        self.assertEqual(decision["action"], "warn")

    def test_governance_loop_warning_deduplicates(self) -> None:
        decision = _apply_governance_escalation(
            {
                "action": "continue",
                "risk": "low",
                "warnings": ["Repeated governor checks without progress detected. Stop checking and either finish the run or perform the next required action."],
                "recommendation": "",
            },
            {"stable": True, "state_hash": "abc", "consecutive_no_change": 2},
            True,
        )
        self.assertEqual(
            decision["warnings"].count(
                "Repeated governor checks without progress detected. Stop checking and either finish the run or perform the next required action."
            ),
            1,
        )

    def test_resolve_finish_status_invalid(self) -> None:
        with self.assertRaises(GovernorServiceError):
            _resolve_finish_status("bad", None)

    def test_resolve_finish_status_conflict(self) -> None:
        with self.assertRaises(GovernorServiceError) as ctx:
            _resolve_finish_status("success", "failed")
        self.assertEqual(ctx.exception.code, "conflicting_finish_args")

    def test_resolve_finish_status_accepts_result_alias(self) -> None:
        self.assertEqual(_resolve_finish_status(None, "success"), "success")

    def test_set_run_fields_rejects_unknown_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = self._start(root)
            with connect_database(root) as conn:
                with self.assertRaises(GovernorServiceError) as ctx:
                    _set_run_fields(conn, started["run_id"], {"not_a_column": 1})
            self.assertEqual(ctx.exception.code, "internal_error")

    def test_maintenance_unknown_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(GovernorServiceError) as ctx:
                maintenance_data(Path(tmp), "missing")
            self.assertEqual(ctx.exception.code, "invalid_arguments")

    def test_maintenance_doctor_dispatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = maintenance_data(Path(tmp), "doctor")
            self.assertEqual(payload["maintenance_action"], "doctor")
            self.assertIn("version", payload)

    def test_update_diagnostic_state_stable_on_identical_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = self._start(root)
            with connect_database(root) as conn:
                row = _require_run_row(conn, started["run_id"])
                ledger = _ledger_from_db(conn, row)
                stats = PatchStats(0, 0, 0, 0, [], None, 0)
                first = _update_diagnostic_state(conn, started["run_id"], ledger, "governor_check_budget", stats)
                second = _update_diagnostic_state(conn, started["run_id"], ledger, "governor_check_budget", stats)
            self.assertFalse(first["stable"])
            self.assertEqual(first["consecutive_no_change"], 0)
            self.assertTrue(second["stable"])
            self.assertEqual(second["consecutive_no_change"], 1)

    def test_update_diagnostic_state_resets_after_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = self._start(root)
            with connect_database(root) as conn:
                row = _require_run_row(conn, started["run_id"])
                ledger = _ledger_from_db(conn, row)
                stats = PatchStats(0, 0, 0, 0, [], None, 0)
                _update_diagnostic_state(conn, started["run_id"], ledger, "governor_check_budget", stats)
                _update_diagnostic_state(conn, started["run_id"], ledger, "governor_check_budget", stats)
            record_event_data(root, "memory_record", {"note": "progress"}, run_id=started["run_id"])
            with connect_database(root) as conn:
                row = _require_run_row(conn, started["run_id"])
                ledger = _ledger_from_db(conn, row)
                reset = _update_diagnostic_state(conn, started["run_id"], ledger, "governor_check_budget", stats)
            self.assertFalse(reset["stable"])
            self.assertEqual(reset["consecutive_no_change"], 0)

    def test_detect_repeated_governance_loop_triggers_after_three_checks(self) -> None:
        ledger = new_run("task", "small_patch")
        for _ in range(3):
            append_event(ledger, "governor_call", {"tool": "governor_check_budget", "category": "governance_check"})
        self.assertTrue(_detect_repeated_governance_loop(ledger))

    def test_detect_repeated_governance_loop_progress_suppresses(self) -> None:
        ledger = new_run("task", "small_patch")
        append_event(ledger, "governor_call", {"tool": "governor_check_budget", "category": "governance_check"})
        append_event(ledger, "governor_call", {"tool": "governor_check_budget", "category": "governance_check"})
        append_event(ledger, "memory_record", {"note": "progress"})
        append_event(ledger, "governor_call", {"tool": "governor_check_budget", "category": "governance_check"})
        self.assertFalse(_detect_repeated_governance_loop(ledger))

    def test_search_runs_like_fallback_when_fts_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root, task="needle run")
            finish_run_data(root, status="success", run_id=run["run_id"], final_summary="needle summary")
            with mock.patch("agent_governor.service.has_fts_table", return_value=False):
                payload = search_runs_data(root, "needle", limit=10)
            self.assertFalse(payload["fts_used"])
            self.assertGreaterEqual(payload["count"], 1)

    def test_search_events_like_fallback_when_fts_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start(root)
            record_event_data(root, "memory_record", {"detail": "needle-event"})
            with mock.patch("agent_governor.service.has_fts_table", return_value=False):
                payload = search_events_data(root, "needle-event", limit=10)
            self.assertFalse(payload["fts_used"])
            self.assertEqual(payload["count"], 1)

    def test_parallel_runs_with_explicit_run_ids_keep_counters_independent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._start(root, task="first", allow_parallel=True)
            second = self._start(root, task="second", allow_parallel=True)
            record_tool_call_data(root, "thrift.file_window", target="a.py", tokens=3, run_id=first["run_id"])
            record_tool_call_data(root, "thrift.file_window", target="b.py", tokens=5, run_id=second["run_id"])
            first_run = get_run_data(root, first["run_id"], include_events=True)
            second_run = get_run_data(root, second["run_id"], include_events=True)
            self.assertEqual(first_run["run"]["tool_call_count"], 1)
            self.assertEqual(second_run["run"]["tool_call_count"], 1)
            self.assertEqual(first_run["events"][0]["data"]["target"], "a.py")
            self.assertEqual(second_run["events"][0]["data"]["target"], "b.py")

    def test_status_read_only_skips_mutation_and_diagnostic_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            with connect_database(root) as conn:
                before = _require_run_row(conn, run["run_id"])
                before_decision = str(before["decision"] or "")
                before_updated = str(before["updated_at"] or "")
                before_governor_calls = int(before["governor_call_count"] or 0)
            payload = status_data(root, run_id=run["run_id"], diagnostic_tool="governor_status", record_check=False)
            self.assertTrue(payload["read_only"])
            with connect_database(root) as conn:
                after = _require_run_row(conn, run["run_id"])
                diag_count = int(
                    conn.execute("SELECT COUNT(*) AS c FROM diagnostic_state WHERE run_id = ?", (run["run_id"],)).fetchone()["c"]
                )
            self.assertEqual(str(after["decision"] or ""), before_decision)
            self.assertEqual(str(after["updated_at"] or ""), before_updated)
            self.assertEqual(int(after["governor_call_count"] or 0), before_governor_calls)
            self.assertEqual(diag_count, 0)

    def test_check_budget_read_only_skips_mutation_and_diagnostic_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            with connect_database(root) as conn:
                before = _require_run_row(conn, run["run_id"])
                before_decision = str(before["decision"] or "")
                before_updated = str(before["updated_at"] or "")
                before_governor_calls = int(before["governor_call_count"] or 0)
            payload = check_budget_data(root, run_id=run["run_id"], diagnostic_tool="governor_check_budget", record_check=False)
            self.assertTrue(payload["read_only"])
            with connect_database(root) as conn:
                after = _require_run_row(conn, run["run_id"])
                diag_count = int(
                    conn.execute("SELECT COUNT(*) AS c FROM diagnostic_state WHERE run_id = ?", (run["run_id"],)).fetchone()["c"]
                )
            self.assertEqual(str(after["decision"] or ""), before_decision)
            self.assertEqual(str(after["updated_at"] or ""), before_updated)
            self.assertEqual(int(after["governor_call_count"] or 0), before_governor_calls)
            self.assertEqual(diag_count, 0)

    def test_record_event_finished_run_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            finish_run_data(root, status="success", run_id=run["run_id"])
            with self.assertRaises(GovernorServiceError) as ctx:
                record_event_data(root, "memory_record", {"note": "x"}, run_id=run["run_id"])
            self.assertEqual(ctx.exception.code, "run_not_active")

    def test_finish_run_explicit_run_id_can_finish_older_active_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._start(root, task="first", allow_parallel=True)
            second = self._start(root, task="second", allow_parallel=True)
            finish_run_data(root, status="success", run_id=first["run_id"])
            self.assertEqual(get_run_data(root, first["run_id"])["run"]["status"], "success")
            self.assertEqual(get_run_data(root, second["run_id"])["run"]["status"], "active")

    def test_omitted_run_id_targets_newest_active_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._start(root, task="first", allow_parallel=True)
            second = self._start(root, task="second", allow_parallel=True)
            old_ts = self._iso_ago(minutes=5)
            with connect_database(root) as conn:
                conn.execute("UPDATE runs SET started_at = ?, updated_at = ? WHERE run_id = ?", (old_ts, old_ts, first["run_id"]))
            record_event_data(root, "memory_record", {"note": "newest"})
            first_events = get_run_data(root, first["run_id"], include_events=True)
            second_events = get_run_data(root, second["run_id"], include_events=True)
            self.assertEqual(len(first_events["events"]), 0)
            self.assertEqual(len(second_events["events"]), 1)
            self.assertEqual(second_events["events"][0]["data"]["note"], "newest")

    def test_check_budget_uses_live_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start(root)
            diff_small = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n+one\n"
            diff_big = (
                "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n+one\n+two\n"
                "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n-three\n"
            )
            with mock.patch("agent_governor.service.get_git_diff", side_effect=[diff_small, diff_big]):
                patch_check_data(root)
                payload = check_budget_data(root)
            self.assertEqual(payload["usage"]["files_changed"], 2)
            self.assertEqual(payload["usage"]["lines_added"], 2)
            self.assertEqual(payload["usage"]["lines_deleted"], 1)

    def test_patch_check_counts_untracked_files_against_zero_file_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root, profile="architecture_review")
            with mock.patch("agent_governor.service.get_git_diff", return_value=""), mock.patch(
                "agent_governor.service.get_untracked_files",
                return_value=["new_file.py"],
            ):
                payload = patch_check_data(root, run_id=run["run_id"])
            self.assertEqual(payload["stats"]["files_changed"], 1)
            self.assertIn("new_file.py", payload["stats"]["files"])
            self.assertIn("untracked files counted: 1", payload["warnings"])
            self.assertEqual(payload["risk"], "high")

    def test_get_run_events_limit_truncates_with_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            for idx in range(5):
                record_event_data(root, "memory_record", {"note": "note-{0}".format(idx)})
            payload = get_run_data(root, run["run_id"], include_events=True, events_limit=2)
            self.assertTrue(payload["events_truncated"])
            self.assertEqual(payload["events_total"], 5)
            self.assertEqual([event["data"]["note"] for event in payload["events"]], ["note-3", "note-4"])

    def test_recent_events_offset_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start(root)
            ids = []
            for idx in range(3):
                result = record_event_data(root, "memory_record", {"note": "event-{0}".format(idx)})
                ids.append(result["event_id"])
            page0 = recent_events_data(root, limit=1, offset=0)
            page1 = recent_events_data(root, limit=1, offset=1)
            self.assertEqual(page0["count"], 1)
            self.assertEqual(page1["count"], 1)
            self.assertNotEqual(page0["events"][0]["event_id"], page1["events"][0]["event_id"])
            self.assertEqual(page0["events"][0]["data"]["note"], "event-2")
            self.assertEqual(page1["events"][0]["data"]["note"], "event-1")

    def test_status_echoes_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = os.environ.get("AGENT_SUITE_SESSION_ID")
            os.environ["AGENT_SUITE_SESSION_ID"] = "suite-123"
            try:
                run = self._start(root)
                payload = status_data(root, run_id=run["run_id"])
            finally:
                if old is None:
                    os.environ.pop("AGENT_SUITE_SESSION_ID", None)
                else:
                    os.environ["AGENT_SUITE_SESSION_ID"] = old
            self.assertEqual(run["session_id"], "suite-123")
            self.assertEqual(payload["session_id"], "suite-123")

    def test_record_tool_call_explicit_input_hash_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            result = record_tool_call_data(root, "thrift.file_window", target="README.md", detail="ok", run_id=run["run_id"], input_hash="hash-explicit")
            event = get_run_data(root, run["run_id"], include_events=True)["events"][0]
            self.assertTrue(result["appended"])
            self.assertEqual(event["input_hash"], "hash-explicit")

    def test_record_tool_call_derived_input_hash_remains_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            record_tool_call_data(root, "thrift.file_window", target="README.md", detail="ok", run_id=run["run_id"])
            event = get_run_data(root, run["run_id"], include_events=True)["events"][0]
            self.assertTrue(event["input_hash"])

    def test_recent_runs_filters_by_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = os.environ.get("AGENT_SUITE_SESSION_ID")
            try:
                os.environ["AGENT_SUITE_SESSION_ID"] = "session-a"
                first = self._start(root, task="first")
                finish_run_data(root, status="success", run_id=first["run_id"])
                os.environ["AGENT_SUITE_SESSION_ID"] = "session-b"
                second = self._start(root, task="second")
                finish_run_data(root, status="success", run_id=second["run_id"])
            finally:
                if old is None:
                    os.environ.pop("AGENT_SUITE_SESSION_ID", None)
                else:
                    os.environ["AGENT_SUITE_SESSION_ID"] = old
            payload = recent_runs_data(root, limit=10, session_id="session-b")
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["runs"][0]["run_id"], second["run_id"])

    def test_recent_runs_session_filter_like_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = os.environ.get("AGENT_SUITE_SESSION_ID")
            try:
                os.environ["AGENT_SUITE_SESSION_ID"] = "session-a"
                first = self._start(root, task="first")
                finish_run_data(root, status="success", run_id=first["run_id"])
                os.environ["AGENT_SUITE_SESSION_ID"] = "session-b"
                second = self._start(root, task="second")
                finish_run_data(root, status="success", run_id=second["run_id"])
            finally:
                if old is None:
                    os.environ.pop("AGENT_SUITE_SESSION_ID", None)
                else:
                    os.environ["AGENT_SUITE_SESSION_ID"] = old
            with mock.patch(
                "agent_governor.service.connect_database",
                side_effect=lambda path: _JsonExtractFallbackConnection(connect_database(path)),
            ):
                payload = recent_runs_data(root, limit=10, session_id="session-a")
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["runs"][0]["run_id"], first["run_id"])

    def test_finish_run_write_report_generates_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            record_test_data(root, "python -m unittest", 1, summary="failed suite", run_id=run["run_id"])
            diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n+line\n"
            with mock.patch("agent_governor.service.get_git_diff", return_value=diff):
                patch_check_data(root, run_id=run["run_id"])
            payload = finish_run_data(root, status="failed", run_id=run["run_id"], final_summary="done", write_report=True)
            report = Path(payload["report_path"])
            text = report.read_text(encoding="utf-8")
            self.assertTrue(report.exists())
            self.assertIn("# Run", text)
            self.assertIn("## Budget utilization", text)
            self.assertIn("## Decision timeline", text)
            self.assertIn("## Patches", text)
            self.assertIn("## Tests", text)
            self.assertIn("## Final summary", text)
            self.assertIn("done", text)

    def test_finish_run_without_report_has_no_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            payload = finish_run_data(root, status="success", run_id=run["run_id"])
            self.assertNotIn("report_path", payload)

    def test_stats_aggregates_profiles_and_excludes_old_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._start(root, task="first", profile="small_patch")
            record_tool_call_data(root, "thrift.file_window", target="a.py", tokens=10, run_id=first["run_id"])
            finish_run_data(root, status="success", run_id=first["run_id"], final_summary="first")

            second = self._start(root, task="second", profile="feature_work")
            record_tool_call_data(root, "thrift.file_window", target="b.py", tokens=20, run_id=second["run_id"])
            finish_run_data(root, status="stopped", run_id=second["run_id"], final_summary="second")

            old_run = self._start(root, task="old", profile="small_patch")
            finish_run_data(root, status="failed", run_id=old_run["run_id"], final_summary="old")

            old_ts = self._iso_ago(days=60)
            with connect_database(root) as conn:
                conn.execute(
                    "UPDATE runs SET duration_ms = 60000, files_changed_count = 2, decision = 'warn' WHERE run_id = ?",
                    (first["run_id"],),
                )
                conn.execute(
                    "UPDATE runs SET duration_ms = 120000, files_changed_count = 4, decision = 'stop' WHERE run_id = ?",
                    (second["run_id"],),
                )
                conn.execute(
                    "UPDATE runs SET started_at = ?, updated_at = ?, finished_at = ?, duration_ms = 30000 WHERE run_id = ?",
                    (old_ts, old_ts, old_ts, old_run["run_id"]),
                )
            payload = stats_data(root, since_days=30)
            profiles = {row["profile"]: row for row in payload["profiles"]}
            self.assertEqual(payload["totals"]["run_count"], 2)
            self.assertEqual(payload["totals"]["success_count"], 1)
            self.assertEqual(payload["totals"]["stopped_count"], 1)
            self.assertIn("small_patch", profiles)
            self.assertIn("feature_work", profiles)
            self.assertEqual(profiles["small_patch"]["run_count"], 1)
            self.assertEqual(profiles["feature_work"]["run_count"], 1)

    def test_insert_event_retries_on_seq_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self._start(root)
            record_event_data(root, "memory_record", {"note": "first"}, run_id=run["run_id"])
            with connect_database(root) as conn:
                with mock.patch("agent_governor.service._next_event_seq", side_effect=[1, 2]):
                    event_id = _insert_event(
                        conn,
                        run["run_id"],
                        "memory_record",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        True,
                        "",
                        "",
                        0,
                        0,
                        "",
                        "",
                        None,
                        "",
                        "",
                        False,
                        {"note": "second"},
                    )
                row = conn.execute("SELECT seq FROM run_events WHERE event_id = ?", (event_id,)).fetchone()
            self.assertEqual(int(row["seq"]), 2)


if __name__ == "__main__":
    unittest.main()
