"""Tests for models, storage and collectors.

The transport is replaced by a scripted fake. That is a deliberate trade: these
tests are about *what the collector does with* a response, and driving the real
network would test the server instead. The signing path is covered separately in
``test_crypto_signing`` against vectors derived from the recovered source.
"""

import inspect
import os
import sqlite3
import stat
import tempfile
import time
import unittest
from typing import List
from unittest import mock

from xpengmate import endpoints as E
from xpengmate.collectors import (
    CURSOR_TRIPS,
    EXIT_FLAG_EXIT,
    EXIT_FLAG_NOT_EXIT,
    TPMS_PRESSURE_INVALID,
    ChargingCollector,
    Collector,
    RepairOrder,
    ServiceBayStatus,
    TireMaintenanceCollector,
    TireMaintenanceSnapshot,
    TirePressure,
    TripCollector,
    _as_int,
    _compact,
    _tpms_reading,
    _tpms_warn,
    _tire_object,
)
from xpengmate.errors import (
    BusinessCodeError,
    NotAuthenticatedError,
    ProtocolError,
    SchemaVersionError,
)
from xpengmate.models import (
    ChargingSnapshot,
    DriveOverview,
    EnergyReport,
    TimestampUnit,
    Trip,
    Vehicle,
    VehicleState,
    parse_drive_sections,
    parse_trip_list,
    parse_vehicles,
)
from xpengmate.stats import charging_summary
from xpengmate.storage import SCHEMA_VERSION, Database


class FakeApi:
    """Scripted stand-in for :class:`ApiClient`."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def request(self, endpoint, query=None, body=None, **kwargs):
        self.calls.append((endpoint.name, dict(query or {}), body))
        value = self.responses.get(endpoint.name)
        if callable(value):
            return value(query, body)
        if value is None:
            return {}
        return value

    def names(self):
        return [c[0] for c in self.calls]


def _db():
    return Database(os.path.join(tempfile.mkdtemp(), "test.db"))


# --- models -----------------------------------------------------------------

class TestModels(unittest.TestCase):

    def test_vehicle(self):
        v = Vehicle.from_payload({"vin": "V", "vehicleTypeCode": "T",
                                  "totalMileage": 10, "relationType": 1})
        self.assertEqual(v.vin, "V")
        self.assertEqual(v.vehicle_type_code, "T")
        self.assertEqual(v.total_mileage, 10.0)
        self.assertTrue(v.is_owner)

    def test_shared_vehicle_detected_by_permissions(self):
        v = Vehicle.from_payload({"vin": "V", "permissions": {"remoteControl": {}}})
        self.assertFalse(v.is_owner)

    def test_parse_vehicles_handles_both_shapes(self):
        a = parse_vehicles({"vehicles": [{"vin": "A"}]})
        b = parse_vehicles([{"vin": "A"}])
        self.assertEqual([v.vin for v in a], [v.vin for v in b])

    def test_parse_vehicles_tolerates_garbage(self):
        self.assertEqual(parse_vehicles("nope"), [])
        self.assertEqual(parse_vehicles(None), [])
        self.assertEqual(parse_vehicles({"vehicles": [1, None]}), [])

    def test_state_snake_case(self):
        s = VehicleState.from_payload({
            "odometer": {"total_mileage": 1234, "avalible_driving_distance": 90},
            "charge": {"battery_soc": 55, "fast_charge_port_status": 1},
            "door": {"driver_door_lock_st": 1},
            "hvac": {"hvac_on": 1},
            "timer": 1_700_000_000_000,
        })
        self.assertEqual(s.total_mileage, 1234.0)
        self.assertEqual(s.available_distance, 90.0)   # misspelling preserved
        self.assertEqual(s.battery_soc, 55.0)
        self.assertTrue(s.is_charging)
        self.assertTrue(s.is_locked)
        self.assertEqual(s.hvac_on, 1)

    def test_state_not_charging_when_ports_zero(self):
        s = VehicleState.from_payload({"charge": {"fast_charge_port_status": 0,
                                                 "slow_charge_port_status": 0}})
        self.assertFalse(s.is_charging)

    def test_trip_distance_prefers_numeric_then_string(self):
        numeric = Trip.from_payload({"tripId": 1, "driveMileage": 12.5})
        self.assertEqual(numeric.distance, 12.5)
        stringy = Trip.from_payload({"tripId": 1, "driveDistance": "12.5km"})
        self.assertEqual(stringy.distance, 12.5)
        self.assertEqual(stringy.drive_distance_raw, "12.5km")

    def test_trip_units_with_suffix(self):
        t = Trip.from_payload({"tripId": 1, "driveDistance": "12.5 km"})
        self.assertAlmostEqual(t.distance, 12.5, places=6)

    def test_trip_duration_seconds(self):
        t = Trip.from_payload({"tripId": 1, "tripDuration": 600_000})
        self.assertAlmostEqual(t.duration_seconds, 600.0)

    def test_decimal_comma_is_not_silently_truncated(self):
        """A decimal comma is not truncated: "12,5" is rejected as None, not read as 12.0."""
        t = Trip.from_payload({"tripId": 1, "driveDistance": "12,5"})
        self.assertIsNone(t.distance)

    def test_thousands_separator_is_not_misread(self):
        t = Trip.from_payload({"tripId": 1, "driveDistance": "1,234.5"})
        self.assertIsNone(t.distance)

    def test_non_finite_values_are_rejected(self):
        """Non-finite values, as strings or floats, are rejected and never stored as floats."""
        for bad in ("inf", "nan", "-inf", float("inf"), float("nan")):
            t = Trip.from_payload({"tripId": 1, "driveDistance": bad})
            self.assertIsNone(t.distance, bad)

    def test_soc_string_with_unit(self):
        s = VehicleState.from_payload({"charge": {"battery_soc": "80%"}})
        self.assertEqual(s.battery_soc, 80.0)

    def test_booleans_are_not_numbers(self):
        s = VehicleState.from_payload({"odometer": {"total_mileage": True}})
        self.assertIsNone(s.total_mileage)

    def test_trip_track_points(self):
        t = Trip.from_payload({"tripId": 1,
                               "trackDetail": {"trackPoints": [{"x": 1, "y": 2}]}})
        self.assertEqual(t.track_points, [{"x": 1, "y": 2}])

    def test_parse_trip_list(self):
        trips = parse_trip_list({"list": [{"tripId": 1}, {"tripId": 2}]})
        self.assertEqual([t.trip_id for t in trips], [1, 2])
        self.assertEqual(parse_trip_list({}), [])
        self.assertEqual(parse_trip_list(None), [])

    def test_second_timestamps_are_scaled(self):
        t = Trip.from_payload({"tripId": 1, "startTs": 1_700_000_000})
        self.assertEqual(t.start_ts_ms, 1_700_000_000_000)

    def test_overview(self):
        o = DriveOverview.from_payload({"vin": "V", "totalOdometer": 5,
                                        "ownershipStartTs": 1000})
        self.assertEqual(o.total_odometer, 5.0)
        self.assertEqual(o.ownership_start_ts_ms, 1_000_000)

    def test_charging_snapshot_curves(self):
        s = ChargingSnapshot.from_payload({
            "isCharging": True,
            "currentStatus": {"soc": 50, "power": 100, "ts": 2000},
            "chargeProcess": {"soc": [1, 2, 3], "power": [10, 20]},
        })
        self.assertTrue(s.is_charging)
        self.assertEqual(s.soc_curve, [1.0, 2.0, 3.0])
        self.assertEqual(s.power_curve, [10.0, 20.0])
        self.assertEqual(s.current_curve, [])
        self.assertTrue(s.has_curve)

    def test_charging_single_point_is_not_a_curve(self):
        s = ChargingSnapshot.from_payload(
            {"chargeProcess": {"soc": [1]}})
        self.assertFalse(s.has_curve)

    def test_energy_report_slices(self):
        r = EnergyReport.from_payload({
            "totalConsumption": 10,
            "driveConsumptionThisCycle": [{"type": "urban", "value": 8}],
        })
        self.assertEqual(r.total_consumption, 10.0)
        self.assertEqual(r.drive_this_cycle[0].type, "urban")
        self.assertEqual(r.drive_last_cycle, [])

    def test_drive_sections(self):
        sections = parse_drive_sections({"list": [{"startTime": 1,
                                                    "driveMileage": 3}]})
        self.assertEqual(sections[0].drive_mileage, 3.0)

    def test_missing_fields_are_none_not_guessed(self):
        v = Vehicle.from_payload({"vin": "V"})
        self.assertIsNone(v.total_mileage)
        self.assertIsNone(v.plate_no)


# --- storage ----------------------------------------------------------------

class TestStorage(unittest.TestCase):

    def test_vehicle_upsert_is_idempotent(self):
        db = _db()
        for _ in range(3):
            db.upsert_vehicle(Vehicle.from_payload({"vin": "V",
                                                     "totalMileage": 5}))
        self.assertEqual(len(db.vehicles()), 1)
        db.close()

    def test_trip_upsert_updates_not_duplicates(self):
        db = _db()
        first = db.upsert_trip("V", Trip.from_payload(
            {"tripId": 1, "driveDistance": "10km"}))
        second = db.upsert_trip("V", Trip.from_payload(
            {"tripId": 1, "driveMileage": 11.0}))
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(db.trip_count("V"), 1)
        db.close()

    #: ``(column, payload key, first value, second value)`` for the
    #: ``COALESCE(excluded.<col>, <col>)`` columns of ``upsert_trip``. Both
    #: values are non-NULL and different on purpose — see the test below.
    LAST_WRITE_WINS_CASES = (
        ("distance", "driveMileage", 10.0, 20.0),
        # Realistic millisecond epochs; values below 1e11 are read as seconds
        # and scaled by models._ms, which would not test the column.
        ("start_ts_ms", "startTs", 1_700_000_000_000, 1_700_000_600_000),
        ("avg_speed", "avgSpeed", 30.0, 45.0),
        ("max_speed", "maxSpeed", 90.0, 120.0),
    )

    def test_trip_upsert_last_write_wins(self):
        """A re-fetched trip overwrites the stored measurement, not vice versa.

        ``ON CONFLICT ... distance=COALESCE(excluded.distance, distance)`` is
        last-write-wins. Swapping the two arguments makes it first-write-wins,
        and that swap is invisible to any test that only ever overwrites a NULL
        stored value: ``COALESCE(NULL, new)`` and ``COALESCE(new, NULL)`` are
        the same value, so the two directions are symmetric there. Both writes
        here carry a real, different value, and the second one must win.
        """
        for column, key, first, second in self.LAST_WRITE_WINS_CASES:
            with self.subTest(column=column):
                db = _db()
                self.addCleanup(db.close)
                db.upsert_trip("V", Trip.from_payload(
                    {"tripId": 7, key: first}))
                row = db.trips("V")[0]
                self.assertEqual(row[column], first)
                db.upsert_trip("V", Trip.from_payload(
                    {"tripId": 7, key: second}))
                rows = db.trips("V")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][column], second)

    def test_detail_flag_marks_row_without_track_points(self):
        """A detail response with no track points is still a completed fetch."""
        db = _db()
        db.upsert_trip("V", Trip.from_payload({"tripId": 1}))
        self.assertEqual(len(db.trips_needing_detail("V")), 1)
        db.upsert_trip("V", Trip.from_payload({"tripId": 1, "driveMileage": 9.0}),
                       detail=True)
        self.assertEqual(len(db.trips_needing_detail("V")), 0)
        self.assertEqual(db.trips("V")[0]["distance"], 9.0)
        db.close()

    def test_detail_with_track_points_stores_them(self):
        db = _db()
        db.upsert_trip("V", Trip.from_payload({"tripId": 1}))
        db.upsert_trip("V", Trip.from_payload(
            {"tripId": 1, "trackDetail": {"trackPoints": [{"x": 1, "y": 2}]}}),
            detail=True)
        self.assertEqual(len(db.trips_needing_detail("V")), 0)
        points = db._conn.execute(
            "SELECT COUNT(*) FROM trip_track_points").fetchone()[0]
        self.assertEqual(points, 1)
        db.close()

    def test_list_upsert_does_not_mark_detail(self):
        """A trips/list row must stay eligible for enrichment."""
        db = _db()
        db.upsert_trip("V", Trip.from_payload({"tripId": 1, "driveDistance": "5km"}))
        self.assertEqual(len(db.trips_needing_detail("V")), 1)
        db.close()

    def test_cursors_are_per_vehicle(self):
        db = _db()
        db.set_cursor(CURSOR_TRIPS, 100, "A")
        db.set_cursor(CURSOR_TRIPS, 200, "B")
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "A"), 100)
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "B"), 200)
        db.set_cursor(CURSOR_TRIPS, 150, "A")
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "A"), 150)
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "B"), 200)
        db.close()

    def test_charging_session_lifecycle(self):
        db = _db()
        sid = db.open_charging_session("V", 1000.0, 50.0)
        self.assertIsNotNone(sid)
        # A second open while one is open reuses it.
        self.assertEqual(db.open_charging_session("V", 2000.0, 60.0), sid)
        db.update_charging_session(sid, soc=60.0, power=120.0,
                                   minutes_to_complete=30)
        db.update_charging_session(sid, soc=70.0, power=90.0, close=True,
                                   ended_at=3000.0)
        row = db.charging_sessions("V")[0]
        self.assertEqual(row["end_soc"], 70.0)
        self.assertEqual(row["peak_power"], 120.0)   # MAX, so it never shrinks
        self.assertEqual(row["minutes_to_complete"], 30)
        self.assertEqual(row["closed"], 1)
        self.assertIsNone(db.open_session("V"))
        db.close()

    def test_partial_update_does_not_blank(self):
        db = _db()
        sid = db.open_charging_session("V", 1000.0, 50.0)
        db.update_charging_session(sid, soc=60.0, power=120.0)
        db.update_charging_session(sid, soc=61.0)
        row = db.charging_sessions("V")[0]
        self.assertEqual(row["peak_power"], 120.0)
        db.close()

    def test_energy_upsert(self):
        db = _db()
        db.upsert_energy_report("V", "2026-01-01",
                                EnergyReport.from_payload({"totalConsumption": 1}))
        db.upsert_energy_report("V", "2026-01-01",
                                EnergyReport.from_payload({"totalConsumption": 2}))
        rows = db.energy_reports("V")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["total_consumption"], 2.0)
        db.close()

    def test_drive_sections_replaced_not_appended(self):
        db = _db()
        from xpengmate.models import DriveSection
        db.replace_drive_sections("V", "2026-01-01",
                                  [DriveSection.from_payload({"driveMileage": 1})])
        db.replace_drive_sections("V", "2026-01-01",
                                  [DriveSection.from_payload({"driveMileage": 2})])
        n = db._conn.execute("SELECT COUNT(*) FROM drive_sections").fetchone()[0]
        self.assertEqual(n, 1)
        db.close()

    def test_state_dedupes_identical_observations(self):
        db = _db()
        s = VehicleState.from_payload({"odometer": {"total_mileage": 1}})
        db.add_state("V", s, observed_at=1000.0)
        db.add_state("V", s, observed_at=1000.0)
        db.add_state("V", s, observed_at=2000.0)
        self.assertEqual(len(db.states("V")), 2)
        db.close()

    def test_rollback_on_error(self):
        db = _db()
        try:
            with db.transaction() as c:
                c.execute("INSERT INTO meta (key,value) VALUES ('x','1')")
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        row = db._conn.execute(
            "SELECT COUNT(*) FROM meta WHERE key='x'").fetchone()[0]
        self.assertEqual(row, 0)
        db.close()


# --- collectors -------------------------------------------------------------

class TestTripCollector(unittest.TestCase):

    def _fake(self, trips):
        def list_fn(query, body):
            s, e = query["startTs"], query["endTs"]
            return {"list": [t for t in trips
                            if t["endTs"] > s and t["startTs"] < e]}
        return FakeApi({
            "drive_overview": {"vin": "V", "totalOdometer": 1,
                               "ownershipStartTs": 500},
            "trips_list": list_fn,
            "trip_detail": lambda q, b: {"tripId": q["tripId"],
                                         "driveMileage": 1.0},
        })

    def test_bootstrap_uses_ownership_start(self):
        db = _db()
        c = TripCollector(self._fake([]), db)
        cursor = c.bootstrap_cursor(Vehicle.from_payload({"vin": "V"}))
        self.assertEqual(cursor, 500_000)      # 500 ms normalised to ms
        db.close()

    def test_bootstrap_keeps_the_stored_vehicle_payload(self):
        """``driveOverview`` supplies an odometer and nothing else.

        ``bootstrap_cursor`` builds a mileage-only ``Vehicle`` whose ``raw``
        is empty, and ``Vehicle.is_owner`` is derived from ``raw`` — so writing
        that object back unconditionally would replace the server's payload with
        ``{}`` and relabelled every shared car as one this account owns. Only
        ``total_mileage`` is an overview fact; the rest must survive.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle.from_payload({
            "vin": "V", "vehicleTypeCode": "X", "vehicleTypeName": "G6",
            "plateNo": "P", "totalMileage": 1000.0,
            "permissions": {"remoteControl": {}}}))
        before = db.vin("V")

        c = TripCollector(self._fake([]), db)
        c.bootstrap_cursor(Vehicle.from_payload({"vin": "V"}))

        after = db.vin("V")
        self.assertEqual(after["raw_json"], before["raw_json"])
        self.assertEqual(after["is_owner"], 0)
        self.assertEqual(after["vehicle_type_code"], "X")
        self.assertEqual(after["vehicle_type_name"], "G6")
        self.assertEqual(after["plate_no"], "P")
        # ``_fake``'s driveOverview reports totalOdometer=1.
        self.assertEqual(after["total_mileage"], 1.0)

    def test_bootstrap_reuses_stored_cursor(self):
        db = _db()
        db.set_cursor(CURSOR_TRIPS, 4242, "V")
        c = TripCollector(self._fake([]), db)
        self.assertEqual(c.bootstrap_cursor(Vehicle.from_payload({"vin": "V"})),
                         4242)
        db.close()

    def test_backfill_advances_past_last_end(self):
        db = _db()
        # Realistic millisecond epochs. Values below 1e11 are treated as
        # seconds and scaled, so sub-1e11 fixtures would not test what we mean.
        base = 1_700_000_000_000
        trips = [{"tripId": 1, "startTs": base, "endTs": base + 1000},
                 {"tripId": 2, "startTs": base + 2000, "endTs": base + 3000}]
        c = TripCollector(self._fake(trips), db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base - 1000,
                   until_ms=base + 3001)
        self.assertEqual(db.trip_count("V"), 2)
        # Cursor lands one past the newest endTs it saw.
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 3001)
        db.close()

    def test_backfill_empty_window_advances(self):
        db = _db()
        c = TripCollector(self._fake([]), db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=0,
                   until_ms=10 * 24 * 3600 * 1000)
        # No trips anywhere, so the cursor should still have moved forward
        # rather than stalling on the same empty window.
        self.assertGreater(db.get_cursor(CURSOR_TRIPS, "V"), 0)
        db.close()

    def test_backfill_terminates_when_server_ignores_window(self):
        """A server that ignores startTs must not spin forever."""
        db = _db()
        base = 1_700_000_000_000
        stuck = [{"tripId": 1, "startTs": base, "endTs": base + 1000}]
        # Deliberately ignores the requested window: every call returns the
        # same row, so forward progress must come from the cursor alone.
        api = FakeApi({
            "drive_overview": {"ownershipStartTs": 0},
            "trips_list": lambda q, b: {"list": stuck},
        })
        c = TripCollector(api, db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base - 1000,
                   until_ms=base + 10_000, max_windows=8)
        calls = api.names().count("trips_list")
        self.assertGreaterEqual(calls, 1)
        # Termination is guaranteed by max_windows; the cursor must have
        # advanced each round or a real unbounded run would loop forever.
        self.assertLessEqual(calls, 8)
        self.assertGreater(db.get_cursor(CURSOR_TRIPS, "V"), base - 1000)
        self.assertEqual(db.trip_count("V"), 1)   # still idempotent
        db.close()

    def test_business_error_stops_backfill_without_raising(self):
        db = _db()
        try:
            api = FakeApi({"drive_overview": {"ownershipStartTs": 0},
                           "trips_list": _raise_business})
            c = TripCollector(api, db)
            # Seed a cursor first, so "stopped advancing" is observable as "the
            # stored value did not change" rather than "there is no row at all".
            db.set_cursor(CURSOR_TRIPS, 4242, "V", note="seeded")

            result = c.backfill(Vehicle.from_payload({"vin": "V"}),
                                since_ms=4242, until_ms=5000)

            # The decline is absorbed: the caller gets the collector back
            # rather than an exception it would have to tell apart from a
            # transport failure.
            self.assertIs(result, c)
            # Exactly one request. The window is a week wide, so the loop would
            # otherwise re-ask the same rejected window until max_windows ran
            # out — 64 identical requests and 64 log rows.
            self.assertEqual(api.names(), ["trips_list"])
            # The cursor stays put, so the refused window is never marked as
            # covered and the next run resumes from the last real position.
            self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), 4242)
            self.assertEqual(db.trip_count("V"), 0)
            # What the server actually said is on record: business code, its
            # message, and the endpoint that produced them.
            polls = db.recent_polls(10)
            self.assertEqual(len(polls), 1)
            self.assertEqual(polls[0]["endpoint"], E.TRIPS_LIST.path)
            self.assertEqual(polls[0]["vin"], "V")
            self.assertEqual(polls[0]["ok"], 0)
            self.assertEqual(polls[0]["code"], "999")
            self.assertEqual(polls[0]["msg"], "nope")
        finally:
            db.close()

    def test_fetch_details_marks_rows(self):
        db = _db()
        c = TripCollector(self._fake([]), db)
        db.upsert_trip("V", Trip.from_payload({"tripId": 5}))
        self.assertEqual(c.fetch_details(Vehicle.from_payload({"vin": "V"})), 1)
        self.assertEqual(len(db.trips_needing_detail("V")), 0)
        db.close()

    def test_fetch_details_failure_is_recorded_and_pass_continues(self):
        db = _db()
        api = FakeApi({"trip_detail": _raise_business})
        c = TripCollector(api, db)
        db.upsert_trip("V", Trip.from_payload({"tripId": 5}))
        db.upsert_trip("V", Trip.from_payload({"tripId": 6}))
        try:
            # Both rows are attempted: one refusal does not end the pass.
            self.assertEqual(c.fetch_details(Vehicle.from_payload({"vin": "V"})), 0)
            self.assertEqual(api.names(), ["trip_detail", "trip_detail"])
            # Still pending, and each refusal is on record with its trip id.
            self.assertEqual(len(db.trips_needing_detail("V")), 2)
            polls = db.recent_polls(10)
            self.assertEqual(len(polls), 2)
            for p in polls:
                self.assertEqual(p["endpoint"], E.TRIP_DETAIL.path)
                self.assertEqual(p["vin"], "V")
                self.assertEqual(p["ok"], 0)
                self.assertEqual(p["code"], "999")
                self.assertTrue(p["msg"].endswith(": nope"))
            self.assertEqual({p["msg"] for p in polls}, {"5: nope", "6: nope"})
        finally:
            db.close()


