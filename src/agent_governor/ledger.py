"""Run ledger models and SQLite persistence helpers."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .utils import make_run_id, utc_now_iso


_ALLOWED_STATUSES = {"active", "success", "failed", "stopped", "abandoned"}
_DEFAULT_STATE_RELATIVE = Path("state") / "governor"
_DEFAULT_DB_NAME = "governor.sqlite"
_LEGACY_STATE_DIR = ".agent-governor"


class _ManagedConnection(sqlite3.Connection):
    """Connection that also closes itself when leaving a with-block."""

    def __exit__(self, exc_type, exc_val, exc_tb):  # type: ignore[override]
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


@dataclass
class RunEvent:
    ts: str
    kind: str
    data: Dict[str, Any]


@dataclass
class RunLedger:
    run_id: str
    task: str
    profile: str
    started_at: str
    finished_at: Optional[str]
    status: str
    events: List[RunEvent] = field(default_factory=list)
    diagnostic_state: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    decision: str = "continue"
    risk_level: str = "low"


def new_run(task: str, profile: str) -> RunLedger:
    """Create a new active run ledger model."""
    return RunLedger(
        run_id=make_run_id(),
        task=task,
        profile=profile,
        started_at=utc_now_iso(),
        finished_at=None,
        status="active",
        events=[],
        diagnostic_state={},
        decision="continue",
        risk_level="low",
    )


def append_event(ledger: RunLedger, kind: str, data: Dict[str, Any]) -> RunLedger:
    """Append a timestamped event to an in-memory ledger."""
    ledger.events.append(RunEvent(ts=utc_now_iso(), kind=kind, data=dict(data)))
    return ledger


def finish_run(ledger: RunLedger, status: str) -> RunLedger:
    """Mark run finished with final status."""
    if status not in _ALLOWED_STATUSES:
        raise ValueError("Invalid run status: {0}".format(status))
    ledger.status = status
    ledger.finished_at = utc_now_iso()
    return ledger


def ledger_to_dict(ledger: RunLedger) -> Dict[str, Any]:
    """Serialize RunLedger to dict."""
    return {
        "run_id": ledger.run_id,
        "task": ledger.task,
        "profile": ledger.profile,
        "started_at": ledger.started_at,
        "finished_at": ledger.finished_at,
        "status": ledger.status,
        "decision": ledger.decision,
        "risk_level": ledger.risk_level,
        "events": [
            {"ts": event.ts, "kind": event.kind, "data": dict(event.data)}
            for event in ledger.events
        ],
        "diagnostic_state": {
            str(tool_name): dict(tool_state)
            for tool_name, tool_state in ledger.diagnostic_state.items()
            if isinstance(tool_state, dict)
        },
    }


def ledger_from_dict(data: Dict[str, Any]) -> RunLedger:
    """Deserialize RunLedger from dict."""
    events_data = data.get("events", [])
    events = [
        RunEvent(ts=str(item["ts"]), kind=str(item["kind"]), data=dict(item.get("data", {})))
        for item in events_data
        if isinstance(item, dict)
    ]
    raw_diag = data.get("diagnostic_state", {})
    diagnostic_state: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_diag, dict):
        for tool_name, tool_state in raw_diag.items():
            if isinstance(tool_state, dict):
                diagnostic_state[str(tool_name)] = dict(tool_state)

    return RunLedger(
        run_id=str(data["run_id"]),
        task=str(data["task"]),
        profile=str(data["profile"]),
        started_at=str(data["started_at"]),
        finished_at=data.get("finished_at"),
        status=str(data["status"]),
        events=events,
        diagnostic_state=diagnostic_state,
        decision=str(data.get("decision", "continue")),
        risk_level=str(data.get("risk_level", "low")),
    )


def save_ledger_json(path: Path, ledger: RunLedger) -> None:
    """Save a run ledger as readable JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(ledger_to_dict(ledger), indent=2, sort_keys=False)
    path.write_text(text + "\n", encoding="utf-8")


