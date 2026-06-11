"""Patch guard diff analysis."""

from __future__ import annotations

import subprocess
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .budget import BudgetProfile


@dataclass
class PatchStats:
    files_changed: int
    lines_added: int
    lines_deleted: int
    total_lines_changed: int
    files: List[str]
    largest_file: Optional[str]
    largest_file_changed_lines: int


@dataclass
class PatchGuardResult:
    stats: PatchStats
    risk: str
    warnings: List[str]
    recommendation: str


def _file_from_diff_header(line: str) -> Optional[str]:
    if '"' in line:
        quoted = re.findall(r'"([^"]+)"', line)
        if len(quoted) >= 2:
            target = quoted[1]
            if target.startswith("b/"):
                target = target[2:]
            return target
    parts = line.strip().split()
    if len(parts) < 4:
        return None
    target = parts[3]
    if target.startswith("b/"):
        target = target[2:]
    return target


def analyze_unified_diff(diff_text: str) -> PatchStats:
    """Analyze unified diff text and return aggregate patch stats."""
    if not diff_text.strip():
        return PatchStats(
            files_changed=0,
            lines_added=0,
            lines_deleted=0,
            total_lines_changed=0,
            files=[],
            largest_file=None,
            largest_file_changed_lines=0,
        )

    files: List[str] = []
    changed_by_file: Dict[str, int] = {}
    current_file: Optional[str] = None
    lines_added = 0
    lines_deleted = 0

    for raw_line in diff_text.splitlines():
        line = raw_line.rstrip("\n")
        if line.startswith("diff --git "):
            parsed = _file_from_diff_header(line)
            current_file = parsed
            if parsed is not None and parsed not in changed_by_file:
                changed_by_file[parsed] = 0
                files.append(parsed)
            continue

        if line.startswith("+++ ") or line.startswith("--- "):
            continue

        if line.startswith("+"):
            lines_added += 1
            if current_file is not None:
                changed_by_file[current_file] = changed_by_file.get(current_file, 0) + 1
            continue

        if line.startswith("-"):
            lines_deleted += 1
            if current_file is not None:
                changed_by_file[current_file] = changed_by_file.get(current_file, 0) + 1
            continue

    total_lines_changed = lines_added + lines_deleted
    largest_file = None
    largest_changed = 0
    for file_name, count in changed_by_file.items():
        if count > largest_changed:
            largest_file = file_name
            largest_changed = count

    return PatchStats(
        files_changed=len(files),
        lines_added=lines_added,
        lines_deleted=lines_deleted,
        total_lines_changed=total_lines_changed,
        files=files,
        largest_file=largest_file,
        largest_file_changed_lines=largest_changed,
    )


def evaluate_patch(stats: PatchStats, profile: BudgetProfile) -> PatchGuardResult:
    """Evaluate patch stats against a budget profile."""
    warnings: List[str] = []
    risk = "low"

    total_allowed = profile.max_lines_added + profile.max_lines_deleted

    if not profile.allow_edit and stats.files_changed > 0:
        warnings.append("Profile disallows editing but patch has changed files.")
        risk = "high"

    if profile.max_files_changed == 0 and stats.files_changed > 0:
        warnings.append("Profile forbids file changes but patch has changed files.")
        risk = "high"

    if profile.max_lines_added == 0 and stats.lines_added > 0:
        warnings.append("Profile forbids line additions but patch has added lines.")
        risk = "high"

    if profile.max_lines_deleted == 0 and stats.lines_deleted > 0:
        warnings.append("Profile forbids line deletions but patch has deleted lines.")
        risk = "high"

    if profile.max_files_changed > 0 and stats.files_changed > profile.max_files_changed:
        warnings.append(
            "Changed files exceed profile budget ({0}>{1}).".format(
                stats.files_changed, profile.max_files_changed
            )
        )
        if risk != "high":
            risk = "medium"

    if profile.max_lines_added > 0 and stats.lines_added > profile.max_lines_added:
        warnings.append(
            "Added lines exceed profile budget ({0}>{1}).".format(
                stats.lines_added, profile.max_lines_added
            )
        )
        if risk != "high":
            risk = "medium"

    if profile.max_lines_deleted > 0 and stats.lines_deleted > profile.max_lines_deleted:
        warnings.append(
            "Deleted lines exceed profile budget ({0}>{1}).".format(
                stats.lines_deleted, profile.max_lines_deleted
            )
        )
        if risk != "high":
            risk = "medium"

    if total_allowed > 0 and stats.total_lines_changed >= total_allowed * 2:
        warnings.append("Total changed lines are more than 2x the profile limit.")
        risk = "high"

    if profile.max_files_changed > 0 and stats.files_changed >= profile.max_files_changed * 2:
        warnings.append("Changed files are more than 2x the profile limit.")
        risk = "high"

    if not warnings:
        recommendation = "Patch size is within budget."
    elif risk == "high":
        recommendation = "Stop and ask user confirmation before continuing edits."
    else:
        recommendation = "Review scope and continue only if the change size is justified."

    return PatchGuardResult(stats=stats, risk=risk, warnings=warnings, recommendation=recommendation)


def get_git_diff(root: Path) -> str:
    """Return unified diff from git repository root; empty string when unavailable."""
    commands = [
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.fsmonitor=false",
            "diff",
            "HEAD",
            "--no-ext-diff",
            "--no-textconv",
            "--unified=0",
        ],
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.fsmonitor=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--unified=0",
        ],
    ]
    completed = None
    for argv in commands:
        try:
            completed = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            return ""
        if completed.returncode == 0:
            return completed.stdout or ""
    return ""


def get_untracked_files(root: Path) -> List[str]:
    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "--others",
                "--exclude-standard",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return []
    if completed.returncode != 0:
        return []
    return [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
