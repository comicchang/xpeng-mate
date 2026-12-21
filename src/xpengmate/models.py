"""Typed models for every payload the collector consumes.

Field names are the server's, not ours, because these objects sit directly
between the wire and the database and renaming on the way in would lose the
ability to re-derive a payload from stored raw JSON. Where a field is missing
from a response — which happens, because the server adds and removes them —
the corresponding attribute is ``None`` rather than a guessed default.

Every ``from_payload`` classmethod is total: it accepts junk and returns an
object with ``None`` fields rather than raising. A telemetry collector that
crashes on an unexpected field is worse than one that records what it saw and
keeps going; the raw payload is always retained so a field can be recovered
later without a re-fetch.

"Junk" covers both the payload itself and the blocks inside it, because both
arrive from the same untrustworthy wire: :func:`_mapping` normalises anything
that is not a :class:`~typing.Mapping` to ``{}`` at the entry, and
:func:`_section` does the same for each nested block. A body that is a bare
string, a number or a list produces an object whose fields are all ``None`` —
the same object a ``{}`` produces — instead of aborting the collection pass.

Units
-----
Field *types* are known from the server's own schema. Field *units* are not
documented anywhere, so they are not asserted here. ``UNKNOWN_UNIT`` marks
values whose unit has not been confirmed against a live response — treat any
arithmetic on those as provisional. ``total_mileage`` and ``tripDuration`` in
particular are integers whose units (km vs m, seconds vs ms) must be pinned by
the first real capture before any derived statistic is trusted.

Timestamps are the one place where a unit is actively *inferred* rather than
merely unknown: :func:`_ms` reads a sub-10^11 value as seconds. Every
timestamped model therefore carries a ``*_unit`` field naming the reading that
produced the number beside it. :attr:`TimestampUnit.MILLISECONDS` means the
value passed through untouched; any other value is a guess, and the guess is
the caller's to confirm before the number is presented as a date.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional

UNKNOWN_UNIT = "unconfirmed"

#: The range every ``INTEGER`` column in the schema can hold. SQLite's
#: integer is int64, and binding a wider Python ``int`` raises
#: ``OverflowError`` rather than storing a clamped value — so this is where
#: "the server sent something this schema cannot represent" turns into
#: ``None`` instead of a dead collection run.
_INT64_MAX = 2 ** 63 - 1

#: A decimal number, and only a decimal number, as Python spells one: an
#: optional sign, digits with at most one point, then an exponent that *must*
#: carry digits. Deliberately ``[0-9]`` rather than ``\d``, because Python's
#: ``\d`` and ``float()`` both accept Arabic-Indic and full-width digits — a
#: string in a script the server never sends would parse to a plausible number.
_NUMBER = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)

#: Tails accepted after a number, compared lower-cased with all whitespace
#: removed. A *shape* vocabulary, not a scale table: it is what separates
#: ``"12.5km"`` and ``"80%"`` from the junk tail of ``"12xyz"``. The number
#: that comes back is unit-ambiguous either way — every consumer labels it
#: :data:`UNKNOWN_UNIT` until a live capture pins it — so nothing is *scaled*
#: here, only tolerated.
#:
#: Extending it needs a field that has actually been seen carrying that unit.
#: A token no response has shown is a guess, and guessing units is precisely
#: what this module refuses to do.
_UNIT_TOKENS = frozenset({
    "",           # a bare number, no unit at all
    "%",
    "m", "cm", "mm", "km",
    "s", "ms", "min", "h",
    "w", "kw", "wh", "kwh",
    "km/h", "km/kwh", "kwh/100km",
})


def _f(value) -> Optional[float]:
    """A number, or ``None`` when the payload does not plainly contain one.

    The server mixes real numbers with numeric strings, and the strings carry
    units (``"12.5km"``, ``"80%"``). Anything else is refused rather than
    salvaged:

    * non-finite values (``inf``/``nan``), which poison averages;
    * comma decimal separators (``"12,5"``), ambiguous between a decimal comma
      and a thousands separator — guessing turns 12.5 into 12.0;
    * any non-ASCII character, which covers the Unicode digits ``float()``
      accepts (``"١٢٣"``, ``"１２３"``) and a non-ASCII unit alike;
    * ``float()``'s extras that a server never sends and a reader would not
      call numbers: digit separators (``"1_000"``), the bare ``"inf"``/
      ``"nan"`` spellings, and magnitudes past ``float64``;
    * any tail that is not a known unit token, so ``"12xyz"`` and ``"12 34"``
      are refused instead of quietly truncated to their first number.

    The value is validated **whole**, never by scanning for a leading run of
    digits. ``"0x10"`` is not zero, and a prefix scan is how it would become
    zero — a wrong distance is worse than a missing one because nothing
    downstream can tell it apart from a right one.

    Refusing costs nothing: the raw payload is kept on every model, so a value
    dropped here can still be recovered from ``raw`` without a re-fetch.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except OverflowError:
            # A 400-digit integer is a number, but not one float64 can hold;
            # letting it raise would break the totality every from_payload
            # promises for junk input.
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text or "," in text or not text.isascii():
            return None
        match = _NUMBER.match(text)
        if match is None:
            return None
        tail = "".join(text[match.end():].split()).lower()
        if tail not in _UNIT_TOKENS:
            return None
        try:
            result = float(match.group())
        except ValueError:  # unreachable: the pattern admits only numbers
            return None
    else:
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def _i(value) -> Optional[int]:
    """A whole number, or ``None`` when the payload does not plainly contain one.

    Integers are passed through **exactly**, never routed through :func:`_f`.
    ``_f`` returns a float by design — that is right for a distance and wrong
    for an identifier: a ``tripId`` of ``9007199254740993`` would come back as
    ``...992``, and ``99999999999999999999`` as ``100000000000000000000``.
    Silently changing an id stores the trip under a different identity, and
    two ids that differ by one become the same row.

    A value the schema cannot hold is ``None`` rather than an exception. The
    columns these land in are SQLite ``INTEGER`` (int64), and a 20-digit id
    reaching ``sqlite3`` would raise ``OverflowError`` out of ``cli.main`` --
    taking the whole collection run down over one gateway value, which is the
    outcome the module docstring warns about. Refusing keeps the row usable and
    leaves the original readable in ``raw``.

    A fractional value is **truncated** toward zero rather than refused: the
    helper accepts exactly what :func:`_f` accepts and then takes the whole
    part, so ``_i("12.7")`` is ``12`` and ``_i("12xyz")`` is ``None``. That is
    deliberate: the fields it fills are status codes and ids, where a
    fractional value is not something to reject on principle.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        whole = value
    elif isinstance(value, str):
        # Validated by ``_f`` first so the closed-vocabulary rules still
        # apply (ASCII only, no thousands comma, only a known unit tail), then
        # re-parsed exactly. Routing a digit string through ``float()`` is the
        # same corruption as routing an int through it: "9007199254740993"
        # would come back as ...992, so a trip would arrive under an id the
        # server never sent. A string with a point or an exponent still goes
        # the float way, where the mantissa genuinely is approximate.
        if _f(value) is None:
            return None
        match = _NUMBER.match(value.strip())
        head = match.group() if match else ""
        if head and not any(ch in head for ch in ".eE"):
            whole = int(head)
        else:
            f = _f(value)
            whole = int(f) if f is not None else None
    else:
        f = _f(value)
        whole = int(f) if f is not None else None
    if whole is None or not -_INT64_MAX <= whole <= _INT64_MAX:
        return None
    return whole


def _s(value) -> Optional[str]:
    """Text for a payload field, or ``None`` when the field is not text.

    Scalars render with ``str()``: a VIN or plate that arrives as a JSON
    number is still a value, and the schema types it as a number.

    Containers are refused, deliberately, and ``None`` rather than a JSON
    string. ``startLocation``/``endLocation`` are location objects on the wire
    (the recovered SDK's ``LocationModel``), so ``str()`` would store a
    Python ``repr`` in a TEXT column: not ``None``, which this module reserves
    for "unusable", and not data any consumer can read — but a string that
    looks populated, which is the failure mode a missing value is supposed to
    rule out. Encoding it as JSON would only move the problem: still a
    populated cell that no consumer reads, and it duplicates ``raw_json``,
    which already holds the object verbatim. ``None`` leaves the cell empty;
    the object itself is untouched in ``raw``.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float)):
        return str(value)
    # dict, list, bytes, and anything else: structure is data, not text.
    return None