def load_ledger_json(path: Path) -> RunLedger:
    """Load a run ledger from JSON."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Ledger JSON root must be an object")
    return ledger_from_dict(payload)


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    """Append a compact JSON record to a JSONL file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, separators=(",", ":"), sort_keys=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def default_state_dir(root: Path) -> Path:
    """Resolve state directory; AGENT_GOVERNOR_STATE_DIR overrides default."""
    raw = os.environ.get("AGENT_GOVERNOR_STATE_DIR", "").strip()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (root / candidate).resolve()
        return candidate
    return (root / _DEFAULT_STATE_RELATIVE).resolve()


def legacy_state_dir(root: Path) -> Path:
    """Legacy state location kept for compatibility checks only."""
    return (root / _LEGACY_STATE_DIR).resolve()


def database_path(root: Path) -> Path:
    """Return SQLite database path for governor state."""
    return default_state_dir(root) / _DEFAULT_DB_NAME


def run_archive_path(root: Path) -> Path:
    """Return JSONL export path under the current state directory."""
    return default_state_dir(root) / "runs.jsonl"


def to_json_text(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def from_json_text(text: Optional[str], fallback: Any) -> Any:
    if text is None:
        return fallback
    raw = str(text).strip()
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def bool_to_int(value: bool) -> int:
    return 1 if bool(value) else 0


def int_to_bool(value: Any) -> bool:
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return False


def connect_database(root: Path) -> sqlite3.Connection:
    """Open the SQLite database and ensure schema exists."""
    path = database_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), factory=_ManagedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    ensure_schema(conn)
    return conn


def _maybe_enable_fts(conn: sqlite3.Connection) -> None:
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS run_fts USING fts5(run_id UNINDEXED, task, final_summary)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS run_event_fts USING fts5(event_id UNINDEXED, run_id UNINDEXED, salience_text, query_text, result_summary, target, path)"
        )
    except sqlite3.OperationalError:
        # FTS5 may be unavailable on some embedded Python builds.
        return


def _repair_run_event_sequences(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT run_id, event_id FROM run_events ORDER BY run_id ASC, ts ASC, rowid ASC"
    ).fetchall()
    current_run = ""
    seq = 0
    for row in rows:
        run_id = str(row["run_id"])
        if run_id != current_run:
            current_run = run_id
            seq = 1
        else:
            seq += 1
        conn.execute(
            "UPDATE run_events SET seq = ? WHERE event_id = ?",
            (seq, str(row["event_id"])),
        )


