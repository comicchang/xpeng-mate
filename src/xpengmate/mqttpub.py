"""Read-only MQTT publisher and Home Assistant discovery builder.

This module only *builds* messages and hands them to a caller-supplied client.
It has no third-party dependencies and opens no connection itself; the caller
owns the broker session (and the LWT registration, see :func:`build_lwt`).

Privacy contract (see ``docs/architecture.md`` §5 and ``docs/SANITIZATION.md``):

* Every topic and every payload is keyed by a **local stable alias**
  (``alias``), never by VIN, UID, phone number or licence plate.
* Identifier shapes are rejected, never published or redacted. A VIN shape
  (17 characters of the ISO 3779 alphabet, no I/O/Q, any case) or a UID shape
  (a run of 8 or more digits, not adjacent to other digits) raises
  ``ValueError`` in an alias, a device name, or a value of a whitelisted state
  key. Rejection keeps an upstream data fault visible instead of masking it.
* Only the whitelisted read-only keys in :data:`STATE_KEYS` are emitted; any
  other key in the input state mapping (``vin``, ``uid``, ``token`` ...) is
  dropped silently. Missing or ``None`` values are omitted, never invented.
* Discovery components are limited to ``sensor`` and ``binary_sensor``.
  ``lock``, ``switch`` and ``button`` are never produced: the output path is
  read-only. ``device_tracker`` is in the design's allowed set but is **not**
  emitted by default, because position publication scope is undecided.

Message shape. Every builder returns ``list[tuple[str, str, bool]]`` (or a
single tuple for :func:`build_availability` / :func:`build_lwt`) of
``(topic, payload, retain)``. Payloads are always ``str``.

Payload schemas:

* state (``xpeng/<alias>/state``, retained): a JSON object with a subset of
  ``{"soc": number, "mileage": number, "range_km": number,
  "locked": bool, "charging": bool,
  "tire_fl": number, "tire_fr": number, "tire_rl": number,
  "tire_rr": number}``. Units: ``soc`` in percent,
  ``mileage`` and ``range_km`` in km ``[未验证: 真机校准前不作为精确值]``;
  tire pressures ``[unverified unit]`` — raw values (psi/kPa/bar unknown),
  never converted, and their discovery entities claim no unit (see
  :data:`_ENTITIES`).
* availability (``xpeng/<alias>/availability``, retained): the literal string
  ``online`` or ``offline``.
* discovery config (``homeassistant/<component>/xpeng_<alias>/<key>/config``,
  retained): a JSON object following the Home Assistant MQTT discovery schema.
  ``value_template`` renders the key from the state topic; ``availability``
  gates the entity on :func:`build_availability`.
* discovery cleanup: empty string payload, retained, on every discovery topic
  :func:`build_discovery_messages` would emit. Publishing an empty retained
  message deletes the retained config on the broker.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, List, Mapping, Sequence, Tuple

#: ``(topic, payload, retain)``.
Message = Tuple[str, str, bool]

#: Whitelisted state keys and their Home Assistant rendering. Only these keys
#: reach the state payload.
STATE_KEYS = ("soc", "mileage", "range_km", "locked", "charging",
              "tire_fl", "tire_fr", "tire_rl", "tire_rr")

#: Discovery components this module may emit. Anything outside this set is a
#: control surface and is forbidden by the design.
DISCOVERY_COMPONENTS = frozenset({"sensor", "binary_sensor", "device_tracker"})

#: Alias: lowercase slug, 1–32 characters. Uppercase is excluded so a VIN can
#: never pass as an alias even if it happens to match the slug pattern.
_ALIAS_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

#: 17-character VIN shape (ISO 3779 alphabet: no I, O, Q). Case-insensitive so
#: lowercase copies are caught. Must not be adjacent to another alphanumeric
#: character, so longer digit or letter runs are not mistaken for a VIN. Checked
#: in aliases, device names and every whitelisted string state value.
_VIN_RE = re.compile(
    r"(?<![A-HJ-NPR-Za-hj-npr-z0-9])[A-HJ-NPR-Za-hj-npr-z0-9]{17}"
    r"(?![A-HJ-NPR-Za-hj-npr-z0-9])")
#: UID shape: a run of 8 or more digits, not adjacent to other digits. The lower
#: bound of 8 is a conservative guess; the real UID length is not verified.
_UID_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")

AVAILABLE = "online"
NOT_AVAILABLE = "offline"

#: Topic namespace root. Every topic this module produces starts with it.
TOPIC_ROOT = "xpeng"
#: Home Assistant discovery prefix (HA default).
DISCOVERY_PREFIX = "homeassistant"


def _reject_identifier_shape(text: str, what: str) -> None:
    """Raise ``ValueError`` if ``text`` has a VIN or UID shape; such text is never published."""
    if _VIN_RE.search(text):
        raise ValueError(f"{what} looks like a VIN; refusing to publish it")
    if _UID_RE.search(text):
        raise ValueError(f"{what} looks like a UID; refusing to publish it")


def _check_alias(alias: str) -> str:
    if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias):
        raise ValueError(
            "alias must be a lowercase slug of 1-32 chars [a-z0-9_-]; "
            "pass a local alias, never a VIN, UID or plate"
        )
    _reject_identifier_shape(alias, "alias")
    return alias


def _check_display_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("vehicle_name must be a non-empty string")
    _reject_identifier_shape(name, "vehicle_name")
    return name


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _base(alias: str) -> str:
    return f"{TOPIC_ROOT}/{_check_alias(alias)}"


def state_topic(alias: str) -> str:
    return f"{_base(alias)}/state"


def availability_topic(alias: str) -> str:
    return f"{_base(alias)}/availability"


def _object_id(alias: str, key: str) -> str:
    # Stable: derived only from alias and key. Hyphens in alias are normalised so
    # the id is a valid HA object_id.
    return f"xpeng_{_check_alias(alias)}_{key}".replace("-", "_")


def unique_id(alias: str, key: str) -> str:
    """Stable HA ``unique_id`` for one entity of one vehicle alias."""
    return _object_id(alias, key)


def _discovery_topic(alias: str, component: str, key: str) -> str:
    if component not in DISCOVERY_COMPONENTS:
        raise ValueError(f"component {component!r} is not allowed")
    node_id = f"xpeng_{_check_alias(alias)}".replace("-", "_")
    return f"{DISCOVERY_PREFIX}/{component}/{node_id}/{key}/config"


# Entity table: (key, component, name, extra config). Extra config is merged
# into the discovery payload; the value template is generated from ``key``.
_ENTITIES: Sequence[Tuple[str, str, str, Mapping[str, Any]]] = (
    ("soc", "sensor", "State of charge", {
        "unit_of_measurement": "%",
        "device_class": "battery",
        "state_class": "measurement",
    }),
    ("mileage", "sensor", "Odometer", {
        "unit_of_measurement": "km",
        "device_class": "distance",
        "state_class": "total_increasing",
    }),
    ("range_km", "sensor", "Estimated range", {
        "unit_of_measurement": "km",
        "device_class": "distance",
        "state_class": "measurement",
    }),
    ("locked", "binary_sensor", "Locked", {
        "payload_on": "ON",
        "payload_off": "OFF",
    }),
    ("charging", "binary_sensor", "Charging", {
        "payload_on": "ON",
        "payload_off": "OFF",
        "device_class": "battery_charging",
    }),
    # Tire pressures: unit [unverified] (psi/kPa/bar unknown), so —
    # deliberately — NO ``unit_of_measurement`` and NO ``device_class``
    # (HA's ``pressure`` device class is only meaningful with a unit, and
    # guessing one would launder the raw value into a claimed scale).
    # Values are published raw; ``state_class`` only marks them as
    # measurements. Mirrors the HA integration's tire sensors, which
    # likewise claim no unit/device class and flag ``unverified``.
    ("tire_fl", "sensor", "Tire pressure FL", {"state_class": "measurement"}),
    ("tire_fr", "sensor", "Tire pressure FR", {"state_class": "measurement"}),
    ("tire_rl", "sensor", "Tire pressure RL", {"state_class": "measurement"}),
    ("tire_rr", "sensor", "Tire pressure RR", {"state_class": "measurement"}),
)


def _value_template(key: str, component: str) -> str:
    # A key absent from the state payload must render as nothing, so HA shows
    # unknown rather than a fabricated OFF/0.
    if component == "binary_sensor":
        return (
            "{% if value_json." + key + " is defined %}"
            "{{ 'ON' if value_json." + key + " else 'OFF' }}"
            "{% endif %}"
        )
    return "{{ value_json." + key + " }}"


def build_state_messages(alias: str, state: Mapping[str, Any]) -> List[Message]:
    """One retained state message with the whitelisted read-only values.

    ``state`` is a mapping keyed by :data:`STATE_KEYS`. Keys outside the
    whitelist and ``None`` values are dropped. The payload is always a JSON
    object (possibly ``{}``) so HA can tell "no data" from "no message".
    Whitelisted string values are checked against the VIN and UID shapes. A match
    raises ``ValueError`` and nothing is built: values are rejected, not redacted.
    Numeric and boolean values are measurements or flags, not identifier text,
    so they pass through unchecked.

    Payload schema: ``{"<key>": number|bool, ...}`` with ``<key>`` in
    :data:`STATE_KEYS`.
    """
    _check_alias(alias)
    body = {}
    for key in STATE_KEYS:
        value = state.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            _reject_identifier_shape(value, f"state value {key!r}")
        body[key] = value
    return [(state_topic(alias), _dumps(body), True)]


def build_availability(alias: str, online: bool = True) -> Message:
    """Retained availability message: ``online`` or ``offline``.

    Publish ``online`` after a successful collection cycle and ``offline`` on a
    clean shutdown. Crash handling uses :func:`build_lwt`.
    """
    return (availability_topic(alias), AVAILABLE if online else NOT_AVAILABLE, True)


def build_lwt(alias: str) -> Message:
    """Last-will message for the broker session.

    Register it before connecting: ``client.will_set(topic, payload, retain)``
    with the tuple returned here. The broker publishes ``offline`` when the
    connection drops without a clean DISCONNECT, which is what marks every
    discovered entity ``unavailable`` in HA.
    """
    return build_availability(alias, online=False)


def build_discovery_messages(alias: str, vehicle_name: str) -> List[Message]:
    """Retained HA discovery configs for one vehicle.

    Emits one ``sensor`` or ``binary_sensor`` config per key in
    :data:`_ENTITIES`, all grouped under one device whose identifier is derived
    from ``alias``. ``vehicle_name`` is a display name only; ``alias`` and
    ``vehicle_name`` are both checked against the VIN and UID shapes.

    Discovery payload schema (HA MQTT discovery): ``name``, ``unique_id``,
    ``state_topic``, ``availability_topic``, ``payload_available``,
    ``payload_not_available``, ``value_template`` and ``device``, plus
    component-specific keys from :data:`_ENTITIES`.
    """
    _check_alias(alias)
    name = _check_display_name(vehicle_name)
    device = {
        "identifiers": [f"xpeng_{alias}".replace("-", "_")],
        "name": name,
        "manufacturer": "XPeng",
    }
    out: List[Message] = []
    for key, component, label, extra in _ENTITIES:
        config = {
            "name": label,
            "unique_id": unique_id(alias, key),
            "state_topic": state_topic(alias),
            "availability_topic": availability_topic(alias),
            "payload_available": AVAILABLE,
            "payload_not_available": NOT_AVAILABLE,
            "value_template": _value_template(key, component),
            "device": device,
            **extra,
        }
        out.append((_discovery_topic(alias, component, key), _dumps(config), True))
    return out


def build_discovery_cleanup(alias: str) -> List[Message]:
    """Empty retained payloads that delete every discovery config for ``alias``.

    Topics are derived from the same table as :func:`build_discovery_messages`,
    so cleanup always covers exactly the entities that were published. Used on
    account or vehicle removal.

    Payload schema: ``""`` (empty string), retain ``True``.
    """
    _check_alias(alias)
    out: List[Message] = []
    for key, component, _label, _extra in _ENTITIES:
        out.append((_discovery_topic(alias, component, key), "", True))
    return out


def _validate_message(message: Any) -> Message:
    try:
        topic, payload, retain = message
    except (TypeError, ValueError) as exc:
        raise TypeError("message must be a (topic, payload, retain) tuple") from exc
    if not isinstance(topic, str):
        raise TypeError(f"topic must be str, got {type(topic).__name__}")
    if not isinstance(payload, str):
        raise TypeError(f"payload for {topic!r} must be str, got {type(payload).__name__}")
    if not isinstance(retain, bool):
        raise TypeError(f"retain for {topic!r} must be bool, got {type(retain).__name__}")
    return topic, payload, retain


def _check_publish_result(topic: str, result: Any) -> None:
    """Raise ``RuntimeError`` if a client return value reports a non-zero MQTT rc."""
    if isinstance(result, tuple) and len(result) == 2:
        rc = result[0]
    else:
        rc = getattr(result, "rc", None)
    if isinstance(rc, int) and rc != 0:
        raise RuntimeError(f"publish to {topic!r} failed with MQTT rc={rc}")


def publish(client: Any, messages: Iterable[Message]) -> int:
    """Publish ``(topic, payload, retain)`` tuples through a duck-typed client.

    The whole batch is materialised and validated before the first send: every
    item must be a 3-tuple with ``str`` topic, ``str`` payload and ``bool``
    retain. Anything else raises ``TypeError`` and nothing is sent.

    ``client.publish(topic, payload, retain=retain)`` is called once per message,
    in order. Its return value is checked for an MQTT return code, given as:

    * an object with an ``int`` ``rc`` attribute (paho-mqtt ``MQTTMessageInfo``);
    * a ``(rc, mid)`` 2-tuple, ``rc`` first;
    * anything else, including ``None``, which counts as success.

    A non-zero ``rc`` raises ``RuntimeError`` naming the topic, and the batch
    stops there. Earlier messages were already handed to the client and are not
    rolled back; nothing is retried here. Exceptions raised by ``client.publish``
    propagate unchanged.

    Returns the number of messages published.
    """
    batch = [_validate_message(message) for message in messages]
    count = 0
    for topic, payload, retain in batch:
        result = client.publish(topic, payload, retain=retain)
        _check_publish_result(topic, result)
        count += 1
    return count
