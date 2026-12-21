"""Tests for XPeng models and transport — pure stdlib, no HA dependency required.

SIDE EFFECT (process-wide, never restored): if ``homeassistant`` is not yet in
``sys.modules`` when this module is imported, the module REPLACES
``homeassistant`` (and its submodules) and ``voluptuous`` in ``sys.modules``
with hand-written stubs.  Any test module imported later in the same process
that needs the real HA silently receives those stubs instead.  Conversely, when
the pytest-homeassistant-custom-component plugin has already imported HA, no
stubs are installed and this module's ``asyncio.run()`` calls collide with the
harness event loop (``There is no current event loop``).

Therefore this file MUST run in an environment separate from the HA harness,
and MUST NOT share one pytest process with ``tests/test_ha_integration.py``::

    python -m pytest tests/ha/test_models_transport.py          # stub env
    uv run --with pytest-homeassistant-custom-component python -m pytest tests/test_ha_integration.py -q   # HA harness env

Tests that need real HA types are guarded with unittest.skipUnless.
"""

from __future__ import annotations

import asyncio
import re
import sys
import types
import unittest
from datetime import timedelta

# ---------------------------------------------------------------------------
# Mock homeassistant before any xpeng import triggers __init__.py
# ---------------------------------------------------------------------------

# True only when ``homeassistant`` had NOT been imported yet at this module's
# import time, in which case the stubs above are installed.  It does NOT mean
# "real HA is not installed": under the HA harness plugin HA is already imported,
# so this is False even though real HA is present.
_HA_MOCKED = "homeassistant" not in sys.modules

if _HA_MOCKED:
    # Create minimal mock hierarchy so __init__.py and entity platforms parse
    _ha = types.ModuleType("homeassistant")
    _ha.__path__ = []
    sys.modules["homeassistant"] = _ha

    for mod_name in [
        "homeassistant.config_entries",
        "homeassistant.const",
        "homeassistant.core",
        "homeassistant.helpers",
        "homeassistant.helpers.update_coordinator",
        "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.device_registry",
        "homeassistant.helpers.aiohttp_client",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.components.lock",
        "homeassistant.components.climate",
        "homeassistant.components.binary_sensor",
        "homeassistant.components.switch",
        "homeassistant.data_entry_flow",
        "homeassistant.exceptions",
    ]:
        m = types.ModuleType(mod_name)
        m.__path__ = []
        sys.modules[mod_name] = m

    # Provide the specific names that __init__.py and platforms reference
    from enum import IntFlag
    try:
        from enum import StrEnum
    except ImportError:  # Python < 3.11: the stub only needs str+Enum.
        from enum import Enum

        class StrEnum(str, Enum):
            pass

    class _FakePlatform(StrEnum):
        SENSOR = "sensor"
        LOCK = "lock"
        CLIMATE = "climate"
        BINARY_SENSOR = "binary_sensor"
        SWITCH = "switch"

    sys.modules["homeassistant.const"].Platform = _FakePlatform
    sys.modules["homeassistant.config_entries"].ConfigEntry = type("ConfigEntry", (), {})
    sys.modules["homeassistant.core"].HomeAssistant = type("HomeAssistant", (), {})
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = type(
        "DataUpdateCoordinator", (), {}
    )
    sys.modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = type(
        "CoordinatorEntity",
        (),
        {"__init__": lambda self, coordinator=None, *a, **kw: setattr(self, "coordinator", coordinator)},
    )
    sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed = Exception
    sys.modules["homeassistant.helpers.device_registry"].DeviceInfo = dict
    sys.modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = type(
        "AddEntitiesCallback", (), {}
    )
    sys.modules["homeassistant.components.sensor"].SensorEntity = type(
        "SensorEntity", (), {"__init__": lambda self, *a, **kw: None}
    )
    sys.modules["homeassistant.components.sensor"].SensorDeviceClass = type(
        "SensorDeviceClass", (), {"BATTERY": "battery", "DISTANCE": "distance"}
    )
    sys.modules["homeassistant.components.sensor"].SensorStateClass = type(
        "SensorStateClass", (), {"MEASUREMENT": "measurement"}
    )
    sys.modules["homeassistant.components.lock"].LockEntity = type(
        "LockEntity", (), {"__init__": lambda self, *a, **kw: None}
    )
    sys.modules["homeassistant.components.lock"].LockEntityFeature = IntFlag(
        "LockEntityFeature", {"OPEN": 1, "CLOSE": 4}
    )
    sys.modules["homeassistant.components.climate"].ClimateEntity = type(
        "ClimateEntity", (), {"__init__": lambda self, *a, **kw: None}
    )
    sys.modules["homeassistant.components.climate"].ClimateEntityFeature = IntFlag(
        "ClimateEntityFeature", {"TARGET_TEMPERATURE": 1, "TURN_ON": 2, "TURN_OFF": 4}
    )
    sys.modules["homeassistant.components.climate"].HVACMode = type(
        "HVACMode", (), {"COOL": "cool", "OFF": "off"}
    )
    sys.modules["homeassistant.components.binary_sensor"].BinarySensorEntity = type(
        "BinarySensorEntity", (), {"__init__": lambda self, *a, **kw: None}
    )
    sys.modules["homeassistant.components.binary_sensor"].BinarySensorDeviceClass = type(
        "BinarySensorDeviceClass", (), {"LOCK": "lock", "BATTERY_CHARGING": "battery_charging", "PLUG": "plug"}
    )
    sys.modules["homeassistant.components.switch"].SwitchEntity = type(
        "SwitchEntity", (), {"__init__": lambda self, *a, **kw: None}
    )
    sys.modules["homeassistant.const"].PERCENTAGE = "%"
    sys.modules["homeassistant.const"].UnitOfLength = type("UnitOfLength", (), {"KILOMETERS": "km"})
    sys.modules["homeassistant.const"].UnitOfTemperature = type("UnitOfTemperature", (), {"CELSIUS": "°C"})
    sys.modules["homeassistant.const"].ATTR_TEMPERATURE = "temperature"
    sys.modules["homeassistant.data_entry_flow"].FlowResult = type("FlowResult", (), {})
    sys.modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})

    # voluptuous mock for config_flow
    _vol = types.ModuleType("voluptuous")
    _vol.__path__ = []

    class _Schema:
        def __init__(self, *a, **kw):
            pass

    class _Required:
        def __init__(self, *a, **kw):
            pass

    class _Optional:
        def __init__(self, *a, **kw):
            pass

    class _All:
        def __init__(self, *a, **kw):
            pass

    class _Range:
        def __init__(self, *a, **kw):
            pass

    class _In:
        def __init__(self, *a, **kw):
            pass

    _vol.Schema = _Schema
    _vol.Required = _Required
    _vol.Optional = _Optional
    _vol.All = _All
    _vol.Range = _Range
    _vol.In = _In
    sys.modules["voluptuous"] = _vol

