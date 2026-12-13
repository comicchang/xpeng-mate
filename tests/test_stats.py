"""Tests for the derived-statistics module.

Several of these assert on internal counters rather than only on headline numbers,
because the failure they guard against is a top-line number that looks plausible
while a diagnostic field says something impossible:

* ``unmeasured_trips`` must never be negative: each source flag is subtracted once
  per trip, and ``derived_flag`` is not set for reported distances.
* ``derived_distance`` must not re-count reported distances.

Each of these gives a plausible-looking top-line number while a diagnostic field
says something impossible, which is exactly the failure mode a statistics layer
must not have.
"""

import os
import tempfile
import unittest
import sqlite3
from unittest import mock

from xpengmate import stats
from xpengmate.errors import NotSupportedYetError
from xpengmate.models import (
    ChargingSnapshot,
    Trip,
    Vehicle,
    VehicleState,
)
from xpengmate.stats import (
    battery_health,
    charging_summary,
    consumption_per_km,
    efficiency_trend,
    trip_summary,
    vehicle_age,
)
from xpengmate.storage import Database
from xpengmate.models import EnergyReport
from xpengmate.stats import ParkingConsumption, parking_consumption

BASE = 1_700_000_000_000
DAY = 86_400_000

#: The five per-mode mileages ``stats.trip_summary`` recovers from
#: ``trips.raw_json``, one distinct value per wire key. Distinct, so that
#: swapping two JSON paths — or feeding one key into two columns — yields a
#: wrong ``mode_mileage`` rather than the same right answer twice; non-zero, so
#: a path that silently resolves to NULL cannot pass for a zero.
MODES = {"accLccMileage": 1.0, "adMileage": 2.0, "ngpMileage": 3.0,
         "hngpMileage": 4.0, "cngpMileage": 5.0}

#: The keys those values must land on in ``TripSummary.mode_mileage``.
MODE_KEYS = ("lcc", "ad", "ngp", "hngp", "cngp")

#: Numeric strings ``float()`` accepts but that no mileage may be. The server
#: sends numbers and numeric strings through the same field, so ``_num``'s
#: string branch is reached by ordinary traffic, and ``float("nan")`` really
#: is a ``nan`` — which poisons any average it enters. Both spellings of each
#: sign, so a check that rejected only one of them cannot pass.
NON_FINITE_STRINGS = ("inf", "-inf", "Infinity", "-Infinity", "nan", "NaN")


def _json1_available():
    """Whether this interpreter's SQLite can evaluate a JSON path at all."""
    try:
        conn = sqlite3.connect(":memory:")
        try:
            return conn.execute(
                "SELECT json_extract('{\"a\":1}', '$.a')").fetchone()[0] == 1
        finally:
            conn.close()
    except sqlite3.Error:
        return False


#: Probed once at import. ``stats._has_json1`` makes the same decision per
#: call; without this the tests needing the SQL branch would have to either
#: assume it or vanish quietly on a build that cannot run them.
JSON1 = _json1_available()


def _set_raw(db, blob):
    """Overwrite the stored ``raw_json`` with a hand-written string.

    ``upsert_trip`` serialises through ``storage._dump``, which can only emit a
    well-formed object, so the truncated and non-object payloads the read path
    has to survive cannot be produced through the public write path at all.
    """
    with db.transaction() as c:
        c.execute("UPDATE trips SET raw_json=? WHERE vin='V'", (blob,))


def _db():
    return Database(os.path.join(tempfile.mkdtemp(), "stats.db"))


def _trip(trip_id, start_ms, distance=None, ad=None, energy=None, **extra):
    """A trip fixture. ``extra`` seeds keys the arguments do not name.

    Every key lands in ``Trip.raw`` unchanged, which is what ``storage``
    serialises into ``trips.raw_json`` — so ``extra`` is how a test puts a
    per-mode mileage, a speed or an unrepresentable timestamp into the row.
    """
    payload = {"tripId": trip_id, "startTs": start_ms,
               "endTs": start_ms + 3_600_000, "tripDuration": 3_600_000}
    if distance is not None:
        payload["driveMileage"] = distance
    if ad is not None:
        payload["adMileage"] = ad
    if energy is not None:
        payload["avgEnergyPowerByDistance"] = energy
    payload.update(extra)
    return Trip.from_payload(payload)


