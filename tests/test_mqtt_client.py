"""Tests for the paho-mqtt adapter (``xpengmate.mqtt_client``).

No network: the adapter's lazy ``import paho.mqtt.client`` is satisfied by a
stub module injected into ``sys.modules`` whose ``Client`` records every call.
The one test that touches a real paho (if installed) never connects — there is
no broker in CI and none is needed to prove construction stays lazy.
"""

import importlib
import sys
import types

import pytest

from xpengmate.mqtt_client import PahoMqttClientAdapter

ALIAS = "car-a"


class _FakeInfo:
    """Stands in for paho's ``MQTTMessageInfo``."""

    def __init__(self, rc=0, published=True):
        self.rc = rc
        self._published = published
        self.wait_timeouts = []

    def wait_for_publish(self, timeout=None):
        self.wait_timeouts.append(timeout)
        return True

    def is_published(self):
        return self._published


class _FakePahoClient:
    """Records the calls the adapter makes; behaviour is class-configurable."""

    instances = []
    reject_callback_api = False
    connect_rc = 0
    publish_rc = 0
    publish_published = True

    def __init__(self, *args, **kwargs):
        if kwargs.get("callback_api_version") is not None and self.reject_callback_api:
            raise TypeError("callback_api_version not supported (paho 1.x)")
        self.args = args
        self.kwargs = kwargs
        self.will = None
        self.credentials = None
        self.connect_call = None
        self.publish_calls = []
        self.infos = []
        self.loop_started = False
        self.disconnected = False
        self.loop_stopped = False
        self._connected = False
        _FakePahoClient.instances.append(self)

    def username_pw_set(self, username, password=None):
        self.credentials = (username, password)

    def will_set(self, topic, payload, retain=False):
        self.will = (topic, payload, retain)

    def connect(self, host, port, keepalive=60):
        self.connect_call = (host, port, keepalive)
        self._connected = _FakePahoClient.connect_rc == 0
        return _FakePahoClient.connect_rc

    def is_connected(self):
        return self._connected

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_stopped = True

    def disconnect(self):
        self.disconnected = True
        self._connected = False

    def publish(self, topic, payload, retain=False):
        self.publish_calls.append((topic, payload, retain))
        info = _FakeInfo(rc=_FakePahoClient.publish_rc,
                         published=_FakePahoClient.publish_published)
        self.infos.append(info)
        return info


class _FakePahoModule:
    """Build the ``paho`` / ``paho.mqtt`` / ``paho.mqtt.client`` module trio."""

    @staticmethod
    def install(monkeypatch):
        _FakePahoClient.instances = []
        _FakePahoClient.reject_callback_api = False
        _FakePahoClient.connect_rc = 0
        _FakePahoClient.publish_rc = 0
        _FakePahoClient.publish_published = True

        paho = types.ModuleType("paho")
        mqtt_pkg = types.ModuleType("paho.mqtt")
        client_mod = types.ModuleType("paho.mqtt.client")
        client_mod.Client = _FakePahoClient
        client_mod.CallbackAPIVersion = types.SimpleNamespace(
            VERSION1="VERSION1", VERSION2="VERSION2")
        client_mod.MQTT_ERR_SUCCESS = 0
        mqtt_pkg.client = client_mod
        paho.mqtt = mqtt_pkg
        monkeypatch.setitem(sys.modules, "paho", paho)
        monkeypatch.setitem(sys.modules, "paho.mqtt", mqtt_pkg)
        monkeypatch.setitem(sys.modules, "paho.mqtt.client", client_mod)
        return client_mod


def _adapter(**overrides):
    kwargs = {"alias": ALIAS, "username": "alice", "password": "s3cret"}
    kwargs.update(overrides)
    return PahoMqttClientAdapter("broker.local", 1884, **kwargs)


def test_connect_maps_will_credentials_and_loop(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    adapter = _adapter(keepalive=30)
    adapter.connect()

    (client,) = _FakePahoClient.instances
    assert client.kwargs.get("client_id") == "xpengmate-publisher"
    assert client.credentials == ("alice", "s3cret")
    # Last-will is the offline availability retained message for the alias.
    assert client.will == ("xpeng/car-a/availability", "offline", True)
    assert client.connect_call == ("broker.local", 1884, 30)
    assert client.loop_started
    assert adapter.connected


def test_connect_without_username_skips_credentials(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    _adapter(username=None, password=None).connect()
    (client,) = _FakePahoClient.instances
    assert client.credentials is None


def test_connect_falls_back_without_callback_api_version(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    _FakePahoClient.reject_callback_api = True
    adapter = _adapter(client_id="my-client")
    adapter.connect()
    (client,) = _FakePahoClient.instances
    assert client.kwargs.get("client_id") == "my-client"
    assert "callback_api_version" not in client.kwargs
    assert adapter.connected


def test_connect_nonzero_rc_raises_and_starts_no_loop(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    _FakePahoClient.connect_rc = 2
    adapter = _adapter()
    with pytest.raises(RuntimeError):
        adapter.connect()
    (client,) = _FakePahoClient.instances
    assert not client.loop_started


def test_publish_waits_and_returns_info_rc(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    _FakePahoClient.publish_rc = 5
    adapter = _adapter(connect_timeout_s=7.5)
    adapter.connect()
    (client,) = _FakePahoClient.instances

    info = adapter.publish("xpeng/car-a/state", '{"soc":1}', retain=True)

    assert client.publish_calls == [("xpeng/car-a/state", '{"soc":1}', True)]
    # rc passes through untouched (mqttpub.publish is what rejects non-zero).
    assert info.rc == 5
    assert info.wait_timeouts == [7.5]


def test_publish_timeout_raises(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    _FakePahoClient.publish_published = False
    adapter = _adapter()
    adapter.connect()
    with pytest.raises(TimeoutError):
        adapter.publish("xpeng/car-a/state", "{}", retain=True)


def test_publish_before_connect_raises(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    with pytest.raises(RuntimeError):
        _adapter().publish("xpeng/car-a/state", "{}")


def test_close_disconnects_and_is_idempotent(monkeypatch):
    _FakePahoModule.install(monkeypatch)
    adapter = _adapter()
    adapter.connect()
    (client,) = _FakePahoClient.instances
    adapter.close()
    adapter.close()
    assert client.disconnected
    assert client.loop_stopped
    assert not adapter.connected


def test_missing_paho_raises_runtime_error_with_install_hint(monkeypatch):
    for name in ("paho", "paho.mqtt", "paho.mqtt.client"):
        monkeypatch.setitem(sys.modules, name, None)
    adapter = _adapter()
    with pytest.raises(RuntimeError) as excinfo:
        adapter.connect()
    message = str(excinfo.value).lower()
    assert "paho" in message
    assert "mqtt" in message


def test_module_imports_without_paho(monkeypatch):
    """Core stays dependency-free: importing the adapter needs no paho."""
    original = sys.modules.get("xpengmate.mqtt_client")
    for name in ("paho", "paho.mqtt", "paho.mqtt.client"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "xpengmate.mqtt_client", raising=False)
    try:
        module = importlib.import_module("xpengmate.mqtt_client")
        assert module.PahoMqttClientAdapter is not None
    finally:
        if original is not None:
            sys.modules["xpengmate.mqtt_client"] = original


def test_real_paho_adapter_is_lazy_and_offline():
    """With paho installed (mqtt extra): construction connects nothing."""
    pytest.importorskip("paho.mqtt.client")
    adapter = _adapter()
    assert adapter.connected is False
    with pytest.raises(RuntimeError):
        adapter.publish("xpeng/car-a/state", "{}")
    adapter.close()  # never connected: a safe no-op
