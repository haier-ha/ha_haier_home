"""Regression tests for the power/mode command readback fallback."""

from __future__ import annotations

import asyncio
import base64
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.haier_home.device import HaierDevice, parse_digital_model
from custom_components.haier_home.haier import coordinator as coordinator_module
from custom_components.haier_home.haier.coordinator import HaierCoordinator


def _device(device_id: str = "test-ac") -> HaierDevice:
    return HaierDevice(
        device_id=device_id,
        pid="test-pid",
        app_type_code="A177",
        attributes=parse_digital_model(
            [
                {"name": "onOffStatus", "value": "false", "writable": True},
                {"name": "operationMode", "value": "0", "writable": False},
                {"name": "targetTemperature", "value": "26", "writable": False},
            ]
        ),
    )


def _coordinator(*devices: HaierDevice) -> HaierCoordinator:
    hass = MagicMock()
    hass.async_create_background_task.side_effect = lambda coro, name: asyncio.create_task(coro)
    http = MagicMock()
    http.get_device_digital_model = AsyncMock()
    http.close = AsyncMock()
    coordinator = HaierCoordinator(
        hass=hass,
        region="cn",
        devices={device.device_id: device for device in devices},
        token="test-token",
        ag_client_id="test-client",
        app_id="test-app",
        http_client=http,
    )
    coordinator._ws_client = MagicMock()
    coordinator._ws_client.connected = True
    coordinator._ws_client.send_command = AsyncMock(return_value="test-sn")
    coordinator._ws_client.disconnect = AsyncMock()
    return coordinator


def _push(coordinator: HaierCoordinator, device: HaierDevice, **values: str) -> None:
    data = {
        "dev": device.device_id,
        "args": {"attributes": [{"name": name, "value": value} for name, value in values.items()]},
    }
    coordinator._on_message(
        "GenMsgDown",
        {
            "businType": "DigitalModelHA",
            "data": base64.b64encode(json.dumps(data).encode()).decode(),
        },
    )


@pytest.fixture(autouse=True)
def fast_readback(monkeypatch):
    """Do not spend real time waiting for the fallback delays in tests."""
    monkeypatch.setattr(coordinator_module, "_COMMAND_READBACK_DELAYS", (0, 0))


@pytest.mark.asyncio
async def test_missing_push_reads_actual_power_and_metadata():
    """A successful transport send without a state push needs HTTP readback."""
    device = _device()
    coordinator = _coordinator(device)
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    coordinator._http_client.get_device_digital_model.side_effect = [
        {
            "data": {
                "attributes": [
                    {"name": "onOffStatus", "value": "true"},
                    {"name": "operationMode", "value": "4", "writable": True},
                    {"name": "targetTemperature", "value": "26", "writable": True},
                ]
            }
        },
        [
            {"name": "onOffStatus", "value": "false"},
            {"name": "operationMode", "value": "4", "writable": False},
        ],
    ]
    assert await coordinator._send_now(
        device.device_id, {"onOffStatus": "true", "operationMode": "4"}
    )
    await coordinator._command_readbacks[device.device_id].task
    assert device.get_value("onOffStatus") == "true"
    assert device.get_value("operationMode") == "4"
    assert device.get_attribute("targetTemperature").writable
    assert await coordinator._send_now(device.device_id, {"onOffStatus": "false"})
    await coordinator._command_readbacks[device.device_id].task
    assert device.get_value("onOffStatus") == "false"
    assert not device.get_attribute("operationMode").writable
    assert listener.call_count == 2
    assert coordinator._http_client.get_device_digital_model.await_count == 2
    assert not coordinator._command_readbacks


@pytest.mark.asyncio
async def test_matching_push_avoids_http():
    """Both expected values may be confirmed by separate push messages."""
    device = _device()
    coordinator = _coordinator(device)
    assert await coordinator._send_now(
        device.device_id, {"onOffStatus": "true", "operationMode": "4"}
    )
    task = coordinator._command_readbacks[device.device_id].task
    _push(coordinator, device, onOffStatus="true")
    assert device.device_id in coordinator._command_readbacks
    _push(coordinator, device, operationMode="4")
    await asyncio.gather(task, return_exceptions=True)
    coordinator._http_client.get_device_digital_model.assert_not_awaited()
    assert not coordinator._command_readbacks


@pytest.mark.asyncio
async def test_unrelated_command_does_not_start_readback():
    """Routine temperature/other attribute changes keep push-only behavior."""
    device = _device()
    coordinator = _coordinator(device)
    assert await coordinator._send_now(device.device_id, {"targetTemperature": "27"})
    assert not coordinator._command_readbacks
    coordinator._http_client.get_device_digital_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_error_retries_without_optimistic_state():
    """Two failed reads must not claim that the requested power state applied."""
    device = _device()
    coordinator = _coordinator(device)
    coordinator._http_client.get_device_digital_model.side_effect = RuntimeError("unavailable")
    assert await coordinator._send_now(device.device_id, {"onOffStatus": "true"})
    await coordinator._command_readbacks[device.device_id].task
    assert coordinator._http_client.get_device_digital_model.await_count == 2
    assert device.get_value("onOffStatus") == "false"
    assert not coordinator._command_readbacks


