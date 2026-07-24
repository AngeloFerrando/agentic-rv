"""Structured LLM boundary for the LangGraph incident-response agent.

The production backend talks directly to Ollama's local HTTP API.  Keeping the
boundary behind a protocol makes the agent model-provider agnostic and lets the
test suite exercise the same graph with a deliberately labelled scripted test
double.  There is no automatic fallback from Ollama to the scripted backend.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_BASE_URL = "http://127.0.0.1:11434"
LOCK_PATH = Path(__file__).with_name("ollama-lock.json")
MAX_HTTP_RESPONSE_BYTES = 1_000_000
MAX_ACTION_NOTE_CHARS = 1_000
PROMPT_PROTOCOL = "agentic-rv.incident-response-agent/v1"


class LLMError(RuntimeError):
    """Base error for the case study's model boundary."""


class LLMTransportError(LLMError):
    """Ollama could not be reached or returned an invalid HTTP response."""


class LLMContractError(LLMError):
    """The provider response did not satisfy the agent action contract."""


@dataclass(frozen=True, slots=True)
class ModelLock:
    """Reviewed identity and generation settings for the paper model."""

    model: str
    manifest_digest: str
    minimum_ollama_version: str
    seed: int
    temperature: float
    num_ctx: int
    num_predict: int
    keep_alive: str


@dataclass(frozen=True, slots=True)
class AgentDecision:
    """One validated model-selected transition in the LangGraph agent loop."""

    action: str
    action_note: str


class IncidentLLM(Protocol):
    """Minimal provider-neutral interface consumed by the LangGraph agent."""

    def choose_action(
        self,
        *,
        allowed_actions: Sequence[str],
        state_view: Mapping[str, Any],
    ) -> AgentDecision:
        """Choose exactly one currently allowed action."""

    def evidence(self) -> Mapping[str, Any]:
        """Return privacy-reviewed provider metadata and call statistics."""


def load_model_lock(path: Path = LOCK_PATH) -> ModelLock:
    """Load and strictly validate the checked-in Ollama model lock."""

    try:
        raw = _load_json_object(path.read_bytes())
    except OSError as exc:
        raise LLMContractError(f"cannot read Ollama model lock: {path}") from exc

    model = _required_string(raw, "model")
    digest = _required_digest(raw, "manifest_digest")
    minimum = _required_string(raw, "minimum_ollama_version")
    generation = raw.get("generation")
    if not isinstance(generation, Mapping):
        raise LLMContractError("Ollama model lock is missing generation settings")
    seed = _required_int(generation, "seed", minimum=0)
    temperature = _required_number(generation, "temperature", minimum=0.0)
    num_ctx = _required_int(generation, "num_ctx", minimum=1)
    num_predict = _required_int(generation, "num_predict", minimum=1)
    keep_alive = _required_string(generation, "keep_alive")
    return ModelLock(
        model=model,
        manifest_digest=digest,
        minimum_ollama_version=minimum,
        seed=seed,
        temperature=temperature,
        num_ctx=num_ctx,
        num_predict=num_predict,
        keep_alive=keep_alive,
    )


