"""Test run recording structures."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence


@dataclass
class TestRun:
    command: str
    exit_code: int
    passed: bool
    duration_seconds: Optional[float] = None
    summary: str = ""


@dataclass
class TestSummary:
    total_runs: int
    passed_runs: int
    failed_runs: int
    latest_passed: Optional[bool]
    commands: List[str]


def make_test_run(
    command: str,
    exit_code: int,
    duration_seconds: Optional[float] = None,
    summary: str = "",
) -> TestRun:
    """Create a TestRun from command and exit code."""
    passed = exit_code == 0
    return TestRun(
        command=command,
        exit_code=exit_code,
        passed=passed,
        duration_seconds=duration_seconds,
        summary=summary,
    )


def summarize_tests(test_runs: Sequence[TestRun]) -> TestSummary:
    """Summarize a list of TestRun records."""
    total = len(test_runs)
    passed = sum(1 for run in test_runs if run.passed)
    failed = total - passed
    latest = test_runs[-1].passed if total else None
    commands = [run.command for run in test_runs]
    return TestSummary(
        total_runs=total,
        passed_runs=passed,
        failed_runs=failed,
        latest_passed=latest,
        commands=commands,
    )


def test_run_to_dict(run: TestRun) -> Dict[str, object]:
    """Serialize TestRun to dict."""
    return {
        "command": run.command,
        "exit_code": run.exit_code,
        "passed": run.passed,
        "duration_seconds": run.duration_seconds,
        "summary": run.summary,
    }


def test_run_from_dict(data: Dict[str, object]) -> TestRun:
    """Deserialize TestRun from dict."""
    return TestRun(
        command=str(data["command"]),
        exit_code=int(data["exit_code"]),
        passed=bool(data.get("passed", int(data["exit_code"]) == 0)),
        duration_seconds=(
            float(data["duration_seconds"]) if data.get("duration_seconds") is not None else None
        ),
        summary=str(data.get("summary", "")),
    )


def test_summary_to_dict(summary: TestSummary) -> Dict[str, object]:
    """Serialize TestSummary to dict."""
    return {
        "total_runs": summary.total_runs,
        "passed_runs": summary.passed_runs,
        "failed_runs": summary.failed_runs,
        "latest_passed": summary.latest_passed,
        "commands": list(summary.commands),
    }
