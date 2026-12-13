"""Derived statistics and efficiency metrics.

Everything in this module is arithmetic over fields whose **unit has never
been confirmed against a live response**. The server's own JSON schema pins
the *types* — integers, floats, numeric strings — but nothing in the
Android/iOS binaries, the recovered endpoint registry or the captured
traffic says whether ``total_mileage`` is kilometres or metres, whether
``tripDuration`` is seconds or milliseconds, or whether ``peak_power`` is
watts. Until a real capture pins those down, treat every number produced
here as a **trend, not an absolute**: ratios (consumption per km, assisted
share, per-mode share) survive a unit error that a total does not, because
one wrong unit mostly cancels inside a ratio but compounds across a sum.

Accordingly, no result here is a bare float. Each one carries the
provenance of its denominator:

* ``unit`` — :data:`UNKNOWN_UNIT` until a capture confirms otherwise.
* ``confidence`` — where the denominator came from: straight off the
  server's own field (:data:`CONFIDENCE_REPORTED`), reconstructed from
  odometer snapshots bracketing the trip (:data:`CONFIDENCE_DERIVED`), a mix
  of both (:data:`CONFIDENCE_MIXED`), only part of the set
  (:data:`CONFIDENCE_PARTIAL`), or absent (:data:`CONFIDENCE_NONE`, which
  means "unavailable" and must never be rendered as zero).
* ``*_basis`` — a human-readable spelling of the same fact, for logs and UIs.

A metric that cannot be computed honestly is returned as ``None`` with a
confidence that says so. One the server does not expose at all — battery
health — is raised as
:class:`~xpengmate.errors.NotSupportedYetError` rather than answered
with a synthetic zero.

Implementation notes
--------------------
Standard library only: no pandas, no numpy. All cross-table arithmetic is
pushed down into SQLite, and the module issues it through
:meth:`xpengmate.storage.Database.aggregate` — the declared read-only
escape hatch — because :mod:`xpengmate.storage` is deliberately a thin
per-row API with no aggregate queries, and adding a second family of aggregate
helpers there would duplicate SQL whose only caller is this module.

Every function tolerates an empty database and returns ``None`` or ``[]``
instead of raising, with one deliberate exception: an invalid ``bucket``
argument raises :class:`ValueError`, because that is a caller bug rather than
missing data.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, NoReturn, Optional, Tuple

from .errors import NotSupportedYetError
from .models import TimestampUnit, _ms
from .storage import Database, unit_label

#: Mirrors ``models.UNKNOWN_UNIT``. Restated rather than imported so a
#: divergence here is a visible duplication rather than a shared constant
#: that quietly changes meaning in both modules at once.
UNKNOWN_UNIT = "unconfirmed"

#: Denominator read directly from the server's own per-trip field.
CONFIDENCE_REPORTED = "reported"
#: Denominator reconstructed from the odometer before and after the trip.
CONFIDENCE_DERIVED = "derived"
#: Both sources contributed; the figure is only as good as the weaker half.
CONFIDENCE_MIXED = "mixed"
#: Some rows of the set had no usable denominator and were dropped, so the
#: figure covers a subset — usually because of collector coverage.
CONFIDENCE_PARTIAL = "partial"
#: No usable denominator. The value is unavailable, which is not zero.
CONFIDENCE_NONE = "none"

#: Why :func:`battery_health` refuses, as data rather than as an exception
#: message. Exposed so consumers can quote the reason without provoking a
#: ``NoReturn`` — calling a function purely to catch its exception and depend on
#: it raising *before* validating anything is an undocumented contract that
#: silently breaks the day the capability is implemented.
BATTERY_HEALTH_UNAVAILABLE = (
    "battery health is unavailable: neither client binary contains an "
    "SOH, cycle-count or capacity-fade field, and no endpoint in the "
    "recovered registry returns one, so this capability cannot be "
    "implemented from the available evidence. Indirect substitutes: "
    "consumption_per_km()/efficiency_trend() for a consumption trend, "
    "charging_summary(battery_capacity_kwh=...) for kWh accepted per "
    "percent of SoC, and vehicle_age() for the mileage and months owned "
    "those trends need as a denominator. All three are unit-unconfirmed "
    "until a live capture calibrates them.")

#: Origin of ``vehicle_age``'s start-of-ownership timestamp. ``CURSOR`` is
#: named after where the value survives, not after what it means: a bootstrap
#: cursor may hold the ownership timestamp or a 30-day fallback, and nothing
#: left in the database distinguishes the two.
AGE_SOURCE_OWNERSHIP_TS = "ownership_start_ts"
AGE_SOURCE_CURSOR = "trips_cursor"
AGE_SOURCE_FIRST_SEEN = "collector_first_seen"
AGE_SOURCE_EARLIEST_TRIP = "earliest_trip"
AGE_SOURCE_EARLIEST_STATE = "earliest_state"
AGE_SOURCE_UNAVAILABLE = "unavailable"

#: The server's own value, in a unit the wire format confirms.
OWNERSHIP_CONFIDENCE_EXACT = "exact"
#: The server's own value, but read through ``models._ms``'s magnitude
#: heuristic because it arrived below the 10^11 millisecond floor. The number
#: is the server's; the *scale* is inferred, so this is not ``EXACT`` even
#: though it is not a lower bound either.
OWNERSHIP_CONFIDENCE_UNIT_INFERRED = "unit_inferred"
#: The collector started watching after the owner already had the car, so
#: every age derived from it is a lower bound.
OWNERSHIP_CONFIDENCE_LOWER_BOUND = "lower_bound"
OWNERSHIP_CONFIDENCE_UNAVAILABLE = "unavailable"

#: How ``ChargingSummary.energy_added_kwh`` was obtained.
ENERGY_REPORTED = "reported"
ENERGY_DERIVED_FROM_SOC = "derived_from_soc"
ENERGY_UNAVAILABLE = "unavailable"

#: Per-mode assisted-driving mileages, as ``(key, wire name, JSON path)``.
#: The ``trips`` table has no columns for these — they survive only inside
#: ``raw_json`` — so they are read out of the JSON by SQLite rather than by
#: shipping whole payloads to Python.
_MODE_PATHS: Tuple[Tuple[str, str, str], ...] = (
    ("lcc", "accLccMileage", "$.accLccMileage"),
    ("ad", "adMileage", "$.adMileage"),
    ("ngp", "ngpMileage", "$.ngpMileage"),
    ("hngp", "hngpMileage", "$.hngpMileage"),
    ("cngp", "cngpMileage", "$.cngpMileage"),
)

#: The ``vehicle_states`` clock a reading may be ordered against, as SQL.
#:
#: ``server_ts_ms`` is the vehicle's own millisecond epoch — but only when its
#: unit says so. A row whose unit records a *scaled* reading holds a number from
#: below 10^11 multiplied by 1000, which lands in 1973; ordering odometer
#: readings against one would make that snapshot the newest reading before every
#: trip ever taken, and the delta it produced would carry the car's entire
#: history as though it were one trip's distance. A guessed scale is therefore no
#: more usable as a clock than a missing one, so both take the same exit: this
#: collector's own ``observed_at``, which is seconds from ``time.time()`` and so
#: exact in milliseconds without needing a unit of its own. NULL is deliberately
#: kept rather than rejected — it is every row written before the column existed,
#: and dropping those would discard every legacy reading instead of admitting
#: that its unit is unknown.
_STATE_CLOCK_MS = (
    "COALESCE(CASE WHEN s.server_ts_ms IS NULL OR s.server_ts_unit = '{ms}'"
    " THEN s.server_ts_ms END, CAST(s.observed_at * 1000 AS INTEGER))"
).format(ms=TimestampUnit.MILLISECONDS.value)

# The odometer readings bracketing a trip. ``vehicle_states.server_ts_ms`` is
# the server's clock and can be absent, so it falls back to the moment the
# collector saw the sample; mixing the two is better than having no bracket,
# and both are expressed in epoch milliseconds, like the trip's own
# ``start_ts_ms``/``end_ts_ms``. Which of the two a row uses is decided by
# ``_STATE_CLOCK_MS`` above — in the ORDER BY as well as the WHERE, so the two
# cannot disagree about what "the reading before this trip" means.

_ODO_BEFORE = """(SELECT s.total_mileage FROM vehicle_states s
         WHERE s.vin = t.vin AND s.total_mileage IS NOT NULL
           AND {clock} <= COALESCE(t.start_ts_ms, t.end_ts_ms)
         ORDER BY {clock} DESC
         LIMIT 1) AS odo_before""".format(clock=_STATE_CLOCK_MS)

_ODO_AFTER = """(SELECT s.total_mileage FROM vehicle_states s
         WHERE s.vin = t.vin AND s.total_mileage IS NOT NULL
           AND {clock} >= COALESCE(t.end_ts_ms, t.start_ts_ms)
         ORDER BY {clock} ASC
         LIMIT 1) AS odo_after""".format(clock=_STATE_CLOCK_MS)

# UTC throughout: trips carry no timezone, and silently bucketing local time
# would shift a day's total by an hour or more. The 'weekday 1' modifier snaps
# forward to the next Monday, which is also the start of the ISO week the
# timestamp falls in.
_BUCKET_EXPR: Dict[str, str] = {
    "day": "date(t.start_ts_ms / 1000.0, 'unixepoch')",
    "week": "date(t.start_ts_ms / 1000.0, 'unixepoch', 'weekday 1')",
    "month": "date(t.start_ts_ms / 1000.0, 'unixepoch', 'start of month')",
}


def _num(value: Any) -> Optional[float]:
    """Lenient float coercion for values that may arrive as numeric strings.

    Restates ``models._f`` rather than importing it, for the same reason
    :data:`UNKNOWN_UNIT` is restated: the rules are four lines long, and a
    second definition drifting away from the first would be worse than the
    duplication. Booleans are rejected — ``True`` is not the number 1 here —
    and so are non-finite values, which :func:`models._f` refuses because they
    poison any average they enter. That refusal is load-bearing here rather
    than incidental: SQLite reads a stored ``Infinity`` back as a real ``inf``,
    so without it a single non-finite field would turn its mode's share into
    ``inf`` instead of reporting the field as missing.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            # A 400-digit integer is a number float64 cannot hold. The
            # json1-less fallback feeds Python-parsed ints straight here, and
            # models._f answers None rather than raising; restating it means
            # restating that too.
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _load_json(blob: Optional[str]) -> Dict[str, Any]:
    """Parse a ``raw_json`` blob, treating anything unreadable as empty.

    ``raw_json`` mirrors arbitrary server payloads, so it can be truncated or
    hold non-object JSON. A statistics call must not be the thing that breaks
    on one bad row.
    """
    if not blob:
        return {}
    try:
        value = json.loads(blob)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _share(part: Optional[float], whole: Optional[float]) -> Optional[float]:
    """``part / whole``, with every unusable case mapped to ``None``.

    A missing or zero denominator yields ``None`` rather than zero or an
    infinity, because "we cannot tell" and "none of it" are different facts.
    """
    if part is None or whole is None or whole <= 0:
        return None
    return part / whole


