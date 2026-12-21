"""Behavioural tests for ``custom_components/xpeng_mate`` on the real HA harness.

These tests exercise the integration contract: the transport fail-closed
gate, config-flow validation, entity state semantics and control surface,
and identity stability.  They are behaviour assertions, not source-text checks.

Run with the harness::

    uv run --with pytest --with cryptography \
        --with pytest-homeassistant-custom-component \
        python -m pytest tests/test_ha_integration.py -q

Without ``homeassistant`` installed the module skips gracefully so the
core suite never depends on the HA test environment.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.components.lock import LockEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xpeng_mate.binary_sensor import (
    XPengIsCharging,
    XPengIsLocked,
    XPengIsPluggedIn,
)
from custom_components.xpeng_mate.climate import XPengClimate
from custom_components.xpeng_mate.config_flow import (
    STEP_USER_DATA_SCHEMA,
    _validate_data_dir,
)
from custom_components.xpeng_mate.const import DOMAIN
from custom_components.xpeng_mate.control_gate import ControlGate
from custom_components.xpeng_mate.lock import XPengDoorLock
from custom_components.xpeng_mate.models import VehicleStatus
from custom_components.xpeng_mate.sensor import (
    XPengBatterySensor,
    XPengLocationSensor,
    XPengRangeSensor,
    XPengTirePressureFLSensor,
    XPengTirePressureFRSensor,
    XPengTirePressureRLSensor,
    XPengTirePressureRRSensor,
)
from custom_components.xpeng_mate.transport import (
    NoVerifiedTransportError,
    OfflineTransport,
)
from custom_components.xpeng_mate.switch import XPengChargingSwitch
from custom_components.xpeng_mate.xpeng_client import XPengClient

TOKEN_XML = """<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <string name="ACCESS_TOKEN">access-token-value</string>
    <string name="REFRESHTOKEN">refresh-token-value</string>
    <string name="UID">10001</string>
</map>
"""


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow ``custom_components`` to load inside the HA test harness."""
    yield


def make_data_dir(tmp_path):
    """A data_dir shaped like an extracted device export."""
    prefs = tmp_path / "shared_prefs"
    prefs.mkdir(parents=True)
    (prefs / "tokens.xml").write_text(TOKEN_XML, encoding="utf-8")
    return tmp_path


def make_entry(tmp_path, **overrides):
    data = {
        "data_dir": str(make_data_dir(tmp_path)),
        "scan_interval": 60,
        "transport": "offline",
    }
    data.update(overrides)
    return MockConfigEntry(domain=DOMAIN, title="xpeng-test", data=data)


def stub_coordinator(**fields):
    return SimpleNamespace(data=VehicleStatus(**fields))