def _ensure_unique_run_event_seq_index(conn: sqlite3.Connection) -> None:
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_run_events_run_seq ON run_events(run_id, seq)"
        )
    except (sqlite3.IntegrityError, sqlite3.OperationalError):
        _repair_run_event_sequences(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_run_events_run_seq ON run_events(run_id, seq)"
        )


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create SQLite schema required by the governor ledger."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS runs(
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

        CREATE TABLE IF NOT EXISTS run_events(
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
          data_json TEXT,
          FOREIGN KEY(run_id) REFERENCES runs(run_id)
        );

        CREATE TABLE IF NOT EXISTS run_tests(
          test_id TEXT PRIMARY KEY,
          run_id TEXT NOT NULL,
          ts TEXT,
          command TEXT,
          success INTEGER,
          exit_code INTEGER,
          summary TEXT,
          duration_ms INTEGER,
          data_json TEXT,
          FOREIGN KEY(run_id) REFERENCES runs(run_id)
        );

        CREATE TABLE IF NOT EXISTS run_patches(
          patch_id TEXT PRIMARY KEY,
          run_id TEXT NOT NULL,
          ts TEXT,
          files_changed INTEGER,
          lines_added INTEGER,
          lines_deleted INTEGER,
          risk_level TEXT,
          summary TEXT,
          diff_hash TEXT,
          data_json TEXT,
          FOREIGN KEY(run_id) REFERENCES runs(run_id)
        );

        CREATE TABLE IF NOT EXISTS diagnostic_state(
          run_id TEXT NOT NULL,
          tool_name TEXT NOT NULL,
          state_hash TEXT,
          consecutive_no_change INTEGER,
          state_payload_json TEXT,
          updated_at TEXT,
          PRIMARY KEY(run_id, tool_name),
          FOREIGN KEY(run_id) REFERENCES runs(run_id)
        );

        CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at);
        CREATE INDEX IF NOT EXISTS idx_runs_profile ON runs(profile);
        CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
        CREATE INDEX IF NOT EXISTS idx_run_events_run_id ON run_events(run_id);
        CREATE INDEX IF NOT EXISTS idx_run_events_ts ON run_events(ts);
        CREATE INDEX IF NOT EXISTS idx_run_events_tool ON run_events(tool_name);
        CREATE INDEX IF NOT EXISTS idx_run_events_namespace_action ON run_events(namespace, action);
        CREATE INDEX IF NOT EXISTS idx_run_events_path ON run_events(path);
        CREATE INDEX IF NOT EXISTS idx_run_events_success ON run_events(success);
        CREATE INDEX IF NOT EXISTS idx_run_events_include_salience ON run_events(include_in_salience);
        CREATE INDEX IF NOT EXISTS idx_diagnostic_state_run_id ON diagnostic_state(run_id);
        """
    )
    _ensure_unique_run_event_seq_index(conn)
    _maybe_enable_fts(conn)


def has_fts_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def upsert_run_fts(conn: sqlite3.Connection, run_id: str, task: str, final_summary: str) -> None:
    if not has_fts_table(conn, "run_fts"):
        return
    conn.execute("DELETE FROM run_fts WHERE run_id = ?", (run_id,))
    conn.execute(
        "INSERT INTO run_fts(run_id, task, final_summary) VALUES(?,?,?)",
        (run_id, task or "", final_summary or ""),
    )


def upsert_event_fts(
    conn: sqlite3.Connection,
    event_id: str,
    run_id: str,
    salience_text: str,
    query_text: str,
    result_summary: str,
    target: str,
    path: str,
) -> None:
    if not has_fts_table(conn, "run_event_fts"):
        return
    conn.execute("DELETE FROM run_event_fts WHERE event_id = ?", (event_id,))
    conn.execute(
        "INSERT INTO run_event_fts(event_id, run_id, salience_text, query_text, result_summary, target, path) VALUES(?,?,?,?,?,?,?)",
        (
            event_id,
            run_id,
            salience_text or "",
            query_text or "",
            result_summary or "",
            target or "",
            path or "",
        ),
    )


def delete_event_fts(conn: sqlite3.Connection, event_id: str) -> None:
    if not has_fts_table(conn, "run_event_fts"):
        return
    conn.execute("DELETE FROM run_event_fts WHERE event_id = ?", (event_id,))


def rebuild_fts(conn: sqlite3.Connection) -> Dict[str, int]:
    """Rebuild FTS indexes from source tables."""
    runs_indexed = 0
    events_indexed = 0

    if has_fts_table(conn, "run_fts"):
        conn.execute("DELETE FROM run_fts")
        for row in conn.execute("SELECT run_id, task, final_summary FROM runs"):
            conn.execute(
                "INSERT INTO run_fts(run_id, task, final_summary) VALUES(?,?,?)",
                (str(row["run_id"]), str(row["task"] or ""), str(row["final_summary"] or "")),
            )
            runs_indexed += 1

    if has_fts_table(conn, "run_event_fts"):
        conn.execute("DELETE FROM run_event_fts")
        for row in conn.execute(
            "SELECT event_id, run_id, salience_text, query_text, result_summary, target, path FROM run_events"
        ):
            conn.execute(
                "INSERT INTO run_event_fts(event_id, run_id, salience_text, query_text, result_summary, target, path) VALUES(?,?,?,?,?,?,?)",
                (
                    str(row["event_id"]),
                    str(row["run_id"]),
                    str(row["salience_text"] or ""),
                    str(row["query_text"] or ""),
                    str(row["result_summary"] or ""),
                    str(row["target"] or ""),
                    str(row["path"] or ""),
                ),
            )
            events_indexed += 1

    return {"runs_indexed": runs_indexed, "events_indexed": events_indexed}


def row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert sqlite row into plain dict."""
    return {key: row[key] for key in row.keys()}
