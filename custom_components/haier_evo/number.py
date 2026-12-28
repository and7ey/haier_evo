"""Editable temperature setpoints in the Evo app."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant

from .entity import HaierEntity, async_setup_platform

if TYPE_CHECKING:
    from .device_gb import HaierGB


async def async_setup_entry(hass: HomeAssistant, config_entry, async_add_entities) -> None:
    async_setup_platform(hass, config_entry, async_add_entities, "number")


class HaierBoilerSetpoint(HaierEntity, NumberEntity):
    _device: HaierGB
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, device: HaierGB, circuit: str) -> None:
        super().__init__(device)
        self._circuit = circuit
        self._attr_translation_key = f"boiler_{circuit}_setpoint"
        self._attr_unique_id = f"{device.device_id}_{device.device_model}_{circuit}_setpoint"

    @property
    def available(self) -> bool:
        return self._device.can_set_temperature(self._circuit)

    @property
    def native_value(self) -> float | None:
        return self._device.target_temperature(self._circuit)

    @property
    def native_min_value(self) -> float:
        bounds = self._device.temperature_bounds(self._circuit)
        return bounds[0] if bounds else 0

    @property
    def native_max_value(self) -> float:
        bounds = self._device.temperature_bounds(self._circuit)
        return bounds[1] if bounds else 0

    @property
    def native_step(self) -> float:
        bounds = self._device.temperature_bounds(self._circuit)
        return bounds[2] if bounds else 1

    async def async_set_native_value(self, value: float) -> None:
        await self._device.set_temperature(self._circuit, value)
