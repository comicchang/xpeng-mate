"""Xpeng vehicle API client (protocol-level, transport-injected).

This module provides an offline-capable client that delegates actual
network I/O to an injected ``RequestTransport``.  When no transport is
provided, every request raises ``NoVerifiedTransportError`` (a ``RuntimeError``)
immediately — there is no fallback to aiohttp or any other network library.

All routes in ``ROUTES`` are provisional: they have NOT been verified
against the live XPeng API.  They MUST NOT be treated as confirmed
endpoints.
"""

from __future__ import annotations

import asyncio
import logging
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from .car_link import EXPECT_TARGET, CarLink, CommandResult
from .control_gate import ControlGate
from .models import TokenStore, VehicleStatus, XPengAPIError
from .status_merge import merge_status
from .transport import (
    NoVerifiedTransportError,
    RequestTransport,
    _cabin_temp,
    _cabin_temp_float,
    _nonneg_float,
    _nonneg_int,
    _strict_bool_01,
    extract_raw_telemetry,
)

_LOGGER = logging.getLogger(__name__)

# Response envelope constant
CODE_OK = 200

# ---------------------------------------------------------------------------
# Route registry: all entries are provisional (not wire-verified)
# ---------------------------------------------------------------------------
# Each route: (method, path, body_kind)
# body_kind: "json" | "none"
# status="provisional" means: not confirmed against a real server response.
# Do NOT treat as a real API.

ROUTES: dict[str, tuple[str, str, str]] = {
    # Vehicle status
    "vehicle_status": ("POST", "/xp-cs-app-boot/app/vehicle/status", "json"),
    # Vehicle control commands
    "lock": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "unlock": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "find_vehicle": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "whistle": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "double_flash": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "open_trunk": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "close_trunk": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    "start_vehicle": ("POST", "/xp-cs-app-boot/app/vehicle/control", "json"),
    # Climate
    "climate_on": ("POST", "/xp-cs-app-boot/app/vehicle/climate/start", "json"),
    "climate_off": ("POST", "/xp-cs-app-boot/app/vehicle/climate/stop", "json"),
    "set_temperature": ("POST", "/xp-cs-app-boot/app/vehicle/climate/temperature", "json"),
    # Charge
    "start_charging": ("POST", "/xp-cs-app-boot/app/vehicle/charge/start", "none"),
    "stop_charging": ("POST", "/xp-cs-app-boot/app/vehicle/charge/stop", "none"),
}

# Command name mapping for _send_command
_COMMAND_MAP: dict[str, str] = {
    "CAR_LOCK": "lock",
    "CAR_UNLOCK": "unlock",
    "CAR_FIND_VEHICLE": "find_vehicle",
    "CAR_FIND_HORN": "whistle",
    "CAR_FIND_DIRECTION_LAMP": "double_flash",
    "CAR_OPEN_TRUNK": "open_trunk",
    "CAR_CLOSE_TRUNK": "close_trunk",
    "CAR_START": "start_vehicle",
}

#: Value-direction confirmation per mutating route (mirrors core
#: ``car_commands.confirm_expect``): model confirm field -> expected
#: value in model semantics (``lockStatus=1`` normalises to
#: ``is_locked=True`` etc.).  ``set_temperature`` keeps the
#: ``EXPECT_TARGET`` sentinel until ``async_set_temperature``
#: resolves it to the concrete target via ``begin(expected=...)``.
#: Routes absent here confirm on any first receipt (empty table):
#: only "a receipt was seen", never "the action happened".
_CONFIRM_FIELDS: dict[str, dict[str, object]] = {
    "lock": {"is_locked": True},
    "unlock": {"is_locked": False},
    "climate_on": {"is_climate_on": True},
    "climate_off": {"is_climate_on": False},
    "set_temperature": {"climate_temp": EXPECT_TARGET},
    "start_charging": {"is_charging": True},
    "stop_charging": {"is_charging": False},
}


