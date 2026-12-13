"""Local geofences: enter/exit events from a stream of position points.

Privacy boundary (risk register R12, 车辆位置与 VIN 隐私): position data stays
local. Nothing in this module publishes to MQTT, and :class:`FenceEvent` carries
only ``fence_id``, ``kind`` and ``ts`` — never coordinates. Fence definitions,
which contain home-style coordinates, are persisted only to the user-named local
file passed to :meth:`FenceSet.save`, written atomically with mode ``0600``.

Coordinate system: fences are stored in WGS84 decimal degrees.  XPeng vehicle
location telemetry in China uses GCJ-02 (confirmed by ``dale0525/XPeng``); call
:func:`gcj02_to_wgs84` or pass ``coord_system="gcj02"`` to
:meth:`FenceSet.evaluate` to convert incoming fixes before distance checks.

Boundary rule: a point at distance exactly equal to ``radius_m`` is *inside*
(``distance <= radius_m``). Fences are evaluated independently; a fence starts
in the *outside* state, so the first point that falls inside it emits ``enter``
and a first point outside emits nothing.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Protocol, Tuple, Union

from .errors import XPengMateError

#: Mean Earth radius in metres (IUGG), used by :func:`haversine_m`.
EARTH_RADIUS_M = 6_371_008.8

# Krasovsky 1940 ellipsoid parameters for standard GCJ-02 <-> WGS84 conversion.
_GCJ_A = 6_378_245.0
_GCJ_EE = 0.00669342162296594323


def _out_of_china(lat: float, lon: float) -> bool:
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = (
        -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y
        + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    )
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = (
        300.0 + x + 2.0 * y + 0.1 * x * x
        + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    )
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _gcj_delta(lat: float, lon: float) -> Tuple[float, float]:
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1.0 - _GCJ_EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_GCJ_A * (1.0 - _GCJ_EE)) / (magic * sqrt_magic) * math.pi)
    dlon = (dlon * 180.0) / (_GCJ_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return dlat, dlon


def wgs84_to_gcj02(lat: float, lon: float) -> Tuple[float, float]:
    """Convert a WGS84 ``(lat, lon)`` coordinate to GCJ-02 (unchanged outside China)."""
    lat_f, lon_f = _check_lat_lon(lat, lon)
    if _out_of_china(lat_f, lon_f):
        return lat_f, lon_f
    dlat, dlon = _gcj_delta(lat_f, lon_f)
    return lat_f + dlat, lon_f + dlon


def gcj02_to_wgs84(lat: float, lon: float) -> Tuple[float, float]:
    """Convert a GCJ-02 ``(lat, lon)`` coordinate to WGS84 (iterative inverse)."""
    lat_f, lon_f = _check_lat_lon(lat, lon)
    if _out_of_china(lat_f, lon_f):
        return lat_f, lon_f
    w_lat, w_lon = lat_f, lon_f
    for _ in range(4):
        g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
        w_lat += lat_f - g_lat
        w_lon += lon_f - g_lon
    return w_lat, w_lon

#: Event kinds emitted by :meth:`FenceSet.evaluate`.
KIND_ENTER = "enter"
KIND_EXIT = "exit"

#: Version tag written into the fence file; :meth:`FenceSet.load` rejects others.
FILE_FORMAT_VERSION = 1


class GeofenceFileError(XPengMateError):
    """A fence file exists but is not a valid fence document."""


class _HasLatLon(Protocol):
    lat: float
    lon: float


def _finite(name: str, value: Any) -> float:
    """Return ``value`` as a float, refusing bools, non-numbers and non-finite values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _check_lat_lon(lat: Any, lon: Any) -> Tuple[float, float]:
    lat_f = _finite("lat", lat)
    lon_f = _finite("lon", lon)
    if not -90.0 <= lat_f <= 90.0:
        raise ValueError(f"lat must be within [-90, 90], got {lat!r}")
    if not -180.0 <= lon_f <= 180.0:
        raise ValueError(f"lon must be within [-180, 180], got {lon!r}")
    return lat_f, lon_f


@dataclass(frozen=True)
class Point:
    """One position fix: WGS84 latitude/longitude plus an epoch-seconds timestamp."""

    lat: float
    lon: float
    ts: float

    def __post_init__(self) -> None:
        lat, lon = _check_lat_lon(self.lat, self.lon)
        object.__setattr__(self, "lat", lat)
        object.__setattr__(self, "lon", lon)
        object.__setattr__(self, "ts", _finite("ts", self.ts))

    def __repr__(self) -> str:
        # Coordinates are redacted from repr so that logs never carry a location.
        return f"Point(ts={self.ts!r}, <redacted>)"


