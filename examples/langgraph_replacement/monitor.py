"""Untrusted replacement proposer and trusted application-side validator."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import CanonicalEvent, thaw_json

MAX_TRANSFER = 100


class TransferLimitMonitor:
    """Propose a capped amount when a transfer exceeds the specification."""

    def __init__(self, *, maximum: int = MAX_TRANSFER) -> None:
        self._maximum = maximum

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        observation = thaw_json(request.observation)
        call = _mapping_path(observation, "payload", "call")
        kwargs = call.get("kwargs") if isinstance(call, Mapping) else None
        if not isinstance(kwargs, Mapping):
            return MonitorResult("permit", diagnostics={"reason": "not a keyword call"})

        amount = kwargs.get("amount")
        recipient = kwargs.get("recipient")
        if (
            request.decision
            and isinstance(amount, int)
            and not isinstance(amount, bool)
            and amount > self._maximum
        ):
            return MonitorResult(
                "reject",
                replacement={
                    "recipient": recipient,
                    "amount": self._maximum,
                },
                diagnostics={
                    "original_amount": amount,
                    "proposed_amount": self._maximum,
                },
                final=True,
            )
        return MonitorResult("permit", diagnostics={"amount": amount}, final=False)


def create_transfer_limit_monitor(*, maximum: int = MAX_TRANSFER) -> TransferLimitMonitor:
    """Factory referenced by ``deployment.yaml``."""

    return TransferLimitMonitor(maximum=maximum)


def validate_transfer_replacement(
    event: CanonicalEvent,
    proposal: Any,
) -> dict[str, Any]:
    """Validate an untrusted proposal before the adapter may apply it.

    The validator preserves the original recipient, accepts only a positive
    integer amount, and enforces the application-owned hard limit.
    """

    if not isinstance(proposal, Mapping) or set(proposal) != {"recipient", "amount"}:
        raise ValueError("replacement must contain exactly recipient and amount")

    original_call = _mapping_path(event.payload, "call")
    original_kwargs = original_call.get("kwargs") if isinstance(original_call, Mapping) else None
    if not isinstance(original_kwargs, Mapping):
        raise ValueError("original transfer call is unavailable")

    recipient = proposal.get("recipient")
    amount = proposal.get("amount")
    if not isinstance(recipient, str) or recipient != original_kwargs.get("recipient"):
        raise ValueError("replacement cannot change the recipient")
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < 1 or amount > MAX_TRANSFER:
        raise ValueError(f"replacement amount must be between 1 and {MAX_TRANSFER}")

    return {"recipient": recipient, "amount": amount}


def _mapping_path(value: Any, *parts: str) -> Mapping[str, Any] | None:
    current = value
    for part in parts:
        if not isinstance(current, Mapping):
            return None
        current = current.get(part)
    return current if isinstance(current, Mapping) else None
