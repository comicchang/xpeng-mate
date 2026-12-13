"""The energy collector must not confuse "no report" with "the request failed".

A single ``except XPengMateError: continue`` covering both would let a pass that
collected nothing at all — network down, retries spent — return a small count
with no error and not one line in ``poll_log``. These tests pin the distinction:
a business decline is routine but recorded, a transport or protocol failure is
reported and stops the window.
"""

import os
import tempfile
import unittest

from xpengmate import endpoints as E
from xpengmate.collectors import Collector, EnergyCollector
from xpengmate.errors import (
    BusinessCodeError,
    NotAuthenticatedError,
    ProtocolError,
    TransportError,
)
from xpengmate.models import Vehicle
from xpengmate.storage import Database

VIN = "LVTESTENERGY01"
DAY = "2026-10-05"
SECTIONS = {"driveSections": []}


class FakeApi:
    """Scripted stand-in for :class:`ApiClient` (see ``test_collector``)."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def request(self, endpoint, query=None, body=None, **kwargs):
        self.calls.append((endpoint.name, dict(body or {})))
        value = self.responses.get(endpoint.name)
        if callable(value):
            return value(query, body)
        return {} if value is None else value

    def names(self):
        return [name for name, _ in self.calls]

    def count(self, name):
        return self.names().count(name)


def _db():
    return Database(os.path.join(tempfile.mkdtemp(), "test.db"))


def _vehicle():
    return Vehicle(vin=VIN, vehicle_type_code="T")


def _boom(exc):
    def raiser(query, body):
        raise exc
    return raiser


class TestEnergyCollectorFailures(unittest.TestCase):

    def setUp(self):
        self.db = _db()
        self.addCleanup(self.db.close)

    def _polls(self, endpoint=E.ENERGY_DAY_DETAIL):
        return [p for p in self.db.recent_polls(50) if p["endpoint"] == endpoint.path]

    def test_transport_failure_is_reported_and_logged(self):
        api = FakeApi({"energy_day_detail": _boom(TransportError("no route"))})
        errors = []
        collected = EnergyCollector(api, self.db).collect_days(
            _vehicle(), days=3, end_date=DAY, errors=errors)

        self.assertEqual(collected, 0)
        self.assertEqual(len(errors), 1)
        self.assertIn("no route", errors[0])
        # `_date_range` is oldest-first, so the first day attempted is the
        # earliest of the three; the date and the endpoint are in the message,
        # because "the energy poll failed" would not say which of three
        # requests to go and look at.
        self.assertIn("2026-10-03", errors[0])
        self.assertIn(E.ENERGY_DAY_DETAIL.name, errors[0])
        self.assertIn(VIN, errors[0])

        logged = self._polls()
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["ok"], 0)
        self.assertIn("no route", logged[0]["msg"])
        self.assertIsNotNone(logged[0]["duration_ms"])

    def test_a_hard_failure_stops_the_window(self):
        """Three more identical failures would say the same thing three times."""
        api = FakeApi({"energy_day_detail": _boom(TransportError("no route"))})
        EnergyCollector(api, self.db).collect_days(_vehicle(), days=7,
                                                   end_date=DAY)
        self.assertEqual(api.count("energy_day_detail"), 1)

    def test_a_protocol_error_is_also_reported(self):
        api = FakeApi({"energy_day_detail": _boom(ProtocolError("no data field"))})
        errors = []
        collected = EnergyCollector(api, self.db).collect_days(
            _vehicle(), days=2, end_date=DAY, errors=errors)
        self.assertEqual(collected, 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(self._polls()), 1)

    def test_a_day_with_no_report_is_routine_but_not_invisible(self):
        """A parked car must not make every pass look broken."""
        api = FakeApi({"energy_day_detail": _boom(
            BusinessCodeError("40001", "no report for this day"))})
        errors = []
        collected = EnergyCollector(api, self.db).collect_days(
            _vehicle(), days=2, end_date=DAY, errors=errors)

        self.assertEqual(collected, 0)
        self.assertEqual(errors, [])
        logged = self._polls()
        self.assertEqual(len(logged), 2)
        # The server's own code is stored verbatim, because this exception
        # cannot tell "this day is empty" from "this car was refused".
        self.assertEqual({p["code"] for p in logged}, {"40001"})
        self.assertTrue(all("no report for this day" in p["msg"]
                            for p in logged))

    def test_errors_is_optional_but_the_log_is_not(self):
        api = FakeApi({"energy_day_detail": _boom(TransportError("no route"))})
        collected = EnergyCollector(api, self.db).collect_days(
            _vehicle(), days=1, end_date=DAY)
        self.assertEqual(collected, 0)
        self.assertEqual(len(self._polls()), 1)

    def test_a_lost_breakdown_keeps_the_day_and_still_reports(self):
        """The sections request is supplementary, not a copy of the first."""
        api = FakeApi({
            "energy_day_detail": {"totalConsumption": 12.5},
            "energy_drive_section": _boom(TransportError("reset by peer")),
        })
        errors = []
        collected = EnergyCollector(api, self.db).collect_days(
            _vehicle(), days=1, end_date=DAY, errors=errors)

        self.assertEqual(collected, 1)
        self.assertEqual([r["date"] for r in self.db.energy_reports(VIN)], [DAY])
        self.assertEqual(len(errors), 1)
        self.assertIn(E.ENERGY_DRIVE_SECTION.name, errors[0])
        self.assertEqual(len(self._polls(E.ENERGY_DRIVE_SECTION)), 1)

    def test_an_auth_failure_propagates_and_is_still_logged(self):
        api = FakeApi({"energy_day_detail": _boom(
            NotAuthenticatedError("token expired"))})
        with self.assertRaises(NotAuthenticatedError):
            EnergyCollector(api, self.db).collect_days(_vehicle(), days=1,
                                                       end_date=DAY)
        self.assertEqual(len(self._polls()), 1)

    def test_a_working_day_is_counted_and_leaves_no_error(self):
        api = FakeApi({"energy_day_detail": {"totalConsumption": 12.5},
                       "energy_drive_section": SECTIONS})
        errors = []
        collected = EnergyCollector(api, self.db).collect_days(
            _vehicle(), days=2, end_date=DAY, errors=errors)
        self.assertEqual(collected, 2)
        self.assertEqual(errors, [])
        self.assertEqual(len(self.db.energy_reports(VIN)), 2)


class TestEnergyInAWholePass(unittest.TestCase):
    """``run_once`` is where the count becomes a pass report."""

    def setUp(self):
        self.db = _db()
        self.addCleanup(self.db.close)
        self.vehicles = {"my_vehicles": {"vehicles": [{"vin": VIN,
                                                       "vehicleTypeCode": "T"}]}}

    def _run(self, api):
        return Collector(api, self.db).run_once(
            poll_state=False, poll_charging=False, backfill_trips=False,
            energy_days=3)

    def test_a_broken_network_fails_the_pass_loudly(self):
        api = FakeApi(dict(self.vehicles, energy_day_detail=_boom(
            TransportError("no route to host"))))
        report = self._run(api)

        self.assertEqual(report.energy_days, 0)
        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("no route to host", report.errors[0])
        self.assertIn("errors=1", report.summary())

    def test_an_idle_car_does_not_fail_the_pass(self):
        api = FakeApi(dict(self.vehicles, energy_day_detail=_boom(
            BusinessCodeError("40001", "no report for this day"))))
        report = self._run(api)

        self.assertEqual(report.energy_days, 0)
        self.assertTrue(report.ok, report.errors)
        logs = [p for p in self.db.recent_polls(10)
                if p["endpoint"] == E.ENERGY_DAY_DETAIL.path]
        self.assertEqual(len(logs), 3)


if __name__ == "__main__":
    unittest.main()