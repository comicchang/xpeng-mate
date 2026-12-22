"""Transport layer for XPengMate integration.

Defines the RequestTransport protocol, an OfflineTransport (dry-run preview
without sockets), and a read-only SqliteBridgeTransport that reads the latest
telemetry snapshot written by the ``xpengmate`` collector daemon.

No verified live HTTP transport is implemented here — that remains gated on
wire-verified control routes, signer, and device-window validation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

_LOGGER = logging.getLogger(__name__)

_STATUS_PATH = "/xp-cs-app-boot/app/vehicle/status"

_DOOR_AJAR_KEYS = (
    "driver_door_ajar_st",
    "passenger_door_ajar_st",
    "rear_left_door_ajar_st",
    "rear_right_door_ajar_st",
)
_WINDOW_POSITION_KEYS = (
    "front_left_window_position",
    "front_right_window_position",
    "rear_left_window_position",
    "rear_right_window_position",
)


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _nonneg_float(value: object) -> float | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    return num if num >= 0 else None


def _nonneg_int(value: object) -> int | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if num < 0 or not num.is_integer():
        return None
    return int(num)


def _cabin_temp(value: object) -> float | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if not (-60.0 <= num <= 100.0):
        return None
    return None if num == -1 else num


def _cabin_temp_float(value: object) -> float | None:
    """Parse high-precision ``hvac_inner_temp_float`` (allows real -1.0/-1.5 °C)."""
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    return num if -60.0 <= num <= 100.0 else None


def _strict_bool_01(value: object) -> bool | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
    return None


def _any_door_open(door: Mapping[str, object]) -> bool | None:
    states = [s for key in _DOOR_AJAR_KEYS if (s := _strict_bool_01(door.get(key))) is not None]
    if not states:
        return None
    return any(states)


def _any_window_open(window: Mapping[str, object]) -> bool | None:
    """Return True if any reported window is below 100% closed.

    Live XPeng telemetry encodes window position as percent closed:
    ``100`` = fully closed, ``0..99`` = open/ajar, and out-of-range
    sentinels (``< 0`` or ``> 100``, e.g. ``255``) are ignored.
    """
    vals = [
        v
        for key in _WINDOW_POSITION_KEYS
        if (v := _nonneg_float(window.get(key))) is not None and v <= 100.0
    ]
    if not vals:
        return None
    return any(v < 100.0 for v in vals)


def _trunk_open_state(door: Mapping[str, object]) -> bool | None:
    """Resolve trunk open state from ``trunk_ajar_st`` or ``trunk_ajar_st_new``.

    Legacy ``trunk_ajar_st`` uses ``0`` = closed, ``1`` = open.
    Newer ``trunk_ajar_st_new`` (observed on live F30) uses ``1`` = closed,
    ``2`` = open, ``0`` = unknown.
    """
    legacy = _strict_bool_01(door.get("trunk_ajar_st"))
    if legacy is not None:
        return legacy
    new_val = door.get("trunk_ajar_st_new")
    if isinstance(new_val, bool) or not isinstance(new_val, int):
        return None
    if new_val == 1:
        return False
    if new_val == 2:
        return True
    return None


def _sentry_mode_enabled(value: object) -> bool | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if num < 0:
        return None
    return num > 0


def extract_raw_telemetry(raw: Mapping[str, object]) -> dict[str, object]:
    """Extract optional fail-closed telemetry fields from a raw ``st=19`` payload."""
    out: dict[str, object] = {}
    inst = raw.get("instant") if isinstance(raw.get("instant"), Mapping) else raw
    inter = raw.get("interval") if isinstance(raw.get("interval"), Mapping) else {}

    odo = inst.get("odometer") if isinstance(inst.get("odometer"), Mapping) else {}
    chg = inst.get("charge") if isinstance(inst.get("charge"), Mapping) else {}
    hvac = inst.get("hvac") if isinstance(inst.get("hvac"), Mapping) else {}
    door = inst.get("door") if isinstance(inst.get("door"), Mapping) else {}
    win = inst.get("window") if isinstance(inst.get("window"), Mapping) else {}
    ext = inst.get("ext") if isinstance(inst.get("ext"), Mapping) else {}
    inter_chg = inter.get("charge") if isinstance(inter.get("charge"), Mapping) else {}

    mileage = _nonneg_float(odo.get("total_mileage"))
    if mileage is not None:
        out["total_mileage"] = mileage

    cabin = _cabin_temp_float(hvac.get("hvac_inner_temp_float"))
    if cabin is None:
        cabin = _cabin_temp(hvac.get("hvac_inner_temp"))
    if cabin is not None:
        out["cabin_temp"] = cabin

    power_kw = _nonneg_float(inter_chg.get("power"))
    if power_kw is None:
        power_kw = _nonneg_float(inter_chg.get("charge_rate"))
    if power_kw is not None:
        out["charge_power_kw"] = power_kw

    voltage = _nonneg_float(inter_chg.get("voltage"))
    if voltage is not None:
        out["charge_voltage"] = voltage

    current = _nonneg_float(inter_chg.get("electricity"))
    if current is not None:
        out["charge_current"] = current

    minutes_rem = _nonneg_int(chg.get("time_to_complete_charge_min"))
    if minutes_rem is not None:
        out["charge_minutes_remaining"] = minutes_rem

    trunk_open = _trunk_open_state(door)
    if trunk_open is not None:
        out["trunk_open"] = trunk_open

    doors_open = _any_door_open(door)
    if doors_open is not None:
        out["doors_open"] = doors_open

    windows_open = _any_window_open(win)
    if windows_open is not None:
        out["windows_open"] = windows_open

    sentry = _sentry_mode_enabled(ext.get("sentinel_mode_sensitivity"))
    if sentry is not None:
        out["sentry_mode"] = sentry

    return out


class NoVerifiedTransportError(RuntimeError):
    """No verified transport is injected; network access is disabled.

    Subclasses ``RuntimeError`` for backward compatibility.  Code that must
    not swallow unrelated runtime failures catches this type specifically.
    """


@runtime_checkable
class RequestTransport(Protocol):
    """Async transport interface for XPeng API requests.

    Implementations MUST be safe to call without side-effects on the
    network unless explicitly documented otherwise.
    """

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_data: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Execute an API request and return the unwrapped data payload."""
        ...  # pragma: no cover


