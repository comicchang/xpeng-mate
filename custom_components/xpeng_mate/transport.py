"""Transport layer for XPengMate integration.

Defines the RequestTransport protocol, an OfflineTransport (dry-run preview
without sockets), and a read-only SqliteBridgeTransport that reads the latest
telemetry snapshot written by the ``xpengmate`` collector daemon.

No verified live HTTP transport is implemented here — that remains gated on
wire-verified control routes, signer, and device-window validation.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

_LOGGER = logging.getLogger(__name__)

_STATUS_PATH = "/xp-cs-app-boot/app/vehicle/status"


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
