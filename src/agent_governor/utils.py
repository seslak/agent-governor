"""Utility helpers for Agent Governor."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, TypeVar
from uuid import uuid4

T = TypeVar("T")


def utc_now_iso() -> str:
    """Return current UTC time in ISO-8601 format with Z suffix."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def make_run_id() -> str:
    """Generate a unique run identifier."""
    return str(uuid4())


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically by replacing a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp-" + uuid4().hex)
    with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(str(tmp_path), str(path))


def clamp(value: T, minimum: T, maximum: T) -> T:
    """Clamp value into [minimum, maximum]."""
    if value < minimum:
        return minimum
    if value > maximum:
        return maximum
    return value


def load_json(path: Path) -> Dict[str, Any]:
    """Load a JSON object from path."""
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("JSON root must be an object")
    return data


def save_json(path: Path, data: Dict[str, Any]) -> None:
    """Save JSON object as readable, indented text using atomic write."""
    text = json.dumps(data, indent=2, sort_keys=False)
    atomic_write_text(path, text + "\n")
