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

from . import __version__ as _PACKAGE_VERSION
from .budget import (
    budget_profile_to_dict,
    get_budget_profile,
    list_budget_profiles,
    load_profile_overrides,
)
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
from .patch_guard import PatchStats, analyze_unified_diff, evaluate_patch, get_git_diff, get_untracked_files
from .policy import compute_budget_usage, evaluate_budget, evaluate_run
from .taxonomy import looks_like_edit, looks_like_execute, looks_like_file_read, looks_like_path, namespace_and_action
from .test_report import make_test_run, summarize_tests, test_run_to_dict, test_summary_to_dict
from .thrift_sync import load_thrift_events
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
_RUN_FIELD_COLUMNS = {
    "status",
    "decision",
    "risk_level",
    "finished_at",
    "duration_ms",
    "final_summary",
    "files_changed_count",
    "lines_added",
    "lines_deleted",
    "warning_count",
}
_PROFILE_OVERRIDES_CACHE: Dict[str, Tuple[Tuple[float, int], Dict[str, Any]]] = {}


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


def _run_session_id(payload: Dict[str, Any]) -> str:
    data = payload.get("data")
    if isinstance(data, dict):
        return str(data.get("session_id") or "")
    return ""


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


def _require_profile(name: str, root: Optional[Path] = None) -> Any:
    try:
        overrides = _profile_overrides(root or Path.cwd())[0]
        return get_budget_profile(name, overrides=overrides)
    except ValueError as exc:
        raise GovernorServiceError("invalid_profile", str(exc), details={"profile": name}) from exc


def _profiles_config_path(root: Path) -> Path:
    raw = os.environ.get("AGENT_GOVERNOR_PROFILES", "").strip()
    if not raw:
        return default_state_dir(root) / "profiles.json"
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate.resolve()
    return (root / candidate).resolve()


def _profile_overrides(root: Path) -> Tuple[Dict[str, Any], Dict[str, str], Path]:
    path = _profiles_config_path(root)
    if not path.exists():
        return {}, {}, path
    try:
        stat = path.stat()
    except OSError:
        return {}, {}, path
    key = str(path)
    cached = _PROFILE_OVERRIDES_CACHE.get(key)
    signature = (stat.st_mtime, int(stat.st_size))
    if cached and cached[0] == signature:
        payload = cached[1]
        return dict(payload["profiles"]), dict(payload["errors"]), path
    profiles, errors = load_profile_overrides(path)
    _PROFILE_OVERRIDES_CACHE[key] = (signature, {"profiles": dict(profiles), "errors": dict(errors)})
    return profiles, errors, path


def _resolve_export_path(root: Path, raw: Optional[str]) -> Path:
    if not raw:
        return run_archive_path(root)
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise GovernorServiceError(
            "export_path_outside_root",
            "export_path must resolve inside the governor root.",
            details={"export_path": str(resolved), "root": str(root_resolved)},
        )
    return resolved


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


def _resolve_target_run_row(conn: sqlite3.Connection, run_id: Optional[str]) -> sqlite3.Row:
    if run_id:
        row = _require_run_row(conn, run_id)
        if str(row["status"]) != "active":
            raise GovernorServiceError(
                "run_not_active",
                "Run {0} is not active.".format(run_id),
                details={"run_id": run_id, "status": str(row["status"])},
            )
        return row
    return _require_active_run_row(conn)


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
    for key in payload.keys():
        if key not in _RUN_FIELD_COLUMNS:
            raise GovernorServiceError("internal_error", "Unknown run field: {0}".format(key))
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
    ts = utc_now_iso()
    salience_text = _build_salience_text(tool_name, target, result_summary, error_message)
    params = (
        event_id,
        run_id,
        0,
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
    )
    for attempt in range(4):
        seq = _next_event_seq(conn, run_id)
        try:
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
                (params[0], params[1], seq) + params[3:],
            )
            break
        except sqlite3.IntegrityError:
            if attempt == 3:
                raise GovernorServiceError(
                    "event_seq_conflict",
                    "Unable to allocate a unique event sequence.",
                    details={"run_id": run_id},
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
    namespace, action = namespace_and_action(tool_name)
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


def list_profiles_data(root: Optional[Path] = None) -> Dict[str, Any]:
    overrides, errors, _path = _profile_overrides(root or Path.cwd())
    names = list_budget_profiles(overrides=overrides)
    details = [budget_profile_to_dict(get_budget_profile(name, overrides=overrides)) for name in names]
    custom_profiles = sorted(overrides.keys())
    return {
        "profiles": names,
        "details": details,
        "profile_details": {item["name"]: item for item in details},
        "custom_profiles": custom_profiles,
        "profile_errors": errors,
    }


def doctor_data(root: Path, package_version: str) -> Dict[str, Any]:
    package = importlib.import_module("agent_governor")
    overrides, errors, config_path = _profile_overrides(root)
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
        "profiles_config_path": str(config_path),
        "profiles_config_exists": config_path.exists(),
        "custom_profile_count": len(overrides),
        "profile_errors": errors,
        "python": sys.version,
        "executable": sys.executable,
    }


