"""Offline behavioral tests for xpengmate.analytics_ext."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from xpengmate.analytics_ext import (
    BatteryDegradationPoint,
    ChargeCostSummary,
    MonthlyMileage,
    VampireDrainWindow,
    build_teslamate_summary,
    compute_battery_degradation,
    compute_charge_costs,
    compute_monthly_mileage,
    compute_vampire_drain,
)
from xpengmate.models import TimestampUnit, Trip, VehicleState
from xpengmate.storage import Database

VIN = "TESTVIN_EXT"
OTHER_VIN = "OTHERVIN_EXT"
HOUR = 3600.0


def _ts(year: int, month: int, day: int, hour: int = 0) -> float:
    return datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp()


def _db() -> Database:
    return Database(os.path.join(tempfile.mkdtemp(), "analytics_ext.db"))


def _insert_state(
    db: Database,
    vin: str,
    observed_at: float,
    *,
    soc: float | None = None,
    available_distance: float | None = None,
    total_mileage: float | None = None,
    charging: int | None = 0,
    hvac_on: int | None = 0,
    raw: dict | None = None,
    server_ts_ms: int | None = None,
    server_ts_unit: TimestampUnit | None = None,
) -> None:
    state = VehicleState(
        total_mileage=total_mileage,
        available_distance=available_distance,
        battery_soc=soc,
        hvac_on=hvac_on,
        timer_ms=server_ts_ms,
        timer_unit=server_ts_unit,
        raw=raw or {},
    )
    db.add_state(vin, state, observed_at=observed_at)
    if charging is None or charging != 0:
        with db.transaction() as c:
            c.execute(
                "UPDATE vehicle_states SET charging = ? "
                "WHERE vin = ? AND observed_at = ?",
                (charging, vin, observed_at),
            )


def _insert_charging_session(
    db: Database,
    vin: str,
    started_at: float,
    *,
    energy_added: float | None = None,
    peak_power: float | None = None,
    raw: dict | None = None,
) -> None:
    sid = db.open_charging_session(vin, started_at, start_soc=20.0)
    assert sid is not None
    db.update_charging_session(
        sid,
        soc=80.0,
        power=peak_power,
        close=True,
        ended_at=started_at + HOUR,
        raw=raw,
    )
    if energy_added is not None:
        with db.transaction() as c:
            c.execute(
                "UPDATE charging_sessions SET energy_added = ? WHERE id = ?",
                (energy_added, sid),
            )


class TestEmptyDatabase(unittest.TestCase):
    def test_empty_db_all_functions_and_json_serializable(self) -> None:
        with _db() as db:
            drain = compute_vampire_drain(db, VIN)
            self.assertEqual(drain.windows, [])
            self.assertEqual(drain.total_park_hours, 0.0)
            self.assertIsNone(drain.avg_soc_loss_per_hour)
            self.assertIsNone(drain.sentry_avg_soc_loss_per_hour)
            self.assertIsNone(drain.idle_avg_soc_loss_per_hour)

            deg = compute_battery_degradation(db, VIN)
            self.assertEqual(deg.points, [])
            self.assertIsNone(deg.baseline_range_km)
            self.assertIsNone(deg.latest_range_km)
            self.assertIsNone(deg.retention_pct)
            self.assertEqual(deg.total_samples, 0)

            monthly = compute_monthly_mileage(db, VIN)
            self.assertEqual(monthly, [])

            costs = compute_charge_costs(db, VIN, default_rate=1.2)
            self.assertEqual(costs.session_count, 0)
            self.assertEqual(costs.total_energy_added_kwh, 0.0)
            self.assertEqual(costs.total_cost, 0.0)
            self.assertIsNone(costs.avg_cost_per_kwh)
            self.assertIsNone(costs.peak_power_max)

            summary = build_teslamate_summary(db, VIN, default_rate=1.2)
            encoded = json.dumps(summary)
            roundtrip = json.loads(encoded)
            self.assertEqual(roundtrip["vin"], VIN)
            self.assertEqual(roundtrip["monthly_mileage"], [])
            self.assertIsNone(roundtrip["vampire_drain"]["avg_soc_loss_per_hour"])
            self.assertIsNone(roundtrip["battery_degradation"]["retention_pct"])
            self.assertIsNone(roundtrip["charge_costs"]["avg_cost_per_kwh"])


class TestVampireDrain(unittest.TestCase):
    def test_sentry_vs_idle_multiday_windows(self) -> None:
        base = _ts(2026, 3, 1, 0)
        with _db() as db:
            # Window 1: 48h idle (NULL charging allowed), drops 4% SoC / 20 km.
            _insert_state(
                db, VIN, base, soc=80.0, available_distance=400.0,
                total_mileage=1000.0, charging=None, hvac_on=0,
            )
            _insert_state(
                db, VIN, base + 48 * HOUR, soc=76.0, available_distance=380.0,
                total_mileage=1000.2, charging=0, hvac_on=0,
            )
            # Drive to new location (mileage delta > 0.5 km splits segment).
            # Window 2: 24h sentry active via instant.ext, HVAC on, drops 6% / 30 km.
            _insert_state(
                db, VIN, base + 50 * HOUR, soc=70.0, available_distance=350.0,
                total_mileage=1025.0, charging=0, hvac_on=1,
                raw={"instant": {"ext": {"sentinel_mode_sensitivity": 3}}},
            )
            _insert_state(
                db, VIN, base + 74 * HOUR, soc=64.0, available_distance=320.0,
                total_mileage=1025.0, charging=0, hvac_on=0,
                raw={"instant": {"ext": {"sentinel_mode_sensitivity": 0}}},
            )
            # Other VIN should never leak in.
            _insert_state(
                db, OTHER_VIN, base, soc=90.0, available_distance=450.0,
                total_mileage=500.0, charging=0,
            )
            _insert_state(
                db, OTHER_VIN, base + 20 * HOUR, soc=50.0, available_distance=250.0,
                total_mileage=500.0, charging=0,
            )

            res = compute_vampire_drain(db, VIN)
            self.assertEqual(len(res.windows), 2)
            idle_w, sentry_w = res.windows
            self.assertIsInstance(idle_w, VampireDrainWindow)
            self.assertFalse(idle_w.sentry_active)
            self.assertFalse(idle_w.hvac_active)
            self.assertAlmostEqual(idle_w.duration_hours, 48.0)
            self.assertAlmostEqual(idle_w.soc_loss, 4.0)
            self.assertAlmostEqual(idle_w.soc_loss_per_hour, 4.0 / 48.0)
            self.assertAlmostEqual(idle_w.range_loss_km, 20.0)
            self.assertAlmostEqual(idle_w.range_loss_per_hour, 20.0 / 48.0)

            self.assertTrue(sentry_w.sentry_active)
            self.assertTrue(sentry_w.hvac_active)
            self.assertAlmostEqual(sentry_w.duration_hours, 24.0)
            self.assertAlmostEqual(sentry_w.soc_loss, 6.0)
            self.assertAlmostEqual(sentry_w.soc_loss_per_hour, 0.25)

            self.assertAlmostEqual(res.total_park_hours, 72.0)
            self.assertAlmostEqual(res.idle_avg_soc_loss_per_hour, 4.0 / 48.0)
            self.assertAlmostEqual(res.sentry_avg_soc_loss_per_hour, 0.25)
            # Duration-weighted overall: (4 + 6) / 72
            self.assertAlmostEqual(res.avg_soc_loss_per_hour, 10.0 / 72.0)

    def test_charging_flag_and_soc_jump_split_windows(self) -> None:
        base = _ts(2026, 4, 1, 0)
        with _db() as db:
            # First parked window: 5h, drops 1%
            _insert_state(db, VIN, base, soc=50.0, total_mileage=2000.0, charging=0)
            _insert_state(
                db, VIN, base + 5 * HOUR, soc=49.0, total_mileage=2000.0, charging=0,
            )
            # Explicit charging row breaks the segment.
            _insert_state(
                db, VIN, base + 6 * HOUR, soc=70.0, total_mileage=2000.0, charging=1,
            )
            # Second window: 4h, drops 2%, with top-level sentinel_mode_sensitivity.
            _insert_state(
                db, VIN, base + 7 * HOUR, soc=80.0, total_mileage=2000.0, charging=0,
                raw={"sentinel_mode_sensitivity": 2},
            )
            _insert_state(
                db, VIN, base + 11 * HOUR, soc=78.0, total_mileage=2000.0, charging=0,
            )
            # Unflagged charging jump (> 2% SoC rise) breaks the segment again.
            _insert_state(
                db, VIN, base + 12 * HOUR, soc=85.0, total_mileage=2000.0, charging=0,
            )
            # Short 1h tail (< min_park_hours=2.0) should be ignored.
            _insert_state(
                db, VIN, base + 13 * HOUR, soc=84.5, total_mileage=2000.0, charging=0,
            )

            res = compute_vampire_drain(db, VIN, min_park_hours=2.0)
            self.assertEqual(len(res.windows), 2)
            self.assertAlmostEqual(res.windows[0].soc_loss, 1.0)
            self.assertFalse(res.windows[0].sentry_active)
            self.assertAlmostEqual(res.windows[1].soc_loss, 2.0)
            self.assertTrue(res.windows[1].sentry_active)

    def test_malformed_raw_json_and_tire_only_rows_do_not_crash(self) -> None:
        base = _ts(2026, 4, 10, 0)
        with _db() as db:
            _insert_state(db, VIN, base, soc=60.0, total_mileage=3000.0, charging=0)
            _insert_state(db, VIN, base + 2 * HOUR, soc=None, total_mileage=None, charging=0)
            _insert_state(db, VIN, base + 4 * HOUR, soc=59.0, total_mileage=3000.0, charging=0)
            with db.transaction() as c:
                c.execute(
                    "UPDATE vehicle_states SET raw_json = ? WHERE vin = ?",
                    ("{broken", VIN),
                )
            res = compute_vampire_drain(db, VIN)
            self.assertEqual(len(res.windows), 1)
            self.assertAlmostEqual(res.windows[0].duration_hours, 4.0)
            self.assertAlmostEqual(res.windows[0].soc_loss, 1.0)
            self.assertFalse(res.windows[0].sentry_active)

    def test_invalid_thresholds_raise(self) -> None:
        with _db() as db:
            with self.assertRaises(ValueError):
                compute_vampire_drain(db, VIN, min_park_hours=-1.0)
            with self.assertRaises(ValueError):
                compute_vampire_drain(db, VIN, max_mileage_delta_km=-0.1)


class TestBatteryDegradation(unittest.TestCase):
    def test_odometer_bucket_medians_and_retention(self) -> None:
        base = _ts(2026, 1, 1, 0)
        with _db() as db:
            # Bucket 0 (0..1000): projected ranges 490, 500, 510 -> median 500.0
            _insert_state(db, VIN, base, soc=80.0, available_distance=392.0, total_mileage=100.0)
            _insert_state(db, VIN, base + HOUR, soc=100.0, available_distance=500.0, total_mileage=500.0)
            _insert_state(db, VIN, base + 2 * HOUR, soc=50.0, available_distance=255.0, total_mileage=900.0)
            # Filtered out: SoC < 50%
            _insert_state(db, VIN, base + 3 * HOUR, soc=40.0, available_distance=100.0, total_mileage=950.0)
            # Filtered out: available_distance == 0
            _insert_state(db, VIN, base + 4 * HOUR, soc=80.0, available_distance=0.0, total_mileage=960.0)
            # Filtered out: total_mileage is None
            _insert_state(db, VIN, base + 5 * HOUR, soc=80.0, available_distance=400.0, total_mileage=None)
            # Bucket 10000: projected ranges 475, 485 -> median 480.0 (96% retention)
            _insert_state(db, VIN, base + 6 * HOUR, soc=80.0, available_distance=380.0, total_mileage=10200.0)
            _insert_state(db, VIN, base + 7 * HOUR, soc=60.0, available_distance=291.0, total_mileage=10800.0)

            res = compute_battery_degradation(db, VIN, min_soc=50.0, bucket_km=1000.0)
            self.assertEqual(res.total_samples, 5)
            self.assertEqual(len(res.points), 2)
            p0, p1 = res.points
            self.assertIsInstance(p0, BatteryDegradationPoint)
            self.assertEqual(p0.bucket_start_km, 0.0)
            self.assertEqual(p0.bucket_end_km, 1000.0)
            self.assertEqual(p0.sample_count, 3)
            self.assertAlmostEqual(p0.median_projected_range_km, 500.0)
            self.assertAlmostEqual(p0.min_projected_range_km, 490.0)
            self.assertAlmostEqual(p0.max_projected_range_km, 510.0)

            self.assertEqual(p1.bucket_start_km, 10000.0)
            self.assertEqual(p1.sample_count, 2)
            self.assertAlmostEqual(p1.median_projected_range_km, 480.0)
            self.assertAlmostEqual(res.baseline_range_km, 500.0)
            self.assertAlmostEqual(res.latest_range_km, 480.0)
            self.assertAlmostEqual(res.retention_pct, 96.0)

    def test_single_bucket_has_no_retention_pct(self) -> None:
        base = _ts(2026, 1, 1, 0)
        with _db() as db:
            _insert_state(db, VIN, base, soc=80.0, available_distance=400.0, total_mileage=100.0)
            res = compute_battery_degradation(db, VIN)
            self.assertEqual(len(res.points), 1)
            self.assertAlmostEqual(res.baseline_range_km, 500.0)
            self.assertIsNone(res.retention_pct)

    def test_invalid_params_raise(self) -> None:
        with _db() as db:
            with self.assertRaises(ValueError):
                compute_battery_degradation(db, VIN, min_soc=0.0)
            with self.assertRaises(ValueError):
                compute_battery_degradation(db, VIN, bucket_km=0.0)


class TestMonthlyMileage(unittest.TestCase):
    def test_odometer_and_trips_merged_in_chronological_order(self) -> None:
        with _db() as db:
            # 2026-01: states + trips
            _insert_state(db, VIN, _ts(2026, 1, 2, 8), total_mileage=1000.0)
            _insert_state(db, VIN, _ts(2026, 1, 20, 18), total_mileage=1450.5)
            db.upsert_trip(
                VIN,
                Trip.from_payload({
                    "tripId": 1,
                    "startTs": int(_ts(2026, 1, 5, 9) * 1000),
                    "driveMileage": 120.0,
                }),
            )
            db.upsert_trip(
                VIN,
                Trip.from_payload({
                    "tripId": 2,
                    "startTs": int(_ts(2026, 1, 15, 9) * 1000),
                    "driveMileage": 80.5,
                }),
            )
            # 2026-02: trip only
            db.upsert_trip(
                VIN,
                Trip.from_payload({
                    "tripId": 3,
                    "startTs": int(_ts(2026, 2, 10, 9) * 1000),
                    "driveMileage": 50.0,
                }),
            )
            # 2026-03: state only
            _insert_state(db, VIN, _ts(2026, 3, 1, 10), total_mileage=2000.0)

            rows = compute_monthly_mileage(db, VIN)
            self.assertEqual([r.month for r in rows], ["2026-01", "2026-02", "2026-03"])
            jan, feb, mar = rows
            self.assertIsInstance(jan, MonthlyMileage)
            self.assertAlmostEqual(jan.odometer_min_km, 1000.0)
            self.assertAlmostEqual(jan.odometer_max_km, 1450.5)
            self.assertAlmostEqual(jan.odometer_delta_km, 450.5)
            self.assertEqual(jan.state_count, 2)
            self.assertEqual(jan.trip_count, 2)
            self.assertAlmostEqual(jan.trip_distance_km, 200.5)

            self.assertIsNone(feb.odometer_min_km)
            self.assertIsNone(feb.odometer_delta_km)
            self.assertEqual(feb.state_count, 0)
            self.assertEqual(feb.trip_count, 1)
            self.assertAlmostEqual(feb.trip_distance_km, 50.0)

            self.assertAlmostEqual(mar.odometer_min_km, 2000.0)
            self.assertAlmostEqual(mar.odometer_max_km, 2000.0)
            self.assertAlmostEqual(mar.odometer_delta_km, 0.0)
            self.assertEqual(mar.trip_count, 0)


class TestChargeCosts(unittest.TestCase):
    def test_reported_cost_and_default_rate_fallback(self) -> None:
        base = _ts(2026, 5, 1, 12)
        with _db() as db:
            # Session 1: explicit estimated_cost in raw_json
            _insert_charging_session(
                db, VIN, base, energy_added=40.0, peak_power=120.0,
                raw={"estimated_cost": 60.0},
            )
            # Session 2: falls back to energy_added * default_rate (60 * 0.8 = 48.0)
            _insert_charging_session(
                db, VIN, base + 24 * HOUR, energy_added=60.0, peak_power=180.5,
            )
            # Session 3: no energy_added, no reported cost
            _insert_charging_session(
                db, VIN, base + 48 * HOUR, energy_added=None, peak_power=11.0,
            )

            res = compute_charge_costs(db, VIN, default_rate=0.8, currency="CNY")
            self.assertIsInstance(res, ChargeCostSummary)
            self.assertEqual(res.currency, "CNY")
            self.assertEqual(res.session_count, 3)
            self.assertEqual(res.sessions_with_reported_cost, 1)
            self.assertEqual(res.sessions_with_energy, 2)
            self.assertAlmostEqual(res.total_energy_added_kwh, 100.0)
            self.assertAlmostEqual(res.total_cost, 108.0)
            self.assertAlmostEqual(res.avg_cost_per_kwh, 1.08)
            self.assertAlmostEqual(res.peak_power_max, 180.5)

            summary = build_teslamate_summary(db, VIN, default_rate=0.8)
            encoded = json.dumps(summary)
            self.assertEqual(json.loads(encoded)["charge_costs"]["total_cost"], 108.0)


if __name__ == "__main__":
    unittest.main()
