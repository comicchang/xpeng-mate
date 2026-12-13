"""Tests for the migration that stopped storage from laundering a guess.

``models._ms`` reads a wire timestamp below 10^11 as seconds and multiplies it
by 1000, reporting that reading in a ``*_unit`` field rather than applying it
silently. Keeping the number while dropping the unit would turn
``{'timer': 1700000000}`` into a row whose ``server_ts_ms`` column — a
column documented as "the server's own value in milliseconds" — holds a value
this package invented. Nothing downstream could tell it apart from a real
millisecond epoch, so the guess would be rendered as a date that looks certain.

Five properties are pinned here, each because its absence would be a real defect:

* a new database has the unit columns, and what lands in them is what the model
  said — including ``NULL`` where the model said nothing;
* a database created by v1 is widened on open, keeps its old rows' units
  ``NULL`` (never back-filled with ``'ms'``), and has its version marker moved
  forward so a later build can refuse it;
* running that migration twice changes nothing the second time;
* every consumer that renders a stored ``*_ms`` as a date says how it was read,
  and a row whose unit *is* ``'ms'`` renders byte for byte unchanged;
* the refusal to open a newer database happens before the migration touches
  anything.

The v1 database here is built from :data:`storage.SCHEMA` with the post-v1
columns deleted, rather than copied wholesale: a table that exists in both
versions then cannot drift between two hand-written copies of itself, and what
the fixture really needs to model is the *shape*, not the prose.
"""

import os
import sqlite3
import tempfile
import unittest

from xpengmate.errors import SchemaVersionError
from xpengmate.export import export_trips, export_vehicle_summary
from xpengmate.models import DriveSection, Trip, Vehicle, VehicleState
from xpengmate.stats import (
    UNKNOWN_UNIT,
    consumption_per_km,
    efficiency_trend,
    trip_summary,
    vehicle_age,
)
from xpengmate.storage import (
    SCHEMA,
    SCHEMA_VERSION,
    _MIGRATED_COLUMNS,
    Database,
    unit_label,
)

VIN = "LVTESTMIGRATE01"
BASE_MS = 1_700_000_000_000
#: Below the millisecond floor, so ``models._ms`` reads it as seconds and
#: scales it — and lands on exactly ``BASE_MS`` once scaled, which is the whole
#: problem: the guessed value and a real epoch are indistinguishable.
SECONDS_ON_THE_WIRE = 1_700_000_000


# --- fixtures --------------------------------------------------------------

def _v1_schema() -> str:
    """:data:`storage.SCHEMA` with every post-v1 column deleted.

    One line per column, matched on the first token, so the DDL text is the
    single source of truth for both shapes.
    """
    dropped = {column for _table, column in _MIGRATED_COLUMNS}
    kept = []
    for line in SCHEMA.splitlines():
        if line.strip().split(" ")[0] in dropped:
            continue
        kept.append(line)
    return "\n".join(kept)


def _path(name="migration.db"):
    return os.path.join(tempfile.mkdtemp(), name)


def _columns(conn, table):
    return [row["name"] for row in conn.execute(
        "PRAGMA table_info(%s)" % table)]


def _stamp(conn):
    row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()
    return None if row is None else row[0]


_TRIP = {
    "vin": VIN, "trip_id": 1, "start_ts_ms": BASE_MS,
    "end_ts_ms": BASE_MS + 1_800_000, "duration_ms": 1_800_000,
    "distance": 12.5, "assisted_distance": 1.5, "avg_speed": 30.0,
    "max_speed": 60.0, "energy_per_distance": 15.0,
    "start_location": "a", "end_location": "b", "detail_fetched": 0,
    "first_seen_at": BASE_MS / 1000.0, "last_seen_at": BASE_MS / 1000.0,
    "raw_json": "{}",
}

_STATE = {
    "vin": VIN, "observed_at": BASE_MS / 1000.0,
    "server_ts_ms": BASE_MS, "total_mileage": 1234.5, "available_distance": 300.0,
    "range_type": 1, "battery_soc": 62.0, "charging": 0,
    "driver_door_lock_st": 1, "hvac_on": 0, "raw_json": "{}",
}


