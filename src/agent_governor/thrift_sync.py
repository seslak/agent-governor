"""Read-only sync helpers for importing thrift telemetry into governor runs."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional


def _resolve_inside_root(root: Path, candidate: Path) -> Path:
    resolved = candidate.resolve()
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise ValueError("outside_root")
    return resolved


def resolve_thrift_sqlite(root: Path, thrift_sqlite: Optional[str] = None) -> Path:
    if thrift_sqlite:
        candidate = Path(thrift_sqlite)
        if not candidate.is_absolute():
            candidate = root / candidate
        return _resolve_inside_root(root, candidate)
    raw_env = os.environ.get("THRIFT_SQLITE_FILE", "").strip()
    if raw_env:
        return Path(raw_env).expanduser().resolve()
    return _resolve_inside_root(root, root / "state" / "thrift" / "thrift.sqlite")


def load_thrift_events(
    root: Path,
    started_at: str,
    finished_at: str,
    thrift_sqlite: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    path = resolve_thrift_sqlite(root, thrift_sqlite=thrift_sqlite)
    if not path.exists():
        raise FileNotFoundError(str(path))
    uri = "file:{0}?mode=ro".format(path.as_posix().replace(":", "%3A"))
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM economy_events WHERE ts >= ? AND ts <= ?"
        params: List[Any] = [started_at, finished_at]
        if session_id:
            sql += " AND session_id = ?"
            params.append(session_id)
        sql += " ORDER BY ts ASC, id ASC"
        rows = conn.execute(sql, tuple(params)).fetchall()
    finally:
        conn.close()
    return {"path": path, "rows": rows}