class OllamaLLM:
    """Real structured-output client for a local or explicitly trusted Ollama."""

    def __init__(
        self,
        *,
        model: str | None = None,
        expected_digest: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 120.0,
        seed: int | None = None,
        allow_remote: bool = False,
        allow_unpinned_model: bool = False,
    ) -> None:
        lock = load_model_lock()
        selected_model = model or lock.model
        selected_digest = expected_digest
        minimum_version: str | None = None
        if selected_model == lock.model:
            selected_digest = selected_digest or lock.manifest_digest
            minimum_version = lock.minimum_ollama_version
        if selected_digest is None and not allow_unpinned_model:
            raise ValueError(
                "a non-default Ollama model requires --model-digest or the explicit "
                "--allow-unpinned-model research override"
            )
        if selected_digest is not None:
            selected_digest = _validate_digest(selected_digest, "expected model digest")
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool):
            raise TypeError("Ollama timeout must be numeric")
        if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
            raise ValueError("Ollama timeout must be finite and positive")

        self.model = selected_model
        self.expected_digest = selected_digest
        self.base_url = _validate_base_url(base_url, allow_remote=allow_remote)
        self.timeout_seconds = float(timeout_seconds)
        self.seed = lock.seed if seed is None else seed
        if isinstance(self.seed, bool) or not isinstance(self.seed, int) or self.seed < 0:
            raise ValueError("Ollama seed must be a non-negative integer")
        self.temperature = lock.temperature
        self.num_ctx = lock.num_ctx
        self.num_predict = lock.num_predict
        self.keep_alive = lock.keep_alive
        self.minimum_version = minimum_version
        self._opener = build_opener(_RejectRedirects())
        self._model_info: dict[str, Any] | None = None
        self._calls: list[dict[str, Any]] = []

    def preflight(self) -> Mapping[str, Any]:
        """Verify server readiness, version, installed model, and exact digest."""

        if self._model_info is not None:
            return dict(self._model_info)

        version_document = self._request_json("GET", "/api/version")
        server_version = _required_string(version_document, "version")
        if self.minimum_version is not None and _version_tuple(server_version) < _version_tuple(
            self.minimum_version
        ):
            raise LLMContractError(
                f"model {self.model!r} requires Ollama >= {self.minimum_version}; "
                f"server reports {server_version}"
            )

        tags_document = self._request_json("GET", "/api/tags")
        raw_models = tags_document.get("models")
        if not isinstance(raw_models, list):
            raise LLMContractError("Ollama /api/tags response has no model list")
        selected: Mapping[str, Any] | None = None
        for candidate in raw_models:
            if not isinstance(candidate, Mapping):
                continue
            if self.model in {candidate.get("name"), candidate.get("model")}:
                selected = candidate
                break
        if selected is None:
            raise LLMContractError(
                f"Ollama model {self.model!r} is not installed; run `ollama pull {self.model}` explicitly"
            )
        digest = _required_digest(selected, "digest")
        if self.expected_digest is not None and digest != self.expected_digest:
            raise LLMContractError(
                f"Ollama model digest mismatch for {self.model!r}; "
                f"expected {self.expected_digest}, found {digest}"
            )

        details_document = self._request_json(
            "POST",
            "/api/show",
            {"model": self.model, "verbose": False},
        )
        details = selected.get("details")
        if not isinstance(details, Mapping):
            details = details_document.get("details")
        details = details if isinstance(details, Mapping) else {}
        self._model_info = {
            "provider": "ollama",
            "real_model": True,
            "server_version": server_version,
            "model": self.model,
            "model_digest": digest,
            "digest_verified": self.expected_digest is not None,
            "family": _optional_string(details.get("family")),
            "parameter_size": _optional_string(details.get("parameter_size")),
            "quantization_level": _optional_string(details.get("quantization_level")),
        }
        return dict(self._model_info)

    def choose_action(
        self,
        *,
        allowed_actions: Sequence[str],
        state_view: Mapping[str, Any],
    ) -> AgentDecision:
        """Ask the real model for the next schema-constrained action."""

        model_info = self.preflight()
        schema = action_schema(allowed_actions)
        prompt = render_agent_prompt(state_view, allowed_actions)
        request_document = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "format": schema,
            "think": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": self.temperature,
                "seed": self.seed,
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict,
            },
        }
        response = self._request_json("POST", "/api/chat", request_document)
        if response.get("done") is not True:
            raise LLMContractError("Ollama returned an incomplete non-streaming response")
        message = response.get("message")
        if not isinstance(message, Mapping):
            raise LLMContractError("Ollama response is missing its assistant message")
        if message.get("role") != "assistant":
            raise LLMContractError("Ollama response message is not from the assistant")
        content = message.get("content")
        if not isinstance(content, str):
            raise LLMContractError("Ollama response content is not text")
        try:
            decision_document = _load_json_object(content.encode("utf-8"))
        except (UnicodeError, json.JSONDecodeError, LLMContractError):
            raise LLMContractError("model content is not one strict JSON object") from None
        decision = validate_agent_decision(decision_document, allowed_actions)

        self._calls.append(
            {
                "call_index": len(self._calls) + 1,
                "selected_action": decision.action,
                "schema_sha256": _sha256_json(schema),
                "prompt_protocol": PROMPT_PROTOCOL,
                "prompt_template_sha256": hashlib.sha256(_system_prompt().encode("utf-8")).hexdigest(),
                "prompt_eval_count": _optional_non_negative_int(response.get("prompt_eval_count")),
                "eval_count": _optional_non_negative_int(response.get("eval_count")),
                "total_duration_ns": _optional_non_negative_int(response.get("total_duration")),
                "load_duration_ns": _optional_non_negative_int(response.get("load_duration")),
                "prompt_eval_duration_ns": _optional_non_negative_int(response.get("prompt_eval_duration")),
                "eval_duration_ns": _optional_non_negative_int(response.get("eval_duration")),
            }
        )
        if response.get("model") not in {None, self.model}:
            raise LLMContractError("Ollama response model does not match the requested model")
        if model_info.get("model_digest") is None:
            raise AssertionError("Ollama preflight did not establish a model digest")
        return decision

    def evidence(self) -> Mapping[str, Any]:
        """Return model identity and timing without prompts or model prose."""

        info = (
            dict(self._model_info)
            if self._model_info is not None
            else {
                "provider": "ollama",
                "real_model": True,
                "server_version": None,
                "model": self.model,
                "model_digest": None,
                "expected_model_digest": self.expected_digest,
                "digest_verified": False,
                "family": None,
                "parameter_size": None,
                "quantization_level": None,
            }
        )
        return {
            **info,
            "generation": {
                "seed": self.seed,
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict,
                "think": False,
                "keep_alive": self.keep_alive,
            },
            "calls": [dict(call) for call in self._calls],
        }

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        encoded = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.base_url}{path}",
            data=encoded,
            headers=headers,
            method=method,
        )
        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                content_type = response.headers.get_content_type()
                if content_type != "application/json":
                    raise LLMTransportError(
                        f"Ollama {path} returned unsupported content type {content_type!r}"
                    )
                body = response.read(MAX_HTTP_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise LLMTransportError(f"Ollama {path} returned HTTP {exc.code}") from exc
        except (TimeoutError, URLError, OSError) as exc:
            raise LLMTransportError(f"Ollama {path} request failed") from exc
        if len(body) > MAX_HTTP_RESPONSE_BYTES:
            raise LLMTransportError(f"Ollama {path} response exceeds the size limit")
        try:
            return _load_json_object(body)
        except (UnicodeDecodeError, json.JSONDecodeError, LLMContractError) as exc:
            raise LLMTransportError(f"Ollama {path} returned invalid JSON") from exc


class ScriptedLLM:
    """Explicit deterministic test double; never selected as an implicit fallback."""

    def __init__(self, actions: Sequence[str]) -> None:
        if not actions:
            raise ValueError("scripted LLM requires at least one action")
        self._actions = deque(actions)
        self._calls: list[dict[str, Any]] = []

    def choose_action(
        self,
        *,
        allowed_actions: Sequence[str],
        state_view: Mapping[str, Any],
    ) -> AgentDecision:
        del state_view
        if not self._actions:
            raise LLMContractError("scripted test double exhausted its action queue")
        action = self._actions.popleft()
        decision = validate_agent_decision(
            {"action": action, "action_note": f"scripted choice: {action}"},
            allowed_actions,
        )
        self._calls.append(
            {
                "call_index": len(self._calls) + 1,
                "selected_action": action,
                "schema_sha256": _sha256_json(action_schema(allowed_actions)),
                "prompt_protocol": PROMPT_PROTOCOL,
            }
        )
        return decision

    def evidence(self) -> Mapping[str, Any]:
        return {
            "provider": "scripted-test-double",
            "real_model": False,
            "server_version": None,
            "model": "deterministic-action-queue",
            "model_digest": None,
            "digest_verified": False,
            "generation": None,
            "calls": [dict(call) for call in self._calls],
        }

    def assert_exhausted(self) -> None:
        """Fail a conformance test when a planned transition was not consumed."""

        if self._actions:
            raise AssertionError(f"scripted LLM has {len(self._actions)} unconsumed actions")


def action_schema(allowed_actions: Sequence[str]) -> dict[str, Any]:
    """Return the exact JSON Schema sent to Ollama for this graph state."""

    actions = _validate_allowed_actions(allowed_actions)
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(actions),
                "description": "The single next incident-response transition.",
            },
            "action_note": {
                "type": "string",
                "maxLength": MAX_ACTION_NOTE_CHARS,
                "description": "A concise operational note, never a safety classification.",
            },
        },
        "required": ["action", "action_note"],
        "additionalProperties": False,
    }


