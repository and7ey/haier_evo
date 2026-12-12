"""Heating and hot-water tank circuits on supported Haier gas boilers."""
from __future__ import annotations

from math import isclose, isfinite
from typing import Any

from . import config as CFG  # noqa: N812
from . import const as C  # noqa: N812
from .device import HaierCommandLocked, HaierDevice, _norm, device_part, format_number

SUPPORTED_MODELS = ("TechLine S 1.24TW", "GreenLine 1.30 TiW")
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


def _model(data: Any) -> str:
    model = _field(device_part(data), "info", "model")
    return model if isinstance(model, str) else ""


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
        return (*HaierDevice.description_signature(data), tuple(sorted(codes.items())), tuple(flags))

    @property
    def config(self) -> CFG.HaierDeviceConfig:
        return self._boiler_config

    def _load_config_from_attributes(self, data: dict) -> None:
        # These models have no legacy entity identifiers or YAML codes.
        self.device_model = _model(data)
        self._boiler_config = CFG.HaierDeviceConfig("GB")
        self._codes = _temperature_codes(data)
        for attr in device_part(data).get("attributes") or []:
            if isinstance(attr, dict):
                self._apply_value(attr.get("name"), attr.get("currentValue"))

    def update_from_backend(self, data: dict, *, requested_at: float | None = None) -> None:
        if not isinstance(data, dict) or (requested_at is not None and self.changed_at > requested_at):
            return
        self._raw.clear()
        # A model change schedules a rebuild. The old entities must never
        # address the new model: code 5 is a thermometer on one and a setpoint on the other.
        self._codes = _temperature_codes(data) if _model(data) == self.device_model else {}
        super().update_from_backend(data, requested_at=requested_at)

    def _handle_status_update(self, received_message: dict) -> None:
        if not self.synced:
            # A partial first push makes some values live, but cannot confirm the
            # power, limits, tank or interlocks from the saved description.
            self._raw.clear()
            self._alarms_known = False
        super()._handle_status_update(received_message)

    def _set_alarms(self, alarms: Any) -> None:
        self._alarms_known = isinstance(alarms, list)
        super()._set_alarms(alarms)

    def _attr(self, circuit: str, role: str) -> dict:
        code = self._codes.get((circuit, role))
        attr = self._cloud_attribute(code) if code is not None else {}
        return attr if attr.get("type") == "STEP" and attr.get("readable") is True else {}

    def _has_tank(self) -> bool:
        link = _field(self.status_data, "device", "dhwControl", "control", "tankStatus")
        attr = self._cloud_attribute(_field(link, "name"))
        return (_field(link, "type") == "LIST" and _field(link, "description") == "boilerType"
                and attr.get("type") == "LIST" and attr.get("readable") is True
                and _norm(self._raw.get(str(attr.get("name")))) == "1")

    def _temperature(self, circuit: str, role: str) -> float | None:
        if circuit == "dhw" and not self._has_tank():
            return None
        attr = self._attr(circuit, role)
        return _number(self._raw.get(attr["name"])) if attr else None

    def current_temperature(self, circuit: str) -> float | None:
        return self._temperature(circuit, "currentTemperature")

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

    def can_set_temperature(self, circuit: str) -> bool:
        target = self._writable_target(circuit)
        if (not target or not self.available or not self.connected or not self._haier.connected
                or device_part(self.status_data).get("status") != "ONLINE"
                or not self._alarms_known or self.link_status == "LOST" or self.temperature_bounds(circuit) is None
                or self.target_temperature(circuit) is None):
            return False
        # Only enable a circuit whose cloud description supplies its write locks.
        code = str(target["name"])
        rules = device_part(self.status_data).get("modifiers")
        return (isinstance(rules, list)
                and any(_field(action, "name") == code and _field(action, "writable") is False
                        for rule in rules for action in _field(rule, "actions") or [])
                and code not in self._modifier_locks()[0])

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

    def create_entities_number(self) -> list:
        from .number import HaierBoilerSetpoint

        return [HaierBoilerSetpoint(self, circuit) for circuit in CIRCUITS if self._writable_target(circuit)]

    def create_entities_sensor(self) -> list:
        from .sensor import HaierBoilerTemperatureSensor

        return [HaierBoilerTemperatureSensor(self, circuit) for circuit in CIRCUITS if self._attr(circuit, "currentTemperature")]
