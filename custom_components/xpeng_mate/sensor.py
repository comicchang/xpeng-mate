"""Sensor platform for XPengMate."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfLength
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
    """Set up XPengMate sensors from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator = entry_data["coordinator"]

    async_add_entities(
        [
            XPengBatterySensor(coordinator, entry),
            XPengRangeSensor(coordinator, entry),
            XPengChargeStatusSensor(coordinator, entry),
            XPengLocationSensor(coordinator, entry),
            XPengTirePressureFLSensor(coordinator, entry),
            XPengTirePressureFRSensor(coordinator, entry),
            XPengTirePressureRLSensor(coordinator, entry),
            XPengTirePressureRRSensor(coordinator, entry),
        ]
    )


class XPengBaseSensor(CoordinatorEntity, SensorEntity):
    """Base class for XPengMate sensors.

    ``key`` is both the stable unique-id suffix and the translation key
    (``entity.sensor.<key>.name`` in strings.json).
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


class XPengBatterySensor(XPengBaseSensor):
    """Battery level sensor."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "battery")

    @property
    def native_value(self) -> int | None:
        return self.data.battery_level

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"unit_status": "unconfirmed"}


class XPengRangeSensor(XPengBaseSensor):
    """Remaining range sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:road-variant"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "range")

    @property
    def native_value(self) -> int | None:
        return self.data.range_km

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"unit_status": "unconfirmed"}


class XPengChargeStatusSensor(XPengBaseSensor):
    """Charge status sensor."""

    _attr_icon = "mdi:battery-charging"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "charge_status")

    @property
    def native_value(self) -> str | None:
        return self.data.charge_status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "is_charging": self.data.is_charging,
            "is_plugged_in": self.data.is_plugged_in,
        }


class XPengLocationSensor(XPengBaseSensor):
    """Vehicle location sensor."""

    _attr_icon = "mdi:car"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "location")

    @property
    def native_value(self) -> str | None:
        if self.data.latitude is not None and self.data.longitude is not None:
            return f"{self.data.latitude}, {self.data.longitude}"
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.latitude is not None:
            attrs["latitude"] = self.data.latitude
        if self.data.longitude is not None:
            attrs["longitude"] = self.data.longitude
        if self.data.last_update is not None:
            attrs["last_update"] = datetime.fromtimestamp(
                self.data.last_update, tz=timezone.utc
            ).isoformat()
        return attrs


class XPengTirePressureSensor(XPengBaseSensor):
    """Tire-pressure sensor for one corner — unverified.

    Unit and verb semantics are not verified, so no unit of measurement
    and no device class are claimed, values are shown raw, and every
    entity carries ``unverified`` in its extra state attributes.  A
    ``None`` reading stays ``None`` (HA shows unknown); it never falls
    back to 0.
    """

    _attr_icon = "mdi:gauge"

    _corner: str = ""

    def __init__(self, coordinator: Any, entry: ConfigEntry, corner: str, key: str) -> None:
        super().__init__(coordinator, entry, key)
        # No strings.json entry for tire_pressure_*: a translation_key would
        # trip HA's unit-translation validation (ValueError before add).
        # Use a literal name carrying the unverified marker instead.
        self._attr_translation_key = None
        self._attr_name = f"Tire pressure {corner[-2:].upper()} (unverified)"
        self._corner = corner

    @property
    def native_value(self) -> float | None:
        return getattr(self.data, self._corner, None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"unverified": True, "verification_status": "unverified"}


class XPengTirePressureFLSensor(XPengTirePressureSensor):
    """Front-left tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_fl", "tire_pressure_fl")


class XPengTirePressureFRSensor(XPengTirePressureSensor):
    """Front-right tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_fr", "tire_pressure_fr")


class XPengTirePressureRLSensor(XPengTirePressureSensor):
    """Rear-left tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_rl", "tire_pressure_rl")


class XPengTirePressureRRSensor(XPengTirePressureSensor):
    """Rear-right tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_rr", "tire_pressure_rr")
