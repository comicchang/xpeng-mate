"""Offline behavioral tests for xpengmate.live_sessions.

Zero network, zero third-party deps, zero real coordinates/VINs. Uses only
Database public APIs (including ``db.aggregate`` for read-only verification).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from xpengmate.geofence import Fence, FenceSet
from xpengmate.live_sessions import (
    LiveChargeTracker,
    LiveDriveTracker,
    LiveSessionProcessor,
    TariffRule,
    choose_live_interval,
    estimate_charge_cost,
    load_tariffs,
    resolve_tariff,
)
from xpengmate.models import VehicleState
from xpengmate.storage import Database

SYNTH_VIN = "SYNTH-CAR-01"
HOME_LAT = 31.1
HOME_LON = 121.2
WORK_LAT = 31.2
WORK_LON = 121.3


def _state(
    *,
    mileage: float = 1000.0,
    soc: float = 70.0,
    charging: bool = False,
    lat: float | None = HOME_LAT,
    lon: float | None = HOME_LON,
) -> VehicleState:
    return VehicleState(
        total_mileage=mileage,
        battery_soc=soc,
        fast_charge_port_status=1 if charging else 0,
        slow_charge_port_status=0,
        latitude=lat,
        longitude=lon,
    )


def _raw(
    *,
    shift_state: int | str = 0,
    speed: float = 0.0,
    charge_rate: float | None = None,
    electricity: float | None = None,
    voltage: float | None = None,
    usage_electricity: float | None = None,
    ttcc_min: int | None = None,
) -> dict:
    inst_chg = {}
    if ttcc_min is not None:
        inst_chg["time_to_complete_charge_min"] = ttcc_min
    inter_chg = {}
    if charge_rate is not None:
        inter_chg["charge_rate"] = charge_rate
    if electricity is not None:
        inter_chg["electricity"] = electricity
    if voltage is not None:
        inter_chg["voltage"] = voltage
    chg_stats = {}
    if usage_electricity is not None:
        chg_stats["usageElectricity"] = usage_electricity
    return {
        "instant": {
            "drive": {"shift_state": shift_state},
            "charge": inst_chg,
            "chargeStatistics": chg_stats,
        },
        "interval": {
            "drive": {"speed": speed},
            "charge": inter_chg,
        },
    }


class AdaptiveIntervalTests(unittest.TestCase):
    def test_charging_returns_active_interval(self) -> None:
        interval, mode = choose_live_interval(_state(charging=True), _raw())
        self.assertEqual((interval, mode), (60.0, "charging"))

    def test_driving_triggers_on_mileage_shift_or_speed(self) -> None:
        # Mileage increase
        self.assertEqual(
            choose_live_interval(_state(mileage=1000.2), _raw(), prev_mileage=1000.0),
            (60.0, "driving"),
        )
        # Shift state (numeric > 0 or D/R/N strings)
        self.assertEqual(
            choose_live_interval(_state(), _raw(shift_state=1)),
            (60.0, "driving"),
        )
        self.assertEqual(
            choose_live_interval(_state(), _raw(shift_state="D")),
            (60.0, "driving"),
        )
        self.assertEqual(
            choose_live_interval(_state(), _raw(shift_state="P")),
            (600.0, "idle"),
        )
        # Live XPeng telemetry reports shift_state=4 for Park (P gear).
        self.assertEqual(
            choose_live_interval(_state(), _raw(shift_state=4)),
            (600.0, "idle"),
        )
        # Speed > 0.5
        self.assertEqual(
            choose_live_interval(_state(), _raw(speed=1.2)),
            (60.0, "driving"),
        )
        self.assertEqual(
            choose_live_interval(_state(), _raw(speed=0.5)),
            (600.0, "idle"),
        )

    def test_idle_ramps_smoothly_from_600_to_900(self) -> None:
        st = _state()
        raw = _raw()
        intervals = [
            choose_live_interval(st, raw, idle_streak=streak)
            for streak in range(7)
        ]
        self.assertTrue(all(mode == "idle" for _, mode in intervals))
        values = [val for val, _ in intervals]
        self.assertEqual(values[0], 600.0)
        self.assertEqual(values[1], 600.0)
        self.assertEqual(values[2], 600.0)
        self.assertGreater(values[3], 600.0)
        self.assertLess(values[3], 900.0)
        self.assertGreaterEqual(values[4], values[3])
        self.assertEqual(values[5], 900.0)
        self.assertEqual(values[6], 900.0)


class TariffTests(unittest.TestCase):
    def test_load_resolve_peak_and_offpeak_and_estimate_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tariff_file = Path(tmp) / "tariffs.json"
            tariff_file.write_text(
                json.dumps(
                    {
                        "tariffs": [
                            {
                                "id": "home",
                                "name": "Home Garage",
                                "lat": HOME_LAT,
                                "lon": HOME_LON,
                                "radius_m": 250.0,
                                "cost_per_kwh": 0.65,
                                "offpeak_hours": [[22, 6]],
                                "offpeak_cost_per_kwh": 0.30,
                                "currency": "CNY",
                            },
                            {
                                "id": "work",
                                "name": "Office Charger",
                                "lat": WORK_LAT,
                                "lon": WORK_LON,
                                "radius_m": 300.0,
                                "cost_per_kwh": 1.20,
                                "currency": "CNY",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            rules = load_tariffs(tariff_file)
            self.assertEqual(len(rules), 2)
            # Coordinates redacted in repr
            self.assertNotIn(str(HOME_LAT), repr(rules[0]))

            peak_ts = datetime(2026, 1, 10, 14, 0, tzinfo=timezone.utc).timestamp()
            offpeak_late_ts = datetime(2026, 1, 10, 23, 30, tzinfo=timezone.utc).timestamp()
            offpeak_early_ts = datetime(2026, 1, 11, 5, 15, tzinfo=timezone.utc).timestamp()

            peak = resolve_tariff(HOME_LAT, HOME_LON, rules, at_ts=peak_ts, tz=timezone.utc)
            assert peak is not None
            self.assertFalse(peak.is_offpeak)
            self.assertEqual(peak.rate_per_kwh, 0.65)
            self.assertAlmostEqual(estimate_charge_cost(40.0, peak), 26.0)

            off_late = resolve_tariff(
                HOME_LAT, HOME_LON, rules, at_ts=offpeak_late_ts, tz=timezone.utc
            )
            assert off_late is not None
            self.assertTrue(off_late.is_offpeak)
            self.assertEqual(off_late.rate_per_kwh, 0.30)
            self.assertAlmostEqual(estimate_charge_cost(40.0, off_late), 12.0)

            off_early = resolve_tariff(
                HOME_LAT, HOME_LON, rules, at_ts=offpeak_early_ts, tz=timezone.utc
            )
            assert off_early is not None
            self.assertTrue(off_early.is_offpeak)
            self.assertAlmostEqual(estimate_charge_cost(10.0, off_early), 3.0)

            # Outside any geofence -> None
            self.assertIsNone(resolve_tariff(35.0, 120.0, rules, at_ts=peak_ts, tz=timezone.utc))
            # Direct TariffRule fallback
            self.assertAlmostEqual(estimate_charge_cost(10.0, rules[1]), 12.0)


class DriveSegmentationTests(unittest.TestCase):
    def test_full_drive_lifecycle_persists_trip_and_track_points(self) -> None:
        fences = FenceSet([
            Fence(id="home", name="Home", lat=HOME_LAT, lon=HOME_LON, radius_m=300.0),
            Fence(id="work", name="Work", lat=WORK_LAT, lon=WORK_LON, radius_m=300.0),
        ])
        tracker = LiveDriveTracker(park_grace_s=180.0, min_distance_km=0.1)

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            try:
                t0 = 1_700_000_000.0
                # Parked initially
                r0 = tracker.observe(
                    db, SYNTH_VIN, _state(mileage=100.0, soc=80.0), _raw(), t0, fences=fences
                )
                self.assertEqual(r0["action"], "idle")

                # Start moving (speed + mileage delta)
                r1 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(mileage=100.2, soc=79.5, lat=HOME_LAT, lon=HOME_LON),
                    _raw(shift_state=1, speed=32.0),
                    t0 + 60,
                    fences=fences,
                )
                self.assertEqual(r1["action"], "started")
                expected_trip_id = int((t0 + 60) * 1000)
                self.assertEqual(r1["trip_id"], expected_trip_id)

                # Continuing drive with changed coordinates and faster speed
                r2 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(mileage=104.5, soc=78.0, lat=31.15, lon=121.25),
                    _raw(shift_state=1, speed=74.0),
                    t0 + 300,
                    fences=fences,
                )
                self.assertEqual(r2["action"], "updated")

                # Reach Work and stop
                r3 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(mileage=108.4, soc=76.0, lat=WORK_LAT, lon=WORK_LON),
                    _raw(shift_state=1, speed=18.0),
                    t0 + 600,
                    fences=fences,
                )
                self.assertEqual(r3["action"], "updated")

                # Stationary < grace period (120s < 180s)
                r4 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(mileage=108.4, soc=76.0, lat=WORK_LAT, lon=WORK_LON),
                    _raw(shift_state=0, speed=0.0),
                    t0 + 720,
                    fences=fences,
                )
                self.assertEqual(r4["action"], "waiting_park_grace")
                self.assertEqual(db.trip_count(SYNTH_VIN), 0)

                # Stationary >= grace period (180s) -> finalized!
                r5 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(mileage=108.4, soc=76.0, lat=WORK_LAT, lon=WORK_LON),
                    _raw(shift_state=0, speed=0.0),
                    t0 + 780,
                    fences=fences,
                )
                self.assertEqual(r5["action"], "finalized")
                self.assertAlmostEqual(r5["distance_km"], 8.4, places=3)
                self.assertEqual(r5["start_location"], "Home")
                self.assertEqual(r5["end_location"], "Work")

                trips = db.trips(SYNTH_VIN)
                self.assertEqual(len(trips), 1)
                trip = trips[0]
                self.assertEqual(trip["trip_id"], expected_trip_id)
                self.assertAlmostEqual(trip["distance"], 8.4, places=3)
                self.assertAlmostEqual(trip["max_speed"], 74.0, places=2)
                self.assertEqual(trip["start_location"], "Home")
                self.assertEqual(trip["end_location"], "Work")
                self.assertEqual(trip["detail_fetched"], 1)

                pts = list(
                    db.aggregate(
                        "SELECT seq, x, y FROM trip_track_points "
                        "WHERE vin=? AND trip_id=? ORDER BY seq",
                        (SYNTH_VIN, expected_trip_id),
                    )
                )
                self.assertEqual(len(pts), 3)
                self.assertAlmostEqual(pts[0]["x"], HOME_LON)
                self.assertAlmostEqual(pts[0]["y"], HOME_LAT)
                self.assertAlmostEqual(pts[-1]["x"], WORK_LON)
                self.assertAlmostEqual(pts[-1]["y"], WORK_LAT)
            finally:
                db.close()

    def test_micro_glitch_discarded_cleanly(self) -> None:
        tracker = LiveDriveTracker(park_grace_s=60.0, min_distance_km=0.1)
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            try:
                t0 = 1_700_001_000.0
                tracker.observe(db, SYNTH_VIN, _state(mileage=50.0), _raw(shift_state=1, speed=2.0), t0)
                res = tracker.observe(db, SYNTH_VIN, _state(mileage=50.02), _raw(shift_state=0, speed=0.0), t0 + 90)
                self.assertEqual(res["action"], "discarded")
                self.assertEqual(db.trip_count(SYNTH_VIN), 0)
            finally:
                db.close()


class ChargeLifecycleTests(unittest.TestCase):
    def test_charge_session_samples_and_offpeak_cost_on_close(self) -> None:
        home_tariff = TariffRule(
            id="home",
            name="Home",
            lat=HOME_LAT,
            lon=HOME_LON,
            radius_m=200.0,
            cost_per_kwh=0.70,
            offpeak_hours=((22, 6),),
            offpeak_cost_per_kwh=0.35,
            currency="CNY",
        )
        tracker = LiveChargeTracker(tz=timezone.utc)
        t_start = datetime(2026, 2, 1, 23, 0, tzinfo=timezone.utc).timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            try:
                r_idle = tracker.observe(
                    db, SYNTH_VIN, _state(soc=30.0, charging=False), _raw(), t_start, tariffs=[home_tariff]
                )
                self.assertEqual(r_idle["action"], "idle")

                # Session opens
                r1 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(soc=30.0, charging=True),
                    _raw(charge_rate=7.2, electricity=32.0, voltage=225.0, usage_electricity=1.2, ttcc_min=180),
                    t_start + 60,
                    tariffs=[home_tariff],
                )
                self.assertEqual(r1["action"], "opened")

                # Mid-charge sample
                r2 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(soc=55.0, charging=True),
                    _raw(charge_rate=11.0, electricity=16.0, voltage=390.0, usage_electricity=15.0, ttcc_min=90),
                    t_start + 660,
                    tariffs=[home_tariff],
                )
                self.assertEqual(r2["action"], "charging")

                # Charge completes -> closes session
                r3 = tracker.observe(
                    db,
                    SYNTH_VIN,
                    _state(soc=80.0, charging=False),
                    _raw(usage_electricity=30.0),
                    t_start + 1260,
                    tariffs=[home_tariff],
                )
                self.assertEqual(r3["action"], "closed")
                self.assertAlmostEqual(r3["energy_added"], 30.0)
                self.assertAlmostEqual(r3["estimated_cost"], 10.5)
                self.assertEqual(r3["currency"], "CNY")

                sessions = db.charging_sessions(SYNTH_VIN)
                self.assertEqual(len(sessions), 1)
                sess = sessions[0]
                self.assertEqual(sess["closed"], 1)
                self.assertEqual(sess["ended_at"], t_start + 1260)
                self.assertAlmostEqual(sess["start_soc"], 30.0)
                self.assertAlmostEqual(sess["end_soc"], 80.0)
                self.assertAlmostEqual(sess["peak_power"], 11.0)
                meta = json.loads(sess["raw_json"])
                self.assertEqual(meta["tariff"], "Home")
                self.assertTrue(meta["is_offpeak"])
                self.assertAlmostEqual(meta["estimated_cost"], 10.5)

                samples = list(
                    db.aggregate(
                        "SELECT soc, power, current, voltage FROM charging_samples "
                        "WHERE vin=? ORDER BY observed_at",
                        (SYNTH_VIN,),
                    )
                )
                self.assertEqual(len(samples), 2)
                self.assertAlmostEqual(samples[0]["power"], 7.2)
                self.assertAlmostEqual(samples[0]["current"], 32.0)
                self.assertAlmostEqual(samples[0]["voltage"], 225.0)
                self.assertAlmostEqual(samples[1]["power"], 11.0)
                self.assertAlmostEqual(samples[1]["soc"], 55.0)
            finally:
                db.close()


class FacadeTests(unittest.TestCase):
    def test_processor_tracks_idle_streak_and_resets_on_activity(self) -> None:
        proc = LiveSessionProcessor(
            fences=FenceSet([Fence(id="home", name="Home", lat=HOME_LAT, lon=HOME_LON, radius_m=200.0)]),
            tariffs=[
                TariffRule(
                    name="Home",
                    lat=HOME_LAT,
                    lon=HOME_LON,
                    radius_m=200.0,
                    cost_per_kwh=0.6,
                )
            ],
            park_grace_s=120.0,
            min_distance_km=0.1,
            tz=timezone.utc,
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            try:
                t0 = 1_700_005_000.0
                modes = []
                for i in range(6):
                    res = proc.process(db, SYNTH_VIN, _state(mileage=200.0), _raw(), t0 + i * 600)
                    modes.append((res["mode"], res["next_interval_s"]))
                self.assertEqual(modes[0], ("idle", 600.0))
                self.assertEqual(modes[5], ("idle", 900.0))

                drive_res = proc.process(
                    db, SYNTH_VIN, _state(mileage=200.5), _raw(shift_state=1, speed=40.0), t0 + 3600
                )
                self.assertEqual(drive_res["mode"], "driving")
                self.assertEqual(drive_res["next_interval_s"], 60.0)
                self.assertEqual(drive_res["idle_streak"], 0)
                self.assertEqual(drive_res["drive"]["action"], "started")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
