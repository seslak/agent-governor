"""Shared tool taxonomy helpers used by policy and service layers."""

from __future__ import annotations

import re
from typing import Set, Tuple

NAMESPACE_PREFIXES = ("nexus_", "thrift_", "mnemo_", "router_", "governor_")
READ_TOKENS = {"file_window", "read", "grep", "search", "find", "list"}
EDIT_TOKENS = {"edit", "patch", "write", "apply"}
EXECUTE_TOKENS = {"exec", "shell", "command", "run", "test"}


def namespace_and_action(tool_name: str) -> Tuple[str, str]:
    raw = str(tool_name or "").strip()
    if "." in raw:
        namespace, action = raw.split(".", 1)
        return namespace.strip().lower(), action.strip().lower()
    lowered = raw.lower()
    for prefix in NAMESPACE_PREFIXES:
        if lowered.startswith(prefix):
            return prefix[:-1], lowered[len(prefix) :]
    return "", lowered


def _action_words(action: str) -> Set[str]:
    lowered = str(action or "").strip().lower()
    pieces = set(re.split(r"[^a-z0-9]+", lowered))
    pieces.discard("")
    if lowered:
        pieces.add(lowered)
    return pieces


def looks_like_file_read(action: str) -> bool:
    words = _action_words(action)
    lowered = str(action or "").lower()
    return bool(words & READ_TOKENS) or "file_window" in lowered


def looks_like_edit(action: str) -> bool:
    return bool(_action_words(action) & EDIT_TOKENS)


def looks_like_execute(action: str, namespace: str = "") -> bool:
    if str(namespace or "").strip().lower() == "governor":
        return False
    return bool(_action_words(action) & EXECUTE_TOKENS)


def looks_like_path(target: str) -> bool:
    raw = str(target or "").strip()
    return (
        "/" in raw
        or "\\" in raw
        or bool(re.search(r"\.[A-Za-z][A-Za-z0-9]{0,7}$", raw))
    )
