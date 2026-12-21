"""Pending-control declaration tracker (confirm/timeout/failure only).

MIT-licensed reference: the *structure* here — register a command as
pending when issued, accumulate its confirmation receipts under the
message id, and settle it as SUCCESS / UNCONFIRMED / FAILED — follows
the control-loop organization of the external project
dale0525/XPeng, cited under the MIT License (author-confirmed
2026-12-13; see NOTICE §2).  No code or text from that project is
reproduced; this implementation is written from scratch against our
own ``car_commands`` registry and status shapes.

Clean-room boundary: this module is declarations/tracking only.  It
performs no I/O, owns no transport, and sends nothing.  Issuing a
command and pushing its receipts in remain the caller's job; given a
receipt, this tracker alone decides when a pending command is
confirmed.
confirmed.  Confirmation is value-directional: a field only counts
when present (non-``None``) *and* matching its registered
``confirm_expect`` (see ``xpengmate.car_commands``); a mismatched
value stays pending until a matching receipt or timeout — it never
settles SUCCESS.  Receipts may use model field names or the wire
names registered in ``WIRE_CONFIRM_FIELDS``; either vocabulary is
normalised before the comparison.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from xpengmate.car_commands import (
    WIRE_CONFIRM_FIELDS,
    CommandResult,
    canonical_confirm_field,
    get_command,
    matches_expect,
)
from xpengmate.status_merge import merge_status

_MISSING = object()


@dataclass(frozen=True)
class CommandOutcome:
    """Terminal outcome of one tracked command.

    ``fields`` is the accumulated receipt snapshot at settlement:
    what had been seen when the command confirmed, timed out, or
    failed.
    """

    command_id: str
    msg_id: str
    result: CommandResult
    fields: Mapping[str, Any]


@dataclass
class _Pending:
    """Book-keeping for one in-flight command."""

    command_id: str
    msg_id: str
    confirm_fields: Tuple[str, ...]
    started_at: float
    fields: Dict[str, Any]
    confirm_expect: Mapping[str, Any]
    issued_wall_at: Optional[float] = None


class CarLink:
    """Track issued commands from registration to terminal outcome.

    :meth:`begin` registers a pending command; :meth:`on_receipt`
    accumulates fields reported under its message id and confirms it
    once every confirm field has arrived *with its expected value*
    (or immediately, when the command declares none — such a SUCCESS
    means only that a receipt was seen, never that the action
    happened); :meth:`poll_timeouts` settles expired commands as
    UNCONFIRMED; :meth:`fail`/:meth:`fail_all` settle them as FAILED.
    Settled commands leave the pending set — a later receipt for the
    same id is unknown and ignored.

    ``clock`` is injectable for tests; ``receipt_timeout_s`` is the
    (strictly exceeded) age at which a pending command expires.
    """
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
        """Commands still awaiting confirmation or settlement."""
        return len(self._pending)

    def is_pending(self, msg_id: str) -> bool:
        """True while ``msg_id`` is awaiting confirmation or timeout."""
        return msg_id in self._pending

    def pending_ids(self) -> Tuple[str, ...]:
        """Snapshot of currently pending message ids in registration order."""
        return tuple(self._pending.keys())

    def begin(
        self,
        command_id: str,
        *,
        msg_id: Optional[str] = None,
        confirm_fields: Optional[Iterable[str]] = None,
        expected: Optional[Mapping[str, Any]] = None,
        issued_wall_at: Optional[float] = None,
    ) -> str:
        """Register ``command_id`` as pending and return its msg_id.

        Without ``confirm_fields``, the fields and their value
        expectations come from the ``car_commands`` registry (an
        unknown ``command_id`` raises ``KeyError``).  With explicit
        ``confirm_fields``, expectations default to none (presence
        only) unless ``expected`` supplies them.  ``expected`` maps
        confirm-field names (model or wire vocabulary) to the value a
        receipt must carry, overriding the registry per field — this
        is how ``set_temperature`` resolves its ``EXPECT_TARGET``
        sentinel to the concrete target temperature (matched within
        ±0.5).  Without ``msg_id``, one is minted as
        ``f"{command_id}-{n}"`` from a per-link counter starting at
        1.  A ``msg_id`` already pending raises ``ValueError``.
        """
        if confirm_fields is None:
            command = get_command(command_id)
            fields: Tuple[str, ...] = command.confirm_fields
            expect: Dict[str, Any] = dict(command.confirm_expect)
        else:
            fields = tuple(confirm_fields)
            expect = {}
        if msg_id is None:
            msg_id = self._mint_msg_id(command_id)
        elif msg_id in self._pending:
            raise ValueError(f"duplicate msg_id: {msg_id!r}")
        if expected:
            for name, value in expected.items():
                expect[canonical_confirm_field(name)] = value
        self._pending[msg_id] = _Pending(
            command_id=command_id,
            msg_id=msg_id,
            confirm_fields=fields,
            started_at=self._clock(),
            fields={},
            confirm_expect=MappingProxyType(expect),
            issued_wall_at=issued_wall_at,
        )
        return msg_id

    def on_receipt(
        self,
        msg_id: str,
        fields: Mapping[str, Any],
        *,
        observed_at: Optional[float] = None,
    ) -> Optional[CommandOutcome]:
        """Accumulate one receipt; confirm when every field matches.

        Unknown ids return ``None``. When both ``issued_wall_at`` (at
        :meth:`begin`) and ``observed_at`` are supplied and
        ``observed_at < issued_wall_at``, the stale pre-command snapshot is
        ignored so delayed status polls cannot falsely confirm or overwrite
        post-command state. A command with no confirm fields succeeds on its
        first non-stale receipt; otherwise it succeeds once every confirm
        field is present (non-``None``) and — where an expectation is
        declared — carries the expected value after normalisation.
        """
        entry = self._pending.get(msg_id)
        if entry is None:
            return None
        if (
            entry.issued_wall_at is not None
            and observed_at is not None
            and float(observed_at) < float(entry.issued_wall_at)
        ):
            return None
        canonical = {
            canonical_confirm_field(name): value
            for name, value in fields.items()
        }
        entry.fields = merge_status(entry.fields, canonical)
        if self._confirmed(entry):
            del self._pending[msg_id]
            return self._outcome(entry, CommandResult.SUCCESS)
        return None

    @staticmethod
    def _confirmed(entry: _Pending) -> bool:
        for name in entry.confirm_fields:
            value = entry.fields.get(canonical_confirm_field(name))
            if value is None:
                value = entry.fields.get(name)
            if value is None:
                for wire in WIRE_CONFIRM_FIELDS.get(
                        canonical_confirm_field(name), ()):
                    value = entry.fields.get(wire)
                    if value is not None:
                        break
            if value is None:
                return False
            expected = entry.confirm_expect.get(
                canonical_confirm_field(name), _MISSING)
            if expected is not _MISSING and not matches_expect(
                    name, value, expected):
                return False
        return True

    def poll_timeouts(self) -> List[CommandOutcome]:
        """Settle every command older than the receipt timeout.

        Elapsed time must strictly exceed ``receipt_timeout_s``; at
        exactly the timeout a command is still pending.  Expired
        commands settle as UNCONFIRMED and leave the pending set.
        """
        now = self._clock()
        expired = [
            entry
            for entry in self._pending.values()
            if now - entry.started_at > self._receipt_timeout_s
        ]
        outcomes = []
        for entry in expired:
            del self._pending[entry.msg_id]
            outcomes.append(self._outcome(entry, CommandResult.UNCONFIRMED))
        return outcomes

    def fail(self, msg_id: str) -> Optional[CommandOutcome]:
        """Settle ``msg_id`` as FAILED; unknown ids return ``None``."""
        entry = self._pending.pop(msg_id, None)
        if entry is None:
            return None
        return self._outcome(entry, CommandResult.FAILED)

    def fail_all(self) -> List[CommandOutcome]:
        """Settle every pending command as FAILED, in begin order."""
        entries = list(self._pending.values())
        self._pending.clear()
        return [self._outcome(entry, CommandResult.FAILED) for entry in entries]

    def _mint_msg_id(self, command_id: str) -> str:
        while True:
            self._counter += 1
            msg_id = f"{command_id}-{self._counter}"
            if msg_id not in self._pending:
                return msg_id

    @staticmethod
    def _outcome(entry: _Pending, result: CommandResult) -> CommandOutcome:
        return CommandOutcome(
            command_id=entry.command_id,
            msg_id=entry.msg_id,
            result=result,
            fields=MappingProxyType(dict(entry.fields)),
        )
