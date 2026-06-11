import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor import __version__
from agent_governor import mcp_server


def structured(result):
    return result.get("structuredContent", {})


def call_action(action, params=None, root=None):
    return mcp_server.handle_tool_call("governor", {"action": action, "params": params or {}}, root or Path.cwd())


class _FakeLoopDecision:
    def __init__(self, triggered):
        self.triggered = bool(triggered)


class _FakeSalienceModule:
    class ActionEvent:
        def __init__(self, tool, target, detail="", tokens=0):
            self.tool = tool
            self.target = target
            self.detail = detail
            self.tokens = int(tokens)

    @staticmethod
    def detect_repeated_target_loop(events, threshold=0.6, min_count=3):
        del threshold, min_count
        return _FakeLoopDecision(triggered=len(events) >= 3)


class McpServerGatewayTests(unittest.TestCase):
    def _start_run(self, root, profile="research_only"):
        result = call_action("start_run", {"task": "mcp run", "profile": profile}, root)
        self.assertFalse(result["isError"], result)
        return structured(result)

    def test_tools_list_exposes_only_gateway(self):
        names = [tool["name"] for tool in mcp_server.TOOLS]
        self.assertEqual(names, ["governor"])
        schema = mcp_server.TOOLS[0]["inputSchema"]
        self.assertEqual(schema["required"], ["action"])

    def test_tools_list_schema_is_copilot_safe_subset(self):
        forbidden = set(mcp_server.FORBIDDEN_SCHEMA_KEYS)
        supported = set(mcp_server.SUPPORTED_SCHEMA_KEYS)
        stack = [(mcp_server.TOOLS[0].get("inputSchema", {}), None)]
        while stack:
            current, parent_key = stack.pop()
            if isinstance(current, dict):
                for key, value in current.items():
                    if parent_key != "properties":
                        self.assertNotIn(key, forbidden)
                        self.assertIn(key, supported)
                    stack.append((value, key))
            elif isinstance(current, list):
                stack.extend((item, parent_key) for item in current)

    def test_gateway_doctor_version_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doctor = call_action("doctor", {}, root)
            self.assertFalse(doctor["isError"])
            doctor_payload = structured(doctor)
            self.assertEqual(doctor_payload["version"], __version__)
            self.assertEqual(doctor_payload["root"], str(root.resolve()))
            self.assertEqual(doctor_payload["action"], "doctor")
            self.assertTrue(doctor_payload["gateway"])

            version = call_action("version", {}, root)
            self.assertFalse(version["isError"])
            self.assertEqual(structured(version)["version"], __version__)

            profiles = call_action("list_profiles", {}, root)
            self.assertFalse(profiles["isError"])
            self.assertIn("profiles", structured(profiles))
            self.assertIn("maintenance_work", structured(profiles)["profiles"])

    def test_unknown_action_returns_structured_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = call_action("not_real", {}, root)
            self.assertTrue(result["isError"])
            payload = structured(result)
            self.assertEqual(payload["error"], "unknown_action")
            self.assertIn("available_actions", payload.get("details", {}))

    def test_ping_returns_empty_result(self):
        message = {"id": 1, "method": "ping", "params": {}}
        with mock.patch("agent_governor.mcp_server.ok") as ok_mock:
            mcp_server.handle_request(message)
        ok_mock.assert_called_once_with(1, {})

    def test_initialize_unknown_protocol_version_falls_back(self):
        with mock.patch("agent_governor.mcp_server.ok") as ok_mock:
            mcp_server.handle_request({"id": 1, "method": "initialize", "params": {"protocolVersion": "1900-01-01"}})
        payload = ok_mock.call_args[0][1]
        self.assertEqual(payload["protocolVersion"], mcp_server.PROTOCOL_VERSION)

    def test_missing_action_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = mcp_server.handle_tool_call("governor", {}, Path(tmp))
            self.assertTrue(result["isError"])
            self.assertEqual(structured(result)["error"], "missing_action")

    def test_old_public_tool_name_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = mcp_server.handle_tool_call("governor_start_run", {"task": "mcp", "profile": "research_only"}, Path(tmp))
            self.assertTrue(result["isError"])
            payload = structured(result)
            self.assertEqual(payload["error"], "unsupported_tool")
            self.assertEqual(payload.get("details", {}).get("public_tool_count"), 1)

    def test_all_legacy_and_new_actions_through_gateway(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = self._start_run(root, profile="small_patch")
            run_id = started["run_id"]

            record_event = call_action("record_event", {"kind": "memory_record", "data": {"note": "x"}}, root)
            self.assertFalse(record_event["isError"], record_event)

            tool = call_action("record_tool_call", {"tool": "thrift.file_window", "target": "README.md", "success": True, "tokens": 7}, root)
            self.assertFalse(tool["isError"], tool)

            test = call_action("record_test", {"command": "python -m unittest", "exit_code": 0, "summary": "ok"}, root)
            self.assertFalse(test["isError"], test)

            patch = call_action("patch_check", {}, root)
            self.assertFalse(patch["isError"], patch)

            budget = call_action("check_budget", {}, root)
            self.assertFalse(budget["isError"], budget)

            status = call_action("status", {}, root)
            self.assertFalse(status["isError"], status)

            recent_runs = call_action("recent_runs", {"limit": 10}, root)
            self.assertFalse(recent_runs["isError"], recent_runs)
            self.assertGreaterEqual(structured(recent_runs)["count"], 1)

            get_run = call_action("get_run", {"run_id": run_id, "include_events": True}, root)
            self.assertFalse(get_run["isError"], get_run)
            self.assertEqual(structured(get_run)["run"]["run_id"], run_id)

            search_runs = call_action("search_runs", {"query": "mcp run", "limit": 10}, root)
            self.assertFalse(search_runs["isError"], search_runs)
            self.assertGreaterEqual(structured(search_runs)["count"], 1)

            recent_events = call_action("recent_events", {"limit": 20}, root)
            self.assertFalse(recent_events["isError"], recent_events)
            events_payload = structured(recent_events)
            self.assertGreaterEqual(events_payload["count"], 1)
            event_id = events_payload["events"][0]["event_id"]

            search_events = call_action("search_events", {"query": "README", "limit": 20}, root)
            self.assertFalse(search_events["isError"], search_events)
            self.assertGreaterEqual(structured(search_events)["count"], 1)

            get_event = call_action("get_event", {"event_id": event_id}, root)
            self.assertFalse(get_event["isError"], get_event)
            self.assertEqual(structured(get_event)["event"]["event_id"], event_id)

            maintenance = call_action("maintenance", {"action": "doctor"}, root)
            self.assertFalse(maintenance["isError"], maintenance)

            finish = call_action("finish_run", {"status": "success", "final_summary": "done"}, root)
            self.assertFalse(finish["isError"], finish)

            reset = call_action("reset_run", {"yes": True}, root)
            self.assertFalse(reset["isError"], reset)

    def test_start_run_with_maintenance_work_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = self._start_run(root, profile="maintenance_work")
            self.assertEqual(started["run"]["profile"], "maintenance_work")

    def test_consecutive_no_change_increments_and_resets_on_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start_run(root)
            first = structured(call_action("check_budget", {}, root))
            second = structured(call_action("check_budget", {}, root))
            third = structured(call_action("check_budget", {}, root))

            self.assertFalse(first["stable"])
            self.assertEqual(first["consecutive_no_change"], 0)
            self.assertTrue(second["stable"])
            self.assertEqual(second["consecutive_no_change"], 1)
            self.assertTrue(third["stable"])
            self.assertEqual(third["consecutive_no_change"], 2)

            tool_event = call_action("record_tool_call", {"tool": "thrift.workspace_info", "target": ".", "success": True}, root)
            self.assertFalse(tool_event["isError"], tool_event)

            reset = structured(call_action("check_budget", {}, root))
            self.assertFalse(reset["stable"])
            self.assertEqual(reset["consecutive_no_change"], 0)

    def test_repeated_governance_no_progress_escalates_warn_then_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start_run(root)
            first = structured(call_action("check_budget", {}, root))
            second = structured(call_action("check_budget", {}, root))
            third = structured(call_action("check_budget", {}, root))
            fourth = structured(call_action("check_budget", {}, root))

            self.assertEqual(first["consecutive_no_change"], 0)
            self.assertEqual(second["consecutive_no_change"], 1)
            self.assertEqual(third["consecutive_no_change"], 2)
            self.assertEqual(fourth["consecutive_no_change"], 3)
            self.assertEqual(third["decision"]["action"], "warn")
            self.assertEqual(fourth["decision"]["action"], "stop")
            self.assertTrue(any("Repeated governor checks without progress detected" in warning for warning in fourth["decision"]["warnings"]))
            text = call_action("check_budget", {}, root)["content"][0]["text"]
            self.assertIn("STOP:", text)

    def test_salience_backed_loop_detection_matches_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start_run(root)
            with mock.patch("agent_governor.service._load_optional_agent_salience", return_value=_FakeSalienceModule):
                first = structured(call_action("check_budget", {}, root))
                second = structured(call_action("check_budget", {}, root))
                third = structured(call_action("check_budget", {}, root))
                fourth = structured(call_action("check_budget", {}, root))
            self.assertEqual(first["decision"]["action"], "continue")
            self.assertIn(second["decision"]["action"], ("continue", "warn"))
            self.assertEqual(third["decision"]["action"], "warn")
            self.assertEqual(fourth["decision"]["action"], "stop")

    def test_finish_conflicting_status_result_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start_run(root)
            result = call_action("finish_run", {"status": "success", "result": "failed"}, root)
            self.assertTrue(result["isError"])
            self.assertEqual(structured(result)["error"], "conflicting_finish_args")

    def test_reset_without_yes_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._start_run(root)
            result = call_action("reset_run", {}, root)
            self.assertTrue(result["isError"])
            self.assertEqual(structured(result)["error"], "confirmation_required")

    def test_status_record_check_false_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = self._start_run(root)
            db_path = root / "state" / "governor" / "governor.sqlite"
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.row_factory = sqlite3.Row
                before = conn.execute("SELECT decision, governor_call_count FROM runs WHERE run_id = ?", (started["run_id"],)).fetchone()
            first = call_action("status", {"record_check": False}, root)
            second = call_action("status", {"record_check": False}, root)
            self.assertFalse(first["isError"], first)
            self.assertFalse(second["isError"], second)
            payload = structured(second)
            self.assertTrue(payload["read_only"])
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.row_factory = sqlite3.Row
                run = conn.execute("SELECT decision, governor_call_count FROM runs WHERE run_id = ?", (started["run_id"],)).fetchone()
                diag_count = conn.execute("SELECT COUNT(*) AS c FROM diagnostic_state WHERE run_id = ?", (started["run_id"],)).fetchone()["c"]
            self.assertEqual(str(run["decision"] or ""), str(before["decision"] or ""))
            self.assertEqual(int(run["governor_call_count"] or 0), 0)
            self.assertEqual(int(diag_count), 0)


if __name__ == "__main__":
    unittest.main()
