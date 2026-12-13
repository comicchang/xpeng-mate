"""Tests for the single-file HTML report.

:func:`xpengmate.webreport.render_html` is the module's only public entry
point, so these tests drive the whole document rather than poking at the
private helpers: the contract is "these bytes come out, and they are honest".

Three properties are worth a regression test each.

**Nothing escapes.** The report is opened from a ``file://`` URL on an intranet
box, and every plate, model name and poll message it prints came from a server
that was never authenticated as trusted. A single unescaped ``<`` turns a
telemetry page into a script vector.

**Every rendered timestamp is a plausible date.** ``vehicle_states`` and
``charging_sessions`` store this collector's own clock in *seconds* while
``trips`` stores the server's in *milliseconds*. Getting that backwards does
not raise — it slides an axis into the year 56000, or empties a window filter
and makes a fully populated database look like it was never collected.

**No number is invented.** ``stats`` returns ``None`` wherever it cannot compute
honestly and this module renders that as a dash or a ``暂无数据`` marker. A
future change that pads the gaps with ``0`` would rewrite "the server never
said" as "the car used no energy", which is precisely the confusion the page
exists to prevent.
"""

import os
import re
import tempfile
import time
import unittest

from xpengmate.errors import ConfigurationError
from xpengmate.export import UNIT_S, iso_utc
from xpengmate.models import (
    EnergyReport,
    Trip,
    Vehicle,
    VehicleState,
)
from xpengmate.stats import UNKNOWN_UNIT
from xpengmate.storage import Database
from xpengmate.webreport import _fmt_sec, render_html

VIN = "LPTestingVIN0000001"

#: Every date the page prints has to look like a date a car could have driven.
#: A 4-or-more-digit year also catches the classic unit bug, which lands in the
#: year 56000 — a 4-digit-anchored regex would silently skip it.
DATE = re.compile(r"(?<!\d)(\d{4,})-(\d{2})-(\d{2})(?!\d)")

#: The schema's own day length, reused so the ages seeded below cannot drift
#: away from the window arithmetic they are meant to land outside of.
DAY_S = 86_400

#: A pinned instant — 2026-03-15T09:26:53Z. The scale-sensitive tests below
#: seed from a literal instead of ``time.time()`` so that their expected
#: output is a literal too: a page reading the wrong epoch scale then misses
#: the assertion rather than quietly agreeing with itself about a moving
#: target. Any clock reading 2026-03-16 or later keeps the instant more than
#: a day back, which is what keeps the one-day window these tests ask for
#: genuinely empty.
FIXED_S = 1_773_566_813
FIXED_CLOCK = "2026-03-15 09:26:53"

#: The one sentence of ``_window_fallback_note`` that carries a rendered
#: timestamp. Scoping the match to that sentence lets a test hold the *note*
#: to an expected value: the same instant is also printed by the trip table
#: and the odometer tile, so a document-wide ``assertIn`` keeps passing after
#: the note alone breaks.
FALLBACK_STAMP = re.compile(r"该车最新的状态快照采于 (.*?) UTC")

#: ``_bar_chart``'s hover tooltip, ``"<category label> · <value>"``. This is
#: where ``_session_label``'s ``%m-%d`` output is observable without pinning a
#: test to the chart's pixel geometry.
BAR_TIP = re.compile(r'<rect class="bar"[^>]*><title>([^<]+) · ')


def _db(name="webreport.db"):
    return Database(os.path.join(tempfile.mkdtemp(), name))


def _vehicle(vin=VIN, **kwargs):
    payload = {"vin": vin, "vehicleTypeName": "G6 580", "totalMileage": 12345.6}
    payload.update(kwargs)
    return Vehicle.from_payload(payload)


def _state(total_mileage=None, soc=None, distance=None, range_type=None,
           charging=0):
    return VehicleState.from_payload({
        "odometer": {"total_mileage": total_mileage,
                     "avalible_driving_distance": distance,
                     "range_type": range_type},
        "charge": {"battery_soc": soc, "fast_charge_port_status": charging},
        "door": {"driver_door_lock_st": 1},
        "hvac": {"hvac_on": 0},
    })