def _has_json1(db: Database) -> bool:
    """Whether this SQLite build has the JSON1 functions compiled in.

    They are on by default from SQLite 3.38 (2022); an older build raises
    ``OperationalError: no such function``. Probing keeps this module working
    on the Python 3.9 floor the package advertises, rather than silently
    dropping the per-mode breakdown where the extension is missing.
    """
    try:
        db.aggregate("SELECT json_extract('{}', '$.x')").fetchone()
    except sqlite3.Error:
        return False
    return True


#: Does SQLite's JSON parser accept this blob? ``json_error_position()``
#: reports 0 when the whole text parsed and the offset of the first error
#: otherwise, which is precisely the condition under which ``json_extract()``
#: raises rather than returning NULL.
_PARSEABLE = "COALESCE(json_error_position({col}), -1) = 0"

#: The pre-3.42 substitute. It agrees with :data:`_PARSEABLE` on every blob
#: that is genuinely truncated or corrupt — the case the guard exists for — and
#: differs only on blobs that are non-conformant JSON yet perfectly readable.
_JSON_VALID = "json_valid({col})"


def _parse_guard(db: Database) -> str:
    """The predicate that decides whether ``json_extract()`` may see the blob.

    ``json_valid()`` is the obvious choice and is wrong here: it answers "is
    this conformant RFC 8259 JSON?", while the guard exists to answer "will
    SQLite's parser choke on it?". The two disagree on exactly the blobs
    :func:`storage._dump` writes for a non-finite float — ``json.dumps()``
    emits the ``Infinity``/``NaN`` literals, which are not legal JSON but are
    read back without complaint by ``json_extract()``. Gating on
    ``json_valid()`` would blank *every* mode of a row whenever one unrelated
    field held a non-finite number, discarding siblings that are perfectly
    readable. Ask the parser's own question instead.

    ``json_error_position()`` arrived in SQLite 3.42; JSON1 itself is 3.38.
    On the builds in between there is no way to ask the parser directly, so
    fall back to the stricter test — which also drops the non-finite-number
    rows, but still keeps a truncated blob from taking the summary down.
    """
    try:
        db.aggregate("SELECT json_error_position('{}')").fetchone()
    except sqlite3.Error:
        return _JSON_VALID
    return _PARSEABLE


def _distance_confidence(reported: float, derived: float,
                         unmeasured: int) -> str:
    """Classify a distance total by where its parts came from."""
    if reported > 0 and derived > 0:
        return CONFIDENCE_MIXED
    if reported > 0:
        # Reported-only, but rows we could not measure at all still mean the
        # total undercounts; say so rather than implying full coverage.
        return CONFIDENCE_PARTIAL if unmeasured else CONFIDENCE_REPORTED
    if derived > 0:
        return CONFIDENCE_DERIVED
    return CONFIDENCE_NONE


@dataclass
class Consumption:
    """Energy per kilometre over a window of trips."""

    vin: str
    start_ms: Optional[int]
    end_ms: Optional[int]
    #: Distance-weighted mean of the per-trip ``avgEnergyPowerByDistance``.
    #: ``None`` when no trip in the window carried an energy value.
    energy_per_km: Optional[float]
    #: The same figure without distance weighting, as a spread check.
    energy_per_km_unweighted: Optional[float]
    distance: float
    reported_distance: float
    derived_distance: float
    trip_count: int
    #: Trips whose distance could be established from neither source.
    unmeasured_trips: int
    #: Trips that carried an energy value at all.
    energy_trips: int
    confidence: str
    distance_unit: str = UNKNOWN_UNIT
    energy_unit: str = UNKNOWN_UNIT
    note: str = ""