# Now safe to import xpeng modules
from custom_components.xpeng_mate.control_gate import ControlGate
from custom_components.xpeng_mate.models import TokenStore, VehicleStatus, XPengAPIError
from custom_components.xpeng_mate.transport import (
    NoVerifiedTransportError,
    OfflineTransport,
    RequestTransport,
)
from custom_components.xpeng_mate.xpeng_client import ROUTES, XPengClient
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

# Regex for banned network imports
_BANNED_IMPORT_RE = re.compile(
    r"\b(?:from|import)\s+(?:socket|aiohttp|urllib|ssl|http\.client)\b"
)


# ---------------------------------------------------------------------------
# Pure stdlib tests — always runnable
# ---------------------------------------------------------------------------


class TestTokenStore(unittest.TestCase):
    """TokenStore dataclass tests."""

    def test_defaults(self):
        ts = TokenStore()
        self.assertEqual(ts.access_token, "")
        self.assertEqual(ts.refresh_token, "")
        self.assertEqual(ts.uid, "")
        self.assertEqual(ts.ptoken, "")
        self.assertEqual(ts.device_id, "")
        self.assertEqual(ts.expires_at, 0.0)

    def test_field_assignment(self):
        ts = TokenStore(access_token="tok123", uid="user1", expires_at=999.0)
        self.assertEqual(ts.access_token, "tok123")
        self.assertEqual(ts.uid, "user1")
        self.assertEqual(ts.expires_at, 999.0)


class TestVehicleStatus(unittest.TestCase):
    """VehicleStatus dataclass tests."""

    def test_defaults(self):
        vs = VehicleStatus()
        self.assertIsNone(vs.battery_level)
        self.assertIsNone(vs.range_km)
        self.assertIsNone(vs.charge_status)
        self.assertIsNone(vs.is_charging)
        self.assertIsNone(vs.is_plugged_in)
        self.assertIsNone(vs.is_locked)
        self.assertIsNone(vs.is_climate_on)
        self.assertIsNone(vs.climate_temp)
        self.assertIsNone(vs.latitude)
        self.assertIsNone(vs.longitude)
        self.assertIsNone(vs.last_update)
        self.assertIsNone(vs.tire_fl)
        self.assertIsNone(vs.tire_fr)
        self.assertIsNone(vs.tire_rl)
        self.assertIsNone(vs.tire_rr)
        self.assertEqual(vs.raw, {})

    def test_raw_not_shared(self):
        vs1 = VehicleStatus()
        vs2 = VehicleStatus()
        vs1.raw["key"] = "value"
        self.assertNotIn("key", vs2.raw)


class TestXPengAPIError(unittest.TestCase):
    """XPengAPIError tests."""

    def test_attributes(self):
        err = XPengAPIError(401, "unauthorized")
        self.assertEqual(err.code, 401)
        self.assertEqual(err.msg, "unauthorized")
        self.assertIn("401", str(err))
        self.assertIn("unauthorized", str(err))

    def test_is_exception(self):
        with self.assertRaises(XPengAPIError):
            raise XPengAPIError(500, "server error")


class TestRequestTransportProtocol(unittest.TestCase):
    """RequestTransport protocol shape tests."""

    def test_protocol_exists(self):
        self.assertTrue(callable(RequestTransport))

    def test_offline_transport_conforms(self):
        transport = OfflineTransport()
        self.assertIsInstance(transport, RequestTransport)

    def test_offline_transport_request_signature(self):
        """OfflineTransport.request must accept method, path, and keyword args."""
        transport = OfflineTransport()
        result = asyncio.run(
            transport.request("GET", "/test", json_data={"a": 1}, params={"b": 2})
        )
        self.assertIsInstance(result, dict)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["network"], "disabled")
        self.assertFalse(result["sendable"])
        self.assertEqual(result["method"], "GET")
        self.assertEqual(result["path"], "/test")


class TestOfflineTransportNoSocket(unittest.TestCase):
    """OfflineTransport must not create any network sockets."""

    def test_no_banned_imports(self):
        """Verify transport.py has no network-lib imports via regex scan."""
        import custom_components.xpeng_mate.transport as transport_mod
        import inspect

        source = inspect.getsource(transport_mod)
        matches = _BANNED_IMPORT_RE.findall(source)
        self.assertEqual(
            matches, [],
            f"Banned network imports found in transport.py: {matches!r}",
        )

    def test_returns_preview_envelope(self):
        transport = OfflineTransport()
        result = asyncio.run(
            transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
        )
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["network"], "disabled")
        self.assertFalse(result["sendable"])


class TestXPengClientTransportNone(unittest.TestCase):
    """XPengClient with transport=None must raise RuntimeError on _request."""

    def test_request_raises_runtime_error(self):
        client = XPengClient(
            session=None,
            data_dir="/nonexistent",
            transport=None,
        )
        with self.assertRaises(NoVerifiedTransportError) as ctx:
            asyncio.run(client._request("GET", "/test"))
        self.assertIn("verified transport is required", str(ctx.exception))
        self.assertIn("network access is disabled", str(ctx.exception))

    def test_no_banned_imports_in_client(self):
        """Verify xpeng_client.py has no network-lib imports via regex scan."""
        import custom_components.xpeng_mate.xpeng_client as client_mod
        import inspect

        source = inspect.getsource(client_mod)
        matches = _BANNED_IMPORT_RE.findall(source)
        self.assertEqual(
            matches, [],
            f"Banned network imports found in xpeng_client.py: {matches!r}",
        )


