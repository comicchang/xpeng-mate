"""TeslaMate-grade analytics extensions over local SQLite telemetry.

Zero third-party dependencies (standard library only). Every query goes
through :meth:`xpengmate.storage.Database.aggregate` so the storage
connection boundary stays explicit — this module never accesses ``db._conn``.

Every function degrades gracefully on empty or sparse databases, returning
empty lists and ``None`` for uncomputable metrics rather than raising or
substituting synthetic zeros.

Unit caveat (inherited from :mod:`xpengmate.stats`): server telemetry units
are unconfirmed until validated against live captures. Treat absolute range,
odometer and energy totals as trends unless the underlying units have been
calibrated for the vehicle in question.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .models import TimestampUnit
from .storage import Database

#: Same clock expression as ``stats._STATE_CLOCK_MS``: prefer the server's
#: millisecond timestamp when its unit is confirmed ``'ms'`` or legacy
#: ``NULL``; fall back to this collector's exact ``observed_at`` clock when
#: ``server_ts_ms`` is absent or was scaled from seconds.
_STATE_CLOCK_MS = (
    "COALESCE(CASE WHEN s.server_ts_ms IS NULL OR s.server_ts_unit = '{ms}'"
    " THEN s.server_ts_ms END, CAST(s.observed_at * 1000 AS INTEGER))"
).format(ms=TimestampUnit.MILLISECONDS.value)

#: Maximum allowed upward SoC jump between consecutive samples within a
#: single parked non-charging window before treating it as a charge event.
_SOC_CHARGE_JUMP_PCT = 2.0


def _num(value: Any) -> Optional[float]:
    """Lenient finite float coercion; rejects booleans and non-finite values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _load_json(blob: Optional[str]) -> Dict[str, Any]:
    """Parse ``raw_json``, returning ``{}`` for missing or malformed blobs."""
    if not blob:
        return {}
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _is_sentry_active(raw_json: Optional[str]) -> bool:
    """True when ``sentinel_mode_sensitivity > 0`` in a state's ``raw_json``."""
    raw = _load_json(raw_json)
    if not raw:
        return False
    instant = raw.get("instant")
    ext_instant = instant.get("ext") if isinstance(instant, dict) else None
    ext_top = raw.get("ext")
    candidates = (
        ext_instant.get("sentinel_mode_sensitivity")
        if isinstance(ext_instant, dict)
        else None,
        ext_top.get("sentinel_mode_sensitivity")
        if isinstance(ext_top, dict)
        else None,
        raw.get("sentinel_mode_sensitivity"),
    )
    for value in candidates:
        sensitivity = _num(value)
        if sensitivity is not None:
            return sensitivity > 0
    return False


def _month_from_ms(ts_ms: Any) -> Optional[str]:
    """Format epoch milliseconds as UTC ``YYYY-MM``, or ``None`` if invalid."""
    ms = _num(ts_ms)
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(
            ms / 1000.0, tz=timezone.utc
        ).strftime("%Y-%m")
    except (OverflowError, OSError, ValueError):
        return None


def _weighted_soc_loss_rate(
    windows: List[VampireDrainWindow],
) -> Optional[float]:
    """Duration-weighted mean SoC loss per hour across ``windows``."""
    if not windows:
        return None
    total_hours = math.fsum(w.duration_hours for w in windows)
    if total_hours <= 0:
        return None
    total_loss = math.fsum(w.soc_loss for w in windows)
    return total_loss / total_hours


# ---------------------------------------------------------------------------
# 1. Vampire Drain (with Sentry correlation)
# ---------------------------------------------------------------------------


@dataclass
class _ParkSample:
    clock_ms: float
    total_mileage: Optional[float]
    available_distance: Optional[float]
    battery_soc: Optional[float]
    charging: bool
    sentry_active: bool
    hvac_active: bool


@dataclass
class VampireDrainWindow:
    """One contiguous parked non-charging window and its energy drain."""

    start_ts: float
    end_ts: float
    duration_hours: float
    soc_start: float
    soc_end: float
    soc_loss: float
    soc_loss_per_hour: float
    range_start_km: Optional[float]
    range_end_km: Optional[float]
    range_loss_km: Optional[float]
    range_loss_per_hour: Optional[float]
    sentry_active: bool
    hvac_active: bool
    sample_count: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "duration_hours": self.duration_hours,
            "soc_start": self.soc_start,
            "soc_end": self.soc_end,
            "soc_loss": self.soc_loss,
            "soc_loss_per_hour": self.soc_loss_per_hour,
            "range_start_km": self.range_start_km,
            "range_end_km": self.range_end_km,
            "range_loss_km": self.range_loss_km,
            "range_loss_per_hour": self.range_loss_per_hour,
            "sentry_active": self.sentry_active,
            "hvac_active": self.hvac_active,
            "sample_count": self.sample_count,
        }