@dataclass
class TripSummary:
    """One row of :func:`trip_summary`."""

    trip_id: int
    start_ts_ms: Optional[int]
    #: Whether ``start_ts_ms`` was a millisecond epoch the server sent
    #: (``'ms'``), seconds that :func:`models._ms` scaled by 1000 (``'s'``), or
    #: :data:`UNKNOWN_UNIT` for a row whose payload carried no timestamp or
    #: whose unit predates the column. Read through
    #: :func:`storage.unit_label`.
    start_ts_unit: str
    end_ts_ms: Optional[int]
    end_ts_unit: str
    distance: Optional[float]
    #: :data:`CONFIDENCE_REPORTED` when the server's own distance field is
    #: present, :data:`CONFIDENCE_NONE` otherwise. Trip summaries
    #: deliberately do not spend two correlated subqueries per row
    #: reconstructing the odometer delta; use :func:`consumption_per_km`
    #: when that distinction matters.
    distance_basis: str
    #: Stored verbatim. ``tripDuration`` is unconfirmed between seconds and
    #: milliseconds, so this is never converted to seconds or hours.
    duration_ms: Optional[int]
    duration_unit: str
    avg_speed: Optional[float]
    max_speed: Optional[float]
    speed_unit: str
    assisted_distance: Optional[float]
    #: ``assisted_distance / distance``, or ``None`` when either is absent.
    assisted_share: Optional[float]
    #: Per-mode mileage, keyed ``lcc``/``ad``/``ngp``/``hngp``/``cngp``.
    mode_mileage: Dict[str, Optional[float]]
    #: The same values over ``distance``; ``None`` where uncomputable.
    mode_share: Dict[str, Optional[float]]
    energy_per_distance: Optional[float]


@dataclass
class ChargingSummary:
    """One row of :func:`charging_summary`."""

    session_id: int
    started_at: Optional[float]
    ended_at: Optional[float]
    #: Collector wall-clock seconds; the charging endpoint exposes no server
    #: start/end pair of its own.
    duration_seconds: Optional[float]
    closed: bool
    start_soc: Optional[float]
    end_soc: Optional[float]
    soc_delta: Optional[float]
    peak_power: Optional[float]
    minutes_to_complete: Optional[int]
    #: The ``energy_added`` column. Always ``None`` today: no collector path
    #: writes it, so the column exists for a future endpoint rather than for
    #: data already in hand.
    energy_added_reported: Optional[float]
    #: ``(end_soc - start_soc) / 100 * battery_capacity_kwh``. ``None`` unless
    #: the caller supplied a capacity — see :func:`charging_summary`.
    energy_added_kwh: Optional[float]
    #: One of :data:`ENERGY_REPORTED`, :data:`ENERGY_DERIVED_FROM_SOC`,
    #: :data:`ENERGY_UNAVAILABLE`.
    energy_basis: str
    #: Whether SoC is on a 0–100 or a 0–1 scale is unconfirmed, which makes
    #: ``soc_delta`` provisional even though its ratio form is safe.
    soc_scale: str = UNKNOWN_UNIT
    power_unit: str = UNKNOWN_UNIT
    energy_unit: str = "kwh_if_capacity_supplied"
    note: str = ""


@dataclass
class EfficiencyPoint:
    """One bucket of :func:`efficiency_trend`."""

    #: Bucket label — a UTC date, ``YYYY-MM-DD`` for day and month buckets.
    bucket: str
    #: The bucket boundary, not the first trip inside it.
    bucket_start_ms: int
    #: The weakest unit among the trips placed in this bucket. A bucket label
    #: *is* ``start_ts_ms`` rendered as a date, so it inherits every caveat its
    #: trips carry: ``'ms'`` when all of them were millisecond epochs,
    #: ``'s'`` as soon as one was scaled from seconds (one guess puts the
    #: whole bucket's position on the axis in doubt), and
    #: :data:`UNKNOWN_UNIT` when any trip's unit is unrecorded.
    start_unit: str
    trip_count: int
    distance: float
    #: Trips in this bucket whose distance the server never reported.
    trips_missing_distance: int
    max_speed: Optional[float]
    #: Distance-weighted mean of ``avgEnergyPowerByDistance``.
    consumption_per_km: Optional[float]
    consumption_per_km_unweighted: Optional[float]
    confidence: str
    distance_unit: str = UNKNOWN_UNIT
    energy_unit: str = UNKNOWN_UNIT


@dataclass
class VehicleAge:
    """How long this account has had the car, and how much it uses it."""

    vin: str
    ownership_start_ms: Optional[int]
    #: Which of the ``AGE_SOURCE_*`` values this came from.
    ownership_source: str
    #: ``"exact"`` only for the server's ``ownershipStartTs`` *and* only when
    #: its scale was confirmed rather than inferred from its magnitude
    #: (``"unit_inferred"``). Every other source is a lower bound, because the
    #: collector started later than the owner did.
    ownership_confidence: str
    #: The scale ``ownership_start_ms`` was read at — ``'ms'``, ``'s'``, or
    #: :data:`UNKNOWN_UNIT`. It answers a question
    #: ``ownership_confidence`` cannot: a collector clock and an earliest-trip
    #: fallback are both ``lower_bound`` about *when*, while one of them may
    #: additionally have been scaled from seconds and the other may not have
    #: recorded a unit at all.
    ownership_start_unit: str
    age_days: Optional[float]
    age_years: Optional[float]
    #: Lifetime odometer. It predates this owner if the car was bought used,
    #: which is why it is never divided by the holding period here.
    lifetime_mileage: Optional[float]
    #: Odometer span observed since ``ownership_start_ms``.
    odometer_delta: Optional[float]
    #: Distance this collector recorded from trips since the same point.
    trip_mileage: Optional[float]
    annualised_km: Optional[float]
    #: Which mileage figure ``annualised_km`` divided the age by.
    annualised_basis: str
    #: One of the ``CONFIDENCE_*`` values.
    annualised_confidence: str
    distance_unit: str = UNKNOWN_UNIT
    note: str = ""


