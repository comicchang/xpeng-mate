"""Collectors.

Each collector owns one endpoint family and writes through to
:class:`~xpengmate.storage.Database`. They are deliberately thin: the
interesting logic is *when* to call what, not how to parse a response, and the
parsing already lives in :mod:`xpengmate.models`.

Three constraints shape the design, all of them forced by the recovered API
rather than chosen:

**Trips have no cursor.** ``trips/list`` accepts ``vin``, ``startTs``,
``endTs`` and ``fetchSize`` — nothing else. Backfill therefore advances a
timestamp window rather than a page number: fetch a window, take the maximum
``endTs`` seen, move the cursor past it, repeat. The cursor lives in the
``cursors`` table so a restart resumes instead of rescanning.

**Charging history does not exist.** Only ``chargingRecord/latest`` is
exposed. A session that starts and finishes between two polls is gone for good.
Sampling rate is therefore set by the **one** ``--interval`` the daemon sleeps
on: nothing here shortens it while the vehicle reports itself as charging, so
charging and idle are sampled at the same rate and a session shorter than the
interval is missed. Run a short ``--interval`` up front if that matters.
:class:`ChargingCollector` is explicit about the limitation rather than
pretending to offer history.

**Per-mode mileage is the interesting part.** ``adMileage``/``ngpMileage``/
``hngpMileage``/``cngpMileage``/``accLccMileage`` split a trip by which
assistance system was engaged, which is a finer energy-efficiency attribution
than a single total.

**Tyre pressure is not a pollable HTTP value.** On Android it arrives only over
an MQTT push (``MqttTpmsInfo``); no Retrofit interface in the SDK exposes it.
:class:`TireMaintenanceCollector` therefore reaches for the one iOS-only route
that carries the word, with the verb marked ``[INFERENCE]``, keeps every
sub-request independently accounted so a wrong guess costs one row and not a
whole pass, and writes raw payloads to ``poll_log`` because ``storage.py`` has
no table for them yet.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional

from . import endpoints as E
from .errors import (
    BusinessCodeError,
    NotAuthenticatedError,
    ProtocolError,
    XPengMateError,
)
from .http import ApiClient
from .models import (
    ChargingSnapshot,
    DriveOverview,
    EnergyReport,
    Trip,
    Vehicle,
    VehicleState,
    parse_drive_sections,
    parse_trip_list,
    parse_vehicles,
)
from .storage import CURSOR_SCOPE_TRIPS, Database

#: Retained so existing imports keep working. The value is defined in
#: ``storage``, next to the ``cursors`` table it names.
CURSOR_TRIPS = CURSOR_SCOPE_TRIPS


def _date_range(days: int, end: Optional[str] = None) -> List[str]:
    """The last ``days`` dates ending at ``end`` (inclusive), oldest first."""
    last = datetime.strptime(end, "%Y-%m-%d").date() if end \
        else datetime.now(timezone.utc).date()
    return [(last - timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(days - 1, -1, -1)]


def _elapsed_ms(started: float) -> float:
    """Milliseconds since a :func:`time.monotonic` reading.

    A monotonic delta is the only duration that cannot come out negative when
    the wall clock is stepped mid-poll — which is precisely when a negative
    ``duration_ms`` in ``poll_log`` would be least welcome.
    """
    return (time.monotonic() - started) * 1000.0


@dataclass
class CollectorReport:
    """What one collection pass did. Returned rather than logged so the caller
    (CLI, scheduler, test) decides how to present it."""

    vehicles: int = 0
    states: int = 0
    trips_new: int = 0
    trips_updated: int = 0
    trip_details: int = 0
    charging_samples: int = 0
    charging_opened: int = 0
    charging_closed: int = 0
    energy_days: int = 0
    tire_maintenance: int = 0
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        return (f"vehicles={self.vehicles} states={self.states} "
                f"trips(+{self.trips_new}/~{self.trips_updated}) "
                f"details={self.trip_details} "
                f"charging(+{self.charging_opened}/-{self.charging_closed}) "
                f"energy_days={self.energy_days} "
                f"tire_maint={self.tire_maintenance} "
                f"errors={len(self.errors)}")


class VehicleCollector:
    """Reads the account's vehicle list and keeps the local registry current."""

    def __init__(self, client: ApiClient, db: Database):
        self.client = client
        self.db = db

    def refresh(self) -> List[Vehicle]:
        started = time.monotonic()
        try:
            data = self.client.request(E.VEHICLES, body={})
            vehicles = parse_vehicles(data)
        except XPengMateError as exc:
            self.db.log_poll(E.VEHICLES.path, False, code="error", msg=str(exc),
                             duration_ms=(time.monotonic() - started) * 1000)
            raise
        for vehicle in vehicles:
            self.db.upsert_vehicle(vehicle)
        self.db.log_poll(E.VEHICLES.path, True, rows=len(vehicles),
                         duration_ms=(time.monotonic() - started) * 1000)
        return vehicles


