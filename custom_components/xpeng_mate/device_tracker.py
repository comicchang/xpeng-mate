"""Device tracker platform for XPengMate."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

try:
    from homeassistant.components.device_tracker import SourceType, TrackerEntity
except ImportError:  # pragma: no cover - fallback for older HA layout
    from homeassistant.components.device_tracker.config_entry import TrackerEntity
    from homeassistant.components.device_tracker.const import SourceType

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import vehicle_device_info
from .models import VehicleStatus


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up XPengMate device tracker from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator = entry_data["coordinator"]
    async_add_entities([XPengVehicleTracker(coordinator, entry)])


class XPengVehicleTracker(CoordinatorEntity, TrackerEntity):
    """Native GPS device tracker exposing WGS-84 coordinates."""

    _attr_has_entity_name = True
    _attr_translation_key = "vehicle_tracker"
    _attr_icon = "mdi:car-electric"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vehicle_tracker"
        self._attr_device_info = vehicle_device_info(entry)

    @property
    def data(self) -> VehicleStatus:
        return self.coordinator.data

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        return self.data.latitude

    @property
    def longitude(self) -> float | None:
        return self.data.longitude

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.gcj02_latitude is not None:
            attrs["gcj02_latitude"] = self.data.gcj02_latitude
        if self.data.gcj02_longitude is not None:
            attrs["gcj02_longitude"] = self.data.gcj02_longitude
        if self.data.last_update is not None:
            attrs["last_update"] = datetime.fromtimestamp(
                self.data.last_update, tz=timezone.utc
            ).isoformat()
        return attrs
