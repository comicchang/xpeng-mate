"""Switch platform for Xpeng Mate: charge start/stop control."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import vehicle_device_info

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Xpeng Mate charging switch from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    client = entry_data["client"]
    coordinator = entry_data["coordinator"]

    async_add_entities([XPengChargingSwitch(coordinator, entry, client)])


class XPengChargingSwitch(CoordinatorEntity, SwitchEntity):
    """Start/stop charging switch; on mirrors ``is_charging``."""

    _attr_has_entity_name = True
    _attr_translation_key = "charging"
    _attr_icon = "mdi:battery-charging"

    def __init__(
        self,
        coordinator: Any,
        entry: ConfigEntry,
        client: Any,
    ) -> None:
        super().__init__(coordinator)
        self._coordinator = coordinator
        self._client = client
        self._attr_unique_id = f"{entry.entry_id}_charging_switch"
        self._attr_device_info = vehicle_device_info(entry)

    @property
    def is_on(self) -> bool | None:
        """None (unknown) until the vehicle reports its charging state."""
        return self._coordinator.data.is_charging

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start charging (through the client's control gate)."""
        await self._client.async_start_charging()
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop charging (through the client's control gate)."""
        await self._client.async_stop_charging()
        await self._coordinator.async_request_refresh()
