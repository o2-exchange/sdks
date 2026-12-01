"""Lifecycle stream delivery when the connection closes."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from o2_sdk.config import Network, get_config
from o2_sdk.websocket import ConnectionState, O2WebSocket


async def _started_lifecycle(ws: O2WebSocket):
    """Open a lifecycle stream and wait until its queue is registered."""
    events = ws.stream_lifecycle()
    first = asyncio.create_task(anext(events))
    while "lifecycle" not in ws._subscriber_queues:
        await asyncio.sleep(0)
    return events, first


async def test_closed_reaches_a_consumer_busy_when_disconnect_runs():
    ws = O2WebSocket(get_config(Network.TESTNET))
    ws._should_run = True
    events, first = await _started_lifecycle(ws)

    ws._emit_lifecycle(ConnectionState.RECONNECTED, attempt=1)
    assert (await asyncio.wait_for(first, timeout=2)).state is ConnectionState.RECONNECTED

    # The consumer is still handling RECONNECTED (e.g. re-syncing from REST)
    # and is not waiting on the stream when the client disconnects.
    await ws.disconnect()

    closed = await asyncio.wait_for(anext(events), timeout=2)
    assert closed.state is ConnectionState.CLOSED
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(events), timeout=2)


async def test_closed_reaches_a_busy_consumer_when_reconnects_are_exhausted(monkeypatch):
    ws = O2WebSocket(get_config(Network.TESTNET), max_reconnect_attempts=1)
    ws._should_run = True
    ws._reconnect_delay = 0
    monkeypatch.setattr(
        "o2_sdk.websocket.websockets.connect", AsyncMock(side_effect=OSError("refused"))
    )
    events, first = await _started_lifecycle(ws)

    # The consumer receives DISCONNECTED and is busy while the reconnect
    # attempts run out.
    reconnect = asyncio.create_task(ws._reconnect())
    assert (await asyncio.wait_for(first, timeout=2)).state is ConnectionState.DISCONNECTED
    await asyncio.wait_for(reconnect, timeout=2)

    rest = [event.state async for event in events]
    assert rest == [ConnectionState.RECONNECTING, ConnectionState.CLOSED]
