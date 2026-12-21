"""Tests for :mod:`xpengmate.export`.

Three properties are load-bearing here:

* the summary's exported row and its column list cannot disagree — a field that
  the JSON carries must reach the CSV, *including* the two that warn about the
  package's own limits;
* an inverted window raises instead of answering ``[]``, because "no trips then"
  and "you passed the ends the wrong way round" must not look the same;
* a write either lands whole or leaves the previous file untouched.
"""

import csv
import os
import stat
import tempfile
import unittest
from pathlib import Path

from xpengmate.collectors import CURSOR_TRIPS
from xpengmate.export import (
    SUMMARY_COLUMNS,
    TRIP_COLUMNS,
    UNIT_MS,
    UNIT_S,
    _CONSUMPTION_KEYS,
    _battery_health_block,
    _LATEST_STATE_KEYS,
    _OPEN_SESSION_KEYS,
    _ROW_COUNT_KEYS,
    _UNIT_KEYS,
    _VEHICLE_AGE_KEYS,
    _consumption_block,
    _flatten,
    _latest_state_block,
    _open_session_block,
    _units_block,
    _vehicle_age_block,
    export_trips,
    iso_utc,
    export_vehicle_summary,
    write_csv,
)
from xpengmate.models import Trip, Vehicle, VehicleState
from xpengmate.stats import UNKNOWN_UNIT, consumption_per_km, vehicle_age
from xpengmate.storage import Database

VIN = "LVTESTEXPORT0001"
BASE_MS = 1_700_000_000_000


def _db():
    return Database(os.path.join(tempfile.mkdtemp(), "test.db"))