def _consumption_sql(start: Optional[int], end: Optional[int]) -> str:
    """Build the three-stage consumption aggregate.

    Stage 1 attaches the odometer readings bracketing each trip; stage 2
    resolves one denominator and one source flag per trip; stage 3 aggregates.
    Splitting it that way keeps the denominator CASE from being repeated four
    times in the final SELECT.
    """
    clause = ""
    if start is not None:
        clause += " AND t.start_ts_ms >= ?"
    if end is not None:
        clause += " AND t.start_ts_ms <= ?"
    return f"""
WITH bracketed AS (
  SELECT t.distance AS reported_km,
         t.energy_per_distance AS energy,
         {_ODO_BEFORE},
         {_ODO_AFTER}
    FROM trips t
   WHERE t.vin = ? AND t.start_ts_ms IS NOT NULL{clause}
),
resolved AS (
  SELECT energy,
         CASE WHEN reported_km > 0 THEN 1 ELSE 0 END AS reported_flag,
         CASE WHEN reported_km > 0 THEN 0
              WHEN odo_before IS NOT NULL AND odo_after IS NOT NULL
                   AND odo_after > odo_before THEN 1
              ELSE 0 END AS derived_flag,
         CASE WHEN reported_km > 0 THEN reported_km
              WHEN odo_before IS NOT NULL AND odo_after IS NOT NULL
                   AND odo_after > odo_before THEN odo_after - odo_before
              ELSE 0 END AS km
    FROM bracketed
)
SELECT COUNT(*) AS trip_count,
       COALESCE(SUM(CASE WHEN reported_flag = 1 THEN km END), 0)
           AS reported_distance,
       COALESCE(SUM(CASE WHEN derived_flag = 1 THEN km END), 0)
           AS derived_distance,
       COALESCE(SUM(km), 0) AS distance,
       COALESCE(SUM(CASE WHEN reported_flag = 0 AND derived_flag = 0
                        THEN 1 ELSE 0 END), 0) AS unmeasured_trips,
       COUNT(energy) AS energy_trips,
       SUM(CASE WHEN energy IS NOT NULL THEN energy END) AS energy_sum,
       SUM(CASE WHEN energy IS NOT NULL AND km > 0
                THEN energy * km END) AS energy_weighted,
       SUM(CASE WHEN energy IS NOT NULL AND km > 0 THEN km END)
           AS energy_distance
  FROM resolved
"""


def consumption_per_km(db: Database, vin: str,
                       start: Optional[int] = None,
                       end: Optional[int] = None) -> Optional[Consumption]:
    """Energy per kilometre over ``[start, end]`` (inclusive epoch ms).

    The denominator is each trip's own ``distance`` where the server reported
    one. Where it did not, the denominator is reconstructed from the
    ``total_mileage`` readings in ``vehicle_states`` that bracket the trip's
    ``start_ts_ms`` and ``end_ts_ms`` — which is how a poller that ran only
    occasionally can still say something about a trip it slept through. The
    two halves are reported separately so the caller can see which one
    actually carried the result, and ``confidence`` names the mix.

    The numerator is ``avgEnergyPowerByDistance``. Despite landing in a
    column called ``trips.energy_per_distance``, that is already a
    per-distance figure, so the aggregate is a **distance-weighted mean** of
    the per-trip values and is deliberately *not* divided by distance a second
    time. Whether the quantity is kWh/km, km/kWh or something else is
    unconfirmed; the unweighted mean is exposed beside it so a strong bias
    between long and short trips is visible rather than buried.

    ``start``/``end`` are epoch milliseconds, matching ``trips.start_ts_ms``.
    A trip without a ``start_ts_ms`` falls in no window and is skipped.

    Returns ``None`` only when the vehicle has no trips at all.
    """
    args: List[Any] = [vin]
    # The window predicates are built by _consumption_sql; only the bound
    # values belong here, appended in the same start-then-end order the SQL
    # emits its placeholders in.
    if start is not None:
        args.append(start)
    if end is not None:
        args.append(end)
    row = db.aggregate(_consumption_sql(start, end), args).fetchone()

    trip_count = int(row["trip_count"] or 0)
    if not trip_count:
        return None

    reported = float(row["reported_distance"] or 0.0)
    derived = float(row["derived_distance"] or 0.0)
    unmeasured = int(row["unmeasured_trips"] or 0)
    energy_trips = int(row["energy_trips"] or 0)
    energy_distance = float(row["energy_distance"] or 0.0)
    weighted = row["energy_weighted"]
    energy_sum = row["energy_sum"]

    per_km = (float(weighted) / energy_distance
              if energy_distance > 0 and weighted is not None else None)
    unweighted = (float(energy_sum) / energy_trips
                  if energy_trips and energy_sum is not None else None)

    notes: List[str] = []
    if reported > 0 and derived > 0:
        notes.append("denominator mixes reported and odometer-derived "
                     "distances")
    if unmeasured:
        notes.append(f"{unmeasured} trip(s) had no distance from either "
                     "source and were excluded from the mean")
    if per_km is not None and unweighted is not None:
        spread = abs(per_km - unweighted)
        tolerance = 0.05 * abs(unweighted) if unweighted else spread
        if spread > tolerance:
            notes.append("weighted and unweighted means differ by "
                         f"{spread:.4g} — long and short trips disagree")
    notes.append("unit unconfirmed: compare across time, not against a "
                 "known vehicle")

    return Consumption(
        vin=vin,
        start_ms=start,
        end_ms=end,
        energy_per_km=per_km,
        energy_per_km_unweighted=unweighted,
        distance=reported + derived,
        reported_distance=reported,
        derived_distance=derived,
        trip_count=trip_count,
        unmeasured_trips=unmeasured,
        energy_trips=energy_trips,
        confidence=_distance_confidence(reported, derived, unmeasured),
        note="; ".join(notes),
    )


def _trip_summary_sql(json1: bool, guard: str) -> str:
    """SELECT for :func:`trip_summary`, with or without the JSON1 extension.

    ``guard`` is a ``{col}``-templated predicate saying whether the blob is
    safe to hand to ``json_extract()``; see :func:`_parse_guard`.
    """
    if json1:
        # json_extract() raises "malformed JSON" on a blob it cannot parse
        # rather than returning NULL, and a single truncated raw_json must not
        # take down the whole summary. Substituting '{}' guarantees the
        # argument parses; that row then reports None for every mode.
        #
        # The guard is necessarily whole-row: the parser must read the entire
        # document before it can answer any single path, so there is no
        # narrower granularity at which a malformed blob could be recovered.
        safe = ("CASE WHEN " + guard.format(col="t.raw_json")
                + " THEN t.raw_json ELSE '{}' END")
        modes = ",\n       ".join(
            f"json_extract({safe}, '{path}') AS mode_{key}"
            for key, _name, path in _MODE_PATHS)
    else:
        # No JSON1: fetch the raw payload for this bounded result set and
        # parse it here. Only safe to do because ``limit`` caps the rows.
        modes = "t.raw_json AS raw_json"
    return f"""
SELECT t.trip_id, t.start_ts_ms, t.start_ts_unit, t.end_ts_ms, t.end_ts_unit,
       t.duration_ms, t.distance,
       t.assisted_distance, t.avg_speed, t.max_speed, t.energy_per_distance,
       {modes}
  FROM trips t
 WHERE t.vin = ?
 ORDER BY t.start_ts_ms DESC
 LIMIT ?
"""