def _trip(trip_id, start_ms, distance, energy):
    return Trip.from_payload({
        "tripId": trip_id, "startTs": start_ms, "endTs": start_ms + 1_800_000,
        "tripDuration": 1_800_000, "driveMileage": distance,
        "avgSpeed": 42.0, "maxSpeed": 88.0,
        "avgEnergyPowerByDistance": energy,
        "accLccMileage": 1.5, "adMileage": 3.0,
        "startLocation": "家", "endLocation": "公司",
    })


def _seed_full(db, vin=VIN, *, now_s=None):
    """A vehicle with trips, snapshots, a charge and an energy report.

    The trips straddle three UTC days on purpose: ``efficiency_trend`` buckets
    by day, so trips in a single day collapse into one bucket and the trend
    chart legitimately has nothing to draw.
    """
    now_s = time.time() if now_s is None else now_s

    db.upsert_vehicle(_vehicle(vin, plateNo="TEST-PLATE-0002"))

    for offset, (odometer, soc) in enumerate(
            [(12340.0, 0.42), (12350.0, 0.55), (12361.0, 0.48),
             (12370.0, 0.71)]):
        db.add_state(vin, _state(odometer, soc, distance=180.0 - offset * 5,
                                 range_type=1, charging=1 if offset == 3 else 0),
                     observed_at=now_s - (3 - offset) * 3600.0)

    for index, (day_back, km) in enumerate([(2, 12.5), (1, 31.0), (0, 8.25)]):
        start_ms = int((now_s - day_back * DAY_S) * 1000)
        db.upsert_trip(vin, _trip(index + 1, start_ms, km, 0.16 + index * 0.02))

    session = db.open_charging_session(vin, now_s - 7200.0, 42.0)
    db.update_charging_session(session, soc=71.0, power=118.0,
                               minutes_to_complete=18)
    db.update_charging_session(session, soc=81.0, power=96.5, close=True,
                               ended_at=now_s - 3600.0)

    db.upsert_energy_report(vin, "2026-10-04", EnergyReport.from_payload({
        "totalConsumption": 14.2, "driveTotalConsumption": 12.0,
        "parkingTotalConsumption": 2.2, "recycledEnergy": 3.4,
    }))
    return db


def _seed_old(db, vin, *, now_s, days_ago=3):
    """Data older than a narrow window, so the filter has something to reject."""
    offset = now_s - days_ago * DAY_S
    db.upsert_vehicle(_vehicle(vin))
    db.add_state(vin, _state(12340.0, 0.42, distance=180.0),
                 observed_at=offset - 600.0)
    db.add_state(vin, _state(12350.0, 0.55, distance=170.0),
                 observed_at=offset)
    db.upsert_trip(vin, _trip(1, int(offset * 1000), 20.0, 0.2))
    return db


def _years(html):
    return sorted({int(match.group(1)) for match in DATE.finditer(html)})


# --- empty inputs ----------------------------------------------------------

class TestEmptyDatabase(unittest.TestCase):
    """An empty database must read as "nothing collected", not as zeroes."""

    def test_empty_database_renders(self):
        db = _db()
        html = render_html(db)
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIn("数据库里还没有车辆记录", html)
        db.close()

    def test_empty_database_invents_no_charts_or_tables(self):
        """No rows means no axis, no bar and no table: there is nothing to draw."""
        db = _db()
        html = render_html(db)
        self.assertNotIn("<svg", html)
        self.assertNotIn("<table>", html)
        db.close()

    def test_vehicle_without_any_telemetry_shows_placeholder(self):
        """A car the collector knows about but has never sampled.

        This is the shape of a misconfigured credential: the vehicle row landed
        on disk, nothing else did. The page has to say so per section rather
        than draw eight plausible-looking zeroes.
        """
        db = _db()
        db.upsert_vehicle(_vehicle())
        html = render_html(db)
        self.assertIn("暂无数据", html)
        self.assertIn("数据库里还没有状态快照", html)
        self.assertIn("窗口内没有任何行程，无法计算每公里能耗", html)
        self.assertNotIn("<svg", html)
        # A fabricated per-distance figure would print three decimals.
        self.assertNotIn("0.000", html)
        db.close()


