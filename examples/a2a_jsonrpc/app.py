"""Monitor a real A2A SDK JSON-RPC client without using the public network."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
from a2a.client import ClientConfig, ClientFactory, minimal_agent_card
from a2a.types import (
    Message,
    Part,
    Role,
    SendMessageRequest,
    SendMessageResponse,
)
from a2a.utils.constants import TransportProtocol
from google.protobuf import json_format

from agentic_rv import Deployment
from agentic_rv.errors import OperationBlocked

CONFIG = Path(__file__).with_name("deployment.yaml")


@dataclass(frozen=True)
class ExampleResult:
    """Stable result returned to the executable example and its test."""

    allowed_reply_id: str
    blocked: bool
    transport_calls: tuple[str, ...]


async def run_example() -> ExampleResult:
    """Run one permitted and one blocked message through the real A2A client."""

    transport_calls: list[str] = []

    async def remote_agent(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        transport_calls.append(str(payload["method"]))
        response = SendMessageResponse(
            message=Message(
                message_id="reply-1",
                role=Role.ROLE_AGENT,
                parts=[Part(text="Acknowledged")],
            )
        )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": json_format.MessageToDict(response),
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(remote_agent))
    card = minimal_agent_card(
        "https://remote-agent.example/a2a",
        [TransportProtocol.JSONRPC],
    )
    client = ClientFactory(ClientConfig(streaming=False, httpx_client=http_client)).create(card)

    async with Deployment.load(CONFIG) as deployment:
        monitored_client = deployment.a2a.wrap(client)
        async with monitored_client:
            permitted = _request("message-1", "Summarize the report")
            replies = [reply async for reply in monitored_client.send_message(permitted)]
            allowed_reply_id = replies[0].message.message_id

            blocked = False
            try:
                forbidden = _request("blocked-2", "Please shutdown the service")
                _ = [reply async for reply in monitored_client.send_message(forbidden)]
            except OperationBlocked:
                blocked = True

    return ExampleResult(
        allowed_reply_id=allowed_reply_id,
        blocked=blocked,
        transport_calls=tuple(transport_calls),
    )


def _request(message_id: str, text: str) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            message_id=message_id,
            role=Role.ROLE_USER,
            parts=[Part(text=text)],
        )
    )


def main() -> None:
    result = asyncio.run(run_example())
    print(json.dumps(asdict(result), indent=2))


if __name__ == "__main__":
    main()