def trip_summary(db: Database, vin: str,
                 limit: int = 50) -> List[TripSummary]:
    """Per-trip distance, duration, speed, assisted share and mode shares.

    ``start_ts_unit`` and ``end_ts_unit`` come straight from the columns
    ``storage`` writes beside each timestamp, so a caller that renders
    ``start_ts_ms`` as a date can say whether the number behind it was sent as
    milliseconds (``'ms'``), scaled from seconds by :func:`models._ms`
    (``'s'``), or never labelled at all (:data:`UNKNOWN_UNIT` — every row that
    predates those columns).

    The per-mode mileages have no columns in ``trips`` — they survive only in
    ``raw_json`` — so they are read out of the JSON in SQL rather than by
    shipping whole payloads to Python. The six scalars are coerced leniently
    afterwards because the server mixes numbers with numeric strings, and a
    garbage value must become ``None`` rather than a phantom ``0``.

    Caveat on the mode shares: the vendor's taxonomy is undocumented, so
    ``lcc``/``ad``/``ngp`` may overlap rather than partition the trip, and
    whether ``adMileage`` shares a unit with ``driveMileage`` is unconfirmed.
    The shares need not sum to 1, and a sum well below 1 may mean
    "unclassified driving" rather than missing data.

    Newest ``limit`` trips. Returns ``[]`` for a vehicle with none.
    """
    if limit <= 0:
        return []
    json1 = _has_json1(db)
    # Only ask the parser what it can parse when there is a parser to ask;
    # on a JSON1-less build the guard is never rendered into SQL.
    guard = _parse_guard(db) if json1 else _JSON_VALID
    rows = db.aggregate(_trip_summary_sql(json1, guard),
                        (vin, limit)).fetchall()

    summaries: List[TripSummary] = []
    for row in rows:
        raw: Dict[str, Any] = {}
        if not json1:
            raw = _load_json(row["raw_json"])
        modes = {
            key: (_num(row[f"mode_{key}"]) if json1
                  else _num(raw.get(name)))
            for key, name, _path in _MODE_PATHS
        }

        distance = _num(row["distance"])
        assisted = _num(row["assisted_distance"])
        summaries.append(TripSummary(
            trip_id=row["trip_id"],
            start_ts_ms=row["start_ts_ms"],
            start_ts_unit=unit_label(row["start_ts_unit"]),
            end_ts_ms=row["end_ts_ms"],
            end_ts_unit=unit_label(row["end_ts_unit"]),
            distance=distance,
            distance_basis=(CONFIDENCE_REPORTED
                            if distance is not None and distance > 0
                            else CONFIDENCE_NONE),
            duration_ms=row["duration_ms"],
            duration_unit=UNKNOWN_UNIT,
            avg_speed=_num(row["avg_speed"]),
            max_speed=_num(row["max_speed"]),
            speed_unit=UNKNOWN_UNIT,
            assisted_distance=assisted,
            assisted_share=_share(assisted, distance),
            mode_mileage=modes,
            mode_share={key: _share(value, distance)
                        for key, value in modes.items()},
            energy_per_distance=_num(row["energy_per_distance"]),
        ))
    return summaries


def charging_summary(db: Database, vin: str, *,
                     battery_capacity_kwh: Optional[float] = None,
                     limit: int = 200) -> List[ChargingSummary]:
    """Per-session SoC, duration, peak power and accepted energy.

    ``energy_added_kwh`` is derived as ``(end_soc - start_soc) / 100 *
    battery_capacity_kwh`` and is **``None`` unless the caller supplies a
    capacity**. No pack size can be recovered from the recovered API surface:
    the model name does not determine it, and guessing one would produce a
    precise-looking number that is simply wrong. ``energy_basis`` says which of
    the three states a row is in, so a chart can render "unknown" instead of a
    zero-height bar.

    Two further caveats ride on the returned rows rather than in this text: the
    SoC scale (0–100 versus 0–1) is unconfirmed, and a negative delta means
    the pack was discharging during the window — vehicle-to-load discharge, or
    an "end" reading captured before the "start".

    Newest ``limit`` sessions. Returns ``[]`` for a vehicle with none.
    """
    if limit <= 0:
        return []
    rows = db.aggregate(
        "SELECT * FROM charging_sessions WHERE vin=? "
        "ORDER BY started_at DESC LIMIT ?", (vin, limit)).fetchall()

    sessions: List[ChargingSummary] = []
    for row in rows:
        start_soc = _num(row["start_soc"])
        end_soc = _num(row["end_soc"])
        started_at = row["started_at"]
        ended_at = row["ended_at"]
        duration = (float(ended_at) - float(started_at)
                    if started_at is not None and ended_at is not None
                    else None)

        reported = _num(row["energy_added"])
        delta = (end_soc - start_soc
                 if start_soc is not None and end_soc is not None else None)
        if reported is not None:
            derived = None
            basis = ENERGY_REPORTED
            note = "energy as reported by the server"
        elif delta is None:
            derived = None
            basis = ENERGY_UNAVAILABLE
            note = "session has no usable start/end SoC pair"
        elif battery_capacity_kwh is None:
            derived = None
            basis = ENERGY_UNAVAILABLE
            note = ("battery capacity is not exposed by any recovered "
                    "endpoint; pass battery_capacity_kwh to derive kWh")
        else:
            derived = delta / 100.0 * battery_capacity_kwh
            basis = ENERGY_DERIVED_FROM_SOC
            note = "derived from the SoC delta; assumes a linear 0-100 scale"

        sessions.append(ChargingSummary(
            session_id=row["id"],
            started_at=started_at,
            ended_at=ended_at,
            duration_seconds=duration,
            closed=bool(row["closed"]),
            start_soc=start_soc,
            end_soc=end_soc,
            soc_delta=delta,
            peak_power=_num(row["peak_power"]),
            minutes_to_complete=row["minutes_to_complete"],
            energy_added_reported=reported,
            energy_added_kwh=derived,
            energy_basis=basis,
            note=note,
        ))
    return sessions


def _efficiency_sql(bucket: str) -> str:
    expr = _BUCKET_EXPR[bucket]
    # Spelt into the statement rather than bound as a parameter: the query's
    # placeholders are positional and belong to the caller's VIN, and a unit
    # here is part of the query's shape rather than a value being asked about.
    ms_unit = TimestampUnit.MILLISECONDS.value
    scaled_unit = TimestampUnit.SECONDS_SCALED.value
    return f"""
SELECT CAST(strftime('%s', {expr}) AS INTEGER) * 1000 AS bucket_start_ms,
       {expr} AS bucket,
       COUNT(*) AS trip_count,
       COALESCE(SUM(COALESCE(t.distance, 0)), 0) AS distance,
       SUM(CASE WHEN t.distance IS NULL OR t.distance <= 0
                THEN 1 ELSE 0 END) AS missing_distance,
       MAX(t.max_speed) AS max_speed,
       SUM(CASE WHEN t.energy_per_distance IS NOT NULL
                  AND t.distance > 0
                THEN t.energy_per_distance * t.distance END)
           AS energy_weighted,
       SUM(CASE WHEN t.energy_per_distance IS NOT NULL
                  AND t.distance > 0 THEN t.distance END)
           AS energy_distance,
       SUM(t.energy_per_distance) AS energy_sum,
       COUNT(t.energy_per_distance) AS energy_trips,
       SUM(CASE WHEN t.start_ts_unit = '{ms_unit}' THEN 1 ELSE 0 END)
           AS ms_start_trips,
       SUM(CASE WHEN t.start_ts_unit = '{scaled_unit}' THEN 1 ELSE 0 END)
           AS scaled_start_trips
  FROM trips t
 WHERE t.vin = ? AND t.start_ts_ms IS NOT NULL
 GROUP BY bucket_start_ms
 ORDER BY bucket_start_ms
"""