@dataclass
class VampireDrainSummary:
    """Aggregated vampire drain metrics grouped by sentry mode state."""

    vin: str
    windows: List[VampireDrainWindow]
    total_park_hours: float
    avg_soc_loss_per_hour: Optional[float]
    sentry_avg_soc_loss_per_hour: Optional[float]
    idle_avg_soc_loss_per_hour: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "vin": self.vin,
            "windows": [w.to_dict() for w in self.windows],
            "total_park_hours": self.total_park_hours,
            "avg_soc_loss_per_hour": self.avg_soc_loss_per_hour,
            "sentry_avg_soc_loss_per_hour": self.sentry_avg_soc_loss_per_hour,
            "idle_avg_soc_loss_per_hour": self.idle_avg_soc_loss_per_hour,
        }


def _finalize_park_segment(
    segment: List[_ParkSample],
    min_park_hours: float,
) -> Optional[VampireDrainWindow]:
    if len(segment) < 2:
        return None
    soc_indices = [
        i for i, sample in enumerate(segment) if sample.battery_soc is not None
    ]
    if len(soc_indices) < 2:
        return None
    start_idx = soc_indices[0]
    end_idx = soc_indices[-1]
    start = segment[start_idx]
    end = segment[end_idx]
    duration_hours = (end.clock_ms - start.clock_ms) / 3_600_000.0
    if duration_hours < min_park_hours or duration_hours <= 0:
        return None
    assert start.battery_soc is not None and end.battery_soc is not None
    soc_loss = start.battery_soc - end.battery_soc
    range_start = start.available_distance
    range_end = end.available_distance
    if range_start is not None and range_end is not None:
        range_loss: Optional[float] = range_start - range_end
        range_loss_per_hour: Optional[float] = range_loss / duration_hours
    else:
        range_loss = None
        range_loss_per_hour = None
    sub = segment[start_idx : end_idx + 1]
    return VampireDrainWindow(
        start_ts=start.clock_ms / 1000.0,
        end_ts=end.clock_ms / 1000.0,
        duration_hours=duration_hours,
        soc_start=start.battery_soc,
        soc_end=end.battery_soc,
        soc_loss=soc_loss,
        soc_loss_per_hour=soc_loss / duration_hours,
        range_start_km=range_start,
        range_end_km=range_end,
        range_loss_km=range_loss,
        range_loss_per_hour=range_loss_per_hour,
        sentry_active=any(s.sentry_active for s in sub),
        hvac_active=any(s.hvac_active for s in sub),
        sample_count=len(sub),
    )


