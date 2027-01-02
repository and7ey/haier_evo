"""TechLine and GreenLine sensors and controls through Home Assistant."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant.components.climate.const import ClimateEntityFeature
from homeassistant.components.water_heater import WaterHeaterEntityFeature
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


@pytest.mark.parametrize(("dump", "prefix", "circuit", "platform", "measured_code", "target_code"), [
    (DUMP, PREFIX, "ch", "climate", "5", "7"),
    (DUMP, PREFIX, "dhw", "water_heater", "15", "16"),
    (GREENLINE, GREENLINE_PREFIX, "ch", "climate", "0", "3"),
    (GREENLINE, GREENLINE_PREFIX, "dhw", "water_heater", "2", "5"),
])
async def test_boiler_temperature_controls_share_the_existing_sensor_and_number(
    hass, aioclient_mock, ws_factory, dump, prefix, circuit, platform, measured_code, target_code,
):
    entry = await start(hass, aioclient_mock, ws_factory, dump)
    try:
        ws = ws_factory.current
        mac = dump["devices"][0]["device_id"]
        control_id = eid(hass, platform, f"{prefix}_{circuit}_{platform}")
        sensor_id = eid(hass, "sensor", f"{prefix}_{circuit}_temperature")
        number_id = eid(hass, "number", f"{prefix}_{circuit}_setpoint")
        control = hass.states.get(control_id)
        number = hass.states.get(number_id)
        attrs = control.attributes
        assert attrs["current_temperature"] == float(hass.states.get(sensor_id).state)
        assert attrs["temperature"] == float(number.state)
        assert (attrs["min_temp"], attrs["max_temp"]) == (number.attributes["min"], number.attributes["max"])
        assert attrs["target_temp_step"] == 1
        if platform == "climate":
            assert control.state == "heat"
            assert attrs["hvac_modes"] == ["heat"]
            assert attrs["supported_features"] == ClimateEntityFeature.TARGET_TEMPERATURE
        else:
            assert control.state == "on"
            assert "operation_list" not in attrs
            assert attrs["supported_features"] == WaterHeaterEntityFeature.TARGET_TEMPERATURE

        target = int(attrs["temperature"]) + 1
        await hass.services.async_call(
            platform, "set_temperature", {"entity_id": control_id, "temperature": target}, blocking=True,
        )
        # A temperature change must send just one individual command, without switching power or mode.
        (sent,) = ws.sent
        assert sent["macAddress"] == mac
        assert sent["action"] == "command"
        assert sent["command"] == {"commandName": target_code, "value": str(target)}

        ws.feed({"event": "status", "macAddress": mac, "payload": {"statuses": [
            {"properties": {measured_code: "47", target_code: str(target)}},
        ]}})
        await hass.async_block_till_done()
        updated = hass.states.get(control_id).attributes
        assert updated["current_temperature"] == float(hass.states.get(sensor_id).state) == 47
        assert updated["temperature"] == float(hass.states.get(number_id).state) == target
        assert len(ws.sent) == 1
    finally:
        await stop(hass, entry)


async def test_thermostats_refuse_mode_changes_and_invalid_temperatures(hass, aioclient_mock, ws_factory):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        for platform, suffix, mode in (
            ("climate", "ch_climate", "hvac_mode"),
            ("water_heater", "dhw_water_heater", "operation_mode"),
        ):
            entity_id = eid(hass, platform, f"{PREFIX}_{suffix}")
            with pytest.raises(HomeAssistantError) as err:
                await hass.services.async_call(
                    platform, "set_temperature", {"entity_id": entity_id, "temperature": 51, mode: "off"}, blocking=True,
                )
            assert err.value.translation_key == "boiler_mode_read_only"
            for value in (50.5, 76):
                with pytest.raises(HomeAssistantError):
                    await hass.services.async_call(
                        platform, "set_temperature", {"entity_id": entity_id, "temperature": value}, blocking=True,
                    )
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "climate", "set_hvac_mode",
                {"entity_id": eid(hass, "climate", f"{PREFIX}_ch_climate"), "hvac_mode": "off"}, blocking=True,
            )
        assert ws_factory.current.sent == []
    finally:
        await stop(hass, entry)


async def test_techline_eco_waits_for_evo_and_only_locks_the_heating_setpoint(hass, aioclient_mock, ws_factory):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        ws = ws_factory.current
        eco = eid(hass, "switch", f"{PREFIX}_eco")
        heating = eid(hass, "number", f"{PREFIX}_ch_setpoint")
        tank = eid(hass, "number", f"{PREFIX}_dhw_setpoint")
        assert hass.states.get(eco).state == "off"
        for before, after, value in (("off", "on", "1"), ("on", "off", "0")):
            await hass.services.async_call("switch", f"turn_{after}", {"entity_id": eco}, blocking=True)
            assert ws.sent[-1]["macAddress"] == MAC
            assert ws.sent[-1]["command"] == {"commandName": "142", "value": value}
            assert hass.states.get(eco).state == before

            ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [{"properties": {"142": value}}]}})
            await hass.async_block_till_done()
            assert hass.states.get(eco).state == after
            assert float(hass.states.get(tank).state) == 50
            if after == "on":
                assert hass.states.get(heating).state == STATE_UNAVAILABLE
            else:
                assert float(hass.states.get(heating).state) == 49
        assert len(ws.sent) == 2
    finally:
        await stop(hass, entry)


async def test_thermostat_modes_and_cloud_locks_follow_each_circuit(hass, aioclient_mock, ws_factory):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        ws = ws_factory.current
        heating = eid(hass, "climate", f"{PREFIX}_ch_climate")
        tank = eid(hass, "water_heater", f"{PREFIX}_dhw_water_heater")
        eco = eid(hass, "switch", f"{PREFIX}_eco")

        async def update(properties, **extra):
            ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [
                {"properties": properties, **extra},
            ]}})
            await hass.async_block_till_done()

        # A flame may be heating the tank alone. Do not equate it with central heating.
        await update({"125": "0", "107": "1"})
        assert hass.states.get(eco).state == STATE_UNAVAILABLE
        ch = hass.states.get(heating)
        assert ch.state == "off" and ch.attributes["hvac_modes"] == ["off"]
        assert ch.attributes["hvac_action"] == "off"
        assert ch.attributes["current_temperature"] == 59 and ch.attributes["temperature"] is None
        assert hass.states.get(tank).attributes["temperature"] == 50
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("climate", "set_temperature", {"entity_id": heating, "temperature": 50}, blocking=True)

        # Eco locks heating, then the limits and both targets recover live.
        await update({"125": "1", "142": "1", "9": "65"})
        assert hass.states.get(eco).state == "on"
        assert hass.states.get(heating).state == "heat"
        assert hass.states.get(heating).attributes["temperature"] is None
        await update({"142": "0", "156": "0"})
        assert hass.states.get(eco).state == "off"
        assert hass.states.get(heating).attributes["temperature"] == 49
        assert hass.states.get(heating).attributes["max_temp"] == 65
        assert hass.states.get(tank).state == "off"
        assert hass.states.get(tank).attributes["temperature"] is None
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("water_heater", "set_temperature", {"entity_id": tank, "temperature": 51}, blocking=True)

        await update({"156": "1"}, alarms=["ignitionErr"])
        assert hass.states.get(eco).state == STATE_UNAVAILABLE
        for entity_id in (tank, heating):
            assert hass.states.get(entity_id).attributes["temperature"] is None
        await update({"100": "0", "125": None}, alarms=[])
        assert hass.states.get(tank).state == STATE_UNAVAILABLE
        assert hass.states.get(heating).state == STATE_UNAVAILABLE
        await update({"100": "1", "125": "1"})
        assert hass.states.get(tank).attributes["temperature"] == 50
        assert hass.states.get(heating).attributes["temperature"] == 49
        await update({"101": "0"})
        assert hass.states.get(tank).state == hass.states.get(heating).state == "off"
        assert hass.states.get(heating).attributes["hvac_action"] == "off"
        assert ws.sent == []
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
        heating = hass.states.get(eid(hass, "climate", f"{PREFIX}_ch_climate"))
        tank = hass.states.get(eid(hass, "water_heater", f"{PREFIX}_dhw_water_heater"))
        assert heating.state == "heat" and heating.attributes["hvac_action"] == "heating"
        assert heating.attributes["current_temperature"] == heating.attributes["temperature"] == 65
        assert tank.state == "off"
        assert tank.attributes["current_temperature"] is None and tank.attributes["temperature"] is None

        # Separate pushes can arrive in either order. Never infer one reading from the other.
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [{"properties": {"107": "0"}}]}})
        await hass.async_block_till_done()
        assert hass.states.get(flame).state == "off"
        assert float(hass.states.get(modulation).state) == 34
        idle = hass.states.get(heating.entity_id)
        assert idle.state == "heat" and idle.attributes["hvac_action"] == "idle"
        assert idle.attributes["temperature"] == 65
        ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [{"properties": {"31": "0"}}]}})
        await hass.async_block_till_done()
        assert float(hass.states.get(modulation).state) == 0
        assert ws.sent == []
    finally:
        await stop(hass, entry)


async def test_heating_control_mode_and_external_thermostat_are_read_only(hass, aioclient_mock, ws_factory):
    entry = await start(hass, aioclient_mock, ws_factory, DUMP)
    try:
        ws = ws_factory.current
        heating = eid(hass, "climate", f"{PREFIX}_ch_climate")
        attrs = hass.states.get(heating).attributes
        assert attrs["ch_temp_control_mode"] == "heating_water"
        assert attrs["external_thermostat"] is False
        for mode, external, expected in (("2", "0", "outdoor"), ("0", "1", "indoor"), (None, None, None)):
            ws.feed({"event": "status", "macAddress": MAC, "payload": {"statuses": [
                {"properties": {"61": mode, "127": external}},
            ]}})
            await hass.async_block_till_done()
            attrs = hass.states.get(heating).attributes
            assert attrs["temperature"] is None
            if mode is None:
                assert "ch_temp_control_mode" not in attrs and "external_thermostat" not in attrs
            else:
                assert attrs["ch_temp_control_mode"] == expected
                assert attrs["external_thermostat"] is (external == "1")
        assert ws.sent == []
    finally:
        await stop(hass, entry)


@pytest.mark.parametrize(("dump", "prefix", "flame", "dhw"), [
    (DUMP, PREFIX, "107", "156"),
    (GREENLINE, GREENLINE_PREFIX, "53", "66"),
])
async def test_heating_action_requires_unambiguous_burner_readings(
    hass, aioclient_mock, ws_factory, dump, prefix, flame, dhw,
):
    entry = await start(hass, aioclient_mock, ws_factory, dump)
    try:
        ws = ws_factory.current
        mac = dump["devices"][0]["device_id"]
        heating = eid(hass, "climate", f"{prefix}_ch_climate")
        for properties, action in (
            ({flame: "1", dhw: "1"}, None),  # Either circuit could be heating.
            ({flame: "0"}, "idle"),
            ({dhw: "0", flame: "1"}, "heating"),
            ({flame: None}, None),
            ({flame: "1", dhw: None}, None),
            ({dhw: "0"}, "heating"),
        ):
            ws.feed({"event": "status", "macAddress": mac, "payload": {"statuses": [{"properties": properties}]}})
            await hass.async_block_till_done()
            state = hass.states.get(heating)
            assert state.state == "heat"
            assert state.attributes.get("hvac_action") == action
        assert ws.sent == []
    finally:
        await stop(hass, entry)


@pytest.mark.parametrize(("dump", "prefix", "power", "ch", "dhw"), [
    (DUMP, PREFIX, "101", "125", "156"),
    (GREENLINE, GREENLINE_PREFIX, "60", "71", "66"),
])
async def test_boiler_power_uses_the_read_only_view_of_evo_on_off_status(
    hass, aioclient_mock, ws_factory, dump, prefix, power, ch, dhw,
):
    entry = await start(hass, aioclient_mock, ws_factory, dump)
    try:
        ws = ws_factory.current
        mac = dump["devices"][0]["device_id"]
        sensor = eid(hass, "binary_sensor", f"{prefix}_power")
        assert hass.states.get(sensor).state == "on"
        assert eid(hass, "switch", f"{prefix}_power") is None
        for properties, expected in (
            ({ch: "0", dhw: "1"}, "on"),
            ({ch: "1", dhw: "0"}, "on"),
            ({power: "0"}, "off"),
            ({power: None}, STATE_UNKNOWN),
            ({power: "1"}, "on"),
            ({power: "2"}, STATE_UNKNOWN),
            ({power: "true"}, "on"),
        ):
            ws.feed({"event": "status", "macAddress": mac, "payload": {"statuses": [{"properties": properties}]}})
            await hass.async_block_till_done()
            assert hass.states.get(sensor).state == expected

        ws.feed({"event": "deviceStatusEvent", "macAddress": mac, "payload": {"status": "OFFLINE"}})
        await hass.async_block_till_done()
        assert hass.states.get(sensor).state == STATE_UNAVAILABLE
        assert ws.sent == []
    finally:
        await stop(hass, entry)


async def test_techline_turning_off_the_last_circuit_keeps_cloud_connection(hass, aioclient_mock, ws_factory):
    """TechLine after turning off heating with DHW already off (#133, 27 Dec)."""
    dump = deepcopy(DUMP)
    control = dump["devices"][0]["backend_data"]["smartDeviceControl"]
    control["status"] = "TURNED_OFF"
    # Evo switched off the boiler but kept the heating flag and its setpoint.
    values = {"101": "0", "125": "1", "156": "0", "5": "50", "7": "65", "107": "0", "31": "0", "15": "-0.50"}
    for attr in control["attributes"]:
        if attr["name"] in values:
            attr["currentValue"] = values[attr["name"]]

    entry = await start(hass, aioclient_mock, ws_factory, dump)
    try:
        assert hass.states.get(eid(hass, "binary_sensor", f"{PREFIX}_power")).state == "off"
        assert hass.states.get(eid(hass, "binary_sensor", f"{PREFIX}_connected")).state == "on"
        heating = hass.states.get(eid(hass, "climate", f"{PREFIX}_ch_climate"))
        assert heating.state == "off" and heating.attributes["hvac_action"] == "off"
        assert heating.attributes["current_temperature"] == 50 and heating.attributes["temperature"] is None
        assert hass.states.get(eid(hass, "water_heater", f"{PREFIX}_dhw_water_heater")).state == "off"
        assert hass.states.get(eid(hass, "number", f"{PREFIX}_ch_setpoint")).state == STATE_UNAVAILABLE
        assert ws_factory.current.sent == []
    finally:
        await stop(hass, entry)


@pytest.mark.parametrize(("dump", "prefix"), [(DUMP, PREFIX), (GREENLINE, GREENLINE_PREFIX)])
async def test_boiler_diagnostics_use_live_alarms_and_evo_firmware_settings(
    hass, aioclient_mock, ws_factory, dump, prefix,
):
    entry = await start(hass, aioclient_mock, ws_factory, dump)
    try:
        ws = ws_factory.current
        mac = dump["devices"][0]["device_id"]
        problem = eid(hass, "binary_sensor", f"{prefix}_problem")
        firmware = hass.states.get(eid(hass, "binary_sensor", f"{prefix}_firmware_update"))
        assert firmware.state == "on"
        assert firmware.attributes["installed_version"] == "1.5.8"
        assert firmware.attributes["auto_update"] is True
        assert hass.states.get(problem).state == "off"

        # Both diagnostics have an empty alarm list. Simulate a fault and its clearance.
        async def report(alarms):
            ws.feed({"event": "status", "macAddress": mac, "payload": {"statuses": [{"alarms": alarms}]}})
            await hass.async_block_till_done()
            return hass.states.get(problem)

        fault = await report(["ignitionErr", "unlistedErr"])
        assert fault.state == "on"
        assert fault.attributes["alarms"] == ["ignitionErr", "unlistedErr"]
        assert fault.attributes["errors"] == ["[1] Неисправность розжига.", "Неизвестная ошибка (unlistedErr)"]
        assert (await report(None)).state == STATE_UNAVAILABLE
        cleared = await report([])
        assert cleared.state == "off"
        assert cleared.attributes["alarms"] == cleared.attributes["errors"] == []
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
        greenline = hass.states.get(eid(hass, "climate", f"{GREENLINE_PREFIX}_ch_climate"))
        assert "ch_temp_control_mode" not in greenline.attributes
        assert "external_thermostat" not in greenline.attributes
        assert eid(hass, "sensor", f"{GREENLINE_PREFIX}_burner_modulation") is None
        assert eid(hass, "switch", f"{GREENLINE_PREFIX}_eco") is None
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
