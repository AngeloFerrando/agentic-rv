from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("mcp") is None,
    reason="optional mcp SDK is not installed",
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_DIR = PROJECT_ROOT / "examples" / "mcp_in_process"


async def test_real_mcp_session_allows_echo_and_blocks_delete_before_server() -> None:
    from examples.mcp_in_process.app import run_demo

    result = await run_demo()

    assert result.server_name == "agentic-rv-example"
    assert result.advertised_tools == ("echo", "delete_records")
    assert result.allowed_result == "runtime verification is active"
    assert result.blocked_before_server is True
    assert result.server_executed_calls == ("echo",)
    assert result.runtime_decisions == 3


def test_example_deployment_validates_with_the_real_mcp_extra() -> None:
    from agentic_rv import Deployment

    report = Deployment.load(EXAMPLE_DIR / "deployment.yaml").validate()

    assert report.monitor_ids == ("mcp-tool-policy",)
    assert report.enabled_adapters == ("mcp",)
    assert report.resolved_imports == (
        "examples.mcp_in_process.monitor:create_tool_monitor",
        "agentic_rv.adapters.mcp:MCPAdapter",
    )