def compute_vampire_drain(
    db: Database,
    vin: str,
    *,
    min_park_hours: float = 2.0,
    max_mileage_delta_km: float = 0.5,
) -> VampireDrainSummary:
    """Detect contiguous parked non-charging windows and compute SoC/range drain.

    A parked segment breaks whenever:

    * a row reports ``charging`` non-zero,
    * ``total_mileage`` moves by more than ``max_mileage_delta_km`` from the
      segment anchor, or
    * ``battery_soc`` jumps upward by more than 2 percentage points (an
      unflagged charging session).
    """
    if min_park_hours < 0:
        raise ValueError("min_park_hours must be >= 0")
    if max_mileage_delta_km < 0:
        raise ValueError("max_mileage_delta_km must be >= 0")

    rows = db.aggregate(
        f"SELECT {_STATE_CLOCK_MS} AS clock_ms, s.total_mileage, "
        f"s.available_distance, s.battery_soc, s.charging, s.hvac_on, "
        f"s.raw_json "
        f"FROM vehicle_states s "
        f"WHERE s.vin = ? "
        f"ORDER BY clock_ms ASC, s.id ASC",
        (vin,),
    ).fetchall()

    windows: List[VampireDrainWindow] = []
    segment: List[_ParkSample] = []
    anchor_mileage: Optional[float] = None
    last_soc: Optional[float] = None

    def flush() -> None:
        nonlocal segment, anchor_mileage, last_soc
        if segment:
            window = _finalize_park_segment(segment, min_park_hours)
            if window is not None:
                windows.append(window)
        segment = []
        anchor_mileage = None
        last_soc = None

    for row in rows:
        clock_ms = _num(row["clock_ms"])
        if clock_ms is None:
            continue
        charging_val = row["charging"]
        is_charging = charging_val is not None and int(charging_val) != 0
        sample = _ParkSample(
            clock_ms=clock_ms,
            total_mileage=_num(row["total_mileage"]),
            available_distance=_num(row["available_distance"]),
            battery_soc=_num(row["battery_soc"]),
            charging=is_charging,
            sentry_active=_is_sentry_active(row["raw_json"]),
            hvac_active=(row["hvac_on"] is not None and int(row["hvac_on"]) == 1),
        )
        if sample.charging:
            flush()
            continue

        if segment:
            moved = (
                anchor_mileage is not None
                and sample.total_mileage is not None
                and abs(sample.total_mileage - anchor_mileage) > max_mileage_delta_km
            )
            soc_jumped = (
                last_soc is not None
                and sample.battery_soc is not None
                and (sample.battery_soc - last_soc) > _SOC_CHARGE_JUMP_PCT
            )
            if moved or soc_jumped:
                flush()

        segment.append(sample)
        if anchor_mileage is None and sample.total_mileage is not None:
            anchor_mileage = sample.total_mileage
        if sample.battery_soc is not None:
            last_soc = sample.battery_soc

    flush()

    sentry_windows = [w for w in windows if w.sentry_active]
    idle_windows = [w for w in windows if not w.sentry_active]
    total_park_hours = math.fsum(w.duration_hours for w in windows)

    return VampireDrainSummary(
        vin=vin,
        windows=windows,
        total_park_hours=total_park_hours,
        avg_soc_loss_per_hour=_weighted_soc_loss_rate(windows),
        sentry_avg_soc_loss_per_hour=_weighted_soc_loss_rate(sentry_windows),
        idle_avg_soc_loss_per_hour=_weighted_soc_loss_rate(idle_windows),
    )


# ---------------------------------------------------------------------------
# 2. Battery Degradation / Projected 100% Range Curve
# ---------------------------------------------------------------------------


@dataclass
class BatteryDegradationPoint:
    """Median projected 100% range within one odometer bucket."""

    bucket_start_km: float
    bucket_end_km: float
    sample_count: int
    median_projected_range_km: float
    min_projected_range_km: float
    max_projected_range_km: float
    median_soc: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bucket_start_km": self.bucket_start_km,
            "bucket_end_km": self.bucket_end_km,
            "sample_count": self.sample_count,
            "median_projected_range_km": self.median_projected_range_km,
            "min_projected_range_km": self.min_projected_range_km,
            "max_projected_range_km": self.max_projected_range_km,
            "median_soc": self.median_soc,
        }


@dataclass
class BatteryDegradationSummary:
    """Projected 100% range curve bucketed by odometer."""

    vin: str
    min_soc: float
    bucket_km: float
    points: List[BatteryDegradationPoint]
    baseline_range_km: Optional[float]
    latest_range_km: Optional[float]
    retention_pct: Optional[float]
    total_samples: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "vin": self.vin,
            "min_soc": self.min_soc,
            "bucket_km": self.bucket_km,
            "points": [p.to_dict() for p in self.points],
            "baseline_range_km": self.baseline_range_km,
            "latest_range_km": self.latest_range_km,
            "retention_pct": self.retention_pct,
            "total_samples": self.total_samples,
        }


