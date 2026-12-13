"""Offline export of the local dataset to CSV and JSON.

Why a dedicated module rather than a flag on the CLI: an export is the one
operation whose output outlives this package. Whatever shape it picks is the
shape somebody will diff next month, so the shape lives in one place with a
docstring explaining it, instead of being re-derived by each command.

**The numbers are not calibrated.** Every exported distance, energy, speed and
power figure carries a companion ``*_unit`` column, and today almost all of them
say ``"unconfirmed"``: the server documents the *types* of these fields but never
their units, and no recovered endpoint pins them. The values are therefore only
meaningful **as a trend for one vehicle across time**. Do not compare them with
a published specification, do not sum them across vehicles, and do not convert
them — a unit column that says ``km`` because it looked plausible is worse than
one that admits it does not know. Anything unavailable stays ``None`` and reaches
the file as an empty cell; it is never rendered as ``0``.

Four things are handled here rather than left to the caller:

1. **Seconds versus milliseconds.** ``trips.start_ts_ms`` / ``end_ts_ms`` and
   ``charging_sessions.started_at`` / ``ended_at`` are the same kind of quantity
   in **different units** — see the unit table on :func:`iso_utc`. Feeding a
   millisecond value to a seconds formatter does not raise; it produces a date
   thousands of years out, which then looks like corrupt data in a spreadsheet.
   Every timestamp therefore goes through :func:`iso_utc`, which takes the
   source unit explicitly rather than guessing from magnitude.
   Every such timestamp also has a ``*_unit`` companion column saying how the
   number was read: ``'ms'`` when the server sent a millisecond epoch and it
   was stored unscaled, ``'s'`` when :func:`models._ms` read it as seconds and
   multiplied by 1000, and ``"unconfirmed"`` when no unit was recorded — every
   row written before those columns existed, and every row whose payload
   carried no timestamp at all. The rendered date is the same either way,
   because it is the honest reading of the stored number; the companion
   column is what keeps a value this package inferred from being presented as
   one the server sent. Unknown is deliberately not ``'ms'``: that word is the
   one claim the number cannot make on its own.
2. **Absence versus zero.** ``None`` and ``0`` mean different things here —
   "the server never reported a distance" versus "the trip was zero-length" —
   and only the first is common. Nothing in this module coalesces them.
3. **A summary row that cannot lose a field.** The summary is nested only
   while it is being built; what leaves this module is one flat row whose keys
   are :data:`SUMMARY_COLUMNS`, in that order. A block that is absent still
   contributes its whole column set as empty cells, so the header does not
   depend on which vehicle is exported first.
4. **A write that either lands or does not happen.** :func:`write_csv` writes
   beside the target and renames over it. ``rows`` is an ``Iterable``, so a
   generator that raises on its third row is a legal input, and truncating the
   target first would replace a good export with a short one and leave the
   exception as the only clue that anything is wrong.

An export materialises one vehicle's rows in memory, because a CSV is a flat
file and a flat file cannot be streamed out of SQLite without duplicating the
driver logic the stats module already owns. For a dataset large enough for that
to hurt, export per vehicle and per date range.
"""

from __future__ import annotations

import csv
import json
import os
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import (Any, Dict, Iterable, List, Mapping, Optional, Sequence,
                    Tuple, Union)

from .stats import (
    BATTERY_HEALTH_UNAVAILABLE,
    CONFIDENCE_NONE,
    CONFIDENCE_REPORTED,
    UNKNOWN_UNIT,
    charging_summary,
    consumption_per_km,
    vehicle_age,
)
from .stats import _share as stats_share
from .storage import CURSOR_SCOPE_TRIPS, Database, unit_label

#: ``stats._share``, imported rather than reimplemented so the two cannot drift.
#: The shared rule is ``whole <= 0`` -> ``None``. A negative denominator is
#: reachable (the parser accepts ``-5.0``), and a copy that tested
#: ``whole in (None, 0)`` would return a confident negative share for it.
_share = stats_share

#: Source unit for ``trips.start_ts_ms`` / ``trips.end_ts_ms`` and every other
#: column whose name ends in ``_ms``.
UNIT_MS = "ms"