class TestConsumption(unittest.TestCase):

    def test_empty_database_returns_none(self):
        db = _db()
        self.assertIsNone(consumption_per_km(db, "NOPE"))
        db.close()

    def test_reported_distances_only(self):
        db = _db()
        for i, d in enumerate([100.0, 50.0]):
            db.upsert_trip("V", _trip(i + 1, BASE + i * DAY, distance=d,
                                      energy=15.0))
        c = consumption_per_km(db, "V")
        self.assertEqual(c.trip_count, 2)
        self.assertEqual(c.distance, 150.0)
        self.assertEqual(c.reported_distance, 150.0)
        self.assertEqual(c.derived_distance, 0.0)
        self.assertEqual(c.confidence, "reported")
        db.close()

    def test_unmeasured_is_never_negative(self):
        """`1 - reported_flag - derived_flag` must never evaluate to -1."""
        db = _db()
        for i in range(3):
            db.upsert_trip("V", _trip(i + 1, BASE + i * DAY, distance=10.0))
        c = consumption_per_km(db, "V")
        # The `>= 0` is redundant with the exact `== 0` beside it; it is kept
        # because it names the defect (`1 - reported_flag - derived_flag`
        # evaluating to -1) at the point where a reader looks for it.
        self.assertGreaterEqual(c.unmeasured_trips, 0)
        self.assertEqual(c.unmeasured_trips, 0)
        db.close()

    def test_trips_without_distance_count_as_unmeasured(self):
        db = _db()
        db.upsert_trip("V", _trip(1, BASE, distance=10.0))
        db.upsert_trip("V", _trip(2, BASE + DAY))       # no distance at all
        c = consumption_per_km(db, "V")
        self.assertEqual(c.trip_count, 2)
        self.assertEqual(c.unmeasured_trips, 1)
        self.assertEqual(c.distance, 10.0)
        db.close()

    def test_derived_distance_excludes_reported(self):
        """Derived distance must not re-count reported distances.

        Two trips — one with a server-reported 100 km, one with nothing
        reported and only an odometer bracket to go on — must be totalled as
        two separate halves: 100 km reported, plus the 60 km the bracket
        (100.0 -> 160.0) implies for the second trip.

        A bare ``derived_distance >= 0.0`` would pass even if the reported 100 km
        were counted a second time and the derived column came to 160.0, so it is
        no assertion at all. The number that can fail is the exact 60.0.

        ``reported + derived == distance`` is kept because it is the invariant
        the split exists to express — but it cannot fail, and neither can the
        exact ``c.distance`` beside it. ``Consumption.distance`` is *assigned*
        ``reported + derived`` in ``consumption_per_km``, so all three read one
        Python expression; deleting the ``SUM(km)`` column from the SQL leaves
        every test in this file green, because nothing reads it. Both are kept
        as documentation of the invariant and as a check on the two halves
        themselves. The only assertion here that can fail is the exact 60.0.
        """
        db = _db()
        db.upsert_trip("V", _trip(1, BASE, distance=100.0))
        # A second trip with no reported distance, bracketed by odometer reads.
        db.add_state("V", VehicleState.from_payload(
            {"odometer": {"total_mileage": 100.0}}), observed_at=BASE / 1000)
        db.add_state("V", VehicleState.from_payload(
            {"odometer": {"total_mileage": 100.0}}),
            observed_at=BASE / 1000 + 1)
        db.add_state("V", VehicleState.from_payload(
            {"odometer": {"total_mileage": 160.0}}),
            observed_at=BASE / 1000 + 7200)
        db.upsert_trip("V", _trip(2, BASE + 3600_000))
        c = consumption_per_km(db, "V")
        self.assertEqual(c.reported_distance, 100.0)
        self.assertAlmostEqual(c.derived_distance, 60.0)
        self.assertAlmostEqual(c.distance, 160.0)
        self.assertEqual(c.reported_distance + c.derived_distance,
                         c.distance)
        # Both trips were resolved from one source or the other, so nothing
        # fell out of the denominator and the two halves genuinely mix.
        self.assertEqual(c.unmeasured_trips, 0)
        self.assertEqual(c.confidence, "mixed")
        db.close()

    def test_derived_distance_alone_needs_no_reported_trip(self):
        """The odometer half, measured on its own.

        With no reported kilometre at all, 60.0 is the *only* thing the result can
        be. This is the assertion that catches
        ``derived = float(row["derived_distance"] or 0.0)`` being silently replaced
        by ``derived = 0.0``: the reported half would still read 100.0 in the other
        fixture and nothing would notice.

        Two source flags must stay scoped to the trips they describe.
        ``derived_flag`` must not be set for reported trips, or the server's own
        distance lands in the derived column and is counted twice. And
        ``SUM(1 - reported_flag - derived_flag)`` must not count a trip carrying
        both flags as -1. Either error leaves the headline totals plausible while
        the diagnostic counters say something impossible.
        """
        db = _db()
        db.add_state("V", VehicleState.from_payload(
            {"odometer": {"total_mileage": 100.0}}), observed_at=BASE / 1000)
        db.add_state("V", VehicleState.from_payload(
            {"odometer": {"total_mileage": 160.0}}),
            observed_at=BASE / 1000 + 7200)
        # No ``distance=`` at all: this trip exists only in the odometer.
        db.upsert_trip("V", _trip(1, BASE))
        c = consumption_per_km(db, "V")
        self.assertEqual(c.reported_distance, 0.0)
        self.assertAlmostEqual(c.derived_distance, 60.0)
        self.assertAlmostEqual(c.distance, 60.0)
        self.assertEqual(c.trip_count, 1)
        self.assertEqual(c.unmeasured_trips, 0)
        self.assertEqual(c.confidence, "derived")
        db.close()

    def test_units_are_marked_unconfirmed(self):
        db = _db()
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        c = consumption_per_km(db, "V")
        self.assertEqual(c.distance_unit, "unconfirmed")
        self.assertEqual(c.energy_unit, "unconfirmed")
        db.close()

    def test_time_window_filters(self):
        db = _db()
        for i in range(5):
            db.upsert_trip("V", _trip(i + 1, BASE + i * DAY, distance=10.0))
        c = consumption_per_km(db, "V", start=BASE + DAY,
                               end=BASE + 3 * DAY)
        self.assertEqual(c.trip_count, 3)
        db.close()


