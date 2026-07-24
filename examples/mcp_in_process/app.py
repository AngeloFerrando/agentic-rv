"""Run a real MCP client/server exchange through Agentic-RV.

No network socket or subprocess is used. The official MCP ``ClientSession`` and
low-level ``Server`` exchange protocol messages over the official in-memory
transport streams.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import anyio
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import TextContent

from agentic_rv import Deployment
from agentic_rv.adapters.mcp import MCPAdapter
from agentic_rv.errors import OperationBlocked
from examples.mcp_in_process.mcp_server import create_server

CONFIG = Path(__file__).with_name("deployment.yaml")


@dataclass(frozen=True, slots=True)
class DemoResult:
    """Stable, testable summary printed by the example."""

    server_name: str
    advertised_tools: tuple[str, ...]
    allowed_result: str
    blocked_before_server: bool
    server_executed_calls: tuple[str, ...]
    runtime_decisions: int


async def run_demo(config_path: Path = CONFIG) -> DemoResult:
    """Run one allowed and one blocked call against the real MCP server."""

    executed_calls: list[str] = []
    server = create_server(executed_calls)

    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                server.run,
                server_read,
                server_write,
                server.create_initialization_options(),
            )
            try:
                async with (
                    ClientSession(
                        read_stream=client_read,
                        write_stream=client_write,
                    ) as session,
                    Deployment.load(config_path) as deployment,
                ):
                    adapter = deployment.mcp
                    if not isinstance(adapter, MCPAdapter):
                        raise RuntimeError("the MCP adapter must be enabled")
                    monitored_session = adapter.wrap_session(session)

                    initialization = await monitored_session.initialize()
                    tools = await monitored_session.list_tools()

                    allowed = await monitored_session.call_tool(
                        "echo",
                        {"text": "runtime verification is active"},
                    )
                    allowed_text = _first_text(allowed.content)

                    blocked = False
                    try:
                        await monitored_session.call_tool(
                            "delete_records",
                            {"collection": "research-results"},
                        )
                    except OperationBlocked:
                        blocked = True

                    await deployment.runtime.flush()
                    stats = await deployment.runtime.stats()
                    return DemoResult(
                        server_name=initialization.serverInfo.name,
                        advertised_tools=tuple(tool.name for tool in tools.tools),
                        allowed_result=allowed_text,
                        blocked_before_server=blocked and "delete_records" not in executed_calls,
                        server_executed_calls=tuple(executed_calls),
                        runtime_decisions=stats["decisions"],
                    )
            finally:
                task_group.cancel_scope.cancel()


def _first_text(content: list[object]) -> str:
    for block in content:
        if isinstance(block, TextContent):
            return block.text
    raise RuntimeError("the echo tool did not return text content")


def main() -> None:
    result = asyncio.run(run_demo())
    print(json.dumps(asdict(result), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