def compute_battery_degradation(
    db: Database,
    vin: str,
    *,
    min_soc: float = 50.0,
    bucket_km: float = 1000.0,
) -> BatteryDegradationSummary:
    """Compute implied 100% range curve bucketed by odometer.

    Uses rows where ``battery_soc >= min_soc``, ``available_distance > 0`` and
    ``total_mileage`` is present. Retention is reported only when at least two
    buckets exist (``latest_median / baseline_median * 100.0``).
    """
    if min_soc <= 0:
        raise ValueError("min_soc must be > 0")
    if bucket_km <= 0:
        raise ValueError("bucket_km must be > 0")

    rows = db.aggregate(
        "SELECT total_mileage, available_distance, battery_soc "
        "FROM vehicle_states "
        "WHERE vin = ? AND battery_soc >= ? AND available_distance > 0 "
        "AND total_mileage IS NOT NULL",
        (vin, min_soc),
    ).fetchall()

    buckets: Dict[float, Tuple[List[float], List[float]]] = {}
    total_samples = 0
    for row in rows:
        mileage = _num(row["total_mileage"])
        avail = _num(row["available_distance"])
        soc = _num(row["battery_soc"])
        if mileage is None or mileage < 0 or avail is None or avail <= 0:
            continue
        if soc is None or soc < min_soc or soc <= 0:
            continue
        projected = avail / (soc / 100.0)
        if not math.isfinite(projected):
            continue
        bucket_start = float(int(mileage // bucket_km) * bucket_km)
        ranges, socs = buckets.setdefault(bucket_start, ([], []))
        ranges.append(projected)
        socs.append(soc)
        total_samples += 1

    points: List[BatteryDegradationPoint] = []
    for bucket_start in sorted(buckets):
        ranges, socs = buckets[bucket_start]
        points.append(
            BatteryDegradationPoint(
                bucket_start_km=bucket_start,
                bucket_end_km=bucket_start + bucket_km,
                sample_count=len(ranges),
                median_projected_range_km=float(statistics.median(ranges)),
                min_projected_range_km=min(ranges),
                max_projected_range_km=max(ranges),
                median_soc=float(statistics.median(socs)),
            )
        )

    baseline: Optional[float] = None
    latest: Optional[float] = None
    retention: Optional[float] = None
    if points:
        baseline = points[0].median_projected_range_km
        latest = points[-1].median_projected_range_km
        if len(points) >= 2 and baseline > 0:
            retention = (latest / baseline) * 100.0

    return BatteryDegradationSummary(
        vin=vin,
        min_soc=min_soc,
        bucket_km=bucket_km,
        points=points,
        baseline_range_km=baseline,
        latest_range_km=latest,
        retention_pct=retention,
        total_samples=total_samples,
    )


# ---------------------------------------------------------------------------
# 3. Monthly Mileage Rollup
# ---------------------------------------------------------------------------


@dataclass
class MonthlyMileage:
    """Monthly odometer span and trip totals for one UTC ``YYYY-MM``."""

    month: str
    odometer_min_km: Optional[float]
    odometer_max_km: Optional[float]
    odometer_delta_km: Optional[float]
    state_count: int
    trip_count: int
    trip_distance_km: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "month": self.month,
            "odometer_min_km": self.odometer_min_km,
            "odometer_max_km": self.odometer_max_km,
            "odometer_delta_km": self.odometer_delta_km,
            "state_count": self.state_count,
            "trip_count": self.trip_count,
            "trip_distance_km": self.trip_distance_km,
        }


def compute_monthly_mileage(db: Database, vin: str) -> List[MonthlyMileage]:
    """Compute ordered UTC ``YYYY-MM`` mileage and trip rollups."""
    state_rows = db.aggregate(
        f"SELECT {_STATE_CLOCK_MS} AS clock_ms, s.total_mileage "
        f"FROM vehicle_states s WHERE s.vin = ?",
        (vin,),
    ).fetchall()

    odo_min: Dict[str, float] = {}
    odo_max: Dict[str, float] = {}
    state_counts: Dict[str, int] = {}
    for row in state_rows:
        month = _month_from_ms(row["clock_ms"])
        if month is None:
            continue
        state_counts[month] = state_counts.get(month, 0) + 1
        mileage = _num(row["total_mileage"])
        if mileage is None:
            continue
        if month not in odo_min or mileage < odo_min[month]:
            odo_min[month] = mileage
        if month not in odo_max or mileage > odo_max[month]:
            odo_max[month] = mileage

    trip_rows = db.aggregate(
        "SELECT start_ts_ms, distance FROM trips "
        "WHERE vin = ? AND start_ts_ms IS NOT NULL",
        (vin,),
    ).fetchall()

    trip_counts: Dict[str, int] = {}
    trip_distances: Dict[str, List[float]] = {}
    for row in trip_rows:
        month = _month_from_ms(row["start_ts_ms"])
        if month is None:
            continue
        trip_counts[month] = trip_counts.get(month, 0) + 1
        dist = _num(row["distance"])
        if dist is not None and dist > 0:
            trip_distances.setdefault(month, []).append(dist)

    all_months = sorted(set(state_counts) | set(trip_counts))
    results: List[MonthlyMileage] = []
    for month in all_months:
        mn = odo_min.get(month)
        mx = odo_max.get(month)
        delta = (mx - mn) if (mn is not None and mx is not None and mx >= mn) else None
        results.append(
            MonthlyMileage(
                month=month,
                odometer_min_km=mn,
                odometer_max_km=mx,
                odometer_delta_km=delta,
                state_count=state_counts.get(month, 0),
                trip_count=trip_counts.get(month, 0),
                trip_distance_km=math.fsum(trip_distances.get(month, ())),
            )
        )
    return results


# ---------------------------------------------------------------------------
# 4. Charging Cost Aggregation
# ---------------------------------------------------------------------------


@dataclass
class ChargeCostSummary:
    """Aggregated energy added, estimated cost and peak power across sessions."""

    vin: str
    currency: str
    default_rate: float
    session_count: int
    total_energy_added_kwh: float
    total_cost: float
    avg_cost_per_kwh: Optional[float]
    peak_power_max: Optional[float]
    sessions_with_reported_cost: int
    sessions_with_energy: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "vin": self.vin,
            "currency": self.currency,
            "default_rate": self.default_rate,
            "session_count": self.session_count,
            "total_energy_added_kwh": self.total_energy_added_kwh,
            "total_cost": self.total_cost,
            "avg_cost_per_kwh": self.avg_cost_per_kwh,
            "peak_power_max": self.peak_power_max,
            "sessions_with_reported_cost": self.sessions_with_reported_cost,
            "sessions_with_energy": self.sessions_with_energy,
        }


