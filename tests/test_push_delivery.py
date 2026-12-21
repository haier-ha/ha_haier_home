"""Exercise the complete inbound path without a cloud connection."""

import base64
import gzip
import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.haier_home.device import HaierDevice, parse_digital_model
from custom_components.haier_home.haier.coordinator import HaierCoordinator
from custom_components.haier_home.haier.websocket_client import HaierWebSocketClient


@pytest.mark.parametrize("case", ["text", "binary", "bad_shape", "bad_ack", "bad_bytes"])
async def test_push_delivery(case):
    """A malformed frame must not prevent the next device update."""
    device = HaierDevice(
        device_id="ac",
        pid="pid",
        app_type_code="A177",
        attributes=parse_digital_model([{"name": "onOffStatus", "value": "false"}]),
    )
    coordinator = HaierCoordinator(
        hass=MagicMock(),
        region="cn",
        devices={"ac": device},
        token="test",
        ag_client_id="test",
        app_id="test",
    )
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    client = HaierWebSocketClient(
        token_provider=lambda: "test",
        app_id="test",
        message_callback=coordinator._on_message,
        disconnect_callback=MagicMock(),
        hass=MagicMock(),
    )
    args = {"attributes": [{"name": "onOffStatus", "value": "true"}]}
    inner = {
        "dev": "ac",
        "args": base64.b64encode(gzip.compress(json.dumps(args).encode())).decode(),
    }
    content = {
        "businType": "DigitalModelHA",
        "data": base64.b64encode(json.dumps(inner).encode()).decode(),
    }
    frame = json.dumps({"topic": "GenMsgDown", "content": content})
    kind = aiohttp.WSMsgType
    frames = {
        "bad_shape": [aiohttp.WSMessage(kind.TEXT, "[]", "")],
        "bad_ack": [aiohttp.WSMessage(kind.TEXT, '{"topic":"HeartBeatAck","content":null}', "")],
        "bad_bytes": [aiohttp.WSMessage(kind.BINARY, b"\xff", "")],
    }.get(case, [])
    if case == "binary":
        frames.append(aiohttp.WSMessage(kind.BINARY, frame.encode(), ""))
    else:
        frames.append(aiohttp.WSMessage(kind.TEXT, frame, ""))
    frames.append(aiohttp.WSMessage(kind.CLOSE, 1000, ""))
    client._ws = MagicMock()
    client._ws.receive = AsyncMock(side_effect=frames)
    client._connected = True
    await client._listen_for_messages()
    assert device.get_value("onOffStatus") == "true"
    listener.assert_called_once_with()
