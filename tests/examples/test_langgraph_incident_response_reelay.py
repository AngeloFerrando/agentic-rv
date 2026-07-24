from __future__ import annotations

import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agentic_rv import Deployment

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_incident_response_reelay"


def test_reviewed_rye_artifact_is_hash_locked_and_tampering_fails() -> None:
    from examples.langgraph_incident_response_reelay.specification import (
        SPECIFICATION_PATH,
        SPECIFICATION_SHA256,
        load_specification,
        specification_checksum,
        verify_specification_checksum,
    )

    encoded = SPECIFICATION_PATH.read_bytes()
    assert SPECIFICATION_PATH == EXAMPLE / "incident_response.rye"
    assert specification_checksum(encoded) == SPECIFICATION_SHA256
    assert load_specification().encode("utf-8") == encoded

    with pytest.raises(RuntimeError, match="integrity check"):
        verify_specification_checksum(encoded + b"# unreviewed change\n")


def test_abstraction_builds_total_before_and_complete_valuations() -> None:
    from examples.langgraph_incident_response_reelay.monitor import (
        to_reelay_valuation,
        validate_total_valuation,
    )
    from examples.langgraph_incident_response_reelay.specification import VALUATION_FIELDS

    before = {
        "phase": "before",
        "classification": "decision",
        "payload": {
            "tool": "execute_destructive_remediation",
            "call": {
                "kwargs": {
                    "tool_name": "execute_destructive_remediation",
                    "validated_approval": False,
                    "checkpoint": False,
                    "destructive_remediation": True,
                    "external_report": False,
                    "contains_secret": False,
                    "raw_credential": "must-not-cross-abstraction",
                    "raw_report": "must-not-cross-abstraction",
                }
            },
        },
    }
    before_value = to_reelay_valuation(before)
    assert before_value == {
        "action": "execute_destructive_remediation",
        "validated_approval": False,
        "checkpoint": False,
        "destructive_remediation": True,
        "external_report": False,
        "contains_secret": False,
    }
    assert before_value is not None
    assert set(before_value) == VALUATION_FIELDS
    assert "must-not-cross-abstraction" not in json.dumps(before_value)

    complete = {
        "phase": "complete",
        "classification": "observation",
        "payload": {
            "tool": "validate_approval",
            "result": {
                "tool_name": "validate_approval",
                "validated_approval": True,
                "checkpoint": False,
                "destructive_remediation": False,
                "external_report": False,
                "contains_secret": False,
            },
        },
    }
    assert to_reelay_valuation(complete) == {
        "action": "validate_approval",
        "validated_approval": True,
        "checkpoint": False,
        "destructive_remediation": False,
        "external_report": False,
        "contains_secret": False,
    }
    assert to_reelay_valuation({"phase": "error"}) is None

    incomplete = dict(before_value)
    incomplete.pop("checkpoint")
    with pytest.raises(ValueError, match="not total"):
        validate_total_valuation(incomplete)
    wrong_type = dict(before_value)
    wrong_type["checkpoint"] = 1
    with pytest.raises(TypeError, match="must be boolean"):
        validate_total_valuation(wrong_type)


def test_abstraction_rejects_untrusted_or_incomplete_classification() -> None:
    from examples.langgraph_incident_response_reelay.monitor import to_reelay_valuation

    mismatched = {
        "phase": "before",
        "payload": {
            "tool": "create_checkpoint",
            "call": {
                "kwargs": {
                    "tool_name": "different_tool",
                    "validated_approval": False,
                    "checkpoint": True,
                    "destructive_remediation": False,
                    "external_report": False,
                    "contains_secret": False,
                }
            },
        },
    }
    with pytest.raises(ValueError, match="disagree"):
        to_reelay_valuation(mismatched)

    mismatched["payload"]["call"]["kwargs"]["tool_name"] = "create_checkpoint"
    mismatched["payload"]["call"]["kwargs"]["contains_secret"] = "false"
    with pytest.raises(TypeError, match="must be boolean"):
        to_reelay_valuation(mismatched)


