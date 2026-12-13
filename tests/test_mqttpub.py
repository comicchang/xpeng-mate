"""Fixture tests for the read-only MQTT publisher and HA discovery builder.

No broker is contacted. A recording fake client stands in for paho's
``Client.publish``. The fixture VIN and UID are synthetic and must never appear
in any topic or payload.
"""

import json
import re
import unittest

from xpengmate import mqttpub

ALIAS = "car-a"
#: Synthetic sentinel standing in for a VIN. Deliberately NOT VIN-shaped:
#: redline R2 bans VIN-shaped literals even when synthetic.
FIXTURE_VIN = "SYNTH-VIN-0001"
#: Synthetic UID fixture.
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


class _FakeClient:
    def __init__(self):
        self.calls = []

    def publish(self, topic, payload, retain=False):
        self.calls.append((topic, payload, retain))


class _PublishResult:
    """Stands in for paho-mqtt's MQTTMessageInfo; only ``rc`` is read."""

    def __init__(self, rc):
        self.rc = rc


class _ResultClient(_FakeClient):
    """Records every call and returns ``results[i]`` for the i-th call."""

    def __init__(self, results):
        super().__init__()
        self._results = list(results)

    def publish(self, topic, payload, retain=False):
        index = len(self.calls)
        super().publish(topic, payload, retain=retain)
        return self._results[index] if index < len(self._results) else None


class StateMessageTests(unittest.TestCase):
    def test_single_retained_message_on_state_topic(self):
        msgs = mqttpub.build_state_messages(ALIAS, STATE)
        self.assertEqual(len(msgs), 1)
        topic, payload, retain = msgs[0]
        self.assertEqual(topic, "xpeng/car-a/state")
        self.assertTrue(retain)
        self.assertIsInstance(payload, str)

    def test_payload_schema_and_types(self):
        _, payload, _ = mqttpub.build_state_messages(ALIAS, STATE)[0]
        body = json.loads(payload)
        self.assertEqual(body["soc"], 81.5)
        self.assertEqual(body["mileage"], 21375.0)
        self.assertEqual(body["range_km"], 402.0)
        self.assertIs(body["locked"], True)
        self.assertIs(body["charging"], False)
        self.assertTrue(set(body) <= set(mqttpub.STATE_KEYS))

    def test_missing_and_none_values_are_omitted_not_invented(self):
        _, payload, _ = mqttpub.build_state_messages(
            ALIAS, {"soc": 50, "mileage": None})[0]
        self.assertEqual(json.loads(payload), {"soc": 50})

    def test_all_missing_yields_empty_object(self):
        _, payload, _ = mqttpub.build_state_messages(ALIAS, {})[0]
        self.assertEqual(payload, "{}")

    def test_non_whitelisted_keys_are_dropped(self):
        leaky = dict(STATE, vin=FIXTURE_VIN, uid=FIXTURE_UID, access_token="x")
        _, payload, _ = mqttpub.build_state_messages(ALIAS, leaky)[0]
        self.assertNotIn("vin", payload)
        self.assertNotIn("uid", payload)
        self.assertNotIn("access_token", payload)
        self.assertNotIn(FIXTURE_VIN, payload)
        self.assertNotIn(FIXTURE_UID, payload)

    def test_fractional_precision_is_not_mistaken_for_uid(self):
        _, payload, _ = mqttpub.build_state_messages(ALIAS, {"soc": 81.23456789012345})[0]
        self.assertEqual(json.loads(payload), {"soc": 81.23456789012345})

    def test_tire_keys_are_whitelisted_and_pass_through_raw(self):
        # Unit is unverified: values ride verbatim, no conversion, and
        # a missing corner is omitted rather than invented.
        state = {"tire_fl": 30.1, "tire_fr": 30.2, "tire_rl": 30.3,
                 "tire_rr": 30.4, "vin": "ignored"}
        _, payload, _ = mqttpub.build_state_messages(ALIAS, state)[0]
        self.assertEqual(json.loads(payload), {
            "tire_fl": 30.1, "tire_fr": 30.2,
            "tire_rl": 30.3, "tire_rr": 30.4})
        _, payload, _ = mqttpub.build_state_messages(
            ALIAS, {"tire_fl": 30.1, "tire_rr": None})[0]
        self.assertEqual(json.loads(payload), {"tire_fl": 30.1})


