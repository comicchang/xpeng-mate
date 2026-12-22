"""Unit tests for rich HA telemetry entities and native device_tracker.

Runs cleanly without ``homeassistant`` installed by installing temporary
stubs only inside a module fixture and restoring ``sys.modules`` afterward,
so sibling test modules (e.g. ``tests/ha/test_models_transport.py``) never
inherit polluted stubs when executed in the same pytest process.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from enum import Enum, IntFlag
from pathlib import Path


try:
    from enum import StrEnum
except ImportError:  # Python < 3.11

    class StrEnum(str, Enum):
        pass


def _build_ha_stubs() -> dict[str, types.ModuleType]:
    mods: dict[str, types.ModuleType] = {}

    def _mod(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__path__ = []  # type: ignore[attr-defined]
        mods[name] = m
        return m

    for name in (
        "homeassistant",
        "homeassistant.config_entries",
        "homeassistant.const",
        "homeassistant.core",
        "homeassistant.exceptions",
        "homeassistant.data_entry_flow",
        "homeassistant.helpers",
        "homeassistant.helpers.device_registry",
        "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.update_coordinator",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.components.binary_sensor",
        "homeassistant.components.device_tracker",
        "homeassistant.components.climate",
        "homeassistant.components.lock",
        "homeassistant.components.switch",
    ):
        _mod(name)

    class _Platform(StrEnum):
        SENSOR = "sensor"
        LOCK = "lock"
        CLIMATE = "climate"
        BINARY_SENSOR = "binary_sensor"
        SWITCH = "switch"
        DEVICE_TRACKER = "device_tracker"

    class _SensorDeviceClass(StrEnum):
        BATTERY = "battery"
        DISTANCE = "distance"
        TEMPERATURE = "temperature"
        POWER = "power"
        DURATION = "duration"

    class _SensorStateClass(StrEnum):
        MEASUREMENT = "measurement"
        TOTAL_INCREASING = "total_increasing"

    class _BinarySensorDeviceClass(StrEnum):
        LOCK = "lock"
        BATTERY_CHARGING = "battery_charging"
        PLUG = "plug"
        OPENING = "opening"
        DOOR = "door"
        WINDOW = "window"
        SAFETY = "safety"

    class _SourceType(StrEnum):
        GPS = "gps"

    class _CoordinatorEntity:
        def __init__(self, coordinator=None, *args, **kwargs):
            self.coordinator = coordinator

    const = mods["homeassistant.const"]
    const.Platform = _Platform
    const.PERCENTAGE = "%"
    const.ATTR_TEMPERATURE = "temperature"
    const.UnitOfLength = type("UnitOfLength", (), {"KILOMETERS": "km"})
    const.UnitOfTemperature = type("UnitOfTemperature", (), {"CELSIUS": "°C"})
    const.UnitOfPower = type("UnitOfPower", (), {"KILO_WATT": "kW"})
    const.UnitOfTime = type("UnitOfTime", (), {"MINUTES": "min"})

    mods["homeassistant.config_entries"].ConfigEntry = type("ConfigEntry", (), {})
    mods["homeassistant.core"].HomeAssistant = type("HomeAssistant", (), {})
    mods["homeassistant.exceptions"].HomeAssistantError = type(
        "HomeAssistantError", (Exception,), {}
    )
    mods["homeassistant.data_entry_flow"].FlowResult = type("FlowResult", (), {})
    mods["homeassistant.helpers.device_registry"].DeviceInfo = dict
    mods["homeassistant.helpers.entity_platform"].AddEntitiesCallback = type(
        "AddEntitiesCallback", (), {}
    )
    uc = mods["homeassistant.helpers.update_coordinator"]
    uc.DataUpdateCoordinator = type("DataUpdateCoordinator", (), {})
    uc.CoordinatorEntity = _CoordinatorEntity
    uc.UpdateFailed = type("UpdateFailed", (Exception,), {})

    sensor = mods["homeassistant.components.sensor"]
    sensor.SensorEntity = type("SensorEntity", (), {})
    sensor.SensorDeviceClass = _SensorDeviceClass
    sensor.SensorStateClass = _SensorStateClass

    bsensor = mods["homeassistant.components.binary_sensor"]
    bsensor.BinarySensorEntity = type("BinarySensorEntity", (), {})
    bsensor.BinarySensorDeviceClass = _BinarySensorDeviceClass

    dt = mods["homeassistant.components.device_tracker"]
    dt.SourceType = _SourceType
    dt.TrackerEntity = type("TrackerEntity", (), {})

    climate = mods["homeassistant.components.climate"]
    climate.ClimateEntity = type("ClimateEntity", (), {})
    climate.ClimateEntityFeature = IntFlag(
        "ClimateEntityFeature",
        {"TARGET_TEMPERATURE": 1, "TURN_ON": 2, "TURN_OFF": 4},
    )
    climate.HVACMode = type("HVACMode", (), {"COOL": "cool", "OFF": "off"})

    lock = mods["homeassistant.components.lock"]
    lock.LockEntity = type("LockEntity", (), {})
    lock.LockEntityFeature = IntFlag("LockEntityFeature", {"OPEN": 1, "CLOSE": 4})

    mods["homeassistant.components.switch"].SwitchEntity = type("SwitchEntity", (), {})
    return mods


@contextmanager
def _ha_modules():
    """Temporarily provide HA stubs if real Home Assistant is absent."""
    ha_mod = sys.modules.get("homeassistant")
    use_stubs = ha_mod is None or getattr(ha_mod, "__file__", None) is None
    saved_ha = {}
    saved_cc = {}
    cc_pkg = sys.modules.get("custom_components")
    has_cc_attr = cc_pkg is not None and hasattr(cc_pkg, "xpeng_mate")
    saved_cc_attr = getattr(cc_pkg, "xpeng_mate", None) if has_cc_attr else None
    if use_stubs:
        for name in list(sys.modules):
            if name == "homeassistant" or name.startswith("homeassistant."):
                saved_ha[name] = sys.modules.pop(name)
            elif name == "custom_components.xpeng_mate" or name.startswith(
                "custom_components.xpeng_mate."
            ):
                saved_cc[name] = sys.modules.pop(name)
        stubs = _build_ha_stubs()
        sys.modules.update(stubs)
    try:
        yield
    finally:
        if use_stubs:
            for name in list(sys.modules):
                if name == "homeassistant" or name.startswith("homeassistant."):
                    sys.modules.pop(name, None)
                elif name == "custom_components.xpeng_mate" or name.startswith(
                    "custom_components.xpeng_mate."
                ):
                    sys.modules.pop(name, None)
            sys.modules.update(saved_ha)
            sys.modules.update(saved_cc)
            cc_pkg_now = sys.modules.get("custom_components")
            if cc_pkg_now is not None:
                if has_cc_attr:
                    cc_pkg_now.xpeng_mate = saved_cc_attr
                elif hasattr(cc_pkg_now, "xpeng_mate"):
                    delattr(cc_pkg_now, "xpeng_mate")


def _create_db(db_path: Path, row: dict[str, object]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE vehicle_states (
                vin TEXT,
                observed_at INTEGER,
                total_mileage REAL,
                available_distance REAL,
                battery_soc REAL,
                charging INTEGER,
                driver_door_lock_st INTEGER,
                hvac_on INTEGER,
                tire_fl REAL,
                tire_fr REAL,
                tire_rl REAL,
                tire_rr REAL,
                latitude REAL,
                longitude REAL,
                raw_json TEXT
            )
            """
        )
        cols = list(row.keys())
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO vehicle_states ({', '.join(cols)}) VALUES ({placeholders})",
            [row[c] for c in cols],
        )
        conn.commit()
    finally:
        conn.close()