class TestFailClosedGate:
    """No verified transport means no entities and no network."""

    async def test_missing_transport_refuses_setup(self, hass, tmp_path):
        entry = make_entry(tmp_path, transport=None)
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is not ConfigEntryState.LOADED
        registry = er.async_get(hass)
        assert er.async_entries_for_config_entry(registry, entry.entry_id) == []

    async def test_unknown_transport_value_refuses_setup(self, hass, tmp_path):
        entry = make_entry(tmp_path, transport="http")
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is not ConfigEntryState.LOADED
        registry = er.async_get(hass)
        assert er.async_entries_for_config_entry(registry, entry.entry_id) == []

    async def test_client_without_transport_refuses_requests(self, tmp_path):
        # The fail-closed red line lives at the request layer; async_update
        # degrades quietly so polling never crashes HA.
        client = XPengClient(None, make_data_dir(tmp_path))
        with pytest.raises(NoVerifiedTransportError):
            await client._request("POST", "/xp/test")
        # async_update degrades quietly: no exception, unknown state.
        status = await client.async_update()
        assert status.is_charging is None

    async def test_control_gate_default_refuses_before_transport(self, tmp_path):
        # Default-stopped gate refuses the control send outright:
        # PermissionError propagates raw (no ServiceValidationError
        # conversion in the entity/service handlers), nothing is
        # sent and nothing stays pending.
        client = XPengClient(
            None, make_data_dir(tmp_path),
            transport=OfflineTransport(), gate=ControlGate.from_env({}),
        )
        with pytest.raises(PermissionError):
            await client.async_lock()
        assert client._car_link.pending_count == 0

    async def test_released_command_still_refused_by_offline_transport(self, tmp_path):
        # Releasing the gate does not weaken the offline refusal:
        # the preview envelope still surfaces as HomeAssistantError.
        client = XPengClient(
            None, make_data_dir(tmp_path),
            transport=OfflineTransport(),
            gate=ControlGate(enabled=True, allowed=frozenset({"lock"})),
        )
        with pytest.raises(HomeAssistantError, match="离线预览"):
            await client.async_lock()
        assert client._car_link.pending_count == 0

    async def test_charging_gate_default_refuses_and_release_forwarded(self, tmp_path):
        # Default-stopped gate refuses both charging commands before
        # transport; releasing them reaches the offline refusal instead.
        client = XPengClient(
            None, make_data_dir(tmp_path),
            transport=OfflineTransport(), gate=ControlGate.from_env({}),
        )
        for call in (client.async_start_charging, client.async_stop_charging):
            with pytest.raises(PermissionError):
                await call()
        assert client._car_link.pending_count == 0
        released = XPengClient(
            None, make_data_dir(tmp_path / "released"),
            transport=OfflineTransport(),
            gate=ControlGate(
                enabled=True,
                allowed=frozenset({"start_charging", "stop_charging"}),
            ),
        )
        for call in (released.async_start_charging, released.async_stop_charging):
            with pytest.raises(HomeAssistantError, match="离线预览"):
                await call()
        assert released._car_link.pending_count == 0


class TestOfflineSetup:
    """The offline transport registers the entity surface and control services."""

    async def test_setup_registers_expected_entities(self, hass, tmp_path):
        entry = make_entry(tmp_path)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(registry, entry.entry_id)
        domains = sorted(e.domain for e in entries)
        assert domains.count("sensor") == 12
        assert domains.count("binary_sensor") == 7
        assert domains.count("device_tracker") == 1
        assert domains.count("lock") == 1
        assert domains.count("climate") == 1
        assert domains.count("switch") == 1
        for svc in ("start_charging", "stop_charging"):
            assert hass.services.has_service(DOMAIN, svc)

    async def test_multi_entry_unload_keeps_services_working(self, hass, tmp_path):
        entry_a = make_entry(tmp_path / "a", transport="offline")
        entry_b = make_entry(tmp_path / "b", transport="offline")
        entry_a.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        await hass.async_block_till_done()
        entry_b.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_b.state is ConfigEntryState.LOADED

        assert await hass.config_entries.async_unload(entry_b.entry_id)
        await hass.async_block_till_done()
        assert hass.services.has_service(DOMAIN, "find_vehicle")

        # Remaining entry_a is routed to (default-stopped ControlGate raises
        # PermissionError, never KeyError for unloaded entry_b).
        with pytest.raises(PermissionError):
            await hass.services.async_call(
                DOMAIN, "find_vehicle", {}, blocking=True
            )

        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                "find_vehicle",
                {"entry_id": entry_b.entry_id},
                blocking=True,
            )

        assert await hass.config_entries.async_unload(entry_a.entry_id)
        await hass.async_block_till_done()
        assert not hass.services.has_service(DOMAIN, "find_vehicle")

    async def test_client_setup_loads_tokens(self, tmp_path):
        client = XPengClient(None, make_data_dir(tmp_path))
        assert await client.async_setup() is True
        assert client._tokens.access_token == "access-token-value"
        assert client._tokens.refresh_token == "refresh-token-value"


