"""Behavioural tests for the pending-command tracker (``xpengmate.car_link``).

The tracker separates issuing a command from proving it landed:
``begin`` registers, receipts accumulate under the message id, and
only a complete set of confirm fields (or a timeout, or an explicit
fail) settles the command.  These tests pin that lifecycle with a
fake clock so the timeout boundary is exact.
"""

from __future__ import annotations

import unittest

from xpengmate.car_commands import CommandResult
from xpengmate.car_link import CarLink


class FakeClock:
    """Manually advanced monotonic clock."""

    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def _link(timeout=30.0):
    clock = FakeClock()
    return CarLink(clock=clock, receipt_timeout_s=timeout), clock


class TestBegin(unittest.TestCase):
    def test_auto_msg_id_counts_from_one(self):
        link, _ = _link()
        self.assertEqual(link.begin("lock"), "lock-1")
        self.assertEqual(link.begin("lock"), "lock-2")

    def test_explicit_msg_id_is_returned(self):
        link, _ = _link()
        self.assertEqual(link.begin("lock", msg_id="m-9"), "m-9")

    def test_registry_confirm_fields_by_default(self):
        # "lock" declares ("is_locked",) in the registry: a receipt
        # without it must not confirm.
        link, _ = _link()
        msg_id = link.begin("lock")
        self.assertIsNone(link.on_receipt(msg_id, {"other": 1}))
        self.assertEqual(link.pending_count, 1)

    def test_unknown_command_raises_key_error(self):
        link, _ = _link()
        with self.assertRaises(KeyError):
            link.begin("self_destruct")
        self.assertEqual(link.pending_count, 0)

    def test_explicit_confirm_fields_bypass_registry(self):
        link, _ = _link()
        msg_id = link.begin("custom", confirm_fields=("done",))
        self.assertIsNone(link.on_receipt(msg_id, {"other": 1}))
        outcome = link.on_receipt(msg_id, {"done": True})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_duplicate_msg_id_raises_value_error(self):
        link, _ = _link()
        link.begin("lock", msg_id="dup")
        with self.assertRaises(ValueError):
            link.begin("unlock", msg_id="dup")
        self.assertEqual(link.pending_count, 1)