def _b(value) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return None


def _mapping(payload: Any) -> Dict[str, Any]:
    """The entry payload as a fresh dict, or ``{}`` when it is not a mapping.

    Every ``from_payload`` is total (see the module docstring), and this is
    the line that makes that true for the input as a whole. ``dict(x or {})``
    only handles ``None`` and other *falsy* junk: a response body that is the
    string ``"junk"`` reaches ``dict()`` and raises ``ValueError``, an int or
    a float raises ``TypeError``, and a two-string list is accepted as a
    mapping — the worst of the four, because it parses into a plausible object
    from a payload that was never one.

    A non-mapping body is a real possibility rather than a thought experiment:
    an error gateway that answers with a bare string or a number reaches the
    collector, and a collector that raises there has abandoned the whole pass
    instead of recording "this response was junk". An empty object costs one
    row with ``None`` fields; an exception costs the run.

    The copy is kept on purpose: ``raw`` is documented as the payload retained
    verbatim, and a later mutation by the caller must not reach back into the
    stored row.
    """
    return dict(payload) if isinstance(payload, Mapping) else {}


def _section(value: Any) -> Mapping[str, Any]:
    """A nested block of a payload, or ``{}`` when it is not a mapping.

    ``p.get("odometer") or {}`` covers a *falsy* non-mapping and misses every
    truthy one: ``{"odometer": "junk"}`` would reach ``str.get`` and raise
    ``AttributeError`` from the middle of an otherwise total function. Checking
    the type covers both cases: a snapshot whose ``odometer`` is a list is as
    unparseable as one whose is missing, and both mean the same thing: every
    field under it is unknown.

    No copy: the block is only read, and copying each of a state's six
    sections per poll would allocate six dicts per vehicle per snapshot to
    save nothing.
    """
    return value if isinstance(value, Mapping) else {}


