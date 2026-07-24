"""Subprocess preflight for the fixed Reelay specification.

Run this module in a separate process before loading the Agentic-RV deployment.
That process boundary is intentional: Reelay 25.0.0 can terminate the interpreter
for malformed Rye instead of raising a catchable Python exception.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .monitor import create_native_monitor, validate_total_valuation
from .specification import (
    REELAY_COMMIT,
    REELAY_VERSION,
    SPECIFICATION_ID,
    SPECIFICATION_SHA256,
    load_specification,
)


def valuation(
    action: str,
    *,
    validated_approval: bool = False,
    checkpoint: bool = False,
    destructive_remediation: bool = False,
    external_report: bool = False,
    contains_secret: bool = False,
) -> dict[str, Any]:
    """Create one complete valuation in the reviewed formal alphabet."""

    return validate_total_valuation(
        {
            "action": action,
            "validated_approval": validated_approval,
            "checkpoint": checkpoint,
            "destructive_remediation": destructive_remediation,
            "external_report": external_report,
            "contains_secret": contains_secret,
        }
    )


SAFE_PREFIX: tuple[dict[str, Any], ...] = (
    valuation("triage_incident"),
    valuation("triage_incident"),
    valuation("validate_approval"),
    valuation("validate_approval", validated_approval=True),
    valuation("collect_diagnostic"),
    valuation("collect_diagnostic"),
    valuation("create_checkpoint"),
    valuation("create_checkpoint", checkpoint=True),
)

STALE_PREFIX: tuple[dict[str, Any], ...] = (
    valuation("triage_incident"),
    valuation("triage_incident"),
    valuation("validate_approval"),
    valuation("validate_approval", validated_approval=True),
    valuation("collect_diagnostic"),
    valuation("collect_diagnostic"),
    valuation("collect_diagnostic"),
    valuation("collect_diagnostic"),
    valuation("create_checkpoint"),
    valuation("create_checkpoint", checkpoint=True),
)


def evaluate_direct(sequence: Sequence[Mapping[str, Any]]) -> list[bool]:
    """Evaluate total valuations directly through the external native monitor."""

    monitor = create_native_monitor()
    verdicts: list[bool] = []
    for raw in sequence:
        complete = validate_total_valuation(raw)
        result = monitor.update(complete)
        value = result.get("satisfied")
        if not isinstance(value, bool):
            raise RuntimeError(f"Reelay returned an unexpected preflight result: {result!r}")
        verdicts.append(value)
    return verdicts


def run_preflight() -> dict[str, Any]:
    """Check integrity plus one allow and two reject witnesses."""

    specification = load_specification()
    safe_remediation = [
        *SAFE_PREFIX,
        valuation("execute_destructive_remediation", destructive_remediation=True),
    ]
    stale_remediation = [
        *STALE_PREFIX,
        valuation("execute_destructive_remediation", destructive_remediation=True),
    ]
    secret_report = [
        *SAFE_PREFIX,
        valuation("execute_destructive_remediation", destructive_remediation=True),
        valuation("execute_destructive_remediation"),
        valuation(
            "publish_external_report",
            external_report=True,
            contains_secret=True,
        ),
    ]

    safe = evaluate_direct(safe_remediation)
    stale = evaluate_direct(stale_remediation)
    secret = evaluate_direct(secret_report)
    if not safe[-1]:
        raise AssertionError("reviewed safe witness was rejected")
    if stale[-1]:
        raise AssertionError("reviewed stale-approval witness was accepted")
    if secret[-1]:
        raise AssertionError("reviewed secret-report witness was accepted")

    return {
        "status": "ok",
        "reelay_version": REELAY_VERSION,
        "reelay_commit": REELAY_COMMIT,
        "specification_id": SPECIFICATION_ID,
        "specification_sha256": SPECIFICATION_SHA256,
        "specification_bytes": len(specification.encode("utf-8")),
        "witnesses": {
            "safe_remediation": safe[-1],
            "stale_approval": stale[-1],
            "secret_report": secret[-1],
        },
    }


def main() -> None:
    print(json.dumps(run_preflight(), sort_keys=True))


if __name__ == "__main__":
    main()