class TestXPengClientEnvelopeValidation(unittest.TestCase):
    """_request must raise XPengAPIError when transport returns non-200 code."""

    def test_non_200_code_raises(self):
        """Transport returning {code: 401, msg: 'expired'} must raise."""
        from custom_components.xpeng_mate.transport import RequestTransport

        class _FakeTransport:
            async def request(self, method, path, **kw):
                return {"code": 401, "msg": "token expired"}

        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=_FakeTransport()
        )
        with self.assertRaises(XPengAPIError) as ctx:
            asyncio.run(client._request("GET", "/test"))
        self.assertEqual(ctx.exception.code, 401)
        self.assertIn("token expired", ctx.exception.msg)

    def test_200_code_passes(self):
        """Transport returning {code: 200, data: {...}} must pass through."""
        class _FakeTransport:
            async def request(self, method, path, **kw):
                return {"code": 200, "data": {"battery": 80}}

        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=_FakeTransport()
        )
        result = asyncio.run(client._request("GET", "/test"))
        self.assertEqual(result["code"], 200)

    def test_no_code_key_passes(self):
        """OfflineTransport preview (no 'code' key) must pass through."""
        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=OfflineTransport()
        )
        result = asyncio.run(client._request("GET", "/test"))
        self.assertTrue(result["dry_run"])
        self.assertNotIn("code", result)


class TestParseStatusZeroValues(unittest.TestCase):
    """_parse_status must honour legitimate 0 values."""

    def test_battery_zero(self):
        client = XPengClient(session=None, data_dir="/x", transport=None)
        vs = client._parse_status({"batteryLevel": 0, "soc": 50})
        self.assertEqual(vs.battery_level, 0)

    def test_range_zero(self):
        client = XPengClient(session=None, data_dir="/x", transport=None)
        vs = client._parse_status({"remainRange": 0})
        self.assertEqual(vs.range_km, 0)

    def test_charge_status_zero(self):
        """chargeStatus=0 means 'idle', not None."""
        client = XPengClient(session=None, data_dir="/x", transport=None)
        vs = client._parse_status({"chargeStatus": 0})
        self.assertEqual(vs.charge_status, "idle")
        self.assertIs(vs.is_charging, False)

    def test_lock_status_zero(self):
        """lockStatus=0 means unlocked."""
        client = XPengClient(session=None, data_dir="/x", transport=None)
        vs = client._parse_status({"lockStatus": 0})
        self.assertFalse(vs.is_locked)

    def test_latitude_zero(self):
        """latitude=0.0 is a valid coordinate (equator)."""
        client = XPengClient(session=None, data_dir="/x", transport=None)
        vs = client._parse_status({"latitude": 0.0, "longitude": 0.0})
        self.assertEqual(vs.latitude, 0.0)
        self.assertEqual(vs.longitude, 0.0)


class TestParseStatusTirePressure(unittest.TestCase):
    """Tire pressure: agreed tire_* keys first, tpms_pressure_* fallback.

    Unit/verb are unverified: values are carried raw, absence is None
    (unknown), and a reported 0 is honoured rather than dropped.
    """

    def _parse(self, data):
        client = XPengClient(session=None, data_dir="/x", transport=None)
        return client._parse_status(data)

    def test_agreed_keys(self):
        vs = self._parse({"tire_fl": 2.4, "tire_fr": 2.5, "tire_rl": 2.3, "tire_rr": 2.6})
        self.assertEqual((vs.tire_fl, vs.tire_fr, vs.tire_rl, vs.tire_rr), (2.4, 2.5, 2.3, 2.6))

    def test_tpms_fallback(self):
        vs = self._parse({"tpms_pressure_fl": 30.1, "tpms_pressure_rr": 30.4})
        self.assertEqual(vs.tire_fl, 30.1)
        self.assertEqual(vs.tire_rr, 30.4)
        self.assertIsNone(vs.tire_fr)
        self.assertIsNone(vs.tire_rl)

    def test_agreed_key_wins_over_tpms(self):
        vs = self._parse({"tire_fl": 2.4, "tpms_pressure_fl": 30.1})
        self.assertEqual(vs.tire_fl, 2.4)

    def test_absent_is_unknown_not_zero(self):
        vs = self._parse({})
        self.assertIsNone(vs.tire_fl)
        self.assertIsNone(vs.tire_fr)
        self.assertIsNone(vs.tire_rl)
        self.assertIsNone(vs.tire_rr)

    def test_reported_zero_is_honoured(self):
        vs = self._parse({"tire_fl": 0, "tpms_pressure_fr": 0.0})
        self.assertEqual(vs.tire_fl, 0)
        self.assertEqual(vs.tire_fr, 0.0)


class TestUnknownIsNotFalse(unittest.TestCase):
    """Unreported fields are unknown (None); only a reported value becomes a bool."""

    def _parse(self, data):
        client = XPengClient(session=None, data_dir="/x", transport=None)
        return client._parse_status(data)

    def test_offline_envelope_is_unknown(self):
        """An OfflineTransport preview carries no vehicle fields."""
        preview = asyncio.run(OfflineTransport().request("POST", "/x"))
        vs = self._parse(dict(preview))
        self.assertIsNone(vs.is_charging)
        self.assertIsNone(vs.is_plugged_in)
        self.assertIsNone(vs.is_climate_on)

    def test_reported_off_is_false(self):
        vs = self._parse({"chargeStatus": 0, "plugStatus": 0, "acStatus": 0})
        self.assertIs(vs.is_charging, False)
        self.assertIs(vs.is_plugged_in, False)
        self.assertIs(vs.is_climate_on, False)

    def test_reported_on_is_true(self):
        vs = self._parse({"chargeStatus": 1, "plugStatus": "plugged", "acStatus": "on"})
        self.assertIs(vs.is_charging, True)
        self.assertIs(vs.is_plugged_in, True)
        self.assertIs(vs.is_climate_on, True)

    def test_explicit_null_is_unknown(self):
        vs = self._parse({"chargeStatus": None, "plugStatus": None, "acStatus": None})
        self.assertIsNone(vs.is_charging)
        self.assertIsNone(vs.is_plugged_in)
        self.assertIsNone(vs.is_climate_on)