def efficiency_trend(db: Database, vin: str,
                     bucket: str = "day") -> List[EfficiencyPoint]:
    """Per-distance consumption bucketed over time, ready to plot.

    Ordered oldest-first so the result can go straight to a chart without
    sorting. The bucket label is a UTC date — the exact instant a ``week`` or
    ``month`` bucket opens — rather than an ISO week number: it is sortable,
    usable directly as an axis tick, and avoids depending on SQLite's
    ``%G``/``%V``, which only arrived in 3.46.

    Trips whose distance the server never reported are counted in
    ``trips_missing_distance`` and dropped from the mean, which lowers that
    bucket's ``confidence`` to :data:`CONFIDENCE_PARTIAL`. That is a coverage
    fact rather than a unit fact: a bucket where the energy field vanished and
    a bucket with no trips both yield ``None`` for the metric, and only
    ``trip_count`` and ``trips_missing_distance`` tell them apart.

    :attr:`EfficiencyPoint.start_unit` carries the weakest unit among the
    trips in each bucket. The label is a date rendered from ``start_ts_ms``, so
    a trip whose scale :func:`models._ms` guessed puts the whole bucket's
    position on the axis in doubt — and the ordering here decides which trips
    share a bucket in the first place, so the guess reaches the figures as
    well as the label.

    Raises :class:`ValueError` for a bucket outside ``day``/``week``/``month``
    — that is a caller bug, not missing data. Returns ``[]`` for a vehicle
    with no trips.
    """
    if bucket not in _BUCKET_EXPR:
        raise ValueError(
            f"unknown bucket {bucket!r}; expected one of "
            f"{', '.join(sorted(_BUCKET_EXPR))}")
    rows = db.aggregate(_efficiency_sql(bucket), (vin,)).fetchall()

    points: List[EfficiencyPoint] = []
    for row in rows:
        # strftime returns NULL for a timestamp outside its representable
        # range, which would leave the point with no axis position.
        if row["bucket_start_ms"] is None or row["bucket"] is None:
            continue
        distance = float(row["distance"] or 0.0)
        missing = int(row["missing_distance"] or 0)
        energy_trips = int(row["energy_trips"] or 0)
        energy_distance = float(row["energy_distance"] or 0.0)
        weighted = row["energy_weighted"]
        energy_sum = row["energy_sum"]

        per_km = (float(weighted) / energy_distance
                  if energy_distance > 0 and weighted is not None else None)
        unweighted = (float(energy_sum) / energy_trips
                      if energy_trips and energy_sum is not None else None)

        if distance <= 0:
            confidence = CONFIDENCE_NONE
        elif missing:
            confidence = CONFIDENCE_PARTIAL
        else:
            confidence = CONFIDENCE_REPORTED

        points.append(EfficiencyPoint(
            bucket=row["bucket"],
            bucket_start_ms=int(row["bucket_start_ms"]),
            start_unit=_bucket_unit(row),
            trip_count=int(row["trip_count"]),
            distance=distance,
            trips_missing_distance=missing,
            max_speed=_num(row["max_speed"]),
            consumption_per_km=per_km,
            consumption_per_km_unweighted=unweighted,
            confidence=confidence,
        ))
    return points


def battery_health(db: Database, vin: str, *,
                   battery_capacity_kwh: Optional[float] = None) -> NoReturn:
    """Always raises :class:`~xpengmate.errors.NotSupportedYetError`.

    State of health, capacity fade and cycle count are not merely
    uncollected — they are absent. Neither client binary carries an SOH,
    cycle-count or capacity-fade field, and no endpoint in the recovered
    registry returns one. A permanently empty result would read as "0% health";
    a raised error reads as "this package cannot answer that", which is the
    truth.

    The call is unconditional: unlike every other function here it does not
    look at the database, because a full database does not make the data
    appear.

    What is measurable instead, once real captures have pinned the units:

    * :func:`consumption_per_km` and :func:`efficiency_trend` — consumption
      per km climbing at comparable temperatures, speeds and SoC is the usual
      indirect signal of capacity fade.
    * :func:`charging_summary` with a supplied ``battery_capacity_kwh`` — kWh
      accepted per percent of SoC falling below nominal says the pack is
      holding less charge than it should.
    * :func:`vehicle_age` — the mileage and months owned that either trend
      needs as a denominator.

    Those three support a defensible indirect estimate. A number labelled SOH
    derived from them would not, which is why this function raises.
    """
    del db, vin, battery_capacity_kwh  # never read; the answer is constant
    raise NotSupportedYetError(BATTERY_HEALTH_UNAVAILABLE)


def _bucket_unit(row: Any) -> str:
    """The weakest unit among the trips that landed in one bucket.

    Three outcomes, in the order they are checked:

    * any trip scaled from seconds -> ``'s'``. One guessed scale is enough: the
      bucket's position on the axis came from a number multiplied by 1000 on
      the strength of a plausibility argument.
    * every trip a server millisecond epoch -> ``'ms'``, the one case where
      ``bucket_start_ms`` is a fact rather than a reading.
    * anything else -> :data:`UNKNOWN_UNIT`. A NULL unit means the row predates
      the column, and "written before anyone recorded this" is not the same
      claim as "the value was milliseconds".
    """
    if row["scaled_start_trips"]:
        return TimestampUnit.SECONDS_SCALED.value
    if int(row["ms_start_trips"] or 0) == int(row["trip_count"] or 0):
        return TimestampUnit.MILLISECONDS.value
    return UNKNOWN_UNIT