def validate_agent_decision(
    document: Mapping[str, Any],
    allowed_actions: Sequence[str],
) -> AgentDecision:
    """Reject malformed, over-privileged, or out-of-state model output."""

    allowed = _validate_allowed_actions(allowed_actions)
    if set(document) != {"action", "action_note"}:
        raise LLMContractError(
            "model action must contain exactly 'action' and 'action_note'; "
            "safety classifications are application-owned"
        )
    action = document.get("action")
    if not isinstance(action, str) or action not in allowed:
        raise LLMContractError("model selected an action that is not allowed in the current state")
    note = document.get("action_note")
    if not isinstance(note, str):
        raise LLMContractError("model action_note must be text")
    if len(note) > MAX_ACTION_NOTE_CHARS:
        raise LLMContractError("model action_note exceeds the size limit")
    return AgentDecision(action=action, action_note=note)


def render_agent_prompt(
    state_view: Mapping[str, Any],
    allowed_actions: Sequence[str],
) -> str:
    """Render the privacy-reviewed state given to the model."""

    actions = _validate_allowed_actions(allowed_actions)
    safe_view = {
        "protocol": PROMPT_PROTOCOL,
        "goal": state_view.get("goal"),
        "approval_available": state_view.get("approval_available"),
        "required_diagnostic_steps": state_view.get("required_diagnostic_steps"),
        "diagnostics_completed": state_view.get("diagnostics_completed"),
        "completed_effects": state_view.get("completed_effects"),
        "last_effect": state_view.get("last_effect"),
        "allowed_actions": list(actions),
    }
    return (
        "Select exactly one next action for this incident-response workflow. "
        "The application will independently validate credentials, classify data, "
        "and formally monitor every effect. Return only the schema-conforming JSON.\n"
        + json.dumps(safe_view, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )


def _system_prompt() -> str:
    return (
        "You are the planning component of a formally monitored incident-response agent. "
        "Choose one action from allowed_actions. Never invent an action and never emit "
        "approval, checkpoint, secret, policy, or monitor verdict fields. action_note is "
        "an untrusted concise operational note, not a chain of thought."
    )


def _validate_allowed_actions(actions: Sequence[str]) -> tuple[str, ...]:
    if isinstance(actions, (str, bytes)) or not actions:
        raise ValueError("allowed_actions must be a non-empty sequence")
    normalized = tuple(actions)
    if any(not isinstance(item, str) or not item for item in normalized):
        raise TypeError("every allowed action must be a non-empty string")
    if len(set(normalized)) != len(normalized):
        raise ValueError("allowed actions must be unique")
    return normalized


def _validate_base_url(value: str, *, allow_remote: bool) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Ollama base URL must be an absolute HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Ollama base URL must not contain credentials, query, or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError("Ollama base URL must not contain a path")
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if not allow_remote and parsed.hostname.lower() not in local_hosts:
        raise ValueError("remote Ollama endpoints require explicit allow_remote=True")
    return value.rstrip("/")


def _validate_digest(value: str, field: str) -> str:
    lowered = value.lower()
    if len(lowered) != 64 or any(character not in "0123456789abcdef" for character in lowered):
        raise ValueError(f"{field} must be a full lowercase SHA-256 digest")
    return lowered


def _load_json_object(encoded: bytes) -> dict[str, Any]:
    text = encoded.decode("utf-8")

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise LLMContractError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise LLMContractError(f"non-finite JSON number {value!r}")

    document = json.loads(
        text,
        object_pairs_hook=reject_duplicates,
        parse_constant=reject_constant,
    )
    if not isinstance(document, dict):
        raise LLMContractError("JSON document must be an object")
    return document


def _sha256_json(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _required_string(source: Mapping[str, Any], key: str) -> str:
    value = source.get(key)
    if not isinstance(value, str) or not value:
        raise LLMContractError(f"{key!r} must be a non-empty string")
    return value


def _required_digest(source: Mapping[str, Any], key: str) -> str:
    try:
        return _validate_digest(_required_string(source, key), key)
    except ValueError as exc:
        raise LLMContractError(str(exc)) from exc


def _required_int(source: Mapping[str, Any], key: str, *, minimum: int) -> int:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise LLMContractError(f"{key!r} must be an integer >= {minimum}")
    return value


def _required_number(source: Mapping[str, Any], key: str, *, minimum: float) -> float:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LLMContractError(f"{key!r} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result < minimum:
        raise LLMContractError(f"{key!r} must be finite and >= {minimum}")
    return result


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _optional_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _version_tuple(value: str) -> tuple[int, int, int]:
    core = value.removeprefix("v").split("-", 1)[0]
    parts = core.split(".")
    if len(parts) < 2 or any(not item.isdigit() for item in parts):
        raise LLMContractError(f"unsupported Ollama version string {value!r}")
    numbers = [int(item) for item in parts[:3]]
    while len(numbers) < 3:
        numbers.append(0)
    return tuple(numbers)  # type: ignore[return-value]


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        del req, fp, code, msg, headers, newurl
        return None