class TestAsyncUpdateErrorPolicy(unittest.TestCase):
    """API errors surface as UpdateFailed; unrelated failures are never swallowed."""

    def test_api_error_raises_update_failed(self):
        class _ErrorTransport:
            async def request(self, method, path, **kw):
                return {"code": 500, "msg": "boom"}

        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=_ErrorTransport()
        )
        with self.assertRaises(UpdateFailed) as ctx:
            asyncio.run(client.async_update())
        # Exact type check: in stub mode UpdateFailed is Exception, so a bare
        # assertRaises would also accept an unwrapped XPengAPIError.
        self.assertIs(type(ctx.exception), UpdateFailed)
        self.assertIsInstance(ctx.exception.__cause__, XPengAPIError)

    def test_other_runtime_error_propagates(self):
        class _BrokenTransport:
            async def request(self, method, path, **kw):
                raise RuntimeError("transport exploded")

        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=_BrokenTransport()
        )
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(client.async_update())
        self.assertNotIsInstance(ctx.exception, NoVerifiedTransportError)
        self.assertEqual(str(ctx.exception), "transport exploded")

    def test_no_verified_transport_degrades_quietly(self):
        client = XPengClient(session=None, data_dir="/nonexistent", transport=None)
        vs = asyncio.run(client.async_update())
        self.assertIsNone(vs.is_charging)

    def test_no_verified_transport_error_is_runtime_error(self):
        self.assertTrue(issubclass(NoVerifiedTransportError, RuntimeError))



class TestXPengClientWithOfflineTransport(unittest.TestCase):
    """XPengClient with OfflineTransport returns preview data."""

    def test_update_returns_vehicle_status(self):
        client = XPengClient(
            session=None,
            data_dir="/nonexistent",
            transport=OfflineTransport(),
        )
        result = asyncio.run(client.async_update())
        self.assertIsNotNone(result)
        self.assertIsNone(result.is_charging)
        self.assertIsNone(result.is_plugged_in)
        self.assertIsNone(result.is_climate_on)

    def test_routes_shape(self):
        """All routes in ROUTES must have valid (method, path, body_kind) shape."""
        for key, route in ROUTES.items():
            self.assertEqual(len(route), 3, f"Route {key} has wrong shape")
            method, path, body_kind = route
            self.assertIn(method, ("GET", "POST", "PUT", "DELETE", "PATCH"))
            self.assertTrue(path.startswith("/"), f"Route {key} path must start with /")
            self.assertIn(body_kind, ("json", "none"))


_CONTROL_METHOD_NAMES = (
    "_send_command",
    "async_lock",
    "async_unlock",
    "async_open",
    "async_find_vehicle",
    "async_whistle",
    "async_double_flash",
    "async_open_trunk",
    "async_close_trunk",
    "async_start_vehicle",
    "async_climate_on",
    "async_climate_off",
    "async_set_temperature",
    "async_start_charging",
    "async_stop_charging",
    "async_set_hvac_mode",
    "async_turn_on",
    "async_turn_off",
)


