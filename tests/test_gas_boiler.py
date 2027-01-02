"""Gas boiler readings and command boundaries from TechLine (#133) and GreenLine (#137)."""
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
    assert device.create_entities_climate() == []
    assert device.create_entities_switch() == []
    assert device.create_entities_water_heater() == []
    assert device.create_entities_number() == []
    assert device.create_entities_sensor() == []
    assert device.create_entities_binary_sensor() == []


def test_greenline_modulation_requires_its_own_link(discover, greenline):
    boiler = discover(deepcopy(greenline))
    assert boiler.flame is True
    assert boiler.burner_modulation is None
    # #137 redacts this link. Simulate an explicit link in a live response.
    greenline["device"]["sensors"]["gasPower"]["gasPower"]["link"] = {"type": "STEP", "name": "17"}
    assert boiler.described_differently(greenline)
    boiler = discover(greenline)
    assert boiler.burner_modulation == 50
    push(boiler, {"31": "34", "107": "0"})
    assert boiler.burner_modulation == 50 and boiler.flame is True
    push(boiler, {"17": "100", "53": "false"})
    assert boiler.burner_modulation == 100 and boiler.flame is False
    assert not boiler.described_differently(greenline)


@pytest.mark.parametrize("damage", ["hidden", "different_link", "wrong_unit", "wrong_range", "writable", "unreadable"])
def test_techline_only_exposes_a_valid_percentage_reading(discover, snapshot, damage):
    screen = snapshot["device"]["sensors"]["gasPower"]["gasPower"]
    attr = next(a for a in snapshot["smartDeviceControl"]["attributes"] if a["name"] == "31")
    if damage == "hidden":
        screen["isHidden"] = True
    elif damage == "different_link":
        screen["link"] = {"name": "5", "type": "STEP"}
    elif damage == "wrong_unit":
        screen["unit"] = "bar"
    elif damage == "wrong_range":
        attr["range"]["data"]["maxValue"] = "110"
    elif damage == "writable":
        attr["writable"] = True
    else:
        attr["readable"] = False
    boiler = discover(snapshot)
    assert boiler.burner_modulation is None
    assert all(sensor.translation_key != "boiler_burner_modulation" for sensor in boiler.create_entities_sensor())
    assert boiler.flame is (None if damage == "hidden" else False)
    assert boiler.can_set_temperature("ch") and boiler.can_set_temperature("dhw")


def test_burner_readings_do_not_reuse_stale_or_invalid_values(discover, snapshot):
    boiler = discover(deepcopy(snapshot))
    boiler.synced = False
    push(boiler, {"5": "65"})
    assert boiler.flame is None and boiler.burner_modulation is None
    push(boiler, {"107": "true", "31": "34"})
    boiler.update_from_backend(deepcopy(snapshot), requested_at=boiler.changed_at - 1)
    assert boiler.flame is True and boiler.burner_modulation == 34
    push(boiler, {"31": None})
    assert boiler.flame is True and boiler.burner_modulation is None
    push(boiler, {"107": None})
    restored = discover(deepcopy(boiler.status_data))
    assert restored.flame is None and restored.burner_modulation is None
    for bad in ("-1", "101", "1.5", "NaN", "unknown"):
        push(boiler, {"107": bad, "31": bad})
        assert boiler.flame is None and boiler.burner_modulation is None
    snapshot["device"]["sensors"]["gasPower"]["flameStatus"]["description"] = "anotherStatus"
    assert boiler.described_differently(snapshot)
    boiler.update_from_backend(snapshot)
    assert boiler.flame is None and boiler.burner_modulation == 0


def test_techline_only_labels_known_heating_control_modes(discover, snapshot):
    boiler = discover(snapshot)
    push(boiler, {"61": "3"})
    assert boiler.heating_control_attributes() == {"external_thermostat": False}
    screen = snapshot["device"]["sensors"]["thermistorSensor"]
    screen["outdoorValue"] = "1"
    push(boiler, {"61": "1"})
    assert boiler.heating_control_attributes() == {"external_thermostat": False}
    del screen["thermostatOnOffLink"]
    assert boiler.heating_control_attributes() == {}


def test_negative_half_degree_is_not_a_general_missing_temperature(discover, snapshot, greenline):
    boiler = discover(snapshot)
    push(boiler, {"15": "-0.50"})
    assert boiler.current_temperature("dhw") == -0.5
    push(boiler, {"156": "0"})
    assert boiler.current_temperature("dhw") is None
    push(boiler, {"15": "41.5"})
    assert boiler.current_temperature("dhw") == 41.5
    assert not boiler.can_set_temperature("dhw")
    other = discover(greenline)
    push(other, {"66": "0", "2": "-0.50"})
    assert other.current_temperature("dhw") == -0.5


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


@pytest.mark.parametrize("damage", ["hidden", "wrong_status", "conflict", "read_only", "group", "not_boolean"])
def test_eco_needs_a_visible_control_and_a_matching_writable_flag(discover, snapshot, damage):
    screen = snapshot["device"]["chControl"]["eco"]
    screen["link"] = {"name": "142", "type": "LIST"}
    boiler = discover(deepcopy(snapshot))
    assert boiler.can_set_eco()
    attr = next(a for a in snapshot["smartDeviceControl"]["attributes"] if a["name"] == "142")
    if damage == "hidden":
        screen["isVisible"] = False
    elif damage == "wrong_status":
        screen["statusLink"]["description"] = "anotherMode"
    elif damage == "conflict":
        screen["link"]["name"] = "101"
    elif damage == "read_only":
        attr["writable"] = False
    elif damage == "group":
        attr["operationType"] = "G"
    else:
        attr["list"]["data"].append({"data": "2"})
    assert boiler.described_differently(snapshot)
    boiler.update_from_backend(snapshot)
    assert not boiler.can_set_eco()
    assert boiler.create_entities_switch() == []
    assert boiler.can_set_temperature("dhw")


