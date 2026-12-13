"""Per-command release gate for vehicle control (default closed).

This module is the kill-switch layer required before any verified
transport may carry a mutating command: control stays *disabled by
default*, and each command must be individually allowed before it may
be issued.  Callers must invoke :meth:`ControlGate.check` immediately
before every issuance; because the gate is consulted per call (never
cached as a one-time decision at import/startup), disabling it —
rebuilding the gate or removing the allow entries — takes effect on
the very next command, with no restart of any other component.

Configuration via environment (see :meth:`ControlGate.from_env`):

* ``XPENG_CONTROL_ENABLED`` — ``1``/``true`` (case-insensitive) enables
  the gate; anything else (including unset) leaves it disabled.
* ``XPENG_CONTROL_ALLOW`` — comma-separated command ids (canonical ids
  or ``CAR_*`` wire aliases) that are individually released.  Enabling
  the gate with an empty allowlist still releases nothing.

An unknown command id is never released, even if listed.
"""

from __future__ import annotations

import os
from typing import FrozenSet, Mapping, Optional

from xpengmate.car_commands import UnknownCommandError, get_command

#: Environment variable switching the gate on (``1``/``true``).
ENABLED_ENV = "XPENG_CONTROL_ENABLED"

#: Environment variable holding the comma-separated allowlist.
ALLOW_ENV = "XPENG_CONTROL_ALLOW"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class ControlGate:
    """Default-closed, per-command allowlist for control issuance.

    ``enabled=False`` (the default) or a command absent from
    ``allowed`` makes :meth:`check` raise :class:`PermissionError`.
    Wire aliases (``CAR_LOCK``) resolve to their canonical command id.
    """

    def __init__(
        self,
        enabled: bool = False,
        allowed: FrozenSet[str] = frozenset(),
    ) -> None:
        self.enabled = bool(enabled)
        canonical = set()
        for command_id in allowed:
            try:
                canonical.add(get_command(command_id).id)
            except UnknownCommandError:
                # Keep the raw spelling: it can never match a real
                # command, and check() refuses unknown ids outright.
                canonical.add(command_id)
        self.allowed = frozenset(canonical)

    @classmethod
    def from_env(
        cls, env: Optional[Mapping[str, str]] = None
    ) -> "ControlGate":
        """Build a gate from ``XPENG_CONTROL_ENABLED``/``_ALLOW``.

        ``env`` defaults to ``os.environ`` and is injectable for tests.
        """
        if env is None:
            env = os.environ
        enabled = env.get(ENABLED_ENV, "").strip().lower() in _TRUTHY
        allowed = frozenset(
            token.strip()
            for token in env.get(ALLOW_ENV, "").split(",")
            if token.strip()
        )
        return cls(enabled=enabled, allowed=allowed)

    def check(self, command_id: str) -> None:
        """Raise :class:`PermissionError` unless ``command_id`` is released.

        Returns ``None`` only when the gate is enabled and the
        canonical command id is in the allowlist.  Unknown commands
        are refused (never silently released) with the same error.
        """
        try:
            canonical = get_command(command_id).id
        except UnknownCommandError:
            raise PermissionError(
                f"control refused for unknown command: {command_id!r}"
            ) from None
        if not self.enabled:
            raise PermissionError(
                f"control is disabled; refused command: {canonical!r}"
            )
        if canonical not in self.allowed:
            raise PermissionError(
                f"command not released by control gate: {canonical!r}"
            )