def _ownership_start_ms(db: Database, vin: str) -> Tuple[Optional[int], str,
                                                        str, str]:
    """Best available start-of-ownership timestamp, with its provenance.

    Returns ``(ms, source, confidence, unit)``. The unit is a fourth answer
    rather than a detail of the third: ``ownership_confidence`` says how much
    to trust the *instant*, and only one of these sources can say whether the
    number behind it is even in the unit its column name claims.

    Three places could hold ``driveOverview.ownershipStartTs`` and in practice
    none of them holds it for long:

    * ``vehicles.raw_json`` — whatever payload the row was last written with.
      ``fetch_vehicles`` stores the whole ``myVehicles`` entry, which is where
      an ``ownershipStartTs`` survives if the server ever sends one there; the
      trip bootstrap writes a mileage-only ``Vehicle`` whose ``raw`` is empty
      and, since ``Database.upsert_vehicle`` treats an empty payload as no
      payload at all, leaves the stored one intact.
    * The ``cursors`` row for scope ``trips`` — written from the ownership
      timestamp when the trip backfill bootstraps. It is the only path that
      actually carries the value, and it is destroyed as soon as the first
      backfill window advances the cursor, because ``cursors`` is keyed on
      ``(scope, vin)``.
    * ``vehicles.first_seen_at`` — when *this collector* first saw the car,
      which is after the owner already had it.

    So the exact timestamp is usually gone, and every fallback is a lower
    bound on the real holding period. That is reported rather than papered
    over: an age computed this way is systematically too small, and an
    annualised figure built on it systematically too large.

    The one source that *is* the server's own field carries its own caveat:
    ``ownershipStartTs`` has no unit on the wire, so it goes through
    :func:`models._ms` exactly as :meth:`models.DriveOverview.from_payload`
    does. Reading it with a bare ``int()`` treats the wire's seconds as
    milliseconds and lands in 1970 with a 1000x error and no complaint, which
    is why an inferred scale downgrades the confidence rather than letting the
    value claim to be :data:`OWNERSHIP_CONFIDENCE_EXACT`.

    The four fallbacks are not interchangeable unit-wise either. This
    collector's own ``first_seen_at`` is seconds from ``time.time()``, so
    multiplying by 1000 is exact and the unit is genuinely ``'ms'``. The
    ``cursors`` row is whichever of the ownership timestamp and a 30-day
    fallback the backfill chose, and no unit was recorded with it — so it says
    :data:`UNKNOWN_UNIT` rather than guessing from the fact that the number
    looks like a plausible epoch. The two earliest-row fallbacks read their own
    stored ``*_unit`` column, which is ``NULL`` for every row written before it
    existed.
    """
    row = db.vin(vin)
    if row is not None:
        # ``_ms`` — not ``_num`` + ``int()``. The heuristic lives in exactly
        # one place so that this field cannot disagree with itself depending
        # on which caller reached it first.
        from_raw = _ms(_load_json(row["raw_json"]).get("ownershipStartTs"))
        if from_raw is not None:
            confidence = (OWNERSHIP_CONFIDENCE_EXACT
                          if from_raw.unit is TimestampUnit.MILLISECONDS
                          else OWNERSHIP_CONFIDENCE_UNIT_INFERRED)
            return (from_raw.ms, AGE_SOURCE_OWNERSHIP_TS, confidence,
                    from_raw.unit.value)

    cursor = db.aggregate(
        "SELECT cursor_ts FROM cursors WHERE scope='trips' AND vin=? "
        "AND note='bootstrap'", (vin,)).fetchone()
    if cursor is not None and cursor["cursor_ts"] is not None:
        # The bootstrap cursor *is* the ownership timestamp, unless the server
        # omitted one — then collectors.py falls back to now minus 30 days.
        # Both are possible here and cannot be told apart afterwards, hence
        # lower-bound rather than exact.
        return (int(cursor["cursor_ts"]), AGE_SOURCE_CURSOR,
                OWNERSHIP_CONFIDENCE_LOWER_BOUND, UNKNOWN_UNIT)

    if row is not None and row["first_seen_at"] is not None:
        return (int(float(row["first_seen_at"]) * 1000), AGE_SOURCE_FIRST_SEEN,
                OWNERSHIP_CONFIDENCE_LOWER_BOUND,
                TimestampUnit.MILLISECONDS.value)

    # ``ORDER BY ... LIMIT 1`` rather than ``MIN(...)``: both return the
    # earliest value, but only this one returns the row it came from, and the
    # unit of that row is the whole point.
    earliest_trip = db.aggregate(
        "SELECT start_ts_ms, start_ts_unit FROM trips WHERE vin=? "
        "AND start_ts_ms IS NOT NULL ORDER BY start_ts_ms ASC LIMIT 1",
        (vin,)).fetchone()
    if earliest_trip is not None:
        return (int(earliest_trip["start_ts_ms"]), AGE_SOURCE_EARLIEST_TRIP,
                OWNERSHIP_CONFIDENCE_LOWER_BOUND,
                unit_label(earliest_trip["start_ts_unit"]))

    earliest_state = db.aggregate(
        f"SELECT s.server_ts_ms, s.server_ts_unit, {_STATE_CLOCK_MS} AS clock_ms "
        f"FROM vehicle_states s WHERE s.vin=? ORDER BY clock_ms ASC LIMIT 1",
        (vin,)).fetchone()
    if earliest_state is not None and earliest_state["clock_ms"] is not None:
        # A snapshot with no usable server clock is dated by this collector's
        # own ``observed_at`` instead, and that conversion is exact — so only a
        # row that really did carry a server clock carries its unit.
        state_unit = (unit_label(earliest_state["server_ts_unit"])
                      if earliest_state["server_ts_ms"] is not None
                      else TimestampUnit.MILLISECONDS.value)
        return (int(earliest_state["clock_ms"]), AGE_SOURCE_EARLIEST_STATE,
                OWNERSHIP_CONFIDENCE_LOWER_BOUND, state_unit)

    return (None, AGE_SOURCE_UNAVAILABLE, OWNERSHIP_CONFIDENCE_UNAVAILABLE,
            UNKNOWN_UNIT)


def vehicle_age(db: Database, vin: str) -> Optional[VehicleAge]:
    """Days owned and annualised mileage for one vehicle.

    The age anchor is ``driveOverview.ownershipStartTs``, with the fallbacks
    described in :func:`_ownership_start_ms`; ``ownership_confidence`` says
    which of them was used, and everything except the first is a lower bound
    on the true holding period. ``ownership_start_unit`` is a separate question
    and a separate field: it says whether the anchor's number is known to be in
    the unit its column name claims, which ``ownership_confidence`` cannot —
    two fallbacks can both be ``lower_bound`` while one of them was never read
    through :func:`models._ms` at all.

    Annualised mileage deliberately does **not** divide the lifetime odometer
    by the holding period: for a car bought used that charges the previous
    owner's kilometres to the current owner. The primary figure is the
    odometer *span* observed since the ownership anchor, falling back to the
    distance this collector recorded from trips. ``lifetime_mileage`` is still
    returned for reference, with that caveat recorded on
    :class:`VehicleAge`.

    Both mileage figures inherit the collector's coverage rather than the
    vehicle's history: a database that started collecting last week cannot
    meaningfully annualise a three-year holding period.
    ``annualised_confidence`` reflects exactly that.

    Returns ``None`` when nothing at all is known about the vehicle.
    """
    now_ms = int(time.time() * 1000)
    start_ms, source, ownership_confidence, start_unit = _ownership_start_ms(
        db, vin)
    window_start = start_ms if start_ms is not None else 0

    vehicle = db.vin(vin)
    lifetime = _num(vehicle["total_mileage"]) if vehicle is not None else None

    span = db.aggregate(
        f"SELECT MIN(s.total_mileage), MAX(s.total_mileage) FROM vehicle_states s"
        f" WHERE s.vin=? AND s.total_mileage IS NOT NULL "
        f"AND {_STATE_CLOCK_MS} >= ?",
        (vin, window_start)).fetchone()
    odometer_delta = None
    if span is not None and span[0] is not None and span[1] is not None:
        delta = float(span[1]) - float(span[0])
        # The odometer is assumed monotonic. A negative span means a counter
        # reset or corrupt rows, and is discarded rather than reported.
        if delta > 0:
            odometer_delta = delta

    trip_mileage = _num(db.aggregate(
        "SELECT SUM(distance) FROM trips WHERE vin=? AND distance > 0 "
        "AND start_ts_ms IS NOT NULL AND start_ts_ms >= ? AND start_ts_ms <= ?",
        (vin, window_start, now_ms)).fetchone()[0])

    if vehicle is None and start_ms is None and odometer_delta is None \
            and trip_mileage is None:
        return None

    age_days = ((now_ms - window_start) / 86_400_000.0
                if start_ms is not None else None)
    age_years = age_days / 365.25 if age_days is not None else None

    annualised = None
    annualised_basis = CONFIDENCE_NONE
    annualised_confidence = CONFIDENCE_NONE
    if age_years is not None and age_years > 0:
        if odometer_delta is not None:
            annualised = odometer_delta / age_years
            annualised_basis = "odometer_delta"
            annualised_confidence = (CONFIDENCE_DERIVED if start_ms is not None
                                     else CONFIDENCE_PARTIAL)
        elif trip_mileage is not None:
            annualised = trip_mileage / age_years
            annualised_basis = "trip_distance"
            annualised_confidence = CONFIDENCE_PARTIAL

    notes = []
    if ownership_confidence == OWNERSHIP_CONFIDENCE_UNIT_INFERRED:
        notes.append("ownershipStartTs was read as seconds on magnitude alone; "
                     "the scale is inferred, not documented")
    if start_ms is not None and start_unit == UNKNOWN_UNIT:
        # Distinct from the note above: that one says the scale was *inferred*,
        # this one says no scale was recorded at all — a row written before the
        # unit columns existed, or a cursor written without one. Either way the
        # number in a ``*_ms`` column has not been shown to be milliseconds.
        notes.append("the ownership anchor's scale was never recorded, so it "
                     "is not known to be server milliseconds")
    if ownership_confidence == OWNERSHIP_CONFIDENCE_LOWER_BOUND:
        notes.append("age is a lower bound: the collector started watching "
                     "after ownership began")
    if source == AGE_SOURCE_CURSOR:
        notes.append("the trips cursor may be a 30-day fallback rather than "
                     "the real ownership start")
    if annualised is None:
        notes.append("no mileage recorded, so no annualisation is possible")
    notes.append("distance unit unconfirmed")

    return VehicleAge(
        vin=vin,
        ownership_start_ms=start_ms,
        ownership_source=source,
        ownership_confidence=ownership_confidence,
        ownership_start_unit=start_unit,
        age_days=age_days,
        age_years=age_years,
        lifetime_mileage=lifetime,
        odometer_delta=odometer_delta,
        trip_mileage=trip_mileage,
        annualised_km=annualised,
        annualised_basis=annualised_basis,
        annualised_confidence=annualised_confidence,
        note="; ".join(notes),
    )


