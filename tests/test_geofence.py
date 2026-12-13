"""Tests for the local geofence module.

Pure stdlib, no network and no device data: every coordinate here is a synthetic
point near (0, 0) or a fixed test city, chosen only to make the arithmetic easy
to check by hand.
"""

import json
import math
import os
import stat
import tempfile
import unittest
from pathlib import Path

from xpengmate.errors import XPengMateError
from xpengmate.geofence import (
    KIND_ENTER,
    KIND_EXIT,
    Fence,
    FenceEvent,
    FenceSet,
    GeofenceFileError,
    Point,
    haversine_m,
)

HOME = Fence(id="home", name="Home", lat=31.0, lon=121.0, radius_m=200.0)
# Roughly 1 km north of HOME (1 degree latitude ~ 111.2 km).
FAR_NORTH = Point(lat=31.0 + 1000.0 / 111_195.0, lon=121.0, ts=1000.0)
HOME_POINT = Point(lat=31.0, lon=121.0, ts=1060.0)


class HaversineTests(unittest.TestCase):
    def test_zero_distance_for_identical_points(self) -> None:
        self.assertEqual(haversine_m(HOME_POINT, HOME), 0.0)

    def test_one_degree_of_latitude_is_about_111_km(self) -> None:
        a = Point(lat=0.0, lon=0.0, ts=0.0)
        b = Point(lat=1.0, lon=0.0, ts=0.0)
        self.assertAlmostEqual(haversine_m(a, b), 111_195.0, delta=100.0)

    def test_symmetric(self) -> None:
        a = Point(lat=10.0, lon=20.0, ts=0.0)
        b = Point(lat=-5.0, lon=33.0, ts=0.0)
        self.assertAlmostEqual(haversine_m(a, b), haversine_m(b, a), places=6)


class FenceValidationTests(unittest.TestCase):
    def test_rejects_non_positive_radius(self) -> None:
        for radius in (0.0, -1.0, -0.001):
            with self.subTest(radius=radius), self.assertRaises(ValueError):
                Fence(id="x", name="x", lat=0.0, lon=0.0, radius_m=radius)

    def test_rejects_non_finite_radius(self) -> None:
        for radius in (math.nan, math.inf, -math.inf):
            with self.subTest(radius=radius), self.assertRaises(ValueError):
                Fence(id="x", name="x", lat=0.0, lon=0.0, radius_m=radius)

    def test_rejects_bool_and_string_numbers(self) -> None:
        with self.assertRaises(ValueError):
            Fence(id="x", name="x", lat=0.0, lon=0.0, radius_m=True)
        with self.assertRaises(ValueError):
            Fence(id="x", name="x", lat=0.0, lon=0.0, radius_m="100")

    def test_rejects_out_of_range_coordinates(self) -> None:
        with self.assertRaises(ValueError):
            Fence(id="x", name="x", lat=90.5, lon=0.0, radius_m=10.0)
        with self.assertRaises(ValueError):
            Fence(id="x", name="x", lat=0.0, lon=-180.5, radius_m=10.0)
        with self.assertRaises(ValueError):
            Point(lat=0.0, lon=math.nan, ts=0.0)

    def test_rejects_blank_id_or_name(self) -> None:
        with self.assertRaises(ValueError):
            Fence(id="  ", name="x", lat=0.0, lon=0.0, radius_m=10.0)
        with self.assertRaises(ValueError):
            Fence(id="x", name="", lat=0.0, lon=0.0, radius_m=10.0)

    def test_duplicate_ids_rejected(self) -> None:
        with self.assertRaises(ValueError):
            FenceSet([HOME, Fence(id="home", name="Other", lat=0.0, lon=0.0, radius_m=5.0)])

    def test_repr_redacts_coordinates(self) -> None:
        self.assertNotIn("31.0", repr(HOME))
        self.assertNotIn("121.0", repr(HOME_POINT))