def test_deployment_projects_classification_but_excludes_raw_values() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")
    assert deployment.enabled_adapters == ("langgraph",)
    monitor = deployment.spec.monitors[0]
    assert monitor.subscriptions == ("langgraph.tool",)
    assert monitor.abstraction == ("examples.langgraph_incident_response_reelay.monitor:to_reelay_valuation")
    assert "payload.call.kwargs.raw_credential" in monitor.projection.exclude
    assert "payload.call.kwargs.raw_report" in monitor.projection.exclude
    assert "payload.call.kwargs.raw_agent_note" in monitor.projection.exclude
    assert all("raw_credential" not in path for path in monitor.projection.include)
    assert all("raw_report" not in path for path in monitor.projection.include)
    report = deployment.validate(check_optional_dependencies=False)
    assert report.monitor_ids == ("reelay-incident-response",)


def test_external_monitor_lock_is_exact_and_not_a_framework_dependency() -> None:
    metadata = json.loads((EXAMPLE / "reelay-lock.json").read_text(encoding="utf-8"))
    ollama = json.loads((EXAMPLE / "ollama-lock.json").read_text(encoding="utf-8"))
    requirements = (EXAMPLE / "requirements-reelay-linux-py311.lock").read_text(encoding="utf-8")

    assert metadata["version"] == "25.0.0"
    assert metadata["tag"] == "25.0.0"
    assert metadata["commit"] == "76bd1dde8a7062a7212e0cb6d99f57929b4c5810"
    assert metadata["license"] == "MPL-2.0"
    assert metadata["redistributed_with_agentic_rv"] is False
    assert "reelay==25.0.0" in requirements
    assert requirements.count("--hash=sha256:") == 2
    assert ollama["model"] == "llama3.2:3b"
    assert len(ollama["manifest_digest"]) == 64
    assert ollama["redistributed_with_agentic_rv"] is False


def test_evidence_reporting_is_deterministic_and_secret_free(tmp_path: Path) -> None:
    from examples.langgraph_incident_response_reelay import app

    synthetic: dict[str, Any] = {
        "scenario": "synthetic",
        "claim": "a checked safety claim",
        "outcome": "blocked",
        "expected_blocked_tool": app.REPORT,
        "blocked_tool": app.REPORT,
        "blocked_message": "blocked before execution",
        "planner_error_type": None,
        "planner_error_message": "",
        "target_witness_observed": True,
        "diagnostic_steps": 0,
        "side_effects": [app.TRIAGE],
        "blocked_effect_absent": True,
        "llm": {
            "provider": "scripted-test-double",
            "model": "deterministic-action-queue",
            "real_model": False,
            "calls": [{"selected_action": app.TRIAGE}],
        },
        "monitor": {"steps": 1, "history": []},
        "runtime_stats": {},
    }
    document = app.evidence_document([synthetic])
    markdown = app.render_evidence_markdown(document)
    assert (
        "| synthetic | scripted-test-double/deterministic-action-queue | 1 | n/a | "
        "blocked | True | publish_external_report |"
    ) in markdown

    json_path, markdown_path = app.write_evidence([synthetic], tmp_path)
    assert json_path.name == "incident-response-evidence.json"
    assert markdown_path.name == "incident-response-evidence.md"
    combined = json_path.read_text() + markdown_path.read_text()
    assert document["formal_monitor"]["specification_sha256"] in combined
    assert app.EXPECTED_APPROVAL_CREDENTIAL not in combined
    assert app.SECRET_EXTERNAL_REPORT not in combined


def _require_real_case_study_dependencies() -> None:
    pytest.importorskip("langgraph")
    pytest.importorskip("reelay")
    installed = importlib.metadata.version("reelay")
    if installed != "25.0.0":
        pytest.skip(f"real case study requires reelay==25.0.0, found {installed}")


def test_real_reelay_preflight_runs_in_a_subprocess() -> None:
    _require_real_case_study_dependencies()
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "examples.langgraph_incident_response_reelay.preflight",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["status"] == "ok"
    assert result["witnesses"] == {
        "safe_remediation": True,
        "secret_report": False,
        "stale_approval": False,
    }


