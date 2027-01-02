"""Heating, hot-water tank and burner telemetry on supported Haier gas boilers."""
from __future__ import annotations

from math import isclose, isfinite
from typing import Any

from . import config as CFG  # noqa: N812
from . import const as C  # noqa: N812
from .device import HaierCommandLocked, HaierDevice, _norm, device_part, format_number

TECHLINE = "TechLine S 1.24TW"
TECHLINE_ECO = "142"
SUPPORTED_MODELS = (TECHLINE, "GreenLine 1.30 TiW")
CIRCUITS = ("ch", "dhw")
TEMPERATURE_ROLES = {
    "currentTemperature": "Temperature",
    "targetTemperatureDefault": "TargetTemperature",
    "targetTemperatureMin": "TargetTemperatureMin",
    "targetTemperatureMax": "TargetTemperatureMax",
}


def _field(data: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _number(value: Any) -> float | None:
    try:
        number = float(str(value))
    except (ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _flag(value: Any) -> bool | None:
    return {"1": True, "0": False}.get(_norm(value))


def _model(data: Any) -> str:
    model = _field(device_part(data), "info", "model")
    return model if isinstance(model, str) else ""


def _has_eco(data: Any) -> bool:
    """TechLine reports outMode=0 in #133 and 1 with Eco enabled in #142."""
    screen = _field(data, "device", "chControl", "eco")
    status = _field(screen, "statusLink")
    if (_model(data) != TECHLINE or _field(screen, "isVisible") is not True
            or _field(status, "description") != "outMode" or _field(status, "type") != "LIST"
            or _field(status, "name") != TECHLINE_ECO):
        return False
    # Diagnostics redact link. A live command link must agree with the writable status.
    link = _field(screen, "link")
    if isinstance(link, dict):
        if link.get("name") != TECHLINE_ECO or link.get("type") not in (None, "LIST"):
            return False
    elif link not in (None, "**REDACTED**", TECHLINE_ECO):
        return False
    matches = [a for a in device_part(data).get("attributes") or [] if _field(a, "name") == TECHLINE_ECO]
    if len(matches) != 1:
        return False
    attr = matches[0]
    options = _field(attr, "list", "data")
    return (attr.get("type") == "LIST" and attr.get("operationType") == "I"
            and attr.get("readable") is True and attr.get("writable") is True and not attr.get("invisible")
            and isinstance(options, list) and len(options) == 2
            and {_flag(_field(item, "data")) for item in options} == {True, False})


def _burner_codes(data: Any) -> dict[str, str]:
    """Resolve the two independent readings on Evo's burner display."""
    screen = _field(data, "device", "sensors", "gasPower")
    power = _field(screen, "gasPower")
    model = _model(data)
    if model not in SUPPORTED_MODELS or _field(power, "isHidden") is not False:
        return {}

    flame = _field(screen, "flameStatus")
    link = _field(power, "link")
    power_code = _field(link, "name") if isinstance(link, dict) else link
    # Diagnostics redact link. Only TechLine has a matching Evo screenshot
    # and samples with the burner both on and off (#133). Never use the
    # screen's static value ("100") as a live reading.
    if model == TECHLINE and link in (None, "**REDACTED**"):
        power_code = "31"

    codes = {}
    for attr in device_part(data).get("attributes") or []:
        code = _field(attr, "name")
        if (not isinstance(code, str) or not code.isascii() or not code.isdigit()
                or attr.get("readable") is not True or attr.get("writable") is not False):
            continue
        if (code == _field(flame, "name") and _field(flame, "description") == "flameStatus"
                and _field(flame, "type") == attr.get("type") == "LIST"):
            options = _field(attr, "list", "data")
            if isinstance(options, list) and {_flag(_field(item, "data")) for item in options} == {True, False}:
                codes["flame"] = code
        if (code == power_code and _field(power, "unit") == "%" and attr.get("type") == "STEP"
                and _field(link, "type") in (None, "STEP")):
            bounds = _field(attr, "range", "data")
            if (_field(bounds, "dataType") == "Integer"
                    and [_number(_field(bounds, k)) for k in ("minValue", "maxValue", "step")] == [0, 100, 1]):
                codes["modulation"] = code
    return codes


def _temperature_codes(data: Any) -> dict[tuple[str, str], str]:
    """Only numeric fields named by the app for this model and this circuit."""
    codes: dict[tuple[str, str], str] = {}
    if _model(data) not in SUPPORTED_MODELS:
        return codes
    for circuit in CIRCUITS:
        control = _field(data, "device", circuit + "Control", "control")
        prefix = "ch"
        if circuit == "dhw":
            control = _field(control, "tank")
            prefix = "tank"
        for role, suffix in TEMPERATURE_ROLES.items():
            if role == "currentTemperature" and _field(control, "isCurrentTemperatureShow") is not True:
                continue
            link = _field(control, role)
            code = _field(link, "name")
            if (isinstance(code, str) and code.isascii() and code.isdigit()
                    and _field(link, "type") == "STEP" and _field(link, "description") == prefix + suffix):
                codes[circuit, role] = code
    # One cloud field cannot describe two roles or both circuits.
    seen = list(codes.values())
    return {key: code for key, code in codes.items() if seen.count(code) == 1}


class HaierGB(HaierDevice):
    def __init__(self, backend_data: dict | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._get_status(backend_data or {})

    @staticmethod
    def describes(data: Any) -> bool:
        return _model(data) in SUPPORTED_MODELS

    @staticmethod
    def description_signature(data: Any) -> tuple:
        # A screen can gain a link, or make a reading writable, without changing
        # firmware or adding an attribute code. HA then needs to rebuild entities.
        codes = _temperature_codes(data)
        flags = sorted((str(attr["name"]), attr.get("readable") is True,
                        attr.get("writable") is True, str(attr.get("operationType")))
                       for attr in device_part(data).get("attributes") or []
                       if isinstance(attr, dict) and attr.get("name") in codes.values())
        return (*HaierDevice.description_signature(data), tuple(sorted(codes.items())), tuple(flags),
                tuple(sorted(_burner_codes(data).items())), _has_eco(data))

    @property
    def config(self) -> CFG.HaierDeviceConfig:
        return self._boiler_config

    def _load_config_from_attributes(self, data: dict) -> None:
        # These models have no legacy entity identifiers or YAML codes.
        self.device_model = _model(data)
        self._boiler_config = CFG.HaierDeviceConfig("GB")
        self._codes = _temperature_codes(data)
        self._burner = _burner_codes(data)
        self._has_eco = _has_eco(data)
        for attr in device_part(data).get("attributes") or []:
            if isinstance(attr, dict):
                self._apply_value(attr.get("name"), attr.get("currentValue"))

    def update_from_backend(self, data: dict, *, requested_at: float | None = None) -> None:
        if not isinstance(data, dict) or (requested_at is not None and self.changed_at > requested_at):
            return
        self._raw.clear()
        # A model change schedules a rebuild. The old entities must never
        # address the new model: code 5 is a thermometer on one and a setpoint on the other.
        same_model = _model(data) == self.device_model
        self._codes = _temperature_codes(data) if same_model else {}
        self._burner = _burner_codes(data) if same_model else {}
        self._has_eco = same_model and _has_eco(data)
        super().update_from_backend(data, requested_at=requested_at)

    def _handle_status_update(self, received_message: dict) -> None:
        if not self.synced:
            # A partial first push makes some values live, but cannot confirm the
            # power, limits, tank or interlocks from the saved description.
            self._raw.clear()
            self.alarms_known = False
            # Only a fresh REST description can confirm a cached firmware offer.
            self._firmware.pop("updateRequired", None)
        super()._handle_status_update(received_message)

    def _remember_pushed(self, properties: dict, alarms: Any = None) -> None:
        super()._remember_pushed(properties, alarms)
        # A partial push leaves other readings alone. An explicit null
        # invalidates that reading both in HA and in the saved snapshot.
        for code, value in properties.items():
            if value is None:
                self._raw.pop(str(code), None)
                self._cloud_attribute(code).pop("currentValue", None)

    def _set_alarms(self, alarms: Any) -> None:
        self.alarms_known = isinstance(alarms, list)
        super()._set_alarms(alarms)

    def _attr(self, circuit: str, role: str) -> dict:
        code = self._codes.get((circuit, role))
        attr = self._cloud_attribute(code) if code is not None else {}
        return attr if attr.get("type") == "STEP" and attr.get("readable") is True else {}

    @property
    def flame(self) -> bool | None:
        code = self._burner.get("flame")
        return _flag(self._raw.get(code)) if code else None

    @property
    def burner_modulation(self) -> int | None:
        code = self._burner.get("modulation")
        value = _number(self._raw.get(code)) if code else None
        return int(value) if value is not None and value.is_integer() and 0 <= value <= 100 else None

    def _linked_flag(self, description: str, *path: str) -> bool | None:
        link = _field(self.status_data, "device", *path)
        attr = self._cloud_attribute(_field(link, "name"))
        if (_field(link, "type") == "LIST" and _field(link, "description") == description
                and attr.get("type") == "LIST" and attr.get("readable") is True):
            return _flag(self._raw.get(str(attr.get("name"))))
        return None

    def heating_control_attributes(self) -> dict[str, str | bool]:
        """Report how TechLine regulates heating when Evo identifies the inputs (#133)."""
        path = ("sensors", "thermistorSensor")
        result: dict[str, str | bool] = {}
        screen = _field(self.status_data, "device", *path)
        if self.device_model != TECHLINE or not isinstance(screen, dict):
            return result
        thermostat = self._linked_flag("thermostatOnOffStatus", *path, "thermostatOnOffLink")
        if thermostat is not None:
            result["external_thermostat"] = thermostat

        link = screen.get("chTempControlLink")
        code = _field(link, "name")
        attr = self._cloud_attribute(code)
        options = _field(attr, "list", "data")
        # Evo labels 0 and 2. The owner confirmed 1 with a 65 °C primary circuit (#133).
        modes = {"0": "indoor", "1": "heating_water", "2": "outdoor"}
        if (isinstance(code, str) and _field(link, "description") == "chTempControlMode"
                and _field(link, "type") == attr.get("type") == "LIST" and attr.get("readable") is True
                and screen.get("indoorValue") == "0" and screen.get("outdoorValue") == "2"
                and isinstance(options, list) and {str(_field(option, "data")) for option in options} == modes.keys()
                and (mode := self._raw.get(code)) is not None and mode in modes):
            result["ch_temp_control_mode"] = modes[mode]
        return result

    @property
    def power_on(self) -> bool | None:
        """Evo's on/off state. A TURNED_OFF boiler can still be connected (#133)."""
        if _model(self.status_data) != self.device_model:
            return None
        return self._linked_flag("onOffStatus", "power", "power", "value")

    def circuit_enabled(self, circuit: str) -> bool | None:
        """A circuit can be enabled while the shared burner is idle or serving the other circuit."""
        power = self.power_on
        enabled = self._linked_flag(circuit + "Status", circuit + "Control", "power", "value")
        if power is None or enabled is None:
            return None
        return power and enabled

    def _temperature(self, circuit: str, role: str) -> float | None:
        if circuit == "dhw" and not self._linked_flag("boilerType", "dhwControl", "control", "tankStatus"):
            return None
        attr = self._attr(circuit, role)
        return _number(self._raw.get(attr["name"])) if attr else None

    def current_temperature(self, circuit: str) -> float | None:
        value = self._temperature(circuit, "currentTemperature")
        # A TechLine without a tank still reports boilerType=1 (#133).
        # Suppress only the observed placeholder while DHW is switched off.
        if (circuit == "dhw" and self.device_model == TECHLINE and value == -0.5
                and self._linked_flag("dhwStatus", "dhwControl", "power", "value") is False):
            return None
        return value

    def target_temperature(self, circuit: str) -> float | None:
        return self._temperature(circuit, "targetTemperatureDefault")

    def temperature_bounds(self, circuit: str) -> tuple[float, float, float] | None:
        """The installed circuit advertises narrower limits than the generic attribute."""
        low = self._temperature(circuit, "targetTemperatureMin")
        high = self._temperature(circuit, "targetTemperatureMax")
        limits = _field(self._attr(circuit, "targetTemperatureDefault"), "range", "data")
        minimum, maximum, step = (_number(_field(limits, key)) for key in ("minValue", "maxValue", "step"))
        if (minimum is None or maximum is None or low is None or high is None or step is None
                or not minimum <= low < high <= maximum or step <= 0):
            return None
        return low, high, step

    def _modifier_reason(self, trigger: dict, raw: dict[str, str] | None = None) -> str | None:
        # Treat unknown interlock inputs as locked. Their descriptions use
        # true/false, but both REST and WebSocket report these booleans as 1/0.
        raw = self._raw if raw is None else raw
        conditions = _field(trigger, "conditions", "condition")
        if "conditions" in trigger and not isinstance(conditions, list):
            return "unknown"
        for condition in conditions or []:
            if not isinstance(_field(condition, "values"), list):
                return "unknown"
            code = str(_field(condition, "mode"))
            options = _field(self._cloud_attribute(code), "list", "data")
            if code not in raw or not isinstance(options, list) or _norm(raw.get(code)) not in {
                _norm(_field(item, "data")) for item in options
            }:
                return "unknown"
        return super()._modifier_reason(trigger, raw)

    def _writable_target(self, circuit: str) -> dict:
        attr = self._attr(circuit, "targetTemperatureDefault")
        return attr if attr.get("writable") is True and attr.get("operationType") == "I" else {}

    def _can_write(self, circuit: str, code: str) -> bool:
        if (not self.available or not self.connected or not self._haier.connected
                or device_part(self.status_data).get("status") != "ONLINE"
                or not self.circuit_enabled(circuit) or not self.alarms_known or self.link_status == "LOST"):
            return False
        # Eco locks the heating setpoint, but must remain switchable itself.
        rules = device_part(self.status_data).get("modifiers")
        return (isinstance(rules, list)
                and any(_field(action, "name") == code and _field(action, "writable") is False
                        and "W" in str(_field(action, "rewriteFields"))
                        for rule in rules for action in _field(rule, "actions") or [])
                and code not in self._modifier_locks()[0])

    @property
    def eco_on(self) -> bool | None:
        return _flag(self._raw.get(TECHLINE_ECO)) if self._has_eco else None

    def can_set_eco(self) -> bool:
        return self.eco_on is not None and self._can_write("ch", TECHLINE_ECO)

    async def set_eco_on(self, enabled: bool) -> None:
        if not self.can_set_eco():
            raise HaierCommandLocked(translation_domain=C.DOMAIN, translation_key="boiler_eco_unavailable")
        await self._send_single_command({"commandName": TECHLINE_ECO, "value": "1" if enabled else "0"})

    def can_set_temperature(self, circuit: str) -> bool:
        target = self._writable_target(circuit)
        return (bool(target) and self.temperature_bounds(circuit) is not None
                and self.target_temperature(circuit) is not None and self._can_write(circuit, str(target["name"])))

    async def set_temperature(self, circuit: str, value: float) -> None:
        limits = self.temperature_bounds(circuit)
        if not self.can_set_temperature(circuit) or limits is None:
            raise HaierCommandLocked(translation_domain=C.DOMAIN, translation_key="boiler_setpoint_unavailable")
        low, high, step = limits
        temperature = _number(value)
        position = (temperature - low) / step if temperature is not None else float("nan")
        # HA may convert a user value from Fahrenheit. Accept round-off around
        # a valid step, and always send the actual step value to the boiler.
        on_grid = low + round(position) * step if isfinite(position) else None
        if on_grid is None or not low <= on_grid <= high or not isclose(position, round(position), rel_tol=0, abs_tol=1e-8):
            raise HaierCommandLocked(
                translation_domain=C.DOMAIN,
                translation_key="value_not_allowed",
                translation_placeholders={"device": str(self.device_name), "attribute": circuit.upper(),
                                          "value": str(value), "allowed": f"{low:g}…{high:g} °C ({step:g} °C)"},
            )
        # Both setpoints use individual commands (operationType I).
        await self._send_single_command({
            "commandName": str(self._writable_target(circuit)["name"]), "value": format_number(on_grid),
        })

    def create_entities_climate(self) -> list:
        from .climate import HaierBoilerHeating

        return [HaierBoilerHeating(self)] if self._writable_target("ch") else []

    def create_entities_switch(self) -> list:
        from .switch import HaierBoilerEcoSwitch

        return [HaierBoilerEcoSwitch(self)] if self._has_eco else []

    def create_entities_water_heater(self) -> list:
        from .water_heater import HaierBoilerTank

        return [HaierBoilerTank(self)] if self._writable_target("dhw") else []

    def create_entities_number(self) -> list:
        from .number import HaierBoilerSetpoint

        return [HaierBoilerSetpoint(self, circuit) for circuit in CIRCUITS if self._writable_target(circuit)]

    def create_entities_sensor(self) -> list:
        from .sensor import HaierBoilerModulationSensor, HaierBoilerTemperatureSensor

        sensors: list = [HaierBoilerTemperatureSensor(self, circuit) for circuit in CIRCUITS
                         if self._attr(circuit, "currentTemperature")]
        if "modulation" in self._burner:
            sensors.append(HaierBoilerModulationSensor(self))
        return sensors

    def create_entities_binary_sensor(self) -> list:
        from .binary_sensor import (
            HaierBoilerFlameSensor,
            HaierBoilerPowerSensor,
            HaierBoilerProblemSensor,
            HaierConnectivitySensor,
            HaierFirmwareUpdateSensor,
        )

        sensors: list = [
            HaierConnectivitySensor(self),
            HaierBoilerProblemSensor(self),
            HaierFirmwareUpdateSensor(self),
            HaierBoilerPowerSensor(self),
        ]
        if "flame" in self._burner:
            sensors.append(HaierBoilerFlameSensor(self))
        return sensors