class TestControlSurface:
    """Lock and climate entities expose control and drive the client."""

    def test_lock_exposes_control(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        lock = XPengDoorLock(stub_coordinator(), entry, None)
        assert int(lock.supported_features) & int(LockEntityFeature.OPEN)
        if hasattr(LockEntityFeature, "CLOSE"):
            assert int(lock.supported_features) & int(LockEntityFeature.CLOSE)
        for name in ("async_lock", "async_unlock", "async_open"):
            assert name in vars(XPengDoorLock), name

    def test_climate_exposes_control(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        climate = XPengClimate(stub_coordinator(), entry, None)
        features = int(ClimateEntityFeature.TARGET_TEMPERATURE) | int(
            ClimateEntityFeature.TURN_ON
        ) | int(ClimateEntityFeature.TURN_OFF)
        assert int(climate.supported_features) & features == features
        for name in ("async_set_temperature", "async_set_hvac_mode",
                     "async_turn_on", "async_turn_off"):
            assert name in vars(XPengClimate), name

    async def test_lock_control_drives_client_and_refresh(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        calls: list[str] = []

        class _Client:
            async def async_lock(self):
                calls.append("lock")

            async def async_unlock(self):
                calls.append("unlock")

        refreshed: list[bool] = []

        class _Coord:
            data = VehicleStatus()

            async def async_request_refresh(self):
                refreshed.append(True)

        lock = XPengDoorLock(_Coord(), entry, _Client())
        await lock.async_lock()
        await lock.async_unlock()
        assert calls == ["lock", "unlock"]
        assert refreshed == [True, True]

    async def test_climate_control_drives_client_and_refresh(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        calls: list[object] = []

        class _Client:
            async def async_climate_on(self, temperature=24.0):
                calls.append(("on", temperature))

            async def async_climate_off(self):
                calls.append("off")

            async def async_set_temperature(self, temperature):
                calls.append(("set", temperature))

        refreshed: list[bool] = []

        class _Coord:
            data = VehicleStatus(is_climate_on=True, climate_temp=22.5)

            async def async_request_refresh(self):
                refreshed.append(True)

        climate = XPengClimate(_Coord(), entry, _Client())
        await climate.async_turn_on()
        await climate.async_set_temperature(temperature=25.0)
        await climate.async_turn_off()
        assert calls == [("on", 22.5), ("set", 25.0), "off"]
        assert refreshed == [True, True, True]

    async def test_charging_switch_drives_client_and_refresh(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        calls: list[str] = []

        class _Client:
            async def async_start_charging(self):
                calls.append("start_charging")

            async def async_stop_charging(self):
                calls.append("stop_charging")

        refreshed: list[bool] = []

        class _Coord:
            data = VehicleStatus(is_charging=True)

            async def async_request_refresh(self):
                refreshed.append(True)

        sw = XPengChargingSwitch(_Coord(), entry, _Client())
        assert sw.is_on is True
        await sw.async_turn_on()
        await sw.async_turn_off()
        assert calls == ["start_charging", "stop_charging"]
        assert refreshed == [True, True]
        assert XPengChargingSwitch(
            stub_coordinator(), entry, None).is_on is None

    def test_climate_reports_state(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        climate = XPengClimate(
            stub_coordinator(is_climate_on=True, climate_temp=22.5), entry, None)
        assert climate.target_temperature == 22.5
        assert climate.current_temperature is None
        with_cabin = XPengClimate(
            stub_coordinator(is_climate_on=False, cabin_temp=19.5), entry, None)
        assert with_cabin.current_temperature == 19.5

    def test_climate_unknown_temperature_stays_unknown(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        climate = XPengClimate(stub_coordinator(), entry, None)
        # No remote report: unknown, NOT the local default temperature.
        assert climate.target_temperature is None

    def test_lock_state_maps_is_locked(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        lock = XPengDoorLock(stub_coordinator(is_locked=True), entry, None)
        assert lock.is_locked is True
        unlocked = XPengIsLocked(stub_coordinator(is_locked=False), entry)
        assert unlocked.is_on is True  # LOCK class: on means unlocked


class TestValueSemantics:
    """Explicit key semantics: zero values are real values, not absence."""

    def test_zero_readings_are_honoured(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        battery = XPengBatterySensor(stub_coordinator(battery_level=0), entry)
        assert battery.native_value == 0
        assert battery.extra_state_attributes == {"unit_status": "unconfirmed"}
        rng = XPengRangeSensor(stub_coordinator(range_km=0), entry)
        assert rng.native_value == 0
        assert rng.extra_state_attributes == {"unit_status": "unconfirmed"}

    def test_absent_readings_stay_none(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        battery = XPengBatterySensor(stub_coordinator(), entry)
        assert battery.native_value is None
        location = XPengLocationSensor(stub_coordinator(), entry)
        assert location.native_value is None

    def test_zero_coordinates_are_honoured(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        location = XPengLocationSensor(
            stub_coordinator(latitude=0.0, longitude=0.0), entry)
        assert location.native_value is not None

    def test_tire_sensors_exist_and_stay_unknown_when_absent(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        sensors = [
            XPengTirePressureFLSensor(stub_coordinator(), entry),
            XPengTirePressureFRSensor(stub_coordinator(), entry),
            XPengTirePressureRLSensor(stub_coordinator(), entry),
            XPengTirePressureRRSensor(stub_coordinator(), entry),
        ]
        for sensor in sensors:
            # Absent reading = unknown (None in HA state), never fabricated 0.
            assert sensor.native_value is None
            assert sensor.state is None
            # Unverified unit/verb: no unit, no device class claimed.
            assert sensor.native_unit_of_measurement is None
            assert sensor.device_class is None
            assert sensor.extra_state_attributes["unverified"] is True

    def test_tire_sensors_report_raw_values(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        coord = stub_coordinator(tire_fl=2.4, tire_fr=0, tire_rl=2.3, tire_rr=2.6)
        assert XPengTirePressureFLSensor(coord, entry).native_value == 2.4
        # A reported 0 is a real reading, distinct from absent/unknown.
        assert XPengTirePressureFRSensor(coord, entry).native_value == 0
        assert XPengTirePressureRLSensor(coord, entry).native_value == 2.3
        assert XPengTirePressureRRSensor(coord, entry).native_value == 2.6


class TestIdentityStability:
    """unique_id and device grouping are deterministic across setups."""

    def test_unique_id_deterministic_per_entry(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        first = XPengDoorLock(stub_coordinator(), entry, None)
        second = XPengDoorLock(stub_coordinator(), entry, None)
        assert first.unique_id == second.unique_id
        other = MockConfigEntry(domain=DOMAIN, data={})
        assert first.unique_id != XPengDoorLock(stub_coordinator(), other, None).unique_id

    def test_entities_share_one_device(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        lock = XPengDoorLock(stub_coordinator(), entry, None)
        battery = XPengBatterySensor(stub_coordinator(), entry)
        assert lock.device_info == battery.device_info
        assert lock.device_info["identifiers"] == {(DOMAIN, entry.entry_id)}


class TestConfigFlow:
    """Schema bounds and data_dir validation are enforced."""

    def test_scan_interval_bounds(self):
        base = {"data_dir": "x"}
        assert STEP_USER_DATA_SCHEMA({**base, "scan_interval": 30})
        assert STEP_USER_DATA_SCHEMA({**base, "scan_interval": 600})
        with pytest.raises(vol.Invalid):
            STEP_USER_DATA_SCHEMA({**base, "scan_interval": 29})
        with pytest.raises(vol.Invalid):
            STEP_USER_DATA_SCHEMA({**base, "scan_interval": 601})

    def test_transport_limited_to_offline(self):
        with pytest.raises(vol.Invalid):
            STEP_USER_DATA_SCHEMA({"data_dir": "x", "transport": "http"})
        assert STEP_USER_DATA_SCHEMA({"data_dir": "x"})["transport"] == "offline"

    def test_validate_data_dir_errors(self, tmp_path):
        assert _validate_data_dir(str(tmp_path / "missing")) == (
            False, "invalid_data_dir")
        bare = tmp_path / "bare"
        bare.mkdir()
        assert _validate_data_dir(str(bare)) == (False, "invalid_data_dir")
        empty = tmp_path / "empty"
        (empty / "shared_prefs").mkdir(parents=True)
        assert _validate_data_dir(str(empty)) == (False, "no_tokens")
        assert _validate_data_dir(str(make_data_dir(tmp_path / "ok"))) == (True, "")

    async def test_flow_rejects_then_accepts(self, hass, tmp_path):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"})
        bad = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"data_dir": str(tmp_path / "missing"), "transport": "offline"})
        assert bad["type"] == FlowResultType.FORM
        assert bad["errors"]["base"] == "invalid_data_dir"
        good = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"data_dir": str(make_data_dir(tmp_path / "good")),
             "scan_interval": 120, "transport": "offline"})
        assert good["type"] == FlowResultType.CREATE_ENTRY
        assert good["data"]["scan_interval"] == 120


class TestOfflineTransport:
    """The offline transport is a dry-run envelope, never a socket."""

    async def test_dry_run_envelope(self):
        result = await OfflineTransport().request("POST", "/xp/test")
        assert result["dry_run"] is True
        assert result["network"] == "disabled"
        assert result["sendable"] is False


class ScriptedTransport:
    """Replays scripted outcomes in order: a mapping is returned, an exception raised."""

    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)

    async def request(self, method, path, **kwargs):
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make_coordinator(hass, entry, client):
    """Coordinator wired like __init__.py, minus the setup gate."""
    return DataUpdateCoordinator(
        hass,
        logging.getLogger(__name__),
        config_entry=entry,
        name="xpeng-test",
        update_method=client.async_update,
    )


class TestUnknownIsNotFalse:
    """Unreported values are unknown (None); only a reported value becomes a bool."""

    async def test_offline_poll_reports_unknown(self, tmp_path):
        client = XPengClient(
            None, make_data_dir(tmp_path), transport=OfflineTransport())
        status = await client.async_update()
        assert status.is_charging is None
        assert status.is_plugged_in is None
        assert status.is_climate_on is None

    def test_offline_entities_show_unknown(self):
        entry = MockConfigEntry(domain=DOMAIN, data={})
        charging = XPengIsCharging(stub_coordinator(), entry)
        plugged = XPengIsPluggedIn(stub_coordinator(), entry)
        climate = XPengClimate(stub_coordinator(), entry, None)
        assert charging.is_on is None
        assert charging.state is None
        assert plugged.is_on is None
        assert plugged.state is None
        assert climate.hvac_mode is None
        assert climate.state is None

    def test_reported_off_is_false(self, tmp_path):
        client = XPengClient(None, tmp_path)
        status = client._parse_status(
            {"chargeStatus": 0, "plugStatus": 0, "acStatus": 0})
        entry = MockConfigEntry(domain=DOMAIN, data={})
        coordinator = SimpleNamespace(data=status)
        assert XPengIsCharging(coordinator, entry).is_on is False
        assert XPengIsPluggedIn(coordinator, entry).is_on is False
        assert XPengClimate(coordinator, entry, None).hvac_mode == HVACMode.OFF


class TestUpdateFailureMarksUnavailable:
    """An API error makes entities unavailable instead of showing stale values."""

    async def test_api_error_marks_entities_unavailable(self, hass, tmp_path):
        entry = make_entry(tmp_path)
        entry.add_to_hass(hass)
        client = XPengClient(
            None, tmp_path,
            transport=ScriptedTransport({"code": 500, "msg": "boom"}),
        )
        coordinator = make_coordinator(hass, entry, client)
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False
        assert XPengIsCharging(coordinator, entry).available is False
        assert XPengClimate(coordinator, entry, None).available is False

    async def test_failure_after_success_hides_last_value(self, hass, tmp_path):
        entry = make_entry(tmp_path)
        entry.add_to_hass(hass)
        client = XPengClient(
            None, tmp_path,
            transport=ScriptedTransport(
                {"code": 200, "chargeStatus": 1, "plugStatus": 1, "acStatus": 0},
                {"code": 500, "msg": "boom"},
            ),
        )
        coordinator = make_coordinator(hass, entry, client)
        await coordinator.async_refresh()
        charging = XPengIsCharging(coordinator, entry)
        assert charging.available is True
        assert charging.is_on is True
        await coordinator.async_refresh()
        assert charging.available is False

    async def test_unrelated_runtime_error_is_not_swallowed(self, tmp_path):
        client = XPengClient(
            None, tmp_path,
            transport=ScriptedTransport(RuntimeError("transport exploded")),
        )
        with pytest.raises(RuntimeError, match="transport exploded"):
            await client.async_update()