class TestOnReceipt(unittest.TestCase):
    def test_partial_receipt_stays_pending_then_completes(self):
        link, _ = _link()
        msg_id = link.begin("lock", confirm_fields=("is_locked", "ready"))
        self.assertIsNone(link.on_receipt(msg_id, {"is_locked": True}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt(msg_id, {"ready": True})
        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.command_id, "lock")
        self.assertEqual(outcome.msg_id, msg_id)
        self.assertEqual(outcome.result, CommandResult.SUCCESS)
        # Both segments accumulated, not just the last one.
        self.assertEqual(outcome.fields, {"is_locked": True, "ready": True})
        self.assertEqual(link.pending_count, 0)

    def test_false_and_zero_values_confirm(self):
        # Present-but-falsy is still present: only None means absent.
        link, _ = _link()
        msg_id = link.begin("climate_off")
        outcome = link.on_receipt(msg_id, {"is_climate_on": False})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_none_value_does_not_confirm(self):
        link, _ = _link()
        msg_id = link.begin("lock")
        self.assertIsNone(link.on_receipt(msg_id, {"is_locked": None}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt(msg_id, {"is_locked": True})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_empty_confirm_fields_succeed_on_first_receipt(self):
        # "find_vehicle" declares () in the registry.
        link, _ = _link()
        msg_id = link.begin("find_vehicle")
        outcome = link.on_receipt(msg_id, {"anything": 1})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)
        self.assertEqual(outcome.fields, {"anything": 1})
        self.assertEqual(link.pending_count, 0)

    def test_unknown_msg_id_is_ignored(self):
        link, _ = _link()
        self.assertIsNone(link.on_receipt("nope", {"is_locked": True}))
        self.assertEqual(link.pending_count, 0)

    def test_receipt_after_settlement_is_ignored(self):
        link, _ = _link()
        msg_id = link.begin("find_vehicle")
        link.on_receipt(msg_id, {"anything": 1})
        self.assertIsNone(link.on_receipt(msg_id, {"anything": 2}))


class TestValueDirection(unittest.TestCase):
    def test_lock_wrong_direction_stays_pending_then_unconfirmed(self):
        link, clock = _link(timeout=30.0)
        msg_id = link.begin("lock")
        # lockStatus=0 (unlocked) must never settle SUCCESS for lock.
        self.assertIsNone(link.on_receipt(msg_id, {"is_locked": False}))
        self.assertEqual(link.pending_count, 1)
        clock.now += 31.0
        outcomes = link.poll_timeouts()
        self.assertEqual([o.result for o in outcomes],
                         [CommandResult.UNCONFIRMED])
        self.assertEqual(outcomes[0].fields, {"is_locked": False})

    def test_lock_right_direction_confirms(self):
        link, _ = _link()
        msg_id = link.begin("lock")
        self.assertIsNone(link.on_receipt(msg_id, {"is_locked": False}))
        outcome = link.on_receipt(msg_id, {"is_locked": True})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_unlock_requires_unlocked(self):
        link, _ = _link()
        msg_id = link.begin("unlock")
        self.assertIsNone(link.on_receipt(msg_id, {"is_locked": True}))
        outcome = link.on_receipt(msg_id, {"is_locked": False})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_wire_vocabulary_lock_status(self):
        link, _ = _link()
        msg_id = link.begin("lock")
        self.assertIsNone(link.on_receipt(msg_id, {"lockStatus": 0}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt(msg_id, {"lockStatus": 1})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_wire_vocabulary_climate_off_rejects_on(self):
        link, _ = _link()
        msg_id = link.begin("climate_off")
        self.assertIsNone(link.on_receipt(msg_id, {"acStatus": 1}))
        outcome = link.on_receipt(msg_id, {"acStatus": 0})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_charging_direction(self):
        link, _ = _link()
        msg_id = link.begin("start_charging")
        self.assertIsNone(link.on_receipt(msg_id, {"chargeStatus": 0}))
        outcome = link.on_receipt(msg_id, {"chargeStatus": 1})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)
        msg_id = link.begin("stop_charging")
        self.assertIsNone(link.on_receipt(msg_id, {"is_charging": True}))
        outcome = link.on_receipt(msg_id, {"is_charging": False})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_set_temperature_target_match_within_tolerance(self):
        link, _ = _link()
        msg_id = link.begin(
            "set_temperature", expected={"climate_temp": 24.0})
        outcome = link.on_receipt(msg_id, {"climate_temp": 24.4})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_set_temperature_target_mismatch_stays_pending(self):
        link, _ = _link()
        msg_id = link.begin(
            "set_temperature", expected={"climate_temp": 24.0})
        self.assertIsNone(link.on_receipt(msg_id, {"climate_temp": 26.0}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt(msg_id, {"acTemperature": 24.0})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)

    def test_set_temperature_without_target_never_confirms(self):
        link, _ = _link()
        msg_id = link.begin("set_temperature")
        self.assertIsNone(link.on_receipt(msg_id, {"climate_temp": 24.0}))
        self.assertEqual(link.pending_count, 1)

    def test_expected_override_replaces_registry_direction(self):
        link, _ = _link()
        msg_id = link.begin("lock", expected={"is_locked": False})
        outcome = link.on_receipt(msg_id, {"is_locked": False})
        assert outcome is not None
        self.assertEqual(outcome.result, CommandResult.SUCCESS)


class TestPollTimeouts(unittest.TestCase):
    def test_exactly_at_timeout_is_not_expired(self):
        link, clock = _link(timeout=30.0)
        link.begin("lock")
        clock.now = 130.0  # exactly timeout after begin at 100.0
        self.assertEqual(link.poll_timeouts(), [])
        self.assertEqual(link.pending_count, 1)

    def test_strictly_past_timeout_is_unconfirmed(self):
        link, clock = _link(timeout=30.0)
        msg_id = link.begin("lock", confirm_fields=("is_locked", "ready"))
        link.on_receipt(msg_id, {"is_locked": True})
        clock.now = 130.001
        outcomes = link.poll_timeouts()
        self.assertEqual(len(outcomes), 1)
        outcome = outcomes[0]
        self.assertEqual(outcome.msg_id, msg_id)
        self.assertEqual(outcome.result, CommandResult.UNCONFIRMED)
        # The partial receipt is carried into the outcome.
        self.assertEqual(outcome.fields, {"is_locked": True})
        self.assertEqual(link.pending_count, 0)
        self.assertEqual(link.poll_timeouts(), [])

    def test_only_expired_commands_settle(self):
        link, clock = _link(timeout=30.0)
        old = link.begin("lock")
        clock.now = 120.0
        young = link.begin("unlock")
        clock.now = 131.0  # old is 31s in, young is 11s in
        outcomes = link.poll_timeouts()
        self.assertEqual([o.msg_id for o in outcomes], [old])
        self.assertEqual(link.pending_count, 1)
        self.assertIsNotNone(link.on_receipt(young, {"is_locked": False}))


class TestFail(unittest.TestCase):
    def test_fail_settles_one_command(self):
        link, _ = _link()
        msg_id = link.begin("lock")
        outcome = link.fail(msg_id)
        assert outcome is not None
        self.assertEqual(outcome.command_id, "lock")
        self.assertEqual(outcome.msg_id, msg_id)
        self.assertEqual(outcome.result, CommandResult.FAILED)
        self.assertEqual(link.pending_count, 0)

    def test_fail_unknown_msg_id_returns_none(self):
        link, _ = _link()
        self.assertIsNone(link.fail("nope"))

    def test_fail_all_settles_everything(self):
        link, _ = _link()
        first = link.begin("lock")
        second = link.begin("unlock")
        outcomes = link.fail_all()
        self.assertEqual([o.msg_id for o in outcomes], [first, second])
        self.assertEqual(
            [o.result for o in outcomes],
            [CommandResult.FAILED, CommandResult.FAILED],
        )
        self.assertEqual(link.pending_count, 0)
        self.assertEqual(link.fail_all(), [])


class TestPendingCount(unittest.TestCase):
    def test_transitions_across_the_lifecycle(self):
        link, clock = _link(timeout=10.0)
        self.assertEqual(link.pending_count, 0)
        lock = link.begin("lock")
        self.assertEqual(link.pending_count, 1)
        whistle = link.begin("whistle")
        self.assertEqual(link.pending_count, 2)
        link.on_receipt(lock, {"is_locked": True})
        self.assertEqual(link.pending_count, 1)
        link.fail(whistle)
        self.assertEqual(link.pending_count, 0)
        link.begin("unlock")
        self.assertEqual(link.pending_count, 1)
        clock.now += 11.0
        link.poll_timeouts()
        self.assertEqual(link.pending_count, 0)


if __name__ == "__main__":
    unittest.main()
