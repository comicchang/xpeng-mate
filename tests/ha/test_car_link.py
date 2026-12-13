"""Tests for the HA-local command confirmation tracker.

Collection must stay side-effect free: importing this module must
NOT import ``homeassistant`` or install stubs.  ``test_models_transport``
installs a complete fake ``homeassistant`` hierarchy at *its* import
time when HA is absent, guarded by
``"homeassistant" not in sys.modules`` (see its header: process-wide
side effects, separate-process rule).  An earlier version of this
file installed a *partial* stub at collection time; because pytest
collects this file first here, the later module then skipped its
full stub and ``homeassistant.components`` imports failed.

So all component imports are deferred to test-run time
(:func:`_ensure_loaded`, called from ``setUp``): if HA is still
absent then (standalone run of this file only), install the same
complete stub hierarchy ``test_models_transport`` installs;
otherwise reuse whatever is already present (its full stub in the
core env, real HA under the HA harness).
"""

from __future__ import annotations

import asyncio
import sys
import types
import unittest

# Populated lazily by _ensure_loaded(); declared so references in
# test bodies resolve before the first setUp.
CarLink = None
CommandOutcome = None
CommandResult = None
ControlGate = None
dedupe_update = None
dedupe_updates = None
is_fresh = None
merge_status = None
OfflineTransport = None
XPengClient = None
HomeAssistantError = None

_loaded = False


def _install_full_ha_stubs() -> None:
    """Install the complete fake HA hierarchy (mirrors test_models_transport)."""
    from enum import IntFlag

    try:
        from enum import StrEnum
    except ImportError:  # Python < 3.11: the stub only needs str+Enum.
        from enum import Enum

        class StrEnum(str, Enum):
            pass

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
        "homeassistant.data_entry_flow",
        "homeassistant.exceptions",
    ]:
        m = types.ModuleType(mod_name)
        m.__path__ = []
        sys.modules[mod_name] = m

    class _FakePlatform(StrEnum):
        SENSOR = "sensor"
        LOCK = "lock"
        CLIMATE = "climate"
        BINARY_SENSOR = "binary_sensor"

    sys.modules["homeassistant.const"].Platform = _FakePlatform
    sys.modules["homeassistant.config_entries"].ConfigEntry = type("ConfigEntry", (), {})
    sys.modules["homeassistant.core"].HomeAssistant = type("HomeAssistant", (), {})
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = type(
        "DataUpdateCoordinator", (), {}
    )
    sys.modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = type(
        "CoordinatorEntity", (), {"__init__": lambda self, *a, **kw: None}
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
        "SensorDeviceClass", (), {}
    )
    sys.modules["homeassistant.components.sensor"].SensorStateClass = type(
        "SensorStateClass", (), {}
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
    sys.modules["homeassistant.const"].PERCENTAGE = "%"
    sys.modules["homeassistant.const"].UnitOfLength = type("UnitOfLength", (), {"KILOMETERS": "km"})
    sys.modules["homeassistant.const"].UnitOfTemperature = type("UnitOfTemperature", (), {"CELSIUS": "°C"})
    sys.modules["homeassistant.const"].ATTR_TEMPERATURE = "temperature"
    sys.modules["homeassistant.data_entry_flow"].FlowResult = type("FlowResult", (), {})
    sys.modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})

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


def _ensure_loaded() -> None:
    """Import component modules on first test use (never at collection)."""
    global _loaded, CarLink, CommandOutcome, CommandResult, ControlGate
    global dedupe_update, dedupe_updates, is_fresh, merge_status
    global OfflineTransport, XPengClient, HomeAssistantError
    if _loaded:
        return
    if "homeassistant" not in sys.modules:
        _install_full_ha_stubs()
    from custom_components.xpeng_mate.car_link import (
        CarLink as _CarLink,
    )
    from custom_components.xpeng_mate.car_link import (
        CommandOutcome as _CommandOutcome,
    )
    from custom_components.xpeng_mate.car_link import (
        CommandResult as _CommandResult,
    )
    from custom_components.xpeng_mate.control_gate import (
        ControlGate as _ControlGate,
    )
    from custom_components.xpeng_mate.status_merge import (
        dedupe_update as _dedupe_update,
    )
    from custom_components.xpeng_mate.status_merge import (
        dedupe_updates as _dedupe_updates,
    )
    from custom_components.xpeng_mate.status_merge import is_fresh as _is_fresh
    from custom_components.xpeng_mate.status_merge import (
        merge_status as _merge_status,
    )
    from custom_components.xpeng_mate.transport import (
        OfflineTransport as _OfflineTransport,
    )
    from custom_components.xpeng_mate.xpeng_client import (
        XPengClient as _XPengClient,
    )
    from homeassistant.exceptions import HomeAssistantError as _HAE

    CarLink = _CarLink
    CommandOutcome = _CommandOutcome
    CommandResult = _CommandResult
    ControlGate = _ControlGate
    dedupe_update = _dedupe_update
    dedupe_updates = _dedupe_updates
    is_fresh = _is_fresh
    merge_status = _merge_status
    OfflineTransport = _OfflineTransport
    XPengClient = _XPengClient
    HomeAssistantError = _HAE
    _loaded = True


