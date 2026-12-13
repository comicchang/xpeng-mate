"""The parsing layer must not invent a number.

``_f``, ``_s`` and ``_ms`` decide what this package believes about a payload.
Everything they could invent would arrive downstream looking exactly like
something the server had said: a distance 1000× off, a trip in 1969, a Python
``repr`` in a column that is supposed to be either a value or empty. These
tests pin the refusals, and pin them against a reference parser kept in this file
so the reason each one exists cannot drift away from the code.
"""

import inspect
import math
import unittest
from dataclasses import fields
from types import MappingProxyType

from xpengmate import models
from xpengmate.models import (
    ChargingSnapshot,
    ConsumptionSlice,
    DriveOverview,
    DriveSection,
    EnergyReport,
    Timestamp,
    TimestampUnit,
    Trip,
    Vehicle,
    VehicleState,
    _b,
    _duration,
    _f,
    _i,
    _ms,
    _s,
)


def _prefix_scan(value):
    """A reference parser: strip a trailing unit, then keep leading digits.

    This is the naive behaviour :func:`_f` must not reproduce. If a
    change to :func:`_f` ever makes one of :data:`TestNumberParsing.ESCAPES`
    come back here as a number, the prefix scan has crept back in.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or "," in text:
            return None
        try:
            result = float(text)
        except ValueError:
            head = text.rstrip("%").split()[0] if text.split() else ""
            for i, ch in enumerate(head):
                if ch not in "0123456789.+-":
                    head = head[:i]
                    break
            try:
                result = float(head) if head else None
            except ValueError:
                return None
    else:
        return None
    if result is None or math.isnan(result) or math.isinf(result):
        return None
    return result


class TestNumberParsing(unittest.TestCase):
    """One whole number, plus an optional unit — or ``None``."""

    def test_plain_numbers(self):
        for text, expected in (("12", 12.0), ("12.5", 12.5), ("-3.5", -3.5),
                               ("+4", 4.0), (".5", 0.5), ("5.", 5.0),
                               ("1e3", 1000.0), ("1E-3", 0.001), ("  7  ", 7.0),
                               (7, 7.0), (7.5, 7.5), (True, None)):
            self.assertEqual(_f(text), expected, text)

    def test_unit_suffixes_are_accepted(self):
        """``"12.5km"`` is what the server actually sends; it must parse."""
        for text, expected in (("12.5km", 12.5), ("12.5 km", 12.5), ("10km", 10.0),
                               ("80%", 80.0), ("5 KM", 5.0),
                               ("1.5 kWh/100km", 1.5), ("12.5", 12.5)):
            self.assertEqual(_f(text), expected, text)

    def test_junk_is_refused(self):
        for text in ("", "   ", ".", "-", "+", "km", "--5", "[1]", "{}",
                     "12,5", "1,234.5", "inf", "nan", "-inf", "Infinity",
                     "1e309", "1_000", "0x10", "12xyz", "12 34", "1e", "1e+",
                     "\u0661\u0662\u0663",        # Arabic-Indic digits
                     "\uff11\uff12\uff13",        # full-width digits
                     "12.5\u516c\u91cc"):        # 公里 — a unit nobody pinned
            self.assertIsNone(_f(text), text)

    def test_non_numeric_types_are_refused(self):
        for value in ([], {}, (), set(), b"12", None, object(),
                      float("inf"), float("nan"), 10 ** 400):
            self.assertIsNone(_f(value), repr(value))

    def test_i_truncates_only_what_f_accepted(self):
        self.assertEqual(_i("12.7"), 12)
        self.assertEqual(_i("12.7km"), 12)
        self.assertIsNone(_i("12xyz"))


class TestNumberParsingIsNotAPrefixScan(unittest.TestCase):
    """Each escape case is one a prefix scan would turn into a number."""

    ESCAPES = {
        "0x10": "hexadecimal chopped down to a believable 0.0",
        "12xyz": "junk tail silently dropped",
        "1e": "truncated exponent accepted",
        "12 34": "second number discarded",
        "\u0661\u0662\u0663": "Arabic-Indic digits accepted by float()",
    }

    def test_the_old_parser_invented_a_number_for_every_one(self):
        """A prefix scan turns each of these into a value."""
        for text, why in self.ESCAPES.items():
            self.assertIsNotNone(_prefix_scan(text), why)

    def test_the_old_parser_was_at_least_right_about_units(self):
        """The one behaviour a prefix scan gets right, which :func:`_f` must keep."""
        self.assertEqual(_prefix_scan("12.5km"), _f("12.5km"))
        self.assertEqual(_prefix_scan("80%"), _f("80%"))

    def test_now_every_one_is_refused(self):
        for text, why in self.ESCAPES.items():
            self.assertIsNone(_f(text), why)
            trip = Trip.from_payload({"tripId": 1, "driveDistance": text})
            self.assertIsNone(trip.distance, why)

    def test_the_invented_numbers_are_spelled_out(self):
        """The reference parser's answers, as literals rather than "some number".

        :meth:`test_the_old_parser_invented_a_number_for_every_one` only says
        the reference produced *a* value. Naming the value pins the reference
        too: if someone ever "fixes" :func:`_prefix_scan` so that it agrees
        with :func:`_f`, this goes red before the differential below quietly
        stops comparing anything.
        """
        self.assertEqual(
            {text: _prefix_scan(text) for text in self.ESCAPES},
            {"0x10": 0.0,
             "12xyz": 12.0,
             "1e": 1.0,
             "12 34": 12.0,
             "\u0661\u0662\u0663": 123.0},
        )
        self.assertEqual(
            {text: _f(text) for text in self.ESCAPES},
            {"0x10": None,
             "12xyz": None,
             "1e": None,
             "12 34": None,
             "\u0661\u0662\u0663": None},
        )

    def test_the_units_the_fix_kept_are_pinned_to_literals(self):
        """The differential test above lets the two outputs be each other's
        expected value. Here the number is written down instead, so neither
        implementation can supply it for the other.

        The spaced and compound tails are the interesting ones: the reference
        reaches ``12.5`` in ``"12.5 km"`` by splitting on whitespace, while
        :func:`_f` reaches it by stripping whitespace from the tail before
        comparing it against the closed unit vocabulary.
        """
        for text, expected in (("12.5km", 12.5), ("80%", 80.0),
                               ("12.5 km", 12.5), ("1.5 kWh/100km", 1.5)):
            self.assertEqual(_prefix_scan(text), expected, "old: " + text)
            self.assertEqual(_f(text), expected, "new: " + text)


class TestTimestampUnits(unittest.TestCase):
    """A scaled timestamp is a guess, and the guess is reported."""

    def test_millisecond_epoch_passes_through_untouched(self):
        ts = _ms(1_760_000_000_000)
        self.assertEqual(ts, Timestamp(1_760_000_000_000,
                                       TimestampUnit.MILLISECONDS))

    def test_seconds_are_scaled_and_the_assumption_is_reported(self):
        ts = _ms(1_759_600_000)
        self.assertEqual(ts.ms, 1_759_600_000_000)
        self.assertIs(ts.unit, TimestampUnit.SECONDS_SCALED)

    def test_a_1973_millisecond_value_is_still_scaled_but_says_so(self):
        """99999999999 ms is 1973-03-03, a perfectly good millisecond epoch.

        No rule on magnitude can tell it from a second count, so it is still
        multiplied — into the year 5138. The number no longer arrives as fact:
        ``.unit`` says the reading was assumed.
        """
        ts = _ms(99_999_999_999)
        self.assertEqual(ts.ms, 99_999_999_999_000)
        self.assertIs(ts.unit, TimestampUnit.SECONDS_SCALED)

    def test_the_second_to_millisecond_boundary_is_exactly_ten_to_the_eleven(self):
        """The threshold itself, not just the decades around it.

        ``_ms`` reads anything below 10^11 as seconds. Every timestamp in this
        file is either 1.7e12 or well under 1e11, so nothing else pins this
        threshold: raising it to 1e12 would leave the rest of the suite green.
        Values in [1e11, 1e12) are the years 1973-2001, and they must read as
        milliseconds.
        """
        self.assertIs(_ms(99_999_999_999).unit, TimestampUnit.SECONDS_SCALED)
        self.assertIs(_ms(100_000_000_000).unit, TimestampUnit.MILLISECONDS)
        # 2000-01-01T00:00:00Z, a real millisecond epoch just inside the range.
        new_year = _ms(946_684_800_000)
        self.assertEqual(new_year.ms, 946_684_800_000)
        self.assertIs(new_year.unit, TimestampUnit.MILLISECONDS)
        # 2001-09-09T01:46:40Z, the far end of the range.
        self.assertIs(_ms(1_000_000_000_000 - 1).unit,
                      TimestampUnit.MILLISECONDS)
        # One below the threshold is still a second count, whatever its
        # magnitude looks like — that is the side that has to stay pinned.
        self.assertIs(_ms(99_999_999_999).unit, TimestampUnit.SECONDS_SCALED)
        self.assertEqual(_ms(99_999_999_999).ms, 99_999_999_999_000)

    def test_non_positive_is_not_a_timestamp(self):
        for value in (-5, 0, -1):
            self.assertIsNone(_ms(value), value)

    def test_junk_is_not_a_timestamp(self):
        for value in (None, True, "later", "12xyz", [], {}):
            self.assertIsNone(_ms(value), repr(value))

    def test_trip_reports_the_unit_it_assumed(self):
        trip = Trip.from_payload({"tripId": 1, "startTs": 1_700_000_000})
        self.assertEqual(trip.start_ts_ms, 1_700_000_000_000)
        self.assertIs(trip.start_ts_unit, TimestampUnit.SECONDS_SCALED)
        self.assertIsNone(trip.end_ts_ms)
        self.assertIsNone(trip.end_ts_unit)

    def test_trip_reports_a_native_millisecond_stamp(self):
        trip = Trip.from_payload({"tripId": 1, "startTs": 1_700_000_000_000,
                                  "endTs": 1_700_000_600_000})
        self.assertIs(trip.start_ts_unit, TimestampUnit.MILLISECONDS)
        self.assertIs(trip.end_ts_unit, TimestampUnit.MILLISECONDS)

    def test_every_timestamped_model_reports_its_unit(self):
        state = VehicleState.from_payload({"timer": 1_700_000_000})
        self.assertEqual(state.timer_ms, 1_700_000_000_000)
        self.assertIs(state.timer_unit, TimestampUnit.SECONDS_SCALED)

        overview = DriveOverview.from_payload({"vin": "V",
                                               "ownershipStartTs": 1_700_000_000_000})
        self.assertEqual(overview.ownership_start_ts_ms, 1_700_000_000_000)
        self.assertIs(overview.ownership_start_ts_unit,
                      TimestampUnit.MILLISECONDS)

        charge = ChargingSnapshot.from_payload({"currentStatus": {"ts": 1}})
        self.assertEqual(charge.ts_ms, 1000)
        self.assertIs(charge.ts_unit, TimestampUnit.SECONDS_SCALED)

        section = DriveSection.from_payload({"startTime": 1_700_000_000_000,
                                             "endTime": 0})
        self.assertIs(section.start_unit, TimestampUnit.MILLISECONDS)
        self.assertIsNone(section.end_ms)
        self.assertIsNone(section.end_unit)

    def test_a_rejected_timestamp_leaves_no_unit_to_trust(self):
        """No value means no unit: ``None`` must not read as "milliseconds"."""
        trip = Trip.from_payload({"tripId": 1, "startTs": -5})
        self.assertFalse(trip.is_complete)
        self.assertIsNone(trip.start_ts_unit)

    def test_is_complete_needs_both_ends_not_just_the_start(self):
        """A half-dated trip is not a complete trip.

        The only assertion above feeds a payload where start *and* end are
        missing, which every candidate implementation answers the same way.
        Dropping the ``and`` from ``is_complete`` left the suite green because
        no test ever supplied a start without an end.
        """
        start_only = Trip.from_payload({"tripId": 1, "startTs": 1_700_000_000_000})
        self.assertEqual(start_only.start_ts_ms, 1_700_000_000_000)
        self.assertIsNone(start_only.end_ts_ms)
        self.assertFalse(start_only.is_complete)

        end_only = Trip.from_payload({"tripId": 1, "endTs": 1_700_003_600_000})
        self.assertIsNone(end_only.start_ts_ms)
        self.assertEqual(end_only.end_ts_ms, 1_700_003_600_000)
        self.assertFalse(end_only.is_complete)

        both = Trip.from_payload({"tripId": 1, "startTs": 1_700_000_000_000,
                                  "endTs": 1_700_003_600_000})
        self.assertTrue(both.is_complete)

    def test_durations_are_never_rescaled(self):
        """The heuristic stays out of elapsed times, where it is destructive."""
        trip = Trip.from_payload({"tripId": 1, "tripDuration": 600_000})
        self.assertEqual(trip.duration_ms, 600_000)
        self.assertEqual(trip.duration_seconds, 600.0)
        self.assertEqual(_duration(600_000), 600_000)
        self.assertIsNone(_duration("12xyz"))


class TestWholeNumbersKeepTheirIdentity(unittest.TestCase):
    """``_i`` must not launder an identifier through a float.

    ``_f`` returns a float because that is right for a distance and wrong for
    an id: ``float()`` carries 53 bits of mantissa, so ``9007199254740993`` came
    back as ``...992`` and a 20-digit number came back as a *different*
    number. Either shape -- a JSON number, or the digit string a server may
    send instead -- silently moved the trip to an identity never issued.
    """

    def test_large_integers_survive_as_python_ints(self):
        for value in (2 ** 53 + 1, 2 ** 62, -(2 ** 53 + 1), 0, -1):
            self.assertEqual(_i(value), value, repr(value))

    def test_large_integer_strings_survive_exactly(self):
        for text in ("9007199254740993", "4611686018427387904",
                     "9223372036854775807", "42", " 42 ", "-7", "+9"):
            self.assertEqual(_i(text), int(text.strip()), text)

    def test_the_two_shapes_agree(self):
        for value in (2 ** 53 + 1, 2 ** 62, 12345):
            self.assertEqual(_i(value), _i(str(value)), repr(value))

    def test_what_the_schema_cannot_hold_is_refused(self):
        # Beyond int64: binding one raised OverflowError out of cli.main and
        # took a whole collection run down over one gateway value.
        for value in (2 ** 63, -(2 ** 63) - 1, 10 ** 25):
            self.assertIsNone(_i(value), repr(value))
        for text in ("9223372036854775808", "-9223372036854775809",
                     "99999999999999999999"):
            self.assertIsNone(_i(text), text)

    def test_the_existing_validation_rules_still_apply(self):
        for text in ("12,5", "12xyz", "1_000", "", "inf", "nan",
                     "\u0661\u0662", "12 34"):
            self.assertIsNone(_i(text), text)

    def test_a_point_or_an_exponent_still_truncates(self):
        # Long-standing contract, and the one place the float path is right:
        # there the value genuinely is approximate.
        self.assertEqual(_i("12.7"), 12)
        self.assertEqual(_i("12.7km"), 12)
        self.assertEqual(_i("1e3"), 1000)
        self.assertEqual(_i(7.5), 7)

    def test_a_trip_id_arriving_as_a_string_keeps_its_value(self):
        trip = Trip.from_payload({"tripId": "9007199254740993",
                                  "startTs": 1_700_000_000_000})
        self.assertEqual(trip.trip_id, 9007199254740993)


class TestTextParsing(unittest.TestCase):
    def test_containers_are_not_python_reprs(self):
        for value in ({"lat": 1.0, "lng": 2.0}, ["家", "公司"], ("a",),
                      {"a", "b"}, frozenset(["a"]), b"\x00", bytearray(b"x"),
                      object()):
            self.assertIsNone(_s(value), repr(value))

    def test_trip_location_objects_leave_the_column_empty(self):
        """``startLocation`` is a ``LocationModel`` on the wire.

        Unconverted, it would land in ``trips.start_location`` as ``"{'lat': 1.0}"``:
        a populated TEXT cell holding nothing a consumer can read.
        """
        location = {"gpsLocationLat": 22.5, "gpsLocationLong": 113.9}
        trip = Trip.from_payload({"tripId": 1, "startLocation": location,
                                  "endLocation": ["x"]})
        self.assertIsNone(trip.start_location)
        self.assertIsNone(trip.end_location)
        self.assertEqual(trip.raw["startLocation"], location)

    def test_text_and_scalars_still_render(self):
        self.assertEqual(_s("家"), "家")
        self.assertEqual(_s("12.5km"), "12.5km")
        self.assertEqual(_s(12345), "12345")
        self.assertEqual(_s(1.5), "1.5")
        self.assertIsNone(_s(None))

    def test_booleans_are_not_numbers(self):
        self.assertIsNone(_f(True))
        self.assertEqual(_b("yes"), True)
        self.assertIsNone(_b("maybe"))


class TestFromPayloadIsTotal(unittest.TestCase):
    """Junk in, ``None`` fields out — never an exception, never a guess."""

    def test_a_payload_of_pure_junk(self):
        trip = Trip.from_payload({
            "tripId": "1e", "startTs": -5, "endTs": "0x10",
            "tripDuration": "12xyz", "startLocation": {"lat": 1.0},
            "driveDistance": "12 34", "driveMileage": "\u0661\u0662\u0663",
            "avgSpeed": [], "adDistance": 12.5,
            "trackDetail": {"trackPoints": "not a list"},
        })
        self.assertIsNone(trip.trip_id)
        self.assertIsNone(trip.start_ts_ms)
        self.assertIsNone(trip.end_ts_ms)
        self.assertIsNone(trip.duration_ms)
        self.assertIsNone(trip.start_location)
        # The raw string is kept verbatim — that is what makes refusing the
        # parse free: the unparsed value is still recoverable from ``raw``.
        self.assertEqual(trip.drive_distance_raw, "12 34")
        self.assertIsNone(trip.drive_mileage)
        self.assertIsNone(trip.avg_speed)
        self.assertIsNone(trip.distance)
        self.assertEqual(trip.track_points, [])
        # The one number that really was a number is still read: refusing the
        # junk beside it costs nothing.
        self.assertEqual(trip.ad_distance_raw, "12.5")
        self.assertEqual(trip.assisted_distance, 12.5)

    def test_a_vehicle_and_a_snapshot_of_junk(self):
        vehicle = Vehicle.from_payload({"vin": {"x": 1}, "totalMileage": "12xyz",
                                        "plateNo": ["粤B"], "relationType": True})
        self.assertEqual(vehicle.vin, "")
        self.assertIsNone(vehicle.total_mileage)
        self.assertIsNone(vehicle.plate_no)
        self.assertIsNone(vehicle.relation_type)

        snapshot = ChargingSnapshot.from_payload(
            {"isCharging": "maybe", "currentStatus": {"soc": "12 34", "ts": -1},
             "chargeProcess": {"soc": ["80%", "12xyz", 50]}})
        self.assertIsNone(snapshot.is_charging)
        self.assertIsNone(snapshot.soc)
        self.assertIsNone(snapshot.ts_ms)
        self.assertIsNone(snapshot.ts_unit)
        self.assertEqual(snapshot.soc_curve, [80.0, 50.0])


def _classes_with_from_payload():
    """Every model that parses a payload of its own.

    Discovered rather than written down, so a model added to the module later
    cannot join unnoticed: the inventory test below fails until it is covered
    by these tables too.
    """
    found = []
    for name in dir(models):
        obj = getattr(models, name)
        if not isinstance(obj, type):
            continue
        if isinstance(inspect.getattr_static(obj, "from_payload", None),
                      classmethod):
            found.append(obj)
    return sorted(found, key=lambda cls: cls.__name__)


_FROM_PAYLOAD_CLASSES = _classes_with_from_payload()

#: What a payload that is *not* a mapping must produce, field by field.
#:
#: The two entries that are ``""`` and not ``None`` are the only fields the
#: models declare as a bare ``str``: a VIN has no "unknown" spelling that
#: survives the schema, so absence is an empty string there. Everything
#: declared ``Optional`` is ``None`` — "not known", which is a different
#: claim from "known to be empty".
_EMPTY_FIELDS = {
    Vehicle: {
        "vin": "",
        "vehicle_type_code": "",
        "vehicle_type_name": None,
        "plate_no": None,
        "total_mileage": None,
        "relation_type": None,
        "support_nfc": None,
    },
    VehicleState: {
        "total_mileage": None,
        "available_distance": None,
        "range_type": None,
        "battery_soc": None,
        "battery_keep_warm_status": None,
        "fast_charge_port_status": None,
        "slow_charge_port_status": None,
        "driver_door_lock_st": None,
        "trunk_ajar_st": None,
        "trunk_ajar_st_new": None,
        "temp_lock_st": None,
        "leave_car_keep_power": None,
        "front_left_window": None,
        "front_right_window": None,
        "rear_left_window": None,
        "rear_right_window": None,
        "hvac_on": None,
        "sentinel_mode_sensitivity": None,
        "sentinel_mode_video_enable": None,
        "latitude": None,
        "longitude": None,
        "timer_ms": None,
        "timer_unit": None,
    },
    Trip: {
        "trip_id": None,
        "start_ts_ms": None,
        "end_ts_ms": None,
        "start_ts_unit": None,
        "end_ts_unit": None,
        "duration_ms": None,
        "start_location": None,
        "end_location": None,
        "drive_distance_raw": None,
        "ad_distance_raw": None,
        "drive_mileage": None,
        "ad_mileage": None,
        "ngp_mileage": None,
        "hngp_mileage": None,
        "cngp_mileage": None,
        "acc_lcc_mileage": None,
        "avg_speed": None,
        "max_speed": None,
        "avg_energy_power_by_distance": None,
        "track_points": [],
    },
    DriveOverview: {
        "vin": "",
        "total_odometer": None,
        "total_ad_mileage": None,
        "ownership_start_ts_ms": None,
        "ownership_start_ts_unit": None,
    },
    ChargingSnapshot: {
        "is_charging": None,
        "soc": None,
        "current": None,
        "voltage": None,
        "power": None,
        "available_remaining_distance": None,
        "ts_ms": None,
        "ts_unit": None,
        "time_to_complete_minutes": None,
        "soc_curve": [],
        "power_curve": [],
        "current_curve": [],
        "voltage_curve": [],
    },
    ConsumptionSlice: {
        "type": None,
        "value": None,
    },
    EnergyReport: {
        "total_consumption": None,
        "drive_total_consumption": None,
        "parking_total_consumption": None,
        "recycled_energy": None,
        "drive_this_cycle": [],
        "drive_last_cycle": [],
        "parking_this_cycle": [],
        "parking_last_cycle": [],
    },
    DriveSection: {
        "start_ms": None,
        "end_ms": None,
        "start_unit": None,
        "end_unit": None,
        "drive_mileage": None,
        "drive_energy_consumption": None,
        "avg_drive_power": None,
    },
}

#: What a *section* that is not a mapping must produce: the same empty fields,
#: with the junk still sitting in ``raw`` where it can be re-read.
#:
#: One pair per ``_section`` call site in the module, so no nested block is
#: left unguarded: a state reads six, a trip one, a charging record two.
_SECTION_CALL_SITES = (
    (VehicleState, "odometer"),
    (VehicleState, "charge"),
    (VehicleState, "door"),
    (VehicleState, "window"),
    (VehicleState, "hvac"),
    (VehicleState, "ext"),
    (VehicleState, "location"),
    (VehicleState, "gps"),
    (Trip, "trackDetail"),
    (ChargingSnapshot, "currentStatus"),
    (ChargingSnapshot, "chargeProcess"),
)

#: Junk that is neither a mapping nor falsy, which is the only kind that
#: ``dict(x or {})`` gets wrong in a way a caller can act on.
_JUNK_PAYLOADS = (
    ("empty string", ""),
    ("one-character string", "x"),
    ("two-character string", "ab"),
    ("word string", "junk"),
    ("stringified json body", '{"vin": "LIV00000000000000"}'),
    ("long string", "junk" * 500),
    ("zero", 0),
    ("positive int", 5),
    ("negative int", -7),
    ("huge int", 10 ** 400),
    ("positive float", 3.14),
    ("negative float", -0.5),
    ("nan float", float("nan")),
    ("empty bytes", b""),
    ("bytes", b"junk"),
    ("two-character bytes", b"ab"),
    ("bytearray", bytearray(b"junk")),
    ("empty list", []),
    ("list of strings", ["ab", "cd"]),
    ("list of pairs", [("vin", "LIV00000000000000")]),
    ("empty tuple", ()),
    ("tuple of pairs", (("vin", "LIV00000000000000"),)),
    ("empty set", set()),
    ("set of ints", {1, 2}),
    ("set of pairs", {("vin", "LIV00000000000000")}),
    ("empty frozenset", frozenset()),
    ("frozenset of pairs", frozenset({("vin", "LIV00000000000000")})),
    ("false", False),
    ("true", True),
    ("none", None),
    ("opaque object", object()),
)

#: ``_section`` call sites paired with the key/value pairs a *naive* guard
#: would have accepted as a mapping, the field that would then have read a
#: value, and the value it would have read.
#:
#: Every entry is a *silent* miss rather than a crash — the body was never an
#: object, and a naive guard would produce a number from it anyway. Those are the
#: entries worth a test: an exception would at least have been noticed.
_SECTION_PAIR_ESCAPES = (
    (VehicleState, "odometer", "total_mileage",
     [("total_mileage", 12345.6)], 12345.6),
    (VehicleState, "charge", "battery_soc", [("battery_soc", 80)], 80.0),
    (VehicleState, "door", "driver_door_lock_st",
     [("driver_door_lock_st", 1)], 1),
    (VehicleState, "window", "front_left_window",
     [("front_left_window_position", 1)], 1),
    (VehicleState, "hvac", "hvac_on", [("hvac_on", 1)], 1),
    (VehicleState, "ext", "sentinel_mode_sensitivity",
     [("sentinel_mode_sensitivity", 3)], 3),
    (Trip, "trackDetail", "track_points",
     [("trackPoints", [{"lat": 22.5, "lng": 113.9}])],
     [{"lat": 22.5, "lng": 113.9}]),
    (ChargingSnapshot, "currentStatus", "soc", [("soc", 80)], 80.0),
    (ChargingSnapshot, "chargeProcess", "soc_curve",
     [("soc", ["80%", 70])], [80.0, 70.0]),
)


class TestFromPayloadAcceptsNonMappingPayloads(unittest.TestCase):
    """A body that is not a mapping is junk at the *entry*, not just inside.

    :class:`TestFromPayloadIsTotal` only ever passes dicts, so nothing held
    the entry guard. ``dict(payload or {})`` handles ``None`` and every other
    *falsy* junk and misses the rest: ``"junk"`` and ``["a", "b"]`` raise
    ``ValueError``, an int or float or ``object()`` raises ``TypeError``, and
    a list or tuple or set of key/value pairs parses into a plausible object
    out of a payload that was never one — the failure this module exists to
    rule out, arriving through the front door.
    """

    def assertTotal(self, cls, obj, expected_raw, label):
        """Every field is exactly ``_EMPTY_FIELDS[cls]``, ``raw`` verbatim."""
        declared = {f.name for f in fields(cls)}
        covered = set(_EMPTY_FIELDS[cls])
        if "raw" in declared:
            covered.add("raw")
        self.assertEqual(covered, declared,
                         "%s: fields not covered for %s" % (cls.__name__, label))
        for name in sorted(_EMPTY_FIELDS[cls]):
            expected = _EMPTY_FIELDS[cls][name]
            actual = getattr(obj, name)
            where = "%s from %s: field %r" % (cls.__name__, label, name)
            if expected is None:
                self.assertIsNone(actual, where)
            elif isinstance(expected, bool):
                self.assertIs(actual, expected, where)
            elif isinstance(expected, list):
                self.assertIsInstance(actual, list, where)
                self.assertEqual(actual, expected, where)
            else:
                self.assertEqual(actual, expected, where)
        if "raw" in declared:
            self.assertEqual(obj.raw, expected_raw,
                             "%s from %s: raw" % (cls.__name__, label))

    def parse(self, cls, payload, label):
        """``from_payload`` is total: it returns, it never raises."""
        try:
            return cls.from_payload(payload)
        except Exception as exc:  # noqa: BLE001 — the point is that it happens
            self.fail("%s.from_payload(%s) raised %s(%s) instead of returning "
                      "empty fields"
                      % (cls.__name__, label, type(exc).__name__, exc))

    def test_every_model_refuses_every_non_mapping_body(self):
        for cls in _FROM_PAYLOAD_CLASSES:
            for label, payload in _JUNK_PAYLOADS:
                with self.subTest(model=cls.__name__, junk=label):
                    obj = self.parse(cls, payload, label)
                    self.assertTotal(cls, obj, {}, label)

    def test_the_result_is_the_object_an_empty_dict_produces(self):
        """The module docstring's exact claim, for every model and every junk.

        Not redundant with the field table above: this is what makes "the same
        object a ``{}`` produces" a single checked statement rather than a
        reading of twenty-odd ``None`` expectations, and it keeps holding if a
        field is added later.
        """
        for cls in _FROM_PAYLOAD_CLASSES:
            expected = cls.from_payload({})
            for label, payload in _JUNK_PAYLOADS:
                with self.subTest(model=cls.__name__, junk=label):
                    self.assertEqual(self.parse(cls, payload, label), expected,
                                     "%s.from_payload(%s) differs from "
                                     "from_payload({})" % (cls.__name__, label))

    def test_the_old_guard_would_have_turned_pairs_into_a_mapping(self):
        """Pins the shape of the failure, not only the fix.

        ``dict(x or {})`` accepts any iterable of key/value pairs, so
        ``[("vin", ...)]`` parses into a ``Vehicle`` that claims a VIN nobody
        sent. A silent wrong answer, not a crash — which is why the
        assertions above cannot be satisfied by "it raises somewhere".
        """
        pairs = [("vin", "LIV00000000000000"), ("totalMileage", 12345.6)]
        self.assertEqual(dict(pairs or {}),
                         {"vin": "LIV00000000000000", "totalMileage": 12345.6})
        self.assertEqual(Vehicle.from_payload(pairs).vin, "")
        self.assertIsNone(Vehicle.from_payload(pairs).total_mileage)
        self.assertEqual(Vehicle.from_payload(pairs).raw, {})

    def test_a_mapping_that_is_not_a_dict_is_still_a_payload(self):
        """``_mapping`` accepts the ``Mapping`` protocol, not just ``dict``."""
        payload = MappingProxyType({"vin": "LIV00000000000000",
                                    "totalMileage": 12345.6})
        self.assertNotIsInstance(payload, dict)
        vehicle = Vehicle.from_payload(payload)
        self.assertEqual(vehicle.vin, "LIV00000000000000")
        self.assertEqual(vehicle.total_mileage, 12345.6)


class TestFromPayloadAcceptsJunkNestedBlocks(unittest.TestCase):
    """A nested block is junk on the same untrustworthy wire as the body.

    The entry guard says nothing about the six blocks inside a state, so
    ``p.get("odometer") or {}`` stood alone — and ``or {}`` only covers the
    *falsy* half. ``{"odometer": "junk"}`` reached ``str.get`` and raised
    ``AttributeError`` from the middle of an otherwise total function.
    """

    def assertEmpty(self, cls, obj, expected_raw, label):
        for name in sorted(_EMPTY_FIELDS[cls]):
            expected = _EMPTY_FIELDS[cls][name]
            actual = getattr(obj, name)
            where = "%s from %s: field %r" % (cls.__name__, label, name)
            if expected is None:
                self.assertIsNone(actual, where)
            elif isinstance(expected, bool):
                self.assertIs(actual, expected, where)
            elif isinstance(expected, list):
                self.assertIsInstance(actual, list, where)
                self.assertEqual(actual, expected, where)
            else:
                self.assertEqual(actual, expected, where)
        self.assertEqual(obj.raw, expected_raw,
                         "%s from %s: raw" % (cls.__name__, label))

    def test_every_section_of_every_model_refuses_every_junk_block(self):
        for cls, key in _SECTION_CALL_SITES:
            for label, junk in _JUNK_PAYLOADS:
                with self.subTest(model=cls.__name__, section=key, junk=label):
                    try:
                        obj = cls.from_payload({key: junk})
                    except Exception as exc:  # noqa: BLE001 — the point
                        self.fail("%s.from_payload({%r: %s}) raised %s(%s) "
                                  "instead of returning empty fields"
                                  % (cls.__name__, key, label,
                                     type(exc).__name__, exc))
                    self.assertEmpty(cls, obj, {key: junk}, "%r: %s" % (key, label))

    def test_the_named_shapes_from_the_bug_report(self):
        state = VehicleState.from_payload({"odometer": "junk"})
        self.assertIsNone(state.total_mileage)
        self.assertIsNone(state.available_distance)
        self.assertIsNone(state.range_type)
        self.assertEqual(state.raw, {"odometer": "junk"})

        trip = Trip.from_payload({"trackDetail": "junk"})
        self.assertEqual(trip.track_points, [])
        self.assertIsNone(trip.distance)
        self.assertEqual(trip.raw, {"trackDetail": "junk"})

        charge = ChargingSnapshot.from_payload({"currentStatus": "junk",
                                                "chargeProcess": 5})
        self.assertIsNone(charge.soc)
        self.assertIsNone(charge.ts_ms)
        self.assertIsNone(charge.ts_unit)
        self.assertEqual(charge.soc_curve, [])
        self.assertFalse(charge.has_curve)
        self.assertEqual(charge.raw, {"currentStatus": "junk", "chargeProcess": 5})

    def test_the_old_guard_would_have_read_a_pair_sequence_as_a_block(self):
        """Pins the silent failure for every ``_section`` site.

        ``dict(value or {})`` accepts any iterable of key/value pairs, so
        ``{"odometer": [("total_mileage", 12345.6)]}`` would produce a state whose
        odometer reads 12345.6 km from a body that was never an object. Nothing
        raised — the run would simply record a distance nobody sent, which is the
        one failure mode a collector cannot notice.
        """
        for (cls, key, field_name, pairs,
             would_have_been) in _SECTION_PAIR_ESCAPES:
            with self.subTest(model=cls.__name__, section=key):
                # A naive guard builds exactly this mapping.
                self.assertEqual(dict(pairs or {}), dict(pairs))
                empty = _EMPTY_FIELDS[cls][field_name]
                self.assertEqual(getattr(cls.from_payload({}), field_name), empty)
                obj = cls.from_payload({key: pairs})
                self.assertEqual(obj.raw, {key: pairs})
                self.assertEqual(getattr(obj, field_name), empty,
                                 "%s from %s=%r: field %r read %r"
                                 % (cls.__name__, key, pairs, field_name,
                                    getattr(obj, field_name)))
                self.assertNotEqual(getattr(obj, field_name), would_have_been,
                                    "%s accepted a pair sequence as a block"
                                    % (cls.__name__,))

    def test_junk_in_one_block_does_not_poison_its_neighbours(self):
        """Refusing is surgical: the valid blocks beside it still parse."""
        state = VehicleState.from_payload({
            "odometer": "junk",
            "charge": {"battery_soc": 80},
            "timer": 1_700_000_000_000,
        })
        self.assertIsNone(state.total_mileage)
        self.assertEqual(state.battery_soc, 80.0)
        self.assertEqual(state.timer_ms, 1_700_000_000_000)
        self.assertIs(state.timer_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(state.raw["odometer"], "junk")



class TestWellFormedPayloadsStillParse(unittest.TestCase):
    """The control: good payloads are read, and read to exact values.

    Without this, "every field is ``None`` for every payload" would satisfy
    the totality tests above. These spell out the values a real response
    produces, so a parser that refuses everything passes nothing here.
    """

    def test_a_vehicle_entry(self):
        vehicle = Vehicle.from_payload({
            "vin": "LIV00000000000000", "vehicleTypeCode": "A01",
            "vehicleTypeName": "小鹏 G6", "plateNo": "TEST-PLATE-0001",
            "totalMileage": 12345.6, "relationType": 1, "supportNFC": True,
        })
        self.assertEqual(vehicle.vin, "LIV00000000000000")
        self.assertEqual(vehicle.vehicle_type_code, "A01")
        self.assertEqual(vehicle.vehicle_type_name, "小鹏 G6")
        self.assertEqual(vehicle.plate_no, "TEST-PLATE-0001")
        self.assertEqual(vehicle.total_mileage, 12345.6)
        self.assertEqual(vehicle.relation_type, 1)
        self.assertIs(vehicle.support_nfc, True)
        self.assertTrue(vehicle.is_owner)
        self.assertEqual(vehicle.raw["vin"], "LIV00000000000000")

    def test_a_vehicle_state_with_every_block_present(self):
        state = VehicleState.from_payload({
            "odometer": {"total_mileage": 12345.6,
                         "avalible_driving_distance": "320.5km",
                         "range_type": 2},
            "charge": {"battery_soc": 80, "battery_keep_warm_status": 1,
                       "fast_charge_port_status": 1,
                       "slow_charge_port_status": 0},
            "door": {"driver_door_lock_st": 1, "trunk_ajar_st": 0,
                     "trunk_ajar_st_new": 0, "temp_lock_st": 0,
                     "leave_car_keep_power": 1},
            "window": {"front_left_window_position": 1,
                       "front_right_window_position": 0,
                       "rear_left_window_position": 0,
                       "rear_right_window_position": 1},
            "hvac": {"hvac_on": 1},
            "ext": {"sentinel_mode_sensitivity": 3,
                    "sentinel_mode_video_enable": 1},
            "timer": 1_700_000_000_000,
        })
        self.assertEqual(state.total_mileage, 12345.6)
        self.assertEqual(state.available_distance, 320.5)
        self.assertEqual(state.range_type, 2)
        self.assertEqual(state.battery_soc, 80.0)
        self.assertEqual(state.battery_keep_warm_status, 1)
        self.assertEqual(state.fast_charge_port_status, 1)
        self.assertEqual(state.slow_charge_port_status, 0)
        self.assertEqual(state.driver_door_lock_st, 1)
        self.assertEqual(state.trunk_ajar_st, 0)
        self.assertEqual(state.trunk_ajar_st_new, 0)
        self.assertEqual(state.temp_lock_st, 0)
        self.assertEqual(state.leave_car_keep_power, 1)
        self.assertEqual(state.front_left_window, 1)
        self.assertEqual(state.front_right_window, 0)
        self.assertEqual(state.rear_left_window, 0)
        self.assertEqual(state.rear_right_window, 1)
        self.assertEqual(state.hvac_on, 1)
        self.assertEqual(state.sentinel_mode_sensitivity, 3)
        self.assertEqual(state.sentinel_mode_video_enable, 1)
        self.assertEqual(state.timer_ms, 1_700_000_000_000)
        self.assertIs(state.timer_unit, TimestampUnit.MILLISECONDS)
        self.assertTrue(state.is_charging)
        self.assertIs(state.is_locked, True)

    def test_a_trip_row(self):
        trip = Trip.from_payload({
            "tripId": 987654,
            "startTs": 1_700_000_000_000,
            "endTs": 1_700_003_600_000,
            "tripDuration": 600000,
            "startLocation": "家",
            "endLocation": "公司",
            "driveDistance": "12.5km",
            "adDistance": "2.25km",
            "driveMileage": 12.5, "adMileage": 2.25, "ngpMileage": 5.0,
            "hngpMileage": 0, "cngpMileage": 3.5, "accLccMileage": 4.0,
            "avgSpeed": "60km/h", "maxSpeed": "88.5km/h",
            "avgEnergyPowerByDistance": "0.18kWh/100km",
            "trackDetail": {"trackPoints": [
                {"lat": 22.5, "lng": 113.9},
                {"lat": 22.6, "lng": 114.0},
                "not a point",
            ]},
        })
        self.assertEqual(trip.trip_id, 987654)
        self.assertEqual(trip.start_ts_ms, 1_700_000_000_000)
        self.assertIs(trip.start_ts_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(trip.end_ts_ms, 1_700_003_600_000)
        self.assertIs(trip.end_ts_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(trip.duration_ms, 600000)
        self.assertEqual(trip.duration_seconds, 600.0)
        self.assertEqual(trip.start_location, "家")
        self.assertEqual(trip.end_location, "公司")
        self.assertEqual(trip.drive_distance_raw, "12.5km")
        self.assertEqual(trip.ad_distance_raw, "2.25km")
        self.assertEqual(trip.drive_mileage, 12.5)
        self.assertEqual(trip.ad_mileage, 2.25)
        self.assertEqual(trip.ngp_mileage, 5.0)
        self.assertEqual(trip.hngp_mileage, 0.0)
        self.assertEqual(trip.cngp_mileage, 3.5)
        self.assertEqual(trip.acc_lcc_mileage, 4.0)
        self.assertEqual(trip.avg_speed, 60.0)
        self.assertEqual(trip.max_speed, 88.5)
        self.assertEqual(trip.avg_energy_power_by_distance, 0.18)
        self.assertEqual(trip.track_points,
                         [{"lat": 22.5, "lng": 113.9},
                          {"lat": 22.6, "lng": 114.0}])
        self.assertEqual(trip.distance, 12.5)
        self.assertEqual(trip.assisted_distance, 2.25)
        self.assertTrue(trip.is_complete)

    def test_a_drive_overview(self):
        overview = DriveOverview.from_payload({
            "vin": "LIV00000000000000",
            "totalOdometer": 12345.6,
            "totalAdMileage": 430.25,
            "ownershipStartTs": 1_690_000_000_000,
        })
        self.assertEqual(overview.vin, "LIV00000000000000")
        self.assertEqual(overview.total_odometer, 12345.6)
        self.assertEqual(overview.total_ad_mileage, 430.25)
        self.assertEqual(overview.ownership_start_ts_ms, 1_690_000_000_000)
        self.assertIs(overview.ownership_start_ts_unit,
                      TimestampUnit.MILLISECONDS)

    def test_a_charging_snapshot(self):
        charge = ChargingSnapshot.from_payload({
            "isCharging": True,
            "currentStatus": {"soc": 80, "current": 16.5, "voltage": 350.0,
                              "power": 5.8,
                              "availableRemainingDistance": "210.5km",
                              "ts": 1_700_000_000_000},
            "chargeProcess": {"soc": ["80%", 78, "12xyz"],
                              "power": [120.0, "118w"],
                              "current": [16.5, 15.0],
                              "voltage": [350.0, 348.0]},
            "timeToCompleteCharge": 35,
        })
        self.assertIs(charge.is_charging, True)
        self.assertEqual(charge.soc, 80.0)
        self.assertEqual(charge.current, 16.5)
        self.assertEqual(charge.voltage, 350.0)
        self.assertEqual(charge.power, 5.8)
        self.assertEqual(charge.available_remaining_distance, 210.5)
        self.assertEqual(charge.ts_ms, 1_700_000_000_000)
        self.assertIs(charge.ts_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(charge.time_to_complete_minutes, 35)
        self.assertEqual(charge.soc_curve, [80.0, 78.0])
        self.assertEqual(charge.power_curve, [120.0, 118.0])
        self.assertEqual(charge.current_curve, [16.5, 15.0])
        self.assertEqual(charge.voltage_curve, [350.0, 348.0])
        self.assertTrue(charge.has_curve)

    def test_a_drive_section(self):
        section = DriveSection.from_payload({
            "startTime": 1_700_000_000_000,
            "endTime": 1_700_003_600_000,
            "driveMileage": 42.5,
            "driveEnergyConsumption": 3.25,
            "avgDrivePower": 8.75,
        })
        self.assertEqual(section.start_ms, 1_700_000_000_000)
        self.assertIs(section.start_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(section.end_ms, 1_700_003_600_000)
        self.assertIs(section.end_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(section.drive_mileage, 42.5)
        self.assertEqual(section.drive_energy_consumption, 3.25)
        self.assertEqual(section.avg_drive_power, 8.75)

    def test_an_energy_report_and_its_slices(self):
        report = EnergyReport.from_payload({
            "totalConsumption": 42.5,
            "driveTotalConsumption": 30.25,
            "parkingTotalConsumption": 12.25,
            "recycledEnergy": 5.5,
            "driveConsumptionThisCycle": [{"type": "drive", "value": 20.5},
                                          "junk"],
            "driveConsumptionLastCycle": [{"type": "drive", "value": 9.75}],
            "parkingConsumptionThisCycle": [{"type": "parking", "value": 8.0}],
            "parkingConsumptionLastCycle": [{"type": "parking", "value": 4.25}],
        })
        self.assertEqual(report.total_consumption, 42.5)
        self.assertEqual(report.drive_total_consumption, 30.25)
        self.assertEqual(report.parking_total_consumption, 12.25)
        self.assertEqual(report.recycled_energy, 5.5)
        self.assertEqual(report.drive_this_cycle,
                         [ConsumptionSlice(type="drive", value=20.5)])
        self.assertEqual(report.drive_last_cycle,
                         [ConsumptionSlice(type="drive", value=9.75)])
        self.assertEqual(report.parking_this_cycle,
                         [ConsumptionSlice(type="parking", value=8.0)])
        self.assertEqual(report.parking_last_cycle,
                         [ConsumptionSlice(type="parking", value=4.25)])

    def test_a_consumption_slice(self):
        slice_ = ConsumptionSlice.from_payload({"type": "drive",
                                                "value": "12.5km"})
        self.assertEqual(slice_.type, "drive")
        self.assertEqual(slice_.value, 12.5)

    def test_raw_is_a_copy_so_a_later_mutation_cannot_reach_the_row(self):
        """``raw`` is the payload retained *verbatim* — not aliased to it."""
        payload = {"vin": "LIV00000000000000", "totalMileage": 12345.6}
        vehicle = Vehicle.from_payload(payload)
        self.assertEqual(vehicle.raw, payload)
        self.assertIsNot(vehicle.raw, payload)
        payload["totalMileage"] = 0
        payload["vin"] = "TAMPERED"
        self.assertEqual(vehicle.total_mileage, 12345.6)
        self.assertEqual(vehicle.raw["vin"], "LIV00000000000000")


class TestTotalityTablesCoverEveryModel(unittest.TestCase):
    """The tables above must not fall behind the module they describe."""

    def test_the_inventory_is_exactly_what_is_pinned(self):
        self.assertEqual(
            sorted(cls.__name__ for cls in _FROM_PAYLOAD_CLASSES),
            ["ChargingSnapshot", "ConsumptionSlice", "DriveOverview",
             "DriveSection", "EnergyReport", "Trip", "Vehicle", "VehicleState"],
        )

    def test_every_inventory_class_has_an_empty_table(self):
        self.assertEqual(
            sorted(cls.__name__ for cls in _EMPTY_FIELDS),
            sorted(cls.__name__ for cls in _FROM_PAYLOAD_CLASSES),
        )

    def test_every_section_call_site_names_a_model_and_a_key(self):
        for cls, key in _SECTION_CALL_SITES:
            self.assertIn(cls, _EMPTY_FIELDS, cls.__name__)
            self.assertTrue(key, cls.__name__)
            self.assertNotIn(key, _EMPTY_FIELDS[cls],
                             "%s: %s is a field, not a section key"
                             % (cls.__name__, key))


if __name__ == "__main__":
    unittest.main()