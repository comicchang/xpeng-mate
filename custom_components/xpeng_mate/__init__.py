"""XPengMate: vehicle telemetry integration for Home Assistant."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .models import VehicleStatus
from .transport import OfflineTransport, RequestTransport, SqliteBridgeTransport
from .xpeng_client import XPengClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.LOCK,
    Platform.CLIMATE,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    *(
        [Platform.DEVICE_TRACKER]
        if hasattr(Platform, "DEVICE_TRACKER")
        else []
    ),
]

_CONTROL_SERVICES: tuple[str, ...] = (
    "find_vehicle",
    "whistle",
    "double_flash",
    "open_trunk",
    "close_trunk",
    "start_vehicle",
    "start_charging",
    "stop_charging",
)


def _resolve_client(hass: HomeAssistant, call: Any) -> XPengClient:
    """Resolve the target XPengClient dynamically from active config entries."""
    entries = hass.data.get(DOMAIN, {})
    if not entries:
        raise HomeAssistantError("No active XPengMate config entries loaded")

    call_data = getattr(call, "data", None) or {}
    entry_id = call_data.get("entry_id")
    if entry_id is not None:
        entry_data = entries.get(entry_id)
        if entry_data is None:
            raise HomeAssistantError(
                f"XPengMate config entry '{entry_id}' is not loaded"
            )
        return entry_data["client"]

    if len(entries) == 1:
        return next(iter(entries.values()))["client"]

    _LOGGER.debug(
        "XPeng: multiple entries loaded without entry_id; routing to first active entry"
    )
    return next(iter(entries.values()))["client"]


def _make_service_handler(hass: HomeAssistant, method_name: str) -> Any:
    """Build a domain-level service handler bound to a client method name."""

    async def _handle_service(call: Any) -> None:
        client = _resolve_client(hass, call)
        await getattr(client, method_name)()

    return _handle_service


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up XPengMate from a config entry.

    This is the sole owner of the DataUpdateCoordinator.  If a supported
    transport is not configured, the integration fails closed — no
    entities are registered and no network requests are made.
    """
    data_dir = entry.data["data_dir"]
    scan_interval = entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL)

    # --- Transport gate: fail closed when no supported transport ---------
    transport: RequestTransport | None = None
    transport_type = entry.data.get("transport") or entry.options.get("transport")
    require_tokens = True

    if transport_type == "offline":
        transport = OfflineTransport()
    elif transport_type == "sqlite":
        db_path_raw = (
            entry.data.get("db_path")
            or entry.options.get("db_path")
            or str(Path(data_dir) / "xpengmate.db")
        )
        db_path = Path(db_path_raw)
        if not db_path.is_file():
            _LOGGER.error(
                "XPeng: sqlite database %s not found for entry %s",
                db_path,
                entry.entry_id,
            )
            return False
        vin = entry.data.get("vin") or entry.options.get("vin") or None
        transport = SqliteBridgeTransport(db_path, vin=vin)
        require_tokens = False
    elif transport_type is None:
        _LOGGER.error(
            "XPeng: no verified transport configured for entry %s; "
            "network access is disabled.  Set transport='offline' (preview) "
            "or transport='sqlite' (local collector DB) in config.",
            entry.entry_id,
        )
        return False
    else:
        _LOGGER.error(
            "XPeng: unknown transport type %r for entry %s; "
            "only 'offline' and 'sqlite' are currently supported.",
            transport_type,
            entry.entry_id,
        )
        return False

    # --- Client setup ---------------------------------------------------
    # session parameter is retained for interface compat but unused when
    # transport is injected.
    client = XPengClient(
        session=None,
        data_dir=data_dir,
        scan_interval=scan_interval,
        transport=transport,
        require_tokens=require_tokens,
    )

    if not await client.async_setup():
        _LOGGER.error("XPeng client setup failed — check data_dir and tokens")
        return False

    # --- Single coordinator for all platforms ---------------------------
    coordinator: DataUpdateCoordinator[VehicleStatus] = DataUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        name="xpeng_mate_vehicle",
        update_method=client.async_update,
        update_interval=timedelta(seconds=scan_interval),
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # --- Register domain-level custom services --------------------------
    # Handlers resolve the active client from hass.data at call time so
    # multiple config entries never stale-bind to an unloaded entry.
    for svc_name in _CONTROL_SERVICES:
        if not hass.services.has_service(DOMAIN, svc_name):
            hass.services.async_register(
                DOMAIN,
                svc_name,
                _make_service_handler(hass, f"async_{svc_name}"),
            )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    Shuts down the coordinator and removes the entry data.
    """
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry_data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if entry_data is not None:
            coordinator: DataUpdateCoordinator = entry_data["coordinator"]
            await coordinator.async_shutdown()
        # Unregister services if this was the last entry
        if not hass.data.get(DOMAIN):
            for svc_name in _CONTROL_SERVICES:
                hass.services.async_remove(DOMAIN, svc_name)
    return unload_ok