class StateCollector:
    """Polls the compact live snapshot.

    This is the real-time backbone: ``total_mileage`` and ``battery_soc`` from
    here are what make an odometer and a charge monitor work without any push
    channel.
    """

    def __init__(self, client: ApiClient, db: Database):
        self.client = client
        self.db = db

    def poll(self, vehicle: Vehicle, observed_at: Optional[float] = None
             ) -> Optional[VehicleState]:
        if not vehicle.vehicle_type_code:
            raise ProtocolError(
                f"vehicle {vehicle.vin} has no vehicleTypeCode; "
                "widget/vehicle/state requires it — refresh the vehicle list")
        started = time.monotonic()
        body = {"vin": vehicle.vin,
                "vehicleTypeCode": vehicle.vehicle_type_code}
        try:
            data = self.client.request(E.WIDGET_VEHICLE_STATE, body=body)
        except XPengMateError as exc:
            self.db.log_poll(E.WIDGET_VEHICLE_STATE.path, False,
                             vin=vehicle.vin, code="error", msg=str(exc),
                             duration_ms=(time.monotonic() - started) * 1000)
            raise
        state = VehicleState.from_payload(data if isinstance(data, dict) else {})
        self.db.add_state(vehicle.vin, state, observed_at)
        self.db.log_poll(E.WIDGET_VEHICLE_STATE.path, True, vin=vehicle.vin,
                         rows=1,
                         duration_ms=(time.monotonic() - started) * 1000)
        return state


class TripCollector:
    """Backfills and refreshes trips via timestamp-window iteration."""

    def __init__(self, client: ApiClient, db: Database,
                 fetch_size: int = 200):
        self.client = client
        self.db = db
        self.fetch_size = fetch_size

    def bootstrap_cursor(self, vehicle: Vehicle,
                         default_start_ms: Optional[int] = None) -> int:
        """Pick where to start scanning: stored cursor, ownership start, or now.

        ``driveOverview`` carries ``ownershipStartTs`` — the moment this account
        began owning the vehicle. That is the correct backfill origin: scanning
        from the epoch would issue thousands of empty requests.
        """
        existing = self.db.get_cursor(CURSOR_TRIPS, vehicle.vin)
        if existing:
            return existing
        start = default_start_ms
        if start is None:
            try:
                data = self.client.request(E.DRIVE_OVERVIEW,
                                           query={"vin": vehicle.vin})
                overview = DriveOverview.from_payload(
                    data if isinstance(data, dict) else {})
                start = overview.ownership_start_ts_ms
                if overview.total_odometer is not None:
                    self.db.upsert_vehicle(Vehicle(
                        vin=overview.vin or vehicle.vin,
                        total_mileage=overview.total_odometer,
                    ))
            except XPengMateError:
                start = None
        now_ms = int(time.time() * 1000)
        cursor = start or (now_ms - 30 * 24 * 3600 * 1000)
        self.db.set_cursor(CURSOR_TRIPS, cursor, vehicle.vin,
                           note="bootstrap")
        return cursor

    def backfill(self, vehicle: Vehicle, since_ms: Optional[int] = None,
                 until_ms: Optional[int] = None,
                 max_windows: int = 64) -> TripCollector:
        """Advance the trip cursor from ``since_ms`` to ``until_ms``.

        Each iteration fetches one window and moves the cursor to one past the
        latest ``endTs`` in it, never past the end of the window that was
        asked for. If a window returns rows but no usable ``endTs``, the
        cursor advances by the whole window — one that crept forward by a
        millisecond per pass would exhaust ``max_windows`` after 64 ms of
        coverage and quietly stop collecting.
        """
        cursor = since_ms if since_ms is not None \
            else self.bootstrap_cursor(vehicle)
        horizon = until_ms if until_ms is not None else int(time.time() * 1000)
        window_ms = 7 * 24 * 3600 * 1000

        for _ in range(max_windows):
            if cursor >= horizon:
                break
            window_end = min(cursor + window_ms, horizon)
            try:
                data = self.client.request(E.TRIPS_LIST, query={
                    "vin": vehicle.vin,
                    "startTs": cursor,
                    "endTs": window_end,
                    "fetchSize": self.fetch_size,
                })
            except BusinessCodeError as exc:
                # A rejected window should not abort the whole backfill; log
                # it and stop advancing rather than spinning on the same error.
                self.db.log_poll(E.TRIPS_LIST.path, False, vin=vehicle.vin,
                                 code=exc.code, msg=exc.msg)
                break
            except NotAuthenticatedError:
                raise
            except XPengMateError as exc:
                self.db.log_poll(E.TRIPS_LIST.path, False, vin=vehicle.vin,
                                 code="error", msg=str(exc))
                break

            trips = parse_trip_list(data)
            if not trips:
                self.db.set_cursor(CURSOR_TRIPS, window_end, vehicle.vin,
                                   note="empty window")
                cursor = window_end
                continue

            newest = cursor
            saw_end_ts = False
            for trip in trips:
                self.db.upsert_trip(vehicle.vin, trip)
                if trip.end_ts_ms and trip.end_ts_ms > newest:
                    newest = trip.end_ts_ms
                    saw_end_ts = True
            if not saw_end_ts:
                # Rows came back but none carried a usable endTs, so the data
                # says nothing about where this window ends. Creeping forward
                # a millisecond would exhaust max_windows after 64 ms of
                # coverage and silently stop the backfill.
                next_cursor = window_end
            else:
                # Only a trip ending inside the window we requested may move
                # the cursor. A row claiming an endTs later than the one we
                # filtered on would otherwise jump the cursor past the horizon
                # and skip every trip in between, with nothing recorded as
                # failed.
                next_cursor = max(min(newest, window_end) + 1, cursor + 1)
            self.db.set_cursor(CURSOR_TRIPS, next_cursor, vehicle.vin,
                               note=f"window {cursor}..{window_end}")
            cursor = next_cursor
        return self

    def fetch_details(self, vehicle: Vehicle, limit: int = 50) -> int:
        """Fill in detail (track points, per-mode mileage) for recent trips."""
        pending = self.db.trips_needing_detail(vehicle.vin, limit)
        fetched = 0
        for row in pending:
            try:
                data = self.client.request(E.TRIP_DETAIL, query={
                    "vin": vehicle.vin,
                    "tripId": row["trip_id"],
                })
            except NotAuthenticatedError:
                raise
            except BusinessCodeError as exc:
                # Same accounting as backfill: the server's code and message go
                # to poll_log, and the pass moves on to the next trip.
                self.db.log_poll(E.TRIP_DETAIL.path, False, vin=vehicle.vin,
                                 code=exc.code, msg=f"{row['trip_id']}: {exc.msg}")
                continue
            except XPengMateError as exc:
                self.db.log_poll(E.TRIP_DETAIL.path, False, vin=vehicle.vin,
                                 code="error", msg=f"{row['trip_id']}: {exc}")
                continue
            trip = Trip.from_payload(data if isinstance(data, dict) else {})
            if trip.trip_id is None:
                trip.trip_id = row["trip_id"]
            self.db.upsert_trip(vehicle.vin, trip, detail=True)
            fetched += 1
        return fetched


