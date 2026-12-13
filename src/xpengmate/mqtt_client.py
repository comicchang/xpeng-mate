"""Live paho-mqtt client adapter for the read-only publisher.

This is the one place that talks to a real broker. :class:`PahoMqttClientAdapter`
satisfies the duck-typed client contract of :mod:`xpengmate.mqttpub` /
:class:`xpengmate.publisher.StatePublisher`: ``publish(topic, payload,
retain=...)`` returning an object with an ``rc`` attribute.

Hard boundary: this adapter only *publishes* (state, availability, HA
discovery, and the last-will set at connect time). It never subscribes to
anything and never issues a vehicle command — there is intentionally no
subscribe/message-callback surface here.

The core package stays dependency-free: ``paho`` is imported lazily inside
:meth:`PahoMqttClientAdapter.connect`, so importing this module works on a
bare interpreter. Without the ``mqtt`` extra installed, ``connect()`` raises
``RuntimeError`` with the install hint instead of ``ImportError`` leaking
from deep inside a daemon pass.
"""

from __future__ import annotations

from typing import Any, Optional

from .mqttpub import build_lwt

_INSTALL_HINT = (
    "paho-mqtt is not installed; install the mqtt extra "
    "(pip install 'xpeng-mate[mqtt]' or pip install 'paho-mqtt>=1.6')"
)


def _load_paho() -> Any:
    """Import ``paho.mqtt.client`` lazily, with an actionable error."""
    try:
        import paho.mqtt.client as mqtt
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc
    return mqtt


def _make_client(mqtt: Any, client_id: str) -> Any:
    """Create a paho 1.x/2.x client.

    paho-mqtt 2.x requires ``callback_api_version``; 1.x rejects the keyword
    with ``TypeError``. We use no callbacks at all, so VERSION1 semantics are
    exactly what the 1.x behaviour was.
    """
    try:
        return mqtt.Client(
            client_id=client_id,
            callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
        )
    except (TypeError, AttributeError):
        return mqtt.Client(client_id=client_id)


class PahoMqttClientAdapter:
    """Publish-only paho client for one vehicle alias.

    ``alias`` is required because the last-will (``offline`` availability) is
    registered at connect time, before any discovery/state message exists.
    ``password`` is taken as a value, never read from the environment here —
    the CLI resolves ``--mqtt-password-env`` so the secret never appears on a
    command line.
    """

    def __init__(
        self,
        host: str,
        port: int = 1883,
        *,
        alias: str,
        username: Optional[str] = None,
        password: Optional[str] = None,
        client_id: Optional[str] = None,
        keepalive: int = 60,
        connect_timeout_s: float = 10.0,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._alias = alias
        self._username = username
        self._password = password
        self._client_id = client_id if client_id is not None else "xpengmate-publisher"
        self._keepalive = int(keepalive)
        self._connect_timeout_s = float(connect_timeout_s)
        self._client: Any = None

    @property
    def connected(self) -> bool:
        """True when a client exists and paho reports it connected."""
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
        """Connect (or reconnect) and start the network loop.

        Raises ``RuntimeError`` when paho-mqtt is missing or the broker
        refuses the connection (non-zero rc); transport errors from paho
        (``OSError`` subclasses) propagate unchanged.
        """
        if self.connected:
            return
        mqtt = _load_paho()
        self._discard_client()
        client = _make_client(mqtt, self._client_id)
        if self._username is not None:
            client.username_pw_set(self._username, self._password)
        topic, payload, retain = build_lwt(self._alias)
        client.will_set(topic, payload, retain=retain)
        rc = client.connect(self._host, self._port, self._keepalive)
        rc_value = getattr(rc, "rc", rc)
        if isinstance(rc_value, int) and not isinstance(rc_value, bool) and rc_value != 0:
            raise RuntimeError(
                f"connect to MQTT broker {self._host}:{self._port} "
                f"failed with MQTT rc={rc_value}")
        client.loop_start()
        self._client = client

    def publish(
        self,
        topic: str,
        payload: str,
        retain: bool = False,
        timeout: Optional[float] = None,
    ) -> Any:
        """Publish one message and wait for the broker ack.

        Returns the paho ``MQTTMessageInfo`` (an object with ``rc``), exactly
        what :func:`xpengmate.mqttpub.publish` inspects. Raises
        ``TimeoutError`` when the ack does not arrive within ``timeout``
        seconds (default: ``connect_timeout_s``).
        """
        if self._client is None:
            raise RuntimeError("MQTT client is not connected; call connect() first")
        info = self._client.publish(topic, payload, retain=retain)
        wait = getattr(info, "wait_for_publish", None)
        if callable(wait):
            wait(self._connect_timeout_s if timeout is None else float(timeout))
            is_published = getattr(info, "is_published", None)
            if callable(is_published) and not is_published():
                raise TimeoutError(f"publish to {topic!r} timed out")
        return info

    def close(self) -> None:
        """Disconnect and stop the network loop. Safe to call repeatedly."""
        self._discard_client()

    def _discard_client(self) -> None:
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