class AvailabilityTests(unittest.TestCase):
    def test_online_and_offline_payloads(self):
        self.assertEqual(mqttpub.build_availability(ALIAS),
                         ("xpeng/car-a/availability", "online", True))
        self.assertEqual(mqttpub.build_availability(ALIAS, online=False),
                         ("xpeng/car-a/availability", "offline", True))

    def test_lwt_is_offline_retained_on_availability_topic(self):
        self.assertEqual(mqttpub.build_lwt(ALIAS),
                         ("xpeng/car-a/availability", "offline", True))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.msgs = mqttpub.build_discovery_messages(ALIAS, "My XPeng")
        self.configs = {
            topic: json.loads(payload) for topic, payload, _ in self.msgs
        }

    def test_all_discovery_messages_are_retained_json_objects(self):
        self.assertTrue(self.msgs)
        for topic, payload, retain in self.msgs:
            self.assertTrue(retain, topic)
            self.assertIsInstance(json.loads(payload), dict, topic)

    def test_component_set_is_read_only_subset(self):
        components = {t.split("/")[1] for t, _, _ in self.msgs}
        self.assertEqual(components, {"sensor", "binary_sensor"})
        self.assertTrue(components <= mqttpub.DISCOVERY_COMPONENTS)

    def test_no_control_components_anywhere(self):
        for topic, payload, _ in self.msgs:
            parts = topic.split("/")
            self.assertNotIn(parts[1], {"lock", "switch", "button"}, topic)
            self.assertNotIn('"command_topic"', payload)
            self.assertNotIn('"press_topic"', payload)
            self.assertNotIn('"payload_lock"', payload)

    def test_discovery_topic_shape(self):
        for topic, _, _ in self.msgs:
            self.assertRegex(
                topic,
                r"^homeassistant/(sensor|binary_sensor)/xpeng_car_a/[a-z_]+/config$",
            )

    def test_config_schema_points_at_state_and_availability(self):
        for config in self.configs.values():
            self.assertEqual(config["state_topic"], "xpeng/car-a/state")
            self.assertEqual(config["availability_topic"], "xpeng/car-a/availability")
            self.assertEqual(config["payload_available"], "online")
            self.assertEqual(config["payload_not_available"], "offline")
            self.assertIn("value_json.", config["value_template"])
            self.assertEqual(config["device"]["name"], "My XPeng")
            self.assertEqual(config["device"]["identifiers"], ["xpeng_car_a"])

    def test_binary_templates_render_nothing_when_key_missing(self):
        for config in self.configs.values():
            if config["unique_id"].endswith(("_locked", "_charging")):
                self.assertIn("is defined", config["value_template"])

    def test_unique_id_is_stable_and_alias_derived(self):
        again = mqttpub.build_discovery_messages(ALIAS, "Renamed car")
        ids_first = sorted(json.loads(p)["unique_id"] for _, p, _ in self.msgs)
        ids_second = sorted(json.loads(p)["unique_id"] for _, p, _ in again)
        self.assertEqual(ids_first, ids_second)
        self.assertEqual(len(set(ids_first)), len(ids_first))
        self.assertIn("xpeng_car_a_soc", ids_first)
        other = mqttpub.build_discovery_messages("car-b", "Other")
        other_ids = {json.loads(p)["unique_id"] for _, p, _ in other}
        self.assertFalse(other_ids & set(ids_first))

    def test_unique_id_helper_matches_config(self):
        for _, payload, _ in self.msgs:
            config = json.loads(payload)
            expected = {mqttpub.unique_id(ALIAS, key) for key, *_ in mqttpub._ENTITIES}
            self.assertIn(config["unique_id"], expected)

    def test_tire_entities_are_sensors_with_no_unit_claim(self):
        # Unit [unverified]: discovery must not fill unit_of_measurement
        # or device_class for tire keys — a guessed unit (or HA's
        # unit-bound ``pressure`` device class) would assert a scale the
        # raw value has never been measured against.
        tire_topics = [t for t in self.configs if "/tire_" in t]
        self.assertEqual(len(tire_topics), 4)
        for topic in tire_topics:
            self.assertTrue(topic.startswith("homeassistant/sensor/"), topic)
            config = self.configs[topic]
            self.assertNotIn("unit_of_measurement", config)
            self.assertNotIn("device_class", config)
            self.assertIn("value_json.tire_", config["value_template"])
        keys = {mqttpub.unique_id(ALIAS, k) for k in
                ("tire_fl", "tire_fr", "tire_rl", "tire_rr")}
        self.assertTrue(keys <= {c["unique_id"] for c in
                                 self.configs.values()})