class TimestampUnit(str, Enum):
    """Which reading of the wire value produced a millisecond timestamp.

    The schema says ``startTs``/``endTs``/``timer``/``ts`` are numbers and says
    nothing about their unit, so a value below 10^11 is not a millisecond
    epoch for any date a car could have been driven and is read as seconds.
    That is inference from plausibility, not documentation — which is why the
    reading is a reported value rather than a silent multiplication.
    """

    #: The value was already a millisecond epoch; returned unscaled.
    MILLISECONDS = "ms"
    #: The value arrived in seconds and was multiplied by 1000. A guess.
    SECONDS_SCALED = "s"


@dataclass(frozen=True)
class Timestamp:
    """An epoch value in milliseconds, plus the unit it was read from.

    A frozen dataclass rather than a ``NamedTuple``: under
    ``from __future__ import annotations`` the tuple ``__new__`` that
    ``NamedTuple`` synthesises carries string annotations, and
    ``typing.get_type_hints`` — which every doc generator and validator calls —
    raises ``NameError`` resolving them on 3.9, the floor this package claims.
    Equality is what callers actually use here, and the dataclass keeps it.
    """

    ms: int
    unit: TimestampUnit


def _ms(value) -> Optional[Timestamp]:
    """An epoch timestamp in **milliseconds**, with the unit it was read from.

    The API uses millisecond epochs, but a value below 10^11 cannot be one for
    any plausible date, so it is read as seconds and scaled. The heuristic is
    applied here and **only** here — see :func:`_duration`, where it would
    turn a 10-minute trip into 6.9 days.

    The scaling is a guess, so it is reported rather than applied invisibly:
    every ``*_ms`` field is paired with a ``*_unit`` field, because once a value
    has been scaled the claim that ``*_ms`` columns hold server milliseconds
    stops being true for it. A caller that reads ``.ms`` without ``.unit`` is
    presenting a guess as a fact.

    ``None`` — not a value — for anything that is not a timestamp at all: a
    non-numeric payload, or a non-positive epoch. A value such as ``-5`` would
    otherwise fall outside the scaling branch and be stored unchanged, which
    downstream renders as a real date in 1969.
    """
    raw = _i(value)
    if raw is None or raw <= 0:
        return None
    if raw < 100_000_000_000:
        return Timestamp(raw * 1000, TimestampUnit.SECONDS_SCALED)
    return Timestamp(raw, TimestampUnit.MILLISECONDS)