class TestTripSummary(unittest.TestCase):

    def test_assisted_share(self):
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0, ad=25.0))
        rows = trip_summary(db, "V")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].assisted_share, 0.25)
        self.assertAlmostEqual(rows[0].mode_share["ad"], 0.25)

    def test_speed_unit_marked_unconfirmed(self):
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0))
        self.assertEqual(trip_summary(db, "V")[0].speed_unit, "unconfirmed")

    def test_empty(self):
        db = _db()
        self.assertEqual(trip_summary(db, "V"), [])
        db.close()

    # The five per-mode mileages below have no column in ``trips``; they exist
    # only inside ``raw_json``. Two read paths serve them — five
    # ``json_extract()`` columns when SQLite has JSON1, one ``raw_json`` column
    # parsed in Python when it does not. A fixture whose ``raw_json`` is empty
    # leaves both returning None for the trivial reason that there is nothing to
    # read, which is how these branches stay green under any change to them.

    @unittest.skipUnless(JSON1, "this SQLite build has no JSON1 extension")
    def test_mode_mileages_are_read_out_of_raw_json(self):
        """Each wire key lands on its own summary key, with its own value.

        ``MODES`` gives the five paths five different values, so a mistyped
        path (``$.ngpMileages``) or a column wired to a neighbour's path cannot
        produce a passing dict.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0, **MODES))
        # Precondition on the fixture itself: without a parseable blob every
        # json_extract below returns NULL, and the assertions would pass for
        # the wrong reason.
        stored = db.aggregate(
            "SELECT raw_json FROM trips WHERE vin='V'").fetchone()["raw_json"]
        for key in MODES:
            self.assertIn(key, stored)
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": 2.0, "ngp": 3.0,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.01, "ad": 0.02, "ngp": 0.03,
                          "hngp": 0.04, "cngp": 0.05})

    def test_mode_mileages_without_the_json1_extension(self):
        """The same five values, recovered in Python instead of by SQLite.

        ``_has_json1`` is pinned to its fallback so the Python branch runs on
        builds that do have JSON1; otherwise it would only ever execute on
        SQLite older than 3.38, which this suite never reaches.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0, **MODES))
        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": 2.0, "ngp": 3.0,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.01, "ad": 0.02, "ngp": 0.03,
                          "hngp": 0.04, "cngp": 0.05})

    def test_json1_probe_reports_the_build_rather_than_assuming_it(self):
        """``_has_json1`` decides by probing; it must be able to say no."""
        db = _db()
        self.addCleanup(db.close)
        self.assertEqual(stats._has_json1(db), JSON1)

        class _NoJson1:
            def aggregate(self, sql, params=()):
                raise sqlite3.OperationalError("no such function: json_extract")

        self.assertFalse(stats._has_json1(_NoJson1()))

    @unittest.skipUnless(JSON1, "this SQLite build has no JSON1 extension")
    def test_unparseable_raw_json_reports_no_modes(self):
        """One truncated blob must not take the whole summary down.

        ``json_extract`` raises "malformed JSON" on unparseable input rather
        than returning NULL, so the SQL substitutes ``'{}'``. Removing that
        guard turns a single bad row into an exception out of ``trip_summary``.
        The trip's own columns are untouched: only the JSON-recovered fields
        fall to None.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0, **MODES))
        _set_raw(db, '{"accLccMileage": 1.0')
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.trip_id, 1)
        self.assertEqual(row.distance, 100.0)
        self.assertEqual(row.mode_mileage, dict.fromkeys(MODE_KEYS))
        self.assertEqual(row.mode_share, dict.fromkeys(MODE_KEYS))

    @unittest.skipUnless(JSON1, "this SQLite build has no JSON1 extension")
    def test_non_object_raw_json_is_not_a_mode_source(self):
        """A valid JSON array has no mode fields; the row survives it."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0, **MODES))
        _set_raw(db, "[1, 2, 3]")
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.trip_id, 1)
        self.assertEqual(row.mode_mileage, dict.fromkeys(MODE_KEYS))

    def test_non_object_raw_json_is_empty_in_the_python_fallback(self):
        """``_load_json`` keeps only objects; an array parses to nothing."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0, **MODES))
        _set_raw(db, "[1, 2, 3]")
        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.trip_id, 1)
        self.assertEqual(row.mode_mileage, dict.fromkeys(MODE_KEYS))

    def test_a_non_finite_sibling_does_not_erase_the_readable_modes(self):
        """One Infinity must not cost the other four modes.

        ``storage`` serialises through ``json.dumps``, which emits the
        non-standard ``Infinity``/``NaN`` literals for non-finite floats. A
        row guarded by ``json_valid(t.raw_json)`` therefore fails the check on
        the strength of one field and reports every mode as missing -- even
        though ``json_extract`` reads them without complaint. Observed on the live
        database: ``json_valid`` 0, ``json_extract('$.accLccMileage')`` 1.0, all five
        modes ``None``.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db,
                 '{"accLccMileage": 1.0, "adMileage": 2.0, "ngpMileage": 3.0,'
                 ' "hngpMileage": 4.0, "cngpMileage": 5.0, "bad": Infinity}')

        row = trip_summary(db, "V")[0]
        self.assertEqual(row.trip_id, 1)
        self.assertEqual(row.distance, 10.0)
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": 2.0, "ngp": 3.0,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": 0.2, "ngp": 0.3,
                          "hngp": 0.4, "cngp": 0.5})

    def test_the_same_holds_on_the_python_fallback(self):
        """The no-JSON1 branch reads the blob itself, and must agree.

        Without JSON1 the modes come from ``_load_json`` rather than
        ``json_extract``, so a guard written only into the SQL would leave
        this path still erasing the row.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db,
                 '{"accLccMileage": 1.0, "adMileage": 2.0, "ngpMileage": 3.0,'
                 ' "hngpMileage": 4.0, "cngpMileage": 5.0, "bad": Infinity}')
        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": 2.0, "ngp": 3.0,
                          "hngp": 4.0, "cngp": 5.0})

    def test_a_row_that_is_only_infinity_still_reports_no_modes(self):
        """The other half: an unusable mode is missing, not zero.

        ``bad`` has no mode counterpart, so this pins that the guard still refuses a
        blob that is unreadable as a whole: it must not start reporting numbers.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db, '{"bad": Infinity}')
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.distance, 10.0)
        self.assertEqual(row.mode_mileage, dict.fromkeys(MODE_KEYS))

    def test_numeric_string_mode_values_are_coerced(self):
        """The server mixes numbers with numeric strings in the same field."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0,
                                  accLccMileage="1.5", cngpMileage="0.5"))
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage["lcc"], 1.5)
        self.assertEqual(row.mode_mileage["cngp"], 0.5)
        self.assertEqual(row.mode_share["lcc"], 0.015)

    def test_unusable_mode_value_becomes_none_not_zero(self):
        """A garbage mileage is missing data, not a mile of nothing."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=100.0,
                                  ngpMileage="not-a-number", hngpMileage=250.0))
        row = trip_summary(db, "V")[0]
        self.assertIsNone(row.mode_mileage["ngp"])
        self.assertIsNone(row.mode_share["ngp"])
        # The sibling that did parse is unaffected — a blanket "give up on the
        # whole blob" would lose it too.
        self.assertEqual(row.mode_mileage["hngp"], 250.0)
        self.assertEqual(row.mode_share["hngp"], 2.5)

    def test_mode_mileage_is_kept_when_the_trip_has_no_distance(self):
        """The share needs a denominator; the mileage does not."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, **MODES))
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": 2.0, "ngp": 3.0,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share, dict.fromkeys(MODE_KEYS))
        self.assertIsNone(row.distance)
        self.assertEqual(row.distance_basis, "none")

    # ``_num`` restates ``models._f``'s two refusals, and neither is
    # observable through a column: a non-finite value and a 400-digit integer
    # reach it only inside ``raw_json``, and only where something hands them
    # to Python intact. ``float()`` reads "inf", "nan" and every spelling of
    # them as real numbers, so without the check one bad field turns a mode's
    # share into an infinity instead of reporting the field as missing -- and
    # with the whole row still present, which is what makes it worth refusing.

    @unittest.skipUnless(JSON1, "this SQLite build has no JSON1 extension")
    def test_a_json_number_too_large_for_float64_is_a_missing_mileage(self):
        """``1e999`` is legal JSON, so the guard lets the row through.

        SQLite parses it and hands ``json_extract``'s result back as a real
        ``inf`` -- the int/float branch of ``_num``, not the string one.
        Infinity is the most dangerous value here precisely because the row
        survives: the share would become ``inf`` rather than vanish, and any
        average over the mode would be poisoned. The three readable siblings
        must be unaffected, or the refusal has bought nothing.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db,
                 '{"accLccMileage": 1.0, "adMileage": 1e999,'
                 ' "ngpMileage": -1e999, "hngpMileage": 4.0,'
                 ' "cngpMileage": 5.0}')

        row = trip_summary(db, "V")[0]
        self.assertEqual(row.distance, 10.0)
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": None, "ngp": None,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": None, "ngp": None,
                          "hngp": 0.4, "cngp": 0.5})

    def test_non_finite_json_literals_are_missing_on_the_python_fallback(self):
        """Without JSON1 the blob is decoded here, and the decoder is laxer
        than the wire format: ``json.loads`` turns the ``NaN``/``Infinity``
        extensions into real floats even though RFC 8259 has no spelling for
        them. NaN in particular has no JSON *number* spelling, so this is the
        only read path on which a real ``float("nan")`` can reach ``_num``.

        These literals are not used in the JSON1 tests above on purpose: a
        build whose guard has fallen back to ``json_valid()`` rejects the
        whole row over them, which is the documented price of that build.
        Here there is no guard -- the blob is only decoded, never gated.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db,
                 '{"accLccMileage": 1.0, "adMileage": Infinity,'
                 ' "ngpMileage": -Infinity, "hngpMileage": NaN,'
                 ' "cngpMileage": 5.0}')
        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.distance, 10.0)
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": None, "ngp": None,
                          "hngp": None, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": None, "ngp": None,
                          "hngp": None, "cngp": 0.5})

    @unittest.skipUnless(JSON1, "this SQLite build has no JSON1 extension")
    def test_numeric_strings_naming_a_non_finite_number_are_refused(self):
        """``"inf"``, ``"nan"`` and their spellings parse; they are not miles.

        The string branch is the one ordinary traffic reaches -- the server
        sends numbers and numeric strings through the same field -- and each
        spelling takes exactly one mode down and leaves the other four
        readable, so a blanket "refuse the row" is not an acceptable answer
        either.
        """
        for literal in NON_FINITE_STRINGS:
            with self.subTest(literal=literal):
                db = _db()
                self.addCleanup(db.close)
                db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
                _set_raw(db,
                         '{"accLccMileage": 1.0, "adMileage": "%s",'
                         ' "ngpMileage": 3.0, "hngpMileage": 4.0,'
                         ' "cngpMileage": 5.0}' % literal)

                row = trip_summary(db, "V")[0]
                self.assertEqual(row.mode_mileage,
                                 {"lcc": 1.0, "ad": None, "ngp": 3.0,
                                  "hngp": 4.0, "cngp": 5.0})
                self.assertEqual(row.mode_share,
                                 {"lcc": 0.1, "ad": None, "ngp": 0.3,
                                  "hngp": 0.4, "cngp": 0.5})

    def test_the_fallback_refuses_them_too(self):
        """The same strings on the path that has no ``json_extract`` column."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db,
                 '{"accLccMileage": 1.0, "adMileage": "inf",'
                 ' "ngpMileage": "NaN", "hngpMileage": 4.0,'
                 ' "cngpMileage": 5.0}')
        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": None, "ngp": None,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": None, "ngp": None,
                          "hngp": 0.4, "cngp": 0.5})

    def test_finite_numeric_strings_still_reach_the_mileages(self):
        """The other side of the rule: refusing is not refusing everything.

        Five distinct strings, none of them non-finite, so an implementation
        that simply discarded every string -- or every ``_num`` result -- would
        report five ``None`` and pass.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0))
        _set_raw(db,
                 '{"accLccMileage": "1.0", "adMileage": "2.0",'
                 ' "ngpMileage": "3.5", "hngpMileage": " 4.0 ",'
                 ' "cngpMileage": "5e1"}')

        expected_mileage = {"lcc": 1.0, "ad": 2.0, "ngp": 3.5,
                            "hngp": 4.0, "cngp": 50.0}
        row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage, expected_mileage)
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": 0.2, "ngp": 0.35,
                          "hngp": 0.4, "cngp": 5.0})
        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage, expected_mileage)
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": 0.2, "ngp": 0.35,
                          "hngp": 0.4, "cngp": 5.0})

    def test_a_400_digit_mileage_is_missing_rather_than_an_exception(self):
        """A number float64 cannot hold must not become an exception.

        ``float()`` of a 400-digit integer raises ``OverflowError`` rather
        than saturating to infinity, so refusing this value takes a handler
        of its own. On the JSON1 path SQLite has already rounded the literal
        to a real ``inf`` and the non-finite rule covers it; without the
        extension the blob is decoded here, the integer keeps all 401 digits,
        and it is ``_num`` that must hold the line. ``models._f`` answers
        None rather than raising, and this restates it.
        """
        huge = "1" + "0" * 400
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, **MODES))
        _set_raw(db,
                 '{"accLccMileage": 1.0, "adMileage": %s,'
                 ' "ngpMileage": 3.0, "hngpMileage": 4.0,'
                 ' "cngpMileage": 5.0}' % huge)

        with mock.patch.object(stats, "_has_json1", return_value=False):
            row = trip_summary(db, "V")[0]
        self.assertEqual(row.mode_mileage,
                         {"lcc": 1.0, "ad": None, "ngp": 3.0,
                          "hngp": 4.0, "cngp": 5.0})
        self.assertEqual(row.mode_share,
                         {"lcc": 0.1, "ad": None, "ngp": 0.3,
                          "hngp": 0.4, "cngp": 0.5})
        # The trip's own columns are unaffected by a field nothing can read.
        self.assertEqual(row.distance, 10.0)
        self.assertEqual(row.distance_basis, "reported")

    def test_newest_first_and_the_limit_bounds_the_rows(self):
        db = _db()
        self.addCleanup(db.close)
        for i in range(4):
            db.upsert_trip("V", _trip(i + 1, BASE + i * DAY, distance=10.0))
        self.assertEqual([r.trip_id for r in trip_summary(db, "V")],
                         [4, 3, 2, 1])
        self.assertEqual([r.trip_id for r in trip_summary(db, "V", limit=2)],
                         [4, 3])
        self.assertEqual(trip_summary(db, "V", limit=0), [])
        self.assertEqual(trip_summary(db, "V", limit=-1), [])


class TestEfficiencyTrend(unittest.TestCase):

    def test_buckets_by_day(self):
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        db.upsert_trip("V", _trip(2, BASE + 3600_000, distance=20.0, energy=15.0))
        db.upsert_trip("V", _trip(3, BASE + 3 * DAY, distance=30.0, energy=15.0))
        points = efficiency_trend(db, "V", bucket="day")
        self.assertEqual(len(points), 2)
        self.assertEqual(sum(p.distance for p in points), 60.0)

    def test_week_bucket_coarsens(self):
        db = _db()
        self.addCleanup(db.close)
        for i in range(7):
            db.upsert_trip("V", _trip(i + 1, BASE + i * DAY, distance=10.0))
        daily = efficiency_trend(db, "V", bucket="day")
        weekly = efficiency_trend(db, "V", bucket="week")
        # Exact counts, not `assertLessEqual(len(weekly), len(daily))`:
        # BASE is a Tuesday, so 'weekday 1' snaps every one of the seven days
        # forward to the same Monday: 7 daily buckets, 1 weekly bucket. A bare
        # "fewer" would not notice if each day became its own week.
        self.assertEqual(len(daily), 7)
        self.assertEqual(len(weekly), 1)

    def test_empty(self):
        db = _db()
        self.assertEqual(efficiency_trend(db, "V"), [])
        db.close()

    # --- bucket selection and labelling -----------------------------------
    #
    # The label is an exact UTC instant, not a rounded or local one, so each
    # bucket expression is pinned by value rather than by count: a bucket count
    # survives a shift of the whole series across a day boundary.

    def _spread_trips(self, db):
        """Four trips: two on BASE's day, then two far away."""
        for i, offset in enumerate((0, 3_600_000, 3 * DAY, 40 * DAY)):
            db.upsert_trip("V", _trip(i + 1, BASE + offset, distance=10.0))

    def test_day_bucket_labels_are_exact_utc_dates(self):
        db = _db()
        self.addCleanup(db.close)
        self._spread_trips(db)
        points = efficiency_trend(db, "V", bucket="day")
        self.assertEqual([p.bucket for p in points],
                         ["2023-11-14", "2023-11-17", "2023-12-24"])
        self.assertEqual([p.bucket_start_ms for p in points],
                         [1699920000000, 1700179200000, 1703376000000])

    def test_week_bucket_opens_on_the_monday(self):
        """``'weekday 1'`` snaps forward, so Sunday belongs to the next week."""
        db = _db()
        self.addCleanup(db.close)
        self._spread_trips(db)
        points = efficiency_trend(db, "V", bucket="week")
        # 2023-11-14 is a Tuesday and 2023-12-24 a Sunday; both snap forward to
        # the Monday that opens their ISO week.
        self.assertEqual([p.bucket for p in points],
                         ["2023-11-20", "2023-12-25"])
        self.assertEqual([p.bucket_start_ms for p in points],
                         [1700438400000, 1703462400000])

    def test_month_bucket_opens_on_the_first(self):
        db = _db()
        self.addCleanup(db.close)
        self._spread_trips(db)
        points = efficiency_trend(db, "V", bucket="month")
        self.assertEqual([p.bucket for p in points],
                         ["2023-11-01", "2023-12-01"])
        self.assertEqual([p.bucket_start_ms for p in points],
                         [1698796800000, 1701388800000])

    def test_unknown_bucket_is_rejected(self):
        """The legal buckets are exactly day/week/month.

        A near miss is as fatal as a nonsense one: ``"Day"`` and ``"days"``
        would otherwise silently produce nothing at all. The message is matched
        whole because its two halves are both contractual — it must name what
        the caller passed and what it could have passed instead.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0))
        for bad in ("hour", "Day", "", "days", "day ", "year"):
            with self.subTest(bucket=bad):
                with self.assertRaises(ValueError) as ctx:
                    efficiency_trend(db, "V", bucket=bad)
                self.assertEqual(
                    str(ctx.exception),
                    f"unknown bucket {bad!r}; expected one of day, month, week")

    def test_unknown_bucket_is_rejected_before_the_data_is_read(self):
        """A bad bucket is a caller bug, not missing data, so it is not one.

        With no rows at all, "no such bucket" and "nothing to report" are both
        plausible readings; only the first is true.
        """
        db = _db()
        self.addCleanup(db.close)
        with self.assertRaises(ValueError):
            efficiency_trend(db, "NOPE", bucket="hour")

    def test_unrepresentable_timestamp_yields_no_point(self):
        """A timestamp outside strftime's range has no place on the axis.

        ``strftime`` returns NULL there, and a point without a position cannot
        be charted, so the row is dropped rather than emitted. The trip is
        still stored and still reaches the aggregate — the other trip proves
        the query ran.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        db.upsert_trip("V", _trip(2, 10 ** 17, distance=10.0, energy=15.0))
        self.assertEqual(db.trip_count("V"), 2)
        points = efficiency_trend(db, "V", bucket="day")
        self.assertEqual([p.bucket for p in points], ["2023-11-14"])
        # One trip's worth of distance, not two: the dateless one contributed
        # nothing to the surviving bucket.
        self.assertEqual(points[0].distance, 10.0)

    # --- coverage of the denominator -------------------------------------

    def test_partial_confidence_when_one_trip_lost_its_distance(self):
        """One unmeasured trip in an otherwise measured bucket."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        db.upsert_trip("V", _trip(2, BASE + 3_600_000))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.trip_count, 2)
        self.assertEqual(point.distance, 10.0)
        self.assertEqual(point.trips_missing_distance, 1)
        self.assertEqual(point.confidence, "partial")
        # The mean still covers the measured trip — "partial" is a coverage
        # claim, not a refusal to compute.
        self.assertEqual(point.consumption_per_km, 15.0)
        self.assertEqual(point.consumption_per_km_unweighted, 15.0)

    def test_reported_confidence_when_every_trip_was_measured(self):
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        db.upsert_trip("V", _trip(2, BASE + 3_600_000, distance=20.0,
                                  energy=15.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.trip_count, 2)
        self.assertEqual(point.trips_missing_distance, 0)
        self.assertEqual(point.confidence, "reported")

    def test_none_confidence_when_the_bucket_measured_nothing(self):
        """No denominator at all: the weighted metric is unavailable, not zero.

        The two means answer different questions and lose different things.
        The weighted one needs a distance to weight by and yields None here;
        the unweighted one only needs the energy field, which this trip did
        report, so it still answers 15.0.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, energy=15.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.distance, 0.0)
        self.assertEqual(point.trips_missing_distance, 1)
        self.assertEqual(point.confidence, "none")
        self.assertIsNone(point.consumption_per_km)
        self.assertEqual(point.consumption_per_km_unweighted, 15.0)

    def test_both_means_are_none_without_any_energy(self):
        """A measured distance with no energy figure leaves nothing to divide."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.distance, 10.0)
        self.assertEqual(point.confidence, "reported")
        self.assertIsNone(point.consumption_per_km)
        self.assertIsNone(point.consumption_per_km_unweighted)

    def test_zero_distance_counts_as_unmeasured(self):
        """``distance <= 0``: a zero is an empty measurement, not no travel."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=0.0, energy=15.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.distance, 0.0)
        self.assertEqual(point.trips_missing_distance, 1)
        self.assertEqual(point.confidence, "none")

    def test_negative_distance_drops_out_of_the_weighted_mean(self):
        """A negative odometer reading is a defect, not a short trip.

        ``distance > 0`` keeps such a row out of both the numerator and the
        denominator of the weighted mean, so the measured trip's 15.0 stands
        alone. Counting it would drag the bucket to -70.0; the unweighted mean
        has no denominator to filter on and still averages both energy
        figures, which is exactly why the two columns are kept apart.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        db.upsert_trip("V", _trip(2, BASE + 3_600_000, distance=-5.0,
                                  energy=100.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.trip_count, 2)
        self.assertEqual(point.distance, 5.0)
        self.assertEqual(point.trips_missing_distance, 1)
        self.assertEqual(point.confidence, "partial")
        self.assertEqual(point.consumption_per_km, 15.0)
        self.assertEqual(point.consumption_per_km_unweighted, 57.5)

    def test_weighted_mean_is_not_the_plain_mean(self):
        """Weighting by distance is the point of the weighted column.

        Same bucket, same two trips, two different figures: 750 kWh over 40 km
        against a flat mean of 17.5 over 2 trips.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, energy=15.0))
        db.upsert_trip("V", _trip(2, BASE + 3_600_000, distance=30.0,
                                  energy=20.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.distance, 40.0)
        self.assertEqual(point.consumption_per_km, 18.75)
        self.assertEqual(point.consumption_per_km_unweighted, 17.5)

    def test_max_speed_is_the_fastest_trip_in_the_bucket(self):
        db = _db()
        self.addCleanup(db.close)
        db.upsert_trip("V", _trip(1, BASE, distance=10.0, avgSpeed=42.0,
                                  maxSpeed=99.0))
        db.upsert_trip("V", _trip(2, BASE + 3_600_000, distance=10.0,
                                  avgSpeed=30.0, maxSpeed=120.0))
        point = efficiency_trend(db, "V", bucket="day")[0]
        self.assertEqual(point.max_speed, 120.0)


class TestChargingSummary(unittest.TestCase):

    def test_session_metrics(self):
        db = _db()
        self.addCleanup(db.close)
        sid = db.open_charging_session("V", 1000.0, 50.0)
        db.update_charging_session(sid, soc=50.0, power=50.0)
        db.update_charging_session(sid, soc=80.0, power=120.0, close=True,
                                   ended_at=4600.0)
        rows = charging_summary(db, "V")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.start_soc, 50.0)
        self.assertEqual(row.end_soc, 80.0)
        self.assertEqual(row.soc_delta, 30.0)
        self.assertEqual(row.peak_power, 120.0)
        self.assertTrue(row.closed)

    def test_energy_unavailable_without_capacity(self):
        """Battery capacity is not exposed by any endpoint, so kWh is not
        derivable — the summary must say so rather than guess a pack size."""
        db = _db()
        self.addCleanup(db.close)
        sid = db.open_charging_session("V", 1000.0, 50.0)
        db.update_charging_session(sid, soc=80.0, close=True, ended_at=2000.0)
        row = charging_summary(db, "V")[0]
        self.assertIsNone(row.energy_added_kwh)
        self.assertEqual(row.energy_basis, "unavailable")
        self.assertEqual(row.soc_scale, "unconfirmed")

    def test_capacity_supplied_yields_kwh(self):
        db = _db()
        self.addCleanup(db.close)
        sid = db.open_charging_session("V", 1000.0, 50.0)
        db.update_charging_session(sid, soc=80.0, close=True, ended_at=2000.0)
        row = charging_summary(db, "V", battery_capacity_kwh=75.0)[0]
        self.assertIsNotNone(row.energy_added_kwh)
        self.assertAlmostEqual(row.energy_added_kwh, 30.0 * 0.75)

    def test_empty(self):
        db = _db()
        self.addCleanup(db.close)
        self.assertEqual(charging_summary(db, "V"), [])