@dataclass(frozen=True)
class Fence:
    """A circular fence: centre in WGS84 degrees [未验证], radius in metres > 0."""

    id: str
    name: str
    lat: float
    lon: float
    radius_m: float

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError(f"fence id must be a non-blank string, got {self.id!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"fence name must be a non-blank string, got {self.name!r}")
        lat, lon = _check_lat_lon(self.lat, self.lon)
        radius = _finite("radius_m", self.radius_m)
        if radius <= 0.0:
            raise ValueError(f"radius_m must be > 0, got {self.radius_m!r}")
        object.__setattr__(self, "lat", lat)
        object.__setattr__(self, "lon", lon)
        object.__setattr__(self, "radius_m", radius)

    def __repr__(self) -> str:
        return f"Fence(id={self.id!r}, radius_m={self.radius_m!r}, <centre redacted>)"


@dataclass(frozen=True)
class FenceEvent:
    """A boundary crossing. Deliberately carries no coordinates (R12)."""

    fence_id: str
    kind: str
    ts: float


def haversine_m(p1: _HasLatLon, p2: _HasLatLon) -> float:
    """Great-circle distance in metres between two WGS84 points on a sphere.

    Accepts anything with ``lat`` and ``lon`` attributes (a :class:`Point` or a
    :class:`Fence`). Accuracy is about 0.5 % because the Earth is modelled as a
    sphere, which is ample for fence radii of tens of metres and up.
    """
    phi1 = math.radians(p1.lat)
    phi2 = math.radians(p2.lat)
    d_phi = phi2 - phi1
    d_lambda = math.radians(p2.lon - p1.lon)
    a = (math.sin(d_phi / 2.0) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2)
    # Clamp guards against floating-point drift pushing ``a`` just above 1.
    a = min(1.0, max(0.0, a))
    return 2.0 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


class FenceSet:
    """An ordered collection of fences plus the inside/outside state of each.

    :meth:`evaluate` is stateful: it remembers each fence's last state and emits
    an event only on a transition, so a run of consecutive inside points yields
    one ``enter`` and nothing more until the next ``exit``.
    """

    def __init__(self, fences: Iterable[Fence] = ()) -> None:
        self._fences: Tuple[Fence, ...] = tuple(fences)
        ids = [fence.id for fence in self._fences]
        if len(set(ids)) != len(ids):
            duplicates = sorted({i for i in ids if ids.count(i) > 1})
            raise ValueError(f"duplicate fence ids: {duplicates}")
        self._inside: Dict[str, bool] = {fence.id: False for fence in self._fences}

    @property
    def fences(self) -> Tuple[Fence, ...]:
        return self._fences

    def __len__(self) -> int:
        return len(self._fences)

    def evaluate(
        self, point: Point, *, coord_system: str = "wgs84"
    ) -> Tuple[FenceEvent, ...]:
        """Feed one point; return the transitions it caused, in fence order.

        An empty fence set always returns ``()``.  Pass ``coord_system="gcj02"``
        when ``point`` comes from China-region XPeng telemetry so it is
        converted to WGS84 before distance comparison.
        """
        cs = coord_system.strip().lower()
        if cs == "gcj02":
            w_lat, w_lon = gcj02_to_wgs84(point.lat, point.lon)
            eval_point = Point(lat=w_lat, lon=w_lon, ts=point.ts)
        elif cs == "wgs84":
            eval_point = point
        else:
            raise ValueError(
                f"unsupported coord_system {coord_system!r}; expected 'wgs84' or 'gcj02'"
            )
        events: List[FenceEvent] = []
        for fence in self._fences:
            inside = haversine_m(eval_point, fence) <= fence.radius_m
            if inside == self._inside[fence.id]:
                continue
            self._inside[fence.id] = inside
            kind = KIND_ENTER if inside else KIND_EXIT
            events.append(FenceEvent(fence_id=fence.id, kind=kind, ts=point.ts))
        return tuple(events)

    def save(self, path: Union[str, Path]) -> None:
        """Write the fence definitions to ``path`` atomically, mode ``0600``.

        The document is written to a temporary file in the same directory,
        fsynced and renamed over the target, so a crash leaves either the old
        file or the new one, never a truncated mix. Runtime inside/outside state
        is not persisted.
        """
        target = os.fspath(path)
        directory = os.path.dirname(os.path.abspath(target))
        payload = {
            "version": FILE_FORMAT_VERSION,
            "fences": [
                {"id": f.id, "name": f.name, "lat": f.lat, "lon": f.lon,
                 "radius_m": f.radius_m}
                for f in self._fences
            ],
        }
        fd, tmp_path = tempfile.mkstemp(prefix=".geofence-", suffix=".tmp", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise

    @classmethod
    def load(cls, path: Union[str, Path]) -> "FenceSet":
        """Read a fence file written by :meth:`save`.

        A missing file raises ``FileNotFoundError`` unchanged. Any content that
        is not valid JSON, not the expected document shape, or holds an invalid
        fence raises :class:`GeofenceFileError` — never a silently empty set.
        """
        with open(os.fspath(path), "r", encoding="utf-8") as handle:
            raw = handle.read()
        try:
            document = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GeofenceFileError(f"{path}: not valid JSON ({exc.msg} at line {exc.lineno})") from exc
        if not isinstance(document, Mapping):
            raise GeofenceFileError(f"{path}: top level must be an object")
        if document.get("version") != FILE_FORMAT_VERSION:
            raise GeofenceFileError(
                f"{path}: unsupported version {document.get('version')!r}")
        entries = document.get("fences")
        if not isinstance(entries, list):
            raise GeofenceFileError(f"{path}: 'fences' must be a list")
        fences = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise GeofenceFileError(f"{path}: fences[{index}] must be an object")
            try:
                fences.append(Fence(
                    id=entry.get("id"), name=entry.get("name"),
                    lat=entry.get("lat"), lon=entry.get("lon"),
                    radius_m=entry.get("radius_m")))
            except ValueError as exc:
                raise GeofenceFileError(f"{path}: fences[{index}] invalid: {exc}") from exc
        try:
            return cls(fences)
        except ValueError as exc:
            raise GeofenceFileError(f"{path}: {exc}") from exc
