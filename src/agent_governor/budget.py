"""Budget profiles for agent governance."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class BudgetProfile:
    name: str
    max_tool_calls: int
    max_thrift_calls: int
    max_mnemo_calls: int
    max_file_window_calls: int
    max_grep_calls: int
    max_rank_calls: int
    max_files_read: int
    max_files_changed: int
    max_lines_added: int
    max_lines_deleted: int
    max_tests: int
    max_failed_tests: int
    max_est_tokens: int
    allow_edit: bool
    allow_execute: bool
    require_patch_check: bool
    require_tests: bool
    require_memory_write: bool
    warn_threshold_pct: int
    ask_user_threshold_pct: int
    max_run_minutes: int


_PROFILE_ORDER = [
    "research_only",
    "analysis",
    "documentation_read",
    "documentation_write",
    "data_intake",
    "tiny_fix",
    "small_patch",
    "medium_refactor",
    "feature_work",
    "architecture_review",
    "debug_failure",
    "test_work",
    "exploratory_work",
    "general_work",
    "maintenance_work",
    "supervised_work",
]

_PROFILE_DEFINITIONS: Dict[str, Dict[str, object]] = {
    "research_only": {
        "max_tool_calls": 20,
        "max_thrift_calls": 16,
        "max_mnemo_calls": 12,
        "max_file_window_calls": 10,
        "max_grep_calls": 8,
        "max_rank_calls": 4,
        "max_files_read": 20,
        "max_files_changed": 0,
        "max_lines_added": 0,
        "max_lines_deleted": 0,
        "max_tests": 0,
        "max_failed_tests": 0,
        "max_est_tokens": 50000,
        "allow_edit": False,
        "allow_execute": False,
        "require_patch_check": False,
        "require_tests": False,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 30,
    },
    "analysis": {
        "max_tool_calls": 24,
        "max_thrift_calls": 18,
        "max_mnemo_calls": 12,
        "max_file_window_calls": 12,
        "max_grep_calls": 10,
        "max_rank_calls": 6,
        "max_files_read": 28,
        "max_files_changed": 0,
        "max_lines_added": 0,
        "max_lines_deleted": 0,
        "max_tests": 1,
        "max_failed_tests": 1,
        "max_est_tokens": 70000,
        "allow_edit": False,
        "allow_execute": True,
        "require_patch_check": False,
        "require_tests": False,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 45,
    },
    "documentation_read": {
        "max_tool_calls": 18,
        "max_thrift_calls": 14,
        "max_mnemo_calls": 8,
        "max_file_window_calls": 9,
        "max_grep_calls": 7,
        "max_rank_calls": 4,
        "max_files_read": 22,
        "max_files_changed": 0,
        "max_lines_added": 0,
        "max_lines_deleted": 0,
        "max_tests": 0,
        "max_failed_tests": 0,
        "max_est_tokens": 45000,
        "allow_edit": False,
        "allow_execute": False,
        "require_patch_check": False,
        "require_tests": False,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 30,
    },
    "documentation_write": {
        "max_tool_calls": 24,
        "max_thrift_calls": 16,
        "max_mnemo_calls": 10,
        "max_file_window_calls": 10,
        "max_grep_calls": 8,
        "max_rank_calls": 4,
        "max_files_read": 24,
        "max_files_changed": 6,
        "max_lines_added": 280,
        "max_lines_deleted": 120,
        "max_tests": 2,
        "max_failed_tests": 1,
        "max_est_tokens": 65000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": False,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 45,
    },
    "data_intake": {
        "max_tool_calls": 26,
        "max_thrift_calls": 20,
        "max_mnemo_calls": 16,
        "max_file_window_calls": 8,
        "max_grep_calls": 8,
        "max_rank_calls": 8,
        "max_files_read": 40,
        "max_files_changed": 2,
        "max_lines_added": 60,
        "max_lines_deleted": 40,
        "max_tests": 2,
        "max_failed_tests": 1,
        "max_est_tokens": 80000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": False,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 60,
    },
    "tiny_fix": {
        "max_tool_calls": 10,
        "max_thrift_calls": 8,
        "max_mnemo_calls": 4,
        "max_file_window_calls": 4,
        "max_grep_calls": 3,
        "max_rank_calls": 2,
        "max_files_read": 6,
        "max_files_changed": 2,
        "max_lines_added": 40,
        "max_lines_deleted": 25,
        "max_tests": 2,
        "max_failed_tests": 1,
        "max_est_tokens": 25000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 20,
    },
    "small_patch": {
        "max_tool_calls": 20,
        "max_thrift_calls": 14,
        "max_mnemo_calls": 8,
        "max_file_window_calls": 7,
        "max_grep_calls": 6,
        "max_rank_calls": 3,
        "max_files_read": 14,
        "max_files_changed": 4,
        "max_lines_added": 140,
        "max_lines_deleted": 90,
        "max_tests": 4,
        "max_failed_tests": 2,
        "max_est_tokens": 50000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 45,
    },
    "medium_refactor": {
        "max_tool_calls": 34,
        "max_thrift_calls": 24,
        "max_mnemo_calls": 12,
        "max_file_window_calls": 12,
        "max_grep_calls": 10,
        "max_rank_calls": 6,
        "max_files_read": 26,
        "max_files_changed": 10,
        "max_lines_added": 450,
        "max_lines_deleted": 300,
        "max_tests": 7,
        "max_failed_tests": 3,
        "max_est_tokens": 110000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 90,
    },
    "feature_work": {
        "max_tool_calls": 44,
        "max_thrift_calls": 30,
        "max_mnemo_calls": 14,
        "max_file_window_calls": 14,
        "max_grep_calls": 12,
        "max_rank_calls": 8,
        "max_files_read": 32,
        "max_files_changed": 14,
        "max_lines_added": 700,
        "max_lines_deleted": 420,
        "max_tests": 10,
        "max_failed_tests": 4,
        "max_est_tokens": 150000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 150,
    },
    "architecture_review": {
        "max_tool_calls": 28,
        "max_thrift_calls": 22,
        "max_mnemo_calls": 14,
        "max_file_window_calls": 12,
        "max_grep_calls": 12,
        "max_rank_calls": 8,
        "max_files_read": 40,
        "max_files_changed": 0,
        "max_lines_added": 0,
        "max_lines_deleted": 0,
        "max_tests": 1,
        "max_failed_tests": 1,
        "max_est_tokens": 90000,
        "allow_edit": False,
        "allow_execute": True,
        "require_patch_check": False,
        "require_tests": False,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 60,
    },
    "debug_failure": {
        "max_tool_calls": 32,
        "max_thrift_calls": 24,
        "max_mnemo_calls": 10,
        "max_file_window_calls": 12,
        "max_grep_calls": 10,
        "max_rank_calls": 4,
        "max_files_read": 20,
        "max_files_changed": 8,
        "max_lines_added": 220,
        "max_lines_deleted": 220,
        "max_tests": 12,
        "max_failed_tests": 8,
        "max_est_tokens": 120000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 90,
    },
    "test_work": {
        "max_tool_calls": 28,
        "max_thrift_calls": 18,
        "max_mnemo_calls": 8,
        "max_file_window_calls": 8,
        "max_grep_calls": 8,
        "max_rank_calls": 3,
        "max_files_read": 18,
        "max_files_changed": 8,
        "max_lines_added": 260,
        "max_lines_deleted": 220,
        "max_tests": 16,
        "max_failed_tests": 12,
        "max_est_tokens": 100000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 60,
    },
    "exploratory_work": {
        "max_tool_calls": 36,
        "max_thrift_calls": 24,
        "max_mnemo_calls": 16,
        "max_file_window_calls": 12,
        "max_grep_calls": 10,
        "max_rank_calls": 8,
        "max_files_read": 34,
        "max_files_changed": 6,
        "max_lines_added": 200,
        "max_lines_deleted": 150,
        "max_tests": 6,
        "max_failed_tests": 4,
        "max_est_tokens": 130000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": False,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 120,
    },
    "general_work": {
        "max_tool_calls": 30,
        "max_thrift_calls": 22,
        "max_mnemo_calls": 10,
        "max_file_window_calls": 10,
        "max_grep_calls": 8,
        "max_rank_calls": 4,
        "max_files_read": 22,
        "max_files_changed": 6,
        "max_lines_added": 220,
        "max_lines_deleted": 180,
        "max_tests": 6,
        "max_failed_tests": 3,
        "max_est_tokens": 90000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": True,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 120,
    },
    "maintenance_work": {
        "max_tool_calls": 80,
        "max_thrift_calls": 45,
        "max_mnemo_calls": 20,
        "max_file_window_calls": 20,
        "max_grep_calls": 20,
        "max_rank_calls": 10,
        "max_files_read": 40,
        "max_files_changed": 5,
        "max_lines_added": 250,
        "max_lines_deleted": 250,
        "max_tests": 10,
        "max_failed_tests": 3,
        "max_est_tokens": 30000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": False,
        "require_memory_write": False,
        "warn_threshold_pct": 75,
        "ask_user_threshold_pct": 90,
        "max_run_minutes": 240,
    },
    "supervised_work": {
        "max_tool_calls": 26,
        "max_thrift_calls": 18,
        "max_mnemo_calls": 10,
        "max_file_window_calls": 9,
        "max_grep_calls": 8,
        "max_rank_calls": 4,
        "max_files_read": 18,
        "max_files_changed": 5,
        "max_lines_added": 160,
        "max_lines_deleted": 130,
        "max_tests": 5,
        "max_failed_tests": 2,
        "max_est_tokens": 75000,
        "allow_edit": True,
        "allow_execute": True,
        "require_patch_check": True,
        "require_tests": True,
        "require_memory_write": True,
        "warn_threshold_pct": 70,
        "ask_user_threshold_pct": 85,
        "max_run_minutes": 60,
    },
}


def _build_profile(name: str) -> BudgetProfile:
    payload = _PROFILE_DEFINITIONS[name]
    return BudgetProfile(name=name, **payload)


_PROFILES: Dict[str, BudgetProfile] = {name: _build_profile(name) for name in _PROFILE_ORDER}


def get_budget_profile(name: str, overrides: Optional[Dict[str, BudgetProfile]] = None) -> BudgetProfile:
    """Return a predefined budget profile by name."""
    if overrides and name in overrides:
        return overrides[name]
    try:
        return _PROFILES[name]
    except KeyError as exc:
        raise ValueError("Unknown budget profile: {0}".format(name)) from exc


def list_budget_profiles(overrides: Optional[Dict[str, BudgetProfile]] = None) -> List[str]:
    """List available budget profile names in deterministic order."""
    names = list(_PROFILE_ORDER)
    if overrides:
        for name in sorted(overrides.keys()):
            if name not in names:
                names.append(name)
    return names


def budget_profile_to_dict(profile: BudgetProfile) -> Dict[str, object]:
    """Serialize BudgetProfile to a dict."""
    return asdict(profile)


def budget_profile_from_dict(data: Dict[str, object]) -> BudgetProfile:
    """Deserialize BudgetProfile from dict."""
    return BudgetProfile(
        name=str(data["name"]),
        max_tool_calls=int(data["max_tool_calls"]),
        max_thrift_calls=int(data["max_thrift_calls"]),
        max_mnemo_calls=int(data["max_mnemo_calls"]),
        max_file_window_calls=int(data["max_file_window_calls"]),
        max_grep_calls=int(data["max_grep_calls"]),
        max_rank_calls=int(data["max_rank_calls"]),
        max_files_read=int(data["max_files_read"]),
        max_files_changed=int(data["max_files_changed"]),
        max_lines_added=int(data["max_lines_added"]),
        max_lines_deleted=int(data["max_lines_deleted"]),
        max_tests=int(data["max_tests"]),
        max_failed_tests=int(data["max_failed_tests"]),
        max_est_tokens=int(data["max_est_tokens"]),
        allow_edit=bool(data.get("allow_edit", True)),
        allow_execute=bool(data.get("allow_execute", True)),
        require_patch_check=bool(data.get("require_patch_check", True)),
        require_tests=bool(data.get("require_tests", True)),
        require_memory_write=bool(data.get("require_memory_write", False)),
        warn_threshold_pct=int(data.get("warn_threshold_pct", 75)),
        ask_user_threshold_pct=int(data.get("ask_user_threshold_pct", 90)),
        max_run_minutes=int(data.get("max_run_minutes", 0)),
    )


def load_profile_overrides(path: Path) -> Tuple[Dict[str, BudgetProfile], Dict[str, str]]:
    profiles: Dict[str, BudgetProfile] = {}
    errors: Dict[str, str] = {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("profiles config must be a JSON object")
    payload = raw.get("profiles", {})
    if not isinstance(payload, dict):
        raise ValueError("profiles must be an object")
    for name, value in payload.items():
        profile_name = str(name).strip()
        if not profile_name:
            continue
        if not isinstance(value, dict):
            errors[profile_name] = "profile definition must be an object"
            continue
        try:
            base_name = str(value.get("base", "general_work") or "general_work")
            base_profile = profiles.get(base_name) or _PROFILES[base_name]
            merged = budget_profile_to_dict(base_profile)
            merged.update(value)
            merged["name"] = profile_name
            profiles[profile_name] = budget_profile_from_dict(merged)
        except Exception as exc:
            errors[profile_name] = str(exc)
    return profiles, errors