#: Source unit for this collector's own clock: ``vehicle_states.observed_at``,
#: ``charging_sessions.started_at`` / ``ended_at``, ``first_seen_at``,
#: ``last_seen_at``, ``cursors.updated_at``, ``poll_log.observed_at``.
UNIT_S = "s"

#: Value of the ``time_unit`` column on every row. The timestamps have already
#: been rendered, so what the consumer is looking at is this — not ``UNIT_S`` or
#: ``UNIT_MS``, which describe the column as stored rather than as exported.
UNIT_ISO_UTC = "iso8601_utc"

#: Exports are "everything this vehicle has", so the row cap exists only to keep
#: the SQL well-formed. Deliberately far above any real table size.
EXPORT_ROW_LIMIT = 1_000_000

#: What a cell looks like when the stored value cannot be a datetime at all.
#: Rendering "" would hide the only symptom of a seconds/milliseconds mixup;
#: rendering a wrong date would invent data. This says so out loud.
UNREPRESENTABLE = "unrepresentable"

#: Columns of :func:`export_trips`, in order. The order is the contract: a CSV
#: consumer reading by position keeps working when a column is appended.
TRIP_COLUMNS = (
    "vin",
    "trip_id",
    "start_time",
    "end_time",
    "duration_ms",
    "duration_unit",
    "distance",
    "distance_unit",
    "distance_basis",
    "assisted_distance",
    "assisted_share",
    "avg_speed",
    "max_speed",
    "speed_unit",
    "energy_per_distance",
    "energy_unit",
    "start_location",
    "end_location",
    "detail_fetched",
    "first_seen_at",
    "last_seen_at",
    "time_unit",
    # Appended, never inserted. This tuple is a positional contract — a CSV
    # reader indexing by column number keeps working when a column is added
    # at the end and stops working the moment one is added in the middle — so
    # the companion columns go last even though they describe the first two
    # time columns. See rule 1 of the module docstring for the vocabulary.
    "start_ts_unit",
    "end_ts_unit",
)

#: Columns of :func:`export_charging_sessions`.
CHARGING_COLUMNS = (
    "vin",
    "session_id",
    "started_at",
    "ended_at",
    "duration_seconds",
    "open",
    "start_soc",
    "end_soc",
    "soc_delta",
    "soc_unit",
    "soc_scale",
    "peak_power",
    "power_unit",
    "energy_added_reported",
    "energy_added_kwh",
    "energy_unit",
    "energy_basis",
    "minutes_to_complete",
    "note",
    "time_unit",
)

#: Key order of each nested summary block — and therefore the summary's schema.
#: The block builders below emit exactly these keys and :func:`_flatten` refuses
#: a block carrying any other, so a field cannot reach the row without also
#: reaching the file.
_ROW_COUNT_KEYS = ("vehicles", "states", "trips", "charging_sessions",
                   "energy_reports", "drive_sections")

_LATEST_STATE_KEYS = ("observed_at", "server_time", "total_mileage",
                      "available_distance", "range_type", "battery_soc",
                      "charging", "driver_door_locked", "hvac_on",
                      "distance_unit", "soc_unit", "time_unit",
                      # Last for the same reason as ``TRIP_COLUMNS``: appended,
                      # so every existing column keeps its position.
                      "server_ts_unit")

_OPEN_SESSION_KEYS = ("session_id", "started_at", "start_soc")

_CONSUMPTION_KEYS = ("start_time", "end_time", "energy_per_distance",
                     "energy_per_distance_unweighted", "distance",
                     "reported_distance", "derived_distance", "trip_count",
                     "unmeasured_trips", "energy_trips", "confidence",
                     "distance_unit", "energy_unit", "note", "time_unit")

_VEHICLE_AGE_KEYS = ("ownership_start_time", "ownership_source",
                     "ownership_confidence", "age_days", "age_years",
                     "lifetime_mileage", "odometer_delta", "trip_mileage",
                     "annualised_distance", "annualised_basis",
                     "annualised_confidence", "distance_unit", "note",
                     "time_unit",
                     # ``ownership_confidence`` says how much to trust *when*
                     # the anchor is; this says whether the number behind it is
                     # even in the unit its column name claims. Kept last to honour
                     # the positional contract above.
                     "ownership_start_unit")

