"""Pure-function tests for MQTT B inbound telemetry parsing (hermetic)."""

import json

from xpengmate.mqtt_inbound import (
    TelemetryAccumulator,
    parse_telemetry,
    topic_matches,
)

TOPIC = "xpeng/car-a/telemetry"


def _payload(obj) -> bytes:
    return json.dumps(obj).encode()


def test_normal_json_maps_state_keys_only():
    parsed = parse_telemetry(
        _payload({"soc": 81.5, "mileage": 12345, "range_km": 400,
                  "locked": True, "charging": 0, "vin": "ignored",
                  "soc_unit": "ignored"}),
        TOPIC)
    assert parsed == {
        "state": {"soc": 81.5, "mileage": 12345, "range_km": 400,
                  "locked": True, "charging": False},
        "tire": None,
        "msg_id": None,
    }


def test_tire_fields_flat_and_nested():
    flat = parse_telemetry(
        _payload({"tire_fl": 2.4, "tire_fr": 2.5, "tire_rl": 2.3,
                  "tire_rr": 2.6}), TOPIC)
    assert flat["tire"] == {"tire_fl": 2.4, "tire_fr": 2.5,
                            "tire_rl": 2.3, "tire_rr": 2.6}
    nested = parse_telemetry(
        _payload({"tpms": {"tpms_pressure_fl": 2.4,
                           "tpms_pressure_rr": 2.6}}), TOPIC)
    assert nested["tire"] == {"tire_fl": 2.4, "tire_rr": 2.6}
    assert nested["state"] == {}


def test_bad_json_returns_none_not_raise():
    assert parse_telemetry(b"not-json{", TOPIC) is None
    assert parse_telemetry(b"[1, 2]", TOPIC) is None
    assert parse_telemetry(b"\xff\xfe", TOPIC) is None
    assert parse_telemetry(None, TOPIC) is None


def test_unknown_topic_rejected_when_allowlist_given():
    allowed = ["xpeng/+/telemetry"]
    assert parse_telemetry(_payload({"soc": 1}), "other/topic",
                           allowed) is None
    assert parse_telemetry(_payload({"soc": 1}), TOPIC,
                           allowed) is not None
    assert topic_matches("xpeng/+/telemetry", TOPIC)
    assert topic_matches("xpeng/#", "xpeng/a/b/c")
    assert not topic_matches("xpeng/+/telemetry", "xpeng/a/other")


def test_msg_id_extraction():
    parsed = parse_telemetry(_payload({"msg_id": "cmd-7", "soc": 50}), TOPIC)
    assert parsed["msg_id"] == "cmd-7"
    parsed_int = parse_telemetry(_payload({"msgId": 42}), TOPIC)
    assert parsed_int["msg_id"] == "42"


def test_ill_typed_fields_dropped():
    parsed = parse_telemetry(
        _payload({"soc": "high", "locked": "yes", "mileage": True}), TOPIC)
    assert parsed == {"state": {}, "tire": None, "msg_id": None}


def test_accumulator_merges_and_counts():
    acc = TelemetryAccumulator()
    assert acc.apply(parse_telemetry(
        _payload({"soc": 40, "tire_fl": 2.1, "msg_id": "m1"}), TOPIC))
    assert not acc.apply(None)
    assert acc.received == 2 and acc.parsed_ok == 1 and acc.errors == 1
    assert acc.merged_state({"soc": 1, "mileage": 9}) == {
        "soc": 40, "mileage": 9, "tire_fl": 2.1}
    assert acc.tire == {"tire_fl": 2.1}
    assert acc.receipt_fields(
        parse_telemetry(_payload({"soc": 40, "tire_fl": 2.1}), TOPIC)) == {
        "soc": 40, "tire_fl": 2.1}


def test_tire_keys_align_with_publish_whitelist_and_storage_columns():
    # One spelling everywhere: inbound emit == mqttpub whitelist subset ==
    # vehicle_states columns the daemon writes them back into.
    from xpengmate import mqttpub
    from xpengmate.mqtt_inbound import TIRE_KEYS
    from xpengmate.storage import TIRE_PRESSURE_COLUMNS

    assert TIRE_KEYS == ("tire_fl", "tire_fr", "tire_rl", "tire_rr")
    assert set(TIRE_KEYS) <= set(mqttpub.STATE_KEYS)
    assert set(TIRE_KEYS) == set(TIRE_PRESSURE_COLUMNS)


def test_tire_keys_never_leak_into_state():
    parsed = parse_telemetry(
        _payload({"soc": 50, "tire_fl": 2.4, "tire_rr": 2.6}), TOPIC)
    assert parsed["state"] == {"soc": 50}
    assert parsed["tire"] == {"tire_fl": 2.4, "tire_rr": 2.6}