def compute_charge_costs(
    db: Database,
    vin: str,
    *,
    default_rate: float = 0.0,
    currency: str = "CNY",
) -> ChargeCostSummary:
    """Aggregate ``charging_sessions`` energy, costs and max peak power.

    Each session's cost uses ``raw_json["estimated_cost"]`` when recorded as a
    finite number, otherwise ``energy_added * default_rate``.
    """
    rows = db.aggregate(
        "SELECT energy_added, peak_power, raw_json "
        "FROM charging_sessions WHERE vin = ? "
        "ORDER BY started_at ASC",
        (vin,),
    ).fetchall()

    energy_values: List[float] = []
    cost_values: List[float] = []
    peak_power_max: Optional[float] = None
    sessions_with_reported_cost = 0
    sessions_with_energy = 0

    for row in rows:
        energy = _num(row["energy_added"])
        if energy is not None and energy > 0:
            energy_values.append(energy)
            sessions_with_energy += 1

        power = _num(row["peak_power"])
        if power is not None and (peak_power_max is None or power > peak_power_max):
            peak_power_max = power

        raw = _load_json(row["raw_json"])
        reported_cost = _num(raw.get("estimated_cost"))
        if reported_cost is not None:
            cost_values.append(reported_cost)
            sessions_with_reported_cost += 1
        elif energy is not None and energy > 0:
            cost_values.append(energy * default_rate)

    total_energy = math.fsum(energy_values)
    total_cost = math.fsum(cost_values)
    avg_cost = (total_cost / total_energy) if total_energy > 0 else None

    return ChargeCostSummary(
        vin=vin,
        currency=currency,
        default_rate=default_rate,
        session_count=len(rows),
        total_energy_added_kwh=total_energy,
        total_cost=total_cost,
        avg_cost_per_kwh=avg_cost,
        peak_power_max=peak_power_max,
        sessions_with_reported_cost=sessions_with_reported_cost,
        sessions_with_energy=sessions_with_energy,
    )


# ---------------------------------------------------------------------------
# 5. Combined TeslaMate Summary
# ---------------------------------------------------------------------------


def build_teslamate_summary(
    db: Database,
    vin: str,
    *,
    default_rate: float = 0.0,
) -> Dict[str, Any]:
    """Return a compact JSON-serializable dict combining all 4 analytics."""
    return {
        "vin": vin,
        "vampire_drain": compute_vampire_drain(db, vin).to_dict(),
        "battery_degradation": compute_battery_degradation(db, vin).to_dict(),
        "monthly_mileage": [m.to_dict() for m in compute_monthly_mileage(db, vin)],
        "charge_costs": compute_charge_costs(
            db, vin, default_rate=default_rate
        ).to_dict(),
    }


__all__ = [
    "BatteryDegradationPoint",
    "BatteryDegradationSummary",
    "ChargeCostSummary",
    "MonthlyMileage",
    "VampireDrainSummary",
    "VampireDrainWindow",
    "build_teslamate_summary",
    "compute_battery_degradation",
    "compute_charge_costs",
    "compute_monthly_mileage",
    "compute_vampire_drain",
]
