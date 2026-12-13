"""Shared entity helpers for the XPengMate integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


def vehicle_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Return the device that groups all entities of one config entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Xpeng vehicle",
        manufacturer="XPeng",
    )
