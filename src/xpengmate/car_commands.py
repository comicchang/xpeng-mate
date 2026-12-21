"""Vehicle control command registry (declarations only, no transport).

MIT-licensed reference: the *structure* here — a stable-id registry
where every command declares whether it mutates, which status fields
would confirm it, and which transport may carry it — follows the
organization of the external project dale0525/XPeng, cited under the
MIT License (author-confirmed 2026-12-13; see NOTICE §2).  No code
or text from that project is reproduced; every constant below is our
own existing data:

* command ids are the route keys of the provisional HA client registry
  ``ROUTES`` in ``custom_components/xpeng_mate/xpeng_client.py``
  (``lock``, ``unlock``, ..., ``stop_charging``), plus its
  ``_COMMAND_MAP`` wire names (``CAR_LOCK``, ...) accepted as aliases;
* ``confirm_fields`` name fields that already exist on the HA
  ``VehicleStatus`` model (``custom_components/xpeng_mate/models.py``).
  Commands whose effect that status cannot observe declare ``()``
  explicitly instead of an invented field;
* the temperature bounds mirror ``climate.py`` in the same component
  (``MIN_TEMP``/``MAX_TEMP``), the existing safe-range validation.

Value-direction confirmation (definitive vocabulary, 2026-12-13):
``confirm_expect`` maps each confirm field (model name) to the value
that field must actually carry for a receipt to count as confirmed —
presence/non-``None`` alone is never sufficient when an expectation
is declared.  Expectations are concrete values in *model* semantics
(``True``/``False`` for the boolean fields, matching ``_parse_status``:
``lockStatus`` 1/``True``/``"locked"`` → ``is_locked=True`` etc.), with
three string sentinels for non-concrete expectations:

* ``"nonzero"`` / ``"zero"`` — a numeric field must be != 0 / == 0;
* ``"target"`` — a numeric field (``climate_temp``) must equal a
  caller-supplied target within ``TEMPERATURE_CONFIRM_TOLERANCE``
  (±0.5 °C); unresolved (no target supplied at registration) it never
  matches, so ``set_temperature`` cannot confirm on presence alone.

Dual vocabulary (definitive): the core registry keeps *model* names
as canonical; :data:`WIRE_CONFIRM_FIELDS` registers the wire names
for each model confirm field, and receipt handling normalises either
vocabulary (including wire values such as ``lockStatus=1``) into
model semantics before comparing against ``confirm_expect``.

Commands with an empty confirm set declare ``confirm_expect={}``:
their first receipt is terminal, which means only "a receipt was
seen", never "the action happened" — those effects require physical
observation.

This module performs no I/O and sends nothing.  Actually issuing a
command remains the HA client's job, over its own provisional routes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple, TypeVar

#: Sentinel expectation: numeric field must be non-zero.
EXPECT_NONZERO = "nonzero"

#: Sentinel expectation: numeric field must be zero.
EXPECT_ZERO = "zero"

#: Sentinel expectation: numeric field must match the caller-supplied
#: target (see :meth:`xpengmate.car_link.CarLink.begin`, ``expected=``)
#: within :data:`TEMPERATURE_CONFIRM_TOLERANCE`.
EXPECT_TARGET = "target"

#: Tolerance for ``EXPECT_TARGET`` numeric confirmation, in field units
#: (°C for ``climate_temp``).
TEMPERATURE_CONFIRM_TOLERANCE = 0.5

#: Model confirm field -> wire field name(s) carrying the same fact on
#: the wire, in the preference order ``_parse_status`` consults them.
WIRE_CONFIRM_FIELDS: Mapping[str, Tuple[str, ...]] = MappingProxyType({
    "is_locked": ("lockStatus", "doorLockStatus"),
    "is_climate_on": ("acStatus", "airConditionStatus"),
    "climate_temp": ("acTemperature", "targetTemp"),
    "is_charging": ("chargeStatus", "chargeState"),
})

#: Reverse of :data:`WIRE_CONFIRM_FIELDS`: wire name -> model field.
WIRE_TO_MODEL_FIELD: Mapping[str, str] = MappingProxyType({
    wire: model
    for model, wires in WIRE_CONFIRM_FIELDS.items()
    for wire in wires
})

#: Model boolean fields whose wire values normalise per ``_parse_status``
#: (truthy set per field; any other non-``None`` value means False).
_BOOL_TRUTHY: Mapping[str, Tuple[Any, ...]] = {
    "is_locked": (1, True, "locked"),
    "is_climate_on": (1, True, "on"),
    "is_charging": (True, "charging"),
}

#: Safe climate target bounds, mirroring ``MIN_TEMP``/``MAX_TEMP`` in
#: ``custom_components/xpeng_mate/climate.py``.
CLIMATE_MIN_TEMP = 16.0
CLIMATE_MAX_TEMP = 32.0


class CommandResult(str, Enum):
    """Lifecycle states of an issued command, confirmation included."""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    #: Sent (or send attempted) but the confirming status never arrived.
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class CommandDef:
    """One vehicle control command declaration.

    ``confirm_expect`` maps confirm-field names to the expected value
    (model semantics, or the ``EXPECT_*`` sentinels — see module
    docstring).  It must be supplied as a read-only mapping; a plain
    ``dict`` passed by a caller is frozen into a proxy copy.
    """

    id: str
    mutating: bool = True
    #: ``VehicleStatus`` field names that would confirm the effect.
    confirm_fields: Tuple[str, ...] = ()
    transport: str = "cloud"
    #: Field name -> expected value for value-direction confirmation.
    #: Empty means presence-only (only valid alongside empty
    #: ``confirm_fields``, where the first receipt is terminal).
    confirm_expect: Mapping[str, object] = field(
        default_factory=lambda: MappingProxyType({}))
    #: Optional ``remoteCapabilities`` flag names that gate this command on
    #: hardware-varying models. Empty means universally applicable.
    capability_keys: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.confirm_expect, MappingProxyType):
            object.__setattr__(
                self, "confirm_expect",
                MappingProxyType(dict(self.confirm_expect)))

    def __hash__(self) -> int:
        return hash((self.id, self.mutating, self.confirm_fields,
                     self.transport,
                     tuple(sorted(self.confirm_expect.items())),
                     self.capability_keys))


def _expect(**kw: object) -> Mapping[str, object]:
    return MappingProxyType(dict(kw))


_COMMANDS = {
    command.id: command
    for command in (
        CommandDef("lock", confirm_fields=("is_locked",),
                   confirm_expect=_expect(is_locked=True)),
        CommandDef("unlock", confirm_fields=("is_locked",),
                   confirm_expect=_expect(is_locked=False)),
        # Momentary / unobservable effects: no status field confirms them.
        # First receipt is terminal only — it never proves the action
        # happened; physical observation is required.
        CommandDef("find_vehicle"),
        CommandDef("whistle"),
        CommandDef("double_flash"),
        # VehicleStatus carries no trunk or started field to confirm on.
        CommandDef("open_trunk"),
        CommandDef("close_trunk"),
        CommandDef("start_vehicle"),
        CommandDef("climate_on", confirm_fields=("is_climate_on",),
                   confirm_expect=_expect(is_climate_on=True)),
        CommandDef("climate_off", confirm_fields=("is_climate_on",),
                   confirm_expect=_expect(is_climate_on=False)),
        CommandDef("set_temperature", confirm_fields=("climate_temp",),
                   confirm_expect=_expect(climate_temp=EXPECT_TARGET)),
        CommandDef("start_charging", confirm_fields=("is_charging",),
                   confirm_expect=_expect(is_charging=True)),
        CommandDef("stop_charging", confirm_fields=("is_charging",),
                   confirm_expect=_expect(is_charging=False)),
    )
}

#: Wire names used by the HA client's ``_COMMAND_MAP``, resolved to the
#: canonical route-key ids above.
_ALIASES = {
    "CAR_LOCK": "lock",
    "CAR_UNLOCK": "unlock",
    "CAR_FIND_VEHICLE": "find_vehicle",
    "CAR_FIND_HORN": "whistle",
    "CAR_FIND_DIRECTION_LAMP": "double_flash",
    "CAR_OPEN_TRUNK": "open_trunk",
    "CAR_CLOSE_TRUNK": "close_trunk",
    "CAR_START": "start_vehicle",
}

#: All registered commands by canonical id (read-only view).
COMMANDS: Mapping[str, CommandDef] = MappingProxyType(_COMMANDS)


class UnknownCommandError(ValueError, KeyError):
    """No registered command (or alias) matches the given id."""


def get_command(command_id: str) -> CommandDef:
    """Return the declaration for ``command_id``.

    Accepts canonical ids and the HA client's ``CAR_*`` wire names.
    Raises :class:`UnknownCommandError` for anything unregistered —
    an unknown id must never silently degrade into a default command.
    """
    canonical = _ALIASES.get(command_id, command_id)
    try:
        return _COMMANDS[canonical]
    except KeyError:
        raise UnknownCommandError(f"Unknown command: {command_id!r}") from None


def all_commands() -> Tuple[CommandDef, ...]:
    """Every registered command, in registry order."""
    return tuple(_COMMANDS.values())


def climate_temperature_params(temperature: float) -> Dict[str, float]:
    """Validate a climate target temperature and return request params.

    Local validation only — nothing is sent.  The accepted range is
    the existing safe range from ``climate.py``
    ([CLIMATE_MIN_TEMP, CLIMATE_MAX_TEMP]); out-of-range values raise
    ``ValueError`` rather than being clamped into a value nobody asked
    for, matching ``XPengClimate.async_set_temperature``.
    """
    if isinstance(temperature, bool) or temperature is None:
        raise TypeError(f"Temperature must be a number, got {temperature!r}")
    try:
        temp = float(temperature)
    except (TypeError, ValueError):
        raise TypeError(
            f"Temperature must be a number, got {temperature!r}"
        ) from None
    if not math.isfinite(temp):
        raise ValueError(f"Temperature {temp} is not finite")
    if not (CLIMATE_MIN_TEMP <= temp <= CLIMATE_MAX_TEMP):
        raise ValueError(
            f"Temperature {temp} out of safe range "
            f"[{CLIMATE_MIN_TEMP}, {CLIMATE_MAX_TEMP}]"
        )
    return {"temperature": temp}

def canonical_confirm_field(field_name: str) -> str:
    """Resolve a wire confirm-field name to its model name.

    Model names and unknown names pass through unchanged.
    """
    return WIRE_TO_MODEL_FIELD.get(field_name, field_name)


def normalize_confirm_value(field_name: str, value: Any) -> Any:
    """Normalise a receipt value into model semantics for ``field_name``.

    Boolean model fields follow ``_parse_status``: their truthy wire
    values map to ``True``, every other non-``None`` value to ``False``
    (so ``chargeStatus=1`` → ``is_charging=True``, ``0`` → ``False``).
    All other values pass through unchanged.
    """
    truthy = _BOOL_TRUTHY.get(canonical_confirm_field(field_name))
    if truthy is None or value is None:
        return value
    return value in truthy


def matches_expect(field_name: str, actual: Any, expected: Any) -> bool:
    """Return whether receipt ``actual`` satisfies ``expected``.

    ``actual`` is normalised first (see :func:`normalize_confirm_value`).
    Sentinels: ``EXPECT_NONZERO``/``EXPECT_ZERO`` compare numerically;
    ``EXPECT_TARGET`` never matches here — it must be resolved to a
    concrete target by the caller (``CarLink.begin(expected=...)``)
    before comparison.  Numeric expectations match within
    :data:`TEMPERATURE_CONFIRM_TOLERANCE` when the field is
    ``climate_temp`` and exactly otherwise; booleans compare after
    normalisation (and never equal a non-bool); anything else compares
    by equality.  ``None`` never matches.
    """
    if actual is None or expected is None:
        return False
    if isinstance(expected, str) and expected in (
            EXPECT_NONZERO, EXPECT_ZERO, EXPECT_TARGET):
        if expected == EXPECT_TARGET:
            return False
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        return actual != 0 if expected == EXPECT_NONZERO else actual == 0
    actual = normalize_confirm_value(field_name, actual)
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual == expected
    if isinstance(expected, (int, float)):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        if canonical_confirm_field(field_name) == "climate_temp":
            return abs(float(actual) - float(expected)) <= TEMPERATURE_CONFIRM_TOLERANCE
        return actual == expected
    return actual == expected


#: Alias matching the ``set_temperature`` route name.
set_temperature_params = climate_temperature_params


# ---------------------------------------------------------------------------
# Extended MQTT command catalog (MIT reference: dale0525/XPeng commands.ts)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MqttCommandSpec:
    """Declarative MQTT vehicle command specification (no I/O)."""

    id: str
    group: str  # "door" | "window" | "hvac" | "light" | "sentinel" | "query"
    service_type: int
    msg_content: Mapping[str, Any]
    mutating: bool = True
    confirm_field: Optional[str] = None
    capability_keys: Tuple[str, ...] = ()


#: Read-only full status trigger via MQTT (no vehicle wake-up required).
READ_STATUS_MQTT = MqttCommandSpec(
    id="status.read",
    group="query",
    service_type=19,
    msg_content={"cmd_type": 2},
    mutating=False,
)

#: Read-only sunshade / window position trigger via MQTT.
READ_SHADE_MQTT = MqttCommandSpec(
    id="shade.read",
    group="query",
    service_type=12,
    msg_content={"cmd_type": 4, "cmd_value": 0},
    mutating=False,
)

EXTENDED_MQTT_COMMANDS: Mapping[str, MqttCommandSpec] = {
    spec.id: spec
    for spec in (
        MqttCommandSpec("door.lock", "door", 9, {"cmd_type": 1}, True, "instant.door.driver_door_lock_st"),
        MqttCommandSpec("door.unlock", "door", 9, {"cmd_type": 0}, True, "instant.door.driver_door_lock_st"),
        MqttCommandSpec("temp.park", "door", 9, {"cmd_type": 3}, True, None),
        MqttCommandSpec("window.down", "window", 12, {"cmd_type": 1, "cmd_value": 2}, True, "instant.window.front_left_window_position"),
        MqttCommandSpec("window.up", "window", 12, {"cmd_type": 1, "cmd_value": 1}, True, "instant.window.front_left_window_position"),
        MqttCommandSpec("shade.open", "window", 12, {"cmd_type": 4, "cmd_value": 1}, True, "instant.window.sky_sun_shade_position"),
        MqttCommandSpec("shade.close", "window", 12, {"cmd_type": 4, "cmd_value": 0}, True, "instant.window.sky_sun_shade_position"),
        MqttCommandSpec("hvac.on", "hvac", 3, {"cmd_type": 1, "cmd_value": 1}, True, "instant.hvac.hvac_on"),
        MqttCommandSpec("hvac.off", "hvac", 3, {"cmd_type": 1, "cmd_value": 0}, True, "instant.hvac.hvac_on"),
        MqttCommandSpec("hvac.quickCool", "hvac", 3, {"cmd_type": 6, "cmd_value": 1}, True, "instant.hvac.hvac_quick_cool_mode"),
        MqttCommandSpec("hvac.quickWarm", "hvac", 3, {"cmd_type": 8, "cmd_value": 1}, True, "instant.hvac.hvac_quick_warm_mode"),
        MqttCommandSpec("hvac.highTemp", "hvac", 3, {"cmd_type": 9, "cmd_value": 1}, True, "instant.hvac.hvac_high_temp_mode"),
        MqttCommandSpec("light.flash", "light", 5, {"cmd_type": 1, "cmd_value": 1}, True, "dipped_headlight_status"),
        MqttCommandSpec("light.horn", "light", 6, {"cmd_type": 1, "cmd_value": 1}, True, None),
        MqttCommandSpec("sentinel.on", "sentinel", 8, {"action": 2, "settings": [{"code": "SENTINEL_MODE_VIDEO", "value": 1}]}, True, "instant.ext.soldier_camera_status"),
        MqttCommandSpec("sentinel.off", "sentinel", 8, {"action": 2, "settings": [{"code": "SENTINEL_MODE_VIDEO", "value": 0}]}, True, "instant.ext.soldier_camera_status"),
    )
}


def get_mqtt_command(command_id: str) -> MqttCommandSpec:
    """Look up an extended MQTT command spec by stable dotted id."""
    if command_id in EXTENDED_MQTT_COMMANDS:
        return EXTENDED_MQTT_COMMANDS[command_id]
    raise UnknownCommandError(
        f"unknown MQTT command {command_id!r}; known: {sorted(EXTENDED_MQTT_COMMANDS)}"
    )


def all_mqtt_commands() -> Tuple[MqttCommandSpec, ...]:
    """Return every declared extended MQTT command spec in registration order."""
    return tuple(EXTENDED_MQTT_COMMANDS.values())


def set_temperature_mqtt(celsius: float) -> MqttCommandSpec:
    """Build an MQTT temperature command (validated to 16..32 °C, integer Celsius)."""
    params = climate_temperature_params(celsius)
    return MqttCommandSpec(
        id="hvac.temperature",
        group="hvac",
        service_type=3,
        msg_content={"cmd_type": 2, "cmd_value": int(round(params["temperature"]))},
        mutating=True,
        confirm_field="instant.hvac.hvac_temp",
    )


def set_sentinel_sensitivity_mqtt(level: int) -> MqttCommandSpec:
    """Build an MQTT sentinel sensitivity command (1=low, 2=medium, 3=high)."""
    if isinstance(level, bool) or level not in (1, 2, 3):
        raise ValueError(f"sentinel sensitivity must be 1, 2 or 3; got {level!r}")
    return MqttCommandSpec(
        id="sentinel.sensitivity",
        group="sentinel",
        service_type=8,
        msg_content={"action": 2, "settings": [{"code": "SENTINEL_MODE_SENSITIVITY", "value": level}]},
        mutating=True,
        confirm_field="instant.ext.sentinel_mode_sensitivity",
    )


_CmdT = TypeVar("_CmdT", CommandDef, MqttCommandSpec)


def filter_commands_by_capabilities(
    capabilities: Any,
    commands: Optional[Iterable[_CmdT]] = None,
    *,
    include_unknown: bool = True,
) -> Tuple[Any, ...]:
    """Filter commands by per-vehicle hardware capabilities.

    ``capabilities`` may be a :class:`~xpengmate.models.VehicleCapabilities`
    instance or a plain ``Mapping[str, bool]``. Commands that declare no
    ``capability_keys`` are always kept; commands whose declared keys are
    explicitly ``False`` are excluded so UIs/services do not expose dead
    controls on hardware that lacks them. When a declared key is absent from
    ``capabilities``, ``include_unknown`` decides whether to keep it (default
    ``True`` so partial capability payloads do not hide working commands).
    """
    seq = tuple(all_commands() if commands is None else commands)
    if capabilities is None:
        return seq

    def _lookup(key: str) -> Optional[bool]:
        if hasattr(capabilities, "supports") and callable(capabilities.supports):
            return capabilities.supports(key)
        if isinstance(capabilities, Mapping):
            if key in capabilities:
                val = capabilities[key]
                return bool(val) if val is not None else None
            norm = "".join(ch for ch in key.strip().lower() if ch.isalnum())
            for k, v in capabilities.items():
                if "".join(ch for ch in str(k).strip().lower() if ch.isalnum()) == norm:
                    return bool(v) if v is not None else None
        return None

    out = []
    for cmd in seq:
        req_keys = getattr(cmd, "capability_keys", ()) or ()
        if not req_keys:
            out.append(cmd)
            continue
        verdicts = [_lookup(k) for k in req_keys]
        if any(v is True for v in verdicts):
            out.append(cmd)
        elif all(v is False for v in verdicts):
            continue
        elif include_unknown and any(v is None for v in verdicts):
            out.append(cmd)
    return tuple(out)