_UNIT_KEYS = ("time", "distance", "energy", "speed", "soc", "power",
              "trip_duration")


def _prefixed(prefix: str, keys: Sequence[str]) -> Tuple[str, ...]:
    """``("block_a", "block_b")`` -> ``("prefix_block_a", "prefix_block_b")``."""
    return tuple(f"{prefix}_{key}" for key in keys)


#: Columns of :func:`export_vehicle_summary`, in order. Its nested blocks are
#: flattened into ``<block>_<field>`` columns — ``latest_state_battery_soc``,
#: ``consumption_distance_unit``, ``row_counts_trips``, ``vehicle_age_age_days``
#: — so the summary is one flat row and the CSV carries exactly what the JSON
#: does. Every exported row has exactly these keys, in this order; the order is
#: the contract, and appending a column is the only change that keeps a
#: positional CSV consumer working.
SUMMARY_COLUMNS = (
    "vin",
    "vehicle_type_name",
    "vehicle_type_code",
    "plate_no",
    "is_owner",
    "total_mileage",
    "distance_unit",
    "first_seen_at",
    "last_seen_at",
    "trips_cursor_ms",
    "battery_state_of_health",
    "battery_state_of_health_available",
    "battery_state_of_health_note",
) + _prefixed("row_counts", _ROW_COUNT_KEYS) \
    + _prefixed("latest_state", _LATEST_STATE_KEYS) \
    + _prefixed("open_charging_session", _OPEN_SESSION_KEYS) \
    + _prefixed("consumption", _CONSUMPTION_KEYS) \
    + _prefixed("vehicle_age", _VEHICLE_AGE_KEYS) \
    + _prefixed("units", _UNIT_KEYS) \
    + ("time_unit", "note")


def iso_utc(value: Any, *, unit: str = UNIT_S) -> str:
    """One stored epoch value -> ``2026-10-05T12:34:56Z``.

    ``unit`` is the unit ``value`` is *currently* expressed in, and the default
    is a hazard rather than a convenience:

    ================================  ==========================
    Column                             Unit
    ================================  ==========================
    ``*_ts_ms``, ``*_server_ms``       milliseconds (``UNIT_MS``)
    ``observed_at``, ``started_at``,
    ``ended_at``, ``first_seen_at``,
    ``last_seen_at``, ``updated_at``  seconds (``UNIT_S``)
    ================================  ==========================

    Nothing in SQLite records which is which, and the two are not
    distinguishable from the stored number — a millisecond value passed here as
    ``UNIT_S`` yields a date around the year 55000 with no error raised. Every
    caller inside this module passes the unit explicitly; the default exists so
    an interactive caller reading a collector-clock column need not spell it
    out.

    Returns ``""`` for a missing value (``None`` or empty string), so an absent
    timestamp stays distinguishable from an epoch-zero one in the output.
    """
    if value is None or value == "":
        return ""
    # An unrecognised unit must not fall through to "treat it as seconds", or
    # `unit='bogus'` would silently produce a confident 1970 date. A typo in the
    # unit is a caller bug and must not render as data.
    if unit not in (UNIT_S, UNIT_MS):
        return "%s:invalid-unit:%s" % (UNREPRESENTABLE, unit)
    try:
        seconds = float(value) / 1000.0 if unit == UNIT_MS else float(value)
    except (TypeError, ValueError):
        return "%s:non-numeric:%r" % (UNREPRESENTABLE, value)
    try:
        moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        # Almost always a seconds/milliseconds mixup upstream. Name that,
        # because "unrepresentable" alone is indistinguishable from genuinely
        # corrupt data in a spreadsheet full of cells.
        return "%s:out-of-range:%.0f%s" % (UNREPRESENTABLE, float(value), unit)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")