# --- the full chain --------------------------------------------------------

class TestPopulatedReport(unittest.TestCase):
    """Everything the module reads, present at once."""

    def setUp(self):
        self.db = _seed_full(_db())

    def tearDown(self):
        self.db.close()

    def test_document_is_well_formed(self):
        html = render_html(self.db)
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertTrue(html.rstrip().endswith("</html>"))
        self.assertGreater(len(html), 8_000)

    def test_charts_are_inline_svg(self):
        """Odometer, SoC, efficiency trend and two charging bars."""
        html = render_html(self.db)
        self.assertGreaterEqual(html.count("<svg"), 2)
        self.assertEqual(html.count("<svg"), html.count("</svg>"))

    def test_charging_sessions_are_plotted_not_just_tabulated(self):
        """``peak_power`` and the SoC delta each get their own bar chart.

        ``<rect>`` appears only inside ``_bar_chart``, so this separates the
        two charging charts from the three line charts the rest of the suite
        already covers by counting ``<svg>``.
        """
        html = render_html(self.db)
        self.assertGreaterEqual(html.count('<rect class="bar"'), 2)
        self.assertIn("peak_power", html)
        self.assertIn("end_soc − start_soc", html)

    def test_trip_table_has_its_headers(self):
        html = render_html(self.db)
        self.assertIn("开始时间 (UTC)", html)
        self.assertIn("辅助驾驶占比", html)

    def test_charging_headers_name_the_stats_fields(self):
        """The page is a reverse-engineering artefact.

        A reader checking a number against ``ChargingSummary`` should not have
        to guess which field produced it, so every charging column carries the
        dataclass attribute it came from.
        """
        html = render_html(self.db)
        self.assertIn("峰值功率 · peak_power", html)
        self.assertIn("soc_delta", html)
        self.assertIn("energy_added_kwh", html)
        self.assertIn("started_at", html)

    def test_unit_provenance_table_lists_every_reported_unit(self):
        """The page never names a unit itself; it prints the ones stats carries.

        With no caller-supplied pack size every one of them collapses to
        ``UNKNOWN_UNIT``, and the page has to say so on all six rows rather
        than quietly omitting the ones it could not determine.
        """
        html = render_html(self.db)
        self.assertIn("本页引用的单位常量", html)
        for field in ("distance_unit", "energy_unit", "duration_unit",
                      "speed_unit", "power_unit", "soc_scale"):
            row = re.search(rf"<td>{field}</td><td>(.*?)</td>", html)
            self.assertIsNotNone(row, f"no unit row for {field}")
            # Scoped to this one cell: the banner quotes UNKNOWN_UNIT in its
            # prose, so a document-wide search would pass even if every
            # section underneath had started naming its own "km".
            self.assertIn(UNKNOWN_UNIT, row.group(1))
            self.assertNotIn("km", row.group(1))
            self.assertNotIn("kWh", row.group(1))
        self.assertIn("未确认", html)

    def test_single_vehicle_render_names_that_vehicle(self):
        html = render_html(self.db, VIN)
        self.assertIn(VIN, html)
        self.assertIn("G6 580", html)
        self.assertNotIn("<nav", html)

    def test_two_vehicles_get_a_navigation_bar(self):
        self.db.upsert_vehicle(_vehicle("LPTestingVIN0000002",
                                        vehicleTypeName="P7i"))
        html = render_html(self.db)
        self.assertIn('href="#veh-1"', html)
        self.assertIn("P7i", html)


# --- escaping --------------------------------------------------------------