def _windows(api, vin="V"):
    """The ``(startTs, endTs)`` pairs a fake was asked for, in call order."""
    return [(q["startTs"], q["endTs"]) for name, q, _ in api.calls
            if name == "trips_list" and q["vin"] == vin]


def _trip_ids(db, vin="V"):
    return sorted(r["trip_id"] for r in db.trips(vin))


class TestTripCursorAdvance(unittest.TestCase):
    """Exactly where the trip cursor lands, and why it cannot land elsewhere.

    ``backfill`` returns ``self``, so the only thing a caller ever learns about
    progress is the integer in ``cursors``. Every value below is asserted
    exactly, together with the window it was derived from, because the two
    halves fail differently: a cursor that stores the right number while
    requesting the wrong window leaves a hole, and a cursor that requests the
    right windows while storing the wrong number re-reads forever. The observable
    symptom for both is "a few trips are missing", which no assertion of the
    form ``assertGreater(cursor, 0)`` can see.
    """

    #: ``window_ms`` inside :meth:`TripCollector.backfill` — one week.
    WEEK_MS = 7 * 24 * 3600 * 1000

    #: A millisecond epoch. Fixtures below this magnitude get silently scaled
    #: by ``models._ms`` and would test the unit heuristic instead.
    BASE = 1_700_000_000_000

    def _honouring(self, trips, db):
        """A fake that returns only the rows overlapping the asked window."""
        def list_fn(query, body):
            start, end = query["startTs"], query["endTs"]
            vin = query.get("vin", "V")
            return {"list": [t for t in trips
                             if t.get("vin", "V") == vin
                             and t["endTs"] > start and t["startTs"] < end]}

        api = FakeApi({"drive_overview": {"vin": "V", "totalOdometer": 1,
                                          "ownershipStartTs": 500},
                       "trips_list": list_fn})
        return TripCollector(api, db), api

    def _oblivious(self, rows, db):
        """A fake that ignores the window entirely and replays ``rows``."""
        api = FakeApi({"drive_overview": {"vin": "V", "totalOdometer": 1,
                                          "ownershipStartTs": 500},
                       "trips_list": lambda q, b: {"list": list(rows)}})
        return TripCollector(api, db), api

    def test_second_pass_resumes_exactly_one_ms_past_the_first_pass_data(self):
        """The headline claim: pass two starts where pass one's data ended.

        Pass one sees a trip ending at ``base + 3000`` and stores
        ``base + 3001``. Pass two must therefore *request* ``startTs ==
        base + 3001`` — not ``base + 3000`` (the trip's own end, which would
        re-read it) and not ``base + 3002`` (which would step over the instant
        between them). Then it stores ``base + 9001``, one past the newest
        ``endTs`` of the second batch.
        """
        base = self.BASE
        db = _db()
        trips = [{"tripId": 1, "startTs": base, "endTs": base + 1000},
                 {"tripId": 2, "startTs": base + 2000, "endTs": base + 3000},
                 {"tripId": 3, "startTs": base + 5000, "endTs": base + 9000}]
        c, api = self._honouring(trips, db)
        v = Vehicle.from_payload({"vin": "V"})

        c.backfill(v, since_ms=base - 1000, until_ms=base + 3001)
        self.assertEqual(_windows(api), [(base - 1000, base + 3001)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 3001)
        self.assertEqual(_trip_ids(db), [1, 2])

        c.backfill(v, until_ms=base + 9001)
        self.assertEqual(_windows(api),
                         [(base - 1000, base + 3001),
                          (base + 3001, base + 9001)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 9001)
        self.assertEqual(_trip_ids(db), [1, 2, 3])

        # A third pass over the same horizon resumes at ``base + 9001``, which
        # already reaches the horizon, so it must not spend a request.
        c.backfill(v, until_ms=base + 9001)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 9001)
        db.close()

    def test_the_one_ms_step_and_the_exclusive_query_leave_a_one_ms_hole(self):
        """The cursor is ``newest + 1`` and the next window asks ``endTs >
        startTs``, so ``endTs == newest + 1`` is the one instant no window
        covers. Pinned as observed behaviour: a trip ending exactly 1 ms after
        the previous one is never stored, and no later pass recovers it.
        """
        base = self.BASE
        db = _db()
        trips = [{"tripId": 1, "startTs": base, "endTs": base + 3000},
                 {"tripId": 2, "startTs": base + 3001, "endTs": base + 3001}]
        c, api = self._honouring(trips, db)
        v = Vehicle.from_payload({"vin": "V"})

        c.backfill(v, since_ms=base - 1000, until_ms=base + 3001)
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 3001)
        c.backfill(v, until_ms=base + 9001)
        self.assertEqual(_windows(api),
                         [(base - 1000, base + 3001),
                          (base + 3001, base + 9001)])
        # Trip 2 ends on the cursor, so both windows reject it.
        self.assertEqual(_trip_ids(db), [1])
        db.close()

    def test_an_empty_window_advances_by_exactly_one_week(self):
        """An empty window is not a reason to stall: the cursor jumps the whole
        window, ``604_800_000`` ms, twice over for a two-week horizon. A bare
        ``assertGreater(cursor, 0)`` cannot see the step size: halving
        the window, or advancing a day at a time, would also pass it.
        """
        base, week = self.BASE, self.WEEK_MS
        db = _db()
        c, api = self._honouring([], db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base,
                   until_ms=base + 2 * week)
        self.assertEqual(_windows(api),
                         [(base, base + week),
                          (base + week, base + 2 * week)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 2 * week)
        db.close()

    def test_the_last_window_is_clamped_to_the_horizon(self):
        """A horizon that is not a whole number of weeks still terminates on
        the horizon exactly — the trailing partial window is requested, and the
        cursor stops at ``until_ms`` rather than overshooting it.
        """
        base, week = self.BASE, self.WEEK_MS
        horizon = base + 700_000_000
        db = _db()
        c, api = self._honouring([], db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base,
                   until_ms=horizon)
        self.assertEqual(_windows(api),
                         [(base, base + week), (base + week, horizon)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), horizon)
        db.close()

    def test_max_windows_stops_mid_stream_and_the_next_pass_resumes_there(self):
        """``max_windows`` truncates a pass, so the cursor must record how far
        the *data* got rather than the window boundary — and the following
        pass must pick up from that exact millisecond.
        """
        base, week = self.BASE, self.WEEK_MS
        horizon = base + 3 * week
        db = _db()
        trips = [{"tripId": 1, "startTs": base, "endTs": base + 1000},
                 {"tripId": 2, "startTs": base + 2000, "endTs": base + 3000},
                 {"tripId": 3, "startTs": base + 5000, "endTs": base + 9000}]
        c, api = self._honouring(trips, db)
        v = Vehicle.from_payload({"vin": "V"})

        c.backfill(v, since_ms=base - 1000, until_ms=horizon, max_windows=2)
        self.assertEqual(_windows(api),
                         [(base - 1000, base + week - 1000),
                          (base + 9001, base + week + 9001)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + week + 9001)
        self.assertEqual(_trip_ids(db), [1, 2, 3])

        c.backfill(v, until_ms=horizon)
        self.assertEqual(_windows(api)[2:],
                         [(base + week + 9001, base + 2 * week + 9001),
                          (base + 2 * week + 9001, horizon)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), horizon)
        db.close()

    def test_a_window_whose_rows_all_end_before_the_cursor_takes_the_window(self):
        """Nothing usable in the response, observed rather than assumed.

        Every row here ends before the scan point, so the server has to be one
        that *returns* those rows rather than one that filters them — the
        empty-window branch would take the same shape and prove nothing about
        where the cursor goes. With no usable ``endTs`` the data says nothing
        about the window's end, so the cursor must land exactly on the window
        boundary: never the stale ``newest`` it was seeded from, and never a
        millisecond at a time, which is a backfill that has quietly stopped.
        """
        base = self.BASE
        start = base + 5_000_000
        horizon = start + 10
        db = _db()
        stale = [{"tripId": 1, "startTs": base, "endTs": base + 1000}]
        c, api = self._oblivious(stale, db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=start,
                   until_ms=horizon, max_windows=3)
        self.assertEqual(_windows(api), [(start, horizon)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), horizon)
        self.assertEqual(db.trip_count("V"), 1)
        db.close()

    def test_a_server_that_replays_one_row_takes_the_whole_window(self):
        """Step amplitude against a server that ignores ``startTs``.

        The first window still advances to ``base + 1001`` — it saw a real
        ``endTs``. Every later window sees the same row, already behind the
        cursor, so the data says nothing about where that window ends and the
        cursor takes the whole window rather than creeping by a millisecond.
        """
        base = self.BASE
        db = _db()
        stale = [{"tripId": 1, "startTs": base, "endTs": base + 1000}]
        c, api = self._oblivious(stale, db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base - 1000,
                   until_ms=base + 10_000, max_windows=8)
        self.assertEqual(_windows(api),
                         [(base - 1000, base + 10_000),
                          (base + 1001, base + 10_000)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 10_000)
        self.assertEqual(db.trip_count("V"), 1)   # upsert stayed idempotent
        db.close()

    def test_rows_without_a_usable_end_ts_advance_by_the_whole_window(self):
        """A window whose rows carry no ``endTs`` says nothing about where it
        ends, so the cursor takes the whole window.

        Stepping by ``cursor + 1`` would creep a millisecond per window: a full
        64-window pass would move the cursor 64 ms, roughly 9.4 million passes
        to cross one week. That is a backfill that has silently stopped, while
        every log line still says a window completed.
        """
        base = self.BASE
        db = _db()
        rows = [{"tripId": 1, "startTs": base},
                {"tripId": 2, "startTs": base + 1}]
        c, api = self._oblivious(rows, db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base,
                   until_ms=base + 3 * self.WEEK_MS)
        windows = _windows(api)
        # Three windows reach the three-week horizon, not 64 one-millisecond
        # steps that never get there.
        self.assertEqual(windows, [
            (base, base + self.WEEK_MS),
            (base + self.WEEK_MS, base + 2 * self.WEEK_MS),
            (base + 2 * self.WEEK_MS, base + 3 * self.WEEK_MS),
        ])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 3 * self.WEEK_MS)
        self.assertEqual(_trip_ids(db), [1, 2])
        db.close()

    def test_a_row_beyond_the_requested_window_cannot_overshoot_it(self):
        """The cursor may not run past the window that was asked for.

        A row whose ``endTs`` lies past ``window_end`` must not push the cursor
        past the horizon: the loop would stop, the next pass could not resume,
        and the trips between the window we requested and the ``endTs`` the
        server volunteered would never be asked for. Trip 2 lives in exactly
        that gap and would be lost with no error anywhere.
        """
        base = self.BASE
        db = _db()
        trips = [{"tripId": 1, "startTs": base, "endTs": base + 5_000_000},
                 {"tripId": 2, "startTs": base + 3002, "endTs": base + 400_000}]
        c, api = self._honouring(trips, db)
        v = Vehicle.from_payload({"vin": "V"})

        c.backfill(v, since_ms=base - 1000, until_ms=base + 3001)
        self.assertEqual(_windows(api), [(base - 1000, base + 3001)])
        # Clamped to the horizon: the trip we can vouch for ends there.
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 3002)
        self.assertEqual(_trip_ids(db), [1])

        # A later pass resumes from the clamp rather than from beyond it, so
        # the trip sitting in the gap is still reachable.
        c.backfill(v, since_ms=base - 1000, until_ms=base + 9001)
        self.assertGreater(len(api.calls), 1)
        self.assertEqual(_trip_ids(db), [1, 2])
        db.close()

    def test_cursors_are_per_vehicle_and_never_interfere(self):
        """Two vehicles, one cursor row each. A shared account interleaves them
        on the same account endpoint, so a cursor keyed by the wrong VIN — or
        moved by the other car's rows — would hand one car the other's scan
        position and skip a week of its trips.
        """
        base = self.BASE
        db = _db()
        trips = [{"vin": "A", "tripId": 1, "startTs": base,
                  "endTs": base + 1000},
                 {"vin": "B", "tripId": 2, "startTs": base + 2000,
                  "endTs": base + 4000}]
        c, api = self._honouring(trips, db)
        horizon = base + 3001
        c.backfill(Vehicle.from_payload({"vin": "A"}), since_ms=base - 1000,
                   until_ms=horizon)
        c.backfill(Vehicle.from_payload({"vin": "B"}), since_ms=base - 1000,
                   until_ms=horizon)
        # A's cursor stops on the horizon: its own second window came back
        # empty, so the empty-window rule (a whole window) is what closed it.
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "A"), horizon)
        # B's trip claims an endTs past the horizon, so the cursor is clamped
        # to one past the window that was requested rather than jumping past
        # the horizon and stranding every trip in between.
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "B"), horizon + 1)
        self.assertEqual(_windows(api, "A"),
                         [(base - 1000, horizon), (base + 1001, horizon)])
        self.assertEqual(_windows(api, "B"), [(base - 1000, horizon)])
        self.assertEqual(_trip_ids(db, "A"), [1])
        self.assertEqual(_trip_ids(db, "B"), [2])
        db.close()

    def test_a_rejected_window_leaves_the_cursor_at_the_last_completed_one(self):
        """A business code mid-stream ends the pass without rewinding: the
        cursor keeps the last window's data-derived value, so the next pass
        re-requests from there rather than from a window boundary the trips in
        between were already collected for.
        """
        base, week = self.BASE, self.WEEK_MS
        db = _db()
        served = []

        def flaky(query, body):
            served.append((query["startTs"], query["endTs"]))
            if len(served) == 1:
                return {"list": [{"tripId": 1, "startTs": base,
                                  "endTs": base + 1000}]}
            raise BusinessCodeError(999, "nope", "/x")

        api = FakeApi({"drive_overview": {"vin": "V", "ownershipStartTs": 0},
                       "trips_list": flaky})
        c = TripCollector(api, db)
        c.backfill(Vehicle.from_payload({"vin": "V"}), since_ms=base,
                   until_ms=base + 3 * week)
        self.assertEqual(served, [(base, base + week), (base + 1001,
                                                         base + week + 1001)])
        self.assertEqual(db.get_cursor(CURSOR_TRIPS, "V"), base + 1001)
        self.assertEqual(_trip_ids(db), [1])
        # The refusal is on record, and only the refusal is: a window that
        # answered leaves no row, so this count is the number of declines and
        # not the number of windows served.
        polls = db.recent_polls(10)
        self.assertEqual(len(polls), 1)
        self.assertEqual(polls[0]["endpoint"], E.TRIPS_LIST.path)
        self.assertEqual(polls[0]["ok"], 0)
        self.assertEqual(polls[0]["code"], "999")
        self.assertEqual(polls[0]["msg"], "nope")
        db.close()