DEFAULT_CLOSE_AFTER_IDLE_POLLS = 2
DEFAULT_AUTO_CLOSE_IDLE_SECONDS = 600.0


class ChargingCollector:
    """Tracks charging sessions from the latest-record endpoint.

    **This cannot reconstruct history.** The API exposes only the most recent
    charging record; there is no list endpoint. A session that begins and ends
    between two polls is permanently lost, so the caller's poll interval is the
    real sampling rate of this data.

    An open session is closed automatically when ``force_close=True``, or when
    the vehicle reports ``is_charging=False`` with no positive charging power
    for ``close_after_idle_polls`` consecutive polls (debounce) or for at least
    ``auto_close_idle_seconds``.
    """

    def __init__(self, client: ApiClient, db: Database, *,
                 close_after_idle_polls: int = DEFAULT_CLOSE_AFTER_IDLE_POLLS,
                 auto_close_idle_seconds: float = DEFAULT_AUTO_CLOSE_IDLE_SECONDS):
        self.client = client
        self.db = db
        self.close_after_idle_polls = max(1, int(close_after_idle_polls))
        self.auto_close_idle_seconds = max(0.0, float(auto_close_idle_seconds))
        self._idle_polls: Dict[str, int] = {}
        self._last_charging_at: Dict[str, float] = {}

    def poll(self, vehicle: Vehicle, observed_at: Optional[float] = None,
             force_close: bool = False) -> Optional[ChargingSnapshot]:
        observed = observed_at if observed_at is not None else time.time()
        started = time.monotonic()
        try:
            data = self.client.request(E.LATEST_CHARGING_RECORD,
                                       query={"vin": vehicle.vin})
        except XPengMateError as exc:
            self.db.log_poll(E.LATEST_CHARGING_RECORD.path, False,
                             vin=vehicle.vin, code="error", msg=str(exc),
                             duration_ms=(time.monotonic() - started) * 1000)
            raise
        snapshot = ChargingSnapshot.from_payload(
            data if isinstance(data, dict) else {})
        self.db.log_poll(E.LATEST_CHARGING_RECORD.path, True, vin=vehicle.vin,
                         rows=1,
                         duration_ms=(time.monotonic() - started) * 1000)
        self.db.add_charging_sample(vehicle.vin, snapshot, observed)

        vin = vehicle.vin or ""
        charging = bool(snapshot.is_charging)
        open_row = self.db.open_session(vehicle.vin)

        if charging:
            self._idle_polls.pop(vin, None)
            self._last_charging_at[vin] = observed
            if open_row is None:
                # The collector's own clock, not the server's. ``ts_ms`` is
                # itself a guess whenever ``ts_unit`` says SECONDS_SCALED, and
                # pairing a guessed start with an observed end produces a
                # duration computed across two clocks -- which the schema then
                # reports as seconds. What we can vouch for is when this
                # collector first saw the car charging, so that is what a
                # session starts from. The server's stamp stays in ``raw``.
                self.db.open_charging_session(vehicle.vin, observed,
                                              snapshot.soc)
            else:
                self.db.update_charging_session(
                    open_row["id"], soc=snapshot.soc, power=snapshot.power,
                    minutes_to_complete=snapshot.time_to_complete_minutes,
                    raw=snapshot.raw)
        elif open_row is None:
            self._idle_polls.pop(vin, None)
            self._last_charging_at.pop(vin, None)
        elif force_close:
            self._idle_polls.pop(vin, None)
            self._last_charging_at.pop(vin, None)
            self.db.update_charging_session(
                open_row["id"], soc=snapshot.soc, close=True,
                ended_at=observed, raw=snapshot.raw)
        else:
            has_active_power = snapshot.power is not None and snapshot.power > 0
            if has_active_power:
                self._idle_polls.pop(vin, None)
                self._last_charging_at[vin] = observed
                if snapshot.soc is not None:
                    self.db.update_charging_session(
                        open_row["id"], soc=snapshot.soc, raw=snapshot.raw)
            else:
                idle_count = self._idle_polls.get(vin, 0) + 1
                self._idle_polls[vin] = idle_count
                ref_ts = self._last_charging_at.get(vin)
                if ref_ts is None:
                    ref_ts = open_row["last_seen_at"]
                idle_elapsed = (
                    observed - ref_ts
                    if ref_ts is not None and observed >= ref_ts
                    else 0.0
                )
                if (idle_count >= self.close_after_idle_polls
                        or idle_elapsed >= self.auto_close_idle_seconds):
                    self._idle_polls.pop(vin, None)
                    self._last_charging_at.pop(vin, None)
                    self.db.update_charging_session(
                        open_row["id"], soc=snapshot.soc, close=True,
                        ended_at=observed, raw=snapshot.raw)
                elif snapshot.soc is not None:
                    # Charge may have stopped without the flag flipping yet; a
                    # stable SoC with no power is the tell.
                    self.db.update_charging_session(
                        open_row["id"], soc=snapshot.soc, raw=snapshot.raw)
        return snapshot