class TestBatteryHealth(unittest.TestCase):

    def test_refuses_rather_than_returning_empty(self):
        """No SOH/cycle/capacity fields exist in either client binary."""
        db = _db()
        with self.assertRaises(NotSupportedYetError):
            battery_health(db, "V")
        db.close()

    def test_message_explains_why(self):
        db = _db()
        with self.assertRaises(NotSupportedYetError) as ctx:
            battery_health(db, "V")
        self.assertIn("SOH", str(ctx.exception))
        db.close()


class TestVehicleAge(unittest.TestCase):

    def test_lower_bound_when_ownership_unknown(self):
        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle.from_payload({"vin": "V",
                                                "totalMileage": 1000}))
        age = vehicle_age(db, "V")
        self.assertEqual(age.ownership_source, "collector_first_seen")
        # Exact, not `assertIn("lower", ...)`: "lower" is a substring of the
        # constant "lower_bound", so that form would match any value containing it.
        self.assertEqual(age.ownership_confidence, "lower_bound")
        self.assertEqual(age.lifetime_mileage, 1000.0)

    def test_ownership_ts_in_seconds_is_scaled_and_downgraded(self):
        """``ownershipStartTs`` arrives in seconds, not milliseconds.

        ``models._ms`` scales anything below 10^11 and reports the scale.
        A bare ``int()`` read would keep the number, render it as 1970 with a 1000x
        error, and still claim ``exact``.
        """
        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle.from_payload({
            "vin": "V", "totalMileage": 1000,
            "ownershipStartTs": 1_700_000_000}))
        age = vehicle_age(db, "V")
        self.assertEqual(age.ownership_start_ms, 1_700_000_000_000)
        self.assertEqual(age.ownership_source, "ownership_start_ts")
        self.assertEqual(age.ownership_confidence, "unit_inferred")
        self.assertIn("inferred", age.note)

    def test_ownership_ts_in_milliseconds_stays_exact(self):
        """The other side of the threshold is not downgraded."""
        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle.from_payload({
            "vin": "V", "totalMileage": 1000,
            "ownershipStartTs": 1_700_000_000_000}))
        age = vehicle_age(db, "V")
        self.assertEqual(age.ownership_start_ms, 1_700_000_000_000)
        self.assertEqual(age.ownership_confidence, "exact")
        self.assertNotIn("inferred", age.note)

    def test_unknown_vehicle_returns_none(self):
        db = _db()
        self.addCleanup(db.close)
        self.assertIsNone(vehicle_age(db, "NOPE"))