def setUpModule() -> None:
    _ensure_loaded()


class _LoadedTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_loaded()


class _FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class _ScriptedTransport:
    """Replays one scripted outcome: a mapping is returned, an exception raised."""

    def __init__(self, outcome):
        self._outcome = outcome
        self.calls = []

    async def request(self, method, path, json_data=None, params=None):
        self.calls.append((method, path, json_data))
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return dict(self._outcome)


_ALL_COMMANDS = (
    "lock,unlock,find_vehicle,whistle,double_flash,open_trunk,"
    "close_trunk,start_vehicle,climate_on,climate_off,"
    "set_temperature,start_charging,stop_charging"
)


def _open_gate():
    """Gate releasing every command (success-path tests only)."""
    return ControlGate.from_env({
        "XPENG_CONTROL_ENABLED": "1",
        "XPENG_CONTROL_ALLOW": _ALL_COMMANDS,
    })


def _client(transport, gate="open"):
    _ensure_loaded()
    if gate == "open":
        gate = _open_gate()
    return XPengClient(
        session=None, data_dir="/nonexistent", transport=transport, gate=gate
    )




class TestCarLink(_LoadedTestCase):
    def test_auto_ids_count_from_one(self):
        link = CarLink(clock=_FakeClock())
        self.assertEqual(link.begin("lock", confirm_fields=("lockStatus",)), "lock-1")
        self.assertEqual(link.begin("lock", confirm_fields=("lockStatus",)), "lock-2")
        self.assertEqual(link.pending_count, 2)

    def test_duplicate_msg_id_raises(self):
        link = CarLink(clock=_FakeClock())
        link.begin("lock", msg_id="m1", confirm_fields=())
        with self.assertRaises(ValueError):
            link.begin("lock", msg_id="m1", confirm_fields=())

    def test_unknown_receipt_returns_none(self):
        link = CarLink(clock=_FakeClock())
        self.assertIsNone(link.on_receipt("nope", {"lockStatus": 1}))

    def test_empty_confirm_succeeds_on_first_receipt(self):
        link = CarLink(clock=_FakeClock())
        link.begin("whistle", msg_id="m1", confirm_fields=())
        outcome = link.on_receipt("m1", {"code": 200})
        self.assertIsInstance(outcome, CommandOutcome)
        self.assertIs(outcome.result, CommandResult.SUCCESS)
        self.assertEqual(outcome.command_id, "whistle")
        self.assertEqual(link.pending_count, 0)

    def test_confirm_fields_accumulate_until_all_present(self):
        link = CarLink(clock=_FakeClock())
        link.begin("climate_on", msg_id="m1", confirm_fields=("acStatus", "acTemperature"))
        # None never confirms and never overwrites.
        self.assertIsNone(link.on_receipt("m1", {"acStatus": 1, "acTemperature": None}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt("m1", {"acTemperature": 24.0})
        self.assertIs(outcome.result, CommandResult.SUCCESS)
        # Wire receipt keys are canonicalised to model names.
        self.assertEqual(outcome.fields["is_climate_on"], 1)
        self.assertEqual(outcome.fields["climate_temp"], 24.0)
        self.assertEqual(link.pending_count, 0)

    def test_lock_receipt_must_match_expected_direction(self):
        link = CarLink(clock=_FakeClock())
        link.begin("lock", msg_id="m1", confirm_fields=("is_locked",),
                   expected={"is_locked": True})
        # lockStatus=0 (unlocked) is present but the wrong direction:
        # it must stay pending, never settle SUCCESS.
        self.assertIsNone(link.on_receipt("m1", {"lockStatus": 0}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt("m1", {"lockStatus": 1})
        self.assertIs(outcome.result, CommandResult.SUCCESS)
        self.assertEqual(outcome.fields["is_locked"], 1)
        self.assertEqual(link.pending_count, 0)

    def test_climate_off_receipt_must_match_expected_direction(self):
        link = CarLink(clock=_FakeClock())
        # expected= also accepts wire vocabulary keys.
        link.begin("climate_off", msg_id="m1", confirm_fields=("acStatus",),
                   expected={"acStatus": False})
        self.assertIsNone(link.on_receipt("m1", {"acStatus": 1}))
        self.assertEqual(link.pending_count, 1)
        outcome = link.on_receipt("m1", {"acStatus": 0})
        self.assertIs(outcome.result, CommandResult.SUCCESS)
        self.assertEqual(link.pending_count, 0)

    def test_set_temperature_receipt_must_match_target(self):
        link = CarLink(clock=_FakeClock())
        link.begin("set_temperature", msg_id="m1",
                   confirm_fields=("climate_temp",),
                   expected={"climate_temp": 22.0})
        self.assertIsNone(link.on_receipt("m1", {"acTemperature": 25.0}))
        self.assertEqual(link.pending_count, 1)
        # Within ±0.5 of the target confirms.
        outcome = link.on_receipt("m1", {"acTemperature": 22.4})
        self.assertIs(outcome.result, CommandResult.SUCCESS)
        self.assertEqual(link.pending_count, 0)

    def test_poll_timeouts_is_strictly_greater(self):
        clock = _FakeClock()
        link = CarLink(clock=clock, receipt_timeout_s=30.0)
        link.begin("lock", msg_id="m1", confirm_fields=("lockStatus",))
        clock.now += 30.0
        self.assertEqual(link.poll_timeouts(), [])
        clock.now += 0.1
        expired = link.poll_timeouts()
        self.assertEqual(len(expired), 1)
        self.assertIs(expired[0].result, CommandResult.UNCONFIRMED)
        self.assertEqual(link.pending_count, 0)

    def test_fail_expire_and_fail_all(self):
        link = CarLink(clock=_FakeClock())
        link.begin("lock", msg_id="m1", confirm_fields=())
        link.begin("unlock", msg_id="m2", confirm_fields=())
        failed = link.fail("m1")
        self.assertIs(failed.result, CommandResult.FAILED)
        self.assertIsNone(link.fail("m1"))
        expired = link.expire("m2")
        self.assertIs(expired.result, CommandResult.UNCONFIRMED)
        self.assertEqual(link.pending_count, 0)

        link.begin("lock", msg_id="a", confirm_fields=())
        link.begin("unlock", msg_id="b", confirm_fields=())
        outcomes = link.fail_all()
        self.assertEqual([o.msg_id for o in outcomes], ["a", "b"])
        self.assertTrue(all(o.result is CommandResult.FAILED for o in outcomes))
        self.assertEqual(link.pending_count, 0)


class TestStatusMergeMirror(_LoadedTestCase):
    def test_none_in_update_keeps_known_value(self):
        merged = merge_status({"lockStatus": 1, "soc": 80}, {"lockStatus": None, "soc": 70})
        self.assertEqual(merged, {"lockStatus": 1, "soc": 70})

    def test_zero_and_false_win(self):
        merged = merge_status({"lockStatus": 1}, {"lockStatus": 0})
        self.assertEqual(merged["lockStatus"], 0)

    def test_is_fresh_and_dedupe(self):
        self.assertTrue(is_fresh(100.0, 130.0, 30.0))
        self.assertFalse(is_fresh(None, 130.0, 30.0))
        self.assertFalse(is_fresh(200.0, 130.0, 300.0))
        self.assertIsNone(dedupe_update({"msg_id": "m1"}, seen_ids={"m1"}))
        self.assertEqual(
            dedupe_updates([{"msg_id": "m1"}, {"msg_id": "m1"}, {"x": 1}]),
            [{"msg_id": "m1"}, {"x": 1}],
        )


class TestTrackedMutating(_LoadedTestCase):
    def test_sendable_with_confirm_field_returns_dict(self):
        transport = _ScriptedTransport(
            {"code": 200, "sendable": True, "msg_id": "srv-9", "lockStatus": 1}
        )
        client = _client(transport)
        result = asyncio.run(client.async_lock())
        self.assertEqual(result["lockStatus"], 1)
        self.assertEqual(result["msg_id"], "srv-9")
        self.assertEqual(client._car_link.pending_count, 0)
        self.assertEqual(transport.calls[0][2], {"command": "CAR_LOCK"})

    def test_climate_and_temperature_confirm_fields(self):
        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "msgId": "srv-1", "acStatus": 1}
        ))
        result = asyncio.run(client.async_climate_on(24.0))
        self.assertEqual(result["acStatus"], 1)
        self.assertEqual(client._car_link.pending_count, 0)

        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "acTemperature": 22.0}
        ))
        result = asyncio.run(client.async_set_temperature(22.0))
        self.assertEqual(result["acTemperature"], 22.0)
        self.assertEqual(client._car_link.pending_count, 0)

    def test_sendable_without_confirm_is_unconfirmed(self):
        transport = _ScriptedTransport(
            {"code": 200, "sendable": True, "msg_id": "srv-9"}
        )
        client = _client(transport)
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client.async_lock())
        self.assertIn("unconfirmed", str(ctx.exception))
        self.assertIn("lock", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

    def test_empty_confirm_command_succeeds_on_receipt(self):
        transport = _ScriptedTransport({"code": 200, "sendable": True, "msg_id": "srv-3"})
        client = _client(transport)
        result = asyncio.run(client.async_whistle())
        self.assertEqual(result["msg_id"], "srv-3")
        self.assertEqual(client._car_link.pending_count, 0)

    def test_charge_commands_confirm_on_expected_direction(self):
        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "chargeStatus": 1}))
        result = asyncio.run(client.async_start_charging())
        self.assertEqual(result["chargeStatus"], 1)
        self.assertEqual(client._car_link.pending_count, 0)

        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "chargeStatus": 0}))
        result = asyncio.run(client.async_stop_charging())
        self.assertEqual(result["chargeStatus"], 0)
        self.assertEqual(client._car_link.pending_count, 0)

    def test_lock_wrong_direction_is_unconfirmed(self):
        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "msg_id": "srv-9", "lockStatus": 0}))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client.async_lock())
        self.assertIn("unconfirmed", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

    def test_climate_off_wrong_direction_is_unconfirmed(self):
        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "acStatus": 1}))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client.async_climate_off())
        self.assertIn("unconfirmed", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "acStatus": 0}))
        result = asyncio.run(client.async_climate_off())
        self.assertEqual(result["acStatus"], 0)
        self.assertEqual(client._car_link.pending_count, 0)

    def test_set_temperature_must_match_target(self):
        client = _client(_ScriptedTransport(
            {"code": 200, "sendable": True, "acTemperature": 25.0}))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client.async_set_temperature(22.0))
        self.assertIn("unconfirmed", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

    def test_default_gate_refuses_before_any_send(self):
        transport = _ScriptedTransport(
            {"code": 200, "sendable": True, "lockStatus": 1})
        client = _client(transport, gate=ControlGate.from_env({}))
        with self.assertRaises(PermissionError):
            asyncio.run(client.async_lock())
        self.assertEqual(transport.calls, [])
        self.assertEqual(client._car_link.pending_count, 0)

    def test_enabled_gate_refuses_unreleased_command(self):
        transport = _ScriptedTransport(
            {"code": 200, "sendable": True, "lockStatus": 1})
        gate = ControlGate.from_env({
            "XPENG_CONTROL_ENABLED": "1",
            "XPENG_CONTROL_ALLOW": "unlock",
        })
        client = _client(transport, gate=gate)
        with self.assertRaises(PermissionError):
            asyncio.run(client.async_lock())
        self.assertEqual(transport.calls, [])
        self.assertEqual(client._car_link.pending_count, 0)

    def test_offline_preview_is_refused_and_pending_cleaned(self):
        client = _client(OfflineTransport())
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(client.async_lock())
        self.assertIn("离线预览", str(ctx.exception))
        self.assertEqual(client._car_link.pending_count, 0)

    def test_transport_exception_propagates_and_pending_cleaned(self):
        client = _client(_ScriptedTransport(RuntimeError("transport exploded")))
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(client.async_lock())
        self.assertEqual(str(ctx.exception), "transport exploded")
        self.assertEqual(client._car_link.pending_count, 0)


class _SequenceTransport:
    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)

    async def request(self, method, path, json_data=None, params=None):
        return dict(self._outcomes.pop(0))


class TestAsyncUpdateMerge(_LoadedTestCase):
    def test_partial_update_preserves_previous_raw(self):
        client = _client(_SequenceTransport(
            {"code": 200, "batteryLevel": 80, "lockStatus": 1},
            {"code": 200, "batteryLevel": None},
        ))
        first = asyncio.run(client.async_update())
        self.assertEqual(first.battery_level, 80)
        self.assertIs(first.is_locked, True)
        second = asyncio.run(client.async_update())
        self.assertEqual(second.battery_level, 80)
        self.assertIs(second.is_locked, True)

    def test_async_update_expires_timed_out_pending(self):
        clock = _FakeClock()
        client = _client(None)
        client._car_link = CarLink(clock=clock, receipt_timeout_s=30.0)
        client._car_link.begin("lock", msg_id="stuck", confirm_fields=("lockStatus",))
        clock.now += 31.0
        asyncio.run(client.async_update())
        self.assertEqual(client._car_link.pending_count, 0)


if __name__ == "__main__":
    unittest.main()
