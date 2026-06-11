"""Policy evaluation across budgets, patch guard, and test outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .budget import BudgetProfile
from .ledger import RunLedger
from .patch_guard import PatchGuardResult, PatchStats
from .taxonomy import looks_like_path
from .test_report import TestSummary
from .taxonomy import looks_like_edit, looks_like_execute, looks_like_file_read, namespace_and_action


@dataclass
class BudgetUsage:
    steps: int = 0
    tool_calls: int = 0
    thrift_calls: int = 0
    mnemo_calls: int = 0
    file_window_calls: int = 0
    grep_calls: int = 0
    rank_calls: int = 0
    files_read: int = 0
    files_changed: int = 0
    lines_added: int = 0
    lines_deleted: int = 0
    tests: int = 0
    failed_tests: int = 0
    est_tokens: int = 0
    memory_writes: int = 0
    patch_checks: int = 0
    edit_calls: int = 0
    execute_calls: int = 0
    run_minutes: int = 0


@dataclass
class PolicyDecision:
    action: str
    risk: str
    warnings: List[str] = field(default_factory=list)
    recommendation: str = ""


def _metric_level(value: int, limit: int, warn_pct: int, ask_pct: int) -> str:
    if limit <= 0:
        return "stop" if value > 0 else "continue"
    if value > limit:
        return "stop"
    if value >= max(1, int(limit * ask_pct / 100.0)):
        return "ask_confirmation"
    if value >= max(1, int(limit * warn_pct / 100.0)):
        return "warn"
    return "continue"


def _merge_action(existing: str, candidate: str) -> str:
    rank = {"continue": 0, "warn": 1, "ask_confirmation": 2, "stop": 3}
    if rank.get(candidate, 0) > rank.get(existing, 0):
        return candidate
    return existing


def _action_to_risk(action: str) -> str:
    if action == "continue":
        return "low"
    if action == "stop":
        return "high"
    return "medium"


def compute_budget_usage(
    ledger: RunLedger,
    patch_stats: Optional[PatchStats] = None,
    test_summary: Optional[TestSummary] = None,
    started_at: Optional[str] = None,
) -> BudgetUsage:
    """Compute run budget usage from ledger events and optional summaries."""
    usage = BudgetUsage(steps=len(ledger.events))

    read_paths = set()
    changed_paths = set()

    for event in ledger.events:
        kind = str(event.kind)
        data = event.data

        if kind == "tool_call":
            usage.tool_calls += 1
            tool_name = str(data.get("tool", ""))
            namespace, action = namespace_and_action(tool_name)

            if namespace == "thrift":
                usage.thrift_calls += 1
            if namespace == "mnemo":
                usage.mnemo_calls += 1

            if "file_window" in action:
                usage.file_window_calls += 1
            if "grep" in action:
                usage.grep_calls += 1
            if "rank" in action:
                usage.rank_calls += 1

            if looks_like_file_read(action):
                path = data.get("path")
                if path:
                    read_paths.add(str(path))
                else:
                    target = data.get("target")
                    if target and looks_like_path(str(target)):
                        read_paths.add(str(target))
            if looks_like_edit(action):
                usage.edit_calls += 1
            if looks_like_execute(action, namespace):
                usage.execute_calls += 1

            raw_tokens = data.get("est_tokens", data.get("tokens", 0))
            try:
                usage.est_tokens += int(raw_tokens or 0)
            except (TypeError, ValueError):
                pass

        if kind in ("file_read", "file_window"):
            path = data.get("path")
            if path:
                read_paths.add(str(path))

        if kind in ("file_change", "patch_apply", "edit"):
            path = data.get("path")
            if path:
                changed_paths.add(str(path))
            try:
                usage.lines_added += int(data.get("lines_added", 0))
                usage.lines_deleted += int(data.get("lines_deleted", 0))
            except (TypeError, ValueError):
                pass

        if kind == "test_run":
            usage.tests += 1
            exit_code = data.get("exit_code")
            if exit_code not in (0, "0"):
                usage.failed_tests += 1

        if kind in ("memory_record", "mnemo_record"):
            usage.memory_writes += 1

        if kind == "patch_check":
            usage.patch_checks += 1

    usage.files_read = len(read_paths)

    if patch_stats is not None:
        usage.files_changed = int(patch_stats.files_changed)
        usage.lines_added = int(patch_stats.lines_added)
        usage.lines_deleted = int(patch_stats.lines_deleted)
    else:
        usage.files_changed = len(changed_paths)

    if test_summary is not None:
        usage.tests = int(test_summary.total_runs)
        usage.failed_tests = int(test_summary.failed_runs)

    if started_at:
        try:
            raw = str(started_at).strip()
            if raw.endswith("Z"):
                started_dt = datetime.fromisoformat(raw[:-1] + "+00:00")
            else:
                started_dt = datetime.fromisoformat(raw)
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=timezone.utc)
            usage.run_minutes = max(0, int((datetime.now(timezone.utc) - started_dt).total_seconds() // 60))
        except ValueError:
            usage.run_minutes = 0

    return usage


def evaluate_budget(profile: BudgetProfile, usage: BudgetUsage) -> PolicyDecision:
    """Evaluate budget usage against profile limits."""
    warnings: List[str] = []
    action = "continue"

    checks: List[Tuple[str, int, int]] = [
        ("tool_calls", usage.tool_calls, profile.max_tool_calls),
        ("thrift_calls", usage.thrift_calls, profile.max_thrift_calls),
        ("mnemo_calls", usage.mnemo_calls, profile.max_mnemo_calls),
        ("file_window_calls", usage.file_window_calls, profile.max_file_window_calls),
        ("grep_calls", usage.grep_calls, profile.max_grep_calls),
        ("rank_calls", usage.rank_calls, profile.max_rank_calls),
        ("files_read", usage.files_read, profile.max_files_read),
        ("files_changed", usage.files_changed, profile.max_files_changed),
        ("lines_added", usage.lines_added, profile.max_lines_added),
        ("lines_deleted", usage.lines_deleted, profile.max_lines_deleted),
        ("tests", usage.tests, profile.max_tests),
        ("est_tokens", usage.est_tokens, profile.max_est_tokens),
    ]

    for metric, value, limit in checks:
        level = _metric_level(value, limit, profile.warn_threshold_pct, profile.ask_user_threshold_pct)
        action = _merge_action(action, level)

        if limit <= 0 and value > 0:
            warnings.append("{0} exceeded zero-allowance ({1}>0).".format(metric, value))
            continue
        if limit > 0 and value > limit:
            warnings.append("{0} exceeds budget ({1}>{2}).".format(metric, value, limit))
            continue
        if limit > 0 and level == "ask_confirmation":
            warnings.append("{0} is near budget ask-threshold ({1}/{2}).".format(metric, value, limit))
            continue
        if limit > 0 and level == "warn":
            warnings.append("{0} is near budget warn-threshold ({1}/{2}).".format(metric, value, limit))

    if usage.failed_tests > profile.max_failed_tests:
        warnings.append(
            "failed_tests exceeds budget ({0}>{1}).".format(
                usage.failed_tests,
                profile.max_failed_tests,
            )
        )
        action = _merge_action(action, "stop")

    if profile.require_tests and usage.tests == 0:
        warnings.append("Profile requires tests but no test runs were recorded.")
        action = _merge_action(action, "warn")

    if profile.require_patch_check and usage.patch_checks == 0:
        warnings.append("Profile requires patch_check but none was recorded.")
        action = _merge_action(action, "warn")

    if profile.require_memory_write and usage.memory_writes == 0:
        warnings.append("Profile requires memory write but none was recorded.")
        action = _merge_action(action, "warn")

    if profile.max_run_minutes > 0:
        time_level = _metric_level(
            usage.run_minutes,
            profile.max_run_minutes,
            profile.warn_threshold_pct,
            profile.ask_user_threshold_pct,
        )
        if time_level == "stop":
            time_level = "ask_confirmation"
        action = _merge_action(action, time_level)
        if time_level == "ask_confirmation":
            warnings.append("run_minutes exceeds budget ({0}>{1}).".format(usage.run_minutes, profile.max_run_minutes))
        elif time_level == "warn":
            warnings.append("run_minutes is near budget warn-threshold ({0}/{1}).".format(usage.run_minutes, profile.max_run_minutes))

    if not profile.allow_edit and (
        usage.files_changed > 0
        or usage.lines_added > 0
        or usage.lines_deleted > 0
        or usage.edit_calls > 0
    ):
        warnings.append("Profile does not allow edits but edit activity was detected.")
        action = _merge_action(action, "stop")

    if not profile.allow_execute and (usage.tests > 0 or usage.execute_calls > 0):
        warnings.append("Profile does not allow command execution but execute activity was detected.")
        action = _merge_action(action, "stop")

    risk = _action_to_risk(action)

    if action == "continue":
        recommendation = "Continue: run is within profile budget."
    elif action == "warn":
        recommendation = "Warn: continue cautiously and stay within profile boundaries."
    elif action == "ask_confirmation":
        recommendation = "Ask the user before continuing because the run is near budget limits."
    else:
        recommendation = "Stop: profile constraints were exceeded."

    return PolicyDecision(action=action, risk=risk, warnings=warnings, recommendation=recommendation)


def evaluate_run(
    profile: BudgetProfile,
    ledger: RunLedger,
    patch_result: Optional[PatchGuardResult] = None,
    test_summary: Optional[TestSummary] = None,
) -> PolicyDecision:
    """Evaluate run policy with budget usage and optional patch/test diagnostics."""
    patch_stats = patch_result.stats if patch_result is not None else None
    usage = compute_budget_usage(ledger, patch_stats=patch_stats, test_summary=test_summary)
    decision = evaluate_budget(profile, usage)

    warnings = list(decision.warnings)
    action = decision.action
    risk = decision.risk

    if patch_result is not None:
        warnings.extend(patch_result.warnings)
        if patch_result.risk == "high":
            risk = "high"
            if action != "stop":
                action = "ask_confirmation"
        elif patch_result.risk == "medium" and action == "continue":
            risk = "medium"
            action = "warn"

    if action == "continue":
        recommendation = "Continue: governance checks are satisfied."
    elif action == "warn":
        recommendation = "Warn: complete focused validation and keep changes bounded."
    elif action == "ask_confirmation":
        recommendation = "Ask confirmation: run risk is elevated for this profile."
    else:
        recommendation = "Stop: resolve warnings before continuing."

    return PolicyDecision(action=action, risk=risk, warnings=warnings, recommendation=recommendation)