class XPengClient:
    """Async XPeng API client with dependency-injected transport.

    Parameters
    ----------
    session : Any
        Accepted for backward compatibility but NOT used for network I/O.
        Network access goes through *transport*.
    data_dir : str | Path
        Directory containing extracted device data (tokens, certs).
    scan_interval : int
    transport : RequestTransport | None
        If ``None``, every ``_request`` call raises ``NoVerifiedTransportError``.
    gate : ControlGate | None
        Per-command release gate consulted before every mutating
        send.  ``None`` (the default) builds
        :meth:`ControlGate.from_env` (``XPENG_CONTROL_ENABLED`` /
        ``XPENG_CONTROL_ALLOW``): control stays disabled unless each
        command is individually released.
    """

    def __init__(
        self,
        session: Any,
        data_dir: str | Path,
        *,
        scan_interval: int = 60,
        transport: RequestTransport | None = None,
        gate: ControlGate | None = None,
        require_tokens: bool = True,
    ) -> None:
        self._session = session  # retained for interface compat, unused
        self._data_dir = Path(data_dir)
        self._scan_interval = scan_interval
        self._transport = transport
        self._gate = gate if gate is not None else ControlGate.from_env()
        self._require_tokens = require_tokens
        self._tokens = TokenStore()
        self._vehicle_status = VehicleStatus()
        self._car_link = CarLink()
        self._client_cert_path: str | None = None
        self._ca_cert_path: str | None = None

    # ------------------------------------------------------------------
    # Initialisation helpers
    # ------------------------------------------------------------------

    async def async_setup(self) -> bool:
        """Load tokens and certs from data_dir. Returns True on success."""
        await asyncio.get_running_loop().run_in_executor(None, self._load_tokens)
        await asyncio.get_running_loop().run_in_executor(None, self._load_certs)
        if self._require_tokens and not self._tokens.access_token:
            _LOGGER.error("No access_token found in %s", self._data_dir)
            return False
        return True

    def _load_tokens(self) -> None:
        """Parse plain-text SharedPreferences XML files for token data.

        Only plain-text XML is handled.  EncryptedSharedPreferences,
        MMKV, and TEE/Keystore blobs are silently skipped — they require
        device-specific decryption not available here.
        """
        prefs_dir = self._data_dir / "shared_prefs"
        if not prefs_dir.is_dir():
            _LOGGER.warning("shared_prefs dir not found: %s", prefs_dir)
            return

        token_keys = {
            "ACCESS_TOKEN": "access_token",
            "REFRESHTOKEN": "refresh_token",
            "UID": "uid",
            "PTOKEN": "ptoken",
            "SP_KEY_UTDID": "device_id",
            "KEY_DEVICEID": "device_id",
            "DEVICE_TOKEN": "device_id",
        }

        for xml_file in prefs_dir.glob("*.xml"):
            try:
                tree = ET.parse(xml_file)
                root = tree.getroot()
            except ET.ParseError as exc:
                _LOGGER.warning("XML parse error in %s: %s", xml_file, exc)
                continue
            except OSError as exc:
                _LOGGER.warning("Cannot read %s: %s", xml_file, exc)
                continue

            for elem in root:
                name = elem.get("name", "")
                if name in token_keys:
                    attr = token_keys[name]
                    value = elem.text or ""
                    setattr(self._tokens, attr, value)
                    _LOGGER.debug("Loaded %s from %s", attr, xml_file.name)

    def _load_certs(self) -> None:
        """Locate mTLS client cert and CA chain paths.

        This only records discovered paths.  A ``.bks`` file is NOT
        treated as usable PEM — real mTLS requires an explicit
        ``ssl.SSLContext`` with verified password and material, which
        is not implemented here (blocked on cert extraction research).
        """
        for candidate in self._data_dir.rglob("client*.bks"):
            self._client_cert_path = str(candidate)
            _LOGGER.info(
                "Found client cert path: %s (BKS format — not usable as PEM; "
                "real mTLS requires explicit ssl.SSLContext + verified password)",
                candidate,
            )
            break
        for candidate in self._data_dir.rglob("ca-chain.crt"):
            self._ca_cert_path = str(candidate)
            _LOGGER.debug("Found CA cert path: %s", candidate)
            break

    # ------------------------------------------------------------------
    # Transport plumbing
    # ------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_data: dict | None = None,
        params: dict | None = None,
        mutating: bool = False,
    ) -> dict:
        """Send an API request via the injected transport.

        Raises ``NoVerifiedTransportError`` immediately when no verified transport
        has been injected — there is no aiohttp fallback.

        ``mutating=True`` marks a state-changing request.  An offline
        preview envelope (``sendable=False``) is not a real change, so it
        raises ``HomeAssistantError`` rather than reporting success.
        A missing ``sendable`` key is treated the same way (fail-closed):
        only an explicit ``sendable=True`` counts as sent.
        """
        if self._transport is None:
            raise NoVerifiedTransportError(
                "verified transport is required; network access is disabled"
            )
        result = await self._transport.request(
            method,
            path,
            json_data=json_data,
            params=params,
        )
        if mutating and result.get("sendable") is not True:
            raise HomeAssistantError("离线预览，未发送")
        # Validate response envelope when present; OfflineTransport
        # previews carry no "code" key and pass through untouched.
        if "code" in result:
            code = result["code"]
            if code != CODE_OK:
                raise XPengAPIError(code, result.get("msg", "unknown"))
        return dict(result)

    # ------------------------------------------------------------------
    # Vehicle status polling
    # ------------------------------------------------------------------

    @property
    def vehicle_status(self) -> VehicleStatus:
        return self._vehicle_status

    @property
    def control_gate(self) -> ControlGate:
        """Per-command release gate consulted before every send."""
        return self._gate

    async def async_update(self) -> VehicleStatus:
        """Poll vehicle status and return aggregated state.

        An API error envelope raises ``UpdateFailed`` so the coordinator marks
        the entities unavailable instead of presenting stale values.  With no
        verified transport the poll degrades quietly and returns the current
        status unchanged (initially all-unknown).  Any other ``RuntimeError``
        propagates.
        """
        expired = self._car_link.poll_timeouts()
        if expired:
            _LOGGER.warning(
                "Expired %d unconfirmed command(s): %s",
                len(expired),
                [outcome.msg_id for outcome in expired],
            )
        try:
            _method, path, _body_kind = ROUTES["vehicle_status"]
            data = await self._request(
                "POST",
                path,
                json_data={"uid": self._tokens.uid},
            )
            prev_raw = self._vehicle_status.raw
            if prev_raw:
                data = merge_status(prev_raw, data)
            self._vehicle_status = self._parse_status(data)
        except XPengAPIError as exc:
            raise UpdateFailed(str(exc)) from exc
        except NoVerifiedTransportError:
            _LOGGER.warning("Status update skipped: no verified transport")
        return self._vehicle_status

    def _parse_status(self, data: dict) -> VehicleStatus:
        """Parse the vehicle status response into VehicleStatus."""
        vs = VehicleStatus(raw=data, last_update=time.time())

        # Battery & range — explicit key-membership so 0 is honoured
        vs.battery_level = (
            data["batteryLevel"] if "batteryLevel" in data else data.get("soc")
        )
        vs.range_km = (
            data["remainRange"] if "remainRange" in data else data.get("range")
        )

        # Charge status — explicit key-membership so 0 (idle) is honoured
        charge_state = (
            data["chargeStatus"]
            if "chargeStatus" in data
            else data.get("chargeState")
        )
        if isinstance(charge_state, int):
            _CHARGE_MAP = {0: "idle", 1: "charging", 2: "complete", 3: "error"}
            vs.charge_status = _CHARGE_MAP.get(charge_state, str(charge_state))
        else:
            vs.charge_status = str(charge_state) if charge_state is not None else None
        # None = field not reported (unknown); a reported value maps to a bool.
        vs.is_charging = (
            None if charge_state is None else vs.charge_status == "charging"
        )
        plug_status = data.get("plugStatus")
        vs.is_plugged_in = (
            None if plug_status is None else plug_status in (1, True, "plugged")
        )

        # Lock state — explicit key-membership so 0 (unlocked) is honoured
        lock_state = (
            data["lockStatus"]
            if "lockStatus" in data
            else data.get("doorLockStatus")
        )
        if lock_state is not None:
            vs.is_locked = lock_state in (1, True, "locked")

        # Climate — explicit key-membership so 0 (off) is honoured
        ac_status = (
            data["acStatus"]
            if "acStatus" in data
            else data.get("airConditionStatus")
        )
        vs.is_climate_on = (
            None if ac_status is None else ac_status in (1, True, "on")
        )
        vs.climate_temp = (
            data["acTemperature"]
            if "acTemperature" in data
            else data.get("targetTemp")
        )

        # Tire pressure — unverified: unit/verb unknown, values carried raw.
        # Prefer the agreed tire_fl/fr/rl/rr keys (mqtt_inbound convention);
        # fall back to tpms_pressure_* (collectors.py TirePressure keys).
        # Explicit key-membership so a reported 0 is honoured, absence is None.
        vs.tire_fl = (
            data["tire_fl"] if "tire_fl" in data else data.get("tpms_pressure_fl")
        )
        vs.tire_fr = (
            data["tire_fr"] if "tire_fr" in data else data.get("tpms_pressure_fr")
        )
        vs.tire_rl = (
            data["tire_rl"] if "tire_rl" in data else data.get("tpms_pressure_rl")
        )
        vs.tire_rr = (
            data["tire_rr"] if "tire_rr" in data else data.get("tpms_pressure_rr")
        )

        # Location — explicit key-membership so 0.0 is honoured
        vs.latitude = (
            data["latitude"] if "latitude" in data else data.get("lat")
        )
        vs.longitude = (
            data["longitude"]
            if "longitude" in data
            else (data["lng"] if "lng" in data else data.get("lon"))
        )
        vs.gcj02_latitude = data.get("gcj02_latitude")
        vs.gcj02_longitude = data.get("gcj02_longitude")

        # Extended telemetry — accept flat keys from SqliteBridgeTransport or
        # nested raw st=19 payload; strictly fail-closed on unknown / -1.
        raw_telemetry = extract_raw_telemetry(data)

        def _num_field(key: str, parser: Any) -> Any:
            if key in data:
                return parser(data[key])
            return raw_telemetry.get(key)

        def _bool_field(key: str) -> bool | None:
            if key in data:
                val = data[key]
                if isinstance(val, bool):
                    return val
                return _strict_bool_01(val)
            val = raw_telemetry.get(key)
            return val if isinstance(val, bool) else None

        vs.total_mileage = _num_field("total_mileage", _nonneg_float)
        vs.cabin_temp = _num_field("cabin_temp", _cabin_temp_float)
        vs.charge_power_kw = _num_field("charge_power_kw", _nonneg_float)
        vs.charge_voltage = _num_field("charge_voltage", _nonneg_float)
        vs.charge_current = _num_field("charge_current", _nonneg_float)
        vs.charge_minutes_remaining = _num_field("charge_minutes_remaining", _nonneg_int)
        vs.trunk_open = _bool_field("trunk_open")
        vs.doors_open = _bool_field("doors_open")
        vs.windows_open = _bool_field("windows_open")
        vs.sentry_mode = _bool_field("sentry_mode")

        return vs

    # ------------------------------------------------------------------
    # Vehicle control commands
    # ------------------------------------------------------------------
    async def _tracked_mutating(
        self,
        route_key: str,
        method: str,
        path: str,
        body: dict | None,
        *,
        expected: dict[str, Any] | None = None,
    ) -> dict:
        """Send a mutating request only as a confirmed command.

        The release gate is consulted first: ``gate.check(route_key)``
        runs before any pending registration or transport call, so a
        refused command leaves nothing pending and sends nothing.
        ``PermissionError`` propagates unchanged — by existing HA
        convention in this component the entity/service handlers do
        not catch-and-convert client errors (no ``try``/``except``
        wrappers, no ``ServiceValidationError`` conversion), so the
        refusal surfaces to the caller exactly as raised; only
        confirmation failures are reported as ``HomeAssistantError``.

        Registers the command as pending before sending, with the
        route's value-direction expectations from
        :data:`_CONFIRM_FIELDS` (``expected=`` overrides per field,
        e.g. resolving ``set_temperature``'s ``EXPECT_TARGET``
        sentinel to the concrete target).  Any exception from
        ``_request`` fails the pending entry and propagates
        unchanged (offline-preview refusal included).  A response
        carrying a different ``msg_id``/``msgId`` than the generated
        id re-registers under the server id.  The response is fed
        as the receipt: only a ``SUCCESS`` outcome (confirm fields
        present *with their expected values*, or empty confirm set)
        returns the response dict; a still-pending command is
        terminated ``UNCONFIRMED`` via :meth:`CarLink.expire` and
        raises ``HomeAssistantError`` instead of reporting success.
        """
        self._gate.check(route_key)
        confirm_expect = dict(_CONFIRM_FIELDS.get(route_key, {}))
        if expected:
            confirm_expect.update(expected)
        confirm_fields = tuple(confirm_expect)
        pending_id = self._car_link.begin(
            route_key, confirm_fields=confirm_fields,
            expected=confirm_expect or None,
        )
        try:
            if body is None:
                response = await self._request(method, path, mutating=True)
            else:
                response = await self._request(
                    method, path, json_data=body, mutating=True
                )
        except BaseException:
            self._car_link.fail(pending_id)
            raise
        resp_id = response.get("msg_id", response.get("msgId"))
        if resp_id is not None and str(resp_id) != pending_id:
            self._car_link.fail(pending_id)
            pending_id = self._car_link.begin(
                route_key, msg_id=str(resp_id),
                confirm_fields=confirm_fields,
                expected=confirm_expect or None,
            )
        outcome = self._car_link.on_receipt(pending_id, response)
        if outcome is not None and outcome.result is CommandResult.SUCCESS:
            return response
        self._car_link.expire(pending_id)
        raise HomeAssistantError(
            f"Command {route_key} unconfirmed: "
            f"confirming fields {list(confirm_fields)} not reported "
            f"with expected values"
        )

    async def _send_command(self, command: str, params: dict | None = None) -> dict:
        """Send a vehicle control command via the route registry.

        All routes are provisional and NOT wire-verified.  Do NOT treat as real API.
        """
        route_key = _COMMAND_MAP.get(command)
        if route_key is None:
            raise ValueError(f"Unknown command: {command}")
        _method, path, _body_kind = ROUTES[route_key]
        body: dict[str, Any] = {"command": command}
        if params:
            body.update(params)
        return await self._tracked_mutating(route_key, "POST", path, body)

    async def async_lock(self) -> dict:
        """Lock the vehicle."""
        return await self._send_command("CAR_LOCK")

    async def async_unlock(self) -> dict:
        """Unlock the vehicle."""
        return await self._send_command("CAR_UNLOCK")

    async def async_find_vehicle(self) -> dict:
        """Flash lights + honk to locate vehicle."""
        return await self._send_command("CAR_FIND_VEHICLE")

    async def async_whistle(self) -> dict:
        """Honk the horn."""
        return await self._send_command("CAR_FIND_HORN")

    async def async_double_flash(self) -> dict:
        """Flash hazard lights."""
        return await self._send_command("CAR_FIND_DIRECTION_LAMP")

    async def async_open_trunk(self) -> dict:
        """Open the trunk."""
        return await self._send_command("CAR_OPEN_TRUNK")

    async def async_close_trunk(self) -> dict:
        """Close the trunk."""
        return await self._send_command("CAR_CLOSE_TRUNK")

    async def async_start_vehicle(self) -> dict:
        """Remote start the vehicle."""
        return await self._send_command("CAR_START")

    # ------------------------------------------------------------------
    # Climate control
    # ------------------------------------------------------------------

    async def async_climate_on(self, temperature: float = 24.0) -> dict:
        """Turn on AC and set target temperature."""
        _method, path, _body_kind = ROUTES["climate_on"]
        return await self._tracked_mutating("climate_on", "POST", path, {"temperature": temperature})

    async def async_climate_off(self) -> dict:
        """Turn off AC."""
        _method, path, _body_kind = ROUTES["climate_off"]
        return await self._tracked_mutating("climate_off", "POST", path, None)

    async def async_set_temperature(self, temperature: float) -> dict:
        """Set AC target temperature."""
        _method, path, _body_kind = ROUTES["set_temperature"]
        return await self._tracked_mutating(
            "set_temperature", "POST", path, {"temperature": temperature},
            expected={"climate_temp": temperature},
        )

    # ------------------------------------------------------------------
    # Charge control
    # ------------------------------------------------------------------

    async def async_start_charging(self) -> dict:
        """Start charging."""
        _method, path, _body_kind = ROUTES["start_charging"]
        return await self._tracked_mutating("start_charging", "POST", path, None)

    async def async_stop_charging(self) -> dict:
        """Stop charging."""
        _method, path, _body_kind = ROUTES["stop_charging"]
        return await self._tracked_mutating("stop_charging", "POST", path, None)
