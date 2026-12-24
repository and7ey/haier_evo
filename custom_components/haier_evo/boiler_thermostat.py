"""Temperature controls shared by the two thermostat cards of an Evo gas boiler."""
from __future__ import annotations

from typing import Any

from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError

from . import const as C  # noqa: N812
from .device_gb import HaierGB
from .entity import HaierEntity


class HaierBoilerThermostat(HaierEntity):
    _device: HaierGB
    _circuit: str
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_temperature_unit = UnitOfTemperature.CELSIUS

    @property
    def available(self) -> bool:
        return (self._device.available and self._device.connected and self._device.link_status != "LOST"
                and self._device.circuit_enabled(self._circuit) is not None
                and self._device.temperature_bounds(self._circuit) is not None)

    @property
    def native_current_temperature(self) -> float | None:
        return self._device.current_temperature(self._circuit)

    @property
    def native_target_temperature(self) -> float | None:
        # HA renders the dial read-only with no target. Keep the actual
        # temperature and circuit state visible while Evo blocks changes.
        if not self._device.can_set_temperature(self._circuit):
            return None
        return self._device.target_temperature(self._circuit)

    # Home Assistant 2026.9–10 reads the pre-native properties.
    current_temperature = native_current_temperature
    target_temperature = native_target_temperature

    @property
    def min_temp(self) -> float:
        bounds = self._device.temperature_bounds(self._circuit)
        return bounds[0] if bounds else 0

    @property
    def max_temp(self) -> float:
        bounds = self._device.temperature_bounds(self._circuit)
        return bounds[1] if bounds else 0

    @property
    def target_temperature_step(self) -> float:
        bounds = self._device.temperature_bounds(self._circuit)
        return bounds[2] if bounds else 1

    async def async_set_temperature(self, **kwargs: Any) -> None:
        # Both set_temperature services also accept a mode. Never execute
        # just the temperature half of a request to change modes.
        if kwargs.get("hvac_mode") is not None or kwargs.get("operation_mode") is not None:
            raise ServiceValidationError(translation_domain=C.DOMAIN, translation_key="boiler_mode_read_only")
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self._device.set_temperature(self._circuit, temperature)
