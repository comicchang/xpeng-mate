"""Behavioural tests for ``xpengmate.status_merge``.

Three-state discipline: ``None`` means "not reported" and must never
overwrite a known value; ``False``/``0`` are reported values and win.
Freshness is an inclusive window; dedupe is by ``msg_id``.
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta

from xpengmate.status_merge import (
    dedupe_update,
    dedupe_updates,
    is_fresh,
    merge_status,
)


@dataclass
class _Status:
    is_locked: bool | None = None
    climate_temp: float | None = None
    battery_level: int | None = None


class TestMergeStatusMapping(unittest.TestCase):
    def test_none_in_update_keeps_known_value(self):
        merged = merge_status(
            {"is_locked": True, "climate_temp": 22.5},
            {"is_locked": None, "climate_temp": None},
        )
        self.assertEqual(merged, {"is_locked": True, "climate_temp": 22.5})

    def test_reported_values_win_including_false_and_zero(self):
        merged = merge_status(
            {"is_locked": True, "battery_level": 80, "climate_temp": 22.5},
            {"is_locked": False, "battery_level": 0, "climate_temp": 0.0},
        )
        self.assertEqual(
            merged,
            {"is_locked": False, "battery_level": 0, "climate_temp": 0.0},
        )

    def test_new_keys_are_added_but_none_new_keys_stay_unknown(self):
        merged = merge_status({}, {"is_locked": True, "climate_temp": None})
        self.assertEqual(merged, {"is_locked": True})

    def test_inputs_are_not_mutated(self):
        base = {"is_locked": True}
        update = {"is_locked": False, "climate_temp": None}
        merge_status(base, update)
        self.assertEqual(base, {"is_locked": True})
        self.assertEqual(update, {"is_locked": False, "climate_temp": None})

    def test_none_base_yields_copy_of_update(self):
        update = {"is_locked": None}
        merged = merge_status(None, update)
        self.assertEqual(merged, update)
        self.assertIsNot(merged, update)

    def test_mapping_non_mapping_mix_is_refused(self):
        with self.assertRaises(TypeError):
            merge_status({"is_locked": True}, _Status(is_locked=False))


class TestMergeStatusObject(unittest.TestCase):
    def test_none_attribute_keeps_known_value(self):
        merged = merge_status(
            _Status(is_locked=True, climate_temp=22.5, battery_level=80),
            _Status(is_locked=None, climate_temp=24.0),
        )
        self.assertEqual(
            merged,
            _Status(is_locked=True, climate_temp=24.0, battery_level=80),
        )

    def test_false_and_zero_win_on_objects(self):
        merged = merge_status(
            _Status(is_locked=True, battery_level=80),
            _Status(is_locked=False, battery_level=0),
        )
        self.assertIs(merged.is_locked, False)
        self.assertEqual(merged.battery_level, 0)

    def test_base_object_is_not_mutated(self):
        base = _Status(is_locked=True)
        merge_status(base, _Status(is_locked=False))
        self.assertIs(base.is_locked, True)


class TestIsFresh(unittest.TestCase):
    def test_unknown_observation_is_never_fresh(self):
        self.assertFalse(is_fresh(None, 1000.0, 60.0))

    def test_inside_window_is_fresh(self):
        self.assertTrue(is_fresh(970.0, 1000.0, 60.0))

    def test_exactly_at_window_edge_is_fresh(self):
        self.assertTrue(is_fresh(940.0, 1000.0, 60.0))

    def test_just_past_window_is_stale(self):
        self.assertFalse(is_fresh(939.9, 1000.0, 60.0))

    def test_just_now_is_fresh(self):
        self.assertTrue(is_fresh(1000.0, 1000.0, 60.0))

    def test_future_stamp_is_not_fresh(self):
        self.assertFalse(is_fresh(1000.1, 1000.0, 60.0))

    def test_zero_window_only_matches_now(self):
        self.assertTrue(is_fresh(1000.0, 1000.0, 0.0))
        self.assertFalse(is_fresh(999.9, 1000.0, 0.0))

    def test_negative_window_is_refused(self):
        with self.assertRaises(ValueError):
            is_fresh(1000.0, 1000.0, -1.0)

    def test_datetime_pair(self):
        now = datetime(2026, 12, 13, 12, 0, 0)
        self.assertTrue(is_fresh(now - timedelta(seconds=60), now, 60.0))
        self.assertFalse(is_fresh(now - timedelta(seconds=61), now, 60.0))

    def test_mixed_types_are_refused(self):
        with self.assertRaises(TypeError):
            is_fresh(datetime(2026, 12, 13), 1000.0, 60.0)


class TestDedupe(unittest.TestCase):
    def test_duplicate_msg_id_is_dropped(self):
        self.assertIsNone(
            dedupe_update({"msg_id": "m1", "v": 2}, seen_ids={"m1"}))

    def test_new_msg_id_passes(self):
        update = {"msg_id": "m2", "v": 2}
        self.assertEqual(dedupe_update(update, seen_ids={"m1"}), update)

    def test_missing_msg_id_passes_through(self):
        update = {"v": 2}
        self.assertEqual(dedupe_update(update, seen_ids={"m1"}), update)

    def test_camel_case_msg_id_is_recognised(self):
        self.assertIsNone(
            dedupe_update({"msgId": "m1"}, seen_ids={"m1"}))

    def test_seen_ids_are_not_mutated(self):
        seen = {"m1"}
        dedupe_update({"msg_id": "m2"}, seen_ids=seen)
        self.assertEqual(seen, {"m1"})

    def test_dedupe_updates_keeps_first_per_msg_id(self):
        updates = [
            {"msg_id": "m1", "v": 1},
            {"msg_id": "m1", "v": 2},
            {"msg_id": "m2", "v": 3},
            {"v": 4},
            {"msg_id": "m2", "v": 5},
        ]
        self.assertEqual(
            dedupe_updates(updates),
            [{"msg_id": "m1", "v": 1}, {"msg_id": "m2", "v": 3}, {"v": 4}],
        )

    def test_dedupe_updates_respects_pre_seen_ids(self):
        updates = [{"msg_id": "m1"}, {"msg_id": "m2"}]
        self.assertEqual(
            dedupe_updates(updates, seen_ids={"m1"}), [{"msg_id": "m2"}])


if __name__ == "__main__":
    unittest.main()