def _duration(value) -> Optional[int]:
    """An elapsed time in **milliseconds**, with no rescaling.

    Deliberately separate from :func:`_ms`: applying the seconds-to-ms heuristic
    to a duration would corrupt perfectly good data. A 600000 ms trip (10
    minutes) is below the 10^11 threshold and would be silently multiplied by
    1000 into 6.9 days.

    The unit itself is unconfirmed. Milliseconds is the only reading under
    which observed trip durations are physically sensible, but that is
    inference from plausibility, not from documentation — so every derived
    rate is provisional until a real capture pins it. Durations carry no
    ``*_unit`` field because nothing is rescaled here: the number is exactly
    what the server sent, and the ambiguity is in the unit, which stays
    :data:`UNKNOWN_UNIT` all the way to :mod:`export`.
    """
    return _i(value)


# --- vehicles ---------------------------------------------------------------

@dataclass
class Vehicle:
    """An entry from ``/biz/v5/vehicle/v2/myVehicles``."""

    vin: str = ""
    vehicle_type_code: str = ""
    vehicle_type_name: Optional[str] = None
    plate_no: Optional[str] = None
    total_mileage: Optional[float] = None
    relation_type: Optional[int] = None
    support_nfc: Optional[bool] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "Vehicle":
        p = _mapping(payload)
        return cls(
            vin=_s(p.get("vin")) or "",
            vehicle_type_code=_s(p.get("vehicleTypeCode")) or "",
            vehicle_type_name=_s(p.get("vehicleTypeName")),
            plate_no=_s(p.get("plateNo")),
            total_mileage=_f(p.get("totalMileage")),
            relation_type=_i(p.get("relationType")),
            support_nfc=_b(p.get("supportNFC")),
            raw=p,
        )

    @property
    def is_owner(self) -> bool:
        """Relation type is undocumented; absent means assume owner.

        Only vehicles someone else granted access to carry a permission
        block, so the presence of one is a better signal than the numeric code.
        """
        return "permissions" not in self.raw


def parse_vehicles(data: Any) -> List[Vehicle]:
    if isinstance(data, Mapping):
        entries = data.get("vehicles") or data.get("list") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    return [Vehicle.from_payload(e) for e in entries if isinstance(e, Mapping)]


# --- live snapshot ----------------------------------------------------------

@dataclass
class VehicleState:
    """``/biz/v5/widget/vehicle/state`` — note snake_case on the wire."""

    total_mileage: Optional[float] = None
    available_distance: Optional[float] = None
    range_type: Optional[int] = None
    battery_soc: Optional[float] = None
    battery_keep_warm_status: Optional[int] = None
    fast_charge_port_status: Optional[int] = None
    slow_charge_port_status: Optional[int] = None
    driver_door_lock_st: Optional[int] = None
    trunk_ajar_st: Optional[int] = None
    trunk_ajar_st_new: Optional[int] = None
    temp_lock_st: Optional[int] = None
    leave_car_keep_power: Optional[int] = None
    front_left_window: Optional[int] = None
    front_right_window: Optional[int] = None
    rear_left_window: Optional[int] = None
    rear_right_window: Optional[int] = None
    hvac_on: Optional[int] = None
    sentinel_mode_sensitivity: Optional[int] = None
    sentinel_mode_video_enable: Optional[int] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    timer_ms: Optional[int] = None
    #: Which reading produced :attr:`timer_ms` — see :func:`_ms`.
    timer_unit: Optional[TimestampUnit] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "VehicleState":
        p = _mapping(payload)
        odo = _section(p.get("odometer"))
        chg = _section(p.get("charge"))
        door = _section(p.get("door"))
        win = _section(p.get("window"))
        hvac = _section(p.get("hvac"))
        ext = _section(p.get("ext"))
        loc = _section(p.get("location")) or _section(p.get("gps"))
        timer = _ms(p.get("timer"))
        lat = _f(
            p.get("latitude")
            if p.get("latitude") is not None
            else (p.get("lat") if p.get("lat") is not None
                  else (loc.get("latitude") if loc.get("latitude") is not None
                        else loc.get("lat")))
        )
        lon = _f(
            p.get("longitude")
            if p.get("longitude") is not None
            else (p.get("lng") if p.get("lng") is not None
                  else (p.get("lon") if p.get("lon") is not None
                        else (loc.get("longitude") if loc.get("longitude") is not None
                              else (loc.get("lng") if loc.get("lng") is not None
                                    else loc.get("lon")))))
        )
        return cls(
            total_mileage=_f(odo.get("total_mileage")),
            # Server spells it "avalible"; kept verbatim.
            available_distance=_f(odo.get("avalible_driving_distance")),
            range_type=_i(odo.get("range_type")),
            latitude=lat,
            longitude=lon,
            battery_soc=_f(chg.get("battery_soc")),
            battery_keep_warm_status=_i(chg.get("battery_keep_warm_status")),
            fast_charge_port_status=_i(chg.get("fast_charge_port_status")),
            slow_charge_port_status=_i(chg.get("slow_charge_port_status")),
            driver_door_lock_st=_i(door.get("driver_door_lock_st")),
            trunk_ajar_st=_i(door.get("trunk_ajar_st")),
            trunk_ajar_st_new=_i(door.get("trunk_ajar_st_new")),
            temp_lock_st=_i(door.get("temp_lock_st")),
            leave_car_keep_power=_i(door.get("leave_car_keep_power")),
            front_left_window=_i(win.get("front_left_window_position")),
            front_right_window=_i(win.get("front_right_window_position")),
            rear_left_window=_i(win.get("rear_left_window_position")),
            rear_right_window=_i(win.get("rear_right_window_position")),
            hvac_on=_i(hvac.get("hvac_on")),
            sentinel_mode_sensitivity=_i(ext.get("sentinel_mode_sensitivity")),
            sentinel_mode_video_enable=_i(ext.get("sentinel_mode_video_enable")),
            timer_ms=timer.ms if timer else None,
            timer_unit=timer.unit if timer else None,
            raw=p,
        )

    @property
    def is_charging(self) -> bool:
        """True when either charge-port status is non-zero.

        Port status is the closest thing to a charging flag this endpoint
        carries. Both fields are checked because which one populates depends on
        the model and on AC vs DC.
        """
        return bool(self.fast_charge_port_status) or bool(self.slow_charge_port_status)

    @property
    def is_locked(self) -> Optional[bool]:
        if self.driver_door_lock_st is None:
            return None
        return bool(self.driver_door_lock_st)