class TestSnapshotParsing(unittest.TestCase):

    def test_curves(self):
        s = ChargingSnapshot.from_payload({
            "isCharging": True,
            "currentStatus": {"soc": 50, "power": 100, "ts": BASE},
            "chargeProcess": {"soc": [1, 2], "power": [10, 20]},
        })
        self.assertEqual(s.soc_curve, [1.0, 2.0])
        self.assertTrue(s.has_curve)



def _report(parking):
    """An energy report carrying only the parking figure (None = absent)."""
    payload = {"totalConsumption": 1.0}
    if parking is not None:
        payload["parkingTotalConsumption"] = parking
    return EnergyReport.from_payload(payload)


class TestParkingConsumption(unittest.TestCase):
    """Parking energy over daily reports; missing is never zero."""

    VIN = "V"

    def _seed(self, rows):
        db = _db()
        self.addCleanup(db.close)
        for day, parking in rows:
            db.upsert_energy_report(self.VIN, day, _report(parking))
        return db

    def test_multi_day_sums_and_averages_stored_values(self):
        db = self._seed([("2026-10-01", 1.0), ("2026-10-02", 2.0),
                         ("2026-10-03", 3.5)])
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-03")
        self.assertIsInstance(result, ParkingConsumption)
        self.assertEqual(result.total, 6.5)
        self.assertAlmostEqual(result.per_day, 6.5 / 3)
        self.assertEqual(result.days_with_value, 3)
        self.assertEqual(result.report_count, 3)
        self.assertEqual(result.expected_days, 3)
        self.assertEqual(result.unreported_days, 0)
        self.assertEqual(result.missing_days, 0)
        self.assertEqual(result.confidence, "reported")
        self.assertEqual(result.daily, [("2026-10-01", 1.0),
                                        ("2026-10-02", 2.0),
                                        ("2026-10-03", 3.5)])

    def test_single_row_unbounded_window(self):
        db = self._seed([("2026-10-05", 4.25)])
        result = parking_consumption(db, self.VIN)
        self.assertEqual(result.total, 4.25)
        self.assertEqual(result.per_day, 4.25)
        self.assertIsNone(result.expected_days)
        self.assertIsNone(result.unreported_days)
        self.assertEqual(result.confidence, "reported")

    def test_zero_rows_is_unavailable_not_zero(self):
        db = self._seed([])
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-07")
        self.assertEqual(result.report_count, 0)
        self.assertEqual(result.daily, [])
        self.assertEqual(result.expected_days, 7)
        self.assertEqual(result.unreported_days, 7)
        self.assertIsNone(result.total)
        self.assertIsNone(result.per_day)
        self.assertEqual(result.confidence, "none")

    def test_zero_rows_unbounded(self):
        db = _db()
        self.addCleanup(db.close)
        result = parking_consumption(db, self.VIN)
        self.assertIsNone(result.total)
        self.assertIsNone(result.per_day)
        self.assertEqual(result.confidence, "none")
        self.assertIn("no energy report", result.note)

    def test_missing_field_is_excluded_from_denominator(self):
        db = self._seed([("2026-10-01", 2.0), ("2026-10-02", None),
                         ("2026-10-03", 4.0)])
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-03")
        self.assertEqual(result.total, 6.0)
        self.assertEqual(result.days_with_value, 2)
        self.assertEqual(result.per_day, 3.0)
        self.assertEqual(result.missing_days, 1)
        self.assertEqual(result.daily[1], ("2026-10-02", None))
        self.assertEqual(result.confidence, "partial")

    def test_all_fields_missing_is_unavailable(self):
        db = self._seed([("2026-10-01", None), ("2026-10-02", None)])
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-02")
        self.assertEqual(result.report_count, 2)
        self.assertEqual(result.missing_days, 2)
        self.assertIsNone(result.total)
        self.assertIsNone(result.per_day)
        self.assertEqual(result.confidence, "none")

    def test_explicit_zero_is_a_value_not_missing(self):
        db = self._seed([("2026-10-01", 0.0), ("2026-10-02", 2.0)])
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-02")
        self.assertEqual(result.days_with_value, 2)
        self.assertEqual(result.total, 2.0)
        self.assertEqual(result.per_day, 1.0)
        self.assertEqual(result.missing_days, 0)

    def test_days_without_any_report_mark_window_partial(self):
        db = self._seed([("2026-10-02", 1.0), ("2026-10-04", 3.0)])
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-05")
        self.assertEqual(result.expected_days, 5)
        self.assertEqual(result.report_count, 2)
        self.assertEqual(result.unreported_days, 3)
        self.assertEqual(result.total, 4.0)
        self.assertEqual(result.confidence, "partial")

    def test_window_spanning_midnight_and_month_end_is_inclusive(self):
        db = self._seed([("2026-10-30", 1.0), ("2026-10-31", 2.0),
                         ("2026-11-01", 4.0), ("2026-11-02", 8.0)])
        result = parking_consumption(db, self.VIN, "2026-10-31",
                                     "2026-11-01")
        self.assertEqual([d for d, _ in result.daily],
                         ["2026-10-31", "2026-11-01"])
        self.assertEqual(result.total, 6.0)
        self.assertEqual(result.expected_days, 2)
        self.assertEqual(result.confidence, "reported")

    def test_window_edge_excludes_neighbouring_days(self):
        db = self._seed([("2026-10-31", 1.0), ("2026-11-01", 2.0)])
        result = parking_consumption(db, self.VIN, "2026-11-01",
                                     "2026-11-01")
        self.assertEqual(result.daily, [("2026-11-01", 2.0)])
        self.assertEqual(result.total, 2.0)

    def test_other_vin_is_not_counted(self):
        db = self._seed([("2026-10-01", 5.0)])
        db.upsert_energy_report("OTHER", "2026-10-01", _report(9.0))
        result = parking_consumption(db, self.VIN, "2026-10-01",
                                     "2026-10-01")
        self.assertEqual(result.total, 5.0)

    def test_unit_and_semantics_are_not_invented(self):
        db = self._seed([("2026-10-01", 1.0)])
        result = parking_consumption(db, self.VIN)
        self.assertEqual(result.energy_unit, "unconfirmed")
        self.assertEqual(result.semantics, "per_day_reported_unverified")

    def test_malformed_or_reversed_window_raises(self):
        db = _db()
        self.addCleanup(db.close)
        with self.assertRaises(ValueError):
            parking_consumption(db, self.VIN, "2026/10/01", None)
        with self.assertRaises(ValueError):
            parking_consumption(db, self.VIN, "2026-10-05", "2026-10-01")



class TestParkingSection(unittest.TestCase):
    """The report renders the parking section, and never invents a zero."""

    def test_section_renders_per_day_mean_when_figures_exist(self):
        from xpengmate.webreport import render_html

        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle.from_payload({"vin": "V",
                                                "totalMileage": 1000}))
        db.upsert_energy_report("V", "2026-10-04", _report(2.2))
        db.upsert_energy_report("V", "2026-10-05", _report(1.8))
        html = render_html(db, "V", days=0)
        self.assertIn('id="veh-0-parking"', html)
        self.assertIn("逐日均值", html)
        self.assertIn("驻车耗电", html)

    def test_section_says_unavailable_without_figures(self):
        from xpengmate.webreport import render_html

        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(Vehicle.from_payload({"vin": "V",
                                                "totalMileage": 1000}))
        db.upsert_energy_report("V", "2026-10-04", _report(None))
        html = render_html(db, "V", days=0)
        self.assertIn('id="veh-0-parking"', html)
        self.assertIn("没有任何携带 parkingTotalConsumption", html)
        self.assertNotIn("逐日均值", html)


if __name__ == "__main__":
    unittest.main()