class EnergyCollector:
    """Per-day energy reports and drive sections.

    **"No report for that day" and "the request failed" are different answers.**
    A parked car produces no daily report and the endpoint declines the day with
    a business code; a network that is down produces
    :class:`~xpengmate.errors.TransportError` once its retries are spent,
    and an answer this package cannot read produces
    :class:`~xpengmate.errors.ProtocolError`. Only the first is routine.
    Catching :class:`~xpengmate.errors.XPengMateError` for all three leaves a
    pass that collected nothing looking exactly like a car that did nothing: a
    smaller count, no entry in ``errors``, and not one line in ``poll_log``.
    That is the whole pass's evidence, gone.

    So every request is written to ``poll_log`` with the code and message the
    server gave, and only a *hard* failure — transport, or a response this
    package cannot parse — reaches the caller's ``errors``. A hard failure also
    ends the window instead of continuing: the next day would fail the same way
    after spending the same retry budget, and one entry saying why is worth
    more than seven saying the same thing.
    """

    def __init__(self, client: ApiClient, db: Database):
        self.client = client
        self.db = db

    def collect_days(self, vehicle: Vehicle, days: int = 7,
                     end_date: Optional[str] = None,
                     errors: Optional[List[str]] = None) -> int:
        """Store one energy report per day for the last ``days`` days ending at
        ``end_date``. Returns how many days were stored.

        ``errors``, when supplied, receives one entry per hard failure. That is
        how a caller tells a short count caused by a broken request from one
        caused by an idle car. It is optional only so an interactive caller can
        ignore it — the ``poll_log`` row is written either way. Pass
        :attr:`CollectorReport.errors` to have a pass account for itself.
        """
        vin = vehicle.vin or ""
        collected = 0
        for day in _date_range(days, end_date):
            started = time.monotonic()
            try:
                data = self.client.request(E.ENERGY_DAY_DETAIL,
                                           body={"vin": vin, "date": day})
                report = EnergyReport.from_payload(
                    data if isinstance(data, dict) else {})
                self.db.upsert_energy_report(vin, day, report)
                collected += 1
            except NotAuthenticatedError as exc:
                # Logged *and* re-raised: an expired token is not this loop's to
                # absorb, but a pass that stops on it must still leave a trace.
                self.db.log_poll(E.ENERGY_DAY_DETAIL.path, False, vin=vin,
                                 code="error", msg=f"{day}: {exc}",
                                 duration_ms=_elapsed_ms(started))
                raise
            except BusinessCodeError as exc:
                # The server understood the request and declined it, which for a
                # per-day report is how "nothing happened on this day" arrives.
                # Not an error — otherwise a parked car makes every pass look
                # broken — but not invisible either: the raw code and
                # message go to poll_log, because this exception cannot tell us
                # whether the day is empty or the vehicle was refused, and that
                # difference is only recoverable from the log.
                self.db.log_poll(E.ENERGY_DAY_DETAIL.path, False, vin=vin,
                                 code=exc.code, msg=f"{day}: {exc.msg}",
                                 duration_ms=_elapsed_ms(started))
                continue
            except XPengMateError as exc:
                self._fail(E.ENERGY_DAY_DETAIL, vin, day, started, exc, errors)
                break

            if not self._sections(vin, day, errors):
                break
        return collected

    def _sections(self, vin: str, day: str,
                  errors: Optional[List[str]]) -> bool:
        """The drive-section breakdown for a day whose report already landed.

        This is the second request of the pair and a *supplementary* one, so it
        is deliberately not a copy of the day request above: that day's report
        is already stored, so losing this costs the breakdown rather than the
        day, and the loop carries on to the next date. What it does share is
        the accounting, because "the breakdown is missing" is lost data even
        when the total was kept — a decline is recorded in ``poll_log``, and a
        hard failure reaches ``errors`` and stops the window.

        Returns ``False`` when the caller should stop iterating days.
        """
        started = time.monotonic()
        try:
            sections = self.client.request(E.ENERGY_DRIVE_SECTION,
                                           body={"vin": vin, "date": day})
            self.db.replace_drive_sections(vin, day,
                                           parse_drive_sections(sections))
        except NotAuthenticatedError as exc:
            self.db.log_poll(E.ENERGY_DRIVE_SECTION.path, False, vin=vin,
                             code="error", msg=f"{day}: {exc}",
                             duration_ms=_elapsed_ms(started))
            raise
        except BusinessCodeError as exc:
            self.db.log_poll(E.ENERGY_DRIVE_SECTION.path, False, vin=vin,
                             code=exc.code, msg=f"{day}: {exc.msg}",
                             duration_ms=_elapsed_ms(started))
            return True
        except XPengMateError as exc:
            self._fail(E.ENERGY_DRIVE_SECTION, vin, day, started, exc, errors)
            return False
        return True

    def _fail(self, endpoint: E.Endpoint, vin: str, day: str, started: float,
              exc: XPengMateError,
              errors: Optional[List[str]]) -> None:
        """One hard failure: the caller's error, plus a trace either way.

        Both records name the date, because a window of days is the unit of
        work here and "the energy poll failed" would not say which of seven
        requests to go and look at. The ``poll_log`` row is written even when
        nobody passed ``errors``: it is the post-mortem for a pass whose only
        other record is a count.
        """
        self.db.log_poll(endpoint.path, False, vin=vin, code="error",
                         msg=f"{day} {endpoint.name}: {exc}",
                         duration_ms=_elapsed_ms(started))
        if errors is not None:
            errors.append(f"energy {vin} {day} {endpoint.name}: {exc}")


