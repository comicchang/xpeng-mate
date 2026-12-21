"""TeslaMate-grade live session tracking on top of MQTT ``st=19`` snapshots.

Pure stdlib module with zero third-party dependencies and zero private database
access — every read and write goes through :class:`xpengmate.storage.Database`'s
public APIs.

Provides four composable building blocks plus a single facade:

* :func:`choose_live_interval` — adaptive live polling cadence (fast while
  charging or driving, smooth idle backoff when parked).
* :class:`TariffRule`, :func:`load_tariffs`, :func:`resolve_tariff`,
  :func:`estimate_charge_cost` — WGS-84 geofence charge-cost tariffs with
  optional overnight/same-day time-of-use off-peak pricing.
* :class:`LiveDriveTracker` — automatic in-memory drive segmentation that
  persists completed drives and WGS-84 track points via
  :meth:`Database.upsert_trip` after a configurable park grace period while
  discarding micro-glitches below ``min_distance_km``.
* :class:`LiveChargeTracker` — automatic charging session lifecycle tracking
  plus per-poll :class:`models.ChargingSnapshot` curve sampling via
  :meth:`Database.open_charging_session`,
  :meth:`Database.update_charging_session`, and
  :meth:`Database.add_charging_sample`.
* :class:`LiveSessionProcessor` — thin facade combining all four for a single
  call per poll from ``cloud_live.py``.

Privacy boundary (risk register R12): ``TariffRule.__repr__`` redacts
coordinates, and drive/charge summary dicts never echo raw coordinates.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .geofence import FenceSet, Point, _check_lat_lon, _finite, haversine_m
from .models import ChargingSnapshot, TimestampUnit, Trip, VehicleState, _f, _i
from .storage import Database

__all__ = [
    "ActiveDrive",
    "LiveChargeTracker",
    "LiveDriveTracker",
    "LiveSessionProcessor",
    "ResolvedTariff",
    "TariffRule",
    "choose_live_interval",
    "estimate_charge_cost",
    "load_tariffs",
    "resolve_tariff",
]

_DRIVE_SHIFT_STRINGS = frozenset({"d", "r", "n", "drive", "reverse", "neutral"})
_PARK_SHIFT_STRINGS = frozenset({"", "p", "park", "0", "4"})
_DRIVE_SHIFT_INTS = frozenset({1, 2, 3})
_PARK_SHIFT_INTS = frozenset({0, 4})
_IDLE_RAMP_THRESHOLD = 3
_IDLE_RAMP_STEPS = 3.0
_DRIVE_START_MILEAGE_DELTA_KM = 0.05
_DRIVE_START_SPEED_KMH = 1.0
_INTERVAL_DRIVE_SPEED_KMH = 0.5


# ---------------------------------------------------------------------------
# Payload extraction helpers
# ---------------------------------------------------------------------------

def _section(mapping: Any, key: str) -> Mapping[str, Any]:
    if not isinstance(mapping, Mapping):
        return {}
    value = mapping.get(key)
    return value if isinstance(value, Mapping) else {}


def _num(value: Any) -> Optional[float]:
    parsed = _f(value)
    if parsed is not None:
        return parsed
    if isinstance(value, str):
        text = value.strip().lower()
        for suffix in ("a", "v"):
            if text.endswith(suffix):
                return _f(text[: -len(suffix)].strip())
    return None


def _extract_speed(raw_status: Mapping[str, Any]) -> Optional[float]:
    inter_drv = _section(_section(raw_status, "interval"), "drive")
    return _num(inter_drv.get("speed"))


def _shift_is_driving(raw_status: Mapping[str, Any]) -> bool:
    inst = _section(raw_status, "instant")
    inst_drv = _section(inst, "drive")
    inst_pwr = _section(inst, "power")
    # If vehicle ignition/power is explicitly off (0), treat as parked even if shift_state lingers.
    igon = inst_pwr.get("car_igon_state")
    pwr = inst_pwr.get("car_power_state")
    if igon == 0 and pwr == 0:
        return False
    shift = inst_drv.get("shift_state")
    if shift is None or isinstance(shift, bool):
        return False
    if isinstance(shift, str):
        low = shift.strip().lower()
        if low in _PARK_SHIFT_STRINGS:
            return False
        if low in _DRIVE_SHIFT_STRINGS:
            return True
        parsed = _num(low)
        if parsed is None or not math.isfinite(parsed):
            return False
        return int(parsed) in _DRIVE_SHIFT_INTS
    if isinstance(shift, (int, float)):
        val = float(shift)
        if not math.isfinite(val):
            return False
        if int(val) in _PARK_SHIFT_INTS:
            return False
        return int(val) in _DRIVE_SHIFT_INTS
    return False


def _closest_fence_name(
    lat: Optional[float],
    lon: Optional[float],
    fences: Optional[FenceSet],
) -> Optional[str]:
    if fences is None or lat is None or lon is None or len(fences) == 0:
        return None
    point = Point(lat=lat, lon=lon, ts=0.0)
    best_name: Optional[str] = None
    best_dist: Optional[float] = None
    for fence in fences.fences:
        dist = haversine_m(point, fence)
        if dist <= fence.radius_m and (best_dist is None or dist < best_dist):
            best_dist = dist
            best_name = fence.name
    return best_name


def _track_distance_km(points: Sequence[Tuple[float, float]]) -> float:
    if len(points) < 2:
        return 0.0
    total_m = 0.0
    prev = Point(lat=points[0][0], lon=points[0][1], ts=0.0)
    for lat, lon in points[1:]:
        curr = Point(lat=lat, lon=lon, ts=0.0)
        total_m += haversine_m(prev, curr)
        prev = curr
    return total_m / 1000.0


def _valid_coords(lat: Optional[float], lon: Optional[float]) -> bool:
    if lat is None or lon is None:
        return False
    if isinstance(lat, bool) or isinstance(lon, bool):
        return False
    return (
        math.isfinite(float(lat))
        and math.isfinite(float(lon))
        and -90.0 <= float(lat) <= 90.0
        and -180.0 <= float(lon) <= 180.0
    )


def _safe_load_json_dict(text: Optional[str]) -> Dict[str, Any]:
    if not text:
        return {}
    try:
        loaded = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return dict(loaded) if isinstance(loaded, Mapping) else {}


# ---------------------------------------------------------------------------
# Adaptive live polling interval
# ---------------------------------------------------------------------------

def choose_live_interval(
    state: VehicleState,
    raw_status: Mapping[str, Any],
    *,
    prev_mileage: Optional[float] = None,
    idle_streak: int = 0,
    active_s: float = 60.0,
    idle_s: float = 600.0,
    max_idle_s: float = 900.0,
) -> Tuple[float, str]:
    """Return ``(sleep_seconds, mode)`` for the next live poll.

    Modes returned: ``"charging"``, ``"driving"``, or ``"idle"``.
    """
    active = float(active_s)
    idle = float(idle_s)
    max_idle = max(idle, float(max_idle_s))

    if state.is_charging:
        return active, "charging"

    mileage_increased = (
        prev_mileage is not None
        and state.total_mileage is not None
        and state.total_mileage > prev_mileage
    )
    speed = _extract_speed(raw_status)
    if (
        mileage_increased
        or _shift_is_driving(raw_status)
        or (speed is not None and speed > _INTERVAL_DRIVE_SPEED_KMH)
    ):
        return active, "driving"

    if idle_streak < _IDLE_RAMP_THRESHOLD:
        return idle, "idle"
    progress = min(1.0, (idle_streak - (_IDLE_RAMP_THRESHOLD - 1)) / _IDLE_RAMP_STEPS)
    interval = idle + (max_idle - idle) * progress
    return round(min(max_idle, max(idle, interval)), 3), "idle"


# ---------------------------------------------------------------------------
# Geofence charge-cost tariffs
# ---------------------------------------------------------------------------

def _normalize_offpeak_hours(raw: Any) -> Tuple[Tuple[int, int], ...]:
    if raw is None or raw == () or raw == []:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"offpeak_hours must be a list of [start, end] pairs, got {raw!r}")
    out: List[Tuple[int, int]] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise ValueError(f"each offpeak_hours entry must be [start, end], got {entry!r}")
        start, end = entry
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
        ):
            raise ValueError(f"offpeak_hours bounds must be ints, got {entry!r}")
        if not (0 <= start <= 24 and 0 <= end <= 24):
            raise ValueError(f"offpeak_hours bounds must be within 0..24, got {entry!r}")
        out.append((start, end))
    return tuple(out)


@dataclass(frozen=True)
class TariffRule:
    """Per-geofence electricity tariff (WGS-84 circle + optional TOU)."""

    name: str
    lat: float
    lon: float
    radius_m: float
    cost_per_kwh: float
    currency: str = "CNY"
    offpeak_hours: Tuple[Tuple[int, int], ...] = ()
    offpeak_cost_per_kwh: Optional[float] = None
    id: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"tariff name must be non-blank, got {self.name!r}")
        lat, lon = _check_lat_lon(self.lat, self.lon)
        radius = _finite("radius_m", self.radius_m)
        if radius <= 0.0:
            raise ValueError(f"radius_m must be > 0, got {self.radius_m!r}")
        cost = _finite("cost_per_kwh", self.cost_per_kwh)
        if cost < 0.0:
            raise ValueError(f"cost_per_kwh must be >= 0, got {self.cost_per_kwh!r}")
        offpeak_cost: Optional[float] = None
        if self.offpeak_cost_per_kwh is not None:
            offpeak_cost = _finite("offpeak_cost_per_kwh", self.offpeak_cost_per_kwh)
            if offpeak_cost < 0.0:
                raise ValueError(
                    f"offpeak_cost_per_kwh must be >= 0, got {self.offpeak_cost_per_kwh!r}"
                )
        if not isinstance(self.currency, str) or not self.currency.strip():
            raise ValueError(f"currency must be non-blank, got {self.currency!r}")
        hours = _normalize_offpeak_hours(self.offpeak_hours)
        object.__setattr__(self, "lat", lat)
        object.__setattr__(self, "lon", lon)
        object.__setattr__(self, "radius_m", radius)
        object.__setattr__(self, "cost_per_kwh", cost)
        object.__setattr__(self, "offpeak_cost_per_kwh", offpeak_cost)
        object.__setattr__(self, "currency", self.currency.strip())
        object.__setattr__(self, "offpeak_hours", hours)

    def __repr__(self) -> str:
        return (
            f"TariffRule(name={self.name!r}, radius_m={self.radius_m!r}, "
            f"currency={self.currency!r}, <centre redacted>)"
        )


@dataclass(frozen=True)
class ResolvedTariff:
    """Matched tariff rule evaluated at a specific timestamp."""

    rule: TariffRule
    rate_per_kwh: float
    currency: str
    is_offpeak: bool


def _is_offpeak_hour(hour: int, windows: Sequence[Tuple[int, int]]) -> bool:
    for start, end in windows:
        if start < end and start <= hour < end:
            return True
        if start > end and (hour >= start or hour < end):
            return True
    return False


def load_tariffs(path: Union[str, Path]) -> List[TariffRule]:
    """Load geofence tariff rules from a local JSON file.

    Accepts either a top-level JSON array of rule objects or an object with a
    ``"tariffs"`` array.
    """
    target = Path(path)
    text = target.read_text(encoding="utf-8")
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{target}: invalid JSON ({exc.msg} at line {exc.lineno})") from exc

    if isinstance(doc, Mapping):
        entries = doc.get("tariffs")
    elif isinstance(doc, list):
        entries = doc
    else:
        raise ValueError(f"{target}: expected a JSON list or object with 'tariffs'")

    if not isinstance(entries, list):
        raise ValueError(f"{target}: 'tariffs' must be a list")

    rules: List[TariffRule] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ValueError(f"{target}: tariffs[{idx}] must be an object")
        rules.append(
            TariffRule(
                id=entry.get("id") if isinstance(entry.get("id"), str) else None,
                name=entry.get("name"),
                lat=entry.get("lat"),
                lon=entry.get("lon"),
                radius_m=entry.get("radius_m"),
                cost_per_kwh=entry.get("cost_per_kwh"),
                currency=entry.get("currency", "CNY"),
                offpeak_hours=entry.get("offpeak_hours", ()),
                offpeak_cost_per_kwh=entry.get("offpeak_cost_per_kwh"),
            )
        )
    return rules


def resolve_tariff(
    lat: Optional[float],
    lon: Optional[float],
    tariffs: Optional[Sequence[TariffRule]],
    at_ts: Optional[float] = None,
    *,
    tz: Optional[tzinfo] = None,
) -> Optional[ResolvedTariff]:
    """Match the closest WGS-84 tariff rule covering ``(lat, lon)``.

    When ``at_ts`` is provided, time-of-use off-peak windows are evaluated in
    ``tz`` (local timezone when ``tz is None``).
    """
    if not tariffs or not _valid_coords(lat, lon):
        return None
    point = Point(lat=float(lat), lon=float(lon), ts=at_ts if at_ts is not None else 0.0)
    best: Optional[Tuple[float, float, TariffRule]] = None
    for rule in tariffs:
        dist = haversine_m(point, rule)
        if dist <= rule.radius_m:
            candidate = (dist, rule.radius_m, rule)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
    if best is None:
        return None

    matched = best[2]
    dt = (
        datetime.fromtimestamp(at_ts, tz=tz)
        if at_ts is not None
        else datetime.now(tz=tz)
    )
    offpeak = bool(matched.offpeak_hours) and _is_offpeak_hour(dt.hour, matched.offpeak_hours)
    rate = (
        matched.offpeak_cost_per_kwh
        if offpeak and matched.offpeak_cost_per_kwh is not None
        else matched.cost_per_kwh
    )
    return ResolvedTariff(
        rule=matched,
        rate_per_kwh=rate,
        currency=matched.currency,
        is_offpeak=offpeak,
    )


def estimate_charge_cost(
    kwh: Optional[float],
    tariff: Union[ResolvedTariff, TariffRule, None],
) -> Optional[float]:
    """Estimate session charging cost from ``kwh`` and a resolved or flat tariff."""
    if kwh is None or tariff is None or isinstance(kwh, bool):
        return None
    energy = float(kwh)
    if not math.isfinite(energy) or energy < 0.0:
        return None
    rate = tariff.rate_per_kwh if isinstance(tariff, ResolvedTariff) else tariff.cost_per_kwh
    return round(energy * rate, 4)


# ---------------------------------------------------------------------------
# Automatic drive segmentation
# ---------------------------------------------------------------------------

@dataclass
class ActiveDrive:
    """In-memory state for a single in-progress drive."""

    trip_id: int
    start_ts: float
    start_mileage: Optional[float]
    start_soc: Optional[float]
    start_lat: Optional[float]
    start_lon: Optional[float]
    last_move_ts: float
    points: List[Tuple[float, float]] = field(default_factory=list)
    max_speed: Optional[float] = None
    last_mileage: Optional[float] = None
    last_soc: Optional[float] = None
    last_lat: Optional[float] = None
    last_lon: Optional[float] = None
    start_location: Optional[str] = None


class LiveDriveTracker:
    """Segments live telemetry into persisted trips in ``trips`` / ``trip_track_points``."""

    def __init__(
        self,
        *,
        park_grace_s: float = 180.0,
        min_distance_km: float = 0.1,
    ) -> None:
        self.park_grace_s = max(0.0, float(park_grace_s))
        self.min_distance_km = max(0.0, float(min_distance_km))
        self._active: Dict[str, ActiveDrive] = {}
        self._last_mileage: Dict[str, float] = {}

    def active_drive(self, vin: str) -> Optional[ActiveDrive]:
        return self._active.get(vin)

    def _append_point(self, drive: ActiveDrive, lat: Optional[float], lon: Optional[float]) -> None:
        if not _valid_coords(lat, lon):
            return
        pt = (float(lat), float(lon))
        if not drive.points or drive.points[-1] != pt:
            drive.points.append(pt)

    def observe(
        self,
        db: Database,
        vin: str,
        state: VehicleState,
        raw_status: Mapping[str, Any],
        observed_at: float,
        *,
        fences: Optional[FenceSet] = None,
    ) -> Dict[str, Any]:
        speed = _extract_speed(raw_status)
        prev_mileage = self._last_mileage.get(vin)
        mileage_delta = (
            state.total_mileage - prev_mileage
            if prev_mileage is not None and state.total_mileage is not None
            else None
        )
        moving = (
            (mileage_delta is not None and mileage_delta >= _DRIVE_START_MILEAGE_DELTA_KM)
            or (speed is not None and speed > _DRIVE_START_SPEED_KMH)
            or _shift_is_driving(raw_status)
        )
        has_coords = _valid_coords(state.latitude, state.longitude)
        lat = float(state.latitude) if has_coords else None
        lon = float(state.longitude) if has_coords else None

        drive = self._active.get(vin)
        if drive is None:
            if not moving:
                if state.total_mileage is not None:
                    self._last_mileage[vin] = state.total_mileage
                return {"action": "idle", "active": False}

            start_mileage = (
                prev_mileage
                if (mileage_delta is not None and mileage_delta >= _DRIVE_START_MILEAGE_DELTA_KM)
                else state.total_mileage
            )
            trip_id = int(round(observed_at * 1000))
            drive = ActiveDrive(
                trip_id=trip_id,
                start_ts=observed_at,
                start_mileage=start_mileage,
                start_soc=state.battery_soc,
                start_lat=lat,
                start_lon=lon,
                last_move_ts=observed_at,
                max_speed=speed,
                last_mileage=state.total_mileage,
                last_soc=state.battery_soc,
                last_lat=lat,
                last_lon=lon,
                start_location=_closest_fence_name(lat, lon, fences),
            )
            self._append_point(drive, lat, lon)
            self._active[vin] = drive
            if state.total_mileage is not None:
                self._last_mileage[vin] = state.total_mileage
            return {
                "action": "started",
                "active": True,
                "trip_id": drive.trip_id,
                "points": len(drive.points),
            }

        # Update active drive state
        if state.total_mileage is not None:
            drive.last_mileage = state.total_mileage
            self._last_mileage[vin] = state.total_mileage
        if state.battery_soc is not None:
            drive.last_soc = state.battery_soc
        if has_coords:
            drive.last_lat = lat
            drive.last_lon = lon
            self._append_point(drive, lat, lon)
        if speed is not None:
            drive.max_speed = speed if drive.max_speed is None else max(drive.max_speed, speed)

        if moving:
            drive.last_move_ts = observed_at
            return {
                "action": "updated",
                "active": True,
                "trip_id": drive.trip_id,
                "points": len(drive.points),
            }

        stationary_s = observed_at - drive.last_move_ts
        if stationary_s < self.park_grace_s:
            return {
                "action": "waiting_park_grace",
                "active": True,
                "trip_id": drive.trip_id,
                "stationary_s": round(stationary_s, 3),
                "points": len(drive.points),
            }

        # Stationary past grace period -> finalize or discard
        self._active.pop(vin, None)
        if (
            drive.start_mileage is not None
            and drive.last_mileage is not None
            and drive.last_mileage >= drive.start_mileage
        ):
            distance_km = drive.last_mileage - drive.start_mileage
        else:
            distance_km = _track_distance_km(drive.points)

        if distance_km < self.min_distance_km:
            return {
                "action": "discarded",
                "active": False,
                "trip_id": drive.trip_id,
                "distance_km": round(distance_km, 3),
            }

        end_ts = max(drive.start_ts, drive.last_move_ts)
        duration_s = max(0.0, end_ts - drive.start_ts)
        duration_ms = int(round(duration_s * 1000))
        avg_speed = round(distance_km / (duration_s / 3600.0), 2) if duration_s > 0 else None
        end_location = _closest_fence_name(drive.last_lat, drive.last_lon, fences)
        track_points = [{"x": pt_lon, "y": pt_lat} for pt_lat, pt_lon in drive.points]

        trip = Trip(
            trip_id=drive.trip_id,
            start_ts_ms=int(round(drive.start_ts * 1000)),
            start_ts_unit=TimestampUnit.MILLISECONDS,
            end_ts_ms=int(round(end_ts * 1000)),
            end_ts_unit=TimestampUnit.MILLISECONDS,
            duration_ms=duration_ms,
            start_location=drive.start_location,
            end_location=end_location,
            drive_mileage=round(distance_km, 3),
            avg_speed=avg_speed,
            max_speed=round(drive.max_speed, 2) if drive.max_speed is not None else None,
            track_points=track_points,
            raw={
                "source": "live_sessions",
                "coord_system": "wgs84",
                "start_soc": drive.start_soc,
                "end_soc": drive.last_soc,
                "start_mileage": drive.start_mileage,
                "end_mileage": drive.last_mileage,
                "distance_km": round(distance_km, 3),
                "start_location": drive.start_location,
                "end_location": end_location,
                "point_count": len(track_points),
            },
        )
        db.upsert_trip(vin, trip, detail=True)
        return {
            "action": "finalized",
            "active": False,
            "trip_id": drive.trip_id,
            "distance_km": round(distance_km, 3),
            "duration_ms": duration_ms,
            "points": len(track_points),
            "start_location": drive.start_location,
            "end_location": end_location,
        }


# ---------------------------------------------------------------------------
# Automatic charging session & sample recorder
# ---------------------------------------------------------------------------

@dataclass
class _ActiveCharge:
    session_id: int
    started_at: float
    energy_added: Optional[float] = None
    tariff: Optional[ResolvedTariff] = None
    sample_count: int = 0


def _extract_charge_metrics(
    state: VehicleState,
    raw_status: Mapping[str, Any],
) -> Dict[str, Any]:
    inst = _section(raw_status, "instant")
    inter = _section(raw_status, "interval")
    inst_chg = _section(inst, "charge")
    inter_chg = _section(inter, "charge")
    chg_stats = _section(inst, "chargeStatistics")
    raw_power = _num(inter_chg.get("power"))
    if raw_power is None or raw_power < 0:
        raw_power = _num(inter_chg.get("charge_rate"))
    if raw_power is not None and raw_power < 0:
        raw_power = None
    return {
        "power_kw": raw_power,
        "current": _num(inter_chg.get("electricity")),
        "voltage": _num(inter_chg.get("voltage")),
        "energy_added": _num(chg_stats.get("usageElectricity")),
        "minutes_to_complete": _i(inst_chg.get("time_to_complete_charge_min")),
        "soc": state.battery_soc,
    }


def _tariff_meta(tariff: Optional[ResolvedTariff], energy_added: Optional[float]) -> Dict[str, Any]:
    if tariff is None:
        return {}
    meta: Dict[str, Any] = {
        "tariff": tariff.rule.name,
        "tariff_id": tariff.rule.id,
        "rate_per_kwh": tariff.rate_per_kwh,
        "currency": tariff.currency,
        "is_offpeak": tariff.is_offpeak,
    }
    cost = estimate_charge_cost(energy_added, tariff)
    if cost is not None:
        meta["estimated_cost"] = cost
    return meta


class LiveChargeTracker:
    """Tracks live charging sessions and writes ``charging_samples`` curves."""

    def __init__(self, *, tz: Optional[tzinfo] = None) -> None:
        self._tz = tz
        self._active: Dict[str, _ActiveCharge] = {}

    def observe(
        self,
        db: Database,
        vin: str,
        state: VehicleState,
        raw_status: Mapping[str, Any],
        observed_at: float,
        *,
        tariffs: Optional[Sequence[TariffRule]] = None,
    ) -> Dict[str, Any]:
        metrics = _extract_charge_metrics(state, raw_status)
        power_kw: Optional[float] = metrics["power_kw"]
        current: Optional[float] = metrics["current"]
        voltage: Optional[float] = metrics["voltage"]
        energy_added: Optional[float] = metrics["energy_added"]
        minutes_to_complete: Optional[int] = metrics["minutes_to_complete"]
        soc: Optional[float] = metrics["soc"]

        if state.is_charging:
            existed_open = db.open_session(vin) is not None
            session_id = db.open_charging_session(vin, observed_at, soc)
            if session_id is None:
                return {"action": "error", "charging": True}

            active = self._active.get(vin)
            if active is None or active.session_id != session_id:
                active = _ActiveCharge(session_id=session_id, started_at=observed_at)
                self._active[vin] = active

            if energy_added is not None:
                active.energy_added = energy_added
            if active.tariff is None and tariffs:
                active.tariff = resolve_tariff(
                    state.latitude,
                    state.longitude,
                    tariffs,
                    at_ts=observed_at,
                    tz=self._tz,
                )
            active.sample_count += 1

            meta: Dict[str, Any] = {
                "source": "live_sessions",
                "sample_count": active.sample_count,
            }
            if active.energy_added is not None:
                meta["energy_added"] = active.energy_added
            if power_kw is not None:
                meta["last_power_kw"] = power_kw
            if current is not None:
                meta["last_current"] = current
            if voltage is not None:
                meta["last_voltage"] = voltage
            meta.update(_tariff_meta(active.tariff, active.energy_added))

            db.update_charging_session(
                session_id,
                soc=soc,
                power=power_kw,
                minutes_to_complete=minutes_to_complete,
                raw=meta,
            )
            snapshot = ChargingSnapshot(
                is_charging=True,
                soc=soc,
                current=current,
                voltage=voltage,
                power=power_kw,
                ts_ms=int(round(observed_at * 1000)),
                ts_unit=TimestampUnit.MILLISECONDS,
                time_to_complete_minutes=minutes_to_complete,
            )
            db.add_charging_sample(vin, snapshot, observed_at)
            return {
                "action": "charging" if existed_open else "opened",
                "charging": True,
                "session_id": session_id,
                "soc": soc,
                "power_kw": power_kw,
                "current": current,
                "voltage": voltage,
                "energy_added": active.energy_added,
                "minutes_to_complete": minutes_to_complete,
                "estimated_cost": meta.get("estimated_cost"),
                "currency": meta.get("currency"),
                "tariff": meta.get("tariff"),
            }

        # Not charging: close any open session cleanly
        open_row = db.open_session(vin)
        if open_row is None:
            self._active.pop(vin, None)
            return {"action": "idle", "charging": False}

        session_id = int(open_row["id"])
        active = self._active.pop(vin, None)
        stored_meta = _safe_load_json_dict(open_row["raw_json"])

        final_energy = energy_added
        if final_energy is None and active is not None:
            final_energy = active.energy_added
        if final_energy is None:
            final_energy = _num(stored_meta.get("energy_added"))

        tariff = active.tariff if active is not None else None
        if tariff is None and tariffs:
            tariff = resolve_tariff(
                state.latitude,
                state.longitude,
                tariffs,
                at_ts=float(open_row["started_at"] or observed_at),
                tz=self._tz,
            )

        meta = dict(stored_meta)
        meta["source"] = "live_sessions"
        meta["closed_at"] = observed_at
        if final_energy is not None:
            meta["energy_added"] = final_energy
        meta.update(_tariff_meta(tariff, final_energy))

        db.update_charging_session(
            session_id,
            soc=soc,
            power=power_kw,
            minutes_to_complete=minutes_to_complete,
            close=True,
            ended_at=observed_at,
            raw=meta,
        )
        return {
            "action": "closed",
            "charging": False,
            "session_id": session_id,
            "ended_at": observed_at,
            "end_soc": soc,
            "energy_added": final_energy,
            "estimated_cost": meta.get("estimated_cost"),
            "currency": meta.get("currency"),
            "tariff": meta.get("tariff"),
        }


# ---------------------------------------------------------------------------
# Facade
# ---------------------------------------------------------------------------

class LiveSessionProcessor:
    """Single-entry processor combining adaptive sampling, drives, and charging."""

    def __init__(
        self,
        *,
        fences: Optional[FenceSet] = None,
        tariffs: Optional[Sequence[TariffRule]] = None,
        park_grace_s: float = 180.0,
        min_distance_km: float = 0.1,
        active_s: float = 60.0,
        idle_s: float = 600.0,
        max_idle_s: float = 900.0,
        tz: Optional[tzinfo] = None,
    ) -> None:
        self.fences = fences
        self.tariffs: Tuple[TariffRule, ...] = tuple(tariffs) if tariffs else ()
        self.active_s = float(active_s)
        self.idle_s = float(idle_s)
        self.max_idle_s = float(max_idle_s)
        self.drive_tracker = LiveDriveTracker(
            park_grace_s=park_grace_s,
            min_distance_km=min_distance_km,
        )
        self.charge_tracker = LiveChargeTracker(tz=tz)
        self._prev_mileage: Dict[str, float] = {}
        self._idle_streak: Dict[str, int] = {}

    def process(
        self,
        db: Database,
        vin: str,
        state: VehicleState,
        raw_status: Mapping[str, Any],
        observed_at: float,
    ) -> Dict[str, Any]:
        """Process one live telemetry observation and return session + interval summary."""
        prev_mileage = self._prev_mileage.get(vin)
        idle_streak = self._idle_streak.get(vin, 0)

        next_interval_s, mode = choose_live_interval(
            state,
            raw_status,
            prev_mileage=prev_mileage,
            idle_streak=idle_streak,
            active_s=self.active_s,
            idle_s=self.idle_s,
            max_idle_s=self.max_idle_s,
        )
        drive = self.drive_tracker.observe(
            db,
            vin,
            state,
            raw_status,
            observed_at,
            fences=self.fences,
        )
        charge = self.charge_tracker.observe(
            db,
            vin,
            state,
            raw_status,
            observed_at,
            tariffs=self.tariffs or None,
        )

        if state.total_mileage is not None:
            self._prev_mileage[vin] = state.total_mileage
        new_idle_streak = idle_streak + 1 if mode == "idle" else 0
        self._idle_streak[vin] = new_idle_streak

        return {
            "mode": mode,
            "next_interval_s": next_interval_s,
            "idle_streak": new_idle_streak,
            "drive": drive,
            "charge": charge,
        }
