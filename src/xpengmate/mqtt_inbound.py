"""Inbound (subscribe-side) telemetry parsing — pure functions, no I/O.

Clean-room boundary (MQTT B subscribe side): this module parses messages a
*vehicle-side pusher* published onto the operator's **own** broker. It knows
no car-side endpoint, topic, credential or constant: the topic prefix and
filters are operator configuration, and every source-field name below is a
local convention awaiting verification against a real push sample.

[unverified] Naming conventions, not attested car-side facts:

* state keys are exactly the non-tire :data:`xpengmate.mqttpub.STATE_KEYS`
  (``soc``/``mileage``/``range_km``/``locked``/``charging``);
* tire keys are emitted as ``tire_fl``/``tire_fr``/``tire_rl``/``tire_rr`` —
  derived from ``STATE_KEYS`` so they cannot drift from the publish
  whitelist, and identical to the ``vehicle_states`` storage columns
  (``storage.TIRE_PRESSURE_COLUMNS``) the daemon writes them back into.
  Unit [unverified]: values pass through raw, never converted;
* (cont.) accepting ``tire_*``, ``pressure_*`` and the collector-attested
  ``tpms_pressure_*`` source spellings (see
  :mod:`xpengmate.collectors`), flat or nested under ``tire``/``tpms``;
* ``msg_id`` is read from ``msg_id``/``msgId``/``message_id``.

Parse failures (undecodable bytes, non-JSON, non-object JSON, or a topic
outside the configured ``allowed_topics``) return ``None`` instead of
raising: the caller counts them and the daemon never dies on one bad push.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence

from .mqttpub import STATE_KEYS

__all__ = [
    "TIRE_KEYS",
    "STATE_KEYS",
    "topic_matches",
    "match_topics",
    "parse_telemetry",
    "TelemetryAccumulator",
]

#: Emitted tire-pressure keys [unverified unit/naming convention], derived
#: from ``mqttpub.STATE_KEYS`` (not restated) so the inbound emit names can
#: never drift from the publish whitelist or the storage columns behind it.
TIRE_KEYS = tuple(k for k in STATE_KEYS if k.startswith("tire_"))

_TIRE_SOURCE_KEYS = {
    "fl": ("tire_fl", "pressure_fl", "tpms_pressure_fl"),
    "fr": ("tire_fr", "pressure_fr", "tpms_pressure_fr"),
    "rl": ("tire_rl", "pressure_rl", "tpms_pressure_rl"),
    "rr": ("tire_rr", "pressure_rr", "tpms_pressure_rr"),
}
_NUMERIC_STATE_KEYS = frozenset({"soc", "mileage", "range_km"})
_BOOL_STATE_KEYS = frozenset({"locked", "charging"})
_MSG_ID_KEYS = ("msg_id", "msgId", "message_id")


def topic_matches(pattern: str, topic: str) -> bool:
    """MQTT wildcard match: ``+`` = one level, trailing ``#`` = the rest."""
    if not pattern or not topic:
        return False
    p_levels = pattern.split("/")
    t_levels = topic.split("/")
    for i, level in enumerate(p_levels):
        if level == "#":
            return i == len(p_levels) - 1
        if i >= len(t_levels):
            return False
        if level != "+" and level != t_levels[i]:
            return False
    return len(t_levels) == len(p_levels)


def match_topics(topic: str, patterns: Optional[Iterable[str]]) -> bool:
    """True when ``patterns`` is empty/None (accept all) or any matches."""
    if not patterns:
        return True
    return any(topic_matches(p, topic) for p in patterns)