# --- tyre pressure & maintenance --------------------------------------------

#: ``TpmsInfo.PRESSURE_INVALID``（Android ``vehicle/status/TpmsInfo.java:16``）。
#: 命中它表示 TPMS 此刻没有有效读数，**不是** 701 psi，按缺失处理。
TPMS_PRESSURE_INVALID = 701

#: ``ExitFlag``（``vehicle/xpcar/http/bean/ExitFlag.java:9-10``）。
EXIT_FLAG_NOT_EXIT = 0
EXIT_FLAG_EXIT = 1

#: TPMS 的八个字段名。Android ``mqtt/.../MqttTpmsInfo.java:11-41`` 与 iOS
#: ``XPVehicleSDK.TireModel``（cstring 偏移 79193056-79193280）用的是同一套
#: 拼写，所以无论响应是 MQTT 形状还是 HTTP 形状都能按同一组键取。
_TPMS_PRESSURE_KEYS = ("tpms_pressure_fl", "tpms_pressure_fr",
                       "tpms_pressure_rl", "tpms_pressure_rr")


def _tpms_reading(value: Any) -> Optional[float]:
    """One TPMS reading; the invalid sentinel becomes ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        reading = float(value)
    except (TypeError, ValueError):
        return None
    if reading != reading or reading in (float("inf"), float("-inf")):
        return None
    return None if reading == TPMS_PRESSURE_INVALID else reading


def _as_int(value: Any) -> Optional[int]:
    """Best-effort int; ``None`` for anything that is not one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _s_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _tpms_warn(value: Any) -> Optional[int]:
    """One TPMS warning code. ``Warn.INVALID`` (7) means "cannot tell", so it
    is reported as ``None`` rather than as an alarm."""
    code = _as_int(value)
    return None if code == 7 else code


def _tire_object(payload: Any) -> Mapping[str, Any]:
    """Dig the TPMS object out of whichever envelope the endpoint used.

    Three shapes are attested and all three are accepted: the object itself,
    nested under ``tire`` (``CarStatusModel`` 的 CodingKeys，iOS cstring 偏移
    79074652), or nested under ``tpms`` (``MqttInstantCarStatusInfo.java:80``).
    Anything unrecognised yields ``{}``, which parses to a ``TirePressure`` of
    ``None`` fields — a missing reading, never a fabricated one.
    """
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    if not isinstance(payload, Mapping):
        return {}
    for key in ("tire", "tpms", "data", "result"):
        nested = payload.get(key)
        if isinstance(nested, Mapping) and any(k in nested
                                               for k in _TPMS_PRESSURE_KEYS):
            return nested
    return payload


def _compact(payload: Any) -> str:
    """The payload as one compact JSON line, for ``poll_log``."""
    try:
        return json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return repr(payload)


