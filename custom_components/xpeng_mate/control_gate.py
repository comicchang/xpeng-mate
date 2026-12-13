"""HA-local per-command release gate (mirror of core ``control_gate``).

The HA component ships standalone and must not import ``xpengmate``
core, so the default-closed, per-command allowlist is reimplemented
here with identical semantics and the same environment variables:

* ``XPENG_CONTROL_ENABLED`` — ``1``/``true`` (case-insensitive; core
  also accepts ``yes``/``on``) enables the gate; anything else
  (including unset) leaves it disabled.
* ``XPENG_CONTROL_ALLOW`` — comma-separated command ids (canonical
  ids or ``CAR_*`` wire aliases) that are individually released.
  Enabling the gate with an empty allowlist still releases nothing.

An unknown command id is never released, even if listed.  Callers
must invoke :meth:`ControlGate.check` immediately before every
issuance; the gate is consulted per call, never cached.
"""

from __future__ import annotations

import os
from typing import FrozenSet, Mapping, Optional

#: Environment variable switching the gate on (``1``/``true``).
ENABLED_ENV = "XPENG_CONTROL_ENABLED"

#: Environment variable holding the comma-separated allowlist.
ALLOW_ENV = "XPENG_CONTROL_ALLOW"

_TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Canonical mutating command ids (the route keys of the provisional
#: ``ROUTES`` registry in ``xpeng_client``), mirroring the core
#: ``car_commands`` registry ids.
COMMAND_IDS: FrozenSet[str] = frozenset({
    "lock",
    "unlock",
    "find_vehicle",
    "whistle",
    "double_flash",
    "open_trunk",
    "close_trunk",
    "start_vehicle",
    "climate_on",
    "climate_off",
    "set_temperature",
    "start_charging",
    "stop_charging",
})

#: Wire names used by the client's ``_COMMAND_MAP``, resolved to the
#: canonical ids above.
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


def _canonical(command_id: str) -> Optional[str]:
    canonical = _ALIASES.get(command_id, command_id)
    return canonical if canonical in COMMAND_IDS else None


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
            resolved = _canonical(command_id)
            # Keep the raw spelling for unknown ids: it can never
            # match a real command, and check() refuses unknown ids.
            canonical.add(resolved if resolved is not None else command_id)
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
        canonical = _canonical(command_id)
        if canonical is None:
            raise PermissionError(
                f"control refused for unknown command: {command_id!r}"
            )
        if not self.enabled:
            raise PermissionError(
                f"control is disabled; refused command: {canonical!r}"
            )
        if canonical not in self.allowed:
            raise PermissionError(
                f"command not released by control gate: {canonical!r}"
            )
