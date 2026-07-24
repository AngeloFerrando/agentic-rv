"""A real low-level MCP server used by the in-process example."""

from __future__ import annotations

from typing import Any

import mcp.types as types
from mcp.server import Server


def create_server(executed_calls: list[str]) -> Server[Any]:
    """Create an official MCP server and record tools that reach it."""

    server: Server[Any] = Server(
        "agentic-rv-example",
        version="1.0.0",
        instructions="A deterministic in-process server for Agentic-RV.",
    )

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="echo",
                description="Return the supplied text.",
                inputSchema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                    "additionalProperties": False,
                },
            ),
            types.Tool(
                name="delete_records",
                description="A deliberately sensitive example operation.",
                inputSchema={
                    "type": "object",
                    "properties": {"collection": {"type": "string"}},
                    "required": ["collection"],
                    "additionalProperties": False,
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(
        name: str,
        arguments: dict[str, Any],
    ) -> list[types.TextContent]:
        executed_calls.append(name)
        if name == "echo":
            return [
                types.TextContent(
                    type="text",
                    text=str(arguments["text"]),
                )
            ]
        if name == "delete_records":
            return [
                types.TextContent(
                    type="text",
                    text=f"deleted {arguments['collection']}",
                )
            ]
        raise ValueError(f"unknown tool: {name}")

    return server
