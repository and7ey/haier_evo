"""#136: a fan speed sent after reconnect overlaps a lost turn-on group."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.haier_evo import const as C

from .conftest import MAC_1, load_fixture, status_url
from .test_ac_app_features import device_of, eid, s2sf_entry  # noqa: F401
from .test_reliability import _next_sent
from .test_websocket import status_message

pytestmark = pytest.mark.usefixtures("s2sf_entry")


def _values(message):
    return {(c["commandName"], c["value"]) for c in message["commands"]}


def _ack(ws, message):
    ws.feed({"event": "command_response", "macAddress": MAC_1, "trace": message["trace"], "errNo": 0})


@pytest.fixture
async def lost_turn_on(hass, ws_factory, monkeypatch):
    """The AS25S2SF2FA fixture also keeps REST at off until the retry."""
    monkeypatch.setattr(C, "WS_COMMAND_WAIT", 0.2)
    monkeypatch.setattr(C, "WS_ACK_TIMEOUT", 0.45)
    entity_id = eid(hass, "climate")
    first = ws_factory.current
    task = hass.async_create_task(hass.services.async_call(
        "climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": "fan_only"}, blocking=True
    ))
    original = await _next_sent(first, 1)
    assert {("21", "1"), ("2", "6"), ("4", "3"), ("17", "0"), ("18", "0")} <= _values(original)
    first.server_close()
    second = await ws_factory.wait_for(2)
    second.feed(status_message({"21": "0", "2": "6", "4": "2"}))
    assert not task.done()
    await task
    assert hass.states.get(entity_id).state == "off"
    return entity_id


async def test_fan_speed_does_not_cancel_lost_turn_on(hass, config_entry, ws_factory, lost_turn_on):
    ws = ws_factory.current
    task = hass.async_create_task(hass.services.async_call(
        "climate", "set_fan_mode", {"entity_id": lost_turn_on, "fan_mode": "medium"}, blocking=True
    ))
    speed = await _next_sent(ws, 1)
    assert _values(speed) == {("4", "2"), ("17", "0"), ("18", "0")}
    _ack(ws, speed)
    await task

    retry = await _next_sent(ws, 2)
    original = ws_factory.sockets[0].sent[0]
    assert retry == {**original, "commands": [
        {**cmd, "value": "2"} if cmd["commandName"] == "4" else cmd for cmd in original["commands"]
    ]}
    _ack(ws, retry)
    ws.feed(status_message({"21": "1", "2": "6", "4": "2"}))
    await asyncio.sleep(C.WS_ACK_TIMEOUT + 0.05)
    await hass.async_block_till_done()
    assert sum(len(s.sent) for s in ws_factory.sockets) == 3
    assert config_entry.runtime_data.lost_commands == 0
    state = hass.states.get(lost_turn_on)
    assert state.state == "fan_only"
    assert state.attributes["fan_mode"] == "medium"


async def test_explicit_off_cancels_lost_turn_on(hass, ws_factory, lost_turn_on):
    ws = ws_factory.current
    task = hass.async_create_task(hass.services.async_call(
        "climate", "turn_off", {"entity_id": lost_turn_on}, blocking=True
    ))
    off = await _next_sent(ws, 1)
    assert ("21", "0") in _values(off)
    _ack(ws, off)
    await task
    await asyncio.sleep(C.WS_ACK_TIMEOUT + 0.05)
    await hass.async_block_till_done()
    assert sum(len(s.sent) for s in ws_factory.sockets) == 2
    assert hass.states.get(lost_turn_on).state == "off"


@pytest.mark.parametrize("ack_before_retry", [True, False])
async def test_ack_after_off_report_reads_actual_power(
    hass, aioclient_mock, ws_factory, lost_turn_on, ack_before_retry
):
    """The ACK may arrive late or on retry. Only REST reports the actual turn-on."""
    snapshot = load_fixture("status_as25s2sf2fa.json")
    for attr in snapshot["attributes"]:
        if attr["name"] in ("21", "2"):
            attr["currentValue"] = {"21": "1", "2": "6"}[attr["name"]]
    aioclient_mock.clear_requests()
    aioclient_mock.get(status_url(MAC_1), json=snapshot)
    ws = ws_factory.current
    original = ws_factory.sockets[0].sent[0]
    if not ack_before_retry:
        retry = await _next_sent(ws, 1)
        assert retry["trace"] == original["trace"]
    _ack(ws, original)
    async with asyncio.timeout(3):
        while hass.states.get(lost_turn_on).state != "fan_only":
            await asyncio.sleep(0.01)
    assert len(ws.sent) == (0 if ack_before_retry else 1)
    assert sum(status_url(MAC_1) in str(c[1]) for c in aioclient_mock.mock_calls) == 1


async def test_off_during_turn_on_wait_wins(hass, config_entry, ws_factory, monkeypatch):
    """A concurrent OFF can finish before the first service call times out."""
    monkeypatch.setattr(C, "WS_COMMAND_WAIT", 0.25)
    monkeypatch.setattr(C, "WS_ACK_TIMEOUT", 0.4)
    device = device_of(config_entry)
    ws = ws_factory.current
    start = hass.async_create_task(device.switch_on("fan_only"))
    await _next_sent(ws, 1)
    stop = hass.async_create_task(device.switch_off())
    _ack(ws, await _next_sent(ws, 2))
    await stop
    await start
    await asyncio.sleep(C.WS_ACK_TIMEOUT)
    assert device.status == 0
    assert device._raw["21"] == "0"
    assert sum(len(s.sent) for s in ws_factory.sockets) == 2


async def test_conflicting_cleaning_is_not_merged_into_turn_on(config_entry):
    haier = config_entry.runtime_data
    power = {"macAddress": MAC_1, "commands": [
        {"commandName": "21", "value": "1"}, {"commandName": "4", "value": "3"},
        {"commandName": "6", "value": "0"},
    ]}
    haier._count_sent("power", power)
    for code, value in (("4", "2"), ("6", "1")):
        haier._count_sent(code, {"macAddress": MAC_1, "commands": [{"commandName": code, "value": value}]})
    assert haier._retry_payload("power", power) is None


async def test_reported_turn_on_without_ack_is_not_repeated(hass, ws_factory, lost_turn_on):
    ws = ws_factory.current
    original = ws_factory.sockets[0].sent[0]
    ws.feed(status_message(dict(_values(original))))
    await asyncio.sleep(C.WS_ACK_TIMEOUT + 0.05)
    await hass.async_block_till_done()
    assert not ws.sent
    assert hass.states.get(lost_turn_on).state == "fan_only"


@pytest.mark.parametrize("event", ["off", "ack"])
async def test_retry_rechecks_after_wait_for_socket(config_entry, ws_factory, monkeypatch, event):
    """The watchdog decided to retry before the socket was ready."""
    haier = config_entry.runtime_data
    ws = ws_factory.current
    payload = {"trace": "on", "macAddress": MAC_1, "commands": [{"commandName": "21", "value": "1"}]}
    haier._pending["on"] = payload
    haier._count_sent("on", payload)

    async def connected(wait):
        if event == "off":
            haier._count_sent("off", {"macAddress": MAC_1, "commands": [{"commandName": "21", "value": "0"}]})
        else:
            haier._handle_ack({"macAddress": MAC_1, "trace": "on", "errNo": 0})
        return ws

    monkeypatch.setattr(haier, "_async_wait_connected", connected)
    await haier.async_send(payload, retry=True)
    assert not ws.sent
    assert not haier._pending
