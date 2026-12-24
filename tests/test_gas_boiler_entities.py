"""TechLine and GreenLine sensors and setpoint services through Home Assistant."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from custom_components.haier_evo import const as C  # noqa: N812

from .conftest import load_fixture
from .test_devices import eid, start, stop

DUMP = load_fixture("gb_dump.json")
MAC = DUMP["devices"][0]["device_id"]
PREFIX = f"{MAC}_TechLine S 1.24TW"
GREENLINE = load_fixture("gb_greenline_dump.json")
GREENLINE_MAC = GREENLINE["devices"][0]["device_id"]
GREENLINE_PREFIX = f"{GREENLINE_MAC}_GreenLine 1.30 TiW"


@pytest.mark.parametrize(("dump", "prefix", "circuits"), [
    (DUMP, PREFIX, [
        ("ch", 59, 49, (35, 75), "7", 50),
        ("dhw", 53.5, 50, (35, 60), "16", 52),
    ]),
    (GREENLINE, GREENLINE_PREFIX, [
        ("ch", 60, 60, (35, 75), "3", 61),
        ("dhw", 59.5, 55, (35, 70), "5", 65),
    ]),
])
async def test_boiler_circuits_use_separate_measurements_and_setpoints(
    hass, aioclient_mock, ws_factory, dump, prefix, circuits,
):
    entry = await start(hass, aioclient_mock, ws_factory, dump)
    try:
        ws = ws_factory.current
        mac = dump["devices"][0]["device_id"]
        (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        assert (C.DOMAIN, mac) in device.identifiers
        assert device.model == dump["devices"][0]["backend_data"]["smartDeviceControl"]["info"]["model"]
        for circuit, measured, target, limits, code, new in circuits:
            sensor = hass.states.get(eid(hass, "sensor", f"{prefix}_{circuit}_temperature"))
            assert float(sensor.state) == measured
            assert sensor.attributes["state_class"] == "measurement"
            assert sensor.attributes["unit_of_measurement"] == UnitOfTemperature.CELSIUS

            entity_id = eid(hass, "number", f"{prefix}_{circuit}_setpoint")
            number = hass.states.get(entity_id)
            assert float(number.state) == target
            assert (number.attributes["min"], number.attributes["max"]) == limits
            assert number.attributes["step"] == 1
            await hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": new}, blocking=True)
            assert ws.sent[-1]["macAddress"] == mac
            assert ws.sent[-1]["command"] == {"commandName": code, "value": str(new)}
    finally:
        await stop(hass, entry)


async def test_techline_burner_and_disabled_hot_water_from_issue_133(hass, aioclient_mock, ws_factory):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        ws = ws_factory.current
        modulation = eid(hass, "sensor", f"{PREFIX}_burner_modulation")
        flame = eid(hass, "binary_sensor", f"{PREFIX}_flame")
        initial = hass.states.get(modulation)
        assert float(initial.state) == 0
        assert initial.attributes["unit_of_measurement"] == "%"
        assert initial.attributes["state_class"] == "measurement"
        assert hass.states.get(flame).state == "off"

        # The second owner's Evo screen shows a blue flame at 34% and DHW off.
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [
            {"properties": {"31": "34", "107": "1", "5": "65", "7": "65", "100": "1",
                            "156": "0", "15": "-0.50", "16": "60", "162": "0"}},
        ]}})
        await hass.async_block_till_done()
        assert float(hass.states.get(modulation).state) == 34
        assert hass.states.get(flame).state == "on"
        assert float(hass.states.get(eid(hass, "sensor", f"{PREFIX}_ch_temperature")).state) == 65
        assert float(hass.states.get(eid(hass, "number", f"{PREFIX}_ch_setpoint")).state) == 65
        assert hass.states.get(eid(hass, "sensor", f"{PREFIX}_dhw_temperature")).state == STATE_UNKNOWN
        assert hass.states.get(eid(hass, "number", f"{PREFIX}_dhw_setpoint")).state == STATE_UNAVAILABLE

        # Separate pushes can arrive in either order. Never infer one reading from the other.
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [{"properties": {"107": "0"}}]}})
        await hass.async_block_till_done()
        assert hass.states.get(flame).state == "off"
        assert float(hass.states.get(modulation).state) == 34
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [{"properties": {"31": "0"}}]}})
        await hass.async_block_till_done()
        assert float(hass.states.get(modulation).state) == 0
        assert ws.sent == []
    finally:
        await stop(hass, entry)


async def test_boilers_in_one_account_keep_their_own_attribute_codes(hass, aioclient_mock, ws_factory):
    account = deepcopy(DUMP)
    account["devices"].extend(GREENLINE["devices"])
    account["backend_data"]["presentation"]["layout"]["scrollContainer"].extend(
        GREENLINE["backend_data"]["presentation"]["layout"]["scrollContainer"]
    )
    entry = await start(hass, aioclient_mock, ws_factory, account)
    try:
        ws = ws_factory.current
        flame = eid(hass, "binary_sensor", f"{GREENLINE_PREFIX}_flame")
        connected = eid(hass, "binary_sensor", f"{GREENLINE_PREFIX}_connected")
        assert hass.states.get(flame).state == "on"
        assert hass.states.get(connected).state == "on"
        assert eid(hass, "sensor", f"{GREENLINE_PREFIX}_burner_modulation") is None
        # Code 5 measures heating water on TechLine but sets the tank target on GreenLine.
        ws.feed({"event": "status", "macAddress": GREENLINE_MAC, "payload": {"statuses": [
            {"properties": {"0": "61.5", "5": "57", "53": "0"}},
        ]}})
        await hass.async_block_till_done()
        assert hass.states.get(flame).state == "off"
        assert float(hass.states.get(eid(hass, "sensor", f"{GREENLINE_PREFIX}_ch_temperature")).state) == 61.5
        assert float(hass.states.get(eid(hass, "number", f"{GREENLINE_PREFIX}_dhw_setpoint")).state) == 57
        assert float(hass.states.get(eid(hass, "sensor", f"{PREFIX}_ch_temperature")).state) == 59

        # A later snapshot in #133 has 55 on the heating setpoint and 50 on the tank thermometer.
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [
            {"properties": {"5": "40", "7": "55", "15": "50", "16": "50"}},
        ]}})
        await hass.async_block_till_done()
        for platform, suffix, expected in (
            ("sensor", "ch_temperature", 40), ("sensor", "dhw_temperature", 50),
            ("number", "ch_setpoint", 55), ("number", "dhw_setpoint", 50),
        ):
            assert float(hass.states.get(eid(hass, platform, f"{PREFIX}_{suffix}")).state) == expected
        assert float(hass.states.get(eid(hass, "number", f"{GREENLINE_PREFIX}_dhw_setpoint")).state) == 57
        ws.feed({"event": "deviceStatusEvent", "macAddress": GREENLINE_MAC, "payload": {"status": "OFFLINE"}})
        await hass.async_block_till_done()
        assert hass.states.get(connected).state == "off"
        assert hass.states.get(eid(hass, "binary_sensor", f"{PREFIX}_connected")).state == "on"
        assert ws.sent == []
    finally:
        await stop(hass, entry)


async def test_boiler_setpoints_follow_independent_cloud_locks(hass, aioclient_mock, ws_factory):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        ws = ws_factory.current
        ch = eid(hass, "number", f"{PREFIX}_ch_setpoint")
        dhw = eid(hass, "number", f"{PREFIX}_dhw_setpoint")

        # Evo locks 7 while heating is off; 16 remains writable for the tank.
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [{"properties": {"125": "0"}}]}})
        await hass.async_block_till_done()
        assert hass.states.get(ch).state == STATE_UNAVAILABLE
        assert float(hass.states.get(dhw).state) == 50

        # The limits follow the unit's live attributes, even without a reload.
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [
            {"properties": {"125": "1", "9": "65", "156": "0"}},
        ]}})
        await hass.async_block_till_done()
        assert hass.states.get(ch).attributes["max"] == 65
        assert float(hass.states.get(ch).state) == 49
        assert hass.states.get(dhw).state == STATE_UNAVAILABLE
        assert ws.sent == []
    finally:
        await stop(hass, entry)


@pytest.mark.parametrize("failure", ["missing_ack", "mid_write"])
async def test_uncertain_boiler_command_is_read_back_without_replay(hass, aioclient_mock, ws_factory, failure):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        hub = entry.runtime_data
        ws = ws_factory.current
        send = ws.send_str
        entity_id = eid(hass, "number", f"{PREFIX}_ch_setpoint")
        # A newer setpoint from the physical unit. Replaying our request would overwrite it.
        actual = deepcopy(DUMP["devices"][0]["backend_data"])
        next(a for a in actual["smartDeviceControl"]["attributes"] if a["name"] == "7")["currentValue"] = "54"

        async def write(frame):
            await send(frame)
            if failure == "mid_write":
                raise ConnectionResetError

        with (
            patch.object(ws, "send_str", side_effect=write),
            patch.object(hub.client, "async_get_device_status", return_value=actual) as read,
            patch.object(C, "WS_ACK_TIMEOUT", 0.05),
            patch.object(C, "WS_COMMAND_WAIT", 0),
        ):
            request = hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": 55}, blocking=True)
            if failure == "mid_write":
                with pytest.raises(HomeAssistantError):
                    await request
            else:
                await request
            await ws_factory.wait_for(2)
            async with asyncio.timeout(3):
                while hub.devices[0].target_temperature("ch") != 54:
                    await asyncio.sleep(0.01)
            await hass.async_block_till_done()
            read.assert_any_await(MAC)
        assert float(hass.states.get(entity_id).state) == 54
        assert [m["command"] for socket in ws_factory.sockets for m in socket.sent] == [{"commandName": "7", "value": "55"}]
    finally:
        await stop(hass, entry)
