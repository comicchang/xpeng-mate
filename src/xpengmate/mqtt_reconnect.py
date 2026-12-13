"""Pure MQTT reconnection backoff and network-switch debounce policies.

MIT-licensed structural reference: ``dale0525/XPeng``
(``packages/protocol/src/mqtt-reconnect.ts``, see ``NOTICE`` §2).

Contains no sockets, threads, or timers so callers (and unit tests) can drive
deterministic reconnection loops across Wi-Fi / cellular switches and offline
windows without spinning or hammering the broker.
"""

from __future__ import annotations

import math
from typing import Tuple

#: Exponential-ish backoff sequence in seconds: fast initial recovery, capped at 60 s.
MQTT_RECONNECT_DELAYS_S: Tuple[float, ...] = (2.0, 5.0, 10.0, 20.0, 30.0, 60.0)

#: Short debounce window (seconds) to coalesce bursty network-change callbacks.
NETWORK_SWITCH_DEBOUNCE_S: float = 0.5

VALID_LINK_STATES = frozenset({"idle", "connecting", "online", "offline"})


def next_reconnect_delay(attempt: int) -> float:
    """Return the delay in seconds before reconnection attempt ``attempt`` (0-based)."""
    if isinstance(attempt, bool) or not isinstance(attempt, (int, float)):
        raise ValueError(f"attempt must be a number, got {attempt!r}")
    if not math.isfinite(attempt):
        raise ValueError(f"attempt must be finite, got {attempt!r}")
    idx = max(0, min(int(math.floor(attempt)), len(MQTT_RECONNECT_DELAYS_S) - 1))
    return MQTT_RECONNECT_DELAYS_S[idx]


def decide_network_change_action(
    *,
    has_session: bool,
    state: str,
    available: bool,
    switched: bool = False,
) -> str:
    """Decide the MQTT connector's next action on an OS network change event.

    Returns one of:
    - ``"none"``: no active session, or already online on the same network.
    - ``"pause"``: no network available; pause backoff timers until connectivity returns.
    - ``"reconnect-now"``: network recovered or active interface switched; reset backoff
      and reconnect after ``NETWORK_SWITCH_DEBOUNCE_S``.
    - ``"defer-after-connect"``: a connect attempt is already in flight; schedule an
      immediate reconnect once it settles.
    """
    if state not in VALID_LINK_STATES:
        raise ValueError(f"unknown MQTT link state: {state!r}")
    if not has_session:
        return "none"
    if not available:
        return "pause"
    if state == "connecting":
        return "defer-after-connect"
    if state == "online":
        return "reconnect-now" if switched else "none"
    return "reconnect-now"
