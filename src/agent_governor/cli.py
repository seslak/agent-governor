"""Command-line interface for Agent Governor."""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__ as PACKAGE_VERSION
from .service import (
    STATUS_CHOICES,
    GovernorServiceError,
    check_budget_data,
    doctor_data,
    finish_run_data,
    init_state,
    list_profiles_data,
    maintenance_data,
    patch_check_data,
    record_event_data,
    record_test_data,
    reset_run_data,
    stats_data,
    start_run_data,
    status_data,
    sync_thrift_data,
    version_data,
)


def _print_json(payload: Dict[str, Any], stream=None) -> None:
    if stream is None:
        stream = sys.stdout
    print(json.dumps(payload, indent=2, sort_keys=False), file=stream)


def _emit_ok(command: str, **payload: Any) -> int:
    envelope: Dict[str, Any] = {"ok": True, "command": command}
    envelope.update(payload)
    _print_json(envelope)
    return 0


def _emit_error(command: str, error: str, message: str, exit_code: int = 2) -> int:
    _print_json(
        {
            "ok": False,
            "command": command,
            "error": error,
            "message": message,
        },
        stream=sys.stderr,
    )
    return exit_code


def _emit_service_error(command: str, exc: GovernorServiceError) -> int:
    cli_code_map = {
        "no_current_run": "current_run_missing",
        "invalid_profile": "unknown_profile",
        "conflicting_finish_args": "invalid_finish_args",
    }
    code = cli_code_map.get(exc.code, exc.code)
    return _emit_error(command, code, exc.message)


def _parse_json_object(raw: str) -> Dict[str, Any]:
    """Parse a JSON object with small compatibility fallbacks."""

    def _collapse_backslash_quotes(text: str) -> str:
        prev = text
        while '\\"' in prev:
            prev = prev.replace('\\"', '"')
        return prev

    candidates = [raw]
    stripped = raw.strip()
    if stripped.startswith("'") and stripped.endswith("'") and len(stripped) >= 2:
        candidates.append(stripped[1:-1])
    candidates.append(_collapse_backslash_quotes(stripped))

    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
        raise ValueError("Decoded value is not a JSON object")

    try:
        value = ast.literal_eval(raw)
    except (ValueError, SyntaxError) as exc:
        raise ValueError("Invalid JSON object payload") from exc
    if not isinstance(value, dict):
        raise ValueError("Decoded value is not a JSON object")
    return value


def cmd_init(args: argparse.Namespace) -> int:
    del args
    payload = init_state(Path.cwd())
    return _emit_ok("init", **payload)


def cmd_profiles(args: argparse.Namespace) -> int:
    del args
    payload = list_profiles_data()
    return _emit_ok("profiles", profiles=payload["profiles"], details=payload["details"])


def cmd_doctor(args: argparse.Namespace) -> int:
    del args
    payload = doctor_data(Path.cwd(), PACKAGE_VERSION)
    return _emit_ok("doctor", **payload)


def cmd_version(args: argparse.Namespace) -> int:
    del args
    payload = version_data(PACKAGE_VERSION)
    return _emit_ok("version", **payload)


def cmd_start(args: argparse.Namespace) -> int:
    try:
        payload = start_run_data(
            Path.cwd(),
            task=args.task,
            profile_name=args.profile,
            force=False,
            enforce_no_active=False,
            allow_parallel=bool(args.allow_parallel),
        )
    except GovernorServiceError as exc:
        return _emit_service_error("start", exc)
    cli_payload = dict(payload)
    cli_payload.pop("budget", None)
    return _emit_ok("start", **cli_payload)


def cmd_event(args: argparse.Namespace) -> int:
    raw_data = args.data
    if isinstance(raw_data, list):
        raw_data = " ".join(raw_data)
    try:
        data = _parse_json_object(raw_data)
    except ValueError as exc:
        return _emit_error("event", "invalid_event_data", "Invalid JSON for --data: {0}".format(exc))
    try:
        payload = record_event_data(Path.cwd(), kind=args.kind, data=data, run_id=args.run_id)
    except GovernorServiceError as exc:
        return _emit_service_error("event", exc)
    return _emit_ok("event", **payload)


def cmd_record_test(args: argparse.Namespace) -> int:
    try:
        payload = record_test_data(
            Path.cwd(),
            command=args.command,
            exit_code=args.exit_code,
            duration_seconds=args.duration,
            summary=args.summary,
            run_id=args.run_id,
        )
    except GovernorServiceError as exc:
        return _emit_service_error("record-test", exc)
    return _emit_ok("record-test", **payload)


def cmd_patch_check(args: argparse.Namespace) -> int:
    del args
    try:
        payload = patch_check_data(Path.cwd(), include_diff=False, run_id=args.run_id)
    except GovernorServiceError as exc:
        return _emit_service_error("patch-check", exc)
    return _emit_ok("patch-check", **payload)


def cmd_check_budget(args: argparse.Namespace) -> int:
    try:
        payload = check_budget_data(Path.cwd(), run_id=args.run_id, record_check=not bool(args.read_only))
    except GovernorServiceError as exc:
        return _emit_service_error("check-budget", exc)
    return _emit_ok("check-budget", **payload)