def _insert(conn, table, values):
    """Insert ``values`` into ``table``; key order is the column order."""
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute("INSERT INTO %s (%s) VALUES (%s)" % (table, columns, marks),
                 list(values.values()))


def _v1_database(path):
    """A database exactly as schema v1 left it: old shape, marker ``1``, rows."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_v1_schema())
    conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    _insert(conn, "trips", _TRIP)
    _insert(conn, "vehicle_states", _STATE)
    conn.commit()
    conn.close()
    return path


def _new_database(path, *, units):
    """The same two rows written through this build's schema.

    ``units=False`` reproduces a legacy row — same numbers, ``NULL`` unit —
    which is what an upgraded v1 database holds and what the rendering
    comparison needs as its control.
    """
    db = Database(path)
    trip = dict(_TRIP)
    state = dict(_STATE)
    if units:
        trip["start_ts_unit"] = "ms"
        trip["end_ts_unit"] = "ms"
        state["server_ts_unit"] = "ms"
    _insert(db._conn, "trips", trip)
    _insert(db._conn, "vehicle_states", state)
    return db


class TestFreshDatabase(unittest.TestCase):
    """A database created by this build already has the columns."""

    def test_every_migrated_column_exists(self):
        db = Database(_path())
        self.addCleanup(db.close)
        for table, column in _MIGRATED_COLUMNS:
            self.assertIn(column, _columns(db._conn, table),
                          "%s.%s missing" % (table, column))

    def test_the_unit_is_stored_as_the_model_reported_it(self):
        """The number and the reading that produced it land in one row.

        ``_ms`` is the only place the heuristic lives, so if storage stores
        anything other than its verdict the guess is lost at exactly the
        boundary where it would otherwise be lost.
        """
        db = Database(_path())
        self.addCleanup(db.close)

        guessed = VehicleState.from_payload({"timer": SECONDS_ON_THE_WIRE})
        self.assertEqual(guessed.timer_ms, BASE_MS)
        self.assertEqual(guessed.timer_unit.value, "s")
        db.add_state(VIN, guessed, observed_at=1000.0)

        native = VehicleState.from_payload({"timer": BASE_MS})
        self.assertEqual(native.timer_unit.value, "ms")
        db.add_state(VIN, native, observed_at=2000.0)

        units = {row["observed_at"]: row["server_ts_unit"]
                 for row in db.states(VIN, limit=10)}
        self.assertEqual(units[1000.0], "s")
        self.assertEqual(units[2000.0], "ms")

        trip = Trip.from_payload({"tripId": 7, "startTs": SECONDS_ON_THE_WIRE,
                                  "endTs": BASE_MS})
        db.upsert_trip(VIN, trip)
        row = db.trips(VIN, limit=1)[0]
        self.assertEqual(row["start_ts_ms"], BASE_MS)
        self.assertEqual(row["start_ts_unit"], "s")
        self.assertEqual(row["end_ts_unit"], "ms")

        db.replace_drive_sections(VIN, "2026-01-01",
                                  [DriveSection.from_payload(
                                      {"startTime": SECONDS_ON_THE_WIRE,
                                       "driveMileage": 1})])
        section = db._conn.execute(
            "SELECT start_ms, start_unit, end_ms, end_unit FROM drive_sections"
        ).fetchone()
        self.assertEqual(section["start_ms"], BASE_MS)
        self.assertEqual(section["start_unit"], "s")
        self.assertIsNone(section["end_unit"])

    def test_a_payload_without_a_timestamp_stores_null(self):
        """NULL is the honest answer, and ``'ms'`` is the lie this avoids.

        A payload with no ``timer`` has no number to have a unit, so both
        columns are empty — and a row that asserted ``'ms'`` here would claim
        the server sent a millisecond epoch it never sent.
        """
        db = Database(_path())
        self.addCleanup(db.close)
        db.add_state(VIN, VehicleState.from_payload(
            {"odometer": {"total_mileage": 1.0}}), observed_at=1000.0)
        db.upsert_trip(VIN, Trip.from_payload({"tripId": 1}))

        state = db.latest_state(VIN)
        self.assertIsNone(state["server_ts_ms"])
        self.assertIsNone(state["server_ts_unit"])
        trip = db.trips(VIN, limit=1)[0]
        self.assertIsNone(trip["start_ts_ms"])
        self.assertIsNone(trip["start_ts_unit"])
        self.assertIsNone(trip["end_ts_unit"])

    def test_a_refetch_replaces_the_unit_with_its_own_timestamp(self):
        """The unit follows the value it describes, not independently of it.

        ``COALESCE`` on both columns independently would pair a fresh
        millisecond timestamp with a stale ``'s'`` — asserting a scale for a
        number that was never measured at it.
        """
        db = Database(_path())
        self.addCleanup(db.close)
        db.upsert_trip(VIN, Trip.from_payload(
            {"tripId": 1, "startTs": SECONDS_ON_THE_WIRE}))
        db.upsert_trip(VIN, Trip.from_payload({"tripId": 1,
                                               "startTs": BASE_MS}))
        row = db.trips(VIN, limit=1)[0]
        self.assertEqual(row["start_ts_ms"], BASE_MS)
        self.assertEqual(row["start_ts_unit"], "ms")

        # A payload with no timestamp at all leaves both alone.
        db.upsert_trip(VIN, Trip.from_payload({"tripId": 1, "driveMileage": 9.0}))
        row = db.trips(VIN, limit=1)[0]
        self.assertEqual(row["start_ts_ms"], BASE_MS)
        self.assertEqual(row["start_ts_unit"], "ms")

    def test_a_fresh_database_is_stamped_with_this_build(self):
        path = _path()
        db = Database(path)
        self.assertEqual(_stamp(db._conn), str(SCHEMA_VERSION))
        db.close()
        # Re-opening must not need the stamp changed: it is already current.
        again = Database(path)
        self.assertEqual(_stamp(again._conn), str(SCHEMA_VERSION))
        again.close()


class TestV1Upgrade(unittest.TestCase):
    """``CREATE TABLE IF NOT EXISTS`` does nothing for a table that exists."""

    def test_old_database_gains_the_columns_and_the_new_marker(self):
        path = _v1_database(_path("v1.db"))

        before = sqlite3.connect(path)
        before.row_factory = sqlite3.Row
        self.assertNotIn("start_ts_unit", _columns(before, "trips"))
        self.assertNotIn("server_ts_unit", _columns(before, "vehicle_states"))
        self.assertEqual(_stamp(before), "1")
        before.close()

        db = Database(path)
        self.addCleanup(db.close)

        self.assertEqual(_stamp(db._conn), str(SCHEMA_VERSION))
        for table, column in _MIGRATED_COLUMNS:
            self.assertIn(column, _columns(db._conn, table),
                          "%s.%s missing after upgrade" % (table, column))

        # Existing rows survive untouched and say nothing about their unit.
        trip = db.trips(VIN, limit=1)[0]
        self.assertEqual(trip["start_ts_ms"], BASE_MS)
        self.assertIsNone(trip["start_ts_unit"])
        self.assertIsNone(trip["end_ts_unit"])
        state = db.latest_state(VIN)
        self.assertEqual(state["server_ts_ms"], BASE_MS)
        self.assertIsNone(state["server_ts_unit"])

    def test_the_unit_is_never_back_filled_with_ms(self):
        """The specific lie this migration must not commit.

        Defaulting the new column to ``'ms'`` would make every pre-existing
        row assert that the server sent a millisecond epoch. Two thirds of
        those rows are scaled guesses; the third might be anything. NULL is
        what is actually known.
        """
        path = _v1_database(_path("v1.db"))
        db = Database(path)
        self.addCleanup(db.close)
        units = {row["start_ts_unit"] for row in db._conn.execute(
            "SELECT DISTINCT start_ts_unit FROM trips")}
        self.assertEqual(units, {None})
        filled = db._conn.execute(
            "SELECT COUNT(*) FROM vehicle_states "
            "WHERE server_ts_unit IS NOT NULL").fetchone()[0]
        self.assertEqual(filled, 0)

    def test_the_migration_is_idempotent(self):
        path = _v1_database(_path("v1.db"))

        def snapshot():
            db = Database(path)
            try:
                return {
                    "version": _stamp(db._conn),
                    "columns": {table: _columns(db._conn, table)
                                for table in ("vehicle_states", "trips",
                                              "charging_samples",
                                              "drive_sections")},
                    "trips": [tuple(r) for r in db._conn.execute(
                        "SELECT trip_id, start_ts_ms, start_ts_unit, end_ts_ms,"
                        " end_ts_unit FROM trips")],
                    "states": [tuple(r) for r in db._conn.execute(
                        "SELECT vin, observed_at, server_ts_ms,"
                        " server_ts_unit FROM vehicle_states")],
                }
            finally:
                db.close()

        first = snapshot()
        second = snapshot()
        third = snapshot()          # a third time, against the *migrated* file
        self.assertEqual(first, second)
        self.assertEqual(second, third)

    def test_an_upgraded_database_is_not_locked_out(self):
        """The marker moving forward is what lets a later build refuse this one.

        Written with ``INSERT OR IGNORE``, the stamp would stay ``1`` forever, so the
        guard could never fire for a file this build had already widened.
        """
        path = _v1_database(_path("v1.db"))
        Database(path).close()
        db = Database(path)          # must not raise
        self.assertEqual(_stamp(db._conn), str(SCHEMA_VERSION))
        db.close()


class TestVersionGuard(unittest.TestCase):
    """Refusing a newer database still happens, and happens first."""

    def test_a_newer_database_is_refused(self):
        path = _path("future.db")
        db = Database(path)
        db._conn.execute("UPDATE meta SET value='999' "
                         "WHERE key='schema_version'")
        db.close()
        with self.assertRaises(SchemaVersionError) as ctx:
            Database(path)
        message = str(ctx.exception)
        self.assertIn("999", message)
        self.assertIn(str(SCHEMA_VERSION), message)

    def test_a_newer_database_is_not_migrated_on_the_way_out(self):
        """The refusal has to come before the ``ALTER``.

        Migrating first would widen a database written by a build whose
        ``ALTER`` semantics this one has no way to know, and the caller — who
        was told to upgrade — would be the one who paid for it.
        """
        # A v1-shaped file, so "not migrated" is observable at all: a database
        # this build created already carries the columns.
        path = _v1_database(_path("future.db"))
        conn = sqlite3.connect(path)
        conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        conn.commit()
        conn.close()

        with self.assertRaises(SchemaVersionError):
            Database(path)

        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        self.assertNotIn("server_ts_unit", _columns(conn, "vehicle_states"))
        self.assertEqual(_stamp(conn), "999")
        conn.close()

    def test_an_unreadable_marker_is_left_alone(self):
        """Overwriting it would destroy the only evidence of what wrote it."""
        path = _path("odd.db")
        db = Database(path)
        db._conn.execute("UPDATE meta SET value='banana' "
                         "WHERE key='schema_version'")
        db.close()
        Database(path).close()
        conn = sqlite3.connect(path)
        self.assertEqual(_stamp(conn), "banana")
        conn.close()


class TestDownstreamHonesty(unittest.TestCase):
    """Every rendered ``*_ms`` says how it was read — and ``'ms'`` changes
    nothing that was already correct."""

    def _seeded(self, timer):
        """One vehicle, one snapshot and one trip at the given wire value."""
        db = Database(_path())
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle(vin=VIN, total_mileage=1234.5))
        db.add_state(VIN, VehicleState.from_payload(
            {"timer": timer, "odometer": {"total_mileage": 1234.5}}),
            observed_at=BASE_MS / 1000.0)
        db.upsert_trip(VIN, Trip.from_payload({
            "tripId": 1, "startTs": BASE_MS, "endTs": BASE_MS + 1_800_000,
            "tripDuration": 1_800_000, "driveMileage": 12.5,
            "avgEnergyPowerByDistance": 15.0}))
        return db

    def test_a_guessed_scale_is_reported_rather_than_rendered_as_fact(self):
        db = self._seeded(SECONDS_ON_THE_WIRE)
        summary = export_vehicle_summary(db, VIN)

        # The number is still rendered — it is the honest reading of what was
        # stored — but the companion column says the scale was inferred.
        self.assertEqual(summary["latest_state_server_time"],
                         "2023-11-14T22:13:20Z")
        self.assertEqual(summary["latest_state_server_ts_unit"], "s")

        trips = export_trips(db, VIN)
        self.assertEqual(trips[0]["start_time"], "2023-11-14T22:13:20Z")
        self.assertEqual(trips[0]["start_ts_unit"], "ms")   # server-sent
        self.assertEqual(trips[0]["end_ts_unit"], "ms")

    def test_a_guessed_trip_start_is_reported(self):
        db = Database(_path())
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle(vin=VIN))
        db.upsert_trip(VIN, Trip.from_payload(
            {"tripId": 1, "startTs": SECONDS_ON_THE_WIRE}))
        db.upsert_trip(VIN, Trip.from_payload(
            {"tripId": 2, "startTs": BASE_MS}))

        rows = {row["trip_id"]: row for row in export_trips(db, VIN)}
        self.assertEqual(rows[1]["start_ts_unit"], "s")
        self.assertEqual(rows[2]["start_ts_unit"], "ms")

        summaries = {row.trip_id: row for row in trip_summary(db, VIN)}
        self.assertEqual(summaries[1].start_ts_unit, "s")
        self.assertEqual(summaries[2].start_ts_unit, "ms")

    def test_a_legacy_row_says_unconfirmed_rather_than_ms(self):
        """The upgraded-database case: the unit was never recorded."""
        db = Database(_path())
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle(vin=VIN))
        _insert(db._conn, "trips", _TRIP)          # no unit columns set
        _insert(db._conn, "vehicle_states", _STATE)

        summary = export_vehicle_summary(db, VIN)
        self.assertEqual(summary["latest_state_server_ts_unit"], UNKNOWN_UNIT)
        self.assertEqual(export_trips(db, VIN)[0]["start_ts_unit"],
                         UNKNOWN_UNIT)
        self.assertEqual(trip_summary(db, VIN)[0].start_ts_unit, UNKNOWN_UNIT)

        # And the buckets, which are ``start_ts_ms`` rendered as a date.
        points = efficiency_trend(db, VIN)
        self.assertEqual([p.start_unit for p in points], [UNKNOWN_UNIT])
        # The anchor: ``vehicles.first_seen_at`` is this collector's own clock,
        # so it is exactly milliseconds, unlike the trip row above it.
        self.assertEqual(vehicle_age(db, VIN).ownership_start_unit, "ms")

    def test_unit_label_names_every_case(self):
        self.assertEqual(unit_label("ms"), "ms")
        self.assertEqual(unit_label("s"), "s")
        self.assertEqual(unit_label(None), UNKNOWN_UNIT)
        self.assertEqual(unit_label(""), UNKNOWN_UNIT)
        # A token this build has never seen is shown, not hidden.
        self.assertEqual(unit_label("fortnights"), "fortnights")

    def test_a_confirmed_timestamp_renders_byte_for_byte_as_before(self):
        """The control: adding provenance must not move a known value.

        Both rows hold the identical numbers. One was written by this build, so
        its unit is ``'ms'``; the other reproduces a pre-migration row, whose
        unit is NULL. Every field that existed before the migration must come
        out of the two exports character for character.
        """
        upgraded = Database(_path("upgraded.db"))
        self.addCleanup(upgraded.close)
        _insert(upgraded._conn, "trips", _TRIP)
        _insert(upgraded._conn, "vehicle_states", _STATE)

        current = _new_database(_path("current.db"), units=True)
        self.addCleanup(current.close)

        legacy_row = export_trips(upgraded, VIN)[0]
        confirmed_row = export_trips(current, VIN)[0]
        self.assertEqual(legacy_row["start_ts_unit"], UNKNOWN_UNIT)
        self.assertEqual(confirmed_row["start_ts_unit"], "ms")
        for column in ("start_time", "end_time", "duration_ms", "distance",
                       "assisted_distance", "assisted_share", "avg_speed",
                       "max_speed", "energy_per_distance", "first_seen_at",
                       "last_seen_at", "time_unit"):
            self.assertEqual(confirmed_row[column], legacy_row[column],
                             "%s changed for a confirmed row" % column)

        legacy_state = export_vehicle_summary(upgraded, VIN)
        confirmed_state = export_vehicle_summary(current, VIN)
        self.assertEqual(legacy_state["latest_state_server_ts_unit"],
                         UNKNOWN_UNIT)
        self.assertEqual(confirmed_state["latest_state_server_ts_unit"], "ms")
        compared = 0
        for column in legacy_state:
            # The new companion columns are the one intended difference. The
            # vehicle-age block is excluded deliberately rather than because
            # it is awkward: it reports *provenance*, and the two databases
            # really do have different provenance — the legacy row's unit was
            # never recorded, which is exactly what the extra note says. Its
            # ``age_days`` also moves with the wall clock between two calls.
            if column.endswith("_unit") or column.startswith("vehicle_age_"):
                continue
            self.assertEqual(confirmed_state[column], legacy_state[column],
                             "%s changed for a confirmed row" % column)
            compared += 1
        self.assertGreater(compared, 5)   # the loop cannot pass vacuously
        self.assertEqual(confirmed_state["vehicle_age_ownership_start_time"],
                         legacy_state["vehicle_age_ownership_start_time"])

        # Pinned outright, so the check above cannot be satisfied by both
        # sides being wrong in the same way.
        self.assertEqual(confirmed_row["start_time"], "2023-11-14T22:13:20Z")
        self.assertEqual(confirmed_row["end_time"], "2023-11-14T22:43:20Z")
        self.assertEqual(
            confirmed_state["latest_state_server_time"], "2023-11-14T22:13:20Z")

    def test_stats_report_the_unit_of_every_timestamp_they_render(self):
        db = self._seeded(SECONDS_ON_THE_WIRE)
        points = efficiency_trend(db, VIN)
        self.assertEqual([p.start_unit for p in points], ["ms"])
        self.assertEqual(vehicle_age(db, VIN).ownership_start_unit, "ms")

    def test_a_scaled_snapshot_does_not_bracket_the_odometer(self):
        """A guessed clock must not pick which reading is "before" a trip.

        This snapshot's wire ``timer`` is seconds, so its ``server_ts_ms`` is
        1973-era nonsense that happens to land exactly on the trip's start. As
        the newest reading at or before that start it would become
        ``odo_before``, and the 9999 km it reports would either cancel the
        trip's real distance to zero or, with any other reading after it,
        manufacture one. It has no usable clock at all, so it falls back to
        the collector's own ``observed_at`` — which is set far in the future,
        where a reading taken after the trip belongs.
        """
        db = Database(_path())
        self.addCleanup(db.close)
        db.add_state(VIN, VehicleState.from_payload(
            {"odometer": {"total_mileage": 100.0}}),
            observed_at=(BASE_MS - 3_600_000) / 1000.0)
        db.add_state(VIN, VehicleState.from_payload(
            {"timer": SECONDS_ON_THE_WIRE,
             "odometer": {"total_mileage": 9999.0}}),
            observed_at=(BASE_MS + 100_000_000) / 1000.0)
        db.add_state(VIN, VehicleState.from_payload(
            {"odometer": {"total_mileage": 160.0}}),
            observed_at=(BASE_MS + 7_200_000) / 1000.0)
        db.upsert_trip(VIN, Trip.from_payload(
            {"tripId": 1, "startTs": BASE_MS, "endTs": BASE_MS + 3_600_000}))

        consumption = consumption_per_km(db, VIN)
        self.assertAlmostEqual(consumption.derived_distance, 60.0)
        self.assertEqual(consumption.trip_count, 1)

    def test_a_scaled_snapshot_does_not_date_the_ownership_anchor(self):
        """The same clock, walked by :func:`vehicle_age`.

        Without the fallback the scaled snapshot's ``server_ts_ms`` is the
        earliest number in the table and becomes the anchor; with it, the
        reading this collector actually took an hour earlier does. The two
        differ by exactly the gap the scale invented.
        """
        db = Database(_path())
        self.addCleanup(db.close)
        db.add_state(VIN, VehicleState.from_payload(
            {"odometer": {"total_mileage": 100.0}}),
            observed_at=(BASE_MS - 3_600_000) / 1000.0)
        db.add_state(VIN, VehicleState.from_payload(
            {"timer": SECONDS_ON_THE_WIRE,
             "odometer": {"total_mileage": 9999.0}}),
            observed_at=(BASE_MS + 100_000_000) / 1000.0)

        age = vehicle_age(db, VIN)
        self.assertEqual(age.ownership_source, "earliest_state")
        self.assertEqual(age.ownership_start_ms, BASE_MS - 3_600_000)
        # Dated by the collector's own clock, so exact in milliseconds.
        self.assertEqual(age.ownership_start_unit, "ms")


class TestReadOnlyOpenStillMigrates(unittest.TestCase):
    """``create=False`` must not strand a database one schema behind.

    Upgrading the package and then running the first thing a user runs --
    ``report`` -- must not raise ``sqlite3.OperationalError: no such column:
    t.start_ts_unit`` out of every read query naming a migrated column. ``cli.main``
    does not catch ``sqlite3.OperationalError``, so the output would be a traceback
    instead of a report. Deferring the migration until some write command happened
    to run would only dress the same failure up.
    """

    def setUp(self):
        self.path = _v1_database(_path())

    def test_reading_a_v1_database_read_only_does_not_raise(self):
        db = Database(self.path, create=False)
        self.addCleanup(db.close)
        self.assertEqual(len(trip_summary(db, VIN)), 1)
        vehicle_age(db, VIN)
        consumption_per_km(db, VIN)
        efficiency_trend(db, VIN)
        export_trips(db, VIN)

    def test_the_migration_runs_and_is_recorded(self):
        conn = sqlite3.connect(self.path)
        self.assertEqual(_stamp(conn), "1")
        conn.close()
        db = Database(self.path, create=False)
        db.close()
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        self.assertEqual(_stamp(conn), str(SCHEMA_VERSION))
        for table, column in _MIGRATED_COLUMNS:
            names = {r["name"] for r in conn.execute(
                f"PRAGMA table_info({table})")}
            self.assertIn(column, names,
                          f"{table}.{column} missing after a read-only open")
        conn.close()

    def test_the_rows_are_untouched(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        before = [dict(r) for r in conn.execute("SELECT * FROM trips")]
        conn.close()
        Database(self.path, create=False).close()
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        after = [dict(r) for r in conn.execute("SELECT * FROM trips")]
        conn.close()
        self.assertEqual(len(before), len(after))
        for old, new in zip(before, after):
            for key, value in old.items():
                self.assertEqual(new[key], value, key)
            # The new columns arrived NULL, never back-filled with a guess.
            self.assertIsNone(new["start_ts_unit"])
            self.assertIsNone(new["end_ts_unit"])

    def test_a_newer_database_is_still_refused_read_only(self):
        conn = sqlite3.connect(self.path)
        conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaVersionError):
            Database(self.path, create=False)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()