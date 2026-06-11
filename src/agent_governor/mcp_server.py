"""stdio MCP server for Agent Governor."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional

if __package__ in (None, ""):
    _THIS = Path(__file__).resolve()
    _SRC = _THIS.parents[1]
    if str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))
    from agent_governor import __version__ as PACKAGE_VERSION
    from agent_governor.service import (
        STATUS_CHOICES,
        GovernorServiceError,
        check_budget_data,
        doctor_data,
        finish_run_data,
        get_event_data,
        get_run_data,
        list_profiles_data,
        maintenance_data,
        patch_check_data,
        recent_events_data,
        recent_runs_data,
        record_event_data,
        record_test_data,
        record_tool_call_data,
        reset_run_data,
        search_events_data,
        search_runs_data,
        stats_data,
        start_run_data,
        status_data,
        sync_thrift_data,
        version_data,
    )
else:
    from . import __version__ as PACKAGE_VERSION
    from .service import (
        STATUS_CHOICES,
        GovernorServiceError,
        check_budget_data,
        doctor_data,
        finish_run_data,
        get_event_data,
        get_run_data,
        list_profiles_data,
        maintenance_data,
        patch_check_data,
        recent_events_data,
        recent_runs_data,
        record_event_data,
        record_test_data,
        record_tool_call_data,
        reset_run_data,
        search_events_data,
        search_runs_data,
        stats_data,
        start_run_data,
        status_data,
        sync_thrift_data,
        version_data,
    )


PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2025-06-18", "2025-03-26", "2024-11-05"}
SERVER_NAME = "agent-governor"
SERVER_TITLE = "Agent Governor"
SERVER_VERSION = PACKAGE_VERSION
_SHOULD_EXIT = False

SUPPORTED_SCHEMA_KEYS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "description",
}
FORBIDDEN_SCHEMA_KEYS = {
    "minimum",
    "maximum",
    "default",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "pattern",
    "anyOf",
    "oneOf",
    "allOf",
    "not",
    "const",
    "format",
    "examples",
    "nullable",
    "$ref",
    "$schema",
}


def get_mcp_root() -> Path:
    """Resolve MCP workspace root from environment or current directory."""
    raw = os.environ.get("AGENT_GOVERNOR_ROOT")
    base = Path(raw) if raw else Path.cwd()
    return base.resolve()


def _resolve_diff_root(server_root: Path, raw_root: Optional[str]) -> Path:
    if raw_root is None or raw_root == "" or raw_root == ".":
        return server_root
    requested = Path(raw_root)
    if requested.is_absolute():
        resolved = requested.resolve()
    else:
        resolved = (server_root / requested).resolve()
    if resolved == server_root or server_root in resolved.parents:
        return resolved
    raise GovernorServiceError(
        "root_outside_server_root",
        "Requested root is outside AGENT_GOVERNOR_ROOT.",
        details={"requested_root": str(resolved), "server_root": str(server_root)},
    )


def text_result(text: str, structured: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
        "isError": bool(is_error),
    }


def tool_error_result(error: str, message: str, details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"error": error, "message": message}
    if details:
        payload["details"] = details
    return text_result(message, payload, is_error=True)


def _decision_reason(decision: Dict[str, Any]) -> str:
    warnings = decision.get("warnings", [])
    if isinstance(warnings, list) and warnings:
        return str(warnings[-1])
    recommendation = decision.get("recommendation")
    if isinstance(recommendation, str) and recommendation:
        return recommendation
    return "governance constraints require attention"


def _diagnostic_continue_text(tool_name: str) -> str:
    if tool_name == "governor_check_budget":
        return (
            "PROCEED. Budget is within limits. Do not call this tool again until new tool calls, "
            "file changes, or test runs have occurred."
        )
    if tool_name == "governor_status":
        return (
            "PROCEED. Run is within limits. If planned work is complete, call governor_finish_run next. "
            "Do not call governor_status again until new events exist."
        )
    return "PROCEED. Patch size is within budget. Do not call this tool again unless the diff has changed."


def _diagnostic_text(tool_name: str, payload: Dict[str, Any]) -> str:
    decision = payload.get("decision", {})
    action = str(decision.get("action", "continue"))
    reason = _decision_reason(decision)

    if action == "stop":
        message = "STOP: {0}. Call governor_finish_run with the appropriate status and end this run.".format(reason)
    elif action == "ask_confirmation":
        message = "PAUSE: {0}. Ask the user before continuing.".format(reason)
    elif action == "warn":
        message = "PAUSE: {0}. Perform the next required action before running this check again.".format(reason)
    else:
        message = _diagnostic_continue_text(tool_name)

    try:
        consecutive = int(payload.get("consecutive_no_change", 0))
    except (TypeError, ValueError):
        consecutive = 0
    if consecutive >= 2:
        return "STABLE: no state change since last call. {0}".format(message)
    return message


def _require_object(arguments: Any) -> Dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise GovernorServiceError(
            "invalid_arguments",
            "Tool arguments must be a JSON object.",
        )
    return arguments


def _require_string(args: Dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise GovernorServiceError(
            "invalid_arguments",
            "Field '{0}' must be a non-empty string.".format(key),
            details={"field": key},
        )
    return value


def _optional_string(args: Dict[str, Any], key: str, default: str = "") -> str:
    value = args.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise GovernorServiceError(
            "invalid_arguments",
            "Field '{0}' must be a string.".format(key),
            details={"field": key},
        )
    return value


def _optional_bool(args: Dict[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key, default)
    if isinstance(value, bool):
        return value
    raise GovernorServiceError(
        "invalid_arguments",
        "Field '{0}' must be a boolean.".format(key),
        details={"field": key},
    )


def _optional_int(args: Dict[str, Any], key: str, default: int = 0) -> int:
    value = args.get(key, default)
    if isinstance(value, bool):
        raise GovernorServiceError(
            "invalid_arguments",
            "Field '{0}' must be an integer.".format(key),
            details={"field": key},
        )
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise GovernorServiceError(
            "invalid_arguments",
            "Field '{0}' must be an integer.".format(key),
            details={"field": key},
        ) from exc


def _optional_float(args: Dict[str, Any], key: str) -> Optional[float]:
    if key not in args or args.get(key) is None:
        return None
    value = args.get(key)
    if isinstance(value, bool):
        raise GovernorServiceError(
            "invalid_arguments",
            "Field '{0}' must be a number.".format(key),
            details={"field": key},
        )
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise GovernorServiceError(
            "invalid_arguments",
            "Field '{0}' must be a number.".format(key),
            details={"field": key},
        ) from exc


def handle_governor_doctor(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    del args
    payload = doctor_data(root, SERVER_VERSION)
    return text_result("Agent Governor diagnostics loaded.", payload)


def handle_governor_version(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    del args, root
    payload = version_data(SERVER_VERSION)
    return text_result("Agent Governor version {0}".format(payload["version"]), payload)


def handle_governor_list_profiles(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    del args
    payload = list_profiles_data(root)
    structured = {
        "profiles": payload["profiles"],
        "profile_details": payload["profile_details"],
    }
    return text_result("Listed {0} budget profile(s).".format(len(payload["profiles"])), structured)


def handle_governor_start_run(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    if bool(args.get("force", False)):
        raise GovernorServiceError(
            "force_not_supported_in_mcp",
            "force=true is not supported through MCP. Finish or reset the active run first.",
            details={"field": "force"},
        )
    task = _require_string(args, "task")
    profile = _require_string(args, "profile")
    payload = start_run_data(
        root,
        task=task,
        profile_name=profile,
        force=False,
        enforce_no_active=True,
        allow_parallel=_optional_bool(args, "allow_parallel", default=False),
    )
    return text_result("Started governor run {0}.".format(payload["run_id"]), payload)


def handle_governor_record_event(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    kind = _require_string(args, "kind")
    data = args.get("data", {})
    if not isinstance(data, dict):
        raise GovernorServiceError(
            "invalid_arguments",
            "Field 'data' must be an object.",
            details={"field": "data"},
        )
    payload = record_event_data(root, kind=kind, data=data, run_id=_optional_string(args, "run_id", default="") or None)
    return text_result("Recorded event '{0}'.".format(kind), payload)


def handle_governor_record_tool_call(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    tool = _require_string(args, "tool")
    target = _optional_string(args, "target", default="")
    success = _optional_bool(args, "success", default=True)
    tokens = _optional_int(args, "tokens", default=0)
    detail = _optional_string(args, "detail", default="")
    input_hash = _optional_string(args, "input_hash", default="")
    payload = record_tool_call_data(
        root,
        tool=tool,
        target=target,
        success=success,
        tokens=tokens,
        detail=detail,
        run_id=_optional_string(args, "run_id", default="") or None,
        input_hash=input_hash,
    )
    return text_result("Recorded tool call '{0}'.".format(tool), payload)


def handle_governor_record_test(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    command = _require_string(args, "command")
    exit_code = _optional_int(args, "exit_code")
    duration = _optional_float(args, "duration_seconds")
    summary = _optional_string(args, "summary", default="")
    payload = record_test_data(
        root,
        command=command,
        exit_code=exit_code,
        duration_seconds=duration,
        summary=summary,
        run_id=_optional_string(args, "run_id", default="") or None,
    )
    return text_result("Recorded test run for command '{0}'.".format(command), payload)


def handle_governor_patch_check(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    include_diff = _optional_bool(args, "include_diff", default=False)
    raw_root = _optional_string(args, "root", default=".")
    diff_root = _resolve_diff_root(root, raw_root)
    payload = patch_check_data(
        root,
        include_diff=include_diff,
        diff_root=diff_root,
        diagnostic_tool="governor_patch_check",
        run_id=_optional_string(args, "run_id", default="") or None,
    )
    return text_result(_diagnostic_text("governor_patch_check", payload), payload)


def handle_governor_check_budget(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    payload = check_budget_data(
        root,
        diagnostic_tool="governor_check_budget",
        run_id=_optional_string(args, "run_id", default="") or None,
        record_check=_optional_bool(args, "record_check", default=True),
    )
    return text_result(_diagnostic_text("governor_check_budget", payload), payload)


def handle_governor_status(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    payload = status_data(
        root,
        diagnostic_tool="governor_status",
        run_id=_optional_string(args, "run_id", default="") or None,
        record_check=_optional_bool(args, "record_check", default=True),
    )
    return text_result(_diagnostic_text("governor_status", payload), payload)


def handle_governor_finish_run(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    status = args.get("status")
    result = args.get("result")
    if status is not None and not isinstance(status, str):
        raise GovernorServiceError("invalid_arguments", "Field 'status' must be a string.")
    if result is not None and not isinstance(result, str):
        raise GovernorServiceError("invalid_arguments", "Field 'result' must be a string.")
    final_summary = _optional_string(args, "final_summary", default="")
    payload = finish_run_data(
        root,
        status=status,
        result=result,
        final_summary=final_summary,
        run_id=_optional_string(args, "run_id", default="") or None,
        write_report=_optional_bool(args, "write_report", default=False),
    )
    return text_result(
        "Finished governor run {0} with status '{1}'.".format(payload["run_id"], payload["status"]),
        payload,
    )


def handle_governor_reset_run(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    yes = _optional_bool(args, "yes", default=False)
    payload = reset_run_data(root, yes=yes)
    return text_result("Governor run state reset.", payload)


def handle_governor_recent_runs(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    payload = recent_runs_data(
        root,
        limit=_optional_int(args, "limit", default=10),
        profile=_optional_string(args, "profile", default="") or None,
        status=_optional_string(args, "status", default="") or None,
        offset=_optional_int(args, "offset", default=0),
        session_id=_optional_string(args, "session_id", default="") or None,
    )
    return text_result("Loaded recent runs.", payload)


def handle_governor_get_run(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    run_id = _require_string(args, "run_id")
    include_events = _optional_bool(args, "include_events", default=False)
    payload = get_run_data(root, run_id=run_id, include_events=include_events, events_limit=_optional_int(args, "events_limit", default=200))
    return text_result("Loaded run {0}.".format(run_id), payload)


def handle_governor_search_runs(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    query = _require_string(args, "query")
    limit = _optional_int(args, "limit", default=10)
    payload = search_runs_data(root, query=query, limit=limit, offset=_optional_int(args, "offset", default=0))
    return text_result("Run search complete.", payload)


def handle_governor_recent_events(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    payload = recent_events_data(
        root,
        limit=_optional_int(args, "limit", default=20),
        run_id=_optional_string(args, "run_id", default="") or None,
        namespace=_optional_string(args, "namespace", default="") or None,
        tool_name=_optional_string(args, "tool_name", default="") or None,
        offset=_optional_int(args, "offset", default=0),
    )
    return text_result("Loaded recent events.", payload)


def handle_governor_search_events(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    query = _require_string(args, "query")
    limit = _optional_int(args, "limit", default=20)
    run_id = _optional_string(args, "run_id", default="") or None
    payload = search_events_data(root, query=query, limit=limit, run_id=run_id, offset=_optional_int(args, "offset", default=0))
    return text_result("Event search complete.", payload)


def handle_governor_get_event(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    event_id = _require_string(args, "event_id")
    payload = get_event_data(root, event_id=event_id)
    return text_result("Loaded event {0}.".format(event_id), payload)


def handle_governor_maintenance(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    action = _require_string(args, "action")
    payload = maintenance_data(
        root,
        action=action,
        confirm=_optional_bool(args, "confirm", default=False),
        stale_after_minutes=_optional_int(args, "stale_after_minutes", default=120),
        prune_older_than_days=_optional_int(args, "prune_older_than_days", default=30),
        prune_runs_older_than_days=_optional_int(args, "prune_runs_older_than_days", default=90),
        export_path=_optional_string(args, "export_path", default="") or None,
    )
    return text_result("Maintenance action completed.", payload)


def handle_governor_sync_thrift(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    payload = sync_thrift_data(
        root,
        run_id=_optional_string(args, "run_id", default="") or None,
        thrift_sqlite=_optional_string(args, "thrift_sqlite", default="") or None,
    )
    return text_result("Thrift sync completed.", payload)


def handle_governor_stats(args: Dict[str, Any], root: Path) -> Dict[str, Any]:
    payload = stats_data(root, since_days=_optional_int(args, "since_days", default=30))
    return text_result("Governor stats loaded.", payload)


ToolHandler = Callable[[Dict[str, Any], Path], Dict[str, Any]]


ACTION_HANDLERS: Dict[str, ToolHandler] = {
    "doctor": handle_governor_doctor,
    "version": handle_governor_version,
    "list_profiles": handle_governor_list_profiles,
    "start_run": handle_governor_start_run,
    "record_event": handle_governor_record_event,
    "record_tool_call": handle_governor_record_tool_call,
    "record_test": handle_governor_record_test,
    "patch_check": handle_governor_patch_check,
    "check_budget": handle_governor_check_budget,
    "status": handle_governor_status,
    "finish_run": handle_governor_finish_run,
    "reset_run": handle_governor_reset_run,
    "recent_runs": handle_governor_recent_runs,
    "get_run": handle_governor_get_run,
    "search_runs": handle_governor_search_runs,
    "recent_events": handle_governor_recent_events,
    "search_events": handle_governor_search_events,
    "get_event": handle_governor_get_event,
    "maintenance": handle_governor_maintenance,
    "sync_thrift": handle_governor_sync_thrift,
    "stats": handle_governor_stats,
}

AVAILABLE_ACTIONS = tuple(ACTION_HANDLERS.keys())


def _sanitize_gateway_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    def _walk(value: Any, parent_key: Optional[str] = None) -> Any:
        if isinstance(value, dict):
            out: Dict[str, Any] = {}
            for key, item in value.items():
                if key in FORBIDDEN_SCHEMA_KEYS or key not in SUPPORTED_SCHEMA_KEYS:
                    continue
                if key == "properties" and isinstance(item, dict):
                    out[key] = {str(k): _walk(v, "properties") for k, v in item.items()}
                elif key == "required" and isinstance(item, list):
                    out[key] = [str(entry) for entry in item if str(entry).strip()]
                elif key == "enum" and isinstance(item, list):
                    out[key] = [entry for entry in item if entry is not None]
                elif key == "items":
                    out[key] = _walk(item, "items")
                else:
                    out[key] = _walk(item, key)
            return out
        if isinstance(value, list):
            if parent_key == "required":
                return [str(entry) for entry in value if str(entry).strip()]
            if parent_key == "enum":
                return [entry for entry in value if entry is not None]
            return [_walk(item, parent_key) for item in value]
        return value

    sanitized = _walk(schema)
    return sanitized if isinstance(sanitized, dict) else {}


GATEWAY_SCHEMA = _sanitize_gateway_schema(
    {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": (
                    "Required governor action name. Supported actions: doctor, version, list_profiles, "
                    "start_run, record_event, record_tool_call, record_test, patch_check, check_budget, "
                    "status, finish_run, reset_run, recent_runs, get_run, search_runs, recent_events, "
                    "search_events, get_event, maintenance, sync_thrift, stats."
                ),
            },
            "params": {
                "type": "object",
                "description": "Optional action parameters. Omit when not needed. Validation/defaults are handled by the gateway.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    }
)


TOOLS = [
    {
        "name": "governor",
        "title": "Agent Governor Gateway",
        "description": (
            "Single public MCP gateway for Agent Governor run lifecycle, accounting, diagnostics, "
            "query APIs, and maintenance. Call with {action, params}."
        ),
        "inputSchema": GATEWAY_SCHEMA,
    }
]


def _available_actions_payload() -> Dict[str, Any]:
    return {"available_actions": list(AVAILABLE_ACTIONS), "public_tool_count": 1, "gateway": True}


def handle_governor_gateway(arguments: Dict[str, Any], root: Path) -> Dict[str, Any]:
    args = _require_object(arguments)
    action = args.get("action")
    if not isinstance(action, str) or not action.strip():
        return tool_error_result(
            "missing_action",
            "Field 'action' must be a non-empty string.",
            details=_available_actions_payload(),
        )
    action = action.strip()
    params = args.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return tool_error_result(
            "invalid_params",
            "Field 'params' must be an object when provided.",
            details={"action": action, **_available_actions_payload()},
        )

    handler = ACTION_HANDLERS.get(action)
    if handler is None:
        return tool_error_result(
            "unknown_action",
            "Unknown governor action: {0}".format(action),
            details={"action": action, **_available_actions_payload()},
        )
    result = handler(params, root)
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        structured.setdefault("action", action)
        structured.setdefault("gateway", True)
    return result


def send(message: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def ok(request_id: Any, result: Dict[str, Any]) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def rpc_error(request_id: Any, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def handle_tool_call(name: str, arguments: Dict[str, Any], root: Optional[Path] = None) -> Dict[str, Any]:
    if name != "governor":
        return tool_error_result(
            "unsupported_tool",
            "Unsupported tool: {0}. Use the 'governor' gateway tool with an action.".format(name),
            details={"tool": name, **_available_actions_payload()},
        )
    server_root = (root or get_mcp_root()).resolve()
    try:
        return handle_governor_gateway(arguments, server_root)
    except GovernorServiceError as exc:
        return tool_error_result(exc.code, exc.message, details=exc.details)
    except Exception as exc:  # pragma: no cover - defensive guard
        return tool_error_result(
            "internal_error",
            "{0}: {1}".format(type(exc).__name__, exc),
        )


def handle_request(message: Dict[str, Any]) -> None:
    global _SHOULD_EXIT

    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}

    if method == "notifications/initialized":
        if request_id is not None:
            ok(request_id, {})
        return

    if request_id is None:
        return

    if method == "initialize":
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        ok(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": SERVER_VERSION},
                "instructions": (
                    "Use the governor gateway tool with actions such as start_run, "
                    "record_tool_call, record_test, patch_check, check_budget, status, finish_run, "
                    "reset_run, recent_runs, get_run, search_runs, recent_events, search_events, get_event, maintenance, sync_thrift, stats. "
                    "Set AGENT_GOVERNOR_ROOT for workspace root and AGENT_GOVERNOR_STATE_DIR for state location."
                ),
            },
        )
        return

    if method == "shutdown":
        ok(request_id, {})
        _SHOULD_EXIT = True
        return

    if method == "tools/list":
        ok(request_id, {"tools": TOOLS})
        return

    if method == "tools/call":
        if not isinstance(params, dict):
            rpc_error(request_id, -32602, "Invalid tools/call params")
            return
        name = str(params.get("name", ""))
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            result = tool_error_result("invalid_arguments", "Tool arguments must be an object.")
            ok(request_id, result)
            return
        result = handle_tool_call(name, args)
        ok(request_id, result)
        return

    if method == "ping":
        ok(request_id, {})
        return

    rpc_error(request_id, -32601, "Method not found: {0}".format(method))


def main() -> int:
    global _SHOULD_EXIT
    _SHOULD_EXIT = False
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            rpc_error(None, -32700, "Parse error: {0}".format(exc))
            continue
        if isinstance(message, list):
            for item in message:
                if isinstance(item, dict):
                    handle_request(item)
                if _SHOULD_EXIT:
                    break
        elif isinstance(message, dict):
            handle_request(message)
        else:
            rpc_error(None, -32600, "Invalid request")
        if _SHOULD_EXIT:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
