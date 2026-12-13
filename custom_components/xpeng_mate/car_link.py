"""HA-local command confirmation tracker (mirror of core ``car_link``).

This module mirrors the core ``xpengmate.car_link`` tracker for the
standalone Home Assistant component: the HA component ships on its
own and must not import ``xpengmate`` core, so the pending ->
receipt -> terminal lifecycle is reimplemented here against the
same queue semantics.  The *structure* — issuing registers a
pending command, receipts accumulate by message id, and a command
ends ``SUCCESS`` / ``UNCONFIRMED`` / ``FAILED`` — follows the
organization of the external project dale0525/XPeng, cited under
the MIT License (author-confirmed 2026-12-13; see NOTICE §2).  No
code or text from that project is reproduced; this is an
independent implementation against our own status shapes.

Differences from the core tracker, by design:

* no core import — the command registry lives in core, so the HA
  caller must pass ``confirm_fields`` explicitly to :meth:`begin`,
  plus ``expected=`` for value-direction confirmation (the mirror
  of core's registry ``confirm_expect``; see ``_CONFIRM_FIELDS``
  in the client);
* confirmation is value-directional, exactly as in core: a field
  counts only when present (non-``None``) *and*, where an
  expectation is declared, matching it after canonicalisation —
  receipt keys in wire vocabulary (``lockStatus``/``acStatus``/
  ``acTemperature``/``chargeStatus``) are normalised to model names
  (``is_locked``/``is_climate_on``/``climate_temp``/``is_charging``)
  before accumulation, and wire values are normalised per
  ``_parse_status`` truthy sets before comparison.  A
  present-but-wrong value stays pending; it never settles SUCCESS;
* :meth:`CarLink.expire` terminates one pending command as
  ``UNCONFIRMED`` immediately (the single-id counterpart of
  :meth:`CarLink.poll_timeouts`), which the HA client's
  send-then-check flow uses when a response arrives without the
  confirming fields, or with them carrying the wrong direction.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .status_merge import merge_status


#: Sentinel expectation: numeric field must be non-zero.
EXPECT_NONZERO = "nonzero"

#: Sentinel expectation: numeric field must be zero.
EXPECT_ZERO = "zero"

#: Sentinel expectation: numeric field must match the caller-supplied
#: target (see :meth:`CarLink.begin`, ``expected=``) within
#: :data:`TEMPERATURE_CONFIRM_TOLERANCE`.
EXPECT_TARGET = "target"

#: Tolerance for ``EXPECT_TARGET`` numeric confirmation (°C).
TEMPERATURE_CONFIRM_TOLERANCE = 0.5

#: Model confirm field -> wire field name(s), in the preference order
#: ``_parse_status`` consults them (mirrors core ``WIRE_CONFIRM_FIELDS``).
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

_MISSING = object()


def canonical_confirm_field(field_name: str) -> str:
    """Resolve a wire confirm-field name to its model name.

    Model names and unknown names pass through unchanged.
    """
    return WIRE_TO_MODEL_FIELD.get(field_name, field_name)


def normalize_confirm_value(field_name: str, value: Any) -> Any:
    """Normalise a receipt value into model semantics for ``field_name``.

    Boolean model fields follow ``_parse_status``: their truthy wire
    values map to ``True``, every other non-``None`` value to
    ``False`` (so ``chargeStatus=1`` → ``is_charging=True``, ``0`` →
    ``False``).  All other values pass through unchanged.
    """
    truthy = _BOOL_TRUTHY.get(canonical_confirm_field(field_name))
    if truthy is None or value is None:
        return value
    return value in truthy


def matches_expect(field_name: str, actual: Any, expected: Any) -> bool:
    """Return whether receipt ``actual`` satisfies ``expected``.

    Mirrors core ``matches_expect``: ``actual`` is normalised first.
    ``EXPECT_TARGET`` never matches here — it must be resolved to a
    concrete target by the caller (``begin(expected=...)``) before
    comparison.  Numeric expectations match within
    :data:`TEMPERATURE_CONFIRM_TOLERANCE` when the field is
    ``climate_temp`` and exactly otherwise; booleans compare after
    normalisation (and never equal a non-bool); anything else
    compares by equality.  ``None`` never matches.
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

class CommandResult(str, Enum):
    """Lifecycle states of an issued command, confirmation included."""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    #: Sent (or send attempted) but the confirming status never arrived.
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class CommandOutcome:
    """Terminal outcome of a tracked command."""

    command_id: str
    msg_id: str
    result: CommandResult
    fields: Mapping = field(default_factory=dict)


@dataclass
class _Pending:
    command_id: str
    confirm_fields: Tuple[str, ...]
    started_at: float
    fields: Dict[str, Any] = field(default_factory=dict)
    confirm_expect: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}))


