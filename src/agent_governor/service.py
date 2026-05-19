"""Shared service operations for CLI and MCP adapters."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .budget import budget_profile_to_dict, get_budget_profile, list_budget_profiles
from .ledger import (
    RunEvent,
    RunLedger,
    bool_to_int,
    connect_database,
    database_path,
    default_state_dir,
    from_json_text,
    has_fts_table,
    int_to_bool,
    legacy_state_dir,
    row_to_dict,
    run_archive_path,
    to_json_text,
    upsert_event_fts,
    upsert_run_fts,
)
from .patch_guard import PatchStats, analyze_unified_diff, evaluate_patch, get_git_diff
from .policy import compute_budget_usage, evaluate_budget, evaluate_run
from .test_report import make_test_run, summarize_tests, test_run_to_dict, test_summary_to_dict
from .utils import make_run_id, utc_now_iso

STATUS_CHOICES = ("success", "failed", "stopped", "abandoned")
_DIFF_INCLUDE_LIMIT = 10000
_GOVERNANCE_DIAGNOSTIC_TOOLS = {
    "governor_patch_check",
    "governor_check_budget",
    "governor_status",
}
_MEANINGFUL_PROGRESS_KINDS = {
    "tool_call",
    "test_run",
    "file_change",
    "memory_candidate",
    "memory_event",
    "memory_record",
    "mnemo_record",
    "user_decision",
}
_GOVERNANCE_LOOP_WARNING = (
    "Repeated governor checks without progress detected. Stop checking and either finish "
    "the run or perform the next required action."
)
_RUN_COUNTER_COLUMNS = {
    "tool_call_count",
    "nexus_call_count",
    "thrift_call_count",
    "mnemo_call_count",
    "router_call_count",
    "governor_call_count",
    "edit_count",
    "execute_count",
    "test_count",
    "failed_test_count",
    "files_read_count",
    "files_changed_count",
    "lines_added",
    "lines_deleted",
    "est_tokens_total",
    "result_size_total",
    "warning_count",
    "error_count",
}


class GovernorServiceError(Exception):
    """Structured service-layer error."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _parse_iso_utc(value: str) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            return datetime.fromisoformat(raw[:-1] + "+00:00")
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _duration_ms(started_at: Optional[str], finished_at: Optional[str]) -> Optional[int]:
    if not started_at or not finished_at:
        return None
    start = _parse_iso_utc(started_at)
    end = _parse_iso_utc(finished_at)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _run_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    payload = row_to_dict(row)
    payload["tags"] = from_json_text(payload.get("tags_json"), [])
    payload["data"] = from_json_text(payload.get("data_json"), {})
    return payload


def _event_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    payload = row_to_dict(row)
    payload["success"] = int_to_bool(payload.get("success"))
    payload["include_in_salience"] = int_to_bool(payload.get("include_in_salience"))
    payload["data"] = from_json_text(payload.get("data_json"), {})
    return payload


def _compact_run(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "run_id": payload.get("run_id", ""),
        "task": payload.get("task", ""),
        "profile": payload.get("profile", ""),
        "status": payload.get("status", ""),
        "decision": payload.get("decision", ""),
        "risk_level": payload.get("risk_level", ""),
        "started_at": payload.get("started_at", ""),
        "updated_at": payload.get("updated_at", ""),
        "finished_at": payload.get("finished_at"),
        "duration_ms": payload.get("duration_ms"),
        "tool_call_count": int(payload.get("tool_call_count", 0) or 0),
        "test_count": int(payload.get("test_count", 0) or 0),
        "files_changed_count": int(payload.get("files_changed_count", 0) or 0),
        "lines_added": int(payload.get("lines_added", 0) or 0),
        "lines_deleted": int(payload.get("lines_deleted", 0) or 0),
        "warning_count": int(payload.get("warning_count", 0) or 0),
        "error_count": int(payload.get("error_count", 0) or 0),
    }


def _namespace_and_action(tool_name: str) -> Tuple[str, str]:
    raw = str(tool_name or "").strip()
    if "." in raw:
        ns, action = raw.split(".", 1)
        return ns.strip().lower(), action.strip().lower()
    lowered = raw.lower()
    for prefix in ("nexus_", "thrift_", "mnemo_", "router_", "governor_"):
        if lowered.startswith(prefix):
            return prefix[:-1], lowered[len(prefix) :]
    return "", lowered


def _looks_like_file_read(action: str) -> bool:
    action = action.lower()
    return any(token in action for token in ("file_window", "read", "grep", "search", "find", "list"))


def _looks_like_edit(action: str) -> bool:
    action = action.lower()
    return any(token in action for token in ("edit", "patch", "write", "apply"))


def _looks_like_execute(action: str) -> bool:
    action = action.lower()
    return any(token in action for token in ("exec", "shell", "command", "run", "test"))


def _salience_flag(namespace: str, action: str, tool_name: str, event_type: str) -> bool:
    pair = "{0}.{1}".format(namespace, action).strip(".").lower()
    lowered_tool = str(tool_name or "").lower()
    if str(event_type).lower() in {"test_run", "patch_check", "edit", "execute"}:
        return True
    if pair in {"thrift.file_window", "thrift.grep_text", "mnemo.search", "mnemo.record"}:
        return True
    if any(token in lowered_tool for token in ("file_window", "grep", "mnemo_record", "patch_check", "edit")):
        return True
    return False


def _build_salience_text(tool_name: str, target: str, result_summary: str, error_message: str) -> str:
    parts = [tool_name.strip(), target.strip(), result_summary.strip(), error_message.strip()]
    return " | ".join(part for part in parts if part)


def _hash_text(value: str) -> str:
    if not value:
        return ""
    return hashlib.sha1(value.encode("utf-8")).hexdigest()


def _require_profile(name: str) -> Any:
    try:
        return get_budget_profile(name)
    except ValueError as exc:
        raise GovernorServiceError("invalid_profile", str(exc), details={"profile": name}) from exc


def _resolve_finish_status(status: Optional[str], result: Optional[str]) -> str:
    if status and result and status != result:
        raise GovernorServiceError(
            "conflicting_finish_args",
            "Conflicting finish result: status and result differ.",
            details={"status": status, "result": result},
        )
    chosen = status or result
    if not chosen:
        raise GovernorServiceError("invalid_finish_args", "Provide status or result.")
    if chosen not in STATUS_CHOICES:
        raise GovernorServiceError(
            "invalid_finish_status",
            "Invalid finish status: {0}".format(chosen),
            details={"status": chosen, "valid": list(STATUS_CHOICES)},
        )
    return chosen


