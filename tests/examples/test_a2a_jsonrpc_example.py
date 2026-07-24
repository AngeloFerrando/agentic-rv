from __future__ import annotations

import asyncio
import importlib
import importlib.util

import pytest


@pytest.mark.skipif(
    importlib.util.find_spec("a2a") is None,
    reason="optional A2A SDK is not installed",
)
def test_real_a2a_jsonrpc_example_allows_and_blocks_before_dispatch() -> None:
    example = importlib.import_module("examples.a2a_jsonrpc.app")

    result = asyncio.run(example.run_example())

    assert result.allowed_reply_id == "reply-1"
    assert result.blocked
    assert result.transport_calls == ("SendMessage",)