class EvaluateTests(unittest.TestCase):
    def test_enter_then_exit(self) -> None:
        fences = FenceSet([HOME])
        self.assertEqual(fences.evaluate(HOME_POINT),
                         (FenceEvent(fence_id="home", kind=KIND_ENTER, ts=1060.0),))
        self.assertEqual(fences.evaluate(FAR_NORTH),
                         (FenceEvent(fence_id="home", kind=KIND_EXIT, ts=1000.0),))

    def test_first_outside_point_emits_nothing(self) -> None:
        self.assertEqual(FenceSet([HOME]).evaluate(FAR_NORTH), ())

    def test_consecutive_same_state_is_deduplicated(self) -> None:
        fences = FenceSet([HOME])
        events = []
        for ts in (1.0, 2.0, 3.0):
            events.extend(fences.evaluate(Point(lat=31.0, lon=121.0, ts=ts)))
        for ts in (4.0, 5.0):
            events.extend(fences.evaluate(Point(lat=31.0 + 0.05, lon=121.0, ts=ts)))
        self.assertEqual([e.kind for e in events], [KIND_ENTER, KIND_EXIT])
        self.assertEqual([e.ts for e in events], [1.0, 4.0])

    def test_boundary_equal_to_radius_is_inside(self) -> None:
        # Radius is computed with the same argument order evaluate() uses, so
        # the distance equals the radius bit-for-bit.
        point = Point(lat=31.0005, lon=121.0003, ts=7.0)
        radius = haversine_m(point, HOME)
        fence = Fence(id="edge", name="Edge", lat=HOME.lat, lon=HOME.lon, radius_m=radius)
        events = FenceSet([fence]).evaluate(point)
        self.assertEqual(events, (FenceEvent(fence_id="edge", kind=KIND_ENTER, ts=7.0),))

    def test_just_outside_radius_is_outside(self) -> None:
        point = Point(lat=31.0005, lon=121.0003, ts=7.0)
        radius = haversine_m(point, HOME) * (1.0 - 1e-6)
        fence = Fence(id="edge", name="Edge", lat=HOME.lat, lon=HOME.lon, radius_m=radius)
        self.assertEqual(FenceSet([fence]).evaluate(point), ())

    def test_multiple_fences_report_in_fence_order(self) -> None:
        near = Fence(id="a", name="A", lat=31.0, lon=121.0, radius_m=50.0)
        also_near = Fence(id="b", name="B", lat=31.0, lon=121.0, radius_m=500.0)
        events = FenceSet([near, also_near]).evaluate(HOME_POINT)
        self.assertEqual([e.fence_id for e in events], ["a", "b"])
        self.assertTrue(all(e.kind == KIND_ENTER for e in events))

    def test_empty_fence_set_yields_no_events(self) -> None:
        fences = FenceSet()
        self.assertEqual(len(fences), 0)
        self.assertEqual(fences.evaluate(HOME_POINT), ())

    def test_zero_points_yield_no_events(self) -> None:
        fences = FenceSet([HOME])
        events = []
        for point in []:
            events.extend(fences.evaluate(point))
        self.assertEqual(events, [])
        self.assertEqual(fences.evaluate(HOME_POINT)[0].kind, KIND_ENTER)

    def test_events_carry_no_coordinates(self) -> None:
        event = FenceSet([HOME]).evaluate(HOME_POINT)[0]
        self.assertEqual(set(vars(event)), {"fence_id", "kind", "ts"})


class PersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_round_trip(self) -> None:
        other = Fence(id="work", name="Work", lat=30.5, lon=120.25, radius_m=150.5)
        path = self.dir / "fences.json"
        FenceSet([HOME, other]).save(path)
        loaded = FenceSet.load(path)
        self.assertEqual(loaded.fences, (HOME, other))

    def test_loaded_set_starts_outside(self) -> None:
        path = self.dir / "fences.json"
        FenceSet([HOME]).save(path)
        self.assertEqual(FenceSet.load(path).evaluate(HOME_POINT)[0].kind, KIND_ENTER)

    def test_saved_file_is_mode_0600(self) -> None:
        path = self.dir / "fences.json"
        FenceSet([HOME]).save(path)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_save_leaves_no_temp_files_and_replaces_previous(self) -> None:
        path = self.dir / "fences.json"
        FenceSet([HOME]).save(path)
        FenceSet().save(path)
        self.assertEqual(FenceSet.load(path).fences, ())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["fences.json"])

    def test_corrupt_json_raises(self) -> None:
        path = self.dir / "fences.json"
        path.write_text('{"version": 1, "fences": [', encoding="utf-8")
        with self.assertRaises(GeofenceFileError) as ctx:
            FenceSet.load(path)
        self.assertIsInstance(ctx.exception, XPengMateError)

    def test_wrong_shape_raises(self) -> None:
        cases = {
            "top-level list": "[]",
            "missing version": json.dumps({"fences": []}),
            "fences not a list": json.dumps({"version": 1, "fences": {}}),
            "entry not object": json.dumps({"version": 1, "fences": [3]}),
            "missing field": json.dumps({"version": 1, "fences": [
                {"id": "x", "name": "x", "lat": 0, "lon": 0}]}),
            "negative radius": json.dumps({"version": 1, "fences": [
                {"id": "x", "name": "x", "lat": 0, "lon": 0, "radius_m": -5}]}),
            "duplicate ids": json.dumps({"version": 1, "fences": [
                {"id": "x", "name": "x", "lat": 0, "lon": 0, "radius_m": 5},
                {"id": "x", "name": "y", "lat": 1, "lon": 1, "radius_m": 5}]}),
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                path = self.dir / "bad.json"
                path.write_text(body, encoding="utf-8")
                with self.assertRaises(GeofenceFileError):
                    FenceSet.load(path)

    def test_missing_file_is_not_masked(self) -> None:
        with self.assertRaises(FileNotFoundError):
            FenceSet.load(self.dir / "absent.json")


if __name__ == "__main__":
    unittest.main()