class TestControlSurface(unittest.TestCase):
    """The integration exposes the vehicle-control surface end to end."""

    def test_client_has_all_control_methods(self):
        # Entity-level methods (async_open on the lock; async_set_hvac_mode /
        # async_turn_on / async_turn_off on climate) live on the entities and
        # are asserted in test_lock_and_climate_expose_control.
        _entity_only = {"async_open", "async_set_hvac_mode", "async_turn_on", "async_turn_off"}
        for name in _CONTROL_METHOD_NAMES:
            if name in _entity_only:
                continue
            self.assertTrue(hasattr(XPengClient, name), name)

    def test_routes_include_control_climate_and_charge(self):
        for key in (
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
        ):
            self.assertIn(key, ROUTES, key)
        self.assertIn("vehicle_status", ROUTES)

    def test_lock_and_climate_expose_control(self):
        from custom_components.xpeng_mate.climate import XPengClimate
        from homeassistant.components.climate import ClimateEntityFeature
        from homeassistant.components.lock import LockEntityFeature
        from custom_components.xpeng_mate.lock import XPengDoorLock

        # Real HA rewrites class-level `_attr_supported_features` into a
        # descriptor (reading it yields a `property`), so read the flag HA
        # itself reads: the `supported_features` property, via an instance.
        # The stub env (no HA base) has no such property; there the plain
        # class attribute is the value.
        lock_features = (
            XPengDoorLock.__new__(XPengDoorLock).supported_features
            if hasattr(XPengDoorLock, "supported_features")
            else XPengDoorLock._attr_supported_features
        )
        self.assertNotEqual(int(lock_features), 0)
        self.assertTrue(int(lock_features) & int(LockEntityFeature.OPEN))
        if hasattr(LockEntityFeature, "CLOSE"):
            self.assertTrue(int(lock_features) & int(LockEntityFeature.CLOSE))
        for name in ("async_lock", "async_unlock", "async_open"):
            self.assertIn(name, XPengDoorLock.__dict__, name)

        climate_features = (
            XPengClimate.__new__(XPengClimate).supported_features
            if hasattr(XPengClimate, "supported_features")
            else XPengClimate._attr_supported_features
        )
        self.assertNotEqual(int(climate_features), 0)
        self.assertTrue(int(climate_features) & int(ClimateEntityFeature.TARGET_TEMPERATURE))
        self.assertTrue(int(climate_features) & int(ClimateEntityFeature.TURN_ON))
        self.assertTrue(int(climate_features) & int(ClimateEntityFeature.TURN_OFF))
        for name in (
            "async_set_hvac_mode",
            "async_set_temperature",
            "async_turn_on",
            "async_turn_off",
        ):
            self.assertIn(name, XPengClimate.__dict__, name)

    def test_service_handlers_call_client_methods(self):
        """Registered service handlers forward to the entry's client."""
        import custom_components.xpeng_mate as xpeng_mod

        calls: list[str] = []

        class _StubClient:
            async def async_setup(self):
                return True

            async def async_update(self):
                from custom_components.xpeng_mate.models import VehicleStatus
                return VehicleStatus()

            def _record(self, name):
                calls.append(name)
                return {}

            async def async_find_vehicle(self):
                return self._record("find_vehicle")

            async def async_whistle(self):
                return self._record("whistle")

            async def async_double_flash(self):
                return self._record("double_flash")

            async def async_open_trunk(self):
                return self._record("open_trunk")

            async def async_close_trunk(self):
                return self._record("close_trunk")

            async def async_start_vehicle(self):
                return self._record("start_vehicle")

            async def async_start_charging(self):
                return self._record("start_charging")

            async def async_stop_charging(self):
                return self._record("stop_charging")

        class _DUC:
            def __init__(self, *args, **kwargs):
                pass

            async def async_config_entry_first_refresh(self):
                pass

            async def async_shutdown(self):
                pass

            @property
            def data(self):
                from custom_components.xpeng_mate.models import VehicleStatus
                return VehicleStatus()

        hass = _FakeHass()
        hass.data["xpeng_mate"] = {}
        entry = _FakeEntry(data={"data_dir": "/nonexistent", "transport": "offline"})

        orig_duc = xpeng_mod.DataUpdateCoordinator
        orig_client = xpeng_mod.XPengClient
        xpeng_mod.DataUpdateCoordinator = _DUC
        xpeng_mod.XPengClient = lambda *a, **kw: _StubClient()
        try:
            result = asyncio.run(xpeng_mod.async_setup_entry(hass, entry))
        finally:
            xpeng_mod.DataUpdateCoordinator = orig_duc
            xpeng_mod.XPengClient = orig_client

        self.assertTrue(result)
        self.assertEqual(
            set(hass._services),
            {
                "xpeng_mate.find_vehicle",
                "xpeng_mate.whistle",
                "xpeng_mate.double_flash",
                "xpeng_mate.open_trunk",
                "xpeng_mate.close_trunk",
                "xpeng_mate.start_vehicle",
                "xpeng_mate.start_charging",
                "xpeng_mate.stop_charging",
            },
        )

        for svc in (
            "find_vehicle",
            "whistle",
            "double_flash",
            "open_trunk",
            "close_trunk",
            "start_vehicle",
            "start_charging",
            "stop_charging",
        ):
            handler = hass._services[f"xpeng_mate.{svc}"]
            asyncio.run(handler(None))
        self.assertEqual(calls, ["find_vehicle", "whistle", "double_flash", "open_trunk", "close_trunk", "start_vehicle", "start_charging", "stop_charging"])

    def test_unload_last_entry_removes_services(self):
        import custom_components.xpeng_mate as xpeng_mod

        class _DUC:
            def __init__(self, *args, **kwargs):
                pass

            async def async_config_entry_first_refresh(self):
                pass

            async def async_shutdown(self):
                pass

            @property
            def data(self):
                from custom_components.xpeng_mate.models import VehicleStatus
                return VehicleStatus()

        hass = _FakeHass()
        hass.data["xpeng_mate"] = {}
        entry = _FakeEntry(data={"data_dir": "/nonexistent", "transport": "offline"})

        orig_duc = xpeng_mod.DataUpdateCoordinator
        orig_setup = xpeng_mod.XPengClient.async_setup
        xpeng_mod.DataUpdateCoordinator = _DUC

        async def _fake_setup(self):
            return True

        xpeng_mod.XPengClient.async_setup = _fake_setup
        try:
            self.assertTrue(asyncio.run(xpeng_mod.async_setup_entry(hass, entry)))
        finally:
            xpeng_mod.DataUpdateCoordinator = orig_duc
            xpeng_mod.XPengClient.async_setup = orig_setup

        self.assertTrue(asyncio.run(xpeng_mod.async_unload_entry(hass, entry)))
        self.assertEqual(
            sorted(hass._removed_services),
            sorted(
                f"xpeng_mate.{svc}"
                for svc in (
                    "find_vehicle",
                    "whistle",
                    "double_flash",
                    "open_trunk",
                    "close_trunk",
                    "start_vehicle",
                    "start_charging",
                    "stop_charging",
                )
            ),
        )

    def test_multi_entry_unload_second_routes_to_remaining_entry(self):
        """Unloading entry B must not break services or stale-bind to B."""
        import custom_components.xpeng_mate as xpeng_mod

        calls: list[tuple[str, str]] = []

        def _make_stub_client(label: str):
            class _StubClient:
                async def async_setup(self):
                    return True

                async def async_update(self):
                    from custom_components.xpeng_mate.models import VehicleStatus
                    return VehicleStatus()

                async def async_find_vehicle(self):
                    calls.append((label, "find_vehicle"))
                    return {}

                async def async_start_charging(self):
                    calls.append((label, "start_charging"))
                    return {}

            return _StubClient()

        class _DUC:
            def __init__(self, *args, **kwargs):
                pass

            async def async_config_entry_first_refresh(self):
                pass

            async def async_shutdown(self):
                pass

            @property
            def data(self):
                from custom_components.xpeng_mate.models import VehicleStatus
                return VehicleStatus()

        hass = _FakeHass()
        hass.data["xpeng_mate"] = {}
        entry_a = _FakeEntry(
            data={"data_dir": "/dir_a", "transport": "offline"},
            entry_id="entry_a",
        )
        entry_b = _FakeEntry(
            data={"data_dir": "/dir_b", "transport": "offline"},
            entry_id="entry_b",
        )

        orig_duc = xpeng_mod.DataUpdateCoordinator
        orig_client = xpeng_mod.XPengClient
        xpeng_mod.DataUpdateCoordinator = _DUC
        xpeng_mod.XPengClient = lambda *a, **kw: _make_stub_client(kw["data_dir"])
        try:
            self.assertTrue(asyncio.run(xpeng_mod.async_setup_entry(hass, entry_a)))
            orig_handler = hass._services["xpeng_mate.find_vehicle"]
            self.assertTrue(asyncio.run(xpeng_mod.async_setup_entry(hass, entry_b)))
        finally:
            xpeng_mod.DataUpdateCoordinator = orig_duc
            xpeng_mod.XPengClient = orig_client

        # Service handler was registered once, not overwritten by entry_b.
        self.assertIs(hass._services["xpeng_mate.find_vehicle"], orig_handler)

        # Explicit entry_id routing hits each vehicle precisely.
        asyncio.run(
            hass._services["xpeng_mate.find_vehicle"](
                types.SimpleNamespace(data={"entry_id": "entry_b"})
            )
        )
        asyncio.run(
            hass._services["xpeng_mate.start_charging"](
                types.SimpleNamespace(data={"entry_id": "entry_a"})
            )
        )
        self.assertEqual(calls, [("/dir_b", "find_vehicle"), ("/dir_a", "start_charging")])

        # Unload entry_b: services remain registered and route to entry_a.
        self.assertTrue(asyncio.run(xpeng_mod.async_unload_entry(hass, entry_b)))
        self.assertEqual(hass._removed_services, [])
        calls.clear()
        asyncio.run(hass._services["xpeng_mate.find_vehicle"](None))
        self.assertEqual(calls, [("/dir_a", "find_vehicle")])

        # Calling with unloaded entry_id fails with HomeAssistantError.
        with self.assertRaises(HomeAssistantError):
            asyncio.run(
                hass._services["xpeng_mate.find_vehicle"](
                    types.SimpleNamespace(data={"entry_id": "entry_b"})
                )
            )

        # Unload final entry_a: services are removed and direct invocation fails cleanly.
        self.assertTrue(asyncio.run(xpeng_mod.async_unload_entry(hass, entry_a)))
        self.assertEqual(len(hass._removed_services), 8)
        with self.assertRaises(HomeAssistantError):
            asyncio.run(orig_handler(None))

    def test_battery_and_range_sensors_mark_unit_unconfirmed(self):
        from custom_components.xpeng_mate.sensor import (
            XPengBatterySensor,
            XPengRangeSensor,
        )

        coord = types.SimpleNamespace(data=VehicleStatus(battery_level=80, range_km=420))
        entry = _FakeEntry(data={})
        battery = XPengBatterySensor(coord, entry)
        rng = XPengRangeSensor(coord, entry)
        self.assertEqual(battery.native_value, 80)
        self.assertEqual(battery.extra_state_attributes, {"unit_status": "unconfirmed"})
        self.assertEqual(rng.native_value, 420)
        self.assertEqual(rng.extra_state_attributes, {"unit_status": "unconfirmed"})

    def test_mutating_request_on_offline_transport_is_refused(self):
        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=OfflineTransport()
        )
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client._request("POST", "/x", json_data={"a": 1}, mutating=True))
        self.assertIn("离线预览", str(ctx.exception))

    def test_mutating_request_without_sendable_key_is_refused(self):
        """Fail-closed: a mutating result with no sendable key is not sent."""
        class _NoSendableTransport:
            async def request(self, method, path, **kw):
                return {"code": 200}

        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=_NoSendableTransport()
        )
        with self.assertRaises(HomeAssistantError):
            asyncio.run(client._request("POST", "/x", mutating=True))

    def test_non_mutating_request_without_sendable_key_passes(self):
        class _NoSendableTransport:
            async def request(self, method, path, **kw):
                return {"code": 200}

        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=_NoSendableTransport()
        )
        result = asyncio.run(client._request("POST", "/x"))
        self.assertEqual(result["code"], 200)

    def test_read_request_on_offline_transport_passes(self):
        client = XPengClient(
            session=None, data_dir="/nonexistent", transport=OfflineTransport()
        )
        result = asyncio.run(client._request("POST", "/x", json_data={"a": 1}))
        self.assertTrue(result["dry_run"])


    def test_default_gate_refuses_control_before_offline_transport(self):
        """Default-stopped gate: PermissionError, nothing sent or pending."""
        client = XPengClient(
            session=None, data_dir="/nonexistent",
            transport=OfflineTransport(), gate=ControlGate.from_env({}),
        )
        with self.assertRaises(PermissionError):
            asyncio.run(client.async_lock())
        self.assertEqual(client._car_link.pending_count, 0)

    def test_released_command_on_offline_transport_is_still_refused(self):
        """Gate release does not weaken the offline-preview refusal."""
        client = XPengClient(
            session=None, data_dir="/nonexistent",
            transport=OfflineTransport(),
            gate=ControlGate(enabled=True, allowed=frozenset({"lock"})),
        )
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client.async_lock())
        self.assertIn("离线预览", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

    def test_default_gate_refuses_charging_before_transport(self):
        """Default-stopped gate refuses both charging commands."""
        client = XPengClient(
            session=None, data_dir="/nonexistent",
            transport=OfflineTransport(), gate=ControlGate.from_env({}),
        )
        for call in (client.async_start_charging, client.async_stop_charging):
            with self.assertRaises(PermissionError):
                asyncio.run(call())
        self.assertEqual(client._car_link.pending_count, 0)

    def test_released_charging_on_offline_transport_is_still_refused(self):
        """Released charging commands still hit the offline refusal."""
        client = XPengClient(
            session=None, data_dir="/nonexistent",
            transport=OfflineTransport(),
            gate=ControlGate(
                enabled=True,
                allowed=frozenset({"start_charging", "stop_charging"}),
            ),
        )
        for call in (client.async_start_charging, client.async_stop_charging):
            with self.assertRaises(HomeAssistantError) as ctx:
                asyncio.run(call())
            self.assertIn("离线预览", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

    def test_charging_switch_drives_client_and_refresh(self):
        """Switch maps is_charging and forwards turn_on/turn_off."""
        from custom_components.xpeng_mate.switch import XPengChargingSwitch

        calls: list[str] = []

        class _Client:
            async def async_start_charging(self):
                calls.append("start_charging")

            async def async_stop_charging(self):
                calls.append("stop_charging")

        refreshed: list[bool] = []

        class _Coord:
            def __init__(self, is_charging):
                self.data = VehicleStatus(is_charging=is_charging)

            async def async_request_refresh(self):
                refreshed.append(True)

        entry = _FakeEntry(data={})
        sw_on = XPengChargingSwitch(_Coord(True), entry, _Client())
        sw_off = XPengChargingSwitch(_Coord(False), entry, _Client())
        sw_unknown = XPengChargingSwitch(_Coord(None), entry, _Client())
        self.assertIs(sw_on.is_on, True)
        self.assertIs(sw_off.is_on, False)
        self.assertIsNone(sw_unknown.is_on)
        for name in ("async_turn_on", "async_turn_off"):
            self.assertIn(name, XPengChargingSwitch.__dict__, name)
        asyncio.run(sw_on.async_turn_on())
        asyncio.run(sw_off.async_turn_off())
        self.assertEqual(calls, ["start_charging", "stop_charging"])
        self.assertEqual(refreshed, [True, True])

class TestXPengClientLoadTokens(unittest.TestCase):
    """_load_tokens must only parse plain-text XML, narrow exceptions."""

    def test_missing_shared_prefs_dir(self):
        """Missing shared_prefs dir should log warning, not raise."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            client = XPengClient(session=None, data_dir=tmpdir, transport=None)
            client._load_tokens()
            self.assertEqual(client._tokens.access_token, "")

    def test_malformed_xml(self):
        """Malformed XML should be skipped, not crash."""
        import tempfile
        import os

        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_dir = os.path.join(tmpdir, "shared_prefs")
            os.makedirs(prefs_dir)
            with open(os.path.join(prefs_dir, "bad.xml"), "w") as f:
                f.write("<not-valid-xml")

            client = XPengClient(session=None, data_dir=tmpdir, transport=None)
            client._load_tokens()
            self.assertEqual(client._tokens.access_token, "")

    def test_valid_token_xml(self):
        """Valid plain-text XML with token should be loaded."""
        import tempfile
        import os

        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_dir = os.path.join(tmpdir, "shared_prefs")
            os.makedirs(prefs_dir)
            xml_content = """<?xml version='1.0' encoding='utf-8'?>
<map>
    <string name="ACCESS_TOKEN">test_token_123</string>
    <string name="UID">user_456</string>
    <string name="REFRESHTOKEN">refresh_789</string>
</map>"""
            with open(os.path.join(prefs_dir, "tokens.xml"), "w") as f:
                f.write(xml_content)

            client = XPengClient(session=None, data_dir=tmpdir, transport=None)
            client._load_tokens()
            self.assertEqual(client._tokens.access_token, "test_token_123")
            self.assertEqual(client._tokens.uid, "user_456")
            self.assertEqual(client._tokens.refresh_token, "refresh_789")


class TestXPengClientLoadCerts(unittest.TestCase):
    """_load_certs must only report paths, not treat .bks as usable PEM."""

    def test_bks_path_logged_not_treated_as_pem(self):
        """BKS file path should be recorded but not treated as usable."""
        import tempfile
        import os

        with tempfile.TemporaryDirectory() as tmpdir:
            bks_path = os.path.join(tmpdir, "client0619.bks")
            with open(bks_path, "w") as f:
                f.write("fake-bks-content")

            client = XPengClient(session=None, data_dir=tmpdir, transport=None)
            client._load_certs()
            self.assertEqual(client._client_cert_path, bks_path)
            self.assertIsInstance(client._client_cert_path, str)


# ---------------------------------------------------------------------------
# async_setup_entry fail-closed gate tests
# ---------------------------------------------------------------------------


class _FakeEntry:
    """Minimal ConfigEntry stub recording calls."""

    def __init__(self, data: dict, entry_id: str = "test_entry"):
        self.data = data
        self.options: dict = {}
        self.entry_id = entry_id


class _FakeHass:
    """Minimal HomeAssistant stub recording calls for verification."""

    def __init__(self):
        self.data: dict = {}
        self._forwarded: list[tuple] = []
        self._services: dict = {}
        self._removed_services: list[str] = []

        # Config entries mock
        class _ConfigEntries:
            def __init__(self, outer):
                self._outer = outer

            async def async_forward_entry_setups(self, entry, platforms):
                self._outer._forwarded.append((entry.entry_id, list(platforms)))

            async def async_unload_platforms(self, entry, platforms):
                return True

        self.config_entries = _ConfigEntries(self)

        # Services mock
        class _Services:
            def __init__(self, outer):
                self._outer = outer

            def has_service(self, domain, name):
                return f"{domain}.{name}" in self._outer._services

            def async_register(self, domain, name, handler):
                self._outer._services[f"{domain}.{name}"] = handler

            def async_remove(self, domain, name):
                self._outer._services.pop(f"{domain}.{name}", None)
                self._outer._removed_services.append(f"{domain}.{name}")

        self.services = _Services(self)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class TestAsyncSetupEntryFailClosed(unittest.TestCase):
    """async_setup_entry must fail closed when transport is missing."""

    def test_no_transport_returns_false(self):
        """Entry without transport config → returns False, no forwarding."""
        from custom_components.xpeng_mate import async_setup_entry

        hass = _FakeHass()
        hass.data["xpeng_mate"] = {}
        entry = _FakeEntry(data={"data_dir": "/nonexistent"})

        result = asyncio.run(async_setup_entry(hass, entry))
        self.assertFalse(result)
        self.assertEqual(hass._forwarded, [])
        # No coordinator stored
        self.assertNotIn(entry.entry_id, hass.data.get("xpeng_mate", {}))

    def test_unknown_transport_returns_false(self):
        """Entry with unknown transport type → returns False."""
        from custom_components.xpeng_mate import async_setup_entry

        hass = _FakeHass()
        hass.data["xpeng_mate"] = {}
        entry = _FakeEntry(data={"data_dir": "/nonexistent", "transport": "magic"})

        result = asyncio.run(async_setup_entry(hass, entry))
        self.assertFalse(result)
        self.assertEqual(hass._forwarded, [])

    def test_offline_transport_forwards_platforms(self):
        """Entry with transport='offline' → platforms forwarded, coordinator stored."""
        import tempfile
        import os
        import custom_components.xpeng_mate as xpeng_mod
        from custom_components.xpeng_mate import PLATFORMS

        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_dir = os.path.join(tmpdir, "shared_prefs")
            os.makedirs(prefs_dir)
            xml = """<?xml version='1.0'?><map><string name="ACCESS_TOKEN">tok</string></map>"""
            with open(os.path.join(prefs_dir, "t.xml"), "w") as f:
                f.write(xml)

            hass = _FakeHass()
            hass.data["xpeng_mate"] = {}
            entry = _FakeEntry(
                data={"data_dir": tmpdir, "transport": "offline", "scan_interval": 45}
            )

            # Mock DataUpdateCoordinator in the __init__ module's namespace
            # (it was bound at import time, so sys.modules patch is insufficient).
            _created_coordinators = []
            _orig_duc = xpeng_mod.DataUpdateCoordinator

            class _RecordingDUC:
                def __init__(self, hass, logger, *, config_entry, name, update_method, update_interval):
                    self.update_interval = update_interval
                    self._update_method = update_method
                    _created_coordinators.append(self)

                async def async_config_entry_first_refresh(self):
                    pass

                def async_shutdown(self):
                    pass

                async def async_request_refresh(self):
                    pass

                @property
                def data(self):
                    from custom_components.xpeng_mate.models import VehicleStatus
                    return VehicleStatus()

            xpeng_mod.DataUpdateCoordinator = _RecordingDUC

            try:
                result = asyncio.run(xpeng_mod.async_setup_entry(hass, entry))
            finally:
                xpeng_mod.DataUpdateCoordinator = _orig_duc

            self.assertTrue(result)
            # Platforms forwarded exactly once
            self.assertEqual(len(hass._forwarded), 1)
            forwarded_entry_id, forwarded_platforms = hass._forwarded[0]
            self.assertEqual(forwarded_entry_id, entry.entry_id)
            self.assertEqual(forwarded_platforms, list(PLATFORMS))
            # Client and coordinator stored
            self.assertIn(entry.entry_id, hass.data["xpeng_mate"])
            entry_data = hass.data["xpeng_mate"][entry.entry_id]
            self.assertIn("client", entry_data)
            self.assertIn("coordinator", entry_data)
            # scan_interval flows to coordinator
            self.assertEqual(len(_created_coordinators), 1)
            self.assertEqual(
                _created_coordinators[0].update_interval,
                timedelta(seconds=45),
            )
            # Control services registered
            self.assertEqual(
                set(hass._services),
                {
                    "xpeng_mate.find_vehicle",
                    "xpeng_mate.whistle",
                    "xpeng_mate.double_flash",
                    "xpeng_mate.open_trunk",
                    "xpeng_mate.close_trunk",
                    "xpeng_mate.start_vehicle",
                    "xpeng_mate.start_charging",
                    "xpeng_mate.stop_charging",
                },
            )
            self.assertEqual(hass._removed_services, [])


class TestSqliteBridgeTransport(unittest.TestCase):
    """SqliteBridgeTransport reads xpengmate.db read-only and refuses mutating routes."""

    def test_reads_latest_state_and_tires_from_sqlite(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from custom_components.xpeng_mate.transport import SqliteBridgeTransport

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "xpengmate.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE vehicle_states (
                    vin TEXT, observed_at INTEGER, total_mileage REAL,
                    available_distance REAL, battery_soc REAL, charging INTEGER,
                    driver_door_lock_st INTEGER, hvac_on INTEGER,
                    tire_fl REAL, tire_fr REAL, tire_rl REAL, tire_rr REAL
                )
                """
            )
            conn.execute(
                "INSERT INTO vehicle_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("VIN_A", 1000, 12000.0, 310.0, 62.0, 0, 1, 0, 2.3, 2.3, 2.4, 2.4),
            )
            conn.execute(
                "INSERT INTO vehicle_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("VIN_A", 2000, 12050.0, 380.0, 78.5, 1, 0, 1, 2.5, 2.5, 2.6, 2.6),
            )
            conn.execute(
                "INSERT INTO vehicle_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("VIN_B", 3000, 5000.0, 200.0, 45.0, 0, 1, 0, 2.1, 2.2, 2.3, 2.4),
            )
            conn.commit()
            conn.close()

            # Latest row overall -> VIN_B
            bridge = SqliteBridgeTransport(db_path)
            self.assertIsInstance(bridge, RequestTransport)
            client = XPengClient(
                session=None, data_dir=tmpdir, transport=bridge, require_tokens=False
            )
            self.assertTrue(asyncio.run(client.async_setup()))
            st = asyncio.run(client.async_update())
            self.assertEqual(st.battery_level, 45.0)
            self.assertEqual(st.range_km, 200.0)
            self.assertEqual(st.charge_status, "idle")
            self.assertFalse(st.is_charging)
            self.assertTrue(st.is_locked)
            self.assertFalse(st.is_climate_on)
            self.assertEqual((st.tire_fl, st.tire_fr, st.tire_rl, st.tire_rr), (2.1, 2.2, 2.3, 2.4))

            # Filtered by VIN_A -> row at observed_at=2000
            bridge_a = SqliteBridgeTransport(db_path, vin="VIN_A")
            client_a = XPengClient(
                session=None, data_dir=tmpdir, transport=bridge_a, require_tokens=False
            )
            st_a = asyncio.run(client_a.async_update())
            self.assertEqual(st_a.battery_level, 78.5)
            self.assertEqual(st_a.range_km, 380.0)
            self.assertTrue(st_a.is_charging)
            self.assertFalse(st_a.is_locked)
            self.assertTrue(st_a.is_climate_on)
            self.assertEqual(st_a.tire_fl, 2.5)

            # Mutating route stays fail-closed even if gate is released
            from custom_components.xpeng_mate.control_gate import ControlGate
            client_gated = XPengClient(
                session=None,
                data_dir=tmpdir,
                transport=bridge_a,
                gate=ControlGate(enabled=True, allowed=frozenset({"lock"})),
                require_tokens=False,
            )
            with self.assertRaises(HomeAssistantError):
                asyncio.run(client_gated.async_lock())

    def test_missing_or_empty_db_stays_unknown(self):
        import tempfile
        from pathlib import Path
        from custom_components.xpeng_mate.transport import SqliteBridgeTransport

        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = SqliteBridgeTransport(Path(tmpdir) / "missing.db")
            resp = asyncio.run(
                bridge.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            self.assertFalse(resp["sendable"])
            self.assertNotIn("batteryLevel", resp)

    def test_request_uses_async_to_thread(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from custom_components.xpeng_mate import transport as transport_mod
        from custom_components.xpeng_mate.transport import SqliteBridgeTransport

        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = SqliteBridgeTransport(Path(tmpdir) / "missing.db")
            called: list[object] = []

            async def _fake_to_thread(func, *args, **kwargs):
                called.append(func)
                return func(*args, **kwargs)

            with mock.patch.object(transport_mod.asyncio, "to_thread", _fake_to_thread):
                resp = asyncio.run(
                    bridge.request("POST", "/xp-cs-app-boot/app/vehicle/status")
                )
            self.assertEqual(called, [bridge._read_latest_status])
            self.assertFalse(resp["sendable"])


# ---------------------------------------------------------------------------
# HA-dependent tests — skipped if homeassistant was mocked
# ---------------------------------------------------------------------------


@unittest.skipUnless(
    not _HA_MOCKED,
    "homeassistant was stubbed at import; real-HA tests need the HA harness env",
)
class TestHAIntegrationSetup(unittest.TestCase):
    """Tests that require real homeassistant imports."""

    def test_domain_constant(self):
        from custom_components.xpeng_mate import DOMAIN

        self.assertEqual(DOMAIN, "xpeng_mate")

    def test_platforms_list(self):
        from custom_components.xpeng_mate import PLATFORMS

        self.assertIn("sensor", [p.value for p in PLATFORMS])
        self.assertIn("lock", [p.value for p in PLATFORMS])
        self.assertIn("climate", [p.value for p in PLATFORMS])
        self.assertIn("binary_sensor", [p.value for p in PLATFORMS])


if __name__ == "__main__":
    unittest.main()