def _seeded_db():
    """A vehicle with everything the summary can say something about."""
    db = _db()
    db.upsert_vehicle(Vehicle(vin=VIN, vehicle_type_code="T",
                              vehicle_type_name="G6",
                              plate_no="TEST-PLATE-0003",
                              total_mileage=1234.5))
    db.set_cursor(CURSOR_TRIPS, BASE_MS, VIN, note="test")
    db.add_state(VIN, VehicleState.from_payload({
        "odometer": {"total_mileage": 1234.5},
        "charge": {"battery_soc": 62, "fast_charge_port_status": 0},
        "door": {"driver_door_lock_st": 1},
        "hvac": {"hvac_on": 0},
        "timer": BASE_MS,
    }))
    db.upsert_trip(VIN, Trip.from_payload({
        "tripId": 1, "startTs": BASE_MS, "endTs": BASE_MS + 1_800_000,
        "tripDuration": 1_800_000, "driveMileage": 12.5,
        "avgEnergyPowerByDistance": 15.0, "accLccMileage": 1.5,
    }))
    db.open_charging_session(VIN, float(BASE_MS // 1000), 55.0)
    return db


class TestSummarySchema(unittest.TestCase):
    """The row and the column list are one thing, not two that can drift."""

    def test_row_keys_are_exactly_the_declared_columns(self):
        db = _seeded_db()
        self.addCleanup(db.close)
        self.assertEqual(tuple(export_vehicle_summary(db, VIN)), SUMMARY_COLUMNS)

    def test_every_block_keeps_its_columns_without_a_vehicle(self):
        """A vehicle with nothing stored still exports the full header.

        Otherwise the first vehicle in a multi-vehicle export would decide the
        columns and the second would silently lose whichever blocks it lacked.
        """
        db = _db()
        self.addCleanup(db.close)
        row = export_vehicle_summary(db, "NOPE")
        self.assertEqual(tuple(row), SUMMARY_COLUMNS)
        self.assertIsNone(row["latest_state_observed_at"])
        self.assertIsNone(row["consumption_trip_count"])
        self.assertIsNone(row["vehicle_age_age_days"])
        self.assertIsNone(row["open_charging_session_session_id"])
        # A unit is known even when the data is not: the schema never shrinks.
        self.assertEqual(row["units_distance"], UNKNOWN_UNIT)

    def test_block_builders_emit_the_declared_keys(self):
        """The invariant that keeps :func:`_flatten` from dropping a field.

        A block edited without its key tuple would raise in ``_flatten`` for a
        real vehicle, which is loud but breaks an otherwise working export. This
        pins the two together at the source instead.
        """
        db = _seeded_db()
        self.addCleanup(db.close)
        state = db.latest_state(VIN)
        self.assertEqual(tuple(_latest_state_block(state)), _LATEST_STATE_KEYS)
        self.assertEqual(tuple(_consumption_block(consumption_per_km(db, VIN))),
                         _CONSUMPTION_KEYS)
        self.assertEqual(tuple(_vehicle_age_block(vehicle_age(db, VIN))),
                         _VEHICLE_AGE_KEYS)
        self.assertEqual(tuple(_open_session_block(db.open_session(VIN))),
                         _OPEN_SESSION_KEYS)
        self.assertEqual(tuple(_units_block()), _UNIT_KEYS)
        self.assertEqual(tuple(db.stats(VIN)), _ROW_COUNT_KEYS)
        for block in (_latest_state_block(None), _consumption_block(None),
                      _vehicle_age_block(None), _open_session_block(None)):
            self.assertIsNone(block)

    def test_flatten_refuses_an_undeclared_key(self):
        with self.assertRaises(ValueError):
            _flatten("latest_state", _LATEST_STATE_KEYS,
                     {"observed_at": "x", "invented_later": 1})
        self.assertEqual(_flatten("latest_state", _LATEST_STATE_KEYS, None),
                         {f"latest_state_{k}": None for k in _LATEST_STATE_KEYS})


class TestSummaryCsv(unittest.TestCase):
    """The two warnings, and the flattened blocks, have to reach the file."""

    def setUp(self):
        self.db = _seeded_db()
        self.addCleanup(self.db.close)
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "summary.csv"
        row = export_vehicle_summary(self.db, VIN)
        write_csv([row], SUMMARY_COLUMNS, self.path)
        with open(self.path, encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            self.header = list(reader.fieldnames or ())
            self.cells = next(reader)

    def test_header_is_the_whole_schema(self):
        self.assertEqual(self.header, list(SUMMARY_COLUMNS))

    def test_both_warning_columns_survive(self):
        """The SOH refusal and the unit warning are the export's whole point."""
        self.assertIn("battery_state_of_health_note", self.cells)
        self.assertTrue(self.cells["battery_state_of_health_note"])
        self.assertEqual(self.cells["battery_state_of_health_available"], "False")
        self.assertEqual(self.cells["battery_state_of_health"], "")
        self.assertTrue(self.cells["note"])
        self.assertIn("unconfirmed", self.cells["note"])

    def test_nested_blocks_arrive_as_prefixed_columns(self):
        for column in ("row_counts_trips", "latest_state_battery_soc",
                       "latest_state_driver_door_locked",
                       "consumption_distance_unit", "consumption_trip_count",
                       "vehicle_age_age_days", "units_soc",
                       "open_charging_session_start_soc"):
            self.assertIn(column, self.cells)
        self.assertEqual(self.cells["row_counts_trips"], "1")
        self.assertEqual(self.cells["latest_state_battery_soc"], "62.0")
        self.assertEqual(self.cells["latest_state_driver_door_locked"], "True")
        self.assertEqual(self.cells["consumption_distance_unit"], UNKNOWN_UNIT)
        self.assertEqual(self.cells["consumption_trip_count"], "1")
        self.assertEqual(self.cells["units_soc"], UNKNOWN_UNIT)
        self.assertEqual(self.cells["open_charging_session_start_soc"], "55.0")
        self.assertEqual(self.cells["trips_cursor_ms"], str(BASE_MS))

    def test_no_cell_holds_a_python_object(self):
        """A ``{'a': 1}`` in a cell is indistinguishable from data downstream."""
        for column, value in self.cells.items():
            self.assertNotIn("{", value, f"{column} looks stringified")
            self.assertNotIn("[", value, f"{column} looks stringified")


class TestTripWindow(unittest.TestCase):
    def setUp(self):
        self.db = _seeded_db()
        self.addCleanup(self.db.close)

    def test_inverted_window_raises(self):
        """A caller that swapped the ends gets told, not handed a plausible []."""
        with self.assertRaises(ValueError) as caught:
            export_trips(self.db, VIN, start=BASE_MS + 10_000,
                         end=BASE_MS)
        self.assertIn("inverted", str(caught.exception))

    def test_equal_bounds_are_a_real_window(self):
        """Only strictly inverted is a bug; a one-millisecond window is legal."""
        rows = export_trips(self.db, VIN, start=BASE_MS, end=BASE_MS)
        self.assertEqual([r["trip_id"] for r in rows], [1])

    def test_empty_but_valid_window_is_still_empty(self):
        self.assertEqual(export_trips(self.db, VIN, start=BASE_MS + 10_000,
                                      end=BASE_MS + 20_000), [])

    def test_unknown_vehicle_is_empty_not_an_error(self):
        self.assertEqual(export_trips(self.db, "NOPE"), [])


class TestWriteCsvDurability(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "trips.csv"

    def _leftovers(self):
        return sorted(p.name for p in self.tmp.iterdir() if p.name !=
                      self.path.name)

    def test_a_generator_that_raises_leaves_the_previous_file_alone(self):
        write_csv([{"vin": "V", "trip_id": 1}], ["vin", "trip_id"], self.path)
        good = self.path.read_bytes()

        def half_written():
            yield {"vin": "V", "trip_id": 2}
            yield {"vin": "V", "trip_id": 3}
            raise RuntimeError("the generator gave up half way")

        with self.assertRaises(RuntimeError):
            write_csv(half_written(), ["vin", "trip_id"], self.path)

        self.assertEqual(self.path.read_bytes(), good)
        self.assertEqual(self._leftovers(), [])

    def test_a_failed_first_write_leaves_no_file_at_all(self):
        def doomed():
            raise RuntimeError("nothing to say")
            yield                      # pragma: no cover - unreachable

        with self.assertRaises(RuntimeError):
            write_csv(doomed(), ["vin"], self.path)
        self.assertFalse(self.path.exists())
        self.assertEqual(self._leftovers(), [])

    def test_a_row_missing_a_column_becomes_an_empty_cell(self):
        """A key the header has and the row lacks is ``""``, never ``0``.

        That is ``DictWriter``'s ``restval`` rather than an error, so it is
        pinned here: it is the silent direction of a schema mismatch, and the
        package's rule that absence never renders as a number applies to it.
        """
        write_csv([{"vin": "V", "trip_id": 1}], ["vin", "trip_id"], self.path)
        write_csv([{"vin": "V"}], ["vin", "trip_id"], self.path)
        with open(self.path, encoding="utf-8", newline="") as handle:
            self.assertEqual(list(csv.DictReader(handle)),
                             [{"vin": "V", "trip_id": ""}])

    def test_a_nested_value_is_refused(self):
        with self.assertRaises(ValueError):
            write_csv([{"vin": "V", "latest_state": {"battery_soc": 62}}],
                      ["vin", "latest_state"], self.tmp / "nested.csv")
        self.assertFalse((self.tmp / "nested.csv").exists())

    def test_empty_rows_still_write_the_header(self):
        write_csv([], list(TRIP_COLUMNS), self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8").splitlines()[0],
                         ",".join(TRIP_COLUMNS))

    def test_a_successful_rewrite_replaces_the_file(self):
        write_csv([{"vin": "V", "trip_id": 1}], ["vin", "trip_id"], self.path)
        write_csv([{"vin": "V", "trip_id": 7}], ["vin", "trip_id"], self.path)
        self.assertIn("7", self.path.read_text(encoding="utf-8"))
        self.assertEqual(self._leftovers(), [])

    def test_an_existing_file_keeps_its_permissions(self):
        write_csv([{"vin": "V", "trip_id": 1}], ["vin", "trip_id"], self.path)
        os.chmod(self.path, 0o644)
        write_csv([{"vin": "V", "trip_id": 2}], ["vin", "trip_id"], self.path)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)

    def test_a_nested_parent_directory_is_created(self):
        target = self.tmp / "deep" / "down" / "trips.csv"
        write_csv([{"vin": "V", "trip_id": 1}], ["vin", "trip_id"], target)
        self.assertTrue(target.exists())


class TestExportDoesNotPullInTheCryptoStack(unittest.TestCase):
    """A read-only CSV exporter must not drag in AES/GCM/TEE/signing.

    The exporter must not import ``CURSOR_TRIPS`` from ``collectors`` for one
    string: it is a ``cursors.scope`` value that belongs to ``storage``. That
    single import would reach the collector, and with it the whole encrypted
    and signed request stack — so reading a local database would require the
    cryptography backend to be importable at all.
    """

    def test_importing_export_stays_off_the_crypto_path(self):
        import subprocess
        import sys as _sys
        root = str(Path(__file__).resolve().parent.parent)
        probe = (
            "import sys, json;"
            "before=set(sys.modules);"
            "import xpengmate.export;"
            "loaded=sorted({m.split('.')[1] for m in set(sys.modules)-before"
            " if m.startswith('xpengmate.')});"
            "print(json.dumps(loaded))"
        )
        env = os.environ.copy()
        src_dir = str(Path(root) / "src")
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
        result = subprocess.run(
            [_sys.executable, "-c", probe], cwd=root, env=env,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        import json as _json
        loaded = set(_json.loads(result.stdout.strip()))
        for heavy in ("collectors", "http", "authz", "crypto", "signing",
                      "credentials", "clientinfo"):
            self.assertNotIn(heavy, loaded,
                             f"importing export pulled in {heavy}; an offline "
                             "CSV export should need no crypto at all")


class TestIsoUtcSaysWhatBroke(unittest.TestCase):
    """A cell that cannot be rendered must say why.

    "unrepresentable" for a seconds/milliseconds mixup and for genuinely
    corrupt data are indistinguishable in a spreadsheet, which defeats the
    point of refusing to emit a plausible-looking date in the first place.
    """

    def test_missing_value_stays_empty(self):
        self.assertEqual(iso_utc(None), "")
        self.assertEqual(iso_utc(""), "")

    def test_valid_values_render(self):
        self.assertEqual(iso_utc(1_700_000_000_000, unit=UNIT_MS),
                         "2023-11-14T22:13:20Z")
        self.assertEqual(iso_utc(1_700_000_000, unit=UNIT_S),
                         "2023-11-14T22:13:20Z")

    def test_an_unknown_unit_is_not_treated_as_seconds(self):
        # An unrecognised unit must not fall through to the seconds branch, which
        # would render a confident 1970 date for a typo'd unit.
        out = iso_utc(1, unit="bogus")
        self.assertIn("invalid-unit", out)
        self.assertNotIn("1970-01-01", out)

    def test_non_numeric_names_itself(self):
        self.assertIn("non-numeric", iso_utc("abc"))

    def test_out_of_range_is_distinguishable_from_garbage(self):
        self.assertIn("out-of-range", iso_utc(1_759_600_000_000_000, unit=UNIT_S))

    def test_the_three_failure_modes_produce_three_strings(self):
        rendered = {iso_utc(1, unit="bogus"), iso_utc("abc"),
                    iso_utc(1_759_600_000_000_000, unit=UNIT_S)}
        self.assertEqual(len(rendered), 3)


class TestBatteryReasonIsSharedNotProvoked(unittest.TestCase):
    def test_export_quotes_the_constant_instead_of_calling_a_noreturn(self):
        from xpengmate import stats
        block = _battery_health_block()
        self.assertIs(block["battery_state_of_health_available"], False)
        self.assertEqual(block["battery_state_of_health_note"],
                         stats.BATTERY_HEALTH_UNAVAILABLE)

    def test_the_constant_and_the_exception_agree(self):
        from xpengmate import stats
        from xpengmate.errors import NotSupportedYetError
        with self.assertRaises(NotSupportedYetError) as ctx:
            stats.battery_health(None, "")
        self.assertEqual(str(ctx.exception), stats.BATTERY_HEALTH_UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()