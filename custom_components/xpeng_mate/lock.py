"""Lock platform for Xpeng Mate: door-lock state and control."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import vehicle_device_info

_LOGGER = logging.getLogger(__name__)

# OPEN is present in all HA versions; CLOSE was removed in newer HA cores
# (2024.x+) where "open" already covers the door-open action.
if hasattr(LockEntityFeature, "CLOSE"):
    _LOCK_FEATURES: LockEntityFeature = LockEntityFeature.OPEN | LockEntityFeature.CLOSE
else:
    _LOCK_FEATURES = LockEntityFeature.OPEN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Xpeng Mate lock from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    client = entry_data["client"]
    coordinator = entry_data["coordinator"]

    async_add_entities([XPengDoorLock(coordinator, entry, client)])


class XPengDoorLock(CoordinatorEntity, LockEntity):
    """Vehicle door lock."""

    _attr_has_entity_name = True
    _attr_translation_key = "door_lock"
    _attr_supported_features = _LOCK_FEATURES

    def __init__(
        self,
        coordinator: Any,
        entry: ConfigEntry,
        client: Any,
    ) -> None:
        super().__init__(coordinator)
        self._client = client
        self._attr_unique_id = f"{entry.entry_id}_door_lock"
        self._attr_device_info = vehicle_device_info(entry)

    @property
    def is_locked(self) -> bool | None:
        return self.coordinator.data.is_locked

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock the vehicle."""
        await self._client.async_lock()
        await self.coordinator.async_request_refresh()

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock the vehicle."""
        await self._client.async_unlock()
        await self.coordinator.async_request_refresh()

    async def async_open(self, **kwargs: Any) -> None:
        """Open (unlock) the vehicle."""
        await self.async_unlock(**kwargs)