class CleanupTests(unittest.TestCase):
    def test_cleanup_is_empty_retained_on_every_discovery_topic(self):
        cleanup = mqttpub.build_discovery_cleanup(ALIAS)
        for topic, payload, retain in cleanup:
            self.assertEqual(payload, "")
            self.assertIs(retain, True)
        discovery_topics = {t for t, _, _ in mqttpub.build_discovery_messages(ALIAS, "X")}
        self.assertEqual({t for t, _, _ in cleanup}, discovery_topics)


class PublishTests(unittest.TestCase):
    def test_publish_forwards_topic_payload_and_retain(self):
        client = _FakeClient()
        messages = (
            mqttpub.build_state_messages(ALIAS, STATE)
            + [mqttpub.build_availability(ALIAS)]
        )
        self.assertEqual(mqttpub.publish(client, messages), 2)
        self.assertEqual(client.calls[0][0], "xpeng/car-a/state")
        self.assertIs(client.calls[1][2], True)

    def test_publish_rejects_non_str_payload(self):
        client = _FakeClient()
        with self.assertRaises(TypeError):
            mqttpub.publish(client, [("xpeng/car-a/state", b"{}", True)])
        self.assertEqual(client.calls, [])

    def test_publish_validates_whole_batch_before_sending(self):
        good = ("xpeng/car-a/state", "{}", True)
        bad_items = {
            "bytes payload": ("xpeng/car-a/availability", b"online", True),
            "non-bool retain": ("xpeng/car-a/availability", "online", 1),
            "non-str topic": (None, "online", True),
            "two-element item": ("xpeng/car-a/availability", "online"),
        }
        for name, bad in bad_items.items():
            with self.subTest(case=name):
                client = _FakeClient()
                with self.assertRaises(TypeError):
                    mqttpub.publish(client, [good, bad])
                self.assertEqual(client.calls, [])

    def test_nonzero_rc_on_result_object_raises_with_topic_and_stops(self):
        client = _ResultClient([_PublishResult(0), _PublishResult(4), _PublishResult(0)])
        messages = [
            ("xpeng/car-a/state", "{}", True),
            ("xpeng/car-a/availability", "online", True),
            ("xpeng/car-a/state", "{}", True),
        ]
        with self.assertRaises(RuntimeError) as ctx:
            mqttpub.publish(client, messages)
        self.assertIn("xpeng/car-a/availability", str(ctx.exception))
        self.assertIn("rc=4", str(ctx.exception))
        # The batch stops at the rejected message: the third is never handed over.
        self.assertEqual([t for t, _, _ in client.calls],
                         ["xpeng/car-a/state", "xpeng/car-a/availability"])

    def test_nonzero_rc_in_mid_tuple_raises(self):
        client = _ResultClient([(1, 7)])
        with self.assertRaisesRegex(RuntimeError, "xpeng/car-a/availability"):
            mqttpub.publish(client, [mqttpub.build_availability(ALIAS)])

    def test_zero_rc_and_results_without_rc_count_as_success(self):
        client = _ResultClient([_PublishResult(0), (0, 9), None, object()])
        messages = [mqttpub.build_availability(ALIAS)] * 4
        self.assertEqual(mqttpub.publish(client, messages), 4)
        self.assertEqual(len(client.calls), 4)