# --- trips ------------------------------------------------------------------

@dataclass
class Trip:
    """A row from ``trips/list`` or the body of ``trips/detail``.

    ``drive_distance`` and ``ad_distance`` arrive as **strings**, not numbers,
    so :attr:`distance` has to decide what a string is allowed to mean before
    it becomes a number — see :func:`_f`. The unit is unconfirmed either way,
    so the raw string is kept beside every parsed value.

    ``start_ts_unit`` / ``end_ts_unit`` name the reading that produced the
    timestamps beside them. ``start_ts_ms`` and ``end_ts_ms`` are still epoch
    milliseconds, but a value that was scaled into that unit is a guess, and
    this is where the guess is written down.
    """

    trip_id: Optional[int] = None
    start_ts_ms: Optional[int] = None
    end_ts_ms: Optional[int] = None
    #: Which reading produced :attr:`start_ts_ms` — see :func:`_ms`.
    start_ts_unit: Optional[TimestampUnit] = None
    #: Which reading produced :attr:`end_ts_ms` — see :func:`_ms`.
    end_ts_unit: Optional[TimestampUnit] = None
    duration_ms: Optional[int] = None
    start_location: Optional[str] = None
    end_location: Optional[str] = None
    drive_distance_raw: Optional[str] = None
    ad_distance_raw: Optional[str] = None
    drive_mileage: Optional[float] = None
    ad_mileage: Optional[float] = None
    ngp_mileage: Optional[float] = None
    hngp_mileage: Optional[float] = None
    cngp_mileage: Optional[float] = None
    acc_lcc_mileage: Optional[float] = None
    avg_speed: Optional[float] = None
    max_speed: Optional[float] = None
    avg_energy_power_by_distance: Optional[float] = None
    track_points: List[Dict[str, Any]] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "Trip":
        p = _mapping(payload)
        track = _section(p.get("trackDetail"))
        points = track.get("trackPoints")
        start_ts = _ms(p.get("startTs"))
        end_ts = _ms(p.get("endTs"))
        return cls(
            trip_id=_i(p.get("tripId")),
            start_ts_ms=start_ts.ms if start_ts else None,
            start_ts_unit=start_ts.unit if start_ts else None,
            end_ts_ms=end_ts.ms if end_ts else None,
            end_ts_unit=end_ts.unit if end_ts else None,
            duration_ms=_duration(p.get("tripDuration")),
            start_location=_s(p.get("startLocation")),
            end_location=_s(p.get("endLocation")),
            drive_distance_raw=_s(p.get("driveDistance")),
            ad_distance_raw=_s(p.get("adDistance")),
            drive_mileage=_f(p.get("driveMileage")),
            ad_mileage=_f(p.get("adMileage")),
            ngp_mileage=_f(p.get("ngpMileage")),
            hngp_mileage=_f(p.get("hngpMileage")),
            cngp_mileage=_f(p.get("cngpMileage")),
            acc_lcc_mileage=_f(p.get("accLccMileage")),
            avg_speed=_f(p.get("avgSpeed")),
            max_speed=_f(p.get("maxSpeed")),
            avg_energy_power_by_distance=_f(p.get("avgEnergyPowerByDistance")),
            track_points=[dict(x) for x in points
                          if isinstance(x, Mapping)] if isinstance(
                              points, list) else [],
            raw=p,
        )

    @property
    def distance(self) -> Optional[float]:
        """Best available distance: the numeric detail field, else the string."""
        for value in (self.drive_mileage, _f(self.drive_distance_raw)):
            if value is not None:
                return value
        return None

    @property
    def duration_seconds(self) -> Optional[float]:
        """``duration_ms`` divided by 1000 — a convenience, not a fact.

        The server documents ``tripDuration`` as a number and never says
        whether it is seconds or milliseconds, and no capture has settled it.
        ``_duration`` therefore refuses to rescale it, and this property is
        the one place that does anyway. The name says "seconds" because that
        is the unit it produces, not because the wire value was measured to
        be one: read it as ``duration_ms`` scaled, and prefer ``duration_ms``
        when the distinction matters.
        """
        if self.duration_ms is None:
            return None
        return self.duration_ms / 1000.0

    @property
    def assisted_distance(self) -> Optional[float]:
        return self.ad_mileage if self.ad_mileage is not None else _f(
            self.ad_distance_raw)

    @property
    def is_complete(self) -> bool:
        return self.start_ts_ms is not None and self.end_ts_ms is not None