def _raise_business(query, body):
    raise BusinessCodeError(999, "nope", "/x")


class TestChargingCollector(unittest.TestCase):
    #: The collector's own clock: 2023-11-14T22:13:20Z. Chosen so that a
    #: stamp taken from the server side cannot be mistaken for it by
    #: anything short of an exact comparison.
    OBSERVED = 1_700_000_000.0
    #: ``_ms`` reads 100000 as a seconds-scaled value -> 100_000_000 ms,
    #: i.e. 1973-03-03. Half a century off ``OBSERVED``, and a guess rather
    #: than a reading, which is the whole reason a session must not be
    #: dated from it.
    SERVER_TS = 100_000
    #: What ``SERVER_TS`` would become if it were trusted as seconds.
    SERVER_S = 100_000.0

    def _api_with_a_stamp(self, state):
        """Latest-record stub carrying a server stamp decades off our clock."""
        return FakeApi({"latest_charging_record": lambda q, b: {
            "isCharging": state["charging"],
            "currentStatus": {"soc": state["soc"], "power": 110.0,
                              "ts": self.SERVER_TS},
        }})

    def test_session_starts_on_our_clock_not_the_servers(self):
        """``started_at`` is when *we* first saw charging, not ``ts_ms``.

        Both ends of a session are collector wall-clock, because the server
        offers no start/end pair of its own and its lone stamp is a guess
        whenever ``ts_unit`` says seconds-scaled. Pairing that guess with an
        observed end produces a duration across two clocks, which the schema
        then reports as seconds.
        """
        db = _db()
        state = {"charging": True, "soc": 40.0}
        c = ChargingCollector(self._api_with_a_stamp(state), db)
        snap = c.poll(Vehicle.from_payload({"vin": "V"}),
                      observed_at=self.OBSERVED)

        # Precondition: the response really did carry a timestamp, and it
        # really was the scaled kind -- so "the server had nothing to offer"
        # cannot explain the value asserted below.
        self.assertEqual(snap.ts_ms, 100_000_000)
        self.assertEqual(snap.ts_unit, TimestampUnit.SECONDS_SCALED)

        rows = db.charging_sessions("V")
        # Positive control: a session was opened, and this is that row.
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["closed"], 0)
        self.assertEqual(rows[0]["start_soc"], 40.0)
        self.assertEqual(db.open_session("V")["id"], rows[0]["id"])

        self.assertEqual(rows[0]["started_at"], self.OBSERVED)
        self.assertNotEqual(rows[0]["started_at"], self.SERVER_S)

        # The server's guess is not discarded, only kept out of the clock:
        # it is still on record on the sample, next to our own reading.
        sample = db._conn.execute(
            "SELECT * FROM charging_samples WHERE vin=?", ("V",)).fetchone()
        self.assertEqual(sample["ts_ms"], 100_000_000)
        self.assertEqual(sample["soc"], 40.0)
        self.assertEqual(sample["observed_at"], self.OBSERVED)
        db.close()

    def test_a_closed_session_spans_a_single_clock(self):
        """Both ends come from the collector, so the duration is a real gap."""
        db = _db()
        state = {"charging": True, "soc": 40.0}
        c = ChargingCollector(self._api_with_a_stamp(state), db)
        v = Vehicle.from_payload({"vin": "V"})
        c.poll(v, observed_at=self.OBSERVED)
        state["soc"] = 55.0
        c.poll(v, observed_at=self.OBSERVED + 1200.0)
        state.update(charging=False, soc=80.0)
        c.poll(v, observed_at=self.OBSERVED + 1800.0, force_close=True)

        rows = db.charging_sessions("V")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["closed"], 1)
        self.assertEqual(row["start_soc"], 40.0)
        self.assertEqual(row["end_soc"], 80.0)
        self.assertEqual(row["started_at"], self.OBSERVED)
        self.assertEqual(row["ended_at"], self.OBSERVED + 1800.0)

        # What a reader is shown: half an hour of collector wall-clock.
        summary = charging_summary(db, "V")[0]
        self.assertEqual(summary.started_at, self.OBSERVED)
        self.assertEqual(summary.ended_at, self.OBSERVED + 1800.0)
        self.assertEqual(summary.duration_seconds, 1800.0)
        # Never the figure a server-dated start would produce: 30 minutes
        # smeared across 50 years of clock difference.
        self.assertNotEqual(summary.duration_seconds,
                            self.OBSERVED + 1800.0 - self.SERVER_S)
        db.close()

    def test_a_response_with_no_stamp_still_starts_on_our_clock(self):
        """No ``ts`` at all takes the fallback path, and it lands on the same clock."""
        db = _db()
        api = FakeApi({"latest_charging_record": {
            "isCharging": True,
            "currentStatus": {"soc": 33.0, "power": 7.0}}})
        snap = ChargingCollector(api, db).poll(
            Vehicle.from_payload({"vin": "V"}), observed_at=self.OBSERVED)

        self.assertIsNone(snap.ts_ms)
        rows = db.charging_sessions("V")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["start_soc"], 33.0)
        self.assertEqual(rows[0]["started_at"], self.OBSERVED)
        db.close()

    def test_opens_then_reuses_then_closes(self):
        db = _db()
        state = {"charging": True, "soc": 50.0}
        api = FakeApi({"latest_charging_record": lambda q, b: {
            "isCharging": state["charging"],
            "currentStatus": {"soc": state["soc"], "power": 100.0,
                              "ts": 1000},
        }})
        c = ChargingCollector(api, db)
        v = Vehicle.from_payload({"vin": "V"})
        c.poll(v, observed_at=100.0)
        self.assertIsNotNone(db.open_session("V"))
        c.poll(v, observed_at=200.0)
        self.assertEqual(len(db.charging_sessions("V")), 1)

        state.update(charging=False, soc=80.0)
        c.poll(v, observed_at=300.0, force_close=True)
        rows = db.charging_sessions("V")
        self.assertEqual(rows[0]["closed"], 1)
        self.assertEqual(rows[0]["end_soc"], 80.0)
        db.close()

    def test_samples_are_recorded(self):
        db = _db()
        api = FakeApi({"latest_charging_record": {
            "isCharging": True,
            "currentStatus": {"soc": 10, "power": 5, "ts": 1}}})
        ChargingCollector(api, db).poll(Vehicle.from_payload({"vin": "V"}),
                                        observed_at=1.0)
        n = db._conn.execute("SELECT COUNT(*) FROM charging_samples").fetchone()[0]
        self.assertEqual(n, 1)
        db.close()


class TestCollectorRun(unittest.TestCase):

    def test_one_vehicle_failure_does_not_stop_the_others(self):
        db = _db()
        responses = {
            "my_vehicles": {"vehicles": [
                {"vin": "A", "vehicleTypeCode": "T"},
                {"vin": "B", "vehicleTypeCode": "T"},
            ]},
        }

        def widget(query, body):
            if body.get("vin") == "A":
                raise ProtocolError("boom")
            return {"odometer": {"total_mileage": 5}}

        responses["widget_vehicle_state"] = widget
        api = FakeApi(responses)
        report = Collector(api, db).run_once(backfill_trips=False,
                                             poll_charging=False)
        self.assertEqual(report.vehicles, 2)
        self.assertEqual(report.states, 1)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("A", report.errors[0])
        db.close()

    def test_report_summary_is_informative(self):
        db = _db()
        api = FakeApi({"my_vehicles": {"vehicles": []}})
        report = Collector(api, db).run_once()
        self.assertEqual(report.vehicles, 0)
        self.assertTrue(report.ok)
        self.assertIn("vehicles=0", report.summary())
        db.close()