class TestEscaping(unittest.TestCase):
    """Server-sourced strings must never become markup."""

    def test_plate_cannot_inject_markup(self):
        db = _db()
        db.upsert_vehicle(_vehicle(plateNo='<script>alert(1)</script> & "x"'))
        html = render_html(db)
        self.assertNotIn("<script>", html)
        self.assertNotIn("alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&amp;", html)
        self.assertIn("&quot;", html)
        db.close()

    def test_vehicle_name_cannot_break_out_of_the_heading(self):
        db = _db()
        db.upsert_vehicle(_vehicle(vehicleTypeName='</h2><img src=x>'))
        html = render_html(db)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;/h2&gt;", html)
        db.close()

    def test_document_contains_no_script_or_style_elements(self):
        db = _db()
        db.upsert_vehicle(_vehicle(plateNo="<script>x</script>"))
        html = render_html(db)
        self.assertNotIn("<script", html)
        self.assertNotIn("</script>", html)
        db.close()


# --- the seconds/milliseconds trap ----------------------------------------

class TestEpochScale(unittest.TestCase):
    """Two epochs live in one schema; the page must render both correctly.

    ``vehicle_states.observed_at`` and ``charging_sessions.started_at`` are
    seconds. ``trips.start_ts_ms`` is milliseconds. Reading one as the other
    does not raise — it produces a year in the tens of thousands, or a window
    filter that rejects every row and a "no data" page over a full database.
    """

    def setUp(self):
        self.db = _seed_full(_db())

    def tearDown(self):
        self.db.close()

    def test_every_printed_date_is_a_plausible_year(self):
        html = render_html(self.db)
        years = _years(html)
        self.assertTrue(years, "no dates rendered at all — assertion is vacuous")
        for year in years:
            self.assertGreaterEqual(year, 2020, f"implausible year in {years}")
            self.assertLessEqual(year, 2100, f"implausible year in {years}")

    def test_trip_start_is_read_as_milliseconds(self):
        """The trips table prints ``start_ts_ms`` through ``_fmt_clock``."""
        db = _db()
        now_s = time.time()
        db.upsert_vehicle(_vehicle())
        start_ms = int((now_s - 3600) * 1000)
        db.upsert_trip(VIN, _trip(1, start_ms, 20.0, 0.2))
        html = render_html(db, VIN)
        expected = time.strftime("%Y-%m-%d", time.gmtime(now_s - 3600))
        self.assertIn(expected, html)
        db.close()

    def test_snapshot_time_is_read_as_seconds(self):
        """``observed_at`` printed by the odometer tile must be today, not 1970.

        Asserting the exact second matters: "some date from this decade"
        would also be produced by a ``_sec_to_ms`` that silently skipped the
        ×1000, which is exactly the failure this test exists to catch.
        """
        db = _db()
        now_s = time.time()
        db.upsert_vehicle(_vehicle())
        for offset in (7200.0, 3600.0):
            db.add_state(VIN, _state(100.0, 0.5, distance=100.0),
                         observed_at=now_s - offset)
        html = render_html(db, VIN)
        latest = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_s - 3600))
        self.assertIn(latest, html)
        for year in _years(html):
            self.assertGreaterEqual(year, 2020)
        db.close()

    def test_session_start_is_read_as_seconds(self):
        """The charging table formats ``started_at`` straight, without promotion."""
        db = _db()
        now_s = time.time()
        db.upsert_vehicle(_vehicle())
        session = db.open_charging_session(VIN, now_s - 3600.0, 40.0)
        db.update_charging_session(session, soc=80.0, power=90.0, close=True,
                                   ended_at=now_s - 1800.0)
        html = render_html(db, VIN)
        started = time.strftime("%Y-%m-%d %H:%M", time.gmtime(now_s - 3600))
        ended = time.strftime("%Y-%m-%d %H:%M", time.gmtime(now_s - 1800))
        self.assertIn(started, html)
        self.assertIn(ended, html)
        db.close()

    def test_session_bar_labels_read_started_at_as_seconds(self):
        """The charging bars label each session ``%m-%d``, off ``started_at``.

        This is the one ``_fmt_sec`` call site that passes a pattern, so it is
        also the one that never reaches ``_sec_to_ms``: the seconds column is
        read by ``fromtimestamp`` directly. A stray promotion there walks the
        date tens of thousands of years forward, and ``%m-%d`` — month and
        day only — then hides the year that would have given it away. Hence
        the whole label list is compared rather than a substring.
        """
        db = _db()
        db.upsert_vehicle(_vehicle())
        session = db.open_charging_session(VIN, FIXED_S, 40.0)
        db.update_charging_session(session, soc=80.0, power=90.0,
                                   minutes_to_complete=12)
        db.update_charging_session(session, soc=90.0, power=40.0, close=True,
                                   ended_at=FIXED_S + 1800.0)
        # ``days=0`` means all history, so the rendered labels cannot depend
        # on where "now" happens to be relative to the pinned instant.
        html = render_html(db, VIN, days=0)
        # Two bar charts share one session each, so the label appears twice.
        self.assertEqual(BAR_TIP.findall(html), ["03-15", "03-15"])
        db.close()