def parse_trip_list(data: Any) -> List[Trip]:
    if isinstance(data, Mapping):
        entries = data.get("list") or data.get("trips") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    return [Trip.from_payload(e) for e in entries if isinstance(e, Mapping)]


@dataclass
class DriveOverview:
    """``driveOverview`` — odometer plus ownership start."""

    vin: str = ""
    total_odometer: Optional[float] = None
    total_ad_mileage: Optional[float] = None
    ownership_start_ts_ms: Optional[int] = None
    #: Which reading produced :attr:`ownership_start_ts_ms` — see :func:`_ms`.
    ownership_start_ts_unit: Optional[TimestampUnit] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "DriveOverview":
        p = _mapping(payload)
        ownership_ts = _ms(p.get("ownershipStartTs"))
        return cls(
            vin=_s(p.get("vin")) or "",
            total_odometer=_f(p.get("totalOdometer")),
            total_ad_mileage=_f(p.get("totalAdMileage")),
            ownership_start_ts_ms=ownership_ts.ms if ownership_ts else None,
            ownership_start_ts_unit=(ownership_ts.unit
                                     if ownership_ts else None),
            raw=p,
        )


# --- charging ---------------------------------------------------------------

@dataclass
class ChargingSnapshot:
    """One ``chargingRecord/latest`` response."""

    is_charging: Optional[bool] = None
    soc: Optional[float] = None
    current: Optional[float] = None
    voltage: Optional[float] = None
    power: Optional[float] = None
    available_remaining_distance: Optional[float] = None
    ts_ms: Optional[int] = None
    #: Which reading produced :attr:`ts_ms` — see :func:`_ms`.
    ts_unit: Optional[TimestampUnit] = None
    time_to_complete_minutes: Optional[int] = None
    soc_curve: List[float] = field(default_factory=list)
    power_curve: List[float] = field(default_factory=list)
    current_curve: List[float] = field(default_factory=list)
    voltage_curve: List[float] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "ChargingSnapshot":
        p = _mapping(payload)
        cur = _section(p.get("currentStatus"))
        proc = _section(p.get("chargeProcess"))
        ts = _ms(cur.get("ts"))

        def curve(key: str) -> List[float]:
            values = proc.get(key)
            if not isinstance(values, list):
                return []
            return [f for f in (_f(v) for v in values) if f is not None]

        return cls(
            is_charging=_b(p.get("isCharging")),
            soc=_f(cur.get("soc")),
            current=_f(cur.get("current")),
            voltage=_f(cur.get("voltage")),
            power=_f(cur.get("power")),
            available_remaining_distance=_f(cur.get("availableRemainingDistance")),
            ts_ms=ts.ms if ts else None,
            ts_unit=ts.unit if ts else None,
            time_to_complete_minutes=_i(p.get("timeToCompleteCharge")),
            soc_curve=curve("soc"),
            power_curve=curve("power"),
            current_curve=curve("current"),
            voltage_curve=curve("voltage"),
            raw=p,
        )

    @property
    def has_curve(self) -> bool:
        return len(self.soc_curve) >= 2