class TestEndpoints(unittest.TestCase):

    def test_registry_paths_match_recovered_values(self):
        self.assertEqual(E.TRIPS_LIST.path,
                         "/flow/cv2/h5/adTripsReport/trips/list")
        self.assertEqual(E.TRIP_DETAIL.path,
                         "/flow/cv2/h5/adTripsReport/trips/detail")
        self.assertEqual(E.WIDGET_VEHICLE_STATE.path,
                         "/biz/v5/widget/vehicle/state")
        self.assertEqual(E.LATEST_CHARGING_RECORD.path,
                         "/vmp-charging/cv2/charging/chargingRecord/latest")
        self.assertEqual(E.ENERGY_DAY_DETAIL.path,
                         "/flow/cv2/h5/energyReport/report/day/detail")
        self.assertEqual(E.DRIVE_OVERVIEW.path,
                         "/flow/cv2/h5/adTripsReport/driveOverview")

    def test_url_building(self):
        self.assertTrue(E.VEHICLES.url().startswith("https://apigw.dm.xiaopeng.com/"))

    def test_get_unknown_raises(self):
        with self.assertRaises(KeyError):
            E.get("nope")

    def test_trips_list_is_query_style(self):
        self.assertEqual(E.TRIPS_LIST.style, "query")
        self.assertEqual(E.VEHICLES.style, "body")



class TestRetentionAndSchema(unittest.TestCase):
    """Retention must never touch the dataset it exists to protect."""

    def _seed(self, db):
        db.upsert_vehicle(Vehicle.from_payload({"vin": "V",
                                                "vehicleTypeCode": "T"}))
        old = time.time() - 100 * 86400
        for i in range(4):
            db.add_state("V", VehicleState.from_payload(
                {"odometer": {"total_mileage": i}}), observed_at=old + i)
        db.add_state("V", VehicleState.from_payload(
            {"odometer": {"total_mileage": 99}}), observed_at=time.time())
        db.upsert_trip("V", Trip.from_payload({"tripId": 1, "startTs": 1,
                                               "endTs": 2,
                                               "driveDistance": "5km"}))

    def test_dry_run_changes_nothing(self):
        db = _db()
        self._seed(db)
        before = db.stats("V")["states"]
        removed = db.prune(30, dry_run=True)
        self.assertEqual(removed["vehicle_states"], 4)
        self.assertEqual(db.stats("V")["states"], before)
        db.close()

    def test_prune_deletes_old_operational_rows(self):
        db = _db()
        self._seed(db)
        removed = db.prune(30)
        self.assertEqual(removed["vehicle_states"], 4)
        self.assertEqual(db.stats("V")["states"], 1)
        db.close()

    def test_prune_never_deletes_trips(self):
        db = _db()
        self._seed(db)
        db.prune(1)
        self.assertEqual(db.trip_count("V"), 1)
        self.assertEqual(db.trip_distance_total("V"), 5.0)
        db.close()

    def test_prune_zero_or_negative_is_a_noop(self):
        db = _db()
        self._seed(db)
        for days in (0, -1):
            self.assertEqual(sum(db.prune(days).values()), 0)
        self.assertEqual(db.stats("V")["states"], 5)
        db.close()

    def test_prunable_list_excludes_the_dataset(self):
        tables = {t for t, _ in Database.PRUNABLE}
        for protected in ("trips", "charging_sessions", "energy_reports",
                          "drive_sections", "vehicles", "cursors"):
            self.assertNotIn(protected, tables)


class TestSchemaVersionGuard(unittest.TestCase):
    """An older binary must refuse a newer database rather than corrupt it."""

    def test_newer_schema_is_refused(self):
        path = os.path.join(tempfile.mkdtemp(), "future.db")
        db = Database(path)
        db._conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        db.close()
        with self.assertRaises(SchemaVersionError):
            Database(path)

    def test_error_mentions_both_versions(self):
        path = os.path.join(tempfile.mkdtemp(), "future.db")
        db = Database(path)
        db._conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        db.close()
        with self.assertRaises(SchemaVersionError) as ctx:
            Database(path)
        self.assertIn("999", str(ctx.exception))
        self.assertIn(str(SCHEMA_VERSION), str(ctx.exception))

    def test_same_version_opens(self):
        path = os.path.join(tempfile.mkdtemp(), "current.db")
        db = Database(path)
        db.close()
        again = Database(path)     # must not raise
        again.close()

    def test_unparseable_marker_is_tolerated(self):
        path = os.path.join(tempfile.mkdtemp(), "odd.db")
        db = Database(path)
        db._conn.execute("UPDATE meta SET value='banana' "
                         "WHERE key='schema_version'")
        db.close()
        again = Database(path)     # unknown marker: leave it be
        again.close()


class TestDatabasePermissions(unittest.TestCase):
    """The database holds VINs, plates and activity history — it must not be
    world-readable just because SQLite inherits the process umask."""

    def _mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_new_database_is_owner_only(self):
        path = os.path.join(tempfile.mkdtemp(), "perm.db")
        Database(path).close()
        self.assertEqual(self._mode(path) & 0o077, 0,
                         f"database is readable by others: "
                         f"{oct(self._mode(path))}")

    def test_existing_loose_database_is_tightened_on_open(self):
        path = os.path.join(tempfile.mkdtemp(), "loose.db")
        Database(path).close()
        os.chmod(path, 0o644)          # simulate an older build
        self.assertEqual(self._mode(path), 0o644)
        Database(path).close()          # reopening must re-harden
        self.assertEqual(self._mode(path) & 0o077, 0)

    def test_ownership_is_not_destroyed(self):
        path = os.path.join(tempfile.mkdtemp(), "keep.db")
        Database(path).close()
        Database(path).close()
        self.assertTrue(self._mode(path) & 0o700,
                        "owner must keep read/write on its own database")

    @unittest.skipUnless(os.name == "posix",
                         "POSIX permission bits are meaningless here")
    def test_hardening_failure_does_not_block_collection(self):
        # A filesystem without POSIX permissions must not stop the collector.
        path = os.path.join(tempfile.mkdtemp(), "odd.db")
        db = Database(path)
        os.chmod(path, 0o644)   # group/world bits set, so hardening is attempted
        with mock.patch("os.chmod", side_effect=OSError("nope")), \
                self.assertLogs("xpengmate.storage", level="WARNING") as logs:
            db._harden_permissions()   # must swallow
        self.assertIn(path, logs.output[0])
        self.assertIn("nope", logs.output[0])
        self.assertEqual(self._mode(path) & 0o077, 0o044)
        db.close()


class TestCloseNeverMasksTheRealError(unittest.TestCase):
    """A failing close must not replace the exception being handled.

    There are two pulls on ``close`` and they point opposite ways: the flag
    must not claim success for a close that failed, and it must not throw on
    the way out of a ``with`` block and bury whatever was already in flight.
    Swallowing the error satisfies only the second pull; raising from close
    satisfies only the first.
    """

    #: Every instance these subclasses create, including ones whose
    #: constructor raised. Both subclasses raise from close() by design, so
    #: nothing else releases the handle and each test would leak it.
    _created: List[Database] = []

    @classmethod
    def _register(cls, db):
        TestCloseNeverMasksTheRealError._created.append(db)

    class _CloseFails(Database):
        def __init__(self, path):
            try:
                super().__init__(path)
            except BaseException:
                TestCloseNeverMasksTheRealError._register(self)
                raise
            TestCloseNeverMasksTheRealError._register(self)

        def close(self):
            raise sqlite3.OperationalError("close failed")

    class _InitFails(Database):
        def __init__(self, path):
            try:
                super().__init__(path)
            except BaseException:
                TestCloseNeverMasksTheRealError._register(self)
                raise

        def initialise(self):
            raise ValueError("SCHEMA REJECTED")

        def close(self):
            raise sqlite3.OperationalError("close failed")

    def setUp(self):
        type(self)._created = []
        self.addCleanup(self._force_close_all)

    def _force_close_all(self):
        for db in type(self)._created:
            try:
                db._conn.close()
            except Exception:
                pass

    def _open(self, cls, name):
        return cls(os.path.join(tempfile.mkdtemp(), name))

    def test_exit_preserves_the_original_exception(self):
        try:
            with self._open(self._CloseFails, "a.db"):
                raise ValueError("ORIGINAL failure")
        except BaseException as exc:          # noqa: BLE001 - we assert on it
            self.assertIsInstance(exc, ValueError)
            self.assertIn("ORIGINAL", str(exc))
        else:
            self.fail("the original exception was swallowed")

    def test_constructor_cleanup_preserves_the_original_exception(self):
        with self.assertRaises(ValueError) as ctx:
            self._open(self._InitFails, "b.db")
        self.assertIn("SCHEMA REJECTED", str(ctx.exception))

    def test_explicit_close_still_surfaces_its_own_failure(self):
        db = self._open(self._CloseFails, "c.db")
        with self.assertRaises(sqlite3.OperationalError):
            db.close()

    def test_close_quietly_returns_the_failure_instead_of_raising(self):
        db = self._open(self._CloseFails, "d.db")
        failure = db.close_quietly()
        self.assertIsInstance(failure, sqlite3.OperationalError)

    def test_close_error_slot_starts_empty(self):
        db = self._open(Database, "e.db")
        self.assertIsNone(db._close_error)
        db.close()


class TestConnectionBoundaryIsDeclared(unittest.TestCase):
    """``Database._conn`` is private; analytics must use the declared hatch.

    ``stats``, ``webreport`` and ``doctor`` need cross-table aggregates and
    windowed reads that the per-row API does not carry. Reaching into the
    private attribute from those modules would make a private field a public
    one by accident. :meth:`Database.aggregate` exists so that boundary is a
    decision rather than an erosion.
    """

    #: Every module in the package except :attr:`OWNER`. ``__init__.py`` is in
    #: the list because a package that re-exported a helper reaching into
    #: ``_conn`` is the same boundary erosion, one indirection away.
    ANALYTICS = ("__init__.py", "stats.py", "webreport.py", "doctor.py",
                 "export.py", "collectors.py", "cli.py", "models.py",
                 "credentials.py", "clientinfo.py", "authz.py", "signing.py",
                 "crypto.py", "errors.py", "endpoints.py", "http.py",
                 "constants.py", "geofence.py", "mqttpub.py", "vault.py",
                 "publisher.py", "mqtt_client.py", "sampler.py",
                 "car_commands.py", "status_merge.py", "car_link.py",
                 "control_gate.py",
                 "mqtt_inbound.py", "mqtt_sub.py",
                 "mqtt_reconnect.py", "vehicle_models.py", "server.py",
                 "pg_sync.py", "cloud_live.py", "live_sessions.py",
                 "analytics_ext.py", "ha_dashboard.py")

    #: The module that declares ``Database._conn``, and so the only one allowed
    #: to touch it. Everything else goes through the hatch.
    OWNER = "storage.py"

    @staticmethod
    def _package():
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "src", "xpengmate")

    def test_every_listed_module_exists(self):
        # A name that no longer resolves must not be skipped silently: a
        # rename or a typo would quietly remove a module from the gate. One
        # missing file is enough to fail it.
        package = self._package()
        missing = [name for name in self.ANALYTICS
                   if not os.path.isfile(os.path.join(package, name))]
        self.assertEqual(missing, [],
                         "listed in ANALYTICS but not present in the package; "
                         "the gate would skip it without saying so")

    def test_no_module_escapes_the_list(self):
        # The other direction: a module added later reaches into ``_conn``
        # unchecked unless somebody remembered to list it. The gate is only
        # as wide as this assertion says it is.
        package = self._package()
        modules = sorted(name for name in os.listdir(package)
                         if name.endswith(".py"))
        unlisted = [name for name in modules
                    if name not in self.ANALYTICS and name != self.OWNER]
        self.assertEqual(unlisted, [],
                         "not listed in ANALYTICS and not the owner; add it, "
                         "or it goes unchecked")

    def test_no_other_module_touches_the_private_connection(self):
        import ast
        package = self._package()
        offenders = []
        for name in self.ANALYTICS:
            path = os.path.join(package, name)
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute)
                        and node.attr == "_conn"):
                    offenders.append(f"{name}:{node.lineno}")
        self.assertEqual(offenders, [],
                         "reach into Database._conn directly; use "
                         "Database.aggregate instead")

    def test_the_hatch_is_read_only_in_practice(self):
        # It hands back a cursor on an autocommit connection, so a stray write
        # would escape the transaction helper. Documented, and worth pinning.
        db = Database(os.path.join(tempfile.mkdtemp(), "hatch.db"))
        try:
            rows = db.aggregate("SELECT COUNT(*) FROM vehicles").fetchall()
            self.assertEqual(rows[0][0], 0)
        finally:
            db.close()

    def test_a_write_through_the_hatch_is_neither_refused_nor_rolled_back(self):
        # ``aggregate`` is read-only by *intent*, not by enforcement. The
        # connection is opened with ``isolation_level=None``, so an INSERT
        # issued through the hatch commits by itself. Pinned deliberately: a
        # test that only ever ran ``SELECT`` would let a reader conclude the
        # hatch refuses writes, and the day an analytics module issued one it
        # would escape ``transaction()`` with no failing test to say so.
        path = os.path.join(tempfile.mkdtemp(), "hatch.db")
        db = Database(path)
        try:
            written = db.aggregate(
                "INSERT INTO cursors (scope, vin, cursor_ts, updated_at, "
                "note) VALUES (?, ?, ?, ?, ?)",
                ("probe", "V", 111, 1, "written through the hatch"))
            self.assertEqual(written.rowcount, 1)
            # Readable through the ordinary row API on the same connection ...
            self.assertEqual(db.get_cursor("probe", "V"), 111)
        finally:
            db.close()
        # ... and still there after a reopen. Surviving the close is the part
        # that matters: autocommit means the write is durable, not staged.
        reopened = Database(path)
        try:
            self.assertEqual(reopened.get_cursor("probe", "V"), 111)
        finally:
            reopened.close()

    def test_a_failed_write_through_the_hatch_leaves_the_earlier_one_committed(self):
        # The concrete cost of the above, and the reason the boundary is worth
        # declaring. ``transaction()`` exists so a multi-statement write is
        # atomic; on the hatch there is no transaction to roll back to, so the
        # first statement stays committed once the second one fails.
        path = os.path.join(tempfile.mkdtemp(), "hatch.db")
        db = Database(path)
        try:
            db.aggregate(
                "INSERT INTO cursors (scope, vin, cursor_ts, updated_at, "
                "note) VALUES (?, ?, ?, ?, ?)",
                ("probe", "V", 111, 1, "first"))
            with self.assertRaises(sqlite3.IntegrityError):
                db.aggregate(
                    "INSERT INTO cursors (scope, vin, cursor_ts, updated_at, "
                    "note) VALUES (?, ?, ?, ?, ?)",
                    ("probe", "V", 222, 1, "collides with the first"))
            # No open transaction was left behind, so there is nothing that
            # could have rolled the first statement back.
            self.assertEqual(db._conn.in_transaction, False)
            self.assertEqual(db.get_cursor("probe", "V"), 111)
        finally:
            db.close()
        reopened = Database(path)
        try:
            self.assertEqual(reopened.get_cursor("probe", "V"), 111)
        finally:
            reopened.close()