@pytest.mark.parametrize(("properties", "alarms"), [
    ({"101": "0"}, []), ({"125": "0"}, []), ({"127": "1"}, []), ({"127": None}, []),
    ({"142": None}, []), ({"142": "2"}, []), ({}, ["ignitionErr"]), ({}, None),
])
async def test_eco_rechecks_locks_and_rejects_unknown_state(discover, snapshot, properties, alarms):
    boiler = discover(snapshot)
    (eco,) = boiler.create_entities_switch()
    assert eco.available
    push(boiler, properties, alarms=alarms)
    assert not eco.available
    with pytest.raises(HomeAssistantError) as err:
        await boiler.set_eco_on(True)
    assert err.value.translation_key == "boiler_eco_unavailable"
    boiler._haier.async_send.assert_not_awaited()


async def test_eco_can_be_turned_off_with_hot_water_disabled_as_in_issue_142(discover, snapshot):
    values = {"142": "1", "5": "45", "7": "45", "156": "0", "15": "-0.50"}
    for attr in snapshot["smartDeviceControl"]["attributes"]:
        if attr["name"] in values:
            attr["currentValue"] = values[attr["name"]]
    boiler = discover(snapshot)
    (eco,) = boiler.create_entities_switch()
    assert eco.available and eco.is_on
    assert not boiler.can_set_temperature("ch") and not boiler.can_set_temperature("dhw")
    await boiler.set_eco_on(False)
    boiler._haier.async_send.assert_awaited_once()
    assert boiler._haier.async_send.await_args.args[0]["command"] == {"commandName": "142", "value": "0"}


def test_eco_needs_its_own_write_rules(discover, snapshot):
    for rule in snapshot["smartDeviceControl"]["modifiers"]:
        rule["actions"] = [action for action in rule["actions"] if action["name"] != "142"]
    boiler = discover(snapshot)
    assert boiler.can_set_temperature("ch")
    assert not boiler.can_set_eco()


def test_live_model_change_waits_for_a_new_device_before_using_its_codes(discover, snapshot, greenline):
    techline = discover(snapshot)
    assert techline.described_differently(greenline)
    techline.update_from_backend(greenline)
    push(techline, {"5": "56"})
    assert techline.device_model == "TechLine S 1.24TW"
    assert techline.power_on is None
    assert not techline.can_set_eco()
    assert techline.flame is None and techline.burner_modulation is None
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
    assert not boiler.can_set_eco()
    assert not boiler.can_set_temperature("ch")
    boiler.on_message({"event": "deviceStatusEvent", "payload": {"status": "ONLINE"}})
    assert boiler.can_set_eco()
    assert boiler.can_set_temperature("ch")
    boiler._haier.connected = False
    assert not boiler.can_set_eco()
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


@pytest.mark.parametrize("offer", [False, True])
def test_cached_firmware_offer_needs_a_fresh_description(discover, snapshot, offer):
    boiler = discover(deepcopy(snapshot))
    boiler.synced = False
    push(boiler, {"5": "40"})
    assert boiler.firmware_update is None
    assert boiler.power_on is None
    boiler.update_from_backend(deepcopy(snapshot), requested_at=boiler.changed_at - 1)
    assert boiler.firmware_update is None
    snapshot["smartDeviceControl"]["settings"]["firmware"]["updateRequired"] = offer
    boiler.update_from_backend(snapshot)
    push(boiler, {"5": "41"})
    assert boiler.firmware_update is offer
    assert boiler.power_on is True


async def test_incomplete_cached_state_and_stale_rest_cannot_reenable_writes(discover, snapshot):
    boiler = discover(deepcopy(snapshot))
    problem = next(sensor for sensor in boiler.create_entities_binary_sensor() if sensor.unique_id.endswith("_problem"))
    assert boiler.can_set_temperature("ch")
    boiler.synced = False  # restored at startup from the cached description
    assert not boiler.can_set_temperature("ch")
    assert not boiler.can_set_eco()
    push(boiler, {"5": "40"})
    assert not boiler.can_set_temperature("ch")
    assert not boiler.can_set_eco()
    assert not problem.available
    boiler.update_from_backend(deepcopy(snapshot))
    assert problem.available and not problem.is_on
    assert boiler.can_set_temperature("ch")
    push(boiler, {"125": "0"})
    boiler.update_from_backend(snapshot, requested_at=boiler.changed_at - 1)
    assert not boiler.can_set_eco()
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
    if damage != "missing_limit":
        assert boiler.create_entities_climate() == []
    assert len(boiler.create_entities_water_heater()) == 1


def test_shared_target_reference_cannot_write_either_circuit(discover, snapshot):
    screen = snapshot["device"]["chControl"]["control"]
    screen["targetTemperatureDefault"]["name"] = "16"
    boiler = discover(snapshot)
    assert not boiler.can_set_temperature("ch")
    assert not boiler.can_set_temperature("dhw")