class PrivacyTests(unittest.TestCase):
    def test_no_vin_or_uid_in_any_topic_or_payload(self):
        everything = (
            mqttpub.build_state_messages(ALIAS, dict(STATE, vin=FIXTURE_VIN))
            + [mqttpub.build_availability(ALIAS), mqttpub.build_lwt(ALIAS)]
            + mqttpub.build_discovery_messages(ALIAS, "My XPeng")
            + mqttpub.build_discovery_cleanup(ALIAS)
        )
        for topic, payload, _ in everything:
            for secret in (FIXTURE_VIN, FIXTURE_UID):
                self.assertNotIn(secret, topic)
                self.assertNotIn(secret, payload)

    def test_negative_vin_as_alias_is_rejected(self):
        # Lowercase, so the slug rule passes and the VIN guard is what fires.
        vin_alias = VIN_SHAPED.lower()
        builders = {
            "state": lambda: mqttpub.build_state_messages(vin_alias, STATE),
            "discovery": lambda: mqttpub.build_discovery_messages(vin_alias, "My XPeng"),
            "cleanup": lambda: mqttpub.build_discovery_cleanup(vin_alias),
            "availability": lambda: mqttpub.build_availability(vin_alias),
            "lwt": lambda: mqttpub.build_lwt(vin_alias),
        }
        for name, build in builders.items():
            with self.subTest(builder=name):
                with self.assertRaisesRegex(ValueError, "looks like a VIN"):
                    build()

    def test_negative_vin_as_display_name_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "looks like a VIN"):
            mqttpub.build_discovery_messages(ALIAS, VIN_SHAPED)

    def test_uid_shaped_alias_and_display_name_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "looks like a UID"):
            mqttpub.build_state_messages("car-" + FIXTURE_UID, STATE)
        with self.assertRaisesRegex(ValueError, "looks like a UID"):
            mqttpub.build_discovery_messages(ALIAS, FIXTURE_UID)

    def test_uppercase_or_unsafe_alias_is_rejected(self):
        for bad in ("CAR-A", "car/a", "car a", "", "a" * 33):
            with self.assertRaises(ValueError, msg=bad):
                mqttpub.build_state_messages(bad, STATE)

    def test_vin_shaped_value_under_any_whitelisted_key_is_blocked(self):
        for key in mqttpub.STATE_KEYS:
            with self.subTest(key=key):
                leaky = dict(STATE, **{key: VIN_SHAPED})
                with self.assertRaisesRegex(ValueError, "looks like a VIN"):
                    mqttpub.build_state_messages(ALIAS, leaky)

    def test_uid_shaped_string_value_under_whitelisted_key_is_blocked(self):
        for key in mqttpub.STATE_KEYS:
            with self.subTest(key=key):
                leaky = dict(STATE, **{key: FIXTURE_UID})
                with self.assertRaisesRegex(ValueError, "looks like a UID"):
                    mqttpub.build_state_messages(ALIAS, leaky)


class StateValueShapeTests(unittest.TestCase):
    """The shape guard checks string values only; numeric and bool values pass."""

    def test_numeric_mileage_and_13_digit_timestamp_publish(self):
        for value in (12345678, 1700000000000):
            with self.subTest(value=value):
                _, payload, _ = mqttpub.build_state_messages(ALIAS, {"mileage": value})[0]
                self.assertEqual(json.loads(payload), {"mileage": value})

    def test_numeric_and_bool_values_bypass_shape_check(self):
        state = {"soc": int(FIXTURE_UID), "mileage": float(FIXTURE_UID),
                 "range_km": 402, "locked": True, "charging": False}
        _, payload, _ = mqttpub.build_state_messages(ALIAS, state)[0]
        self.assertEqual(json.loads(payload), state)

    def test_string_vin_shape_is_still_blocked(self):
        for value in (VIN_SHAPED, VIN_SHAPED.lower(), "vin=" + VIN_SHAPED):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "looks like a VIN"):
                    mqttpub.build_state_messages(ALIAS, {"mileage": value})

    def test_18_digit_string_is_uid_not_vin(self):
        with self.assertRaisesRegex(ValueError, "looks like a UID"):
            mqttpub.build_state_messages(ALIAS, {"mileage": "1" * 18})

    def test_16_digit_string_is_uid_not_vin(self):
        with self.assertRaisesRegex(ValueError, "looks like a UID"):
            mqttpub.build_state_messages(ALIAS, {"mileage": "1" * 16})

    def test_alnum_run_longer_than_17_is_not_vin(self):
        for value in ("S" * 18, VIN_SHAPED + "1"):
            with self.subTest(value=value):
                _, payload, _ = mqttpub.build_state_messages(ALIAS, {"mileage": value})[0]
                self.assertEqual(json.loads(payload), {"mileage": value})

    def test_long_digit_string_remains_uid(self):
        for value in ("1" * 8, "1" * 13, "1" * 40):
            with self.subTest(length=len(value)):
                with self.assertRaisesRegex(ValueError, "looks like a UID"):
                    mqttpub.build_state_messages(ALIAS, {"mileage": value})

    def test_seven_digit_string_is_below_uid_bound(self):
        _, payload, _ = mqttpub.build_state_messages(ALIAS, {"mileage": "1234567"})[0]
        self.assertEqual(json.loads(payload), {"mileage": "1234567"})


if __name__ == "__main__":
    unittest.main()