@dataclass
class TirePressure:
    """四条胎压 + 四条告警位。

    单位（psi / kPa / bar）两端 SDK 都没有声明，`models.UNKNOWN_UNIT` 的告诫
    在这里同样成立：任何算术在拿到真机样本之前都不可信。原始 payload 永远
    留在 :attr:`raw` 里，字段名跟服务端一致，任何一次原始响应都能复原。
    """

    pressure_fl: Optional[float] = None
    pressure_fr: Optional[float] = None
    pressure_rl: Optional[float] = None
    pressure_rr: Optional[float] = None
    warn_fl: Optional[int] = None
    warn_fr: Optional[int] = None
    warn_rl: Optional[int] = None
    warn_rr: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def complete(self) -> bool:
        """四条压力都在。四缺一就不能拿来算平均值或报偏低。"""
        return None not in (self.pressure_fl, self.pressure_fr,
                            self.pressure_rl, self.pressure_rr)

    @property
    def warning(self) -> bool:
        """任一条有告警码（``Warn`` 枚举非 0 且非 INVALID）。"""
        return any(codes for codes in (self.warn_fl, self.warn_fr,
                                       self.warn_rl, self.warn_rr)
                   if codes is not None)

    def pressure_dict(self) -> Dict[str, Optional[float]]:
        """The four pressures under the emitted ``tire_*`` key names.

        This is the only mapping from the collector's ``pressure_*``
        attribute spelling to the storage/entity spelling
        (``storage.TIRE_PRESSURE_COLUMNS``, ``mqttpub.STATE_KEYS``,
        ``mqtt_inbound.TIRE_KEYS``). Values stay raw and may be ``None``;
        the unit is [unverified] and no conversion happens here or in
        storage. Storage drops ``None`` corners on write.
        """
        return {
            "tire_fl": self.pressure_fl,
            "tire_fr": self.pressure_fr,
            "tire_rl": self.pressure_rl,
            "tire_rr": self.pressure_rr,
        }

    @classmethod
    def from_payload(cls, payload: Any) -> "TirePressure":
        p = _tire_object(payload)
        return cls(
            pressure_fl=_tpms_reading(p.get("tpms_pressure_fl")),
            pressure_fr=_tpms_reading(p.get("tpms_pressure_fr")),
            pressure_rl=_tpms_reading(p.get("tpms_pressure_rl")),
            pressure_rr=_tpms_reading(p.get("tpms_pressure_rr")),
            warn_fl=_tpms_warn(p.get("tpms_pressure_fl_warn")),
            warn_fr=_tpms_warn(p.get("tpms_pressure_fr_warn")),
            warn_rl=_tpms_warn(p.get("tpms_pressure_rl_warn")),
            warn_rr=_tpms_warn(p.get("tpms_pressure_rr_warn")),
            raw=dict(p),
        )


@dataclass
class ServiceBayStatus:
    """进厂/离厂状态。

    字段名照抄 ``VehicleRepairStatus``
    （``vehicle/xpcar/http/bean/VehicleRepairStatus.java:25-31``，Gson 按字段名
    映射）。注意它的无参构造函数把 ``exitFlag`` 置 0（NOT_EXIT），所以**空
    响应看起来像"人还在厂里"**——判断是否真的进厂要看 ``entry_time``。
    """

    entry_time: Optional[int] = None
    exit_flag: Optional[int] = None
    exit_time: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def exited(self) -> Optional[bool]:
        """``exitFlag`` 翻译成布尔：``1``=EXIT，``0``=NOT_EXIT，服务端没给则
        ``None``。不猜。"""
        if self.exit_flag == EXIT_FLAG_EXIT:
            return True
        if self.exit_flag == EXIT_FLAG_NOT_EXIT:
            return False
        return None

    @classmethod
    def from_payload(cls, payload: Any) -> "ServiceBayStatus":
        p = dict(payload) if isinstance(payload, Mapping) else {}
        return cls(
            entry_time=_as_int(p.get("entryTime")),
            exit_flag=_as_int(p.get("exitFlag")),
            exit_time=_as_int(p.get("exitTime")),
            raw=p,
        )


@dataclass
class RepairOrder:
    """维修工单（``RepairInfo``）。

    字段照抄 ``com.xiaopeng.common.car.carshow.model.RepairInfo.java:7-16`` 及其
    内部类 ``Process``（同文件 :18-23）。Gson 按字段名映射，所以 JSON 键就是这些
    驼峰名。``process`` 没有时 ``is_repairing`` 等一律留 ``None``。
    """

    sa_name: Optional[str] = None
    sa_tel: Optional[str] = None
    pre_get_date: Optional[str] = None
    repair_order_url: Optional[str] = None
    around_order_url: Optional[str] = None
    is_auth: Optional[bool] = None
    is_repair_sign: Optional[int] = None
    is_assign: Optional[int] = None
    is_append: Optional[int] = None
    is_repairing: Optional[int] = None
    is_finish: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: Any) -> "RepairOrder":
        p = dict(payload) if isinstance(payload, Mapping) else {}
        proc = p.get("process")
        proc = proc if isinstance(proc, Mapping) else {}
        auth = p.get("isAuth")
        return cls(
            sa_name=_s_or_none(p.get("saName")),
            sa_tel=_s_or_none(p.get("saTel")),
            pre_get_date=_s_or_none(p.get("preGetDate")),
            repair_order_url=_s_or_none(p.get("repairOrderUrl")),
            around_order_url=_s_or_none(p.get("aroundOrderUrl")),
            is_auth=auth if isinstance(auth, bool) else None,
            is_repair_sign=_as_int(p.get("isRepairSign")),
            is_assign=_as_int(proc.get("isAssign")),
            is_append=_as_int(p.get("isAppend") or proc.get("isAppend")),
            is_repairing=_as_int(proc.get("isRepairing")),
            is_finish=_as_int(proc.get("isFinish")),
            raw=p,
        )


