#!/usr/bin/env python3
"""Smoke test for Agent Governor MCP stdio gateway server."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict


ROOT = Path(__file__).resolve().parent
SERVER = ROOT / "src" / "agent_governor" / "mcp_server.py"
TIMEOUT_SECONDS = 15


class JsonRpcClient:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.stdout_queue: "queue.Queue[str]" = queue.Queue()
        self.stderr_lines = []
        self._stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._next_id = 1

    def _pump_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.stdout_queue.put(line)

    def _pump_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.stderr_lines.append(line.rstrip("\n"))

    def request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}

        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()

        while True:
            try:
                raw = self.stdout_queue.get(timeout=TIMEOUT_SECONDS)
            except queue.Empty as exc:
                raise AssertionError(
                    "Timed out waiting for MCP response to method '{0}'. stderr={1}".format(
                        method,
                        "\n".join(self.stderr_lines),
                    )
                ) from exc
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if message.get("id") == request_id:
                return message


def _gateway_call(client: JsonRpcClient, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    response = client.request(
        "tools/call",
        {"name": "governor", "arguments": {"action": action, "params": params}},
    )
    if "error" in response:
        raise AssertionError("tools/call returned RPC error for {0}: {1}".format(action, response["error"]))
    return response["result"]


def main() -> int:
    env = dict(os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        env["AGENT_GOVERNOR_ROOT"] = tmp
        process = subprocess.Popen(
            [sys.executable, str(SERVER)],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        client = JsonRpcClient(process)

        try:
            init = client.request("initialize", {"protocolVersion": "2025-06-18"})
            assert "result" in init, init

            listed = client.request("tools/list", {})
            assert "result" in listed, listed
            names = [tool["name"] for tool in listed["result"]["tools"]]
            assert names == ["governor"], names

            doctor = _gateway_call(client, "doctor", {})
            assert doctor["isError"] is False

            version = _gateway_call(client, "version", {})
            assert version["isError"] is False

            profiles = _gateway_call(client, "list_profiles", {})
            assert profiles["isError"] is False

            start = _gateway_call(client, "start_run", {"task": "mcp smoke", "profile": "small_patch"})
            assert start["isError"] is False
            run_id = start["structuredContent"]["run_id"]

            _gateway_call(client, "record_tool_call", {"tool": "thrift.file_window", "target": "README.md", "success": True, "tokens": 5})
            _gateway_call(client, "record_test", {"command": "python -m unittest", "exit_code": 0, "summary": "ok"})
            _gateway_call(client, "patch_check", {})
            _gateway_call(client, "check_budget", {})
            _gateway_call(client, "status", {})

            recent_runs = _gateway_call(client, "recent_runs", {"limit": 5})
            assert recent_runs["isError"] is False

            get_run = _gateway_call(client, "get_run", {"run_id": run_id, "include_events": True})
            assert get_run["isError"] is False

            search_runs = _gateway_call(client, "search_runs", {"query": "mcp smoke", "limit": 5})
            assert search_runs["isError"] is False

            recent_events = _gateway_call(client, "recent_events", {"limit": 10})
            assert recent_events["isError"] is False

            event_id = recent_events["structuredContent"]["events"][0]["event_id"]
            get_event = _gateway_call(client, "get_event", {"event_id": event_id})
            assert get_event["isError"] is False

            search_events = _gateway_call(client, "search_events", {"query": "README", "limit": 10})
            assert search_events["isError"] is False

            maintenance = _gateway_call(client, "maintenance", {"action": "doctor"})
            assert maintenance["isError"] is False

            sync = _gateway_call(client, "sync_thrift", {})
            assert sync["isError"] is True

            stats = _gateway_call(client, "stats", {"since_days": 30})
            assert stats["isError"] is False

            finish = _gateway_call(client, "finish_run", {"result": "success", "write_report": True})
            assert finish["isError"] is False
            assert Path(finish["structuredContent"]["report_path"]).exists()

            shutdown = client.request("shutdown", {})
            assert "result" in shutdown
        finally:
            try:
                process.wait(timeout=TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    print("OK: Agent Governor MCP smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
