"""Hermetic tests for the subscribe adapter with a fake paho client.

No broker and no paho-mqtt required: the fake client is injected through
``client_factory`` and records connect/subscribe calls. If paho is absent
the module still imports (lazy import) — nothing here skips on paho.
"""

import json
from types import SimpleNamespace

from xpengmate.mqtt_sub import PahoMqttSubscriber, parse_topics

TOPICS = ["xpeng/+/telemetry"]
TOPIC = "xpeng/car-a/telemetry"


class _FakeClient:
    def __init__(self, client_id):
        self.client_id = client_id
        self.subscribed = []
        self.connected_calls = []
        self.loop_started = False
        self.disconnected = False
        self.on_message = None

    def username_pw_set(self, username, password):
        self.username = username

    def connect(self, host, port, keepalive):
        self.connected_calls.append((host, port, keepalive))
        return 0

    def subscribe(self, topic):
        self.subscribed.append(topic)

    def loop_start(self):
        self.loop_started = True

    def is_connected(self):
        return bool(self.connected_calls)

    def disconnect(self):
        self.disconnected = True

    def loop_stop(self):
        pass


def _subscriber(on_parsed=None):
    made = []

    def factory(client_id):
        client = _FakeClient(client_id)
        made.append(client)
        return client

    sub = PahoMqttSubscriber("broker.invalid", 1883, TOPICS,
                             on_parsed=on_parsed, client_factory=factory)
    return sub, made


def test_connect_subscribes_each_topic():
    sub, made = _subscriber()
    sub.connect()
    assert made[0].subscribed == TOPICS
    assert made[0].loop_started
    sub.close()
    assert made[0].disconnected


def test_on_message_parses_and_dispatches():
    seen = []
    sub, _made = _subscriber(
        on_parsed=lambda t, p, parsed: seen.append((t, parsed)))
    parsed = sub.on_message(
        TOPIC, json.dumps({"soc": 66, "msg_id": "m9"}).encode())
    assert parsed["state"] == {"soc": 66}
    assert parsed["msg_id"] == "m9"
    assert seen == [(TOPIC, parsed)]
    assert (sub.received, sub.parsed_ok, sub.errors) == (1, 1, 0)


def test_on_message_bad_payload_counts_error_no_raise():
    sub, _made = _subscriber()
    assert sub.on_message(TOPIC, b"garbage") is None
    assert sub.on_message("wrong/topic", b'{"soc": 1}') is None
    assert (sub.received, sub.parsed_ok, sub.errors) == (2, 0, 2)


def test_paho_message_glue():
    sub, made = _subscriber()
    sub.connect()
    msg = SimpleNamespace(topic=TOPIC, payload=b'{"soc": 10}')
    made[0].on_message(made[0], None, msg)
    assert sub.parsed_ok == 1


def test_callback_failure_counted_not_raised():
    def boom(topic, payload, parsed):
        raise RuntimeError("callback boom")

    sub, _made = _subscriber(on_parsed=boom)
    assert sub.on_message(TOPIC, b'{"soc": 1}') is not None
    assert (sub.parsed_ok, sub.errors) == (1, 1)


def test_parse_topics_splits_and_strips():
    assert parse_topics("a/b, c/d ,,e") == ["a/b", "c/d", "e"]
    assert parse_topics(None) == []
    assert parse_topics("") == []
