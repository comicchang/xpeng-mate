"""Behavioural tests for :class:`xpengmate.publisher.StatePublisher`.

The stub client only records ``publish`` calls. Assertions check what was sent
and in what order, not the stub's internals. No broker or socket is used.
Synthetic VIN and UID fixtures must never appear in any topic.
"""

import re
import unittest

from xpengmate import mqttpub
from xpengmate.publisher import StatePublisher

ALIAS = "car-a"
VEHICLE_NAME = "My XPeng"
#: Synthetic fixtures. Not real identifiers.
FIXTURE_VIN = "SYNTH-VIN-0001"  # deliberately not VIN-shaped (redline R2)
FIXTURE_UID = "9876543210987"
#: Runtime-composed VIN shape (17 characters). Never written as a literal (redline R2).
VIN_SHAPED = "L" + "S" * 16

STATE = {
    "soc": 81.5,
    "mileage": 21375.0,
    "range_km": 402.0,
    "locked": True,
    "charging": False,
}
STATE_TOPIC = "xpeng/car-a/state"
AVAIL_TOPIC = "xpeng/car-a/availability"
DISCOVERY_COUNT = len(mqttpub.build_discovery_messages(ALIAS, VEHICLE_NAME))


class _PublishResult:
    """Stands in for paho-mqtt's MQTTMessageInfo; only ``rc`` is read."""

    def __init__(self, rc):
        self.rc = rc


class RecordingClient:
    """Records successful ``publish`` calls. Can raise or return a non-zero rc on the Nth call."""

    def __init__(self, fail_on=None, error=None, rc_on=None, rc=4):
        self.calls = []
        self._fail_on = fail_on
        self._error = error or ConnectionError("broker gone")
        self._rc_on = rc_on
        self._rc = rc

    def publish(self, topic, payload, retain=False):
        index = len(self.calls)
        if self._fail_on is not None and index == self._fail_on:
            self._fail_on = None
            raise self._error
        if self._rc_on is not None and index == self._rc_on:
            self._rc_on = None
            return _PublishResult(self._rc)
        self.calls.append((topic, payload, retain))
        return _PublishResult(0)

    def topics(self):
        return [t for t, _, _ in self.calls]

    def clear(self):
        self.calls = []


class _Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def _state_payloads(client):
    return [p for t, p, _ in client.calls if t == STATE_TOPIC]