def version_data(package_version: str) -> Dict[str, Any]:
    return {"version": package_version}


def start_run_data(
    root: Path,
    task: str,
    profile_name: str,
    force: bool = False,
    enforce_no_active: bool = False,
    allow_parallel: bool = False,
) -> Dict[str, Any]:
    profile = _require_profile(profile_name, root)
    now = utc_now_iso()
    abandoned_run_id = None
    session_id = os.environ.get("AGENT_SUITE_SESSION_ID", "").strip() or None
    with connect_database(root) as conn:
        active = _fetch_active_run_row(conn)
        if active is not None and not allow_parallel and not force and enforce_no_active:
            raise GovernorServiceError("active_run_exists", "An active run already exists. Finish or reset it, or pass force=true.", details={"run_id": str(active["run_id"])})
        if active is not None and not allow_parallel and (force or not enforce_no_active):
            abandoned_run_id = str(active["run_id"])
            conn.execute(
                "UPDATE runs SET status='abandoned', finished_at=?, updated_at=?, duration_ms=? WHERE run_id = ?",
                (now, now, _duration_ms(str(active["started_at"]), now), abandoned_run_id),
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
                to_json_text({"diagnostic_state": {}, "session_id": session_id}),
            ),
        )
        upsert_run_fts(conn, run_id, task, "")
        run = _run_row_to_dict(_require_run_row(conn, run_id))
    payload = {"started": True, "run_id": run_id, "run": run, "budget": budget_profile_to_dict(profile)}
    if abandoned_run_id:
        payload["abandoned_run_id"] = abandoned_run_id
    payload["session_id"] = session_id or ""
    return payload


def record_event_data(root: Path, kind: str, data: Optional[Dict[str, Any]] = None, run_id: Optional[str] = None) -> Dict[str, Any]:
    payload = dict(data or {})
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        tool_name = str(payload.get("tool") or payload.get("tool_name") or "")
        namespace, action = namespace_and_action(tool_name)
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


def record_tool_call_data(
    root: Path,
    tool: str,
    target: str = "",
    success: bool = True,
    tokens: int = 0,
    detail: str = "",
    run_id: Optional[str] = None,
    input_hash: str = "",
) -> Dict[str, Any]:
    payload = {"tool": tool, "target": target, "success": bool(success), "tokens": int(tokens), "detail": detail}
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        namespace, action = namespace_and_action(tool)
        target_value = str(target or "")
        path = target_value if looks_like_path(target_value) else ""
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
            str(input_hash or _hash_text(to_json_text({"tool": tool, "target": target_value}))),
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
        if looks_like_file_read(action) and path:
            deltas["files_read_count"] = 1
        if looks_like_edit(action):
            deltas["edit_count"] = 1
        if looks_like_execute(action, namespace):
            deltas["execute_count"] = 1
        if not success:
            deltas["error_count"] = 1
        _bump_run_counters(conn, run_id, deltas)
        count = _run_event_count(conn, run_id)
    return {"run_id": run_id, "appended": True, "event_id": event_id, "event_count": count, "tool_call": payload}