# --- window filtering ------------------------------------------------------

class TestWindowFiltering(unittest.TestCase):
    """The page must never silently ignore the window it was asked for."""

    def test_narrow_window_explains_the_widening(self):
        """``days=1`` with three-day-old data: the window is empty.

        Falling back to all history is the right call — a blank page over a
        populated database is indistinguishable from a broken renderer — but
        only if the page says so at the top, in the same warning style as the
        unit banner, and quotes how old the newest snapshot is.
        """
        db = _seed_old(_db(), VIN, now_s=time.time())
        html = render_html(db, VIN, days=1)
        self.assertIn("窗口内无数据 —— 以下展示全部历史", html)
        self.assertIn("距今约 3 天", html)
        self.assertIn("这不是渲染失败", html)
        self.assertIn("行程数（全部历史）", html)
        db.close()

    def test_fallback_note_quotes_the_newest_snapshot_at_its_real_scale(self):
        """``observed_at`` is seconds, so the note must print 2026 — not 1970.

        ``_window_fallback_note`` renders it through ``_fmt_sec`` with no
        pattern, the one path where a seconds column reaches ``_fmt_clock``
        via ``_sec_to_ms``. Drop that promotion, or read the column as
        milliseconds, and the instant collapses onto 1970-01-21: the page then
        reports the newest snapshot as half a century old while the very same
        instant sits correctly in the odometer tile further down, which is
        what makes the note worth asserting on its own.
        """
        db = _seed_old(_db(), VIN, now_s=FIXED_S, days_ago=0)
        html = render_html(db, VIN, days=1)
        self.assertEqual(FALLBACK_STAMP.findall(html), [FIXED_CLOCK])
        years = _years(html)
        self.assertTrue(years, "no dates rendered at all — assertion is vacuous")
        for year in years:
            self.assertGreaterEqual(year, 2020, f"implausible year in {years}")
        db.close()

    def test_fallback_note_admits_an_absent_snapshot_instead_of_dating_it(self):
        """An energy report alone is enough history to trigger the fallback.

        ``db.stats`` counts ``energy_reports`` among the tables that prove a
        vehicle was ever sampled, so a vehicle carrying only one reaches
        ``_window_fallback_note`` with no ``vehicle_states`` row behind it.
        The note then has no instant to quote and must say so — the
        alternative is a placeholder or a zeroed epoch dressed up as a
        collection time.
        """
        db = _db()
        db.upsert_vehicle(_vehicle(VIN))
        db.upsert_energy_report(VIN, "2026-03-14", EnergyReport.from_payload({
            "totalConsumption": 14.2, "driveTotalConsumption": 12.0,
            "parkingTotalConsumption": 2.2, "recycledEnergy": 3.4,
        }))
        html = render_html(db, VIN, days=1)
        self.assertIn("窗口内无数据 —— 以下展示全部历史", html)
        self.assertIn("该车没有任何状态快照。", html)
        self.assertEqual(FALLBACK_STAMP.findall(html), [])
        db.close()

    def test_narrow_window_labels_every_section_with_its_real_span(self):
        """Captions follow the scope, so no section implies a dropped window."""
        db = _seed_old(_db(), VIN, now_s=time.time())
        html = render_html(db, VIN, days=1)
        self.assertIn("全部历史共 2 个状态快照", html)
        self.assertNotIn("行程数（窗口内）", html)
        db.close()

    def test_wide_window_uses_the_data_without_announcing_a_fallback(self):
        """The same three-day-old data inside a thirty-day window needs no note."""
        db = _seed_old(_db(), VIN, now_s=time.time())
        html = render_html(db, VIN, days=30)
        self.assertNotIn("以下展示全部历史", html)
        self.assertIn("行程数（窗口内）", html)
        self.assertGreaterEqual(html.count("<svg"), 2)
        db.close()


    def test_zero_and_negative_days_mean_all_history(self):
        """``days<=0`` means no lower bound at all, so no widening is needed."""
        db = _seed_full(_db())
        today = time.strftime("%Y-%m-%d", time.gmtime())
        for days in (0, -5):
            html = render_html(db, VIN, days=days)
            self.assertIn("全部历史", html)
            self.assertNotIn("以下展示全部历史", html)
            self.assertIn("窗口内", html)
            self.assertIn(today, html)
        db.close()