@dataclass
class TireMaintenanceSnapshot:
    """一台车一趟采集拿到的全部胎压/保养数据。"""

    vin: str
    tire: Optional[TirePressure] = None
    vehicle_status_tire: Optional[TirePressure] = None
    bay: Optional[ServiceBayStatus] = None
    mona_repair_mode: Optional[ServiceBayStatus] = None
    order: Optional[RepairOrder] = None
    remote_start_auth: Optional[bool] = None
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        readings = ("FL/FR/RL/RR"
                    if self.tire and self.tire.complete else "-")
        return (f"vin={self.vin} tire={readings} "
                f"bay={self.bay.exit_flag if self.bay else '-'} "
                f"order={self.order.sa_name if self.order else '-'} "
                f"errors={len(self.errors)}")


class TireMaintenanceCollector:
    """胎压与保养。

    **胎压落库（本轮打通），保养不落。** ``poll`` 把解析出的四条胎压经
    :meth:`Database.add_tire_reading` 写进 ``vehicle_states`` 的
    ``tire_fl/fr/rl/rr`` + ``tire_updated_at`` 列（storage 规则 6：加在既有
    快照表上的可空列，而非独立时间序列表；单位 [unverified]，原值存、不换算）。
    取值优先级：``TIRE_DATA`` 的 ``snapshot.tire``，它全缺时退到
    ``MONA_VEHICLE_STATUS`` 的 ``snapshot.vehicle_status_tire``；两边都无读数
    则不写。每个响应的原始 JSON 仍记进 ``poll_log.msg``。保养/工单部分
    （``bay``/``order`` 等）仍无业务表，只作返回值。

    **HTTP 动词仍 unverified、CLI 仍不可达。** ``TIRE_DATA`` /
    ``MONA_VEHICLE_STATUS`` 的路径可信但动词是推断（见 endpoints.py），所以
    ``Collector.run_once(poll_tire_maintenance=...)`` 保持默认关、且没有任何
    CLI flag 能打开它（见 ``run_once`` docstring）——本轮落库路径主要服务
    MQTT 订阅回填（``mqtt_inbound`` 的 tire dict 经 cli 写入同一组列），HTTP
    采集只在库调用方显式开启时落库，直至动词核定。
    **端点可信度分两档**，因此每个子请求独立记账、一条路径猜错不会让整趟归零：

    * 已确认（Android 有 ``@GET``/``@POST`` 注解）：``MAINTAIN_STATUS``、
      ``REPAIR_MODE_INFO``、``REPAIR_START_AUTH``。
    * 仅路径可信、动词是推断（见 endpoints.py 的注释）：``TIRE_DATA``、
      ``MONA_VEHICLE_STATUS``、``MONA_REPAIR_MODE``。后者证据最弱且与
      ``MAINTAIN_STATUS`` 语义重复，所以默认不请求，要用显式传
      ``mona_repair_mode=True``。

    **不是每台车都有胎压。** Android ``SoftwareConfig.java:279`` 的
    ``TIRE_PRESSURE`` 能力位决定这台车是否上报 TPMS；没有该能力时
    ``TIRE_DATA`` 大概率回业务错误，属于预期内的"这台车没这个功能"。
    """

    def __init__(self, client: ApiClient, db: Database):
        self.client = client
        self.db = db

    def _fetch(self, endpoint: E.Endpoint, vin: str,
               snapshot: TireMaintenanceSnapshot, *,
               query: Optional[Mapping[str, Any]] = None,
               body: Any = None) -> Any:
        """One endpoint call. Raw payload goes to ``poll_log``; failures land
        in ``snapshot.errors`` instead of propagating, so a wrong guess about
        one path cannot abort the rest. Auth failures still propagate."""
        started = time.monotonic()
        try:
            data = self.client.request(endpoint, query=query, body=body)
        except NotAuthenticatedError as exc:
            self.db.log_poll(endpoint.path, False, vin=vin, code="error",
                             msg=str(exc),
                             duration_ms=(time.monotonic() - started) * 1000)
            raise
        except XPengMateError as exc:
            snapshot.errors.append(f"{endpoint.name}: {exc}")
            self.db.log_poll(endpoint.path, False, vin=vin, code="error",
                             msg=str(exc),
                             duration_ms=(time.monotonic() - started) * 1000)
            return None
        self.db.log_poll(endpoint.path, True, vin=vin, rows=1,
                         msg=_compact(data),
                         duration_ms=(time.monotonic() - started) * 1000)
        return data

    def poll(self, vehicle: Vehicle, *,
             mona_repair_mode: bool = False) -> TireMaintenanceSnapshot:
        vin = vehicle.vin or ""
        snapshot = TireMaintenanceSnapshot(vin=vin)

        data = self._fetch(E.TIRE_DATA, vin, snapshot, query={"vin": vin})
        if data is not None:
            snapshot.tire = TirePressure.from_payload(data)

        data = self._fetch(E.MONA_VEHICLE_STATUS, vin, snapshot,
                           query={"vin": vin})
        if data is not None:
            snapshot.vehicle_status_tire = TirePressure.from_payload(data)

        data = self._fetch(E.MAINTAIN_STATUS, vin, snapshot,
                           query={"vin": vin})
        if data is not None:
            snapshot.bay = ServiceBayStatus.from_payload(data)

        data = self._fetch(E.REPAIR_MODE_INFO, vin, snapshot,
                           body={"vin": vin})
        if data is not None:
            snapshot.order = RepairOrder.from_payload(data)

        data = self._fetch(E.REPAIR_START_AUTH, vin, snapshot,
                           query={"vin": vin})
        if data is not None and isinstance(data, bool):
            snapshot.remote_start_auth = data

        if mona_repair_mode:
            data = self._fetch(E.MONA_REPAIR_MODE, vin, snapshot,
                               query={"vin": vin})
            if data is not None:
                snapshot.mona_repair_mode = ServiceBayStatus.from_payload(data)

        # Persist tire pressures [unverified unit] to vehicle_states
        # (storage rule 6). Primary source is TIRE_DATA; fall back to the
        # vehicle-status envelope only when the primary carries no reading
        # at all. All-None readings write nothing (add_tire_reading no-ops).
        tire = snapshot.tire
        if tire is None or not any(v is not None
                                   for v in tire.pressure_dict().values()):
            tire = snapshot.vehicle_status_tire
        if tire is not None:
            self.db.add_tire_reading(vin, tire.pressure_dict())

        return snapshot