class OfflineTransport:
    """Returns sanitised offline preview data — never opens a socket.

    Every response carries ``dry_run=True``, ``network="disabled"``,
    and ``sendable=False`` so callers know the data is not from a real
    server.
    """

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_data: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Return a dry-run preview envelope."""
        _LOGGER.debug("OfflineTransport: %s %s (dry-run)", method, path)
        return {
            "dry_run": True,
            "network": "disabled",
            "sendable": False,
            "method": method,
            "path": path,
        }


class SqliteBridgeTransport:
    """Read-only bridge reading latest telemetry from ``xpengmate.db``.

    Connects the Home Assistant integration to the local SQLite database
    maintained by ``xpengmate collect`` / ``xpengmate daemon`` without opening
    any network socket.  Mutating routes remain fail-closed (``sendable=False``).
    """

    def __init__(self, db_path: str | Path, *, vin: str | None = None) -> None:
        self._db_path = Path(db_path)
        self._vin = (vin or "").strip() or None

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _read_latest_status(self) -> dict[str, object]:
        if not self._db_path.is_file():
            return {"source": "sqlite", "sendable": False}
        uri = f"{self._db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            conn.row_factory = sqlite3.Row
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(vehicle_states)").fetchall()
            }
            if not cols:
                return {"source": "sqlite", "sendable": False}

            wanted = [
                c
                for c in (
                    "vin",
                    "observed_at",
                    "total_mileage",
                    "available_distance",
                    "battery_soc",
                    "charging",
                    "driver_door_lock_st",
                    "hvac_on",
                    "tire_fl",
                    "tire_fr",
                    "tire_rl",
                    "tire_rr",
                    "latitude",
                    "longitude",
                    "raw_json",
                )
                if c in cols
            ]
            select_list = ", ".join(wanted)
            if self._vin and "vin" in cols:
                row = conn.execute(
                    f"SELECT {select_list} FROM vehicle_states "
                    "WHERE vin = ? ORDER BY observed_at DESC LIMIT 1",
                    (self._vin,),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT {select_list} FROM vehicle_states "
                    "ORDER BY observed_at DESC LIMIT 1"
                ).fetchone()
            if row is None:
                return {"source": "sqlite", "sendable": False}

            out: dict[str, object] = {"source": "sqlite", "sendable": False}
            keys = set(row.keys())
            if "battery_soc" in keys and row["battery_soc"] is not None:
                out["batteryLevel"] = row["battery_soc"]
            if "available_distance" in keys and row["available_distance"] is not None:
                out["remainRange"] = row["available_distance"]
            if "charging" in keys and row["charging"] is not None:
                out["chargeStatus"] = 1 if row["charging"] else 0
            if (
                "driver_door_lock_st" in keys
                and row["driver_door_lock_st"] is not None
            ):
                out["lockStatus"] = row["driver_door_lock_st"]
            if "hvac_on" in keys and row["hvac_on"] is not None:
                out["acStatus"] = row["hvac_on"]
            for tire_key in ("tire_fl", "tire_fr", "tire_rl", "tire_rr"):
                if tire_key in keys and row[tire_key] is not None:
                    out[tire_key] = row[tire_key]
            if "latitude" in keys and row["latitude"] is not None:
                out["latitude"] = row["latitude"]
            if "longitude" in keys and row["longitude"] is not None:
                out["longitude"] = row["longitude"]
            if "total_mileage" in keys and row["total_mileage"] is not None:
                col_mileage = _nonneg_float(row["total_mileage"])
                if col_mileage is not None:
                    out["total_mileage"] = col_mileage
            if "raw_json" in keys and row["raw_json"]:
                try:
                    raw = json.loads(row["raw_json"])
                except (TypeError, ValueError):
                    raw = None
                if isinstance(raw, dict):
                    inst = raw.get("instant") if isinstance(raw.get("instant"), dict) else raw
                    chg = inst.get("charge") if isinstance(inst.get("charge"), dict) else {}
                    hvac = inst.get("hvac") if isinstance(inst.get("hvac"), dict) else {}
                    gun = chg.get("charge_gun_status")
                    if isinstance(gun, (int, float)) and not isinstance(gun, bool):
                        out["plugStatus"] = 1 if gun > 0 else 0
                    hvac_temp = hvac.get("hvac_temp")
                    if isinstance(hvac_temp, (int, float)) and not isinstance(hvac_temp, bool):
                        out["acTemperature"] = float(hvac_temp)
                    inter = raw.get("interval") if isinstance(raw.get("interval"), dict) else {}
                    drv = inter.get("drive") if isinstance(inter.get("drive"), dict) else {}
                    glat = drv.get("latitude")
                    glon = drv.get("longitude")
                    if (
                        drv.get("coordType") == 2
                        and drv.get("coordValid") != 0
                        and isinstance(glat, (int, float))
                        and isinstance(glon, (int, float))
                        and not isinstance(glat, bool)
                        and not isinstance(glon, bool)
                        and (glat != 0 or glon != 0)
                    ):
                        out["gcj02_latitude"] = round(float(glat), 6)
                        out["gcj02_longitude"] = round(float(glon), 6)
                    for key, value in extract_raw_telemetry(raw).items():
                        if key not in out:
                            out[key] = value
            return out
        except sqlite3.Error as exc:
            _LOGGER.warning("SqliteBridgeTransport read failed: %s", exc)
            return {"source": "sqlite", "sendable": False}
        finally:
            conn.close()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_data: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Return latest SQLite status snapshot; refuse mutating routes."""
        if path == _STATUS_PATH:
            return await asyncio.to_thread(self._read_latest_status)
        _LOGGER.debug(
            "SqliteBridgeTransport: refusing non-status route %s %s", method, path
        )
        return {
            "dry_run": True,
            "network": "disabled",
            "sendable": False,
            "method": method,
            "path": path,
        }