# --- hostile input ---------------------------------------------------------

class TestHostileInput(unittest.TestCase):
    """Garbage in the database must not become a traceback out of the CLI."""

    def test_unknown_vin_raises_configuration_error(self):
        """An empty string is a VIN nobody has, not "no filter".

        ``vin=None`` already means "every vehicle"; silently treating ``""`` as
        the same thing would dump the whole garage into a report the caller
        asked to scope down.
        """
        db = _db()
        db.upsert_vehicle(_vehicle())
        for bad in ("", "   ", "NOPE"):
            with self.assertRaises(ConfigurationError):
                render_html(db, bad)
        db.close()

    def test_outlandish_raw_payload_survives(self):
        """``raw_json`` is retained verbatim by design, so it can be garbage.

        Huge integers blow the date range SQLite buckets on; ``Infinity`` and
        ``NaN`` are not legal JSON at all, which makes the mode-share queries
        see an unparseable blob. None of that may reach the reader as a crash.
        """
        db = _db()
        now_ms = int(time.time() * 1000)
        db.upsert_vehicle(_vehicle())
        db.upsert_trip(VIN, Trip.from_payload({
            "tripId": 1, "startTs": now_ms, "endTs": now_ms,
            "driveMileage": 10.0, "avgEnergyPowerByDistance": 0.2,
            "accLccMileage": 1.0,
            "absurdMileage": 10 ** 400, "notANumber": float("inf"),
            "notAgain": float("nan"),
        }))
        db.upsert_trip(VIN, Trip.from_payload({
            "tripId": 2, "startTs": now_ms, "driveMileage": 5.0,
            "raw": {"accLccMileage": None},
        }))
        html = render_html(db, VIN)
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIn("10", html)
        for year in _years(html):
            self.assertLessEqual(year, 2100)
        db.close()

    def test_out_of_range_timestamps_do_not_lose_the_page(self):
        """One stored epoch no ``datetime`` can hold must not kill the report.

        ``export.iso_utc`` answers such a value with a diagnostic
        ``unrepresentable:`` marker, and these formatters must do the same. A
        bare ``datetime.fromtimestamp`` would raise ``ValueError`` out of
        ``_trips_table`` and lose the whole document — and ``cli.main`` only
        catches ``XPengMateError``, so the user would see a traceback instead of
        a diagnosis. ``days=0`` so the window filter cannot hide the row and let
        the test pass for the wrong reason.
        """
        db = _db()
        db.upsert_vehicle(_vehicle(VIN))
        db.upsert_trip(VIN, _trip(1, 10 ** 18, 20.0, 0.2))
        html = render_html(db, VIN, days=0)
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        # Same marker export writes for the same stored value.
        self.assertIn("unrepresentable:out-of-range:1000000000000000000ms", html)
        db.close()

    def test_csv_and_html_truncate_one_epoch_identically(self):
        """The same ``observed_at`` must read as the same second in both.

        ``_fmt_sec`` must not route through ``_sec_to_ms``: its round-to-nearest
        millisecond carries ``.9995`` into the next second, so the page would say
        ``:53`` where the CSV says ``:52`` for the same row, and the two exports
        could not be reconciled.
        """
        tricky = 1_791_172_432.9995
        db = _db()
        self.addCleanup(db.close)
        db.upsert_vehicle(_vehicle(VIN))
        db.add_state(VIN, _state(100.0, 0.5), observed_at=tricky)
        stored = db.states(VIN)[0]["observed_at"]
        self.assertEqual(_fmt_sec(stored)[17:19],
                         iso_utc(stored, unit=UNIT_S)[17:19])

    def test_null_readings_render_as_missing_not_zero(self):
        """``battery_soc`` and ``available_distance`` absent is not 0 %."""
        db = _db()
        db.upsert_vehicle(_vehicle(totalMileage=0))
        for offset in (7200.0, 3600.0):
            db.add_state(VIN, _state(total_mileage=0, soc=None, distance=None),
                         observed_at=time.time() - offset)
        html = render_html(db, VIN)
        self.assertIn("battery_soc 为空", html)
        self.assertIn("available_distance 为空", html)
        self.assertIn("range_type", html)
        db.close()

    def test_undivisible_share_is_dashed_not_zero_percent(self):
        """A trip the server reported a distance for never had.

        ``assisted_share`` is ``adMileage / distance``, so it stays ``None``
        even though ``adMileage`` is right there. Printing ``0.0%`` would
        claim the driver used no assisted driving — the exact opposite of
        "the divisor is missing", and on a page whose whole premise is that
        it never confuses the two.
        """
        db = _db()
        now_ms = int(time.time() * 1000)
        db.upsert_vehicle(_vehicle())
        db.upsert_trip(VIN, Trip.from_payload({
            "tripId": 1, "startTs": now_ms, "endTs": now_ms,
            "adMileage": 12.0, "avgSpeed": 30.0,
        }))
        html = render_html(db, VIN)
        self.assertIn("该行程的服务端距离字段为空", html)
        self.assertIn("—", html)
        self.assertNotIn("0.0%", html)
        db.close()

    def test_trip_without_a_start_timestamp_is_a_dash_not_a_date(self):
        """``trips.start_ts_ms`` is nullable and real rows are null.

        Such a trip falls out of every bucketed aggregate, so it is invisible
        everywhere except the one table cell that prints it — which makes
        that cell the last place the difference between "no timestamp" and
        "the beginning of the epoch" can still be told apart. Asserting the
        rendered cell rather than just a bare dash is deliberate: a dash
        substituted for by ``0`` is exactly the regression this guards.
        """
        db = _db()
        db.upsert_vehicle(_vehicle())
        db.upsert_trip(VIN, Trip.from_payload({"tripId": 1,
                                              "driveMileage": 9.0}))
        html = render_html(db, VIN, days=0)
        self.assertIn('<td class="t-time">—</td>', html)
        self.assertNotIn("1970", html)
        db.close()

    def test_zero_odometer_still_draws_a_line(self):
        """A flat zero line is a real observation; a gap would hide it."""
        db = _db()
        db.upsert_vehicle(_vehicle(totalMileage=0))
        now = time.time()
        for offset in (7200.0, 3600.0):
            db.add_state(VIN, _state(total_mileage=0, soc=0.0, distance=0.0),
                         observed_at=now - offset)
        html = render_html(db, VIN)
        self.assertIn("total_mileage", html)
        self.assertGreaterEqual(html.count("<svg"), 1)
        db.close()

    def test_open_charging_session_with_no_end_is_marked_in_progress(self):
        """A session still open has no duration, and must not fake one."""
        db = _db()
        db.upsert_vehicle(_vehicle())
        db.open_charging_session(VIN, time.time() - 600.0, 50.0)
        html = render_html(db, VIN)
        self.assertIn("进行中", html)
        self.assertIn("缺少结束时刻，无法计算时长", html)
        self.assertIn("未关闭会话：有", html)
        db.close()


