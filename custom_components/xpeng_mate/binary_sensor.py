"""Binary sensor platform for XPengMate."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import vehicle_device_info
from .models import VehicleStatus

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up XPengMate binary sensors from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator = entry_data["coordinator"]

    async_add_entities(
        [
            XPengIsLocked(coordinator, entry),
            XPengIsCharging(coordinator, entry),
            XPengIsPluggedIn(coordinator, entry),
            XPengTrunkOpen(coordinator, entry),
            XPengDoorsOpen(coordinator, entry),
            XPengWindowsOpen(coordinator, entry),
            XPengSentryMode(coordinator, entry),
        ]
    )


class XPengBinaryBase(CoordinatorEntity, BinarySensorEntity):
    """Base for XPengMate binary sensors.

    ``key`` is both the stable unique-id suffix and the translation key
    (``entity.binary_sensor.<key>.name`` in strings.json).
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: Any, entry: ConfigEntry, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = vehicle_device_info(entry)

    @property
    def data(self) -> VehicleStatus:
        return self.coordinator.data


class XPengIsLocked(XPengBinaryBase):
    """Lock state. Uses the LOCK device class, so ``on`` means unlocked."""

    _attr_device_class = BinarySensorDeviceClass.LOCK
    _attr_icon = "mdi:car-key"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "is_locked")

    @property
    def is_on(self) -> bool | None:
        """Return True when UNLOCKED (HA LOCK device class: on = unlocked)."""
        locked = self.data.is_locked
        if locked is None:
            return None
        return not locked


class XPengIsCharging(XPengBinaryBase):
    """Whether the vehicle is actively charging."""

    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING
    _attr_icon = "mdi:battery-charging"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "is_charging")

    @property
    def is_on(self) -> bool | None:
        """None (unknown) until the vehicle reports its charging state."""
        return self.data.is_charging


class XPengIsPluggedIn(XPengBinaryBase):
    """Whether the vehicle is plugged in."""

    _attr_device_class = BinarySensorDeviceClass.PLUG
    _attr_icon = "mdi:ev-plug-type2"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "is_plugged_in")

    @property
    def is_on(self) -> bool | None:
        """None (unknown) until the vehicle reports its plug state."""
        return self.data.is_plugged_in


class XPengTrunkOpen(XPengBinaryBase):
    """Whether the trunk is open."""

    _attr_device_class = BinarySensorDeviceClass.OPENING
    _attr_icon = "mdi:car-back"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "trunk_open")

    @property
    def is_on(self) -> bool | None:
        return self.data.trunk_open


class XPengDoorsOpen(XPengBinaryBase):
    """Whether any vehicle door is open."""

    _attr_device_class = BinarySensorDeviceClass.DOOR
    _attr_icon = "mdi:car-door"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "doors_open")

    @property
    def is_on(self) -> bool | None:
        return self.data.doors_open


class XPengWindowsOpen(XPengBinaryBase):
    """Whether any vehicle window is open."""

    _attr_device_class = BinarySensorDeviceClass.WINDOW
    _attr_icon = "mdi:window-open-variant"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "windows_open")

    @property
    def is_on(self) -> bool | None:
        return self.data.windows_open


class XPengSentryMode(XPengBinaryBase):
    """Whether sentry mode is active."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_icon = "mdi:shield-car"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "sentry_mode")

    @property
    def is_on(self) -> bool | None:
        return self.data.sentry_mode
