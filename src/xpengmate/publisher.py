"""Stateful, read-only publish loop on top of :mod:`xpengmate.mqttpub`.

:class:`StatePublisher` remembers what it last *confirmed* on the broker and
turns successive state snapshots into the minimal set of publishes:

* first :meth:`StatePublisher.sync` while offline: discovery configs (once per
  session), ``online`` availability, then the full state snapshot;
* later syncs: a state publish only when at least one whitelisted key differs
  from the last confirmed snapshot. Identical snapshots publish nothing;
* :meth:`StatePublisher.mark_offline`: ``offline`` availability, once per
  online-to-offline transition. The next online sync republishes in full;
* :meth:`StatePublisher.close`: optional discovery cleanup (empty retained
  configs) after going offline.

The broker is never contacted directly. ``client`` needs
``publish(topic, payload, retain=...)``, exactly as in :mod:`xpengmate.mqttpub`,
and must report failure the way :func:`xpengmate.mqttpub.publish` reads it: by
raising, or by returning a non-zero MQTT rc (an object with an ``rc`` attribute,
or a ``(rc, mid)`` tuple). A non-zero rc raises ``RuntimeError``.

Diff granularity. The state topic carries one retained JSON object, so a
partial object would erase the other retained keys. The *decision* to publish
is therefore per key (any changed key triggers it), but the *payload* is always
the complete whitelisted snapshot.

Debounce. With ``min_interval > 0``, a change arriving sooner than
``min_interval`` seconds after the last confirmed state publish is deferred:
:meth:`sync` returns ``0`` and the baseline is not advanced, so the change is
published by a later :meth:`sync` once the interval has elapsed (or is
superseded by an identical snapshot, in which case nothing is sent).

Failure semantics. Validation runs before anything is sent: a VIN- or UID-shaped
whitelisted value makes :meth:`sync` raise ``ValueError`` with nothing published.
Every publish is then attempted once. If ``client.publish`` raises, or reports a
non-zero rc (``RuntimeError``), the error propagates and nothing is swallowed.
The confirmed baseline advances only after the state publish returns without
error, so a rejected snapshot never counts as sent: a later :meth:`sync` diffs
against what the broker accepted, and reverting to the old snapshot publishes
nothing. Discovery and availability set their own flags only after their publish
succeeds. The failed message is *not* replayed by this object. A later
:meth:`sync` recomputes what still needs sending from the confirmed baseline,
which may re-send discovery configs that were not yet confirmed; that is
idempotent for retained messages. The caller decides whether and when to call
again; there is no retry loop here.
"""

from __future__ import annotations

import time
from typing import Any, Callable, List, Mapping, Optional

from .mqttpub import (
    Message,
    STATE_KEYS,
    build_availability,
    build_discovery_cleanup,
    build_discovery_messages,
    build_state_messages,
    publish,
)


class StatePublisher:
    """Publish state changes for one vehicle alias. Not thread-safe."""

    def __init__(
        self,
        client: Any,
        alias: str,
        vehicle_name: str,
        *,
        clock: Optional[Callable[[], float]] = None,
        min_interval: float = 0.0,
    ) -> None:
        if min_interval < 0:
            raise ValueError("min_interval must be >= 0")
        # Validates alias and vehicle_name eagerly; raises ValueError on VIN- or UID-like input.
        self._discovery = build_discovery_messages(alias, vehicle_name)
        self._cleanup = build_discovery_cleanup(alias)
        self._client = client
        self._alias = alias
        self._clock = clock if clock is not None else time.monotonic
        self._min_interval = float(min_interval)
        self._online = False
        self._discovery_sent = False
        self._confirmed: dict[str, Any] = {}
        self._confirmed_at: Optional[float] = None

    @property
    def online(self) -> bool:
        """True after an ``online`` availability publish with no later offline."""
        return self._online

    def sync(self, state: Mapping[str, Any]) -> int:
        """Publish whatever differs from the confirmed baseline.

        Returns the number of MQTT messages published by this call. Values are
        validated first: a VIN- or UID-shaped whitelisted value raises
        ``ValueError`` with nothing published, even on a first sync that would
        otherwise send discovery. Raises whatever ``client.publish`` raises, and
        ``RuntimeError`` on a non-zero rc; see module docstring.
        """
        body = {k: state[k] for k in STATE_KEYS if state.get(k) is not None}
        # Built before any send, so a rejected value leaves nothing on the broker.
        state_msgs = build_state_messages(self._alias, body)
        count = 0

        if not self._online:
            if not self._discovery_sent:
                count += publish(self._client, self._discovery)
                self._discovery_sent = True
            count += publish(self._client, [build_availability(self._alias, online=True)])
            self._online = True
            count += self._send_state(state_msgs, body)
            return count

        if self._confirmed_at is None:
            # Online but no confirmed snapshot: an earlier state publish failed.
            return self._send_state(state_msgs, body)
        changed = {k for k in set(body) | set(self._confirmed)
                   if body.get(k) != self._confirmed.get(k)}
        if not changed:
            return 0
        if self._min_interval and self._clock() - self._confirmed_at < self._min_interval:
            return 0
        return self._send_state(state_msgs, body)

    def mark_offline(self) -> int:
        """Publish ``offline`` once per online-to-offline transition.

        A no-op when already offline. Clears the confirmed baseline so the next
        :meth:`sync` republishes the full snapshot. Returns messages published.
        """
        if not self._online:
            return 0
        publish(self._client, [build_availability(self._alias, online=False)])
        self._online = False
        self._confirmed = {}
        self._confirmed_at = None
        return 1

    def close(self, *, cleanup_discovery: bool = False) -> int:
        """Go offline; optionally delete the retained discovery configs.

        ``cleanup_discovery=True`` publishes empty retained payloads on every
        discovery topic for this alias, which removes the entities from HA.
        Discovery is sent again by the next :meth:`sync`. Returns messages published.
        """
        count = self.mark_offline()
        if cleanup_discovery and self._discovery_sent:
            count += publish(self._client, self._cleanup)
            self._discovery_sent = False
        return count

    def _send_state(self, messages: List[Message], body: Mapping[str, Any]) -> int:
        # Advance the baseline only once publish() has returned. A raise (transport
        # error or non-zero rc) leaves the previously confirmed snapshot in place.
        sent = publish(self._client, messages)
        self._confirmed = dict(body)
        self._confirmed_at = self._clock()
        return sent
