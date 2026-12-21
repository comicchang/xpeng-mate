"""Climate platform for Xpeng Mate: air-conditioning state and control."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import vehicle_device_info

_LOGGER = logging.getLogger(__name__)

DEFAULT_TEMP = 24.0
MIN_TEMP = 16.0
MAX_TEMP = 32.0
TEMP_STEP = 0.5


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Xpeng Mate climate from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    client = entry_data["client"]
    coordinator = entry_data["coordinator"]

    async_add_entities([XPengClimate(coordinator, entry, client)])


class XPengClimate(CoordinatorEntity, ClimateEntity):
    """Vehicle air-conditioning control."""

    _attr_has_entity_name = True
    _attr_translation_key = "air_conditioning"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP
    _attr_target_temperature_step = TEMP_STEP
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_hvac_modes = [HVACMode.COOL, HVACMode.OFF]
    _attr_icon = "mdi:air-conditioner"

    def __init__(
        self,
        coordinator: Any,
        entry: ConfigEntry,
        client: Any,
    ) -> None:
        super().__init__(coordinator)
        self._client = client
        self._attr_unique_id = f"{entry.entry_id}_climate"
        self._attr_device_info = vehicle_device_info(entry)
        self._target_temp = DEFAULT_TEMP

    @property
    def hvac_mode(self) -> HVACMode | None:
        """None (unknown) until the vehicle reports its climate state."""
        running = self.coordinator.data.is_climate_on
        if running is None:
            return None
        return HVACMode.COOL if running else HVACMode.OFF

    @property
    def target_temperature(self) -> float | None:
        """Target temperature, or None (unknown) until the vehicle reports one.

        Unknown must not be papered over with the local default: a
        displayed 24.0 would claim the car was asked for a temperature
        it may never have received.
        """
        return self.coordinator.data.climate_temp

    @property
    def current_temperature(self) -> float | None:
        """Cabin temperature in Celsius, or None (unknown) until reported."""
        return self.coordinator.data.cabin_temp

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode."""
        if hvac_mode == HVACMode.OFF:
            await self._client.async_climate_off()
        else:
            temp = self.target_temperature or self._target_temp or DEFAULT_TEMP
            await self._client.async_climate_on(temp)
        await self.coordinator.async_request_refresh()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperature (validated within safe HVAC bounds)."""
        raw = kwargs.get(ATTR_TEMPERATURE, DEFAULT_TEMP)
        temp = float(raw)
        if not (MIN_TEMP <= temp <= MAX_TEMP):
            raise ValueError(f"Temperature {temp} out of safe range [{MIN_TEMP}, {MAX_TEMP}]")
        self._target_temp = temp
        if self.hvac_mode != HVACMode.OFF:
            await self._client.async_set_temperature(temp)
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self) -> None:
        """Turn on the air conditioning."""
        temp = self.target_temperature or self._target_temp or DEFAULT_TEMP
        await self._client.async_climate_on(temp)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self) -> None:
        """Turn off the air conditioning."""
        await self._client.async_climate_off()
        await self.coordinator.async_request_refresh()