class CarLink:
    """Track issued commands until their confirming receipt arrives."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        receipt_timeout_s: float = 30.0,
    ) -> None:
        self._clock = clock
        self._receipt_timeout_s = float(receipt_timeout_s)
        self._pending: Dict[str, _Pending] = {}
        self._counter = 0

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def begin(
        self,
        command_id: str,
        *,
        msg_id: Optional[object] = None,
        confirm_fields: Iterable[str],
        expected: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Register a pending command and return its message id.

        ``confirm_fields`` is a required keyword: the HA mirror has
        no core registry to fall back to, so the caller states which
        status fields would confirm this command (empty = any first
        receipt confirms).  Field names may use model or wire
        vocabulary; both are canonicalised to model names.
        ``expected`` maps confirm-field names (model or wire
        vocabulary) to the value a receipt must carry for the field
        to count — the mirror of core's ``confirm_expect``.  This is
        how ``set_temperature`` resolves its ``EXPECT_TARGET``
        sentinel to the concrete target temperature (matched within
        ±0.5).  Without ``expected``, confirmation is presence-only.
        Without ``msg_id`` one is generated as
        ``f"{command_id}-{n}"`` with ``n`` counting up from 1.
        A ``msg_id`` that is already pending raises ``ValueError``.
        """
        if msg_id is None:
            while True:
                self._counter += 1
                msg_id_str = f"{command_id}-{self._counter}"
                if msg_id_str not in self._pending:
                    break
        else:
            msg_id_str = str(msg_id)
        if msg_id_str in self._pending:
            raise ValueError(f"duplicate pending msg_id: {msg_id_str!r}")
        expect: Dict[str, Any] = {}
        if expected:
            for name, value in expected.items():
                expect[canonical_confirm_field(str(name))] = value
        self._pending[msg_id_str] = _Pending(
            command_id=command_id,
            confirm_fields=tuple(
                canonical_confirm_field(str(name))
                for name in confirm_fields
            ),
            started_at=float(self._clock()),
            confirm_expect=MappingProxyType(expect),
        )
        return msg_id_str

    def on_receipt(self, msg_id: object, fields: object) -> Optional[CommandOutcome]:
        """Accumulate a receipt for ``msg_id``.

        Unknown or already-terminal ids return ``None``.  Receipt
        field names are canonicalised before accumulation (a wire
        name such as ``acTemperature`` is stored under its model
        name ``climate_temp``), and receipt fields merge into the
        accumulated fields (``None`` never overwrites a known
        value).  With no confirm fields the first receipt is
        ``SUCCESS``; otherwise every confirm field must be present,
        non-``None`` and — where an expectation is declared —
        matching it after normalisation.  A present-but-wrong value
        stays pending (``None``); it never settles ``SUCCESS``.
        Terminal outcomes remove the pending entry.
        """
        msg_id_str = str(msg_id)
        pending = self._pending.get(msg_id_str)
        if pending is None:
            return None
        update = fields if isinstance(fields, Mapping) else {}
        canonical = {
            canonical_confirm_field(str(name)): value
            for name, value in dict(update).items()
        }
        pending.fields = merge_status(pending.fields, canonical)
        if self._confirmed(pending):
            del self._pending[msg_id_str]
            return CommandOutcome(
                command_id=pending.command_id,
                msg_id=msg_id_str,
                result=CommandResult.SUCCESS,
                fields=MappingProxyType(dict(pending.fields)),
            )
        return None

    @staticmethod
    def _confirmed(pending: _Pending) -> bool:
        for name in pending.confirm_fields:
            canonical_name = canonical_confirm_field(name)
            value = pending.fields.get(canonical_name)
            if value is None:
                value = pending.fields.get(name)
            if value is None:
                for wire in WIRE_CONFIRM_FIELDS.get(canonical_name, ()):
                    value = pending.fields.get(wire)
                    if value is not None:
                        break
            if value is None:
                return False
            expected = pending.confirm_expect.get(canonical_name, _MISSING)
            if expected is not _MISSING and not matches_expect(
                    name, value, expected):
                return False
        return True

    def poll_timeouts(self) -> List[CommandOutcome]:
        """Expire pending commands older than the receipt timeout.

        Elapsed time must be strictly greater than
        ``receipt_timeout_s``; each expired command ends
        ``UNCONFIRMED`` and is removed.
        """
        now = float(self._clock())
        expired = [
            msg_id
            for msg_id, pending in self._pending.items()
            if now - pending.started_at > self._receipt_timeout_s
        ]
        outcomes: List[CommandOutcome] = []
        for msg_id in expired:
            outcome = self._finish(msg_id, CommandResult.UNCONFIRMED)
            if outcome is not None:
                outcomes.append(outcome)
        return outcomes

    def fail(self, msg_id: object) -> Optional[CommandOutcome]:
        """Terminate one pending command as ``FAILED``."""
        return self._finish(str(msg_id), CommandResult.FAILED)

    def expire(self, msg_id: object) -> Optional[CommandOutcome]:
        """Terminate one pending command as ``UNCONFIRMED`` now.

        Single-id counterpart of :meth:`poll_timeouts` for callers
        that learn synchronously that no confirming receipt is
        coming (e.g. a response envelope without receipt fields).
        Unknown or already-terminal ids return ``None``.
        """
        return self._finish(str(msg_id), CommandResult.UNCONFIRMED)

    def fail_all(self) -> List[CommandOutcome]:
        """Terminate every pending command as ``FAILED``."""
        outcomes: List[CommandOutcome] = []
        for msg_id in list(self._pending):
            outcome = self._finish(msg_id, CommandResult.FAILED)
            if outcome is not None:
                outcomes.append(outcome)
        return outcomes

    def _finish(
        self, msg_id: str, result: CommandResult
    ) -> Optional[CommandOutcome]:
        pending = self._pending.pop(msg_id, None)
        if pending is None:
            return None
        return CommandOutcome(
            command_id=pending.command_id,
            msg_id=msg_id,
            result=result,
            fields=MappingProxyType(dict(pending.fields)),
        )