class _FakeEntry:
    def __init__(self, entry_id: str = "entry-rich"):
        self.entry_id = entry_id
        self.data: dict[str, object] = {}


class TestRichHAEntities(unittest.TestCase):
    def setUp(self):
        self._ctx = _ha_modules()
        self._ctx.__enter__()
        import custom_components.xpeng_mate as init_mod
        import custom_components.xpeng_mate.binary_sensor as bs_mod
        import custom_components.xpeng_mate.climate as climate_mod
        import custom_components.xpeng_mate.device_tracker as dt_mod
        import custom_components.xpeng_mate.models as models_mod
        import custom_components.xpeng_mate.sensor as sensor_mod
        import custom_components.xpeng_mate.transport as transport_mod
        import custom_components.xpeng_mate.xpeng_client as client_mod
        from homeassistant.components.binary_sensor import BinarySensorDeviceClass
        from homeassistant.components.climate import ClimateEntityFeature, HVACMode
        from homeassistant.components.device_tracker import SourceType
        from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
        from homeassistant.const import (
            UnitOfLength,
            UnitOfPower,
            UnitOfTemperature,
            UnitOfTime,
        )

        self.init_mod = init_mod
        self.bs_mod = bs_mod
        self.climate_mod = climate_mod
        self.dt_mod = dt_mod
        self.models_mod = models_mod
        self.sensor_mod = sensor_mod
        self.transport_mod = transport_mod
        self.client_mod = client_mod
        self.BinarySensorDeviceClass = BinarySensorDeviceClass
        self.ClimateEntityFeature = ClimateEntityFeature
        self.HVACMode = HVACMode
        self.SourceType = SourceType
        self.SensorDeviceClass = SensorDeviceClass
        self.SensorStateClass = SensorStateClass
        self.UnitOfLength = UnitOfLength
        self.UnitOfPower = UnitOfPower
        self.UnitOfTemperature = UnitOfTemperature
        self.UnitOfTime = UnitOfTime

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_platforms_include_device_tracker(self):
        values = [p.value for p in self.init_mod.PLATFORMS]
        self.assertIn("device_tracker", values)
        self.assertIn("sensor", values)
        self.assertIn("binary_sensor", values)

    def test_vehicle_status_new_fields_default_none(self):
        vs = self.models_mod.VehicleStatus()
        for field_name in (
            "total_mileage",
            "cabin_temp",
            "charge_power_kw",
            "charge_voltage",
            "charge_current",
            "charge_minutes_remaining",
            "trunk_open",
            "doors_open",
            "windows_open",
            "sentry_mode",
        ):
            self.assertIsNone(getattr(vs, field_name), field_name)

    def test_sqlite_transport_and_client_parse_full_telemetry(self):
        raw = {
            "instant": {
                "odometer": {"total_mileage": 12345.6},
                "hvac": {"hvac_inner_temp": 22.5, "hvac_temp": 24},
                "charge": {"charge_gun_status": 1, "time_to_complete_charge_min": 42},
                "door": {
                    "trunk_ajar_st": 1,
                    "driver_door_ajar_st": 0,
                    "passenger_door_ajar_st": 1,
                    "rear_left_door_ajar_st": 0,
                    "rear_right_door_ajar_st": -1,
                },
                "window": {
                    "front_left_window_position": 100,
                    "front_right_window_position": 15,
                    "rear_left_window_position": 100,
                    "rear_right_window_position": -1,
                },
                "ext": {"sentinel_mode_sensitivity": 2},
            },
            "interval": {
                "charge": {"charge_rate": 7.2, "voltage": 230.5, "electricity": 31.2},
                "drive": {
                    "coordType": 2,
                    "coordValid": 1,
                    "latitude": 31.23,
                    "longitude": 121.47,
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "xpengmate.db"
            _create_db(
                db_path,
                {
                    "vin": "TESTVIN00001",
                    "observed_at": 1700000000,
                    "total_mileage": 12500.0,
                    "available_distance": 320.0,
                    "battery_soc": 78.0,
                    "charging": 1,
                    "driver_door_lock_st": 1,
                    "hvac_on": 1,
                    "latitude": 31.22,
                    "longitude": 121.46,
                    "raw_json": json.dumps(raw),
                },
            )
            transport = self.transport_mod.SqliteBridgeTransport(db_path)
            payload = asyncio.run(
                transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            client = self.client_mod.XPengClient(None, tmp, transport=transport)
            vs = client._parse_status(dict(payload))

        self.assertEqual(vs.total_mileage, 12500.0)
        self.assertEqual(vs.cabin_temp, 22.5)
        self.assertEqual(vs.charge_power_kw, 7.2)
        self.assertEqual(vs.charge_voltage, 230.5)
        self.assertEqual(vs.charge_current, 31.2)
        self.assertEqual(vs.charge_minutes_remaining, 42)
        self.assertIs(vs.trunk_open, True)
        self.assertIs(vs.doors_open, True)
        self.assertIs(vs.windows_open, True)
        self.assertIs(vs.sentry_mode, True)
        self.assertEqual(vs.gcj02_latitude, 31.23)
        self.assertEqual(vs.gcj02_longitude, 121.47)

    def test_fail_closed_unknown_and_minus_one(self):
        raw = {
            "instant": {
                "odometer": {"total_mileage": -1},
                "hvac": {"hvac_inner_temp": -1},
                "charge": {"time_to_complete_charge_min": -1},
                "door": {
                    "trunk_ajar_st": -1,
                    "driver_door_ajar_st": -1,
                    "passenger_door_ajar_st": True,
                    "rear_left_door_ajar_st": 2,
                    "rear_right_door_ajar_st": None,
                },
                "window": {
                    "front_left_window_position": -1,
                    "front_right_window_position": None,
                    "rear_left_window_position": False,
                    "rear_right_window_position": -5,
                },
                "ext": {"sentinel_mode_sensitivity": -1},
            },
            "interval": {
                "charge": {"charge_rate": -1, "voltage": -1, "electricity": -1}
            },
        }
        client = self.client_mod.XPengClient(None, "/nonexistent")
        vs = client._parse_status(raw)
        for field_name in (
            "total_mileage",
            "cabin_temp",
            "charge_power_kw",
            "charge_voltage",
            "charge_current",
            "charge_minutes_remaining",
            "trunk_open",
            "doors_open",
            "windows_open",
            "sentry_mode",
        ):
            self.assertIsNone(getattr(vs, field_name), field_name)

        # Real winter sub-zero float reading (-1.5 C) when integer rounds to -1
        winter = client._parse_status(
            {"instant": {"hvac": {"hvac_inner_temp": -1, "hvac_inner_temp_float": -1.5}}}
        )
        self.assertEqual(winter.cabin_temp, -1.5)

    def test_sqlite_col_minus_one_falls_back_to_raw_json_and_zero_false_states(self):
        raw = {
            "instant": {
                "odometer": {"total_mileage": 9876.5},
                "hvac": {"hvac_inner_temp": -5.0},
                "charge": {"time_to_complete_charge_min": 0},
                "door": {
                    "trunk_ajar_st": 0,
                    "driver_door_ajar_st": 0,
                    "passenger_door_ajar_st": -1,
                },
                "window": {
                    "front_left_window_position": 100,
                    "front_right_window_position": 255,
                },
                "ext": {"sentinel_mode_sensitivity": 0},
            },
            "interval": {
                "charge": {"power": 0.0, "charge_rate": -1.0, "voltage": 0, "electricity": 0}
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "xpengmate.db"
            _create_db(
                db_path,
                {
                    "vin": "TESTVIN00002",
                    "observed_at": 1700000001,
                    "total_mileage": -1,
                    "raw_json": json.dumps(raw),
                },
            )
            transport = self.transport_mod.SqliteBridgeTransport(db_path)
            payload = asyncio.run(
                transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            client = self.client_mod.XPengClient(None, tmp, transport=transport)
            vs = client._parse_status(dict(payload))

        self.assertEqual(vs.total_mileage, 9876.5)
        self.assertEqual(vs.cabin_temp, -5.0)
        self.assertEqual(vs.charge_power_kw, 0.0)
        self.assertEqual(vs.charge_voltage, 0.0)
        self.assertEqual(vs.charge_current, 0.0)
        self.assertEqual(vs.charge_minutes_remaining, 0)
        self.assertIs(vs.trunk_open, False)
        self.assertIs(vs.doors_open, False)
        self.assertIs(vs.windows_open, False)
        self.assertIs(vs.sentry_mode, False)

    def test_device_tracker_entity(self):
        entry = _FakeEntry()
        status = self.models_mod.VehicleStatus(
            latitude=31.22,
            longitude=121.46,
            gcj02_latitude=31.23,
            gcj02_longitude=121.47,
            last_update=1700000000.0,
        )
        coord = types.SimpleNamespace(data=status)
        tracker = self.dt_mod.XPengVehicleTracker(coord, entry)

        self.assertTrue(tracker._attr_has_entity_name)
        self.assertEqual(tracker._attr_translation_key, "vehicle_tracker")
        self.assertEqual(tracker._attr_icon, "mdi:car-electric")
        self.assertEqual(tracker.source_type, self.SourceType.GPS)
        self.assertEqual(tracker.latitude, 31.22)
        self.assertEqual(tracker.longitude, 121.46)
        self.assertEqual(tracker.extra_state_attributes["gcj02_latitude"], 31.23)
        self.assertEqual(tracker.extra_state_attributes["gcj02_longitude"], 121.47)
        self.assertIn("2023-11-14T22:13:20+00:00", tracker.extra_state_attributes["last_update"])

        empty_tracker = self.dt_mod.XPengVehicleTracker(
            types.SimpleNamespace(data=self.models_mod.VehicleStatus()), entry
        )
        self.assertIsNone(empty_tracker.latitude)
        self.assertIsNone(empty_tracker.longitude)
        self.assertEqual(empty_tracker.extra_state_attributes, {})

    def test_new_sensors_and_binary_sensors_metadata_and_values(self):
        entry = _FakeEntry()
        status = self.models_mod.VehicleStatus(
            total_mileage=4567.8,
            cabin_temp=21.0,
            charge_power_kw=11.0,
            charge_voltage=380.0,
            charge_current=16.5,
            charge_minutes_remaining=35,
            trunk_open=True,
            doors_open=False,
            windows_open=None,
            sentry_mode=True,
        )
        coord = types.SimpleNamespace(data=status)

        odo = self.sensor_mod.XPengOdometerSensor(coord, entry)
        self.assertEqual(odo._attr_translation_key, "odometer")
        self.assertEqual(odo._attr_device_class, self.SensorDeviceClass.DISTANCE)
        self.assertEqual(odo._attr_native_unit_of_measurement, self.UnitOfLength.KILOMETERS)
        self.assertEqual(odo._attr_state_class, self.SensorStateClass.TOTAL_INCREASING)
        self.assertEqual(odo._attr_icon, "mdi:counter")
        self.assertEqual(odo.native_value, 4567.8)

        cabin = self.sensor_mod.XPengCabinTemperatureSensor(coord, entry)
        self.assertEqual(cabin._attr_translation_key, "cabin_temperature")
        self.assertEqual(cabin._attr_device_class, self.SensorDeviceClass.TEMPERATURE)
        self.assertEqual(cabin._attr_native_unit_of_measurement, self.UnitOfTemperature.CELSIUS)
        self.assertEqual(cabin._attr_state_class, self.SensorStateClass.MEASUREMENT)
        self.assertEqual(cabin._attr_icon, "mdi:thermometer")
        self.assertEqual(cabin.native_value, 21.0)

        power = self.sensor_mod.XPengChargePowerSensor(coord, entry)
        self.assertEqual(power._attr_translation_key, "charge_power")
        self.assertEqual(power._attr_device_class, self.SensorDeviceClass.POWER)
        self.assertEqual(power._attr_native_unit_of_measurement, self.UnitOfPower.KILO_WATT)
        self.assertEqual(power._attr_state_class, self.SensorStateClass.MEASUREMENT)
        self.assertEqual(power._attr_icon, "mdi:flash")
        self.assertEqual(power.native_value, 11.0)
        self.assertEqual(power.extra_state_attributes, {"voltage": 380.0, "current": 16.5})

        rem = self.sensor_mod.XPengChargeTimeRemainingSensor(coord, entry)
        self.assertEqual(rem._attr_translation_key, "charge_time_remaining")
        self.assertEqual(rem._attr_device_class, self.SensorDeviceClass.DURATION)
        self.assertEqual(rem._attr_native_unit_of_measurement, self.UnitOfTime.MINUTES)
        self.assertEqual(rem._attr_state_class, self.SensorStateClass.MEASUREMENT)
        self.assertEqual(rem._attr_icon, "mdi:timer-outline")
        self.assertEqual(rem.native_value, 35)

        trunk = self.bs_mod.XPengTrunkOpen(coord, entry)
        self.assertEqual(trunk._attr_translation_key, "trunk_open")
        self.assertEqual(trunk._attr_device_class, self.BinarySensorDeviceClass.OPENING)
        self.assertEqual(trunk._attr_icon, "mdi:car-back")
        self.assertIs(trunk.is_on, True)

        doors = self.bs_mod.XPengDoorsOpen(coord, entry)
        self.assertEqual(doors._attr_translation_key, "doors_open")
        self.assertEqual(doors._attr_device_class, self.BinarySensorDeviceClass.DOOR)
        self.assertEqual(doors._attr_icon, "mdi:car-door")
        self.assertIs(doors.is_on, False)

        windows = self.bs_mod.XPengWindowsOpen(coord, entry)
        self.assertEqual(windows._attr_translation_key, "windows_open")
        self.assertEqual(windows._attr_device_class, self.BinarySensorDeviceClass.WINDOW)
        self.assertEqual(windows._attr_icon, "mdi:window-open-variant")
        self.assertIsNone(windows.is_on)

        sentry = self.bs_mod.XPengSentryMode(coord, entry)
        self.assertEqual(sentry._attr_translation_key, "sentry_mode")
        self.assertEqual(sentry._attr_device_class, self.BinarySensorDeviceClass.SAFETY)
        self.assertEqual(sentry._attr_icon, "mdi:shield-car")
        self.assertIs(sentry.is_on, True)

    def test_platform_setup_entity_counts(self):
        entry = _FakeEntry()
        coord = types.SimpleNamespace(data=self.models_mod.VehicleStatus())
        hass = types.SimpleNamespace(data={"xpeng_mate": {entry.entry_id: {"coordinator": coord}}})

        sensors: list[object] = []
        binaries: list[object] = []
        trackers: list[object] = []
        asyncio.run(self.sensor_mod.async_setup_entry(hass, entry, sensors.extend))
        asyncio.run(self.bs_mod.async_setup_entry(hass, entry, binaries.extend))
        asyncio.run(self.dt_mod.async_setup_entry(hass, entry, trackers.extend))

        self.assertEqual(len(sensors), 12)
        self.assertEqual(len(binaries), 7)
        self.assertEqual(len(trackers), 1)

    def test_climate_remains_compatible(self):
        entry = _FakeEntry()
        coord = types.SimpleNamespace(
            data=self.models_mod.VehicleStatus(is_climate_on=True, climate_temp=22.0)
        )
        climate = self.climate_mod.XPengClimate(coord, entry, None)
        expected = (
            self.ClimateEntityFeature.TARGET_TEMPERATURE
            | self.ClimateEntityFeature.TURN_ON
            | self.ClimateEntityFeature.TURN_OFF
        )
        self.assertEqual(int(climate._attr_supported_features) & int(expected), int(expected))
        self.assertEqual(climate.hvac_mode, self.HVACMode.COOL)
        self.assertEqual(climate.target_temperature, 22.0)


if __name__ == "__main__":
    unittest.main()
