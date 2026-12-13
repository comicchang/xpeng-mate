"""Adaptive sampling schedule: mode state machine, jitter, per-VIN phase, backoff.

Implements the scheduling model of ``06-离线项设计.md`` §2.3-§2.4 as a pure
decision object. The policy answers one question: "how long until the next
sample for this vehicle?". It never sleeps, never opens a socket, and does not
import the collectors or the HTTP layer. The caller owns the clock, the loop and
the retry logic.

Modes
-----
* ``idle``: the baseline interval ``base_interval`` (today's behaviour).
* ``charging``: ``base_interval * charging_factor``. The default factor is 0.25,
  the upper bound recommended by §2.3 (``B_c <= B/4``). ``[未验证]`` on real data.
* ``error``: the mode is recorded for observability. The interval itself is
  governed by the backoff floor (see below), not by a multiplier.

Mode transitions are driven only by :meth:`SamplingPolicy.observe`. The policy
does not infer charging from coordinates or any other payload.

Jitter and phase
----------------
Every planned interval is scaled by ``1 + U(-j, +j)`` with ``j = JITTER_FRACTION``
(0.1). Jitter is drawn from the injected :class:`random.Random`, so a seeded
policy is fully reproducible.

Each VIN also gets a stable phase offset ``phi_vin in [0, base)`` derived from
SHA-256 of the VIN, so it does not depend on ``PYTHONHASHSEED`` and is identical
across processes. The offset is added to the **first** interval planned for that
VIN only. Adding it on every call would merely lengthen each period and would
not stagger the vehicles; applying it once shifts the first sample of each
vehicle onto a different point of the cycle, and the jitter then decorrelates
the rest.

Backoff fusion with an external :class:`xpengmate.http.Backoff`
---------------------------------------------------------------
The policy does **not** own an exponential schedule. The exponential growth
(full jitter, ``U(0, min(cap, base * 2**k))``) stays in ``Backoff``. The caller:

1. after the transport layer has exhausted its own retries (``ApiClient``
   ``max_attempts``), draws ``delay = backoff.next_delay()``;
2. passes it to :meth:`SamplingPolicy.accept_backoff`;
3. after any successful sample, calls :meth:`SamplingPolicy.reset_backoff`
   together with ``backoff.reset()``.

Within one failure streak the policy keeps the **maximum** delay it has been
handed (a running floor). Later, smaller delays cannot shorten a wait that is
already in force. The floor applies in every mode: a vehicle that is charging
while in backoff still waits the full backoff, and the charging cadence resumes
only once the floor is cleared by a success. Keeping both mechanisms in one
place with a monotone floor is what prevents the double-backoff amplification
described in §2.4.
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Optional, Set

#: Recognised mode names, as accepted by :meth:`SamplingPolicy.observe`.
MODE_IDLE = "idle"
MODE_CHARGING = "charging"
MODE_ERROR = "error"
MODES = frozenset({MODE_IDLE, MODE_CHARGING, MODE_ERROR})

#: Fractional jitter applied to each planned interval (§2.3, ``j``).
JITTER_FRACTION = 0.1

#: Default multiplier for the charging interval (§2.3, ``B_c <= B/4``).
DEFAULT_CHARGING_FACTOR = 0.25

#: Hard lower bound for any planned interval, in seconds.
MIN_INTERVAL_S = 10.0

#: Hard upper bound for any planned interval, in seconds. Also caps accepted backoff.
MAX_INTERVAL_S = 3600.0


def _clamp(seconds: float) -> float:
    return min(MAX_INTERVAL_S, max(MIN_INTERVAL_S, seconds))


def _finite_number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


class SamplingPolicy:
    """Decides the interval until the next sample for one vehicle.

    One instance tracks one vehicle: mode and backoff floor are instance state.
    :meth:`next_interval` takes the VIN only to derive that vehicle's phase
    offset. Callers with several vehicles create one policy per vehicle.

    Args:
        base_interval: Baseline (idle) interval ``B`` in seconds, within
            ``[MIN_INTERVAL_S, MAX_INTERVAL_S]``.
        rng: Source of jitter. Defaults to a fresh :class:`random.Random`.
            Inject a seeded instance for reproducible schedules.
        charging_factor: Multiplier applied to ``base_interval`` in charging
            mode, in ``(0, 1]``.
    """

    def __init__(self,
                 base_interval: float,
                 rng: Optional[random.Random] = None,
                 charging_factor: float = DEFAULT_CHARGING_FACTOR):
        base = _finite_number("base_interval", base_interval)
        if not MIN_INTERVAL_S <= base <= MAX_INTERVAL_S:
            raise ValueError(
                f"base_interval must be in [{MIN_INTERVAL_S}, {MAX_INTERVAL_S}] s, "
                f"got {base_interval!r}")
        factor = _finite_number("charging_factor", charging_factor)
        if not 0.0 < factor <= 1.0:
            raise ValueError(f"charging_factor must be in (0, 1], got {charging_factor!r}")

        self.base_interval = base
        self.charging_factor = factor
        self._rng = rng if rng is not None else random.Random()
        self._mode = MODE_IDLE
        self._backoff_floor = 0.0
        self._phased: Set[str] = set()

    @property
    def mode(self) -> str:
        """Current mode: one of :data:`MODES`."""
        return self._mode

    @property
    def backoff_floor(self) -> float:
        """Smallest interval the policy will currently return, from backoff alone."""
        return self._backoff_floor

    def observe(self, state: str) -> None:
        """Switch mode from an observed vehicle state.

        Args:
            state: ``"idle"``, ``"charging"`` or ``"error"``.

        Raises:
            ValueError: if ``state`` is not a recognised mode.

        Does not touch the backoff floor. Clearing a backoff is an explicit
        :meth:`reset_backoff` call made after a successful sample.
        """
        if state not in MODES:
            raise ValueError(f"unknown state {state!r}; expected one of {sorted(MODES)}")
        self._mode = state

    def phase_offset(self, vin: str) -> float:
        """Return the stable phase offset ``phi_vin`` in ``[0, base_interval)``.

        Derived from SHA-256 of the VIN, so it is identical across instances,
        processes and Python versions.
        """
        if not isinstance(vin, str) or not vin:
            raise ValueError("vin must be a non-empty string")
        digest = hashlib.sha256(vin.encode("utf-8")).digest()
        fraction = int.from_bytes(digest[:8], "big") / float(1 << 64)
        return fraction * self.base_interval

    def next_interval(self, vin: str) -> float:
        """Return the seconds to wait before the next sample for ``vin``.

        The result is ``mode_base * (1 + U(-j, j))``, plus the VIN's phase offset
        on its first call, then floored by the backoff and clamped to
        ``[MIN_INTERVAL_S, MAX_INTERVAL_S]``. The returned value is always within
        those bounds.
        """
        if not isinstance(vin, str) or not vin:
            raise ValueError("vin must be a non-empty string")
        coefficient = self.charging_factor if self._mode == MODE_CHARGING else 1.0
        jitter = self._rng.uniform(-JITTER_FRACTION, JITTER_FRACTION)
        interval = self.base_interval * coefficient * (1.0 + jitter)
        if vin not in self._phased:
            self._phased.add(vin)
            interval += self.phase_offset(vin)
        interval = max(interval, self._backoff_floor)
        return _clamp(interval)

    def accept_backoff(self, seconds: float) -> None:
        """Extend the backoff floor to at least ``seconds``.

        Only lengthens: a value smaller than the current floor is ignored. The
        floor is capped at ``MAX_INTERVAL_S``. See the module docstring for how
        this composes with an external :class:`xpengmate.http.Backoff`.

        Raises:
            ValueError: if ``seconds`` is not a finite, non-negative number.
        """
        delay = _finite_number("seconds", seconds)
        if delay < 0.0:
            raise ValueError(f"seconds must be >= 0, got {seconds!r}")
        self._backoff_floor = min(MAX_INTERVAL_S, max(self._backoff_floor, delay))

    def reset_backoff(self) -> None:
        """Clear the backoff floor. Call after a successful sample, with ``Backoff.reset()``."""
        self._backoff_floor = 0.0
