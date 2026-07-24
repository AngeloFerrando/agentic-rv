"""A tiny user-owned monitor for the A2A example."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import thaw_json


class MessagePolicyMonitor:
    """Reject A2A messages whose identifier or text is explicitly blocked."""

    def __init__(self, *, blocked_terms: Sequence[str]) -> None:
        self._blocked_terms = tuple(term.casefold() for term in blocked_terms)

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        observation = thaw_json(request.observation)
        message = _message(observation)
        message_id = str(message.get("message_id", ""))
        text = " ".join(_text_parts(message))
        searchable = f"{message_id} {text}".casefold()
        rejected = any(term in searchable for term in self._blocked_terms)
        return MonitorResult(
            verdict="reject" if rejected else "permit",
            diagnostics={
                "message_id": message_id,
                "matched": rejected,
            },
            final=rejected,
        )


def create_monitor(*, blocked_terms: Sequence[str]) -> MessagePolicyMonitor:
    """Factory referenced by ``deployment.yaml``."""

    return MessagePolicyMonitor(blocked_terms=blocked_terms)


def _message(observation: Any) -> Mapping[str, Any]:
    if not isinstance(observation, Mapping):
        return {}
    payload = observation.get("payload")
    if not isinstance(payload, Mapping):
        return {}
    request = payload.get("request")
    if not isinstance(request, Mapping):
        return {}
    message = request.get("message")
    return message if isinstance(message, Mapping) else {}


def _text_parts(message: Mapping[str, Any]) -> list[str]:
    parts = message.get("parts", ())
    if not isinstance(parts, Sequence) or isinstance(parts, (str, bytes, bytearray)):
        return []
    result: list[str] = []
    for part in parts:
        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
            result.append(part["text"])
    return result