# --- offline purity --------------------------------------------------------

class TestOfflinePurity(unittest.TestCase):
    """The collector runs on an air-gapped LAN box.

    A dashboard that silently reaches for a CDN degrades into unstyled text
    there, so the document must carry everything it needs and ask for nothing.
    """

    def setUp(self):
        db = _seed_full(_db())
        self.html = render_html(db)
        db.close()

    def test_no_absolute_urls(self):
        self.assertNotIn("http://", self.html)
        self.assertNotIn("https://", self.html)
        self.assertNotIn("//cdn.", self.html)

    def test_no_external_stylesheet_or_script(self):
        self.assertNotIn('<link rel="stylesheet"', self.html)
        self.assertNotIn("<script", self.html)
        self.assertNotIn("@import", self.html)

    def test_css_uses_no_url_function(self):
        """A ``url()`` is the quiet way a network request sneaks into CSS."""
        self.assertNotIn("url(", self.html)

    def test_referrer_is_suppressed(self):
        self.assertIn('name="referrer" content="no-referrer"', self.html)


# --- honesty about units ---------------------------------------------------

class TestUnitBanner(unittest.TestCase):
    """The unit warning is load-bearing, so its absence must fail a test.

    The vendor's schema pins field *types* and never states units. Every
    absolute number on the page is therefore provisional, and a reader who
    does not know that will compare the odometer against a known car and
    conclude the collector is broken. If this banner is ever deleted, the
    numbers outlive the warning that made them readable.
    """

    def test_banner_present_with_no_data(self):
        db = _db()
        html = render_html(db)
        self.assertIn("单位未经真机校准", html)
        self.assertIn(UNKNOWN_UNIT, html)
        db.close()

    def test_banner_present_with_data(self):
        db = _seed_full(_db())
        self.assertIn("单位未经真机校准", render_html(db))
        db.close()

    def test_banner_names_both_directions_of_misuse(self):
        db = _db()
        html = render_html(db)
        self.assertIn("正确用法", html)
        self.assertIn("错误用法", html)
        db.close()

    def test_banner_distinguishes_missing_from_zero(self):
        db = _db()
        html = render_html(db)
        self.assertIn("本页不会用 0 填充缺失数据", html)
        db.close()


class TestTirePressureTile(unittest.TestCase):
    """Latest tire pressure tile renders raw values with unverified unit note."""

    def test_renders_raw_tire_pressures_when_present(self):
        db = _seed_full(_db())
        db.add_tire_reading(
            VIN,
            {
                "tire_fl": 2.45,
                "tire_fr": 2.50,
                "tire_rl": 2.60,
                "tire_rr": 2.55,
            },
            observed_at=1_700_000_000,
        )
        rendered = render_html(db)
        self.assertIn("胎压（最新快照）", rendered)
        self.assertIn("FL=2.45", rendered)
        self.assertIn("FR=2.50", rendered)
        self.assertIn("RL=2.60", rendered)
        self.assertIn("RR=2.55", rendered)
        self.assertIn(UNKNOWN_UNIT, rendered)
        db.close()

    def test_missing_tire_pressures_not_faked_as_zero(self):
        db = _seed_full(_db())
        rendered = render_html(db)
        self.assertIn("胎压（最新快照）", rendered)
        self.assertIn("暂无胎压读数", rendered)
        self.assertNotIn("FL=0", rendered)
        db.close()


if __name__ == "__main__":
    unittest.main()