class FirstSyncTests(unittest.TestCase):
    def test_first_sync_publishes_discovery_then_online_then_full_state(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        n = pub.sync(STATE)

        self.assertEqual(n, DISCOVERY_COUNT + 2)
        self.assertEqual(len(client.calls), DISCOVERY_COUNT + 2)
        # Discovery first, then availability, then state, in that order.
        self.assertTrue(all(t.startswith("homeassistant/") for t in client.topics()[:DISCOVERY_COUNT]))
        self.assertEqual(client.calls[-2], (AVAIL_TOPIC, "online", True))
        self.assertEqual(client.calls[-1][0], STATE_TOPIC)
        self.assertTrue(pub.online)

    def test_first_state_payload_is_full_whitelisted_snapshot(self):
        client = RecordingClient()
        StatePublisher(client, ALIAS, VEHICLE_NAME).sync(STATE)
        payloads = _state_payloads(client)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0], mqttpub.build_state_messages(ALIAS, STATE)[0][1])
        self.assertTrue(client.calls[-1][2], "state must be retained")

    def test_discovery_sent_only_once_per_session(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        pub.mark_offline()
        client.clear()
        pub.sync(STATE)
        self.assertFalse(any(t.startswith("homeassistant/") for t in client.topics()))


class DiffTests(unittest.TestCase):
    def test_identical_snapshot_publishes_nothing(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.sync(dict(STATE)), 0)
        self.assertEqual(client.calls, [])

    def test_extra_non_whitelisted_keys_do_not_trigger_publish(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.sync({**STATE, "vin": FIXTURE_VIN, "uid": FIXTURE_UID}), 0)
        self.assertEqual(client.calls, [])

    def test_single_changed_key_publishes_one_state_message(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.sync({**STATE, "soc": 80.0}), 1)
        self.assertEqual(client.topics(), [STATE_TOPIC])
        # Retained state is one JSON object, so the payload is the complete snapshot.
        expected = mqttpub.build_state_messages(ALIAS, {**STATE, "soc": 80.0})[0][1]
        self.assertEqual(client.calls[0][1], expected)

    def test_key_removed_to_none_counts_as_change(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.sync({**STATE, "charging": None}), 1)
        self.assertNotIn("charging", client.calls[0][1])

    def test_changed_sync_does_not_resend_availability(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        pub.sync({**STATE, "locked": False})
        self.assertNotIn(AVAIL_TOPIC, client.topics())


class OfflineTests(unittest.TestCase):
    def test_mark_offline_publishes_offline_once(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.mark_offline(), 1)
        self.assertEqual(client.calls, [(AVAIL_TOPIC, "offline", True)])
        self.assertFalse(pub.online)
        client.clear()
        self.assertEqual(pub.mark_offline(), 0)
        self.assertEqual(client.calls, [])

    def test_mark_offline_before_any_sync_is_noop(self):
        client = RecordingClient()
        self.assertEqual(StatePublisher(client, ALIAS, VEHICLE_NAME).mark_offline(), 0)
        self.assertEqual(client.calls, [])

    def test_resync_after_offline_republishes_full_state_and_online(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        pub.mark_offline()
        client.clear()
        pub.sync(STATE)  # identical to pre-offline snapshot, still republished
        self.assertEqual(client.calls[0], (AVAIL_TOPIC, "online", True))
        self.assertEqual(client.topics()[-1], STATE_TOPIC)
        self.assertTrue(pub.online)


class CloseTests(unittest.TestCase):
    def test_close_goes_offline_without_cleanup_by_default(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.close(), 1)
        self.assertEqual(client.calls, [(AVAIL_TOPIC, "offline", True)])

    def test_close_with_cleanup_empties_every_discovery_topic(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.close(cleanup_discovery=True), 1 + DISCOVERY_COUNT)
        cleanup = [c for c in client.calls if c[0].startswith("homeassistant/")]
        self.assertEqual(len(cleanup), DISCOVERY_COUNT)
        self.assertTrue(all(p == "" and r is True for _, p, r in cleanup))
        expected_topics = {t for t, _, _ in mqttpub.build_discovery_cleanup(ALIAS)}
        self.assertEqual({t for t, _, _ in cleanup}, expected_topics)

    def test_sync_after_cleanup_sends_discovery_again(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        pub.close(cleanup_discovery=True)
        client.clear()
        pub.sync(STATE)
        self.assertEqual(sum(t.startswith("homeassistant/") for t in client.topics()), DISCOVERY_COUNT)

    def test_close_is_idempotent(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        pub.close(cleanup_discovery=True)
        client.clear()
        self.assertEqual(pub.close(cleanup_discovery=True), 0)
        self.assertEqual(client.calls, [])


class FailureTests(unittest.TestCase):
    def test_publish_error_propagates_unchanged(self):
        err = ConnectionError("broker gone")
        client = RecordingClient(fail_on=0, error=err)
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        with self.assertRaises(ConnectionError) as ctx:
            pub.sync(STATE)
        self.assertIs(ctx.exception, err)

    def test_failed_state_publish_is_not_replayed_by_same_call(self):
        # Discovery (5) and availability (1) succeed; the state publish (call index 6) fails.
        client = RecordingClient(fail_on=DISCOVERY_COUNT + 1)
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        with self.assertRaises(ConnectionError):
            pub.sync(STATE)
        self.assertEqual(len(client.calls), DISCOVERY_COUNT + 1)
        self.assertNotIn(STATE_TOPIC, client.topics())

    def test_next_sync_after_failed_state_sends_full_snapshot(self):
        client = RecordingClient(fail_on=DISCOVERY_COUNT + 1)
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        with self.assertRaises(ConnectionError):
            pub.sync(STATE)
        client.clear()
        self.assertEqual(pub.sync(STATE), 1)
        self.assertEqual(client.topics(), [STATE_TOPIC])

    def test_failed_offline_publish_propagates_and_keeps_online(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client._fail_on = len(client.calls)
        with self.assertRaises(ConnectionError):
            pub.mark_offline()
        self.assertTrue(pub.online)

    def test_failed_diff_publish_is_not_marked_as_sent(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client._fail_on = len(client.calls)
        with self.assertRaises(ConnectionError):
            pub.sync({**STATE, "soc": 10.0})
        client.clear()
        self.assertEqual(pub.sync({**STATE, "soc": 10.0}), 1)

    def test_nonzero_rc_raises_runtime_error_naming_the_topic(self):
        first_topic = mqttpub.build_discovery_messages(ALIAS, VEHICLE_NAME)[0][0]
        client = RecordingClient(rc_on=0)
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        with self.assertRaisesRegex(RuntimeError, re.escape(first_topic)):
            pub.sync(STATE)
        self.assertEqual(client.calls, [])
        self.assertFalse(pub.online)

    def test_nonzero_rc_on_state_keeps_confirmed_baseline(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        client._rc_on = 0  # the broker rejects the next publish
        with self.assertRaises(RuntimeError):
            pub.sync({**STATE, "soc": 10.0})
        self.assertEqual(client.calls, [])
        # The broker never accepted soc=10, so the old snapshot is still the baseline.
        self.assertEqual(pub.sync(dict(STATE)), 0)
        self.assertEqual(client.calls, [])
        self.assertEqual(pub.sync({**STATE, "soc": 10.0}), 1)
        self.assertEqual(client.topics(), [STATE_TOPIC])

    def test_nonzero_rc_on_availability_keeps_offline_and_retries(self):
        client = RecordingClient(rc_on=DISCOVERY_COUNT)
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        with self.assertRaises(RuntimeError):
            pub.sync(STATE)
        self.assertFalse(pub.online)
        self.assertEqual(len(client.calls), DISCOVERY_COUNT)
        client.clear()
        # Discovery was confirmed, so the retry sends availability and state only.
        self.assertEqual(pub.sync(STATE), 2)
        self.assertEqual(client.topics(), [AVAIL_TOPIC, STATE_TOPIC])
        self.assertTrue(pub.online)


class DebounceTests(unittest.TestCase):
    def test_change_inside_min_interval_is_deferred_then_published(self):
        clock = _Clock(100.0)
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME, clock=clock, min_interval=5.0)
        pub.sync(STATE)
        client.clear()

        clock.t = 102.0
        self.assertEqual(pub.sync({**STATE, "soc": 70.0}), 0)
        self.assertEqual(client.calls, [])

        clock.t = 105.0
        self.assertEqual(pub.sync({**STATE, "soc": 70.0}), 1)
        self.assertEqual(client.topics(), [STATE_TOPIC])

    def test_deferred_change_reverted_to_baseline_sends_nothing(self):
        clock = _Clock(0.0)
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME, clock=clock, min_interval=5.0)
        pub.sync(STATE)
        client.clear()
        clock.t = 1.0
        pub.sync({**STATE, "soc": 70.0})
        clock.t = 2.0
        self.assertEqual(pub.sync(STATE), 0)
        self.assertEqual(client.calls, [])

    def test_min_interval_does_not_delay_first_state_or_availability(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME, clock=_Clock(0.0), min_interval=60.0)
        self.assertGreater(pub.sync(STATE), 0)

    def test_negative_min_interval_rejected(self):
        with self.assertRaises(ValueError):
            StatePublisher(RecordingClient(), ALIAS, VEHICLE_NAME, min_interval=-1.0)


class ConstructionTests(unittest.TestCase):
    def test_vin_like_vehicle_name_rejected_at_construction(self):
        # Composed at runtime: redline R2 bans VIN-shaped literals in source.
        vin_shaped = "L" + "S" * 16
        with self.assertRaisesRegex(ValueError, "looks like a VIN"):
            StatePublisher(RecordingClient(), ALIAS, vin_shaped)

    def test_vin_like_alias_rejected_at_construction(self):
        vin_shaped = "L" + "S" * 16  # composed at runtime (redline R2)
        with self.assertRaisesRegex(ValueError, "looks like a VIN"):
            StatePublisher(RecordingClient(), vin_shaped.lower(), VEHICLE_NAME)

    def test_uid_like_vehicle_name_rejected_at_construction(self):
        with self.assertRaisesRegex(ValueError, "looks like a UID"):
            StatePublisher(RecordingClient(), ALIAS, FIXTURE_UID)


class ValidationTests(unittest.TestCase):
    def test_vin_shaped_state_value_is_rejected_before_any_send(self):
        # Discovery and availability would both go out before the state message is
        # built, so validation has to happen first.
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        with self.assertRaisesRegex(ValueError, "looks like a VIN"):
            pub.sync(dict(STATE, soc=VIN_SHAPED))
        self.assertEqual(client.calls, [])
        self.assertFalse(pub.online)

    def test_invalid_value_is_rejected_even_when_online(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(STATE)
        client.clear()
        with self.assertRaisesRegex(ValueError, "looks like a VIN"):
            pub.sync({**STATE, "locked": VIN_SHAPED})
        self.assertEqual(client.calls, [])
        self.assertTrue(pub.online)
        # The confirmed baseline is untouched, so the valid snapshot is still a no-op.
        self.assertEqual(pub.sync(dict(STATE)), 0)


class PrivacyAndReadOnlyTests(unittest.TestCase):
    def _all_publishes(self):
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME, clock=_Clock(0.0))
        pub.sync({**STATE, "vin": FIXTURE_VIN, "uid": FIXTURE_UID})
        pub.sync({**STATE, "soc": 1.0, "uid": FIXTURE_UID})
        pub.mark_offline()
        pub.sync(STATE)
        pub.close(cleanup_discovery=True)
        return client.calls

    def test_no_vin_or_uid_in_any_topic(self):
        for topic, _, _ in self._all_publishes():
            self.assertNotIn(FIXTURE_VIN, topic)
            self.assertNotIn(FIXTURE_VIN.lower(), topic)
            self.assertNotIn(FIXTURE_UID, topic)
            self.assertIsNone(re.search(r"[A-HJ-NPR-Za-hj-npr-z0-9]{17}", topic))

    def test_no_vin_or_uid_in_any_payload(self):
        for _, payload, _ in self._all_publishes():
            self.assertNotIn(FIXTURE_VIN, payload)
            self.assertNotIn(FIXTURE_UID, payload)

    def test_no_control_components_published(self):
        for topic, _, _ in self._all_publishes():
            self.assertNotRegex(topic, r"^homeassistant/(lock|switch|button)/")
            self.assertNotIn("/lock/", topic)
            self.assertNotIn("/switch/", topic)
            self.assertNotIn("/button/", topic)

    def test_discovery_components_are_sensors_only(self):
        components = {t.split("/")[1] for t, _, _ in self._all_publishes() if t.startswith("homeassistant/")}
        self.assertEqual(components, {"sensor", "binary_sensor"})

    def test_vin_or_uid_shaped_value_under_whitelisted_key_is_blocked(self):
        cases = (("soc", VIN_SHAPED), ("soc", FIXTURE_UID))
        for key, value in cases:
            with self.subTest(key=key, value_type=type(value).__name__):
                client = RecordingClient()
                pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
                with self.assertRaises(ValueError):
                    pub.sync(dict(STATE, **{key: value}))
                self.assertEqual(client.calls, [])

    def test_numeric_values_pass_the_shape_guard(self):
        # Documented trade-off: shape guards apply to strings only — a numeric
        # reading such as mileage 12345678 is data, not an identifier.
        client = RecordingClient()
        pub = StatePublisher(client, ALIAS, VEHICLE_NAME)
        pub.sync(dict(STATE, mileage=12345678))
        self.assertTrue(client.calls)


if __name__ == "__main__":
    unittest.main()