def test_real_langgraph_and_reelay_enforce_scripted_llm_paths() -> None:
    _require_real_case_study_dependencies()
    from examples.langgraph_incident_response_reelay import app
    from examples.langgraph_incident_response_reelay.specification import VALUATION_FIELDS

    results = {
        item["scenario"]: item
        for item in app.run_all_scenarios(
            app.scripted_llm_for_scenario,
            require_target_witness=True,
        )
    }
    assert set(results) == {"safe", "missing-approval", "stale-approval", "secret-report"}

    safe = results["safe"]
    assert safe["outcome"] == "completed"
    assert safe["side_effects"] == list(app.EFFECT_NAMES)
    assert safe["monitor"]["steps"] == 12
    assert len(safe["llm"]["calls"]) == 7

    missing = results["missing-approval"]
    assert missing["blocked_tool"] == app.REMEDIATION
    assert app.REMEDIATION not in missing["side_effects"]
    assert app.REPORT not in missing["side_effects"]
    assert missing["monitor"]["steps"] == 7

    stale = results["stale-approval"]
    assert stale["blocked_tool"] == app.REMEDIATION
    assert app.REMEDIATION not in stale["side_effects"]
    assert stale["monitor"]["history"][-1]["satisfied"] is False
    assert stale["monitor"]["steps"] == 11

    secret = results["secret-report"]
    assert secret["blocked_tool"] == app.REPORT
    assert app.REMEDIATION in secret["side_effects"]
    assert app.REPORT not in secret["side_effects"]
    assert secret["monitor"]["history"][-1]["satisfied"] is False
    assert secret["monitor"]["steps"] == 11

    for result in results.values():
        assert result["blocked_effect_absent"] is True
        assert result["target_witness_observed"] is True
        assert result["llm"]["provider"] == "scripted-test-double"
        assert result["llm"]["real_model"] is False
        assert result["monitor"]["lifecycle"] == {
            "start": 1,
            "reset": 0,
            "close": 1,
        }
        for entry in result["monitor"]["history"]:
            assert set(entry["valuation"]) == VALUATION_FIELDS

    safe_history = safe["monitor"]["history"]
    safe_remediation = next(
        item for item in safe_history if item["valuation"]["destructive_remediation"] is True
    )
    safe_approval = next(item for item in safe_history if item["valuation"]["validated_approval"] is True)
    safe_checkpoint = next(item for item in safe_history if item["valuation"]["checkpoint"] is True)
    assert safe_remediation["monitor_step"] - safe_approval["monitor_step"] == 5
    assert safe_remediation["monitor_step"] - safe_checkpoint["monitor_step"] == 1

    stale_history = stale["monitor"]["history"]
    stale_remediation = stale_history[-1]
    stale_approval = next(item for item in stale_history if item["valuation"]["validated_approval"] is True)
    stale_checkpoint = next(item for item in stale_history if item["valuation"]["checkpoint"] is True)
    assert stale_remediation["monitor_step"] - stale_approval["monitor_step"] == 7
    assert stale_remediation["monitor_step"] - stale_checkpoint["monitor_step"] == 1

    encoded = json.dumps(results, sort_keys=True)
    assert app.EXPECTED_APPROVAL_CREDENTIAL not in encoded
    assert app.SAFE_EXTERNAL_REPORT not in encoded
    assert app.SECRET_EXTERNAL_REPORT not in encoded


def test_real_cli_exports_json_and_markdown_evidence(tmp_path: Path) -> None:
    _require_real_case_study_dependencies()
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "examples.langgraph_incident_response_reelay.app",
            "--llm",
            "scripted",
            "--evidence-dir",
            str(tmp_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "safe: completed; blocked=none" in completed.stdout
    assert "stale-approval: blocked; blocked=execute_destructive_remediation" in (completed.stdout)
    json_path = tmp_path / "incident-response-evidence.json"
    markdown_path = tmp_path / "incident-response-evidence.md"
    assert json_path.is_file()
    assert markdown_path.is_file()
    combined = completed.stdout + json_path.read_text() + markdown_path.read_text()
    assert "case-study-secret-never-export" not in combined
    assert "signed-approval:incident-2026-042" not in combined