#: What ``ParkingConsumption.total`` is. ``energy_reports.parking_consumption``
#: holds the server's ``parkingTotalConsumption`` from one day's report, and
#: nothing in the collector, the schema or the recovered payloads says whether
#: that figure is the day's own increment or a running total within a charging
#: cycle (the ``...ThisCycle``/``...LastCycle`` slices hint at the latter but do
#: not prove it). Totals are therefore plain sums of the stored per-day values,
#: and this constant marks that the meaning is unverified.
PARKING_SEMANTICS_UNVERIFIED = "per_day_reported_unverified"


@dataclass
class ParkingConsumption:
    """Parking-time energy over a window of daily energy reports."""

    vin: str
    #: Inclusive ``YYYY-MM-DD`` bounds; ``None`` means unbounded on that side.
    start_date: Optional[str]
    end_date: Optional[str]
    #: Calendar days the bounds span. ``None`` unless both bounds are given.
    expected_days: Optional[int]
    #: Days with a stored energy report inside the window.
    report_count: int
    #: ``(date, value)`` for every stored report in the window, oldest first.
    #: ``value`` is ``None`` where the report carried no parking figure: that
    #: is missing, never zero.
    daily: List[Tuple[str, Optional[float]]]
    #: Stored reports that carried no parking figure.
    missing_days: int
    #: Expected calendar days with no stored report at all. ``None`` when the
    #: window is unbounded, because then there is nothing to count against.
    unreported_days: Optional[int]
    #: Reports that did carry a figure; the denominator of ``per_day``.
    days_with_value: int
    #: Sum of the stored per-day values, or ``None`` when no day had one.
    total: Optional[float]
    #: ``total / days_with_value``, or ``None`` when no day had one.
    per_day: Optional[float]
    #: :data:`CONFIDENCE_REPORTED` when every stored report in the window
    #: carried a figure and no expected day is missing, :data:`CONFIDENCE_PARTIAL`
    #: when some do not, :data:`CONFIDENCE_NONE` when none do.
    confidence: str
    energy_unit: str = UNKNOWN_UNIT
    semantics: str = PARKING_SEMANTICS_UNVERIFIED
    note: str = ""


def parking_consumption(db: Database, vin: str,
                        start_date: Optional[str] = None,
                        end_date: Optional[str] = None
                        ) -> ParkingConsumption:
    """Parking energy per day and in total over ``[start_date, end_date]``.

    Dates are ``YYYY-MM-DD`` and inclusive, the same key ``energy_reports``
    stores. A parking period that crosses midnight is not split: the server
    reports parking energy per day, so its consumption is attributed to the
    report dates that exist, and a window edge simply includes or excludes
    whole days.

    Empty data is reported as ``None`` with :data:`CONFIDENCE_NONE`, never as
    zero. A day whose report lacks the figure is counted in ``missing_days``
    and left out of ``per_day``'s denominator, so one gap does not drag the
    daily mean down. Raises :class:`ValueError` for a malformed date or a
    start after end, which is a caller bug rather than missing data.
    """
    lo = _parse_day(start_date)
    hi = _parse_day(end_date)
    if lo is not None and hi is not None and lo > hi:
        raise ValueError(f"start_date {start_date} is after end_date {end_date}")
    expected = ((hi - lo).days + 1
                if lo is not None and hi is not None else None)

    clause = ""
    args: List[Any] = [vin]
    if start_date is not None:
        clause += " AND date >= ?"
        args.append(start_date)
    if end_date is not None:
        clause += " AND date <= ?"
        args.append(end_date)
    rows = db.aggregate(
        "SELECT date, parking_consumption FROM energy_reports "
        f"WHERE vin=?{clause} ORDER BY date", args).fetchall()

    daily: List[Tuple[str, Optional[float]]] = [
        (row["date"], _num(row["parking_consumption"])) for row in rows]
    values = [value for _, value in daily if value is not None]
    days_with_value = len(values)
    total = math.fsum(values) if values else None
    per_day = total / days_with_value if total is not None else None
    missing = len(daily) - days_with_value
    unreported = expected - len(daily) if expected is not None else None

    if days_with_value == 0:
        confidence = CONFIDENCE_NONE
    elif missing or (unreported or 0) > 0:
        confidence = CONFIDENCE_PARTIAL
    else:
        confidence = CONFIDENCE_REPORTED

    if not daily:
        note = "no energy report stored in this window"
    elif days_with_value == 0:
        note = "reports stored, but none carried parkingTotalConsumption"
    else:
        note = ("parking figure is the server's per-day value; whether it is "
                "an increment or a running total is unverified, so the total "
                "is a plain sum")

    return ParkingConsumption(
        vin=vin,
        start_date=start_date,
        end_date=end_date,
        expected_days=expected,
        report_count=len(daily),
        daily=daily,
        missing_days=missing,
        unreported_days=unreported,
        days_with_value=days_with_value,
        total=total,
        per_day=per_day,
        confidence=confidence,
        note=note,
    )


def _parse_day(value: Optional[str]) -> Optional[date]:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"expected YYYY-MM-DD, got {value!r}") from exc