# --- energy -----------------------------------------------------------------

@dataclass
class ConsumptionSlice:
    type: Optional[str] = None
    value: Optional[float] = None

    @classmethod
    def from_payload(cls, payload: Any) -> "ConsumptionSlice":
        p = _mapping(payload)
        return cls(type=_s(p.get("type")), value=_f(p.get("value")))


@dataclass
class EnergyReport:
    """``energyReport/report/day/detail`` — per charging-cycle accounting."""

    total_consumption: Optional[float] = None
    drive_total_consumption: Optional[float] = None
    parking_total_consumption: Optional[float] = None
    recycled_energy: Optional[float] = None
    drive_this_cycle: List[ConsumptionSlice] = field(default_factory=list)
    drive_last_cycle: List[ConsumptionSlice] = field(default_factory=list)
    parking_this_cycle: List[ConsumptionSlice] = field(default_factory=list)
    parking_last_cycle: List[ConsumptionSlice] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "EnergyReport":
        p = _mapping(payload)

        def slices(key: str) -> List[ConsumptionSlice]:
            raw = p.get(key)
            if not isinstance(raw, list):
                return []
            return [ConsumptionSlice.from_payload(x) for x in raw
                    if isinstance(x, Mapping)]

        return cls(
            total_consumption=_f(p.get("totalConsumption")),
            drive_total_consumption=_f(p.get("driveTotalConsumption")),
            parking_total_consumption=_f(p.get("parkingTotalConsumption")),
            recycled_energy=_f(p.get("recycledEnergy")),
            drive_this_cycle=slices("driveConsumptionThisCycle"),
            drive_last_cycle=slices("driveConsumptionLastCycle"),
            parking_this_cycle=slices("parkingConsumptionThisCycle"),
            parking_last_cycle=slices("parkingConsumptionLastCycle"),
            raw=p,
        )


@dataclass
class DriveSection:
    """One row of ``energyReport/report/day/driveSection/list``."""

    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    #: Which reading produced :attr:`start_ms` — see :func:`_ms`.
    start_unit: Optional[TimestampUnit] = None
    #: Which reading produced :attr:`end_ms` — see :func:`_ms`.
    end_unit: Optional[TimestampUnit] = None
    drive_mileage: Optional[float] = None
    drive_energy_consumption: Optional[float] = None
    avg_drive_power: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "DriveSection":
        p = _mapping(payload)
        start_ts = _ms(p.get("startTime"))
        end_ts = _ms(p.get("endTime"))
        return cls(
            start_ms=start_ts.ms if start_ts else None,
            start_unit=start_ts.unit if start_ts else None,
            end_ms=end_ts.ms if end_ts else None,
            end_unit=end_ts.unit if end_ts else None,
            drive_mileage=_f(p.get("driveMileage")),
            drive_energy_consumption=_f(p.get("driveEnergyConsumption")),
            avg_drive_power=_f(p.get("avgDrivePower")),
            raw=p,
        )


def parse_drive_sections(data: Any) -> List[DriveSection]:
    if isinstance(data, Mapping):
        entries = data.get("list") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    return [DriveSection.from_payload(e) for e in entries
            if isinstance(e, Mapping)]


# --- vehicle capabilities ---------------------------------------------------