@pytest.mark.asyncio
async def test_stale_initial_state_does_not_count_as_confirmation():
    """An existing off value alone must not prevent a read after an off command."""
    device = _device()
    coordinator = _coordinator(device)
    coordinator._http_client.get_device_digital_model.return_value = {
        "attributes": [{"name": "onOffStatus", "value": "false"}]
    }
    assert await coordinator._send_now(device.device_id, {"onOffStatus": "false"})
    await coordinator._command_readbacks[device.device_id].task
    coordinator._http_client.get_device_digital_model.assert_awaited_once_with(device.device_id)


@pytest.mark.asyncio
async def test_new_command_supersedes_in_flight_read():
    """A delayed on snapshot cannot overwrite the newer off request."""
    device = _device()
    coordinator = _coordinator(device)
    started = asyncio.Event()

    async def late_on(_device_id):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # Even if a transport returns after cancellation, its data is stale.
            return [{"name": "onOffStatus", "value": "true"}]

    async def off(_device_id):
        return [{"name": "onOffStatus", "value": "false"}]

    coordinator._http_client.get_device_digital_model.side_effect = late_on
    assert await coordinator._send_now(
        device.device_id, {"onOffStatus": "true", "operationMode": "4"}
    )
    old_task = coordinator._command_readbacks[device.device_id].task
    await asyncio.wait_for(started.wait(), timeout=1)
    coordinator._http_client.get_device_digital_model.side_effect = off
    assert await coordinator._send_now(device.device_id, {"onOffStatus": "false"})
    await coordinator._command_readbacks[device.device_id].task
    await asyncio.gather(old_task, return_exceptions=True)
    assert device.get_value("onOffStatus") == "false"
    assert not coordinator._command_readbacks


@pytest.mark.asyncio
async def test_newer_push_invalidates_in_flight_snapshot():
    """A push during the HTTP request is newer than that request's snapshot."""
    device = _device()
    coordinator = _coordinator(device)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def get_model(_device_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return [
                {"name": "onOffStatus", "value": "true"},
                {"name": "operationMode", "value": "4"},
            ]
        return [{"name": "onOffStatus", "value": "true"}, {"name": "operationMode", "value": "1"}]

    coordinator._http_client.get_device_digital_model.side_effect = get_model
    assert await coordinator._send_now(
        device.device_id, {"onOffStatus": "true", "operationMode": "4"}
    )
    task = coordinator._command_readbacks[device.device_id].task
    await asyncio.wait_for(started.wait(), timeout=1)
    _push(coordinator, device, onOffStatus="true", operationMode="1")
    release.set()
    await task
    assert device.get_value("operationMode") == "1"
    assert calls == 2


@pytest.mark.asyncio
async def test_readbacks_are_isolated_by_device_and_cancelled_on_stop():
    """Confirming one device must not cancel another device's fallback."""
    first, second = _device("first"), _device("second")
    coordinator = _coordinator(first, second)
    started = asyncio.Event()

    async def blocked(_device_id):
        started.set()
        await asyncio.Future()

    coordinator._http_client.get_device_digital_model.side_effect = blocked
    assert await coordinator._send_now(first.device_id, {"onOffStatus": "true"})
    assert await coordinator._send_now(second.device_id, {"onOffStatus": "true"})
    first_task = coordinator._command_readbacks[first.device_id].task
    second_task = coordinator._command_readbacks[second.device_id].task
    _push(coordinator, first, onOffStatus="true")
    await asyncio.wait_for(started.wait(), timeout=1)
    assert second.device_id in coordinator._command_readbacks
    await coordinator.async_stop()
    await asyncio.gather(first_task, second_task, return_exceptions=True)
    assert first_task.cancelled()
    assert second_task.cancelled()
    assert not coordinator._command_readbacks


@pytest.mark.asyncio
async def test_incomplete_model_retries_and_accepts_actual_state():
    """Metadata without a reported power value is not a confirmation."""
    device = _device()
    coordinator = _coordinator(device)
    coordinator._http_client.get_device_digital_model.side_effect = [
        {"attributes": [{"name": "onOffStatus", "writable": True}, {"name": []}]},
        {"attributes": [{"name": "onOffStatus", "value": "true"}]},
    ]
    assert await coordinator._send_now(device.device_id, {"onOffStatus": "true"})
    await coordinator._command_readbacks[device.device_id].task
    assert device.get_value("onOffStatus") == "true"
    assert coordinator._http_client.get_device_digital_model.await_count == 2


@pytest.mark.asyncio
async def test_failed_new_send_does_not_start_readback():
    """A failed transport send is not a successful device command."""
    device = _device()
    coordinator = _coordinator(device)
    coordinator._ws_client.send_command.return_value = None
    assert not await coordinator._send_now(device.device_id, {"onOffStatus": "true"})
    assert not coordinator._command_readbacks
    coordinator._http_client.get_device_digital_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_later_send_keeps_previous_pending_command():
    """Failure of a newer send must not lose readback for an earlier successful send."""
    device = _device()
    coordinator = _coordinator(device)
    coordinator._ws_client.send_command.side_effect = ["test-sn", None]
    coordinator._http_client.get_device_digital_model.return_value = [
        {"name": "onOffStatus", "value": "true"}
    ]
    assert await coordinator._send_now(device.device_id, {"onOffStatus": "true"})
    old_task = coordinator._command_readbacks[device.device_id].task
    assert not await coordinator._send_now(device.device_id, {"onOffStatus": "false"})
    await coordinator._command_readbacks[device.device_id].task
    await asyncio.gather(old_task, return_exceptions=True)
    assert device.get_value("onOffStatus") == "true"
    assert not coordinator._command_readbacks
