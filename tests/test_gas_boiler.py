"""Gas boiler command boundaries from the TechLine (#133) and GreenLine (#137) diagnostics."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.haier_evo.device import HaierDevice
from custom_components.haier_evo.device_gb import HaierGB

from .conftest import load_fixture


@pytest.fixture
def snapshot():
    return load_fixture("gb_dump.json")["devices"][0]["backend_data"]


@pytest.fixture
def greenline():
    return load_fixture("gb_greenline_dump.json")["devices"][0]["backend_data"]


@pytest.fixture
def discover(hass):
    hub = SimpleNamespace(hass=hass, connected=True, cloud_available=True, async_send=AsyncMock())

    def create(data):
        return HaierDevice.create(hub, "GB", "00:00:5e:00:53:33", backend_data=data)

    return create


def push(boiler, properties, **extra):
    boiler.on_message({"event": "status", "payload": {"statuses": [{"properties": properties, **extra}]}})


@pytest.mark.parametrize("model", ["GreenLine", "GreenLine 1.30 TiW Plus", "TechLine S 1.24TW II"])
def test_other_gas_boiler_models_remain_unmapped(discover, snapshot, model):
    snapshot["smartDeviceControl"]["info"]["model"] = model
    device = discover(snapshot)
    assert device.create_entities_number() == []
    assert device.create_entities_sensor() == []


@pytest.mark.parametrize(("properties", "locked"), [
    ({"60": "0"}, {"ch", "dhw"}),          # whole GreenLine boiler off
    ({"85": "1"}, {"ch"}),                 # heating in Eco
    ({"87": "0"}, {"dhw"}),                # tank not connected
    ({"81": "1", "88": "1"}, {"dhw"}),    # tank disinfection
])
async def test_greenline_uses_its_own_circuit_locks(discover, greenline, properties, locked):
    boiler = discover(greenline)
    assert boiler.can_set_temperature("ch") and boiler.can_set_temperature("dhw")
    push(boiler, properties)
    for circuit in ("ch", "dhw"):
        assert boiler.can_set_temperature(circuit) is (circuit not in locked)
        if circuit in locked:
            with pytest.raises(HomeAssistantError):
                await boiler.set_temperature(circuit, 50)
    boiler._haier.async_send.assert_not_awaited()


def test_hidden_greenline_thermometer_leaves_other_readings_and_setpoints_available(discover, greenline):
    greenline["device"]["dhwControl"]["control"]["tank"]["isCurrentTemperatureShow"] = False
    boiler = discover(greenline)
    assert [sensor.translation_key for sensor in boiler.create_entities_sensor()] == ["boiler_ch_temperature"]
    assert boiler.current_temperature("dhw") is None
    assert boiler.current_temperature("ch") == 60
    assert boiler.can_set_temperature("dhw")


def test_live_model_change_waits_for_a_new_device_before_using_its_codes(discover, snapshot, greenline):
    techline = discover(snapshot)
    assert techline.described_differently(greenline)
    techline.update_from_backend(greenline)
    push(techline, {"5": "56"})
    assert techline.device_model == "TechLine S 1.24TW"
    for circuit in ("ch", "dhw"):
        assert techline.current_temperature(circuit) is None
        assert techline.target_temperature(circuit) is None
        assert not techline.can_set_temperature(circuit)
    rebuilt = discover(greenline)
    assert rebuilt.device_model == "GreenLine 1.30 TiW"
    assert rebuilt.target_temperature("dhw") == 56


def test_offline_device_and_disconnected_websocket_disable_commands(discover, snapshot):
    boiler = discover(snapshot)
    boiler.on_message({"event": "deviceStatusEvent", "payload": {"status": "OFFLINE"}})
    assert not boiler.can_set_temperature("ch")
    boiler.on_message({"event": "deviceStatusEvent", "payload": {"status": "ONLINE"}})
    assert boiler.can_set_temperature("ch")
    boiler._haier.connected = False
    assert not boiler.can_set_temperature("dhw")


def test_each_setpoint_follows_its_app_control(discover, snapshot):
    control = snapshot["device"]["chControl"]["control"]["targetTemperatureDefault"]
    target = next(attr for attr in snapshot["smartDeviceControl"]["attributes"] if attr["name"] == control["name"])
    target["name"] = control["name"] = "407"
    for modifier in snapshot["smartDeviceControl"]["modifiers"]:
        for action in modifier["actions"]:
            if action["name"] == "7":
                action["name"] = "407"
    boiler = discover(snapshot)
    assert boiler.can_set_temperature("ch")
    push(boiler, {"407": "55", "5": "40"})
    assert boiler.target_temperature("ch") == 55
    assert boiler.current_temperature("ch") == 40
    assert boiler.target_temperature("dhw") == 50


@pytest.mark.parametrize(("circuit", "value"), [
    ("ch", 34), ("ch", 76), ("dhw", 61), ("dhw", 50.5), ("ch", float("nan")), ("ch", float("inf")),
])
async def test_setpoint_rejects_values_outside_the_live_range_or_step(discover, snapshot, circuit, value):
    boiler = discover(snapshot)
    assert isinstance(boiler, HaierGB)
    with pytest.raises(HomeAssistantError):
        await boiler.set_temperature(circuit, value)
    boiler._haier.async_send.assert_not_awaited()


@pytest.mark.parametrize(("properties", "alarms", "locked"), [
    ({"101": "0"}, [], {"ch", "dhw"}),                 # whole boiler off
    ({"127": "1"}, [], {"ch", "dhw"}),                 # thermostat owns control
    ({"61": "2"}, [], {"ch"}),                         # heating control mode
    ({"100": "0"}, [], {"dhw"}),                       # tank not connected
    ({"162": "1", "160": "1"}, [], {"dhw"}),           # tank disinfection
    ({}, ["ignitionErr"], {"ch", "dhw"}),              # alarm reported by Evo
])
async def test_evo_locks_are_checked_again_when_writing(discover, snapshot, properties, alarms, locked):
    boiler = discover(snapshot)
    push(boiler, properties, alarms=alarms)
    for circuit in ("ch", "dhw"):
        assert boiler.can_set_temperature(circuit) is (circuit not in locked)
        if circuit in locked:
            with pytest.raises(HomeAssistantError):
                await boiler.set_temperature(circuit, 50)
    boiler._haier.async_send.assert_not_awaited()


async def test_incomplete_cached_state_and_stale_rest_cannot_reenable_writes(discover, snapshot):
    boiler = discover(deepcopy(snapshot))
    assert boiler.can_set_temperature("ch")
    boiler.synced = False  # restored at startup from the cached description
    assert not boiler.can_set_temperature("ch")
    push(boiler, {"5": "40"})
    assert not boiler.can_set_temperature("ch")
    boiler.update_from_backend(deepcopy(snapshot))
    assert boiler.can_set_temperature("ch")
    push(boiler, {"125": "0"})
    boiler.update_from_backend(snapshot, requested_at=boiler.changed_at - 1)
    with pytest.raises(HomeAssistantError):
        await boiler.set_temperature("ch", 45)
    boiler._haier.async_send.assert_not_awaited()


@pytest.mark.parametrize("damage", ["missing_limit", "read_only", "group_command", "wrong_screen_label"])
def test_incomplete_or_changed_target_description_disables_only_affected_control(discover, snapshot, damage):
    attributes = snapshot["smartDeviceControl"]["attributes"]
    target = next(attr for attr in attributes if attr["name"] == "7")
    if damage == "missing_limit":
        attributes[:] = [attr for attr in attributes if attr["name"] != "9"]
    elif damage == "read_only":
        target["writable"] = False
    elif damage == "group_command":
        target["operationType"] = "G"
    else:
        screen = snapshot["device"]["chControl"]["control"]
        screen["targetTemperatureDefault"]["description"] = "tankTargetTemperature"
    boiler = discover(snapshot)
    assert not boiler.can_set_temperature("ch")
    assert boiler.can_set_temperature("dhw")


def test_shared_target_reference_cannot_write_either_circuit(discover, snapshot):
    screen = snapshot["device"]["chControl"]["control"]
    screen["targetTemperatureDefault"]["name"] = "16"
    boiler = discover(snapshot)
    assert not boiler.can_set_temperature("ch")
    assert not boiler.can_set_temperature("dhw")