def _fetch_active_run_row(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM runs WHERE status='active' ORDER BY started_at DESC LIMIT 1").fetchone()


def _require_active_run_row(conn: sqlite3.Connection) -> sqlite3.Row:
    row = _fetch_active_run_row(conn)
    if row is None:
        raise GovernorServiceError("no_current_run", "No active governor run exists. Call governor_start_run first.")
    return row


def _require_run_row(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise GovernorServiceError("run_not_found", "Run not found: {0}".format(run_id), details={"run_id": run_id})
    return row


def _next_event_seq(conn: sqlite3.Connection, run_id: str) -> int:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_events WHERE run_id = ?", (run_id,)).fetchone()
    return int(row["max_seq"] or 0) + 1 if row else 1


def _run_event_count(conn: sqlite3.Connection, run_id: str) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM run_events WHERE run_id = ?", (run_id,)).fetchone()
    return int(row["c"] or 0) if row else 0


def _bump_run_counters(conn: sqlite3.Connection, run_id: str, deltas: Dict[str, int]) -> None:
    updates = {key: int(val) for key, val in deltas.items() if key in _RUN_COUNTER_COLUMNS and int(val) != 0}
    if not updates:
        return
    parts = ["{0}=COALESCE({0},0)+?".format(key) for key in updates.keys()]
    values: List[Any] = list(updates.values())
    parts.append("updated_at=?")
    values.append(utc_now_iso())
    values.append(run_id)
    conn.execute("UPDATE runs SET {0} WHERE run_id = ?".format(", ".join(parts)), tuple(values))


def _set_run_fields(conn: sqlite3.Connection, run_id: str, fields: Dict[str, Any]) -> None:
    if not fields:
        return
    payload = dict(fields)
    payload["updated_at"] = utc_now_iso()
    parts = ["{0}=?".format(key) for key in payload.keys()]
    values = list(payload.values())
    values.append(run_id)
    conn.execute("UPDATE runs SET {0} WHERE run_id = ?".format(", ".join(parts)), tuple(values))


def _insert_event(
    conn: sqlite3.Connection,
    run_id: str,
    event_type: str,
    namespace: str,
    action: str,
    tool_name: str,
    target: str,
    path: str,
    symbol: str,
    query_text: str,
    params_summary: str,
    result_summary: str,
    success: bool,
    decision: str,
    risk_level: str,
    est_tokens: int,
    result_size: int,
    input_hash: str,
    output_hash: str,
    duration_ms: Optional[int],
    error_code: str,
    error_message: str,
    include_in_salience: bool,
    data: Dict[str, Any],
) -> str:
    event_id = make_run_id()
    seq = _next_event_seq(conn, run_id)
    ts = utc_now_iso()
    salience_text = _build_salience_text(tool_name, target, result_summary, error_message)
    conn.execute(
        """
        INSERT INTO run_events(
          event_id, run_id, seq, ts, namespace, action, tool_name, event_type,
          target, path, symbol, query_text, params_summary, result_summary,
          success, decision, risk_level, est_tokens, result_size, input_hash,
          output_hash, duration_ms, error_code, error_message, salience_text,
          include_in_salience, data_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            event_id,
            run_id,
            seq,
            ts,
            namespace,
            action,
            tool_name,
            event_type,
            target,
            path,
            symbol,
            query_text,
            params_summary,
            result_summary,
            bool_to_int(success),
            decision,
            risk_level,
            int(est_tokens or 0),
            int(result_size or 0),
            input_hash,
            output_hash,
            int(duration_ms) if duration_ms is not None else None,
            error_code,
            error_message,
            salience_text,
            bool_to_int(include_in_salience),
            to_json_text(data),
        ),
    )
    upsert_event_fts(conn, event_id, run_id, salience_text, query_text, result_summary, target, path)
    return event_id


def _load_events_for_run(conn: sqlite3.Connection, run_id: str) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM run_events WHERE run_id = ? ORDER BY seq ASC, ts ASC", (run_id,)).fetchall()
    return [_event_row_to_dict(row) for row in rows]


def _ledger_from_db(conn: sqlite3.Connection, run_row: sqlite3.Row) -> RunLedger:
    payload = _run_row_to_dict(run_row)
    events = _load_events_for_run(conn, str(run_row["run_id"]))
    mapped = [RunEvent(ts=str(item.get("ts", "")), kind=str(item.get("event_type", "")), data=dict(item.get("data", {}))) for item in events]
    return RunLedger(
        run_id=str(payload.get("run_id", "")),
        task=str(payload.get("task", "")),
        profile=str(payload.get("profile", "")),
        started_at=str(payload.get("started_at", "")),
        finished_at=payload.get("finished_at"),
        status=str(payload.get("status", "active")),
        events=mapped,
        diagnostic_state=from_json_text(payload.get("data_json"), {}).get("diagnostic_state", {}),
        decision=str(payload.get("decision", "continue")),
        risk_level=str(payload.get("risk_level", "low")),
    )


def _collect_test_summary(conn: sqlite3.Connection, run_id: str) -> Any:
    rows = conn.execute("SELECT * FROM run_tests WHERE run_id = ? ORDER BY ts ASC", (run_id,)).fetchall()
    tests = []
    for row in rows:
        duration_ms = row["duration_ms"]
        duration_seconds = float(duration_ms) / 1000.0 if duration_ms not in (None, "") else None
        tests.append(
            make_test_run(
                command=str(row["command"] or ""),
                exit_code=int(row["exit_code"] or 0),
                duration_seconds=duration_seconds,
                summary=str(row["summary"] or ""),
            )
        )
    return summarize_tests(tests)


def _latest_patch_stats(conn: sqlite3.Connection, run_id: str) -> Optional[PatchStats]:
    row = conn.execute("SELECT * FROM run_patches WHERE run_id = ? ORDER BY ts DESC LIMIT 1", (run_id,)).fetchone()
    if row is None:
        return None
    data = from_json_text(row["data_json"], {})
    files = data.get("files", [])
    if not isinstance(files, list):
        files = []
    return PatchStats(
        files_changed=int(row["files_changed"] or 0),
        lines_added=int(row["lines_added"] or 0),
        lines_deleted=int(row["lines_deleted"] or 0),
        total_lines_changed=int(row["lines_added"] or 0) + int(row["lines_deleted"] or 0),
        files=[str(item) for item in files],
        largest_file=str(data.get("largest_file") or "") or None,
        largest_file_changed_lines=int(data.get("largest_file_changed_lines", 0) or 0),
    )


def _is_governance_check_event(event: RunEvent) -> bool:
    if event.kind not in {"governor_call", "patch_check", "check_budget", "status"}:
        return False
    tool_name = str(event.data.get("tool", ""))
    category = str(event.data.get("category", ""))
    return tool_name in _GOVERNANCE_DIAGNOSTIC_TOOLS and category == "governance_check"


def _progress_events(ledger: RunLedger) -> List[RunEvent]:
    return [event for event in ledger.events if not _is_governance_check_event(event)]


def _last_progress_event_id(events: List[RunEvent]) -> str:
    if not events:
        return ""
    event = events[-1]
    payload = {"ts": event.ts, "kind": event.kind, "data": event.data}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _patch_stats_tuple(stats: PatchStats) -> List[Any]:
    return [
        int(stats.files_changed),
        int(stats.lines_added),
        int(stats.lines_deleted),
        int(stats.total_lines_changed),
        list(stats.files),
        stats.largest_file or "",
        int(stats.largest_file_changed_lines),
    ]


def _state_hash_payload(ledger: RunLedger, patch_stats: PatchStats) -> Dict[str, Any]:
    progress = _progress_events(ledger)
    return {
        "event_count": len(progress),
        "last_event_id": _last_progress_event_id(progress),
        "patch_stats": _patch_stats_tuple(patch_stats),
    }


def _state_hash_from_payload(payload: Dict[str, Any]) -> str:
    material = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(material).hexdigest()[:10]


def _load_diagnostic_state(conn: sqlite3.Connection, run_id: str, tool_name: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT state_hash, consecutive_no_change, state_payload_json FROM diagnostic_state WHERE run_id = ? AND tool_name = ?",
        (run_id, tool_name),
    ).fetchone()
    if row is None:
        return {}
    return {
        "state_hash": str(row["state_hash"] or ""),
        "consecutive_no_change": int(row["consecutive_no_change"] or 0),
        "state_payload": from_json_text(row["state_payload_json"], {}),
    }


def _save_diagnostic_state(
    conn: sqlite3.Connection,
    run_id: str,
    tool_name: str,
    state_hash: str,
    consecutive_no_change: int,
    state_payload: Dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO diagnostic_state(run_id, tool_name, state_hash, consecutive_no_change, state_payload_json, updated_at)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(run_id, tool_name) DO UPDATE SET
          state_hash=excluded.state_hash,
          consecutive_no_change=excluded.consecutive_no_change,
          state_payload_json=excluded.state_payload_json,
          updated_at=excluded.updated_at
        """,
        (
            run_id,
            tool_name,
            state_hash,
            int(consecutive_no_change),
            to_json_text(state_payload),
            utc_now_iso(),
        ),
    )


def _apply_stability_state(
    conn: sqlite3.Connection,
    run_id: str,
    tool_name: str,
    state_hash: str,
    state_payload: Dict[str, Any],
) -> Dict[str, Any]:
    previous = _load_diagnostic_state(conn, run_id, tool_name)
    previous_hash = str(previous.get("state_hash", ""))
    try:
        previous_count = int(previous.get("consecutive_no_change", 0))
    except (TypeError, ValueError):
        previous_count = 0

    stable = bool(previous_hash and previous_hash == state_hash)
    consecutive_no_change = previous_count + 1 if stable else 0
    _save_diagnostic_state(conn, run_id, tool_name, state_hash, consecutive_no_change, state_payload)

    return {
        "stable": stable,
        "state_hash": state_hash,
        "consecutive_no_change": consecutive_no_change,
    }


def _record_governance_call(conn: sqlite3.Connection, run_id: str, tool_name: str) -> Optional[str]:
    try:
        _record_governor_call(conn, run_id, tool_name)
    except Exception as exc:  # pragma: no cover - defensive
        return "Failed to record governor_call event for {0}: {1}".format(tool_name, exc)
    return None


def _load_optional_agent_salience() -> Optional[Any]:
    try:
        return importlib.import_module("agent_salience")
    except Exception:
        pass

    home = os.environ.get("AGENT_SALIENCE_HOME", "").strip()
    if not home:
        return None
    base = Path(home).resolve()
    src = base / "src"
    candidate = src if src.exists() else base
    candidate_str = str(candidate)
    if candidate_str not in sys.path:
        sys.path.insert(0, candidate_str)
    try:
        return importlib.import_module("agent_salience")
    except Exception:
        return None


def _detect_governance_loop_with_salience(recent_events: List[RunEvent]) -> Optional[bool]:
    module = _load_optional_agent_salience()
    if module is None:
        return None
    try:
        mapped = [
            module.ActionEvent(
                tool=str(event.kind),
                target=str(event.data.get("tool", "")),
                detail=str(event.data.get("category", "")),
                tokens=0,
            )
            for event in recent_events
        ]
        decision = module.detect_repeated_target_loop(mapped, threshold=0.6, min_count=3)
        return bool(getattr(decision, "triggered", False))
    except Exception:
        return None


def _detect_repeated_governance_loop(ledger: RunLedger) -> bool:
    recent = ledger.events[-6:]
    if not recent:
        return False
    governance = [event for event in recent if _is_governance_check_event(event)]
    if len(governance) < 3:
        return False
    has_progress = any(event.kind in _MEANINGFUL_PROGRESS_KINDS for event in recent)
    if has_progress:
        return False

    salience_triggered = _detect_governance_loop_with_salience(recent)
    if salience_triggered is not None:
        return bool(salience_triggered)
    return len(governance) >= max(3, int(len(recent) * 0.6))


def _apply_governance_escalation(
    decision: Dict[str, Any],
    stability: Dict[str, Any],
    loop_detected: bool,
) -> Dict[str, Any]:
    warnings = list(decision.get("warnings", []))
    action = str(decision.get("action", "continue"))
    risk = str(decision.get("risk", "low"))
    recommendation = str(decision.get("recommendation", ""))
    consecutive_no_change = int(stability.get("consecutive_no_change", 0))

    if loop_detected and _GOVERNANCE_LOOP_WARNING not in warnings:
        warnings.append(_GOVERNANCE_LOOP_WARNING)

    if consecutive_no_change >= 3:
        action = "stop"
        risk = "high"
        if "repeated check with no intervening progress" not in warnings:
            warnings.append("repeated check with no intervening progress")
        recommendation = (
            "STOP: repeated governance checks without progress detected. "
            "Finish the run with governor_finish_run or perform the next required action."
        )
    elif loop_detected and consecutive_no_change >= 2 and action == "continue":
        action = "warn"
        risk = "medium"
        recommendation = (
            "Warn: repeated governance checks without progress detected. "
            "Perform the next required action or finish the run."
        )

    decision["warnings"] = warnings
    decision["action"] = action
    decision["risk"] = risk
    decision["recommendation"] = recommendation
    return decision


def _update_diagnostic_state(
    conn: sqlite3.Connection,
    run_id: str,
    ledger: RunLedger,
    tool_name: Optional[str],
    patch_stats: PatchStats,
) -> Dict[str, Any]:
    if not tool_name:
        return {"stable": False, "state_hash": "", "consecutive_no_change": 0}

    payload = _state_hash_payload(ledger, patch_stats)
    state_hash = _state_hash_from_payload(payload)
    return _apply_stability_state(conn, run_id, tool_name, state_hash, payload)


def _record_governor_call(conn: sqlite3.Connection, run_id: str, tool_name: str) -> None:
    namespace, action = _namespace_and_action(tool_name)
    _insert_event(
        conn,
        run_id=run_id,
        event_type="governor_call",
        namespace=namespace or "governor",
        action=action or "call",
        tool_name=tool_name,
        target="",
        path="",
        symbol="",
        query_text="",
        params_summary="governance_check",
        result_summary="",
        success=True,
        decision="",
        risk_level="",
        est_tokens=0,
        result_size=0,
        input_hash="",
        output_hash="",
        duration_ms=None,
        error_code="",
        error_message="",
        include_in_salience=_salience_flag(namespace, action, tool_name, "governor_call"),
        data={"tool": tool_name, "category": "governance_check"},
    )
    _bump_run_counters(conn, run_id, {"governor_call_count": 1})


def init_state(root: Path) -> Dict[str, Any]:
    with connect_database(root) as conn:
        fts_enabled = has_fts_table(conn, "run_fts") and has_fts_table(conn, "run_event_fts")
    return {"state_dir": str(default_state_dir(root)), "database": str(database_path(root)), "created": True, "fts_enabled": bool(fts_enabled)}


def list_profiles_data() -> Dict[str, Any]:
    names = list_budget_profiles()
    details = [budget_profile_to_dict(get_budget_profile(name)) for name in names]
    return {"profiles": names, "details": details, "profile_details": {item["name"]: item for item in details}}


def doctor_data(root: Path, package_version: str) -> Dict[str, Any]:
    package = importlib.import_module("agent_governor")
    with connect_database(root) as conn:
        runs = int((conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone() or {"c": 0})["c"])
        events = int((conn.execute("SELECT COUNT(*) AS c FROM run_events").fetchone() or {"c": 0})["c"])
        tests = int((conn.execute("SELECT COUNT(*) AS c FROM run_tests").fetchone() or {"c": 0})["c"])
        patches = int((conn.execute("SELECT COUNT(*) AS c FROM run_patches").fetchone() or {"c": 0})["c"])
        active = int((conn.execute("SELECT COUNT(*) AS c FROM runs WHERE status='active'").fetchone() or {"c": 0})["c"])
        fts_enabled = has_fts_table(conn, "run_fts") and has_fts_table(conn, "run_event_fts")
    return {
        "version": package_version,
        "package_file": getattr(package, "__file__", ""),
        "cwd": str(Path.cwd()),
        "root": str(root),
        "state_dir": str(default_state_dir(root)),
        "database": str(database_path(root)),
        "database_exists": database_path(root).exists(),
        "legacy_state_exists": legacy_state_dir(root).exists(),
        "legacy_state_dir": str(legacy_state_dir(root)),
        "active_runs": active,
        "runs_count": runs,
        "events_count": events,
        "tests_count": tests,
        "patches_count": patches,
        "fts_enabled": bool(fts_enabled),
        "python": sys.version,
        "executable": sys.executable,
    }


def version_data(package_version: str) -> Dict[str, Any]:
    return {"version": package_version}


def start_run_data(root: Path, task: str, profile_name: str, force: bool = False, enforce_no_active: bool = False) -> Dict[str, Any]:
    profile = _require_profile(profile_name)
    now = utc_now_iso()
    with connect_database(root) as conn:
        active = _fetch_active_run_row(conn)
        if active is not None and not force and enforce_no_active:
            raise GovernorServiceError("active_run_exists", "An active run already exists. Finish or reset it, or pass force=true.", details={"run_id": str(active["run_id"])})
        if active is not None and (force or not enforce_no_active):
            run_id = str(active["run_id"])
            conn.execute(
                "UPDATE runs SET status='abandoned', finished_at=?, updated_at=?, duration_ms=? WHERE run_id = ?",
                (now, now, _duration_ms(str(active["started_at"]), now), run_id),
            )
        run_id = make_run_id()
        conn.execute(
            """
            INSERT INTO runs(
              run_id, task, profile, status, decision, risk_level, started_at, updated_at, finished_at, duration_ms,
              tool_call_count, nexus_call_count, thrift_call_count, mnemo_call_count, router_call_count, governor_call_count,
              edit_count, execute_count, test_count, failed_test_count, files_read_count, files_changed_count,
              lines_added, lines_deleted, est_tokens_total, result_size_total, warning_count, error_count,
              final_summary, tags_json, data_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                task,
                profile.name,
                "active",
                "continue",
                "low",
                now,
                now,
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
                to_json_text([]),
                to_json_text({"diagnostic_state": {}}),
            ),
        )
        upsert_run_fts(conn, run_id, task, "")
        run = _run_row_to_dict(_require_run_row(conn, run_id))
    return {"started": True, "run_id": run_id, "run": run, "budget": budget_profile_to_dict(profile)}


def record_event_data(root: Path, kind: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = dict(data or {})
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        tool_name = str(payload.get("tool") or payload.get("tool_name") or "")
        namespace, action = _namespace_and_action(tool_name)
        target = str(payload.get("target") or "")
        path = str(payload.get("path") or "")
        result_summary = str(payload.get("result_summary") or payload.get("detail") or "")
        error_message = str(payload.get("error_message") or "")
        event_id = _insert_event(
            conn,
            run_id,
            kind,
            namespace,
            action,
            tool_name,
            target,
            path,
            str(payload.get("symbol") or ""),
            str(payload.get("query_text") or payload.get("query") or ""),
            str(payload.get("params_summary") or ""),
            result_summary,
            bool(payload.get("success", not error_message)),
            str(payload.get("decision") or ""),
            str(payload.get("risk_level") or ""),
            int(payload.get("est_tokens", payload.get("tokens", 0)) or 0),
            int(payload.get("result_size", 0) or 0),
            str(payload.get("input_hash") or ""),
            str(payload.get("output_hash") or ""),
            int(payload["duration_ms"]) if "duration_ms" in payload and payload["duration_ms"] is not None else None,
            str(payload.get("error_code") or ""),
            error_message,
            _salience_flag(namespace, action, tool_name, kind),
            payload,
        )
        if error_message:
            _bump_run_counters(conn, run_id, {"error_count": 1})
        count = _run_event_count(conn, run_id)
    return {"run_id": run_id, "appended": True, "event_id": event_id, "event_count": count}


def record_tool_call_data(root: Path, tool: str, target: str = "", success: bool = True, tokens: int = 0, detail: str = "") -> Dict[str, Any]:
    payload = {"tool": tool, "target": target, "success": bool(success), "tokens": int(tokens), "detail": detail}
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        namespace, action = _namespace_and_action(tool)
        target_value = str(target or "")
        path = target_value if any(ch in target_value for ch in ("/", "\\", ".")) else ""
        event_id = _insert_event(
            conn,
            run_id,
            "tool_call",
            namespace,
            action,
            tool,
            target_value,
            path,
            "",
            "",
            "",
            detail,
            bool(success),
            "",
            "",
            int(tokens),
            len(detail.encode("utf-8")),
            _hash_text(to_json_text({"tool": tool, "target": target_value})),
            _hash_text(detail),
            None,
            "",
            "" if success else "tool_call_failed",
            _salience_flag(namespace, action, tool, "tool_call"),
            payload,
        )
        deltas = {"tool_call_count": 1, "est_tokens_total": int(tokens), "result_size_total": len(detail.encode("utf-8"))}
        if namespace == "nexus":
            deltas["nexus_call_count"] = 1
        elif namespace == "thrift":
            deltas["thrift_call_count"] = 1
        elif namespace == "mnemo":
            deltas["mnemo_call_count"] = 1
        elif namespace == "router":
            deltas["router_call_count"] = 1
        elif namespace == "governor":
            deltas["governor_call_count"] = 1
        if _looks_like_file_read(action) and path:
            deltas["files_read_count"] = 1
        if _looks_like_edit(action):
            deltas["edit_count"] = 1
        if _looks_like_execute(action):
            deltas["execute_count"] = 1
        if not success:
            deltas["error_count"] = 1
        _bump_run_counters(conn, run_id, deltas)
        count = _run_event_count(conn, run_id)
    return {"run_id": run_id, "appended": True, "event_id": event_id, "event_count": count, "tool_call": payload}


def record_test_data(root: Path, command: str, exit_code: int, duration_seconds: Optional[float] = None, summary: str = "") -> Dict[str, Any]:
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        test_id = make_run_id()
        ts = utc_now_iso()
        duration_ms = None if duration_seconds is None else max(0, int(float(duration_seconds) * 1000.0))
        passed = int(exit_code) == 0
        test_payload = {"command": command, "exit_code": int(exit_code), "passed": bool(passed), "duration_seconds": duration_seconds, "summary": summary}
        conn.execute(
            "INSERT INTO run_tests(test_id, run_id, ts, command, success, exit_code, summary, duration_ms, data_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (test_id, run_id, ts, command, bool_to_int(passed), int(exit_code), summary, duration_ms, to_json_text(test_payload)),
        )
        _insert_event(
            conn,
            run_id,
            "test_run",
            "governor",
            "record_test",
            "governor_record_test",
            command,
            "",
            "",
            "",
            "",
            summary,
            passed,
            "",
            "",
            0,
            len(summary.encode("utf-8")),
            _hash_text(command),
            _hash_text(summary),
            duration_ms,
            "",
            "" if passed else "test_failed",
            True,
            test_payload,
        )
        deltas = {"test_count": 1, "execute_count": 1, "result_size_total": len(summary.encode("utf-8"))}
        if not passed:
            deltas["failed_test_count"] = 1
            deltas["error_count"] = 1
        _bump_run_counters(conn, run_id, deltas)
        count = _run_event_count(conn, run_id)
    return {"run_id": run_id, "recorded": True, "event_count": count, "test_run": test_run_to_dict(make_test_run(command, int(exit_code), duration_seconds, summary))}


def patch_check_data(
    root: Path,
    include_diff: bool = False,
    diff_root: Optional[Path] = None,
    diagnostic_tool: Optional[str] = None,
) -> Dict[str, Any]:
    warnings: List[str] = []
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        profile = _require_profile(str(run["profile"]))

        if diagnostic_tool:
            recorded_warning = _record_governance_call(conn, run_id, diagnostic_tool)
            if recorded_warning:
                warnings.append(recorded_warning)

        ledger = _ledger_from_db(conn, run)
        target_root = diff_root or root
        diff_text = get_git_diff(target_root)
        stats = analyze_unified_diff(diff_text)
        patch_result = evaluate_patch(stats, profile)
        test_summary = _collect_test_summary(conn, run_id)
        decision = evaluate_run(profile, ledger, patch_result=patch_result, test_summary=test_summary)
        decision_dict = _apply_governance_escalation(
            asdict(decision),
            stability={"stable": False, "state_hash": "", "consecutive_no_change": 0},
            loop_detected=False,
        )

        stability = {"stable": False, "state_hash": "", "consecutive_no_change": 0}
        if diagnostic_tool:
            try:
                stability = _update_diagnostic_state(conn, run_id, ledger, diagnostic_tool, patch_result.stats)
            except Exception as exc:  # pragma: no cover - defensive
                warnings.append("Failed to update diagnostic stability state: {0}".format(exc))
                stability = {"stable": False, "state_hash": "", "consecutive_no_change": 0}
            loop_detected = _detect_repeated_governance_loop(ledger)
            decision_dict = _apply_governance_escalation(decision_dict, stability, loop_detected)

        patch_id = make_run_id()
        conn.execute(
            "INSERT INTO run_patches(patch_id, run_id, ts, files_changed, lines_added, lines_deleted, risk_level, summary, diff_hash, data_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                patch_id,
                run_id,
                utc_now_iso(),
                int(stats.files_changed),
                int(stats.lines_added),
                int(stats.lines_deleted),
                patch_result.risk,
                patch_result.recommendation,
                _hash_text(diff_text),
                to_json_text(
                    {
                        "files": list(stats.files),
                        "largest_file": stats.largest_file,
                        "largest_file_changed_lines": stats.largest_file_changed_lines,
                        "warnings": list(patch_result.warnings),
                        "recommendation": patch_result.recommendation,
                        "decision": decision_dict,
                    }
                ),
            ),
        )
        _insert_event(
            conn,
            run_id,
            "patch_check",
            "governor",
            "patch_check",
            diagnostic_tool or "governor_patch_check",
            str(target_root),
            "",
            "",
            "",
            "include_diff={0}".format(bool(include_diff)),
            patch_result.recommendation,
            True,
            str(decision_dict.get("action", "continue")),
            str(decision_dict.get("risk", "low")),
            0,
            len(patch_result.recommendation.encode("utf-8")),
            _hash_text(str(target_root)),
            _hash_text(patch_result.recommendation),
            None,
            "",
            "",
            True,
            {
                "tool": diagnostic_tool or "governor_patch_check",
                "category": "governance_check" if diagnostic_tool else "patch_check",
                "stats": asdict(stats),
                "risk": patch_result.risk,
                "warnings": list(patch_result.warnings),
            },
        )
        _set_run_fields(
            conn,
            run_id,
            {
                "files_changed_count": int(stats.files_changed),
                "lines_added": int(stats.lines_added),
                "lines_deleted": int(stats.lines_deleted),
                "decision": str(decision_dict.get("action", "continue")),
                "risk_level": str(decision_dict.get("risk", "low")),
                "warning_count": len(list(decision_dict.get("warnings", []))),
            },
        )
        count = _run_event_count(conn, run_id)

    payload: Dict[str, Any] = {
        "run_id": run_id,
        "profile": profile.name,
        "patch_id": patch_id,
        "stats": asdict(stats),
        "risk": patch_result.risk,
        "warnings": list(patch_result.warnings) + warnings,
        "recommendation": patch_result.recommendation,
        "decision": decision_dict,
        "stable": bool(stability["stable"]),
        "state_hash": str(stability["state_hash"]),
        "consecutive_no_change": int(stability["consecutive_no_change"]),
        "event_count": count,
    }
    if include_diff:
        if len(diff_text) <= _DIFF_INCLUDE_LIMIT:
            payload["diff"] = diff_text
        else:
            payload["diff"] = ""
            payload["warnings"] = payload["warnings"] + [
                "Diff omitted because it exceeds {0} characters.".format(_DIFF_INCLUDE_LIMIT)
            ]
    return payload


def check_budget_data(root: Path, diff_root: Optional[Path] = None, diagnostic_tool: Optional[str] = None) -> Dict[str, Any]:
    warnings: List[str] = []
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        profile = _require_profile(str(run["profile"]))
        if diagnostic_tool:
            recorded_warning = _record_governance_call(conn, run_id, diagnostic_tool)
            if recorded_warning:
                warnings.append(recorded_warning)
        ledger = _ledger_from_db(conn, run)
        patch_stats = _latest_patch_stats(conn, run_id)
        if patch_stats is None:
            patch_stats = analyze_unified_diff(get_git_diff(diff_root or root))
        tests = _collect_test_summary(conn, run_id)
        usage = compute_budget_usage(ledger, patch_stats=patch_stats, test_summary=tests)
        decision = evaluate_budget(profile, usage)
        decision_dict = asdict(decision)

        stability = {"stable": False, "state_hash": "", "consecutive_no_change": 0}
        if diagnostic_tool:
            try:
                stability = _update_diagnostic_state(conn, run_id, ledger, diagnostic_tool, patch_stats)
            except Exception as exc:  # pragma: no cover - defensive
                warnings.append("Failed to update diagnostic stability state: {0}".format(exc))

            loop_detected = _detect_repeated_governance_loop(ledger)
            decision_dict = _apply_governance_escalation(decision_dict, stability, loop_detected)

        _set_run_fields(
            conn,
            run_id,
            {
                "decision": str(decision_dict.get("action", "continue")),
                "risk_level": str(decision_dict.get("risk", "low")),
                "warning_count": len(list(decision_dict.get("warnings", []))),
            },
        )
    return {
        "run_id": run_id,
        "profile": profile.name,
        "usage": asdict(usage),
        "budget": budget_profile_to_dict(profile),
        "decision": decision_dict,
        "stable": bool(stability["stable"]),
        "state_hash": str(stability["state_hash"]),
        "consecutive_no_change": int(stability["consecutive_no_change"]),
        "warnings": warnings,
    }


def status_data(root: Path, diff_root: Optional[Path] = None, diagnostic_tool: Optional[str] = None) -> Dict[str, Any]:
    warnings: List[str] = []
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        profile = _require_profile(str(run["profile"]))
        if diagnostic_tool:
            recorded_warning = _record_governance_call(conn, run_id, diagnostic_tool)
            if recorded_warning:
                warnings.append(recorded_warning)
        patch_stats = analyze_unified_diff(get_git_diff(diff_root or root))
        patch_result = evaluate_patch(patch_stats, profile)
        tests = _collect_test_summary(conn, run_id)
        ledger = _ledger_from_db(conn, run)
        usage = compute_budget_usage(ledger, patch_stats=patch_stats, test_summary=tests)
        decision = evaluate_run(profile, ledger, patch_result=patch_result, test_summary=tests)
        decision_dict = asdict(decision)

        stability = {"stable": False, "state_hash": "", "consecutive_no_change": 0}
        if diagnostic_tool:
            try:
                stability = _update_diagnostic_state(conn, run_id, ledger, diagnostic_tool, patch_stats)
            except Exception as exc:  # pragma: no cover - defensive
                warnings.append("Failed to update diagnostic stability state: {0}".format(exc))

            loop_detected = _detect_repeated_governance_loop(ledger)
            decision_dict = _apply_governance_escalation(decision_dict, stability, loop_detected)

        _set_run_fields(
            conn,
            run_id,
            {
                "decision": str(decision_dict.get("action", "continue")),
                "risk_level": str(decision_dict.get("risk", "low")),
                "files_changed_count": int(patch_stats.files_changed),
                "lines_added": int(patch_stats.lines_added),
                "lines_deleted": int(patch_stats.lines_deleted),
                "warning_count": len(list(decision_dict.get("warnings", []))),
            },
        )
        run_payload = _run_row_to_dict(_require_run_row(conn, run_id))
    return {
        "run_id": run_id,
        "profile": profile.name,
        "run": run_payload,
        "usage": asdict(usage),
        "patch": {"stats": asdict(patch_stats), "risk": patch_result.risk, "warnings": list(patch_result.warnings), "recommendation": patch_result.recommendation},
        "tests": test_summary_to_dict(tests),
        "decision": decision_dict,
        "stable": bool(stability["stable"]),
        "state_hash": str(stability["state_hash"]),
        "consecutive_no_change": int(stability["consecutive_no_change"]),
        "warnings": warnings,
    }


def finish_run_data(root: Path, status: Optional[str] = None, result: Optional[str] = None, final_summary: str = "") -> Dict[str, Any]:
    chosen = _resolve_finish_status(status, result)
    now = utc_now_iso()
    with connect_database(root) as conn:
        run = _require_active_run_row(conn)
        run_id = str(run["run_id"])
        summary = str(final_summary or run["final_summary"] or "")
        conn.execute(
            "UPDATE runs SET status=?, finished_at=?, updated_at=?, duration_ms=?, final_summary=? WHERE run_id = ?",
            (chosen, now, now, _duration_ms(str(run["started_at"]), now), summary, run_id),
        )
        upsert_run_fts(conn, run_id, str(run["task"] or ""), summary)
    return {"run_id": run_id, "finished": True, "status": chosen, "database": str(database_path(root))}


def reset_run_data(root: Path, yes: bool = False) -> Dict[str, Any]:
    if not yes:
        raise GovernorServiceError("confirmation_required", "Refusing to reset without explicit yes=true confirmation.")
    with connect_database(root) as conn:
        run = _fetch_active_run_row(conn)
        if run is None:
            return {"reset": True, "active_run": None}
        run_id = str(run["run_id"])
        now = utc_now_iso()
        conn.execute(
            "UPDATE runs SET status='abandoned', finished_at=?, updated_at=?, duration_ms=? WHERE run_id = ?",
            (now, now, _duration_ms(str(run["started_at"]), now), run_id),
        )
    return {"reset": True, "active_run": run_id}


def recent_runs_data(root: Path, limit: int = 10, profile: Optional[str] = None, status: Optional[str] = None) -> Dict[str, Any]:
    lim = max(1, min(int(limit), 200))
    where = []
    params: List[Any] = []
    if profile:
        where.append("profile = ?")
        params.append(profile)
    if status:
        where.append("status = ?")
        params.append(status)
    sql = "SELECT * FROM runs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY started_at DESC LIMIT ?"
    params.append(lim)
    with connect_database(root) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    runs = [_compact_run(_run_row_to_dict(row)) for row in rows]
    return {"runs": runs, "count": len(runs)}


def get_run_data(root: Path, run_id: str, include_events: bool = False) -> Dict[str, Any]:
    with connect_database(root) as conn:
        run = _require_run_row(conn, run_id)
        out: Dict[str, Any] = {"run": _run_row_to_dict(run)}
        if include_events:
            out["events"] = _load_events_for_run(conn, run_id)
    return out


def _search_runs_like(conn: sqlite3.Connection, query: str, limit: int) -> List[sqlite3.Row]:
    pattern = "%{0}%".format(query)
    return conn.execute(
        """
        SELECT DISTINCT r.*
        FROM runs r
        LEFT JOIN run_events e ON e.run_id = r.run_id
        WHERE r.task LIKE ? OR r.final_summary LIKE ? OR e.salience_text LIKE ?
        ORDER BY r.started_at DESC
        LIMIT ?
        """,
        (pattern, pattern, pattern, limit),
    ).fetchall()


def search_runs_data(root: Path, query: str, limit: int = 10) -> Dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        raise GovernorServiceError("invalid_arguments", "Field 'query' must be a non-empty string.")
    lim = max(1, min(int(limit), 200))
    with connect_database(root) as conn:
        used_fts = False
        if has_fts_table(conn, "run_fts"):
            try:
                rows = conn.execute(
                    """
                    SELECT r.*
                    FROM run_fts f
                    JOIN runs r ON r.run_id = f.run_id
                    WHERE run_fts MATCH ?
                    ORDER BY bm25(run_fts), r.started_at DESC
                    LIMIT ?
                    """,
                    (q, lim),
                ).fetchall()
                used_fts = True
            except sqlite3.OperationalError:
                rows = _search_runs_like(conn, q, lim)
        else:
            rows = _search_runs_like(conn, q, lim)
    return {"query": q, "runs": [_compact_run(_run_row_to_dict(row)) for row in rows], "count": len(rows), "fts_used": used_fts}


def recent_events_data(root: Path, limit: int = 20, run_id: Optional[str] = None, namespace: Optional[str] = None, tool_name: Optional[str] = None) -> Dict[str, Any]:
    lim = max(1, min(int(limit), 500))
    where = []
    params: List[Any] = []
    if run_id:
        where.append("run_id = ?")
        params.append(run_id)
    if namespace:
        where.append("namespace = ?")
        params.append(namespace)
    if tool_name:
        where.append("tool_name = ?")
        params.append(tool_name)
    sql = "SELECT * FROM run_events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts DESC, seq DESC LIMIT ?"
    params.append(lim)
    with connect_database(root) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    events = [_event_row_to_dict(row) for row in rows]
    return {"events": events, "count": len(events)}


def _search_events_like(conn: sqlite3.Connection, query: str, limit: int, run_id: Optional[str]) -> List[sqlite3.Row]:
    pattern = "%{0}%".format(query)
    if run_id:
        return conn.execute(
            """
            SELECT * FROM run_events
            WHERE run_id = ?
              AND (salience_text LIKE ? OR query_text LIKE ? OR result_summary LIKE ? OR target LIKE ? OR path LIKE ? OR tool_name LIKE ?)
            ORDER BY ts DESC, seq DESC
            LIMIT ?
            """,
            (run_id, pattern, pattern, pattern, pattern, pattern, pattern, limit),
        ).fetchall()
    return conn.execute(
        """
        SELECT * FROM run_events
        WHERE salience_text LIKE ? OR query_text LIKE ? OR result_summary LIKE ? OR target LIKE ? OR path LIKE ? OR tool_name LIKE ?
        ORDER BY ts DESC, seq DESC
        LIMIT ?
        """,
        (pattern, pattern, pattern, pattern, pattern, pattern, limit),
    ).fetchall()


def search_events_data(root: Path, query: str, limit: int = 20, run_id: Optional[str] = None) -> Dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        raise GovernorServiceError("invalid_arguments", "Field 'query' must be a non-empty string.")
    lim = max(1, min(int(limit), 500))
    with connect_database(root) as conn:
        used_fts = False
        if has_fts_table(conn, "run_event_fts"):
            try:
                if run_id:
                    rows = conn.execute(
                        """
                        SELECT e.*
                        FROM run_event_fts f
                        JOIN run_events e ON e.event_id = f.event_id
                        WHERE run_event_fts MATCH ? AND e.run_id = ?
                        ORDER BY bm25(run_event_fts), e.ts DESC
                        LIMIT ?
                        """,
                        (q, run_id, lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT e.*
                        FROM run_event_fts f
                        JOIN run_events e ON e.event_id = f.event_id
                        WHERE run_event_fts MATCH ?
                        ORDER BY bm25(run_event_fts), e.ts DESC
                        LIMIT ?
                        """,
                        (q, lim),
                    ).fetchall()
                used_fts = True
            except sqlite3.OperationalError:
                rows = _search_events_like(conn, q, lim, run_id)
        else:
            rows = _search_events_like(conn, q, lim, run_id)
    events = [_event_row_to_dict(row) for row in rows]
    return {"query": q, "events": events, "count": len(events), "fts_used": used_fts}


def get_event_data(root: Path, event_id: str) -> Dict[str, Any]:
    with connect_database(root) as conn:
        row = conn.execute("SELECT * FROM run_events WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            raise GovernorServiceError("event_not_found", "Event not found: {0}".format(event_id), details={"event_id": event_id})
    return {"event": _event_row_to_dict(row)}


def _stale_candidates(conn: sqlite3.Connection, stale_after_minutes: int) -> List[Dict[str, Any]]:
    threshold = datetime.now(timezone.utc) - timedelta(minutes=max(1, stale_after_minutes))
    rows = conn.execute("SELECT * FROM runs WHERE status='active' ORDER BY updated_at ASC").fetchall()
    out = []
    for row in rows:
        updated = _parse_iso_utc(str(row["updated_at"] or ""))
        if updated is not None and updated <= threshold:
            out.append(_run_row_to_dict(row))
    return out


def _prune_candidates(conn: sqlite3.Connection, older_than_days: int) -> List[Dict[str, Any]]:
    threshold = datetime.now(timezone.utc) - timedelta(days=max(1, older_than_days))
    rows = conn.execute("SELECT * FROM run_events ORDER BY ts ASC").fetchall()
    out = []
    for row in rows:
        ts = _parse_iso_utc(str(row["ts"] or ""))
        if ts is not None and ts <= threshold:
            out.append(_event_row_to_dict(row))
    return out


def _export_jsonl(conn: sqlite3.Connection, path: Path) -> Dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for table, record_type, order in (
            ("runs", "run", "started_at"),
            ("run_events", "event", "ts"),
            ("run_tests", "test", "ts"),
            ("run_patches", "patch", "ts"),
        ):
            for row in conn.execute("SELECT * FROM {0} ORDER BY {1} ASC".format(table, order)):
                handle.write(to_json_text({"record_type": record_type, "record": row_to_dict(row)}) + "\n")
                rows_written += 1
    return {"export_path": str(path), "rows_written": rows_written}


def maintenance_data(
    root: Path,
    action: str,
    confirm: bool = False,
    stale_after_minutes: int = 120,
    prune_older_than_days: int = 30,
    export_path: Optional[str] = None,
) -> Dict[str, Any]:
    op = str(action or "").strip().lower()
    allowed = {
        "doctor",
        "stale_runs",
        "close_stale_runs_dry_run",
        "close_stale_runs_apply",
        "prune_old_events_dry_run",
        "prune_old_events_apply",
        "export_jsonl",
    }
    if op not in allowed:
        raise GovernorServiceError("invalid_arguments", "Unknown maintenance action: {0}".format(op), details={"allowed": sorted(allowed)})
    with connect_database(root) as conn:
        if op == "doctor":
            payload = doctor_data(root, package_version="unknown")
            payload["maintenance_action"] = op
            payload["confirm_required"] = False
            return payload
        if op == "stale_runs":
            stale = _stale_candidates(conn, stale_after_minutes)
            return {"action": op, "stale_after_minutes": stale_after_minutes, "stale_runs": [_compact_run(item) for item in stale], "count": len(stale)}
        if op == "close_stale_runs_dry_run":
            stale = _stale_candidates(conn, stale_after_minutes)
            return {"action": op, "apply": False, "stale_after_minutes": stale_after_minutes, "candidates": [_compact_run(item) for item in stale], "count": len(stale)}
        if op == "close_stale_runs_apply":
            if not confirm:
                raise GovernorServiceError("confirmation_required", "close_stale_runs_apply requires confirm=true.")
            stale = _stale_candidates(conn, stale_after_minutes)
            now = utc_now_iso()
            closed = []
            for item in stale:
                run_id = str(item["run_id"])
                conn.execute(
                    "UPDATE runs SET status='abandoned', finished_at=?, updated_at=?, duration_ms=? WHERE run_id = ?",
                    (now, now, _duration_ms(str(item.get("started_at") or ""), now), run_id),
                )
                closed.append(run_id)
            return {"action": op, "apply": True, "closed_run_ids": closed, "count": len(closed)}
        if op == "prune_old_events_dry_run":
            candidates = _prune_candidates(conn, prune_older_than_days)
            return {
                "action": op,
                "apply": False,
                "older_than_days": prune_older_than_days,
                "count": len(candidates),
                "sample_event_ids": [str(item.get("event_id", "")) for item in candidates[:50]],
            }
        if op == "prune_old_events_apply":
            if not confirm:
                raise GovernorServiceError("confirmation_required", "prune_old_events_apply requires confirm=true.")
            candidates = _prune_candidates(conn, prune_older_than_days)
            for item in candidates:
                conn.execute("DELETE FROM run_events WHERE event_id = ?", (str(item.get("event_id", "")),))
            return {"action": op, "apply": True, "older_than_days": prune_older_than_days, "deleted_count": len(candidates)}
        if op == "export_jsonl":
            if export_path:
                target = Path(export_path)
                if not target.is_absolute():
                    target = (root / target).resolve()
            else:
                target = run_archive_path(root)
            return {"action": op, **_export_jsonl(conn, target)}
    raise GovernorServiceError("internal_error", "Unhandled maintenance action.")
