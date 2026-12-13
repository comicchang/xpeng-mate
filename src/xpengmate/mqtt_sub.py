"""Subscribe-side paho adapter for the operator's own broker (MQTT B).

This is the inbound counterpart of :mod:`xpengmate.mqtt_client`, kept in its
own module so the publish-only adapter's "never subscribes" boundary stays
true. It subscribes to operator-configured topics on the operator's own
broker, parses each message with :func:`xpengmate.mqtt_inbound.parse_telemetry`,
counts failures instead of raising, and dispatches parsed results to a
caller callback.

Send-side boundary unchanged: this module issues no vehicle command and
knows no car-side endpoint/topic/credential. Topics are configuration
(e.g. a template such as ``xpeng/+/telemetry``); which namespace a real
pusher uses is [unverified] and must be checked against that pusher.

Like the publisher adapter, ``paho`` is imported lazily, so importing this
module works without the ``mqtt`` extra. ``connect()`` then raises
``RuntimeError`` with the install hint; tests inject a fake client factory
and never need paho at all.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence

from .mqtt_inbound import parse_telemetry
from .mqtt_reconnect import next_reconnect_delay

_INSTALL_HINT = (
    "paho-mqtt is not installed; install the mqtt extra "
    "(pip install 'xpeng-mate[mqtt]' or pip install 'paho-mqtt>=1.6')"
)

#: ``callback(topic, payload, parsed)`` invoked for every parsed message.
OnParsed = Callable[[str, Any, Dict[str, Any]], None]


def parse_topics(spec: Optional[str]) -> List[str]:
    """Split a comma-separated ``--mqtt-subscribe-topics`` value."""
    if not spec:
        return []
    return [t.strip() for t in str(spec).split(",") if t.strip()]


def _load_paho() -> Any:
    try:
        import paho.mqtt.client as mqtt
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc
    return mqtt


def _make_client(mqtt: Any, client_id: str) -> Any:
    try:
        return mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except (TypeError, AttributeError):
        try:
            return mqtt.Client(client_id=client_id)
        except TypeError:
            return mqtt.Client(client_id)


class PahoMqttSubscriber:
    """Subscribe to ``topics`` on one broker and dispatch parsed telemetry.

    ``on_parsed`` (optional) is called as ``on_parsed(topic, payload,
    parsed)`` for each successfully parsed message; callback exceptions are
    counted as errors, never raised into the paho network thread.
    ``client_factory`` injects a fake paho client for hermetic tests: it is
    called as ``factory(client_id)`` and skips the paho import entirely.
    """

    def __init__(
        self,
        host: str,
        port: int = 1883,
        topics: Sequence[str] = (),
        on_parsed: Optional[OnParsed] = None,
        *,
        username: Optional[str] = None,
        password: Optional[str] = None,
        client_id: Optional[str] = None,
        keepalive: int = 60,
        client_factory: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._topics: List[str] = list(topics or [])
        self._on_parsed = on_parsed
        self._username = username
        self._password = password
        self._client_id = client_id or "xpengmate-subscriber"
        self._keepalive = int(keepalive)
        self._client_factory = client_factory
        self._client: Any = None
        self.received = 0
        self.parsed_ok = 0
        self.errors = 0
        self.reconnect_attempts = 0
        self.disconnects = 0

    def next_backoff_delay(self) -> int:
        """Return the next reconnect delay (seconds) from ``mqtt_reconnect``."""
        return next_reconnect_delay(self.reconnect_attempts)

    def record_disconnect(self) -> int:
        """Record a broker disconnect and return the next backoff delay (s)."""
        self.disconnects += 1
        delay = next_reconnect_delay(self.reconnect_attempts)
        self.reconnect_attempts += 1
        return delay

    def record_connect_success(self) -> None:
        """Reset exponential backoff after a successful connection."""
        self.reconnect_attempts = 0

    @property
    def topics(self) -> List[str]:
        return list(self._topics)

    @property
    def connected(self) -> bool:
        client = self._client
        if client is None:
            return False
        is_connected = getattr(client, "is_connected", None)
        if not callable(is_connected):
            return True
        try:
            return bool(is_connected())
        except Exception:
            return False

    def connect(self) -> None:
        """Connect, subscribe to every topic, and start the network loop."""
        if self.connected:
            return
        if self._client_factory is not None:
            client = self._client_factory(self._client_id)
        else:
            client = _make_client(_load_paho(), self._client_id)
        if self._username is not None:
            client.username_pw_set(self._username, self._password)
        client.on_message = self._paho_on_message
        client.on_disconnect = self._paho_on_disconnect
        rc = client.connect(self._host, self._port, self._keepalive)
        rc_value = getattr(rc, "rc", rc)
        if (isinstance(rc_value, int) and not isinstance(rc_value, bool)
                and rc_value != 0):
            self.record_disconnect()
            raise RuntimeError(
                f"connect to MQTT broker {self._host}:{self._port} "
                f"failed with MQTT rc={rc_value}")
        for topic in self._topics:
            client.subscribe(topic)
        client.loop_start()
        self._client = client
        self.record_connect_success()

    def on_message(self, topic: Any, payload: Any) -> Optional[Dict[str, Any]]:
        """Parse and dispatch one message; returns parsed dict or ``None``.

        Never raises: parse failures and callback failures are counted in
        :attr:`errors`. The paho glue (:meth:`_paho_on_message`) and tests
        both funnel through here.
        """
        self.received += 1
        topic_text = topic if isinstance(topic, str) else str(topic or "")
        parsed = parse_telemetry(payload, topic_text, self._topics or None)
        if parsed is None:
            self.errors += 1
            return None
        self.parsed_ok += 1
        if self._on_parsed is not None:
            try:
                self._on_parsed(topic_text, payload, parsed)
            except Exception:
                self.errors += 1
        return parsed

    def _paho_on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        self.on_message(getattr(msg, "topic", ""), getattr(msg, "payload", b""))

    def _paho_on_disconnect(self, client: Any, userdata: Any, *args: Any) -> None:
        # Paho v1 passes (client, userdata, rc); v2 passes (client, userdata, flags, reason_code, properties).
        rc = args[1] if len(args) >= 2 else (args[0] if args else 0)
        rc_val = getattr(rc, "value", getattr(rc, "rc", rc))
        if isinstance(rc_val, int) and rc_val != 0:
            self.record_disconnect()

    def close(self) -> None:
        """Disconnect and stop the network loop. Safe to call repeatedly."""
        client = self._client
        self._client = None
        if client is None:
            return
        try:
            client.disconnect()
        except Exception:
            pass
        try:
            client.loop_stop()
        except Exception:
            pass