def export_trips(db: Database, vin: str, *,
                 start: Optional[int] = None,
                 end: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every stored trip for ``vin``, newest first.

    ``start``/``end`` are inclusive epoch **milliseconds** and filter on
    ``trips.start_ts_ms``, matching
    :func:`xpengmate.stats.consumption_per_km` so the same window means the
    same thing everywhere. A trip with no ``start_ts_ms`` falls inside no window
    and is skipped when a window is given; with no window it is exported
    blank-timestamped, because dropping it would understate coverage without
    saying why.

    ``start_ts_unit`` and ``end_ts_unit`` are how ``start_time`` and
    ``end_time`` were read: ``'ms'`` for a millisecond epoch the server sent,
    ``'s'`` for one :func:`models._ms` scaled from seconds, and
    ``"unconfirmed"`` for a row whose unit was never recorded. The two date
    columns render identically in all three cases — that is the point of the
    companion columns rather than blanking the dates: the number is what was
    stored, and this is what says whether it was also what the server meant.

    Rows come straight from :meth:`Database.trips` rather than through
    :func:`xpengmate.stats.trip_summary`: that function is deliberately
    capped, and on a SQLite build without the JSON1 extension it parses
    ``raw_json`` in Python, which is only affordable because of the cap. An
    export has no cap, so it takes the plain columns and keeps the track-point
    payload at arm's length. The two derived fields it does compute —
    ``assisted_share`` and ``distance_basis`` — follow the same rules and reuse
    the same constants as ``trip_summary``.

    Returns ``[]`` for an unknown vehicle or a window no trip falls in.

    Raises :class:`ValueError` when ``start > end``. An inverted window is not
    an empty window — it is a caller that computed its range backwards, and
    answering ``[]`` would be indistinguishable from "the car drove nowhere
    then", which is precisely the reading nobody should draw from a wrong
    subtraction. :mod:`xpengmate.stats` already draws this line for an
    invalid ``bucket`` ("a caller bug rather than missing data"), and an export
    that quietly disagreed with it would be the same bug in two places.
    """
    if start is not None and end is not None and start > end:
        raise ValueError(
            f"export_trips({vin!r}): start={start} is after end={end}; that "
            f"is an inverted window, not an empty one")

    windowed = start is not None or end is not None
    rows = db.trips(vin, limit=EXPORT_ROW_LIMIT)

    out: List[Dict[str, Any]] = []
    for row in rows:
        start_ms = row["start_ts_ms"]
        if start_ms is None:
            if windowed:
                continue
        else:
            if start is not None and start_ms < start:
                continue
            if end is not None and start_ms > end:
                continue

        distance = row["distance"]
        out.append({
            "vin": vin,
            "trip_id": row["trip_id"],
            "start_time": iso_utc(start_ms, unit=UNIT_MS),
            "end_time": iso_utc(row["end_ts_ms"], unit=UNIT_MS),
            # Stored verbatim: tripDuration is unconfirmed between seconds and
            # milliseconds, so it is never rescaled here — only labelled.
            "duration_ms": row["duration_ms"],
            "duration_unit": UNKNOWN_UNIT,
            "distance": distance,
            "distance_unit": UNKNOWN_UNIT,
            "distance_basis": (CONFIDENCE_REPORTED
                               if distance is not None and distance > 0
                               else CONFIDENCE_NONE),
            "assisted_distance": row["assisted_distance"],
            "assisted_share": _share(row["assisted_distance"], distance),
            "avg_speed": row["avg_speed"],
            "max_speed": row["max_speed"],
            "speed_unit": UNKNOWN_UNIT,
            "energy_per_distance": row["energy_per_distance"],
            "energy_unit": UNKNOWN_UNIT,
            "start_location": row["start_location"],
            "end_location": row["end_location"],
            "detail_fetched": bool(row["detail_fetched"]),
            "first_seen_at": iso_utc(row["first_seen_at"], unit=UNIT_S),
            "last_seen_at": iso_utc(row["last_seen_at"], unit=UNIT_S),
            "time_unit": UNIT_ISO_UTC,
            # How each rendered timestamp above was read, from the column the
            # write path stored beside the number. ``'s'`` means the date is
            # right only if :func:`models._ms`'s magnitude heuristic was right;
            # ``"unconfirmed"`` means nobody ever recorded which it was.
            "start_ts_unit": unit_label(row["start_ts_unit"]),
            "end_ts_unit": unit_label(row["end_ts_unit"]),
        })
    return out


def export_charging_sessions(db: Database, vin: str) -> List[Dict[str, Any]]:
    """Every stored charging session for ``vin``, newest first.

    Sourced from :func:`xpengmate.stats.charging_summary`, which already
    decides — and explains — whether a row's energy figure was reported, could
    be derived, or is unavailable, and carries that reasoning in ``note``.

    No battery capacity is supplied, because no recovered endpoint exposes one
    and the model name does not determine it. That leaves ``energy_added_kwh``
    ``None`` on every row here, with ``energy_basis`` saying so. A capacity
    guessed from the model name would produce a precise-looking kWh figure that
    is simply wrong, which is the specific failure this package refuses
    everywhere else.

    ``started_at``/``ended_at`` are collector wall-clock **seconds** — the
    charging endpoint exposes no server-side start/end pair — so they can sit
    minutes away from the vehicle's own idea of when the session began.

    Returns ``[]`` for a vehicle with no sessions.
    """
    sessions = charging_summary(db, vin, limit=EXPORT_ROW_LIMIT)
    return [_charging_row(vin, s) for s in sessions]


def _charging_row(vin: str, s) -> Dict[str, Any]:
    """One charging session, keyed by :data:`CHARGING_COLUMNS`.

    The published column set and the values are built together so they cannot
    drift: consumers take their CSV header from ``list(rows[0])``, and a column
    added to one and not the other would silently reshape the file.
    """
    values = (
        vin, s.session_id, iso_utc(s.started_at, unit=UNIT_S),
        iso_utc(s.ended_at, unit=UNIT_S), s.duration_seconds, not s.closed,
        s.start_soc, s.end_soc, s.soc_delta, UNKNOWN_UNIT, s.soc_scale,
        s.peak_power, s.power_unit, s.energy_added_reported,
        s.energy_added_kwh, s.energy_unit, s.energy_basis,
        s.minutes_to_complete, s.note, UNIT_ISO_UTC,
    )
    if len(values) != len(CHARGING_COLUMNS):
        raise AssertionError(
            "CHARGING_COLUMNS has %d names but the charging row supplies %d "
            "values; zip would drop the difference silently"
            % (len(CHARGING_COLUMNS), len(values)))
    return dict(zip(CHARGING_COLUMNS, values))


def export_vehicle_summary(db: Database, vin: str) -> Dict[str, Any]:
    """Everything this module knows about ``vin``, as one flat row.

    A single object rather than a row set, so it lands in JSON unchanged and in
    CSV with nothing dropped; wrap it in a list before handing it to
    :func:`write_csv`. The row's keys are :data:`SUMMARY_COLUMNS`, in that
    order.

    The nested blocks exist only while the row is being assembled: they are
    flattened into ``<block>_<field>`` columns by :func:`_flatten`, so a block
    cannot be present in the JSON and absent from the CSV. A block that is ``None``
    (no snapshot, no open session, no trips, no ownership record) still
    contributes its whole column set as empty cells, so the header does not
    depend on which vehicle was exported first.
    ``latest_state_observed_at`` is the column that still separates "no
    snapshot has ever been stored" from "a snapshot with nothing in it":
    ``vehicle_states.observed_at`` is ``NOT NULL``, so an empty cell there can
    only mean the former.

    ``row_counts_vehicles`` counts the whole ``vehicles`` table rather than this
    one vehicle. That is what :meth:`~xpengmate.storage.Database.stats`
    returns; it is quoted here rather than quietly corrected, because a number
    this module does not compute is not one it may adjust.

    ``battery_state_of_health`` is ``None`` and
    ``battery_state_of_health_available`` is ``False``. That is not an oversight
    awaiting a fix: :func:`xpengmate.stats.battery_health` refuses because
    neither client binary carries an SOH, cycle-count or capacity-fade field.
    The reason is quoted from
    :data:`xpengmate.stats.BATTERY_HEALTH_UNAVAILABLE` rather than
    paraphrased here, so the export states the reason the package gives instead
    of an export-local copy free to drift away from it — and
    ``battery_state_of_health_note`` is a column of its own, not a nested key
    that a column list could leave out.
    """
    vehicle = db.vin(vin)

    return {
        "vin": vin,
        "vehicle_type_name": vehicle["vehicle_type_name"] if vehicle else None,
        "vehicle_type_code": vehicle["vehicle_type_code"] if vehicle else None,
        "plate_no": vehicle["plate_no"] if vehicle else None,
        "is_owner": bool(vehicle["is_owner"]) if vehicle else None,
        "total_mileage": vehicle["total_mileage"] if vehicle else None,
        "distance_unit": UNKNOWN_UNIT,
        "first_seen_at": (iso_utc(vehicle["first_seen_at"], unit=UNIT_S)
                          if vehicle else ""),
        "last_seen_at": (iso_utc(vehicle["last_seen_at"], unit=UNIT_S)
                         if vehicle else ""),
        "trips_cursor_ms": db.get_cursor(CURSOR_SCOPE_TRIPS, vin),
        **_battery_health_block(),
        **_flatten("row_counts", _ROW_COUNT_KEYS, db.stats(vin)),
        **_flatten("latest_state", _LATEST_STATE_KEYS,
                   _latest_state_block(db.latest_state(vin))),
        **_flatten("open_charging_session", _OPEN_SESSION_KEYS,
                   _open_session_block(db.open_session(vin))),
        **_flatten("consumption", _CONSUMPTION_KEYS,
                   _consumption_block(consumption_per_km(db, vin))),
        **_flatten("vehicle_age", _VEHICLE_AGE_KEYS,
                   _vehicle_age_block(vehicle_age(db, vin))),
        **_flatten("units", _UNIT_KEYS, _units_block()),
        "time_unit": UNIT_ISO_UTC,
        "note": "units are unconfirmed against a real vehicle; compare this "
                "vehicle against itself over time, not against a specification",
    }


def _flatten(prefix: str, keys: Sequence[str],
             block: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """One nested block -> ``{f"{prefix}_{key}": value}``; ``None`` included.

    An absent block yields empty cells for all of its keys rather than no keys:
    a flat file can only say "absent" by leaving every column empty, and the
    next vehicle's header must not depend on whether this one had a snapshot.

    A key the schema does not declare raises :class:`ValueError` instead of
    being dropped. Dropping is the failure this function exists to prevent, and
    the one place it could still happen is a block edited without its key tuple
    — so it fails at export time, where the fix is one line, instead of at the
    point of use, where the cost is a column nobody notices is gone.
    """
    extra = set(block or ()) - set(keys)
    if extra:
        raise ValueError(f"{prefix} block carries undeclared keys "
                         f"{sorted(extra)}: declare them or drop them")
    return {f"{prefix}_{key}": (block or {}).get(key) for key in keys}


def _open_session_block(row: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The still-open charging session, or ``None`` when nothing is charging."""
    if row is None:
        return None
    return {
        "session_id": row["id"],
        "started_at": iso_utc(row["started_at"], unit=UNIT_S),
        "start_soc": row["start_soc"],
    }


def _units_block() -> Dict[str, Any]:
    """The unit of every quantity this export can print, stated in one place.

    Quoting the constants rather than repeating their literals is what keeps a
    column from saying ``km`` while the module's policy says ``unconfirmed``.
    """
    return {
        "time": UNIT_ISO_UTC,
        "distance": UNKNOWN_UNIT,
        "energy": UNKNOWN_UNIT,
        "speed": UNKNOWN_UNIT,
        "soc": UNKNOWN_UNIT,
        "power": UNKNOWN_UNIT,
        "trip_duration": UNKNOWN_UNIT,
    }


def _battery_health_block() -> Dict[str, Any]:
    """SOH availability, quoting the reason from the module that owns it.

    The reason is a plain constant rather than a call to
    ``battery_health(None, "")`` with its exception caught. That call would
    report "unavailable" only because the function raises before touching
    anything: an undocumented cross-module contract that breaks silently the
    day the capability is implemented, leaving this block at
    ``available=False`` while real data goes unread. The flag follows from the
    constant's presence, not from a side effect.
    """
    return {
        "battery_state_of_health": None,
        "battery_state_of_health_available": False,
        "battery_state_of_health_note": BATTERY_HEALTH_UNAVAILABLE,
    }


def _latest_state_block(row: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Flatten one ``vehicle_states`` row, keeping both clocks separate.

    ``observed_at`` is when *this collector* saw the snapshot (seconds) and
    ``server_time`` is the vehicle's own clock for it (milliseconds, and often
    absent entirely). They diverge on every delayed poll, and that divergence is
    exactly what makes coverage across several vehicles comparable — so both are
    exported rather than one standing in for the other.

    ``server_ts_unit`` says whether that clock is one this package may call
    milliseconds: ``'ms'`` when the vehicle sent a millisecond epoch,
    ``'s'`` when :func:`models._ms` read a value below the floor as seconds and
    multiplied by 1000, and ``"unconfirmed"`` when no unit was ever recorded.
    The rendered date above is the honest reading of the stored number either
    way — what changes is whether it is also a fact.
    """
    if row is None:
        return None
    return {
        "observed_at": iso_utc(row["observed_at"], unit=UNIT_S),
        "server_time": iso_utc(row["server_ts_ms"], unit=UNIT_MS),
        "total_mileage": row["total_mileage"],
        "available_distance": row["available_distance"],
        "range_type": row["range_type"],
        "battery_soc": row["battery_soc"],
        "charging": bool(row["charging"]),
        "driver_door_locked": bool(row["driver_door_lock_st"]),
        "hvac_on": bool(row["hvac_on"]),
        "distance_unit": UNKNOWN_UNIT,
        "soc_unit": UNKNOWN_UNIT,
        "time_unit": UNIT_ISO_UTC,
        "server_ts_unit": unit_label(row["server_ts_unit"]),
    }


def _consumption_block(consumption: Any) -> Optional[Dict[str, Any]]:
    """Lifetime consumption rollup, or ``None`` for a vehicle with no trips."""
    if consumption is None:
        return None
    return {
        "start_time": iso_utc(consumption.start_ms, unit=UNIT_MS),
        "end_time": iso_utc(consumption.end_ms, unit=UNIT_MS),
        "energy_per_distance": consumption.energy_per_km,
        "energy_per_distance_unweighted": consumption.energy_per_km_unweighted,
        "distance": consumption.distance,
        "reported_distance": consumption.reported_distance,
        "derived_distance": consumption.derived_distance,
        "trip_count": consumption.trip_count,
        "unmeasured_trips": consumption.unmeasured_trips,
        "energy_trips": consumption.energy_trips,
        "confidence": consumption.confidence,
        "distance_unit": consumption.distance_unit,
        "energy_unit": consumption.energy_unit,
        "note": consumption.note,
        "time_unit": UNIT_ISO_UTC,
    }


def _vehicle_age_block(age: Any) -> Optional[Dict[str, Any]]:
    """How long the account has had the car, with the provenance of the answer.

    ``ownership_source`` and ``ownership_confidence`` say how far the anchor can
    be trusted as an *instant*; ``ownership_start_unit`` says whether the number
    behind it is known to be in the unit the column name claims. Both are needed:
    the earliest stored trip and this collector's ``first_seen_at`` are equally
    lower bounds, and only one of them was ever read through the heuristic.
    """
    if age is None:
        return None
    return {
        "ownership_start_time": iso_utc(age.ownership_start_ms, unit=UNIT_MS),
        "ownership_source": age.ownership_source,
        "ownership_confidence": age.ownership_confidence,
        "age_days": age.age_days,
        "age_years": age.age_years,
        "lifetime_mileage": age.lifetime_mileage,
        "odometer_delta": age.odometer_delta,
        "trip_mileage": age.trip_mileage,
        "annualised_distance": age.annualised_km,
        "annualised_basis": age.annualised_basis,
        "annualised_confidence": age.annualised_confidence,
        "distance_unit": age.distance_unit,
        "note": age.note,
        "time_unit": UNIT_ISO_UTC,
        "ownership_start_unit": age.ownership_start_unit,
    }


def _check_flat(row: Mapping[str, Any]) -> None:
    """Refuse a row whose values a CSV cell cannot hold honestly.

    ``csv`` renders ``{'a': 1}`` as ``"{'a': 1}"``: a cell that *looks* like
    data and is read as data by whatever opens the file next. A summary block
    that reaches this point unflattened has to fail here, at the export, not
    become a column nobody can query.
    """
    nested = sorted(key for key, value in row.items()
                    if isinstance(value, (Mapping, list, tuple)))
    if nested:
        raise ValueError(f"non-flat CSV values for {nested}; flatten them into "
                         f"columns of their own before writing")


def _carry_mode(target: Path, replacement: str) -> None:
    """Give the replacement file the mode the target already had, if any.

    ``mkstemp`` creates 0600 files, so without this an export an operator had
    deliberately made group-readable would quietly become private again on the
    next run — a behaviour change nothing in this function asks for.
    """
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except OSError:
        return                       # first write; the temp file's own mode stands
    os.chmod(replacement, mode)


def write_csv(rows: Iterable[Mapping[str, Any]],
              columns: Sequence[str],
              path: Union[str, Path]) -> Path:
    """Write ``rows`` to ``path`` as UTF-8 CSV. Returns the path.

    ``columns`` is the header, in order, and is authoritative: a key present in
    a row but absent from ``columns`` is dropped (``extrasaction="ignore"``),
    which is what lets a row carry internal fields without leaking them into a
    published file. That drop is silent, so the column lists here are generated
    from the same key tuples the row builders emit rather than written out by
    hand, and :func:`export_vehicle_summary` produces exactly
    :data:`SUMMARY_COLUMNS`. A row carrying a nested value raises
    :class:`ValueError` instead of being stringified into the cell — see
    :func:`_check_flat`.

    A ``None`` value is written as an empty cell and never as ``0`` — see the
    module docstring for why that distinction is the whole point of these files.

    **The write is atomic.** Rows go to a temporary file beside the target,
    which is renamed over it only once every row has been written. ``rows`` is
    an ``Iterable``, so a generator is a legal argument and it may raise part
    way through; truncating the target first would leave the caller with a
    short export *replacing* the good one, and the exception as the only
    evidence that data was lost. On failure the temporary file is removed and
    the target is left exactly as it was.

    An empty ``rows`` still writes the header, so the result is a valid empty
    table rather than a zero-byte file whose schema has to be guessed.
    """
    target = Path(path)
    if str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    # In the target's own directory, because os.replace() is only atomic within
    # one filesystem — a temp file in /tmp could not be renamed across devices.
    handle_fd, temp_name = tempfile.mkstemp(dir=str(target.parent),
                                             prefix=target.name + ".",
                                             suffix=".tmp")
    try:
        # newline="" is what the csv module documents: without it, a platform
        # that translates "\n" on write puts a blank line between every record.
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(columns),
                                    extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                _check_flat(row)
                writer.writerow(row)
        _carry_mode(target, temp_name)
        os.replace(temp_name, target)
    except BaseException:
        # Anything that stopped the write, including KeyboardInterrupt: the
        # point is that the previous export survives all of them.
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return target


def write_json(rows: Any, path: Union[str, Path]) -> Path:
    """Write ``rows`` (a list, or one summary object) to ``path`` as UTF-8 JSON.

    ``ensure_ascii=False`` keeps Chinese characters readable instead of turning
    a plate number into escapes; ``default=str`` keeps one unexpected type from
    aborting an export halfway through — the cost being that a stray object is
    written as its ``repr``, which is visible and therefore noticeable.

    An empty ``rows`` writes ``[]``. That is a valid answer, not an error: "no
    trips in this window" is a result the caller asked for.
    """
    target = Path(path)
    if str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(rows, ensure_ascii=False, indent=2, default=str)
    target.write_text(text + "\n", encoding="utf-8")
    return target