class Collector:
    """One full pass over every vehicle."""

    def __init__(self, client: ApiClient, db: Database,
                 fetch_size: int = 200):
        self.client = client
        self.db = db
        self.vehicles = VehicleCollector(client, db)
        self.states = StateCollector(client, db)
        self.trips = TripCollector(client, db, fetch_size)
        self.charging = ChargingCollector(client, db)
        self.energy = EnergyCollector(client, db)
        self.tire_maintenance = TireMaintenanceCollector(client, db)

    def run_once(self, *, poll_state: bool = True,
                 poll_charging: bool = True,
                 backfill_trips: bool = True,
                 energy_days: int = 0,
                 poll_tire_maintenance: bool = False) -> CollectorReport:
        """A single collection pass.

        Each vehicle is handled independently: one vehicle's failure is
        recorded and the loop continues, because a shared account routinely
        includes a vehicle the caller has no access to.

        ``poll_tire_maintenance`` is **off by default and unreachable from the
        CLI**: it costs five extra requests per vehicle per pass, and two of the
        five rest on a path whose HTTP verb could not be recovered statically
        (see ``endpoints.py``). No command registers a flag for it — ``collect``
        and ``daemon`` both call this method without naming the argument, so it
        stays ``False`` on every CLI run and only a library caller passing it
        directly can turn it on. Do not add a flag on the strength of this
        paragraph; a flag would make the cost real for every user. When a caller
        does enable it, decide whether the poll interval is worth it — tyre
        pressure changes on the order of days, not seconds.
        """
        report = CollectorReport()
        vehicles = self.vehicles.refresh()
        report.vehicles = len(vehicles)

        for vehicle in vehicles:
            if not vehicle.vin:
                continue
            if poll_state:
                try:
                    if self.states.poll(vehicle) is not None:
                        report.states += 1
                except (NotAuthenticatedError,):
                    raise
                except XPengMateError as exc:
                    report.errors.append(f"state {vehicle.vin}: {exc}")

            if backfill_trips:
                try:
                    before = self.db.trip_count(vehicle.vin)
                    self.trips.backfill(vehicle)
                    after = self.db.trip_count(vehicle.vin)
                    if after > before:
                        report.trips_new += after - before
                    report.trip_details += self.trips.fetch_details(vehicle)
                except NotAuthenticatedError:
                    raise
                except XPengMateError as exc:
                    report.errors.append(f"trips {vehicle.vin}: {exc}")

            if poll_charging:
                try:
                    had_open = self.db.open_session(vehicle.vin) is not None
                    self.charging.poll(vehicle)
                    has_open = self.db.open_session(vehicle.vin) is not None
                    report.charging_samples += 1
                    if not had_open and has_open:
                        report.charging_opened += 1
                    elif had_open and not has_open:
                        report.charging_closed += 1
                except NotAuthenticatedError:
                    raise
                except XPengMateError as exc:
                    report.errors.append(f"charging {vehicle.vin}: {exc}")

            if energy_days:
                try:
                    # `errors` is passed through so the collector's own hard
                    # failures land in the pass report; the count it returns
                    # alone cannot distinguish a broken network from an idle car.
                    report.energy_days += self.energy.collect_days(
                        vehicle, days=energy_days, errors=report.errors)
                except NotAuthenticatedError:
                    raise
                except XPengMateError as exc:
                    report.errors.append(f"energy {vehicle.vin}: {exc}")

            if poll_tire_maintenance:
                try:
                    snapshot = self.tire_maintenance.poll(vehicle)
                    report.tire_maintenance += 1
                    report.errors.extend(
                        f"tire {vehicle.vin}: {e}" for e in snapshot.errors)
                except NotAuthenticatedError:
                    raise
                except XPengMateError as exc:
                    report.errors.append(f"tire {vehicle.vin}: {exc}")

        return report