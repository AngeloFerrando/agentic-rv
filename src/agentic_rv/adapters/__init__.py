"""Built-in system and protocol adapters."""

from agentic_rv.adapters.a2a import (
    A2AAdapter,
    A2AClientInterceptor,
    A2AClientProxy,
    A2AInterceptor,
)
from agentic_rv.adapters.base import BaseAdapter
from agentic_rv.adapters.langgraph import (
    LangGraphAdapter,
    LangGraphCallbackHandler,
    LangGraphGraphProxy,
)
from agentic_rv.adapters.mcp import MCPAdapter, MCPClientSessionProxy

__all__ = [
    "A2AAdapter",
    "A2AClientInterceptor",
    "A2AClientProxy",
    "A2AInterceptor",
    "BaseAdapter",
    "LangGraphAdapter",
    "LangGraphCallbackHandler",
    "LangGraphGraphProxy",
    "MCPAdapter",
    "MCPClientSessionProxy",
]
