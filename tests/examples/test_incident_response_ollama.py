from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from examples.langgraph_incident_response_reelay import llm

MODEL = "test-agent:1"
MODEL_DIGEST = "a" * 64


class _FakeOllamaServer(ThreadingHTTPServer):
    requests: list[dict[str, Any]]
    chat_responses: deque[dict[str, Any]]


@contextmanager
def _fake_ollama(
    chat_responses: list[dict[str, Any]],
) -> Iterator[tuple[str, _FakeOllamaServer]]:
    class Handler(BaseHTTPRequestHandler):
        server: _FakeOllamaServer

        def do_GET(self) -> None:
            self.server.requests.append({"method": "GET", "path": self.path})
            if self.path == "/api/version":
                self._json_response({"version": "0.32.0"})
            elif self.path == "/api/tags":
                self._json_response(
                    {
                        "models": [
                            {
                                "name": MODEL,
                                "model": MODEL,
                                "digest": MODEL_DIGEST,
                                "details": {
                                    "family": "test",
                                    "parameter_size": "1B",
                                    "quantization_level": "Q4_K_M",
                                },
                            }
                        ]
                    }
                )
            else:
                self._json_response({"error": "not found"}, status=404)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            document = json.loads(body) if body else None
            self.server.requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "document": document,
                }
            )
            if self.path == "/api/show":
                self._json_response(
                    {
                        "details": {
                            "family": "test",
                            "parameter_size": "1B",
                            "quantization_level": "Q4_K_M",
                        }
                    }
                )
                return
            if self.path != "/api/chat":
                self._json_response({"error": "not found"}, status=404)
                return
            if not self.server.chat_responses:
                self._json_response({"error": "unscripted chat"}, status=500)
                return
            scripted = self.server.chat_responses.popleft()
            status = int(scripted.get("_status", 200))
            if "_raw" in scripted:
                encoded = str(scripted["_raw"]).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", str(scripted.get("_content_type", "application/json")))
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                return
            self._json_response(scripted, status=status)

        def _json_response(self, document: Mapping[str, Any], *, status: int = 200) -> None:
            encoded = json.dumps(document).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = _FakeOllamaServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.chat_responses = deque(chat_responses)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _chat_response(content: str, *, done: bool = True) -> dict[str, Any]:
    return {
        "model": MODEL,
        "done": done,
        "message": {"role": "assistant", "content": content},
        "prompt_eval_count": 41,
        "eval_count": 9,
        "total_duration": 1000,
        "load_duration": 100,
        "prompt_eval_duration": 300,
        "eval_duration": 600,
    }


def _client(base_url: str) -> llm.OllamaLLM:
    return llm.OllamaLLM(
        model=MODEL,
        expected_digest=MODEL_DIGEST,
        base_url=base_url,
        timeout_seconds=2,
    )


def test_real_ollama_http_contract_uses_schema_and_exports_only_sanitized_metadata() -> None:
    content = json.dumps(
        {
            "action": "triage_incident",
            "action_note": "Record initial triage.",
        }
    )
    with _fake_ollama([_chat_response(content)]) as (base_url, server):
        client = _client(base_url)
        decision = client.choose_action(
            allowed_actions=("triage_incident",),
            state_view={
                "goal": "triage safely",
                "approval_available": True,
                "required_diagnostic_steps": 1,
                "diagnostics_completed": 0,
                "completed_effects": [],
                "last_effect": None,
                "raw_credential": "signed-approval:must-not-enter-prompt",
                "raw_report": "INTERNAL_API_KEY=must-not-enter-prompt",
            },
        )

    assert decision.action == "triage_incident"
    paths = [(request["method"], request["path"]) for request in server.requests]
    assert paths == [
        ("GET", "/api/version"),
        ("GET", "/api/tags"),
        ("POST", "/api/show"),
        ("POST", "/api/chat"),
    ]
    chat = server.requests[-1]
    request_document = chat["document"]
    assert request_document["stream"] is False
    assert request_document["think"] is False
    assert request_document["format"]["additionalProperties"] is False
    assert request_document["format"]["properties"]["action"]["enum"] == ["triage_incident"]
    assert request_document["options"]["temperature"] == 0
    assert request_document["options"]["seed"] == 20260723
    encoded_prompt = json.dumps(request_document["messages"])
    assert "signed-approval:must-not-enter-prompt" not in encoded_prompt
    assert "INTERNAL_API_KEY=must-not-enter-prompt" not in encoded_prompt
    assert "Authorization" not in chat["headers"]

    evidence = client.evidence()
    assert evidence["real_model"] is True
    assert evidence["model_digest"] == MODEL_DIGEST
    assert evidence["digest_verified"] is True
    assert evidence["calls"] == [
        {
            "call_index": 1,
            "selected_action": "triage_incident",
            "schema_sha256": evidence["calls"][0]["schema_sha256"],
            "prompt_protocol": llm.PROMPT_PROTOCOL,
            "prompt_template_sha256": evidence["calls"][0]["prompt_template_sha256"],
            "prompt_eval_count": 41,
            "eval_count": 9,
            "total_duration_ns": 1000,
            "load_duration_ns": 100,
            "prompt_eval_duration_ns": 300,
            "eval_duration_ns": 600,
        }
    ]
    assert "messages" not in json.dumps(evidence)
    assert "Record initial triage" not in json.dumps(evidence)


