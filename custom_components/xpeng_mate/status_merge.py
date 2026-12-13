"""HA-local pure status-merge helpers (mirror of core ``status_merge``).

Mirrors the core ``xpengmate.status_merge`` pure functions
(``merge_status`` / ``is_fresh`` / ``dedupe_update`` /
``dedupe_updates``) for the standalone Home Assistant component,
which must not import ``xpengmate`` core.  The *idea* — three-state
status where an absent value must not overwrite a known one,
freshness windows for pushed status, and message-id dedupe —
follows the organization of the external project dale0525/XPeng,
cited under the MIT License (author-confirmed 2026-12-13; see
NOTICE §2).  This implementation is written from scratch against
our own status shapes (mappings and dataclass-style status objects
alike) and performs no I/O.

Three-state rule: ``None`` means "not reported", never "reported
as off".  An update carrying ``None`` therefore leaves the known
value alone; every other value — including ``False`` and ``0`` —
wins.  All functions here are pure: no I/O, no mutation of inputs.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Iterable, List, Optional

#: Keys an update may carry its message id under, in preference order.
_MSG_ID_KEYS = ("msg_id", "msgId")


def _msg_id_of(update: Any) -> Optional[Any]:
    """The update's message id, or ``None`` when it carries none."""
    if isinstance(update, Mapping):
        for key in _MSG_ID_KEYS:
            if key in update:
                return update[key]
        return None
    for key in _MSG_ID_KEYS:
        value = getattr(update, key, None)
        if value is not None:
            return value
    return None


def merge_status(base: Any, update: Any) -> Any:
    """Overlay ``update`` on ``base``; ``None`` in update never wins.

    Mappings merge into a new dict.  Other objects merge
    attribute-wise onto a shallow copy, preserving the base
    object's type.  Neither input is modified.  A ``None`` base
    yields a copy of ``update`` unchanged (nothing known to
    protect yet).
    """
    if base is None:
        return dict(update) if isinstance(update, Mapping) else copy.copy(update)
    if isinstance(base, Mapping) or isinstance(update, Mapping):
        if not (isinstance(base, Mapping) and isinstance(update, Mapping)):
            raise TypeError("merge_status: cannot merge a mapping with a non-mapping")
        merged = dict(base)
        for key, value in update.items():
            if value is not None:
                merged[key] = value
        return merged
    merged = copy.copy(base)
    for key, value in vars(update).items():
        if value is not None:
            setattr(merged, key, value)
    return merged


def is_fresh(
    observed_at: Any,
    now: Any,
    window_s: float = 300.0,
) -> bool:
    """Whether ``observed_at`` is within ``window_s`` before ``now``.

    The window is inclusive: an observation exactly ``window_s``
    old is still fresh.  Unknown (``None``) observations are never
    fresh, and neither are future timestamps — a clock-skewed
    stamp must not read as confirmed-recent.  ``datetime`` pairs
    are supported as well as epoch numbers; mixing the two raises
    ``TypeError``.
    """
    if window_s < 0:
        raise ValueError(f"window_s must be >= 0, got {window_s!r}")
    if observed_at is None:
        return False
    if isinstance(observed_at, datetime) or isinstance(now, datetime):
        if not (isinstance(observed_at, datetime) and isinstance(now, datetime)):
            raise TypeError("is_fresh: observed_at and now must both be datetime or both numeric")
        age_s = (now - observed_at).total_seconds()
    else:
        age_s = float(now) - float(observed_at)
    return 0.0 <= age_s <= float(window_s)


def dedupe_update(update: Any, seen_ids: Iterable[Any] = ()) -> Optional[Any]:
    """Return ``update`` unless its msg_id was already seen.

    Pure check: ``seen_ids`` is consulted, never mutated —
    recording the id is the caller's job.  Updates without a
    msg_id cannot be deduped and pass through unchanged.
    """
    msg_id = _msg_id_of(update)
    if msg_id is None:
        return update
    return None if msg_id in set(seen_ids) else update


def dedupe_updates(
    updates: Iterable[Any],
    seen_ids: Iterable[Any] = (),
) -> List[Any]:
    """Keep the first occurrence of each msg_id in ``updates``.

    ``seen_ids`` seeds the already-processed ids; it is not
    mutated.  Updates without a msg_id are kept in place.
    """
    seen = set(seen_ids)
    kept: List[Any] = []
    for update in updates:
        msg_id = _msg_id_of(update)
        if msg_id is not None:
            if msg_id in seen:
                continue
            seen.add(msg_id)
        kept.append(update)
    return kept
