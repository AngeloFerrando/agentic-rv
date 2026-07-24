"""Command-line validation, inspection, and offline trace replay."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, TextIO

from agentic_rv import __version__
from agentic_rv.config import TraceSpec
from agentic_rv.deployment import Deployment
from agentic_rv.errors import AgenticRVError, ConfigurationError
from agentic_rv.models import thaw_json
from agentic_rv.trace import read_events


def build_parser() -> argparse.ArgumentParser:
    """Build the public command parser (also useful for documentation tooling)."""

    parser = argparse.ArgumentParser(
        prog="agentic-rv",
        description="Formalism-agnostic runtime verification deployment tools.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.set_defaults(command=None)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    validate = commands.add_parser(
        "validate",
        help="validate configuration, imports, signatures, secrets, and optional SDKs",
    )
    validate.add_argument("config", type=Path, help="deployment YAML, JSON, or TOML")
    validate.add_argument(
        "--skip-sdk-checks",
        action="store_true",
        help="resolve built-in adapters without requiring their optional SDK packages",
    )
    validate.add_argument(
        "--compact",
        action="store_true",
        help="emit compact JSON",
    )
    validate.set_defaults(handler=_validate_command)

    inspect_command = commands.add_parser(
        "inspect",
        help="print the canonical, default-expanded deployment document",
    )
    inspect_command.add_argument("config", type=Path, help="deployment YAML, JSON, or TOML")
    inspect_command.add_argument(
        "--resolve-imports",
        action="store_true",
        help="also run the same import and optional-SDK checks as validate",
    )
    inspect_command.add_argument(
        "--compact",
        action="store_true",
        help="emit compact JSON",
    )
    inspect_command.set_defaults(handler=_inspect_command)

    replay = commands.add_parser(
        "replay",
        help="deliver canonical events from a JSONL trace to configured monitors offline",
    )
    replay.add_argument("config", type=Path, help="deployment YAML, JSON, or TOML")
    replay.add_argument("trace", type=Path, help="agentic-rv JSONL trace")
    replay.add_argument(
        "--no-reset",
        action="store_true",
        help="do not invoke monitor reset hooks before replay",
    )
    replay.add_argument(
        "--summary-only",
        action="store_true",
        help="omit individual monitor responses",
    )
    replay.add_argument(
        "--compact",
        action="store_true",
        help="emit compact JSON",
    )
    replay.set_defaults(handler=_replay_command)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    parser = build_parser()
    arguments = parser.parse_args(argv)
    if arguments.command is None:
        parser.print_help()
        return 0
    try:
        return int(arguments.handler(arguments, sys.stdout))
    except ConfigurationError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2
    except AgenticRVError as exc:
        print(f"runtime error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"runtime error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


def _validate_command(arguments: argparse.Namespace, output: TextIO) -> int:
    deployment = Deployment.load(arguments.config)
    report = deployment.validate(check_optional_dependencies=not arguments.skip_sdk_checks)
    _write_json(report.to_dict(), output, compact=arguments.compact)
    return 0


def _inspect_command(arguments: argparse.Namespace, output: TextIO) -> int:
    deployment = Deployment.load(arguments.config)
    if arguments.resolve_imports:
        deployment.validate()
    _write_json(deployment.spec.to_dict(), output, compact=arguments.compact)
    return 0


def _replay_command(arguments: argparse.Namespace, output: TextIO) -> int:
    configured = Deployment.load(arguments.config)
    # Replay runs in a fresh, exclusive runtime and must never append response
    # records without their corresponding events to the configured live trace.
    replay_spec = replace(
        configured.spec,
        runtime=replace(configured.spec.runtime, trace=TraceSpec()),
    )
    deployment = Deployment.from_spec(replay_spec)
    events = read_events(arguments.trace)
    _validate_replay_order(events)
    report = asyncio.run(
        _replay(
            deployment,
            events,
            reset=not arguments.no_reset,
        )
    )

    statuses = Counter(response.status.value for response in report.responses)
    verdicts = Counter(
        response.verdict.value if response.verdict is not None else "none" for response in report.responses
    )
    monitors = Counter(response.monitor_id for response in report.responses)
    payload: dict[str, Any] = {
        "mode": "offline",
        "trace_output": "disabled",
        "events_replayed": len(report.events),
        "monitor_responses": len(report.responses),
        "by_status": dict(sorted(statuses.items())),
        "by_verdict": dict(sorted(verdicts.items())),
        "by_monitor": dict(sorted(monitors.items())),
    }
    if not arguments.summary_only:
        payload["responses"] = [thaw_json(response.to_dict()) for response in report.responses]
    _write_json(payload, output, compact=arguments.compact)
    return 0


async def _replay(
    deployment: Deployment,
    events: Any,
    *,
    reset: bool,
) -> Any:
    try:
        return await deployment.runtime.replay(events, reset=reset)
    finally:
        await deployment.aclose()


def _write_json(value: Any, output: TextIO, *, compact: bool) -> None:
    if compact:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    else:
        serialized = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    output.write(serialized)
    output.write("\n")


def _validate_replay_order(events: Sequence[Any]) -> None:
    seen_event_ids: set[str] = set()
    previous_sequence = 0
    for index, event in enumerate(events):
        if event.event_id in seen_event_ids:
            raise ValueError(f"replay event {index}: duplicate event_id {event.event_id!r}")
        seen_event_ids.add(event.event_id)
        if event.sequence is None:
            raise ValueError(f"replay event {index}: recorded event is missing a sequence number")
        if event.sequence <= previous_sequence:
            raise ValueError(
                f"replay event {index}: sequence {event.sequence} is not strictly "
                f"greater than {previous_sequence}"
            )
        previous_sequence = event.sequence


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["build_parser", "main"]