def cmd_status(args: argparse.Namespace) -> int:
    try:
        payload = status_data(Path.cwd(), run_id=args.run_id, record_check=not bool(args.read_only))
    except GovernorServiceError as exc:
        return _emit_service_error("status", exc)
    return _emit_ok("status", **payload)


def cmd_finish(args: argparse.Namespace) -> int:
    try:
        payload = finish_run_data(Path.cwd(), status=args.status, result=args.result, run_id=args.run_id, write_report=bool(args.report))
    except GovernorServiceError as exc:
        return _emit_service_error("finish", exc)
    return _emit_ok("finish", **payload)


def cmd_reset(args: argparse.Namespace) -> int:
    try:
        payload = reset_run_data(Path.cwd(), yes=bool(args.yes))
    except GovernorServiceError as exc:
        return _emit_service_error("reset", exc)
    return _emit_ok("reset", **payload)


def cmd_sync_thrift(args: argparse.Namespace) -> int:
    try:
        payload = sync_thrift_data(Path.cwd(), run_id=args.run_id, thrift_sqlite=args.thrift_sqlite)
    except GovernorServiceError as exc:
        return _emit_service_error("sync-thrift", exc)
    return _emit_ok("sync-thrift", **payload)


def cmd_stats(args: argparse.Namespace) -> int:
    try:
        payload = stats_data(Path.cwd(), since_days=args.since_days)
    except GovernorServiceError as exc:
        return _emit_service_error("stats", exc)
    return _emit_ok("stats", **payload)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-governor")
    parser.add_argument("--version", action="store_true", dest="global_version")
    sub = parser.add_subparsers(dest="command")

    init_p = sub.add_parser("init", help="Create state directory")
    init_p.set_defaults(func=cmd_init)

    profiles_p = sub.add_parser("profiles", help="List budget profiles")
    profiles_p.set_defaults(func=cmd_profiles)

    doctor_p = sub.add_parser("doctor", help="Show package/runtime diagnostics")
    doctor_p.set_defaults(func=cmd_doctor)

    version_p = sub.add_parser("version", help="Show package version")
    version_p.set_defaults(func=cmd_version)

    start_p = sub.add_parser("start", help="Start a new run")
    start_p.add_argument("--task", required=True)
    start_p.add_argument("--profile", required=True)
    start_p.add_argument("--allow-parallel", action="store_true")
    start_p.set_defaults(func=cmd_start)

    event_p = sub.add_parser("event", help="Append event to current run")
    event_p.add_argument("--kind", required=True)
    event_p.add_argument("--data", required=True, nargs="+")
    event_p.add_argument("--run-id", default=None)
    event_p.set_defaults(func=cmd_event)

    test_p = sub.add_parser("record-test", help="Record test run event")
    test_p.add_argument("--command", required=True)
    test_p.add_argument("--exit-code", required=True, type=int)
    test_p.add_argument("--duration", type=float, default=None)
    test_p.add_argument("--summary", default="")
    test_p.add_argument("--run-id", default=None)
    test_p.set_defaults(func=cmd_record_test)

    patch_p = sub.add_parser("patch-check", help="Evaluate git diff against profile")
    patch_p.add_argument("--run-id", default=None)
    patch_p.set_defaults(func=cmd_patch_check)

    budget_p = sub.add_parser("check-budget", help="Compute budget usage and decision")
    budget_p.add_argument("--run-id", default=None)
    budget_p.add_argument("--read-only", action="store_true")
    budget_p.set_defaults(func=cmd_check_budget)

    status_p = sub.add_parser("status", help="Print run status and policy decision")
    status_p.add_argument("--run-id", default=None)
    status_p.add_argument("--read-only", action="store_true")
    status_p.set_defaults(func=cmd_status)

    finish_p = sub.add_parser("finish", help="Finish and archive current run")
    finish_p.add_argument("--status", choices=STATUS_CHOICES)
    finish_p.add_argument("--result", choices=STATUS_CHOICES)
    finish_p.add_argument("--run-id", default=None)
    finish_p.add_argument("--report", action="store_true")
    finish_p.set_defaults(func=cmd_finish)

    reset_p = sub.add_parser("reset", help="Remove current run file")
    reset_p.add_argument("--yes", action="store_true")
    reset_p.set_defaults(func=cmd_reset)

    sync_p = sub.add_parser("sync-thrift", help="Import thrift telemetry into the active run")
    sync_p.add_argument("--run-id", default=None)
    sync_p.add_argument("--thrift-sqlite", default=None)
    sync_p.set_defaults(func=cmd_sync_thrift)

    stats_p = sub.add_parser("stats", help="Aggregate run statistics")
    stats_p.add_argument("--since-days", type=int, default=30)
    stats_p.set_defaults(func=cmd_stats)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "global_version", False) and getattr(args, "command", None) is None:
        return _emit_ok("version", **version_data(PACKAGE_VERSION))
    if getattr(args, "command", None) is None:
        return _emit_error("cli", "command_required", "No command provided.")
    try:
        return int(args.func(args))
    except ValueError as exc:
        command = getattr(args, "command", "cli")
        return _emit_error(command, "value_error", str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