_CAP_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y", "support", "supported", "enable", "enabled"})
_CAP_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n", "unsupported", "disable", "disabled"})
_CAP_KEY_FIELDS = ("abilityKey", "capability", "code", "key", "name", "id")
_CAP_VAL_FIELDS = ("enable", "enabled", "support", "supported", "isSupport", "value", "status")
_CAP_WRAPPER_KEYS = ("capabilities", "abilities", "list", "items", "data", "result")


def _coerce_capability_flag(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in _CAP_TRUE_STRINGS:
            return True
        if norm in _CAP_FALSE_STRINGS:
            return False
    return None


def _norm_cap_key(key: str) -> str:
    return "".join(ch for ch in str(key).strip().lower() if ch.isalnum())


@dataclass(frozen=True)
class VehicleCapabilities:
    """Resilient capability flag view over ``/biz/v5/vehicle/remoteCapabilities``.

    Official responses vary across vehicle generations and firmware revisions
    (flat ``{key: bool/int}`` maps, wrapped ``{"capabilities": ...}`` /
    ``{"list": ...}`` objects, bare lists of enabled key names, or lists of
    ``{"code"/"abilityKey": ..., "enable"/"support": ...}`` records).
    Parsing tolerates every observed container shape without failing on
    unknown fields, and exposes only normalized boolean flags and sorted key
    names for safe per-vehicle filtering and redacted diagnostics.
    """

    flags: Mapping[str, bool] = field(default_factory=dict)
    raw_keys: Tuple[str, ...] = ()
    raw: Any = field(default=None, repr=False, compare=False)

    @classmethod
    def from_data(cls, payload: Any) -> "VehicleCapabilities":
        """Parse any observed ``remoteCapabilities`` container shape."""
        flags: Dict[str, bool] = {}

        def _ingest(node: Any, depth: int = 0) -> None:
            if node is None or depth > 4:
                return
            if isinstance(node, list):
                for item in node:
                    if isinstance(item, str) and item.strip():
                        flags[item.strip()] = True
                    elif isinstance(item, Mapping):
                        k = None
                        for kf in _CAP_KEY_FIELDS:
                            cand = item.get(kf)
                            if isinstance(cand, str) and cand.strip():
                                k = cand.strip()
                                break
                        if k is not None:
                            val: Optional[bool] = None
                            has_val_field = False
                            for vf in _CAP_VAL_FIELDS:
                                if vf in item:
                                    has_val_field = True
                                    val = _coerce_capability_flag(item[vf])
                                    if val is not None:
                                        break
                            if val is not None:
                                flags[k] = val
                            elif not has_val_field:
                                flags[k] = True
                        else:
                            _ingest(item, depth + 1)
                return
            if isinstance(node, Mapping):
                unwrapped = False
                for wk in _CAP_WRAPPER_KEYS:
                    if wk in node and isinstance(node[wk], (list, Mapping)):
                        _ingest(node[wk], depth + 1)
                        unwrapped = True
                for k, v in node.items():
                    if unwrapped and k in _CAP_WRAPPER_KEYS:
                        continue
                    ks = str(k).strip()
                    if not ks:
                        continue
                    flag = _coerce_capability_flag(v)
                    if flag is not None:
                        flags[ks] = flag
                    elif isinstance(v, Mapping):
                        for vf in _CAP_VAL_FIELDS:
                            if vf in v:
                                nested = _coerce_capability_flag(v[vf])
                                if nested is not None:
                                    flags[ks] = nested
                                    break

        _ingest(payload)
        return cls(
            flags=dict(sorted(flags.items())),
            raw_keys=tuple(sorted(flags.keys())),
            raw=payload,
        )

    def supports(self, key: str) -> Optional[bool]:
        """Return ``True``/``False`` if ``key`` is declared, else ``None``."""
        if key in self.flags:
            return self.flags[key]
        target = _norm_cap_key(key)
        if not target:
            return None
        for k, v in self.flags.items():
            if _norm_cap_key(k) == target:
                return v
        return None

    def enabled_keys(self) -> Tuple[str, ...]:
        return tuple(k for k, v in self.flags.items() if v)

    def disabled_keys(self) -> Tuple[str, ...]:
        return tuple(k for k, v in self.flags.items() if not v)


def parse_capabilities(data: Any) -> VehicleCapabilities:
    """Resilient entry point for ``/biz/v5/vehicle/remoteCapabilities``."""
    return VehicleCapabilities.from_data(data)