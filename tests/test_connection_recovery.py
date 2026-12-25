"""
Unit tests for recovering from a failed poll, and for pushed contact state.

These import the real integration, so they need Home Assistant installed
(requirements_dev.txt); without it they are skipped.
"""

# ruff: noqa: D103, SLF001

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.eufy_sdk import api
from custom_components.eufy_sdk import coordinator as coord


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Capture the early-retry timer instead of arming a real one."""
    mock = Mock(return_value=Mock())
    monkeypatch.setattr(coord, "async_call_later", mock)
    return mock


def _coordinator(**client: object) -> coord.EufySdkDataUpdateCoordinator:
    c = object.__new__(coord.EufySdkDataUpdateCoordinator)
    c.hass = Mock()
    c.data = None
    c._fast_retry_unsub = None
    c.async_update_listeners = Mock()
    defaults = {
        "connected": True,
        "auth_status": AsyncMock(return_value={"state": "ok"}),
        "list_devices": AsyncMock(return_value=[{"sn": "A"}]),
        "list_solix_devices": AsyncMock(return_value=[]),
        "reset_connection": AsyncMock(),
    }
    c.config_entry = SimpleNamespace(
        runtime_data=SimpleNamespace(client=SimpleNamespace(**(defaults | client)))
    )
    return c


@pytest.mark.parametrize(
    ("error", "resets"),
    [
        (api.EufySdkApiClientCommunicationError("timed out"), 1),
        (api.EufySdkApiClientError("bridge said no"), 0),
    ],
)
def test_failed_poll_retries_soon_and_resets_only_a_dead_socket(
    later: Mock, error: Exception, resets: int
) -> None:
    c = _coordinator(list_devices=AsyncMock(side_effect=[error, error, [{"sn": "A"}]]))
    client = c.config_entry.runtime_data.client
    for _ in range(2):
        with pytest.raises(UpdateFailed):
            asyncio.run(c._async_update_data())
    later.assert_called_once()  # one pending retry however many polls fail
    assert client.reset_connection.await_count == 2 * resets

    assert asyncio.run(c._async_update_data()) == {"A": {"sn": "A"}}
    later.return_value.assert_called_once_with()  # the good poll cancelled it
    assert c._fast_retry_unsub is None


def test_booting_bridge_is_retried_soon(later: Mock) -> None:
    c = _coordinator(auth_status=AsyncMock(return_value={"state": "pending"}))
    with pytest.raises(UpdateFailed):
        asyncio.run(c._async_update_data())
    later.assert_called_once()


def test_contact_event_applies_at_once_and_tolerates_unknowns() -> None:
    c = _coordinator()
    c.apply_contact_event({"deviceSn": "DOOR", "open": True})  # before first refresh
    c.data = {"DOOR": {"sn": "DOOR"}}
    c.apply_contact_event({"deviceSn": "OTHER", "open": True})
    c.apply_contact_event({"deviceSn": "DOOR"})  # no reading in the event
    c.async_update_listeners.assert_not_called()

    c.apply_contact_event({"deviceSn": "DOOR", "open": True})
    assert c.data["DOOR"]["state"]["contact"] is True
    c.apply_contact_event({"deviceSn": "DOOR", "open": False})
    assert c.data["DOOR"]["state"]["contact"] is False


class _Socket:
    """A WebSocket that delivers nothing until closed."""

    def __init__(self) -> None:
        self.closed = False
        self._done = asyncio.Event()

    def __aiter__(self) -> _Socket:
        return self

    async def __anext__(self) -> object:
        await self._done.wait()
        raise StopAsyncIteration

    async def close(self) -> None:
        self.closed = True
        self._done.set()


def _client(sockets: list[_Socket]) -> api.EufySdkApiClient:
    async def ws_connect(*_a: object, **_k: object) -> _Socket:
        sockets.append(_Socket())
        return sockets[-1]

    return api.EufySdkApiClient("h", 1, SimpleNamespace(ws_connect=ws_connect))


def test_reset_connection_reconnects_on_a_new_socket() -> None:
    async def run() -> None:
        sockets: list[_Socket] = []
        client = _client(sockets)
        await client.connect()
        await client.reset_connection()
        await asyncio.sleep(0.01)
        assert client._ws is sockets[1]
        assert client.connected
        await client.close()

    asyncio.run(run())


def test_old_socket_closing_late_leaves_the_new_one_alone() -> None:
    async def run() -> None:
        sockets: list[_Socket] = []
        client = _client(sockets)
        await client.connect()
        old = sockets[0]
        old.closed = True  # closing, but its receive loop hasn't ended yet
        await client.connect()
        old._done.set()
        await asyncio.sleep(0.01)
        assert client._ws is sockets[1]
        assert len(sockets) == 2  # noqa: PLR2004
        await client.close()

    asyncio.run(run())