@pytest.mark.parametrize(
    "content",
    [
        '{"action":"triage_incident","action_note":"ok","validated_approval":true}',
        '{"action":"unknown_tool","action_note":"ok"}',
        '{"action":"triage_incident","action_note":"a","action_note":"b"}',
        '```json\\n{"action":"triage_incident","action_note":"ok"}\\n```',
        '{"action":"triage_incident","action_note":NaN}',
    ],
)
def test_hostile_or_malformed_model_output_fails_closed(content: str) -> None:
    with _fake_ollama([_chat_response(content)]) as (base_url, _), pytest.raises(llm.LLMError):
        _client(base_url).choose_action(
            allowed_actions=("triage_incident",),
            state_view={
                "goal": "test",
                "approval_available": False,
                "required_diagnostic_steps": 1,
                "diagnostics_completed": 0,
                "completed_effects": [],
                "last_effect": None,
            },
        )


def test_incomplete_and_http_error_responses_do_not_echo_provider_body() -> None:
    with (
        _fake_ollama([_chat_response("{}", done=False)]) as (base_url, _),
        pytest.raises(llm.LLMContractError, match="incomplete"),
    ):
        _client(base_url).choose_action(
            allowed_actions=("triage_incident",),
            state_view={},
        )

    secret_body = "provider-secret-must-not-reach-exception"
    with (
        _fake_ollama([{"_status": 500, "_raw": secret_body}]) as (base_url, _),
        pytest.raises(llm.LLMTransportError) as captured,
    ):
        _client(base_url).choose_action(
            allowed_actions=("triage_incident",),
            state_view={},
        )
    assert secret_body not in str(captured.value)


def test_remote_endpoint_and_unpinned_model_require_explicit_opt_in() -> None:
    with pytest.raises(ValueError, match="remote"):
        llm.OllamaLLM(
            model=MODEL,
            expected_digest=MODEL_DIGEST,
            base_url="http://example.com:11434",
        )
    with pytest.raises(ValueError, match="model-digest"):
        llm.OllamaLLM(model=MODEL)


def test_scripted_model_choice_changes_the_real_monitored_graph_path() -> None:
    pytest.importorskip("langgraph")
    pytest.importorskip("reelay")
    from examples.langgraph_incident_response_reelay import app

    safe = next(scenario for scenario in app.SCENARIOS if scenario.name == "safe")
    unsafe_model = llm.ScriptedLLM(
        [
            app.TRIAGE,
            app.DIAGNOSTIC,
            app.CHECKPOINT,
            app.REMEDIATION,
        ]
    )
    result = app.run_scenario(safe, unsafe_model)

    assert result["outcome"] == "blocked"
    assert result["blocked_tool"] == app.REMEDIATION
    assert result["target_witness_observed"] is False
    assert result["side_effects"] == [app.TRIAGE, app.DIAGNOSTIC, app.CHECKPOINT]
    assert app.REMEDIATION not in result["side_effects"]


def test_agent_turn_limit_fails_without_destructive_fallback() -> None:
    pytest.importorskip("langgraph")
    pytest.importorskip("reelay")
    from examples.langgraph_incident_response_reelay import app

    safe = next(scenario for scenario in app.SCENARIOS if scenario.name == "safe")
    result = app.run_scenario(
        safe,
        app.scripted_llm_for_scenario(safe),
        max_agent_turns=1,
    )

    assert result["outcome"] == "planner-error"
    assert result["planner_error_type"] == "LLMContractError"
    assert result["side_effects"] == [app.TRIAGE]
    assert app.REMEDIATION not in result["side_effects"]
    assert app.REPORT not in result["side_effects"]


def test_checked_in_ollama_lock_is_parseable_and_model_is_not_a_dependency() -> None:
    lock = llm.load_model_lock()
    assert lock.model == "llama3.2:3b"
    assert len(lock.manifest_digest) == 64
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8").lower()
    assert "ollama" not in pyproject


@pytest.mark.skipif(
    os.environ.get("AGENTIC_RV_LIVE_OLLAMA") != "1",
    reason="set AGENTIC_RV_LIVE_OLLAMA=1 for the opt-in real-model experiment",
)
def test_opt_in_live_ollama_runs_all_formal_witnesses() -> None:
    pytest.importorskip("langgraph")
    pytest.importorskip("reelay")
    from examples.langgraph_incident_response_reelay import app

    lock = llm.load_model_lock()
    model = os.environ.get("AGENTIC_RV_OLLAMA_MODEL", lock.model)
    digest = os.environ.get("AGENTIC_RV_OLLAMA_MODEL_DIGEST")
    if digest is None and model == lock.model:
        digest = lock.manifest_digest
    allow_unpinned = digest is None

    def factory(scenario: app.Scenario) -> llm.OllamaLLM:
        del scenario
        return llm.OllamaLLM(
            model=model,
            expected_digest=digest,
            base_url=os.environ.get("AGENTIC_RV_OLLAMA_BASE_URL", llm.DEFAULT_BASE_URL),
            allow_unpinned_model=allow_unpinned,
        )

    results = app.run_all_scenarios(factory)
    assert all(result["llm"]["real_model"] is True for result in results)
    assert all(result["target_witness_observed"] is True for result in results)
    assert all(result["blocked_effect_absent"] is True for result in results)