def record_test_data(
    root: Path,
    command: str,
    exit_code: int,
    duration_seconds: Optional[float] = None,
    summary: str = "",
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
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
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    warnings: List[str] = []
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        profile = _require_profile(str(run["profile"]), root)

        if diagnostic_tool:
            recorded_warning = _record_governance_call(conn, run_id, diagnostic_tool)
            if recorded_warning:
                warnings.append(recorded_warning)

        ledger = _ledger_from_db(conn, run)
        target_root = diff_root or root
        diff_text = get_git_diff(target_root)
        stats = analyze_unified_diff(diff_text)
        untracked_files = get_untracked_files(target_root)
        if untracked_files:
            combined_files = list(stats.files)
            for path_value in untracked_files:
                if path_value not in combined_files:
                    combined_files.append(path_value)
            largest_file = stats.largest_file or (combined_files[0] if combined_files else None)
            stats = PatchStats(
                files_changed=len(combined_files),
                lines_added=stats.lines_added,
                lines_deleted=stats.lines_deleted,
                total_lines_changed=stats.total_lines_changed,
                files=combined_files,
                largest_file=largest_file,
                largest_file_changed_lines=stats.largest_file_changed_lines,
            )
            warnings.append("untracked files counted: {0}".format(len(untracked_files)))
        patch_result = evaluate_patch(stats, profile)
        test_summary = _collect_test_summary(conn, run_id)
        decision = evaluate_run(profile, ledger, patch_result=patch_result, test_summary=test_summary)
        decision_dict = asdict(decision)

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


def check_budget_data(
    root: Path,
    diff_root: Optional[Path] = None,
    diagnostic_tool: Optional[str] = None,
    run_id: Optional[str] = None,
    record_check: bool = True,
) -> Dict[str, Any]:
    warnings: List[str] = []
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        profile = _require_profile(str(run["profile"]), root)
        if diagnostic_tool and record_check:
            recorded_warning = _record_governance_call(conn, run_id, diagnostic_tool)
            if recorded_warning:
                warnings.append(recorded_warning)
        ledger = _ledger_from_db(conn, run)
        patch_stats = analyze_unified_diff(get_git_diff(diff_root or root))
        tests = _collect_test_summary(conn, run_id)
        usage = compute_budget_usage(ledger, patch_stats=patch_stats, test_summary=tests, started_at=str(run["started_at"]))
        decision = evaluate_budget(profile, usage)
        decision_dict = asdict(decision)

        stability = {"stable": False, "state_hash": "", "consecutive_no_change": 0}
        if diagnostic_tool and record_check:
            try:
                stability = _update_diagnostic_state(conn, run_id, ledger, diagnostic_tool, patch_stats)
            except Exception as exc:  # pragma: no cover - defensive
                warnings.append("Failed to update diagnostic stability state: {0}".format(exc))

            loop_detected = _detect_repeated_governance_loop(ledger)
            decision_dict = _apply_governance_escalation(decision_dict, stability, loop_detected)

        if record_check:
            _set_run_fields(
                conn,
                run_id,
                {
                    "decision": str(decision_dict.get("action", "continue")),
                    "risk_level": str(decision_dict.get("risk", "low")),
                    "warning_count": len(list(decision_dict.get("warnings", []))),
                },
            )
    payload = {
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
    if not record_check:
        payload["read_only"] = True
    return payload


def status_data(
    root: Path,
    diff_root: Optional[Path] = None,
    diagnostic_tool: Optional[str] = None,
    run_id: Optional[str] = None,
    record_check: bool = True,
) -> Dict[str, Any]:
    warnings: List[str] = []
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        profile = _require_profile(str(run["profile"]), root)
        if diagnostic_tool and record_check:
            recorded_warning = _record_governance_call(conn, run_id, diagnostic_tool)
            if recorded_warning:
                warnings.append(recorded_warning)
        patch_stats = analyze_unified_diff(get_git_diff(diff_root or root))
        patch_result = evaluate_patch(patch_stats, profile)
        tests = _collect_test_summary(conn, run_id)
        ledger = _ledger_from_db(conn, run)
        usage = compute_budget_usage(ledger, patch_stats=patch_stats, test_summary=tests, started_at=str(run["started_at"]))
        decision = evaluate_run(profile, ledger, patch_result=patch_result, test_summary=tests)
        decision_dict = asdict(decision)

        stability = {"stable": False, "state_hash": "", "consecutive_no_change": 0}
        if diagnostic_tool and record_check:
            try:
                stability = _update_diagnostic_state(conn, run_id, ledger, diagnostic_tool, patch_stats)
            except Exception as exc:  # pragma: no cover - defensive
                warnings.append("Failed to update diagnostic stability state: {0}".format(exc))

            loop_detected = _detect_repeated_governance_loop(ledger)
            decision_dict = _apply_governance_escalation(decision_dict, stability, loop_detected)

        if record_check:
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
        else:
            run_payload = _run_row_to_dict(run)
    payload = {
        "run_id": run_id,
        "profile": profile.name,
        "run": run_payload,
        "session_id": _run_session_id(run_payload),
        "usage": asdict(usage),
        "patch": {"stats": asdict(patch_stats), "risk": patch_result.risk, "warnings": list(patch_result.warnings), "recommendation": patch_result.recommendation},
        "tests": test_summary_to_dict(tests),
        "decision": decision_dict,
        "stable": bool(stability["stable"]),
        "state_hash": str(stability["state_hash"]),
        "consecutive_no_change": int(stability["consecutive_no_change"]),
        "warnings": warnings,
    }
    if not record_check:
        payload["read_only"] = True
    return payload


def finish_run_data(
    root: Path,
    status: Optional[str] = None,
    result: Optional[str] = None,
    final_summary: str = "",
    run_id: Optional[str] = None,
    write_report: bool = False,
) -> Dict[str, Any]:
    chosen = _resolve_finish_status(status, result)
    now = utc_now_iso()
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        summary = str(final_summary or run["final_summary"] or "")
        conn.execute(
            "UPDATE runs SET status=?, finished_at=?, updated_at=?, duration_ms=?, final_summary=? WHERE run_id = ?",
            (chosen, now, now, _duration_ms(str(run["started_at"]), now), summary, run_id),
        )
        upsert_run_fts(conn, run_id, str(run["task"] or ""), summary)
        payload = _run_row_to_dict(_require_run_row(conn, run_id))
    out = {"run_id": run_id, "finished": True, "status": chosen, "database": str(database_path(root))}
    if write_report:
        report_path = _write_run_report(root, payload)
        out["report_path"] = str(report_path)
    return out


def _write_run_report(root: Path, run_payload: Dict[str, Any]) -> Path:
    run_id = str(run_payload["run_id"])
    profile = _require_profile(str(run_payload["profile"]), root)
    report_dir = default_state_dir(root) / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / "{0}.md".format(run_id)
    with connect_database(root) as conn:
        ledger = _ledger_from_db(conn, _require_run_row(conn, run_id))
        patch_stats = _latest_patch_stats(conn, run_id) or PatchStats(0, 0, 0, 0, [], None, 0)
        tests = _collect_test_summary(conn, run_id)
        usage = compute_budget_usage(ledger, patch_stats=patch_stats, test_summary=tests, started_at=str(run_payload.get("started_at") or ""))
        decision_rows = conn.execute(
            "SELECT ts, event_type, decision, risk_level, data_json FROM run_events WHERE run_id = ? AND decision != '' ORDER BY ts ASC, seq ASC",
            (run_id,),
        ).fetchall()
        patch_rows = conn.execute(
            "SELECT ts, files_changed, lines_added, lines_deleted, risk_level FROM run_patches WHERE run_id = ? ORDER BY ts ASC",
            (run_id,),
        ).fetchall()
        failed_tests = conn.execute(
            "SELECT command FROM run_tests WHERE run_id = ? AND success = 0 ORDER BY ts DESC LIMIT 5",
            (run_id,),
        ).fetchall()
    metrics = [
        ("tool_calls", usage.tool_calls, profile.max_tool_calls),
        ("thrift_calls", usage.thrift_calls, profile.max_thrift_calls),
        ("files_changed", usage.files_changed, profile.max_files_changed),
        ("tests", usage.tests, profile.max_tests),
        ("est_tokens", usage.est_tokens, profile.max_est_tokens),
        ("run_minutes", usage.run_minutes, profile.max_run_minutes),
    ]
    lines = [
        "# Run {0}".format(run_id),
        "",
        "task: {0}".format(run_payload.get("task", "")),
        "profile: {0}".format(run_payload.get("profile", "")),
        "status: {0}".format(run_payload.get("status", "")),
        "duration_ms: {0}".format(run_payload.get("duration_ms", "")),
        "started_at: {0}".format(run_payload.get("started_at", "")),
        "finished_at: {0}".format(run_payload.get("finished_at", "")),
        "",
        "## Budget utilization",
    ]
    for name, used, limit in metrics:
        pct = 0 if not limit else int((float(used) / float(limit)) * 100)
        lines.append("- {0}: {1}/{2} ({3}%)".format(name, used, limit, pct))
    lines.extend(["", "## Decision timeline"])
    for row in decision_rows:
        data = from_json_text(row["data_json"], {})
        first_warning = ""
        if isinstance(data, dict):
            warnings = data.get("warnings", [])
            if isinstance(warnings, list) and warnings:
                first_warning = str(warnings[0])
        lines.append(
            "- {0}: {1} {2} {3}".format(
                str(row["ts"] or ""),
                str(row["event_type"] or ""),
                str(row["decision"] or ""),
                first_warning,
            ).rstrip()
        )
    lines.extend(["", "## Patches"])
    for row in patch_rows:
        lines.append(
            "- {0}: files={1} +{2}/-{3} risk={4}".format(
                str(row["ts"] or ""),
                int(row["files_changed"] or 0),
                int(row["lines_added"] or 0),
                int(row["lines_deleted"] or 0),
                str(row["risk_level"] or ""),
            )
        )
    lines.extend(["", "## Tests"])
    lines.append(
        "- total={0} passed={1} failed={2}".format(
            int(tests.total_runs),
            int(tests.passed_runs),
            int(tests.failed_runs),
        )
    )
    for row in failed_tests:
        lines.append("- failed: {0}".format(str(row["command"] or "")))
    lines.extend(["", "## Final summary", str(run_payload.get("final_summary", "") or "")])
    path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    return path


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


def recent_runs_data(
    root: Path,
    limit: int = 10,
    profile: Optional[str] = None,
    status: Optional[str] = None,
    offset: int = 0,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    lim = max(1, min(int(limit), 200))
    off = max(0, min(int(offset), 10000))
    where = []
    params: List[Any] = []
    if profile:
        where.append("profile = ?")
        params.append(profile)
    if status:
        where.append("status = ?")
        params.append(status)
    if session_id:
        where.append("json_extract(data_json, '$.session_id') = ?")
        params.append(session_id)
    sql = "SELECT * FROM runs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY started_at DESC LIMIT ? OFFSET ?"
    params.extend([lim, off])
    with connect_database(root) as conn:
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.OperationalError:
            if session_id:
                where = [item for item in where if not item.startswith("json_extract(")]
                params = [profile] if profile else []
                if status:
                    params.append(status)
                where.append("data_json LIKE ?")
                params.append('%"session_id":"{0}"%'.format(session_id.replace('"', '\\"')))
                sql = "SELECT * FROM runs"
                if where:
                    sql += " WHERE " + " AND ".join(where)
                sql += " ORDER BY started_at DESC LIMIT ? OFFSET ?"
                params.extend([lim, off])
                rows = conn.execute(sql, tuple(params)).fetchall()
            else:
                raise
    runs = [_compact_run(_run_row_to_dict(row)) for row in rows]
    return {"runs": runs, "count": len(runs)}


def get_run_data(root: Path, run_id: str, include_events: bool = False, events_limit: int = 200) -> Dict[str, Any]:
    lim = max(1, min(int(events_limit), 2000))
    with connect_database(root) as conn:
        run = _require_run_row(conn, run_id)
        run_payload = _run_row_to_dict(run)
        out: Dict[str, Any] = {"run": run_payload, "session_id": _run_session_id(run_payload)}
        if include_events:
            total = int((conn.execute("SELECT COUNT(*) AS c FROM run_events WHERE run_id = ?", (run_id,)).fetchone() or {"c": 0})["c"])
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM run_events WHERE run_id = ? ORDER BY ts DESC, seq DESC LIMIT ?) ORDER BY seq ASC, ts ASC",
                (run_id, lim),
            ).fetchall()
            out["events"] = [_event_row_to_dict(row) for row in rows]
            out["events_total"] = total
            out["events_truncated"] = total > len(rows)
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


def search_runs_data(root: Path, query: str, limit: int = 10, offset: int = 0) -> Dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        raise GovernorServiceError("invalid_arguments", "Field 'query' must be a non-empty string.")
    lim = max(1, min(int(limit), 200))
    off = max(0, min(int(offset), 10000))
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
                    LIMIT ? OFFSET ?
                    """,
                    (q, lim, off),
                ).fetchall()
                used_fts = True
            except sqlite3.OperationalError:
                rows = _search_runs_like(conn, q, lim)
                rows = rows[off : off + lim]
        else:
            rows = _search_runs_like(conn, q, lim)
            rows = rows[off : off + lim]
    return {"query": q, "runs": [_compact_run(_run_row_to_dict(row)) for row in rows], "count": len(rows), "fts_used": used_fts}


def recent_events_data(
    root: Path,
    limit: int = 20,
    run_id: Optional[str] = None,
    namespace: Optional[str] = None,
    tool_name: Optional[str] = None,
    offset: int = 0,
) -> Dict[str, Any]:
    lim = max(1, min(int(limit), 500))
    off = max(0, min(int(offset), 10000))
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
    sql += " ORDER BY ts DESC, seq DESC LIMIT ? OFFSET ?"
    params.extend([lim, off])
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


def search_events_data(root: Path, query: str, limit: int = 20, run_id: Optional[str] = None, offset: int = 0) -> Dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        raise GovernorServiceError("invalid_arguments", "Field 'query' must be a non-empty string.")
    lim = max(1, min(int(limit), 500))
    off = max(0, min(int(offset), 10000))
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
                        LIMIT ? OFFSET ?
                        """,
                        (q, run_id, lim, off),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT e.*
                        FROM run_event_fts f
                        JOIN run_events e ON e.event_id = f.event_id
                        WHERE run_event_fts MATCH ?
                        ORDER BY bm25(run_event_fts), e.ts DESC
                        LIMIT ? OFFSET ?
                        """,
                        (q, lim, off),
                    ).fetchall()
                used_fts = True
            except sqlite3.OperationalError:
                rows = _search_events_like(conn, q, lim + off, run_id)[off : off + lim]
        else:
            rows = _search_events_like(conn, q, lim + off, run_id)[off : off + lim]
    events = [_event_row_to_dict(row) for row in rows]
    return {"query": q, "events": events, "count": len(events), "fts_used": used_fts}


def get_event_data(root: Path, event_id: str) -> Dict[str, Any]:
    with connect_database(root) as conn:
        row = conn.execute("SELECT * FROM run_events WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            raise GovernorServiceError("event_not_found", "Event not found: {0}".format(event_id), details={"event_id": event_id})
    return {"event": _event_row_to_dict(row)}


def sync_thrift_data(root: Path, run_id: Optional[str] = None, thrift_sqlite: Optional[str] = None) -> Dict[str, Any]:
    with connect_database(root) as conn:
        run = _resolve_target_run_row(conn, run_id)
        run_id = str(run["run_id"])
        run_payload = _run_row_to_dict(run)
        session_id = _run_session_id(run_payload) or None
        finished_at = str(run["finished_at"] or utc_now_iso())
        try:
            sync_payload = load_thrift_events(
                root,
                started_at=str(run["started_at"]),
                finished_at=finished_at,
                thrift_sqlite=thrift_sqlite,
                session_id=session_id,
            )
        except FileNotFoundError as exc:
            raise GovernorServiceError("thrift_db_not_found", "Thrift SQLite database not found.", details={"path": str(exc)}) from exc
        except ValueError:
            raise GovernorServiceError("thrift_db_not_found", "Thrift SQLite database must resolve inside the governor root.")
        except sqlite3.OperationalError as exc:
            raise GovernorServiceError("thrift_schema_unsupported", str(exc)) from exc
        warnings: List[str] = []
        if session_id and not sync_payload["rows"]:
            thrift_path = Path(sync_payload["path"])
            uri = "file:{0}?mode=ro".format(thrift_path.as_posix().replace(":", "%3A"))
            conn_ro = sqlite3.connect(uri, uri=True)
            try:
                row = conn_ro.execute(
                    "SELECT COUNT(*) FROM economy_events WHERE ts >= ? AND ts <= ?",
                    (str(run["started_at"]), finished_at),
                ).fetchone()
            finally:
                conn_ro.close()
            unmatched = int(row[0] or 0) if row is not None else 0
            if unmatched > 0:
                warnings.append(
                    "0 events matched session '{0}' but {1} events exist in the window; check THRIFT_SESSION_ID/AGENT_SUITE_SESSION_ID alignment".format(
                        session_id,
                        unmatched,
                    )
                )
        existing = {
            str(row["input_hash"] or "")
            for row in conn.execute(
                "SELECT input_hash FROM run_events WHERE run_id = ? AND namespace = 'thrift' AND input_hash != ''",
                (run_id,),
            ).fetchall()
        }
        imported = 0
        skipped = 0
        for row in sync_payload["rows"]:
            content_hash = str(row["content_hash"] or "")
            if content_hash and content_hash in existing:
                skipped += 1
                continue
            tool = str(row["tool"] or "")
            target = str(row["target"] or "")
            path_value = str(row["path"] or "")
            namespace, action = namespace_and_action("thrift_" + tool)
            data = {
                "tool": "thrift_" + tool,
                "target": target,
                "path": path_value,
                "source": "thrift_sync",
                "session_id": str(row["session_id"] or ""),
                "est_tokens": int(row["est_tokens"] or 0),
                "tokens": int(row["est_tokens"] or 0),
            }
            _insert_event(
                conn,
                run_id,
                "tool_call",
                "thrift",
                action,
                "thrift_" + tool,
                target,
                path_value,
                "",
                "",
                "",
                str(row["error"] or ""),
                bool(int(row["success"] or 0)),
                "",
                "",
                int(row["est_tokens"] or 0),
                int(row["result_size"] or 0),
                content_hash,
                "",
                None,
                "",
                str(row["error"] or ""),
                True,
                data,
            )
            deltas = {
                "tool_call_count": 1,
                "thrift_call_count": 1,
                "est_tokens_total": int(row["est_tokens"] or 0),
            }
            if looks_like_file_read(action) and path_value:
                deltas["files_read_count"] = 1
            if looks_like_edit(action):
                deltas["edit_count"] = 1
            if looks_like_execute(action, "thrift"):
                deltas["execute_count"] = 1
            if not bool(int(row["success"] or 0)):
                deltas["error_count"] = 1
            _bump_run_counters(conn, run_id, deltas)
            if content_hash:
                existing.add(content_hash)
            imported += 1
    payload = {
        "run_id": run_id,
        "imported": imported,
        "skipped_duplicates": skipped,
        "thrift_db": str(sync_payload["path"]),
        "window": {"from": str(run["started_at"]), "to": finished_at},
    }
    if warnings:
        payload["warnings"] = warnings
    return payload


def stats_data(root: Path, since_days: int = 30) -> Dict[str, Any]:
    days = max(1, min(int(since_days), 3650))
    threshold = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with connect_database(root) as conn:
        rows = conn.execute(
            """
            SELECT
              profile,
              COUNT(*) AS run_count,
              SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
              SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_count,
              SUM(CASE WHEN status='stopped' THEN 1 ELSE 0 END) AS stopped_count,
              SUM(CASE WHEN status='abandoned' THEN 1 ELSE 0 END) AS abandoned_count,
              AVG(COALESCE(duration_ms, 0)) AS avg_duration_ms,
              AVG(COALESCE(est_tokens_total, 0)) AS avg_est_tokens_total,
              AVG(COALESCE(files_changed_count, 0)) AS avg_files_changed_count,
              AVG(COALESCE(tool_call_count, 0)) AS avg_tool_call_count,
              AVG(CASE WHEN decision='stop' THEN 1.0 ELSE 0.0 END) AS stop_rate,
              AVG(CASE WHEN decision='warn' THEN 1.0 ELSE 0.0 END) AS warn_rate
            FROM runs
            WHERE started_at >= ?
            GROUP BY profile
            ORDER BY run_count DESC, profile ASC
            """,
            (threshold,),
        ).fetchall()
        total = conn.execute(
            """
            SELECT
              COUNT(*) AS run_count,
              SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
              SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_count,
              SUM(CASE WHEN status='stopped' THEN 1 ELSE 0 END) AS stopped_count,
              SUM(CASE WHEN status='abandoned' THEN 1 ELSE 0 END) AS abandoned_count,
              AVG(COALESCE(duration_ms, 0)) AS avg_duration_ms,
              AVG(COALESCE(est_tokens_total, 0)) AS avg_est_tokens_total,
              AVG(COALESCE(files_changed_count, 0)) AS avg_files_changed_count,
              AVG(COALESCE(tool_call_count, 0)) AS avg_tool_call_count,
              AVG(CASE WHEN decision='stop' THEN 1.0 ELSE 0.0 END) AS stop_rate,
              AVG(CASE WHEN decision='warn' THEN 1.0 ELSE 0.0 END) AS warn_rate
            FROM runs
            WHERE started_at >= ?
            """,
            (threshold,),
        ).fetchone()
    profiles = [row_to_dict(row) for row in rows]
    totals = row_to_dict(total) if total is not None else {}
    return {"since_days": days, "profiles": profiles, "totals": totals}


def _stale_candidates(conn: sqlite3.Connection, stale_after_minutes: int) -> List[Dict[str, Any]]:
    threshold = (datetime.now(timezone.utc) - timedelta(minutes=max(1, stale_after_minutes))).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT * FROM runs WHERE status='active' AND updated_at <= ? ORDER BY updated_at ASC",
        (threshold,),
    ).fetchall()
    return [_run_row_to_dict(row) for row in rows]


def _prune_candidates(conn: sqlite3.Connection, older_than_days: int) -> List[str]:
    threshold = (datetime.now(timezone.utc) - timedelta(days=max(1, older_than_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT event_id FROM run_events WHERE ts <= ? ORDER BY ts ASC",
        (threshold,),
    ).fetchall()
    return [str(row["event_id"]) for row in rows]


def _old_run_ids(conn: sqlite3.Connection, older_than_days: int) -> List[str]:
    threshold = (datetime.now(timezone.utc) - timedelta(days=max(1, older_than_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        """
        SELECT run_id
        FROM runs
        WHERE status != 'active' AND COALESCE(finished_at, updated_at) <= ?
        ORDER BY COALESCE(finished_at, updated_at) ASC
        """,
        (threshold,),
    ).fetchall()
    return [str(row["run_id"]) for row in rows]


def _delete_run_id_chunk(conn: sqlite3.Connection, run_ids: Sequence[str]) -> None:
    placeholders = ",".join("?" for _ in run_ids)
    if has_fts_table(conn, "run_event_fts"):
        conn.execute(
            "DELETE FROM run_event_fts WHERE event_id IN (SELECT event_id FROM run_events WHERE run_id IN ({0}))".format(placeholders),
            tuple(run_ids),
        )
    conn.execute(
        "DELETE FROM run_events WHERE run_id IN ({0})".format(placeholders),
        tuple(run_ids),
    )
    conn.execute(
        "DELETE FROM run_tests WHERE run_id IN ({0})".format(placeholders),
        tuple(run_ids),
    )
    conn.execute(
        "DELETE FROM run_patches WHERE run_id IN ({0})".format(placeholders),
        tuple(run_ids),
    )
    conn.execute(
        "DELETE FROM diagnostic_state WHERE run_id IN ({0})".format(placeholders),
        tuple(run_ids),
    )
    if has_fts_table(conn, "run_fts"):
        conn.execute(
            "DELETE FROM run_fts WHERE run_id IN ({0})".format(placeholders),
            tuple(run_ids),
        )
    conn.execute(
        "DELETE FROM runs WHERE run_id IN ({0})".format(placeholders),
        tuple(run_ids),
    )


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
    prune_runs_older_than_days: int = 90,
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
        "prune_old_runs_dry_run",
        "prune_old_runs_apply",
        "export_jsonl",
    }
    if op not in allowed:
        raise GovernorServiceError("invalid_arguments", "Unknown maintenance action: {0}".format(op), details={"allowed": sorted(allowed)})
    with connect_database(root) as conn:
        if op == "doctor":
            payload = doctor_data(root, package_version=_PACKAGE_VERSION)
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
                "sample_event_ids": candidates[:50],
            }
        if op == "prune_old_events_apply":
            if not confirm:
                raise GovernorServiceError("confirmation_required", "prune_old_events_apply requires confirm=true.")
            threshold = (datetime.now(timezone.utc) - timedelta(days=max(1, prune_older_than_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
            if has_fts_table(conn, "run_event_fts"):
                conn.execute(
                    "DELETE FROM run_event_fts WHERE event_id IN (SELECT event_id FROM run_events WHERE ts <= ?)",
                    (threshold,),
                )
            cur = conn.execute("DELETE FROM run_events WHERE ts <= ?", (threshold,))
            return {"action": op, "apply": True, "older_than_days": prune_older_than_days, "deleted_count": int(cur.rowcount or 0)}
        if op == "prune_old_runs_dry_run":
            run_ids = _old_run_ids(conn, prune_runs_older_than_days)
            return {
                "action": op,
                "apply": False,
                "older_than_days": prune_runs_older_than_days,
                "count": len(run_ids),
                "sample_run_ids": run_ids[:50],
            }
        if op == "prune_old_runs_apply":
            if not confirm:
                raise GovernorServiceError("confirmation_required", "prune_old_runs_apply requires confirm=true.")
            run_ids = _old_run_ids(conn, prune_runs_older_than_days)
            deleted = 0
            for index in range(0, len(run_ids), 500):
                chunk = run_ids[index : index + 500]
                _delete_run_id_chunk(conn, chunk)
                deleted += len(chunk)
            return {"action": op, "apply": True, "older_than_days": prune_runs_older_than_days, "deleted_count": deleted}
        if op == "export_jsonl":
            target = _resolve_export_path(root, export_path)
            return {"action": op, **_export_jsonl(conn, target)}
    raise GovernorServiceError("internal_error", "Unhandled maintenance action.")