def _numeric(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _flag(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _tire_from(obj: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for corner, sources in _TIRE_SOURCE_KEYS.items():
        for src in sources:
            if src in obj:
                value = _numeric(obj.get(src))
                if value is not None:
                    out[f"tire_{corner}"] = value
                break
    return out


def _extract_tire(data: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    found = _tire_from(data)
    if found:
        return found
    for key in ("tire", "tpms"):
        nested = data.get(key)
        if isinstance(nested, Mapping):
            found = _tire_from(nested)
            if found:
                return found
    return None


def _extract_msg_id(data: Mapping[str, Any]) -> Optional[str]:
    for key in _MSG_ID_KEYS:
        value = data.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (str, int)):
            text = str(value).strip()
            if text:
                return text
    return None


def parse_telemetry(
    payload: Any,
    topic: str = "",
    allowed_topics: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Parse one pushed message into ``{state, tire, msg_id}`` or ``None``.

    ``payload`` may be ``str``/``bytes``/``bytearray`` JSON encoding an
    object. ``state`` carries only :data:`STATE_KEYS` entries with sane
    types (numbers for soc/mileage/range_km, bools for locked/charging);
    ill-typed or unknown fields are dropped, never invented. ``tire`` is
    ``None`` when no pressure reading is present. Returns ``None`` — never
    raises — on undecodable/invalid payloads and on topics outside
    ``allowed_topics`` (MQTT patterns supported); the caller counts errors.
    """
    try:
        if not isinstance(topic, str) or not topic.strip():
            return None
        if allowed_topics and not match_topics(topic, allowed_topics):
            return None
        if isinstance(payload, (bytes, bytearray)):
            text = bytes(payload).decode("utf-8")
        elif isinstance(payload, str):
            text = payload
        else:
            return None
        data = json.loads(text)
        if not isinstance(data, Mapping):
            return None
        state: Dict[str, Any] = {}
        for key in STATE_KEYS:
            if key in TIRE_KEYS or key not in data:
                continue
            value = data.get(key)
            if key in _NUMERIC_STATE_KEYS:
                converted = _numeric(value)
            else:
                converted = _flag(value)
            if converted is not None:
                state[key] = converted
        return {
            "state": state,
            "tire": _extract_tire(data),
            "msg_id": _extract_msg_id(data),
        }
    except Exception:
        return None


class TelemetryAccumulator:
    """Latest inbound snapshot, merged by the daemon into its next publish.

    Pure in-memory state: ``state`` holds the newest non-``None`` value per
    non-tire :data:`STATE_KEYS` key, ``tire`` the newest tire dict (or
    ``None``). Persistence is the caller's job: the daemon writes ``tire``
    back through ``Database.add_tire_reading`` (``vehicle_states.tire_*``
    columns, same key names) when the daemon merges it into a publish
    (see :meth:`merged_state`). This module itself does no I/O.
    """

    def __init__(self) -> None:
        self.state: Dict[str, Any] = {}
        self.tire: Optional[Dict[str, Any]] = None
        self.msg_id: Optional[str] = None
        self.received = 0
        self.parsed_ok = 0
        self.errors = 0

    def apply(self, parsed: Optional[Mapping[str, Any]]) -> bool:
        """Merge one :func:`parse_telemetry` result. Returns True if parsed."""
        self.received += 1
        if parsed is None:
            self.errors += 1
            return False
        self.parsed_ok += 1
        for key, value in (parsed.get("state") or {}).items():
            if value is not None and key in STATE_KEYS:
                self.state[key] = value
        tire = parsed.get("tire")
        if isinstance(tire, Mapping) and tire:
            self.tire = {k: v for k, v in tire.items() if k in TIRE_KEYS}
        if parsed.get("msg_id"):
            self.msg_id = str(parsed["msg_id"])
        return True

    def merged_state(self, base: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """``base`` (typically the DB snapshot) overlaid with inbound state."""
        out = dict(base or {})
        out.update(self.state)
        if self.tire:
            out.update(self.tire)
        return out

    def receipt_fields(self, parsed: Mapping[str, Any]) -> Dict[str, Any]:
        """Flat field map fed to ``CarLink.on_receipt`` for this message."""
        fields: Dict[str, Any] = dict(parsed.get("state") or {})
        if isinstance(parsed.get("tire"), Mapping):
            fields.update(parsed["tire"])
        return fields

    def summary(self) -> str:
        return (
            f"mqtt-sub: received={self.received} parsed={self.parsed_ok} "
            f"errors={self.errors} tire={'set' if self.tire else 'unset'}"
        )