class TestRejectedSchemaReleasesTheConnection(unittest.TestCase):
    """A refusal that leaks the handle it opened is a refusal that repeats.

    ``Database.__init__`` opens the sqlite connection *first* and only then
    discovers the file is written by a newer build. The half-built object never
    escapes the constructor, so nothing downstream can close it: the
    constructor itself is the only place that can. A long-running daemon that
    retries against the same out-of-date file would otherwise accumulate one
    open file descriptor per attempt until the process runs out.

    The test asks the *connection* whether it is still open instead of asking
    the object or spying on ``close_quietly``. ``close()`` sets ``_closed = True``
    as its last statement, so a spy would only report that the call happened,
    and a flag check scores the resource-tracking flag with the very line it
    exists to police. Deleting ``self.close_quietly()`` from the failure path
    leaves a live handle behind and a spy still sees the original
    ``SchemaVersionError`` fly past — green suite, leaked descriptor. Only the
    connection's own behaviour distinguishes the two.
    """

    @staticmethod
    def _release(conn):
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def _too_new(self):
        """A real database file this build must refuse to open."""
        path = os.path.join(tempfile.mkdtemp(), "future.db")
        db = Database(path)
        db._conn.execute("UPDATE meta SET value='999' "
                         "WHERE key='schema_version'")
        db.close()
        return path

    def test_rejected_schema_leaves_the_connection_closed(self):
        path = self._too_new()
        opened = []
        real_connect = sqlite3.connect

        def spy(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        with mock.patch.object(sqlite3, "connect", side_effect=spy):
            with self.assertRaises(SchemaVersionError):
                Database(path)

        self.assertEqual(len(opened), 1,
                         "the refusal must happen on the first connection "
                         "opened against the file")
        connection = opened[0]
        # Hold the handle for the duration of the assertion and release it
        # afterwards even if the assertion fails: this test exists precisely
        # because a leaked handle is the failure mode, so it must not become
        # the test suite's own leak.
        self.addCleanup(self._release, connection)
        with self.assertRaises(sqlite3.ProgrammingError) as ctx:
            connection.execute("select 1")
        self.assertIn("closed database", str(ctx.exception))

    def test_the_probe_separates_a_live_connection_from_a_closed_one(self):
        # Control for the assertion above. A live connection answers
        # ``select 1`` with a row and never raises; only a closed one refuses.
        # Without this, the leak test would also pass if some future SQLite
        # made every statement raise — green for a reason that has nothing to
        # do with the close.
        path = self._too_new()
        connection = sqlite3.connect(path)
        self.addCleanup(self._release, connection)
        self.assertEqual(connection.execute("select 1").fetchone()[0], 1)

# --- tyre pressure & maintenance --------------------------------------------
# The 300 lines in ``collectors.py:514-837`` are unreachable from the CLI by
# design (``run_once`` defaults
# ``poll_tire_maintenance=False`` and no command registers a flag), and that
# isolation is deliberate — so the tests below are not about the wiring, they
# are about the *parsing*, which is the part a library caller gets whether or
# not this package ever turns the feature on.

TPMS_VIN = "LVTPMS000001"

#: One vehicle's four corners, in the spelling both SDKs share
#: (``MqttTpmsInfo.java:11-41`` and ``XPVehicleSDK.TireModel``).
#: Deliberately not round numbers: an assertion that cannot fail because the
#: values are interchangeable cannot tell the corners apart either.
_TPMS_ALL_FOUR = {
    "tpms_pressure_fl": 30.1,
    "tpms_pressure_fr": 30.2,
    "tpms_pressure_rl": 30.3,
    "tpms_pressure_rr": 30.4,
}

_CORNERS = ("fl", "fr", "rl", "rr")

#: ``Warn`` codes that are not alarms: ``NORMAL`` is 0, ``INVALID`` is 7 and
#: means "cannot tell" rather than "something is wrong".
_WARN_NORMAL = 0
_WARN_INVALID = 7


def _vehicle():
    return Vehicle(vin=TPMS_VIN, vehicle_type_code="T")


class TestTpmsReadingCoercion(unittest.TestCase):
    """One reading, and the one number that is not a reading.

    ``TPMS_PRESSURE_INVALID`` is 701 because ``TpmsInfo.PRESSURE_INVALID`` is
    701 — an enum ordinal the sensor sends to say "I have nothing right now",
    not a pressure. Keeping it would put 701 into any average and make a car
    look 70 MPa over the limit, and nothing downstream could tell: every
    consumer of a ``TirePressure`` field treats it as data. So the conversion
    is the one line where a wrong answer stays invisible, and it is pinned
    here for every spelling the value can arrive in.
    """

    def test_the_sentinel_is_the_enum_ordinal_not_a_unit(self):
        # The number itself is a constant, not a literal typed at each call
        # site. If a future device used a different ordinal this is the test
        # that has to be re-read rather than the code.
        self.assertEqual(TPMS_PRESSURE_INVALID, 701)

    def test_every_spelling_of_the_sentinel_is_no_reading(self):
        for spelling in (701, 701.0, 701e0, "701", "701.0", "701e0", " 701 "):
            with self.subTest(spelling=spelling):
                self.assertIsNone(_tpms_reading(spelling))

    def test_a_decimal_reading_that_merely_starts_with_701_is_kept(self):
        # 0.701 kPa is not a pressure any sensor reports, but it is *not* the
        # sentinel either, and the comparison is exact for a reason: a
        # "reject anything above N" or "reject anything under 1" shortcut
        # would discard real readings along with the sentinel, and then a
        # flat tyre would look like a missing one.
        self.assertEqual(_tpms_reading(0.701), 0.701)
        self.assertEqual(_tpms_reading("0.701"), 0.701)
        self.assertEqual(_tpms_reading(701.5), 701.5)
        self.assertEqual(_tpms_reading(700), 700.0)
        self.assertEqual(_tpms_reading(700.9), 700.9)

    def test_numbers_are_carried_through_verbatim_including_zero(self):
        # Zero is a reading, not an absence: a deflated-to-nothing corner is
        # exactly the case an operator needs to see, and `complete` tests
        # for None rather than for truth. Pinned because a `if value:` guard
        # added during a refactor would look like tidying.
        for value, expected in ((0, 0.0), ("0", 0.0), (0.0, 0.0),
                                (30.1, 30.1), ("30.1", 30.1),
                                (" 30.1 ", 30.1), ("1e3", 1000.0),
                                ("2.5e2", 250.0), (1e-9, 1e-9)):
            with self.subTest(value=value):
                self.assertEqual(_tpms_reading(value), expected)

    def test_anything_that_is_not_a_number_is_a_missing_reading(self):
        for value in (None, "abc", "", "   ", "32,5", "1,234.5",
                      "nan", "inf", "-inf", "Infinity", float("nan"),
                      float("inf"), float("-inf"), [30.1], {"v": 30.1},
                      b"701", complex(1, 0)):
            with self.subTest(value=repr(value)):
                self.assertIsNone(_tpms_reading(value))

    def test_a_bool_is_never_a_reading(self):
        # bool subclasses int, so float(True) is 1.0 — a plausible-looking
        # 1 psi. The isinstance check is the only thing preventing that, and
        # a JSON `true` under a pressure key is a body a server can send.
        self.assertIsNone(_tpms_reading(True))
        self.assertIsNone(_tpms_reading(False))

    def test_a_negative_reading_is_kept_because_nothing_filters_it(self):
        # Pinned as a hazard, not as an endorsement. No TPMS sensor reports a
        # negative pressure, so a negative value means the server put
        # something else under this key. The conversion does not know the
        # range and does not guess, so the value passes through *and*
        # `complete` still calls the corner present. Anyone who later adds a
        # range check is fixing a real gap, and this is the test that will
        # make them say so.
        self.assertEqual(_tpms_reading(-1.5), -1.5)
        self.assertEqual(_tpms_reading("-3"), -3.0)
        self.assertIs(TirePressure(-1.5, 2.0, 3.0, 4.0).complete, True)


class TestSharedIntCoercion(unittest.TestCase):
    """``_as_int`` is the coercion behind every integer in this block.

    ``exitFlag``, ``entryTime``, ``exitTime``, the four ``Warn`` codes and the
    four ``Process`` flags all go through it, so its two decisions are shared
    by both parsers: a bool is refused even though ``bool`` is an ``int``, and
    everything unreadable becomes ``None`` — a field the server did not answer
    rather than a zero it never sent.
    """

    def test_the_bool_refusal_is_shared_with_the_reading_parser(self):
        # `isinstance(True, int)` is True, so without the guard a JSON `true`
        # under `exitFlag` would read as 1 = EXIT: a car reported as having
        # left the workshop because the server answered the wrong question.
        self.assertIsNone(_as_int(True))
        self.assertIsNone(_as_int(False))
        self.assertIsNone(_as_int(None))

    def test_numbers_and_integer_strings_are_coerced(self):
        for value, expected in ((0, 0), (-1, -1), (1, 1), ("0", 0),
                                ("1", 1), (" 7 ", 7), ("07", 7)):
            with self.subTest(value=repr(value)):
                self.assertEqual(_as_int(value), expected)

    def test_a_fraction_is_truncated_rather_than_refused(self):
        # int() truncation, decided by the stdlib and not here. It is the same
        # rule `_tpms_warn` relies on when it compares against 7.
        self.assertEqual(_as_int(1.9), 1)
        self.assertEqual(_as_int(-0.5), 0)

    def test_anything_unreadable_is_no_answer(self):
        for value in ("x", "", "inf", "nan", float("nan"), b"x", [1], (1,),
                      {"a": 1}, object()):
            with self.subTest(value=repr(value)):
                self.assertIsNone(_as_int(value))

    def test_bytes_that_spell_a_number_are_coerced(self):
        # int(b"7") is 7. It cannot arrive from JSON, so this is the stdlib
        # rather than a decision, but it is a coercion nobody would choose on
        # purpose — named here so it is not mistaken for one.
        self.assertEqual(_as_int(b"7"), 7)

    def test_an_infinite_float_raises_out_of_the_parser(self):
        # The one input this coercion does not survive. `except (TypeError,
        # ValueError)` does not list OverflowError, and int(float("inf"))
        # raises it — so an `inf` under `exitFlag` or `isRepairSign` escapes
        # `ServiceBayStatus.from_payload`, `RepairOrder.from_payload`, `poll`
        # and `run_once` alike, defeating the "one wrong sub-request cannot
        # abort the rest" isolation the collector documents. Pinned as-is
        # because fixing it is a production change and this suite only
        # witnesses it; the test fails the day someone catches
        # OverflowError, which is the day the gap closes.
        with self.assertRaises(OverflowError):
            _as_int(float("inf"))
        with self.assertRaises(OverflowError):
            _as_int(float("-inf"))
        with self.assertRaises(OverflowError):
            ServiceBayStatus.from_payload({"exitFlag": float("inf")})

    def test_the_infinite_flag_aborts_the_whole_pass(self):
        # The consequence above, at the level a caller sees it. Asserted
        # because "recorded in errors and the pass continues" is the
        # documented promise for every other bad value here, and this input
        # is the one that breaks it.
        db = _db()
        self.addCleanup(db.close)
        api = FakeApi({"maintain_status": {"entryTime": 1,
                                           "exitFlag": float("inf")}})
        with self.assertRaises(OverflowError):
            TireMaintenanceCollector(api, db).poll(_vehicle())


class TestTpmsWarnCoercion(unittest.TestCase):
    """``Warn.INVALID`` is "cannot tell", and "cannot tell" must not read as
    an alarm.

    The enum is ``Warn`` in ``TpmsInfo.java``; 7 is ``INVALID``. A sensor that
    cannot reach the car, or a corner the car has no data for, answers 7 — and
    a tyre collector that raised an alarm on that would page an operator
    every time a car parked where the network does not reach, which is the
    fastest way to make an alarm mean nothing. So INVALID is dropped to
    ``None``, which is the same thing the parser says about an absent field.
    """

    def test_invalid_is_reported_as_no_code_at_all(self):
        for spelling in (7, 7.0, "7", "07"):
            with self.subTest(spelling=spelling):
                self.assertIsNone(_tpms_warn(spelling))

    def test_every_other_code_survives_including_normal(self):
        # NORMAL is carried as 0 rather than erased. Erasing it would look
        # tidier and would be the same class of mistake as raising an alarm
        # on INVALID: the caller can no longer distinguish "the corner said
        # it is fine" from "the corner said nothing".
        self.assertEqual(_tpms_warn(_WARN_NORMAL), 0)
        self.assertEqual(_tpms_warn(1), 1)
        self.assertEqual(_tpms_warn("3"), 3)
        self.assertEqual(_tpms_warn(8), 8)
        self.assertEqual(_tpms_warn(-1), -1)

    def test_an_absent_or_unparseable_code_is_no_code(self):
        for value in (None, True, False, "abc", "", "x", b"7", [7],
                      float("nan"), object()):
            with self.subTest(value=repr(value)):
                self.assertIsNone(_tpms_warn(value))

    def test_a_non_integer_string_never_reaches_the_sentinel_comparison(self):
        # int("7.0") raises, so "7.0" comes out None for a different reason
        # than 7 does — it was unreadable, not INVALID. The two answers
        # coincide today, and the day the string form starts being accepted
        # they must not.
        self.assertIsNone(_tpms_warn("7.0"))
        self.assertIsNone(_tpms_warn("7.5"))

    def test_a_fractional_code_is_truncated_before_it_is_compared(self):
        # Truncation, not rounding, and it decides the INVALID question:
        # 7.9 becomes 7 and is therefore dropped as "cannot tell", while 8.4
        # stays an alarm. Pinned because a `round()` or an `isclose()` would
        # move the boundary without anybody deciding to move it.
        self.assertIsNone(_tpms_warn(7.9))
        self.assertEqual(_tpms_warn(8.4), 8)
        self.assertEqual(_tpms_warn(1.9), 1)
        self.assertEqual(_tpms_warn(-0.5), 0)

    def test_the_two_sentinels_of_this_package_are_distinct_numbers(self):
        # 701 says "no reading", 7 says "cannot tell about the reading". They
        # are different enums from different classes, and a test that treated
        # them as interchangeable would hide a swapped constant.
        self.assertNotEqual(TPMS_PRESSURE_INVALID, _WARN_INVALID)
        self.assertEqual(_tpms_reading(_WARN_INVALID), 7.0)
        self.assertEqual(_tpms_warn(TPMS_PRESSURE_INVALID), 701)


class TestTpmsEnvelopeDigging(unittest.TestCase):
    """Five envelopes, one set of keys, and no fabrication.

    The three attested shapes are the object itself (``TIRE_DATA``), nested
    under ``tire`` (``CarStatusModel``'s CodingKeys, iOS cstring offset
    79074652) and nested under ``tpms``
    (``MqttInstantCarStatusInfo.java:80``). The loop also accepts ``data`` and
    ``result``, which the docstring does not mention; a list envelope is
    unwrapped to its first element. Everything unrecognised must parse to
    ``None`` fields — a missing reading, never an invented one — because
    there is no schema here to fall back on.
    """

    def _tire(self, payload):
        return TirePressure.from_payload(payload)

    def test_the_three_attested_shapes_parse_identically(self):
        flat = self._tire(dict(_TPMS_ALL_FOUR))
        self.assertEqual(
            (flat.pressure_fl, flat.pressure_fr, flat.pressure_rl,
             flat.pressure_rr), (30.1, 30.2, 30.3, 30.4))
        self.assertIs(flat.complete, True)
        for key in ("tire", "tpms"):
            with self.subTest(envelope=key):
                nested = self._tire({key: dict(_TPMS_ALL_FOUR)})
                self.assertEqual(
                    (nested.pressure_fl, nested.pressure_fr,
                     nested.pressure_rl, nested.pressure_rr),
                    (30.1, 30.2, 30.3, 30.4))
                self.assertIs(nested.complete, True)
                # ``raw`` is the object the readings came from, unwrapped to
                # that level, so any original response can be reconstructed.
                self.assertEqual(nested.raw, _TPMS_ALL_FOUR)

    def test_the_two_unnamed_shapes_parse_the_same_way(self):
        # The docstring counts three envelopes; the loop accepts five. `data`
        # and `result` are the ordinary wrapper keys a generic client leaves
        # in place, and accepting them is what stops a wrapped response from
        # parsing to nothing. Pinned so the count in the prose and the count
        # in the code cannot drift apart unnoticed.
        for key in ("data", "result"):
            with self.subTest(key=key):
                parsed = self._tire({key: dict(_TPMS_ALL_FOUR)})
                self.assertEqual(parsed.pressure_fl, 30.1)
                self.assertEqual(parsed.pressure_rr, 30.4)
                self.assertIs(parsed.complete, True)

    def test_a_list_envelope_yields_its_first_element(self):
        parsed = self._tire([dict(_TPMS_ALL_FOUR)])
        self.assertEqual(parsed.pressure_fl, 30.1)
        self.assertIs(parsed.complete, True)

    def test_an_unrecognised_payload_parses_to_no_reading_at_all(self):
        for payload in (None, "", "nope", 5, 0, 0.0, [], [1, 2], object(),
                        {"tire": {}}, {"tire": [1]}, {"tire": None},
                        {"other": {"tpms_pressure_fl": 30.1}}):
            with self.subTest(payload=repr(payload)):
                parsed = self._tire(payload)
                self.assertEqual(
                    (parsed.pressure_fl, parsed.pressure_fr,
                     parsed.pressure_rl, parsed.pressure_rr),
                    (None, None, None, None))
                self.assertEqual(
                    (parsed.warn_fl, parsed.warn_fr, parsed.warn_rl,
                     parsed.warn_rr), (None, None, None, None))
                self.assertIs(parsed.complete, False)
                self.assertIs(parsed.warning, False)

    def test_an_empty_payload_leaves_no_raw_body_behind(self):
        # `raw` is what a caller would replay to work out what the server
        # actually said. For a payload the parser rejected outright there is
        # nothing to replay, and an empty dict says that; keeping the
        # original string or list here would imply it was understood.
        for payload in (None, "nope", 5, [], [1, 2], object()):
            with self.subTest(payload=repr(payload)):
                self.assertEqual(self._tire(payload).raw, {})

    def test_a_nested_object_without_pressure_keys_is_not_the_tyre_object(self):
        # The gate is "does the nested object carry a pressure key", not "is
        # there a nested object". A `tire` key holding something unrelated
        # must not hide the real readings sitting beside it — which is the
        # difference between a wrapped response and a misread one.
        parsed = self._tire({"tire": {"foo": 1},
                             "tpms_pressure_fl": 30.1})
        self.assertEqual(parsed.pressure_fl, 30.1)
        self.assertIsNone(parsed.pressure_fr)
        self.assertEqual(sorted(parsed.raw), ["tire", "tpms_pressure_fl"])

    def test_tire_wins_over_tpms_when_a_response_carries_both(self):
        # The order is fixed by the tuple the loop walks, so a response that
        # nests both is read from `tire`. Documented here because the other
        # answer would be just as silent, and a future reorder would change
        # which corner is reported without changing any line of parsing.
        parsed = self._tire({
            "tire": dict(_TPMS_ALL_FOUR, tpms_pressure_fl=11.1),
            "tpms": dict(_TPMS_ALL_FOUR, tpms_pressure_fl=22.2),
        })
        self.assertEqual(parsed.pressure_fl, 11.1)

    def test_warnings_are_read_from_the_level_the_pressures_came_from(self):
        # Pressures and warnings are read from the same object, so a warning
        # sitting *beside* a nested `tire` is not seen. The converse matters
        # more: a payload carrying only warnings has no pressure key to match
        # the gate on, so it is never nested and its warnings *are* read.
        # That is what keeps a pure alarm response from being thrown away.
        beside = self._tire({"tire": dict(_TPMS_ALL_FOUR),
                             "tpms_pressure_fl_warn": 3})
        self.assertIsNone(beside.warn_fl)
        self.assertIs(beside.warning, False)
        only_warns = self._tire({"tpms_pressure_fl_warn": 3})
        self.assertEqual(only_warns.warn_fl, 3)
        self.assertIs(only_warns.warning, True)

    def test_the_digged_object_is_a_copy_not_the_caller_dict(self):
        # `raw=dict(p)` is a shallow copy, so a caller that keeps mutating
        # the decoded body cannot rewrite history underneath the snapshot.
        # The values are shared, not deep-copied — that is a documented
        # shallow copy, and this test names which half of that it pins.
        payload = dict(_TPMS_ALL_FOUR)
        parsed = self._tire(payload)
        payload["tpms_pressure_fl"] = 999.9
        self.assertEqual(parsed.pressure_fl, 30.1)
        self.assertEqual(parsed.raw["tpms_pressure_fl"], 30.1)
        self.assertEqual(_tire_object(payload)["tpms_pressure_fl"], 999.9)


class TestTirePressureCompleteness(unittest.TestCase):
    """``complete`` means four readings, and it is what a caller is meant to
    check before averaging them.

    The docstring's "四缺一就不能拿来算平均值或报偏低" is implemented as
    ``None not in (...)``: one missing corner out of four is enough. The check
    is a *presence* test rather than a truthiness test, so 0.0 counts as
    present and a negative value counts as present — both pinned below, because
    the difference between "is this number there" and "is this number true" is
    invisible until somebody averages the result.
    """

    def test_four_readings_are_complete(self):
        tire = TirePressure.from_payload(dict(_TPMS_ALL_FOUR))
        self.assertIs(tire.complete, True)

    def test_each_missing_corner_alone_makes_it_incomplete(self):
        # Four subtests rather than one loop over a list of payloads: the
        # four corners are four independent keys in the parsed dataclass, and
        # a single "some payload is incomplete" assertion would pass even if
        # three of the keys were never parsed at all.
        for corner in _CORNERS:
            with self.subTest(corner=corner):
                payload = dict(_TPMS_ALL_FOUR)
                del payload["tpms_pressure_" + corner]
                parsed = TirePressure.from_payload(payload)
                self.assertIs(getattr(parsed, "pressure_" + corner), None)
                self.assertIs(parsed.complete, False)

    def test_the_three_spellings_of_a_missing_corner_all_fail_the_check(self):
        # Absent, explicitly null, and the 701 sentinel are three spellings of
        # one fact and all three have to fail. The sentinel is the one that
        # matters: it is what a car actually sends for a corner it cannot
        # read, and a parser that let it through would report a flat tyre as
        # a complete set of four.
        absent = TirePressure.from_payload(
            {k: v for k, v in _TPMS_ALL_FOUR.items()
             if k != "tpms_pressure_rr"})
        explicit_null = TirePressure.from_payload(
            dict(_TPMS_ALL_FOUR, tpms_pressure_rr=None))
        sentinel = TirePressure.from_payload(
            dict(_TPMS_ALL_FOUR, tpms_pressure_rr=TPMS_PRESSURE_INVALID))
        for parsed in (absent, explicit_null, sentinel):
            self.assertIs(parsed.pressure_rr, None)
            self.assertIs(parsed.complete, False)

    def test_zero_is_a_reading_not_an_absence(self):
        tire = TirePressure.from_payload(
            {k: 0 for k in _TPMS_ALL_FOUR})
        self.assertEqual(tire.pressure_fl, 0.0)
        self.assertIs(tire.complete, True)

    def test_the_sentinel_never_survives_as_a_number_in_any_corner(self):
        # Asserted on the field itself and not on `complete`, because a field
        # holding 701.0 is the actual hazard: `complete` would still say True
        # and the bad number would go straight into an average.
        for corner in _CORNERS:
            with self.subTest(corner=corner):
                parsed = TirePressure.from_payload(
                    {"tpms_pressure_" + corner: TPMS_PRESSURE_INVALID})
                self.assertIs(getattr(parsed, "pressure_" + corner), None)
        every = TirePressure.from_payload(
            {k: TPMS_PRESSURE_INVALID for k in _TPMS_ALL_FOUR})
        self.assertEqual([every.pressure_fl, every.pressure_fr,
                          every.pressure_rl, every.pressure_rr],
                         [None, None, None, None])
        self.assertIs(every.complete, False)

    def test_a_partly_sentinel_response_keeps_the_corners_it_can_read(self):
        # Dropping the sentinel must not take the other three with it.
        tire = TirePressure.from_payload(
            dict(_TPMS_ALL_FOUR, tpms_pressure_fl=TPMS_PRESSURE_INVALID))
        self.assertEqual((tire.pressure_fr, tire.pressure_rl, tire.pressure_rr),
                         (30.2, 30.3, 30.4))
        self.assertIs(tire.complete, False)

    def test_an_empty_pressure_object_is_not_complete(self):
        self.assertIs(TirePressure().complete, False)
        self.assertIs(TirePressure(pressure_fl=30.1).complete, False)


class TestTirePressureWarnings(unittest.TestCase):
    """``warning`` is the alarm question, and it is independent of
    ``complete``.

    A flat tyre on a corner the sensor cannot read is both an alarm *and* an
    incomplete reading, and it is the most urgent thing in the response. Any
    implementation that folded the two together — because INVALID became
    ``None`` like a missing reading does — would lose exactly that case.
    """

    def _warned(self, **codes):
        payload = dict(_TPMS_ALL_FOUR)
        for corner, code in codes.items():
            payload["tpms_pressure_%s_warn" % corner] = code
        return TirePressure.from_payload(payload)

    def test_invalid_on_every_corner_is_not_a_warning(self):
        tire = self._warned(**{"%s" % c: _WARN_INVALID for c in _CORNERS})
        self.assertEqual((tire.warn_fl, tire.warn_fr, tire.warn_rl,
                          tire.warn_rr), (None, None, None, None))
        self.assertIs(tire.warning, False)
        # An INVALID verdict is not a missing reading: all four pressures are
        # still there and must still count.
        self.assertIs(tire.complete, True)

    def test_normal_is_carried_on_every_corner_and_raises_nothing(self):
        tire = self._warned(**{"%s" % c: _WARN_NORMAL for c in _CORNERS})
        self.assertEqual((tire.warn_fl, tire.warn_fr, tire.warn_rl,
                          tire.warn_rr), (0, 0, 0, 0))
        self.assertIs(tire.warning, False)

    def test_any_single_alarm_raises_it(self):
        for corner in _CORNERS:
            with self.subTest(corner=corner):
                tire = self._warned(**{corner: 3})
                self.assertEqual(getattr(tire, "warn_" + corner), 3)
                self.assertIs(tire.warning, True)

    def test_an_alarm_survives_on_an_incomplete_reading(self):
        tire = TirePressure.from_payload(
            dict(_TPMS_ALL_FOUR, tpms_pressure_fl=TPMS_PRESSURE_INVALID,
                 tpms_pressure_fl_warn=3))
        self.assertIs(tire.complete, False)
        self.assertEqual(tire.warn_fl, 3)
        self.assertIs(tire.warning, True)

    def test_a_negative_code_is_an_alarm(self):
        # "Non-zero" is the rule the docstring states, and a negative is
        # non-zero. Nothing in the recovered enum pins the range, so the
        # parser does not invent one.
        tire = self._warned(fl=-1)
        self.assertEqual(tire.warn_fl, -1)
        self.assertIs(tire.warning, True)

    def test_a_code_that_truncates_to_zero_reads_as_normal(self):
        # int(-0.5) is 0, so this corner reads as quiet. The one input whose
        # answer is a rounding accident rather than a decision — pinned so
        # that is visible if it ever matters.
        tire = self._warned(fl=-0.5)
        self.assertEqual(tire.warn_fl, 0)
        self.assertIs(tire.warning, False)

    def test_no_codes_at_all_is_not_a_warning(self):
        tire = TirePressure.from_payload(dict(_TPMS_ALL_FOUR))
        self.assertIs(tire.warning, False)
        self.assertIs(TirePressure().warning, False)


class TestServiceBayStatusParsing(unittest.TestCase):
    """``exitFlag`` is an enum with two members, and the empty answer looks
    like "the car is still in the workshop".

    ``VehicleRepairStatus``'s no-arg constructor sets ``exitFlag`` to
    ``NOT_EXIT``, so a body that carries nothing at all is indistinguishable
    at the source from a car that has not left. The parser's refusal to
    invent the 0 is the only thing keeping "no answer" and "still there"
    apart, which is why ``exited`` is ``Optional[bool]`` and not ``bool``.
    """

    def test_the_two_enum_members_translate_to_booleans(self):
        self.assertEqual(EXIT_FLAG_EXIT, 1)
        self.assertEqual(EXIT_FLAG_NOT_EXIT, 0)
        self.assertIs(
            ServiceBayStatus.from_payload({"exitFlag": 1}).exited, True)
        self.assertIs(
            ServiceBayStatus.from_payload({"exitFlag": 0}).exited, False)

    def test_a_flag_outside_the_enum_translates_to_nothing(self):
        # 2, -1 and "x" are not in ExitFlag. A boolean made of them would be a
        # guess about a car somebody is working on.
        for flag in (2, -1, None, "x", True, False, [1]):
            with self.subTest(flag=repr(flag)):
                self.assertIs(
                    ServiceBayStatus.from_payload({"exitFlag": flag}).exited,
                    None)

    def test_a_missing_response_is_not_a_car_in_the_workshop(self):
        for payload in ({}, None, "nope", 5, [1, 2]):
            with self.subTest(payload=repr(payload)):
                status = ServiceBayStatus.from_payload(payload)
                self.assertIsNone(status.exit_flag)
                self.assertIs(status.exited, None)

    def test_string_and_float_flags_are_coerced_but_bools_are_not(self):
        # "1" is the same enum member, and 1.0 truncates to it. True is not:
        # a bool here is a body that answers the wrong question, and int()
        # would happily read it as 1 = EXIT.
        self.assertIs(
            ServiceBayStatus.from_payload({"exitFlag": "1"}).exited, True)
        self.assertIs(
            ServiceBayStatus.from_payload({"exitFlag": "0"}).exited, False)
        self.assertIs(
            ServiceBayStatus.from_payload({"exitFlag": 1.9}).exited, True)
        self.assertIs(
            ServiceBayStatus.from_payload({"exitFlag": True}).exited, None)

    def test_this_parser_does_not_dig_for_an_envelope(self):
        # Unlike ``_tire_object``, this one reads the payload it is handed.
        # MAINTAIN_STATUS is an attested Android endpoint with a flat body,
        # so digging would be a guess about a link nothing has confirmed.
        # Pinned so nobody "fixes" it symmetrically with the tyre parser and
        # silently starts accepting a wrapped body that never arrives.
        wrapped = ServiceBayStatus.from_payload(
            {"data": {"exitFlag": 1, "entryTime": 5}})
        self.assertIsNone(wrapped.exit_flag)
        self.assertIsNone(wrapped.entry_time)
        self.assertIs(wrapped.exited, None)
        self.assertEqual(wrapped.raw,
                         {"data": {"exitFlag": 1, "entryTime": 5}})

    def test_the_timestamps_are_integers_and_the_body_is_kept_verbatim(self):
        body = {"entryTime": "1700000000000", "exitFlag": 1,
                "exitTime": 1700003600000}
        status = ServiceBayStatus.from_payload(body)
        self.assertEqual(status.entry_time, 1700000000000)
        self.assertEqual(status.exit_time, 1700003600000)
        # The string stays a string in ``raw``: the coercion is the parser's
        # reading, not a rewrite of what the server sent.
        self.assertEqual(status.raw["entryTime"], "1700000000000")
        self.assertEqual(status.raw, body)

    def test_a_non_numeric_timestamp_is_missing_rather_than_zero(self):
        status = ServiceBayStatus.from_payload(
            {"entryTime": "later", "exitFlag": 1, "exitTime": ""})
        self.assertIsNone(status.entry_time)
        self.assertIsNone(status.exit_time)
        self.assertIs(status.exited, True)


class TestRepairOrderParsing(unittest.TestCase):
    """``RepairInfo``: half the state lives in a nested ``process`` object, so
    the interesting cases are the ones where it is missing or unusable.

    Gson maps by field name, so the JSON keys are the camelCase names from
    ``RepairInfo.java:7-16`` and its inner ``Process`` (same file, :18-23).
    """

    FULL = {
        "saName": "小鹏服务中心",
        "saTel": "400-1234567",
        "preGetDate": "2026-01-02",
        "repairOrderUrl": "https://example.invalid/order",
        "aroundOrderUrl": "https://example.invalid/around",
        "isAuth": True,
        "isRepairSign": 1,
        "isAppend": 1,
        "process": {"isAssign": 1, "isAppend": 1, "isRepairing": 0,
                    "isFinish": 1},
    }

    def test_every_documented_field_is_mapped(self):
        order = RepairOrder.from_payload(self.FULL)
        self.assertEqual(order.sa_name, "小鹏服务中心")
        self.assertEqual(order.sa_tel, "400-1234567")
        self.assertEqual(order.pre_get_date, "2026-01-02")
        self.assertEqual(order.repair_order_url,
                         "https://example.invalid/order")
        self.assertEqual(order.around_order_url,
                         "https://example.invalid/around")
        self.assertIs(order.is_auth, True)
        self.assertEqual(order.is_repair_sign, 1)
        self.assertEqual(order.is_assign, 1)
        self.assertEqual(order.is_append, 1)
        self.assertEqual(order.is_repairing, 0)
        self.assertEqual(order.is_finish, 1)
        self.assertEqual(order.raw, self.FULL)

    def test_a_missing_process_leaves_its_own_fields_alone(self):
        # What the docstring promises, pinned because the process fields are
        # the ones a caller would otherwise read as "car not in for repair"
        # when the truth is "this response never said".
        without = {k: v for k, v in self.FULL.items() if k != "process"}
        order = RepairOrder.from_payload(without)
        self.assertEqual(order.sa_name, "小鹏服务中心")
        self.assertEqual(order.is_repair_sign, 1)
        self.assertEqual(order.is_append, 1)
        self.assertEqual((order.is_assign, order.is_repairing, order.is_finish),
                         (None, None, None))

    def test_a_process_that_is_not_an_object_is_treated_as_absent(self):
        for value in (None, "nope", [1], 5, {"isAssign": "x"}):
            with self.subTest(value=repr(value)):
                order = RepairOrder.from_payload(
                    dict(self.FULL, process=value))
                self.assertEqual(order.sa_name, "小鹏服务中心")
                self.assertIsNone(order.is_assign)
                self.assertIsNone(order.is_repairing)
                self.assertIsNone(order.is_finish)
                # ``process`` is still in raw: the parser reads the body, it
                # does not rewrite it.
                self.assertIn("process", order.raw)

    def test_is_auth_accepts_only_a_real_boolean(self):
        # Gson's Boolean field takes a JSON boolean and nothing else, so the
        # parser mirrors that instead of coercing: isAuth=1 is not an
        # authorization, and reading it as True would let a numeric flag from
        # a different field stand in for consent.
        for value, expected in ((True, True), (False, False),
                                (1, None), (0, None), ("true", None),
                                ("1", None), (None, None), ([], None)):
            with self.subTest(value=repr(value)):
                self.assertIs(
                    RepairOrder.from_payload(
                        dict(self.FULL, isAuth=value)).is_auth,
                    expected)

    def test_string_fields_reject_a_number_and_an_empty_string(self):
        # `_s_or_none` is a type check, not a cast: a telephone number
        # arriving as 1234567 is a wrong-typed body, and stringifying it would
        # invent a phone number. An empty string is the same story — the field
        # said nothing.
        for value in (123, "", None, 1.5, ["站"], 0, b"x"):
            with self.subTest(value=repr(value)):
                self.assertIsNone(
                    RepairOrder.from_payload(
                        dict(self.FULL, saName=value)).sa_name)
        self.assertEqual(
            RepairOrder.from_payload(dict(self.FULL, saName="小鹏")).sa_name,
            "小鹏")

    def test_a_top_level_is_append_of_zero_is_read_from_the_process(self):
        # `p.get("isAppend") or proc.get("isAppend")`: the `or` makes a
        # top-level 0 indistinguishable from an absent key. A body that says
        # isAppend=0 at the top and isAppend=1 in the process therefore reads
        # as 1 — the process wins, and nothing in the package reports the
        # conflict. Pinned as a hazard: it is a one-word production fix
        # (`is Append = p.get(...) if ... is not None else ...`) and out of
        # scope here, but it has to be a decision rather than an accident.
        conflicting = RepairOrder.from_payload(dict(
            self.FULL, isAppend=0,
            process=dict(self.FULL["process"], isAppend=1)))
        self.assertEqual(conflicting.is_append, 1)
        # ... and the losing value is still readable in ``raw``, so the
        # response can be re-read without another request.
        self.assertEqual(conflicting.raw["isAppend"], 0)
        self.assertEqual(conflicting.raw["process"]["isAppend"], 1)
        # A lone zero with no process to fall back on reads as nothing at all.
        alone = RepairOrder.from_payload(
            dict({k: v for k, v in self.FULL.items() if k != "process"},
                 isAppend=0))
        self.assertIsNone(alone.is_append)

    def test_an_unusable_payload_yields_an_order_that_says_nothing(self):
        for payload in (None, "nope", 5, [self.FULL], {"data": self.FULL},
                        {}):
            with self.subTest(payload=repr(payload)):
                order = RepairOrder.from_payload(payload)
                self.assertIsNone(order.sa_name)
                self.assertIsNone(order.sa_tel)
                self.assertIsNone(order.is_auth)
                self.assertIsNone(order.is_repair_sign)
                self.assertIsNone(order.is_repairing)


class TestTireMaintenanceSnapshotSummary(unittest.TestCase):
    """``summary()`` is the only thing in the package that reads ``complete``.

    Its ``tire=`` column is either the four corner names or a dash, and the
    dash is the whole point: a reader who sees ``FL/FR/RL/RR`` should be able
    to assume four numbers arrived, and one who sees ``-`` should know that
    averaging them would be inventing three of them. The bay column prints the
    raw ``exitFlag`` rather than the boolean — ``bay=0`` is what the server
    sent, and swapping in ``exited`` would change the meaning of a line
    somebody may already have in a log.
    """

    def _snapshot(self, tire=None, **kwargs):
        return TireMaintenanceSnapshot(vin=TPMS_VIN, tire=tire, **kwargs)

    def test_four_readings_print_the_four_corner_names(self):
        snapshot = self._snapshot(
            TirePressure.from_payload(dict(_TPMS_ALL_FOUR)))
        self.assertEqual(
            snapshot.summary(),
            "vin=LVTPMS000001 tire=FL/FR/RL/RR bay=- order=- errors=0")

    def test_a_missing_corner_prints_a_dash(self):
        payload = dict(_TPMS_ALL_FOUR)
        del payload["tpms_pressure_rr"]
        snapshot = self._snapshot(TirePressure.from_payload(payload))
        self.assertIs(snapshot.tire.complete, False)
        self.assertEqual(
            snapshot.summary(),
            "vin=LVTPMS000001 tire=- bay=- order=- errors=0")

    def test_a_sentinel_corner_prints_a_dash_too(self):
        # Same output as an absent key, and for the same reason: after
        # parsing there is no difference, and a summary that could tell them
        # apart would be reporting something the parser already discarded.
        snapshot = self._snapshot(TirePressure.from_payload(
            dict(_TPMS_ALL_FOUR,
                 tpms_pressure_fl=TPMS_PRESSURE_INVALID)))
        self.assertEqual(snapshot.summary(),
                         "vin=LVTPMS000001 tire=- bay=- order=- errors=0")

    def test_the_bay_column_prints_the_flag_the_server_sent(self):
        bay = ServiceBayStatus.from_payload(
            {"entryTime": 1700000000000, "exitFlag": 0, "exitTime": 0})
        self.assertIs(bay.exited, False)
        self.assertIn("bay=0", self._snapshot(bay=bay).summary())
        out = ServiceBayStatus.from_payload({"exitFlag": 1})
        self.assertIn("bay=1", self._snapshot(bay=out).summary())

    def test_an_absent_section_prints_a_dash_and_a_present_one_prints_none(self):
        # `snapshot.bay if snapshot.bay else '-'` — a ServiceBayStatus is
        # always truthy, so a section that *arrived empty* prints `None`,
        # which is exactly the distinction the empty-response hazard needs.
        empty = self._snapshot(
            bay=ServiceBayStatus.from_payload({}),
            order=RepairOrder.from_payload({}))
        self.assertEqual(empty.summary(),
                         "vin=LVTPMS000001 tire=- bay=None order=None errors=0")

    def test_the_order_column_prints_the_service_advisor_name(self):
        order = RepairOrder.from_payload(
            {"saName": "小鹏服务中心", "process": {"isRepairing": 1}})
        self.assertIn("order=小鹏服务中心",
                      self._snapshot(order=order).summary())

    def test_errors_are_counted_and_ok_is_their_absence(self):
        clean = self._snapshot()
        self.assertIn("errors=0", clean.summary())
        self.assertIs(clean.ok, True)
        noisy = TireMaintenanceSnapshot(
            vin=TPMS_VIN, errors=["tire_data: business code 50001", "x"])
        self.assertIn("errors=2", noisy.summary())
        self.assertIs(noisy.ok, False)

    def test_the_tyre_section_comes_from_tire_not_vehicle_status_tire(self):
        # Two endpoints feed this parser. Only the TIRE_DATA one prints, and
        # the MONA_VEHICLE_STATUS one does not — pinned because a change that
        # swapped them would still print four corner names and look right.
        snapshot = TireMaintenanceSnapshot(
            vin=TPMS_VIN,
            tire=TirePressure.from_payload(
                dict(_TPMS_ALL_FOUR, tpms_pressure_fl=TPMS_PRESSURE_INVALID)),
            vehicle_status_tire=TirePressure.from_payload(
                dict(_TPMS_ALL_FOUR)))
        self.assertIs(snapshot.tire.complete, False)
        self.assertIs(snapshot.vehicle_status_tire.complete, True)
        self.assertIn("tire=- ", snapshot.summary())


class TestTireMaintenanceCollectorPoll(unittest.TestCase):
    """The collector's own bookkeeping: five requests, five poll_log rows,
    and the tire readings landed in ``vehicle_states.tire_*``.

    Tire pressures [unverified unit] now persist via
    ``Database.add_tire_reading`` (storage rule 6: nullable columns on the
    snapshot table, not a new table); the bay/order sections still have no
    business table and exist only as the return value. The raw JSON still
    goes to ``poll_log.msg`` (truncated at 500 characters) — which is why
    these tests read the column back rather than trusting the snapshot.
    """

    def setUp(self):
        self.db = _db()
        self.addCleanup(self.db.close)

    FULL_RESPONSES = {
        "tire_data": dict(_TPMS_ALL_FOUR),
        "mona_vehicle_status": {"tire": dict(
            _TPMS_ALL_FOUR, tpms_pressure_fl=TPMS_PRESSURE_INVALID)},
        "maintain_status": {"entryTime": 1700000000000, "exitFlag": 0,
                            "exitTime": 0},
        "repair_mode_info": {"saName": "小鹏服务中心", "isAuth": True,
                             "isAppend": 1,
                             "process": {"isAssign": 1, "isRepairing": 1}},
        "repair_start_auth": True,
    }

    #: The five paths, in the order ``poll`` walks them.
    FIVE = ("tire_data", "mona_vehicle_status", "maintain_status",
            "repair_mode_info", "repair_start_auth")

    def _poll(self, responses=None, **kwargs):
        api = FakeApi(dict(responses if responses is not None
                           else self.FULL_RESPONSES))
        snapshot = TireMaintenanceCollector(api, self.db).poll(
            _vehicle(), **kwargs)
        return snapshot, api

    def _logged(self, name):
        path = getattr(E, name.upper()).path
        rows = [p for p in self.db.recent_polls(50) if p["endpoint"] == path]
        return [dict(r) for r in rows]

    def test_the_pass_makes_the_five_requests_it_declares(self):
        snapshot, api = self._poll()
        self.assertEqual(api.names(), list(self.FIVE))
        # The vin rides on the query for every request except REPAIR_MODE_INFO,
        # which is a POST and takes it in the body.
        self.assertEqual([c[1] for c in api.calls],
                         [{"vin": TPMS_VIN}, {"vin": TPMS_VIN},
                          {"vin": TPMS_VIN}, {}, {"vin": TPMS_VIN}])
        self.assertEqual([c[2] for c in api.calls],
                         [None, None, None, {"vin": TPMS_VIN}, None])

    def test_each_section_lands_in_its_own_field(self):
        snapshot, _ = self._poll()
        self.assertEqual(snapshot.vin, TPMS_VIN)
        self.assertEqual(snapshot.errors, [])
        self.assertIs(snapshot.ok, True)
        self.assertEqual(
            (snapshot.tire.pressure_fl, snapshot.tire.pressure_fr,
             snapshot.tire.pressure_rl, snapshot.tire.pressure_rr),
            (30.1, 30.2, 30.3, 30.4))
        self.assertIs(snapshot.tire.complete, True)
        # The MONA envelope nests under `tire` and one corner is the sentinel,
        # so this snapshot is complete=False while the other is True.
        self.assertIsNone(snapshot.vehicle_status_tire.pressure_fl)
        self.assertIs(snapshot.vehicle_status_tire.complete, False)
        self.assertEqual(snapshot.vehicle_status_tire.pressure_fr, 30.2)
        self.assertEqual(snapshot.bay.entry_time, 1700000000000)
        self.assertEqual(snapshot.bay.exit_flag, 0)
        self.assertIs(snapshot.bay.exited, False)
        self.assertEqual(snapshot.order.sa_name, "小鹏服务中心")
        self.assertIs(snapshot.order.is_auth, True)
        self.assertEqual(snapshot.order.is_assign, 1)
        self.assertEqual(snapshot.order.is_repairing, 1)
        self.assertIs(snapshot.remote_start_auth, True)
        self.assertIsNone(snapshot.mona_repair_mode)
        self.assertEqual(
            snapshot.summary(),
            "vin=LVTPMS000001 tire=FL/FR/RL/RR bay=0 order=小鹏服务中心 "
            "errors=0")

    def test_poll_persists_tire_pressures_to_vehicle_states(self):
        # Landing (storage rule 6): the four readings land on the newest
        # vehicle_states row under tire_* with tire_updated_at stamped;
        # unit stays [unverified], values are the raw parsed numbers.
        self._poll()
        row = self.db.latest_state(TPMS_VIN)
        self.assertIsNotNone(row)
        self.assertEqual(
            (row["tire_fl"], row["tire_fr"], row["tire_rl"], row["tire_rr"]),
            (30.1, 30.2, 30.3, 30.4))
        self.assertIsNotNone(row["tire_updated_at"])

    def test_poll_falls_back_to_vehicle_status_tire_when_tire_data_empty(self):
        responses = dict(self.FULL_RESPONSES, tire_data={})
        self._poll(responses=responses)
        row = self.db.latest_state(TPMS_VIN)
        self.assertIsNotNone(row)
        # vehicle_status_tire fl is the 701 sentinel -> dropped to NULL;
        # the other three corners still land.
        self.assertIsNone(row["tire_fl"])
        self.assertEqual(
            (row["tire_fr"], row["tire_rl"], row["tire_rr"]),
            (30.2, 30.3, 30.4))

    def test_poll_with_no_readings_writes_no_tire_row(self):
        self._poll(responses={})
        self.assertIsNone(self.db.latest_state(TPMS_VIN))

    def test_every_response_is_written_to_poll_log_verbatim(self):
        _, api = self._poll(mona_repair_mode=True,
                            responses=dict(
                                self.FULL_RESPONSES,
                                mona_repair_mode={"exitFlag": 1}))
        self.assertEqual(api.names(), list(self.FIVE) + ["mona_repair_mode"])
        for name in api.names():
            with self.subTest(endpoint=name):
                logged = self._logged(name)
                self.assertEqual(len(logged), 1)
                self.assertEqual(logged[0]["ok"], 1)
                self.assertEqual(logged[0]["rows"], 1)
                self.assertEqual(logged[0]["vin"], TPMS_VIN)
        # The recorded body is the response as it arrived — nested envelope and
        # all — which is what makes an unreadable parse recoverable.
        self.assertEqual(
            self._logged("mona_vehicle_status")[0]["msg"],
            _compact(self.FULL_RESPONSES["mona_vehicle_status"]))
        # The boolean endpoint is recorded as the JSON `true`.
        self.assertEqual(self._logged("repair_start_auth")[0]["msg"], "true")

    def test_mona_repair_mode_is_only_asked_for_when_a_caller_asks(self):
        # Weakest evidence of the six paths and semantically a duplicate of
        # MAINTAIN_STATUS, so it costs a request nobody has paid for yet.
        snapshot, api = self._poll(mona_repair_mode=True,
                                   responses=dict(self.FULL_RESPONSES,
                                                  mona_repair_mode={
                                                      "exitFlag": 1}))
        self.assertEqual(api.names(), list(self.FIVE) + ["mona_repair_mode"])
        self.assertEqual(snapshot.mona_repair_mode.exit_flag, 1)
        self.assertIs(snapshot.mona_repair_mode.exited, True)

    def test_a_missing_tpms_capability_is_recorded_and_the_pass_continues(self):
        # ``SoftwareConfig.TIRE_PRESSURE`` decides whether the car reports
        # TPMS at all, so a business decline here is expected rather than a
        # fault. It lands in `errors` and the four remaining requests still go
        # out — one wrong guess must not cost the whole pass.
        def boom(query, body):
            raise BusinessCodeError(50001, "no tire capability")

        api = FakeApi({"tire_data": boom})
        snapshot = TireMaintenanceCollector(api, self.db).poll(_vehicle())
        self.assertEqual(snapshot.errors,
                         ["tire_data: business code 50001: no tire capability"])
        self.assertIs(snapshot.ok, False)
        self.assertIsNone(snapshot.tire)
        self.assertEqual(api.names(), list(self.FIVE))
        self.assertIn("tire=- bay=None order=None errors=1", snapshot.summary())
        logged = self._logged("tire_data")
        self.assertEqual([(r["ok"], r["code"]) for r in logged],
                         [(0, "error")])
        self.assertIn("no tire capability", logged[0]["msg"])

    def test_an_authentication_failure_propagates_after_being_logged(self):
        # Every collector re-raises this one: it is the caller's error, not
        # this vehicle's, and swallowing it would turn an expired token into
        # five business errors and a green pass.
        class Dead:
            def request(self, endpoint, query=None, body=None, **kwargs):
                raise NotAuthenticatedError("token expired")

        with self.assertRaises(NotAuthenticatedError) as caught:
            TireMaintenanceCollector(Dead(), self.db).poll(_vehicle())
        self.assertEqual(str(caught.exception), "token expired")
        logged = self._logged("tire_data")
        self.assertEqual([(r["ok"], r["msg"]) for r in logged],
                         [(0, "token expired")])

    def test_a_non_boolean_auth_answer_is_not_an_authorization(self):
        # The endpoint answers `ServerRes<Boolean>`. A string is not an
        # authorization, and storing it as one would be a consent decision
        # made by a JSON decoder.
        snapshot, _ = self._poll(responses={"repair_start_auth": "true"})
        self.assertIsNone(snapshot.remote_start_auth)
        snapshot, _ = self._poll(responses={"repair_start_auth": 1})
        self.assertIsNone(snapshot.remote_start_auth)

    def test_an_empty_body_parses_to_a_missing_reading_and_no_guess(self):
        snapshot, api = self._poll(responses={})
        self.assertEqual(api.names(), list(self.FIVE))
        self.assertEqual(snapshot.errors, [])
        self.assertIsNone(snapshot.tire.pressure_fl)
        self.assertEqual(snapshot.tire.raw, {})
        self.assertIs(snapshot.tire.complete, False)
        self.assertIsNone(snapshot.bay.exit_flag)
        self.assertIs(snapshot.bay.exited, None)
        self.assertIsNone(snapshot.order.sa_name)
        self.assertIsNone(snapshot.remote_start_auth)
        self.assertEqual(
            snapshot.summary(),
            "vin=LVTPMS000001 tire=- bay=None order=None errors=0")

    def test_a_sentinel_in_the_live_response_survives_the_round_trip(self):
        # End to end: the sentinel the server sends, through the envelope
        # digger, into the dataclass, and out as `None` with `complete` False.
        snapshot, _ = self._poll(responses={"tire_data": {
            "tpms_pressure_fl": TPMS_PRESSURE_INVALID,
            "tpms_pressure_fr": 30.2,
            "tpms_pressure_rl": 30.3,
            "tpms_pressure_rr": 30.4,
        }})
        self.assertIsNone(snapshot.tire.pressure_fl)
        self.assertEqual(snapshot.tire.pressure_rr, 30.4)
        self.assertIs(snapshot.tire.complete, False)
        # The raw body still holds the 701, so nothing is lost by dropping it
        # from the typed fields.
        self.assertEqual(snapshot.tire.raw["tpms_pressure_fl"],
                         TPMS_PRESSURE_INVALID)

    def test_a_vehicle_without_a_vin_is_polled_with_an_empty_one(self):
        # Not guarded here the way `run_once` guards it: the collector takes a
        # Vehicle, so the empty vin travels as a query value rather than
        # raising. Pinned so the caller-side guard stays the only one.
        api = FakeApi(dict(self.FULL_RESPONSES))
        snapshot = TireMaintenanceCollector(api, self.db).poll(Vehicle())
        self.assertEqual(snapshot.vin, "")
        self.assertEqual(api.calls[0][1], {"vin": ""})


class TestTyreParsingIsDeclaredUnreachable(unittest.TestCase):
    """Two facts the tyre tests lean on, pinned so neither can drift.

    The isolation is real and deliberate — ``run_once`` defaults
    ``poll_tire_maintenance=False`` and no command registers a flag — so the
    parsing above is dead weight from the CLI's point of view and a contract
    for library callers. Both halves of that statement are asserted here: the
    one consumer of ``complete`` is a print string, and the pass still does
    not ask for any of it unless a library caller says so.
    """

    @staticmethod
    def _package():
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "src", "xpengmate")

    def _attribute_reads(self, attr):
        """Every ``.<attr>`` read in the package, as ``module:line``."""
        import ast
        package = self._package()
        hits = []
        for name in sorted(n for n in os.listdir(package)
                           if n.endswith(".py")):
            path = os.path.join(package, name)
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute)
                        and node.attr == attr
                        and isinstance(node.ctx, ast.Load)
                        # `_LOGGER.warning(...)` is a logging call, not a read
                        # of a model field of the same name.
                        and not (isinstance(node.value, ast.Name)
                                 and node.value.id == "_LOGGER")):
                    hits.append("%s:%d" % (name, node.lineno))
        return hits

    def test_complete_is_read_in_exactly_one_place(self):
        # It guards one thing: the `tire=` column of the snapshot summary.
        # Nothing averages the readings, nothing reports a low tyre, and
        # there is no threshold to report against — `models.UNKNOWN_UNIT` is
        # why. So these tests are not protecting a feature this package
        # ships; they are protecting the parser that a library caller gets.
        hits = self._attribute_reads("complete")
        self.assertEqual(len(hits), 1,
                         "TirePressure.complete now has %d readers (%s); the "
                         "tyre tests describe it as read once, by the summary "
                         "string, so say so deliberately" % (len(hits), hits))
        self.assertEqual(hits[0].split(":")[0], "collectors.py")
        self.assertIn("self.tire.complete",
                      inspect.getsource(TireMaintenanceSnapshot.summary))

    def test_the_two_derived_flags_have_no_reader_at_all(self):
        # `warning` says a tyre is low and `exited` says a car left the shop,
        # and nothing in the package reads either one. The summary prints
        # `bay.exit_flag` — the number the server sent — rather than the
        # boolean derived from it. That is what "declared unreachable" means
        # in practice: this package parses, and hands the dataclass on.
        for attr in ("warning", "exited"):
            with self.subTest(attr=attr):
                self.assertEqual(
                    self._attribute_reads(attr), [],
                    "%s is now read somewhere in the package; the tyre tests "
                    "describe it as unread" % attr)

    def test_the_eight_parsed_fields_are_read_only_by_their_owners(self):
        # Pressures are read in exactly two places, both inside
        # ``TirePressure``: ``complete`` (the usability judgement) and
        # ``pressure_dict`` (the tire_* mapping the persistence/publish
        # path consumes — storage rule 6 landing). Warnings are read only
        # by ``warning``. No arithmetic and no threshold anywhere: the
        # unit is [unverified], so nobody may average or judge these yet.
        owned = set()
        for prop in (TirePressure.complete, TirePressure.warning):
            lines, start = inspect.getsourcelines(prop.fget)
            owned.update(range(start, start + len(lines)))
        lines, start = inspect.getsourcelines(TirePressure.pressure_dict)
        owned.update(range(start, start + len(lines)))
        for attr in ("pressure_fl", "pressure_fr", "pressure_rl",
                     "pressure_rr", "warn_fl", "warn_fr", "warn_rl",
                     "warn_rr"):
            with self.subTest(attr=attr):
                hits = self._attribute_reads(attr)
                expected = 2 if attr.startswith("pressure_") else 1
                self.assertEqual(len(hits), expected,
                                 "TirePressure.%s is read %d times (%s); "
                                 "expected %d, inside complete/warning/"
                                 "pressure_dict only"
                                 % (attr, len(hits), hits, expected))
                for hit in hits:
                    module, _, lineno = hit.rpartition(":")
                    self.assertEqual(module, "collectors.py")
                    self.assertIn(int(lineno), owned,
                                  "%s is read at collectors.py:%s, outside "
                                  "complete/warning/pressure_dict"
                                  % (attr, lineno))

    def test_a_pass_does_not_ask_for_tyres_unless_it_is_told_to(self):
        db = _db()
        self.addCleanup(db.close)
        api = FakeApi({"my_vehicles": {"vehicles": [
            {"vin": TPMS_VIN, "vehicleTypeCode": "T"}]}})
        collector = Collector(api, db)
        with mock.patch.object(
                collector.tire_maintenance, "poll",
                return_value=TireMaintenanceSnapshot(vin=TPMS_VIN)) as poll:
            report = collector.run_once(backfill_trips=False,
                                        poll_charging=False)
            self.assertEqual(report.tire_maintenance, 0)
            self.assertEqual(poll.call_count, 0)
            self.assertEqual(report.errors, [])
            # No tyre path on the wire either — the mock proves the collector
            # was never reached, this proves nothing was requested.
            self.assertNotIn("tire_data", api.names())

            report = collector.run_once(backfill_trips=False,
                                        poll_charging=False,
                                        poll_tire_maintenance=True)
            self.assertEqual(report.tire_maintenance, 1)
            self.assertEqual(poll.call_count, 1)

    def test_a_pass_reports_a_broken_tyre_endpoint_without_failing_the_pass(self):
        db = _db()
        self.addCleanup(db.close)
        api = FakeApi({"my_vehicles": {"vehicles": [
            {"vin": TPMS_VIN, "vehicleTypeCode": "T"}]},
            "repair_start_auth": "nope"})
        report = Collector(api, db).run_once(backfill_trips=False,
                                             poll_charging=False,
                                             poll_tire_maintenance=True)
        self.assertEqual(report.tire_maintenance, 1)
        self.assertIs(report.ok, True)
        # The count is what reaches the pass report; the readings never do.
        self.assertIn("tire_maint=1", report.summary())

    def test_the_cli_has_no_flag_that_could_reach_it(self):
        # `run_once`'s docstring says "do not add a flag on the strength of
        # this paragraph", because the flag would make five extra requests per
        # vehicle per pass the default for everyone. This is the test that
        # makes that instruction enforceable rather than decorative.
        import ast
        path = os.path.join(self._package(), "cli.py")
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read(), filename=path)
        keywords = [node.lineno for node in ast.walk(tree)
                    if isinstance(node, ast.keyword)
                    and "poll_tire_maintenance" in (node.arg or "")]
        literals = [node.lineno for node in ast.walk(tree)
                    if isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and "poll_tire_maintenance" in node.value]
        self.assertEqual(keywords, [],
                         "cli.py now passes poll_tire_maintenance to a "
                        "collector call at line(s) %s" % keywords)
        self.assertEqual(literals, [],
                         "cli.py now mentions poll_tire_maintenance at "
                         "line(s) %s; a flag here costs every user five "
                         "requests per vehicle per pass" % literals)


if __name__ == "__main__":
    unittest.main()