"""Unit tests for v0.3.0 additions inspired by dale0525/XPeng (MIT reference).

Covers:
- Vehicle model code mapping (``xpengmate.vehicle_models``)
- Token refresh & session lifecycle decisions (``xpengmate.auth.refresh``)
- 3-step SMS + slider login state machine (``xpengmate.auth.login``)
- MQTT reconnect exponential backoff & network switch debounce (``xpengmate.mqtt_reconnect``)
- GCJ-02 <-> WGS84 coordinate conversion & geofence evaluation (``xpengmate.geofence``)
- ``vehicle_states`` latitude/longitude migration, storage & HA SQLite passthrough
- Extended MQTT car command catalog (``xpengmate.car_commands``)
"""

from __future__ import annotations

import asyncio
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from xpengmate.auth.login import (
    CODE_NEED_SLIDER,
    CODE_OK,
    PATH_DRAG_VALIDATE,
    PATH_SMS_CODE,
    PATH_SMS_LOGIN_V3,
    PATH_SMS_LOGIN_V5,
    PATH_SMS_VALIDATE,
    LoginFlow,
    extract_xid,
)
from xpengmate.auth.refresh import (
    CODE_TOKEN_EXPIRED,
    PATH_TOKEN_REFRESH,
    SessionLifecycle,
    TokenRefresher,
    cold_start_action,
    decide_refresh_failure,
)
from xpengmate.car_commands import (
    READ_SHADE_MQTT,
    READ_STATUS_MQTT,
    UnknownCommandError,
    all_mqtt_commands,
    get_mqtt_command,
    set_sentinel_sensitivity_mqtt,
    set_temperature_mqtt,
)
from xpengmate.credentials import Credentials
from xpengmate.errors import (
    BusinessCodeError,
    MissingCredentialsError,
    NotAuthenticatedError,
    ProtocolError,
    TransportError,
)
from xpengmate.geofence import (
    Fence,
    FenceSet,
    KIND_ENTER,
    Point,
    gcj02_to_wgs84,
    haversine_m,
    wgs84_to_gcj02,
)
from xpengmate.models import Vehicle, VehicleState
from xpengmate.mqtt_reconnect import (
    MQTT_RECONNECT_DELAYS_S,
    NETWORK_SWITCH_DEBOUNCE_S,
    decide_network_change_action,
    next_reconnect_delay,
)
from xpengmate.storage import Database
from xpengmate.vehicle_models import public_model_name, vehicle_model_label
from xpengmate.webreport import render_html


class TestVehicleModels(unittest.TestCase):
    def test_known_codes_map_to_public_names(self):
        self.assertEqual(public_model_name("D55"), "P5")
        self.assertEqual(public_model_name("df"), "P5")
        self.assertEqual(public_model_name("E38"), "G9")
        self.assertEqual(public_model_name("F30"), "G6")
        self.assertEqual(public_model_name("H93"), "X9")
        self.assertEqual(public_model_name("F57"), "P7+")
        self.assertEqual(public_model_name("D01"), "M03")

    def test_unknown_and_label_fallback(self):
        self.assertIsNone(public_model_name("ZZ99"))
        self.assertIsNone(public_model_name(None))
        self.assertEqual(vehicle_model_label("E38", "InternalName"), "G9")
        self.assertEqual(vehicle_model_label("ZZ99", "D55"), "P5")
        self.assertEqual(vehicle_model_label("ZZ99", "Custom EV"), "Custom EV")
        self.assertIsNone(vehicle_model_label(None, None))

    def test_webreport_displays_public_model_name(self):
        db = Database(":memory:")
        db.upsert_vehicle(
            Vehicle.from_payload(
                {"vin": "TEST-VIN-MODEL", "vehicleTypeCode": "E38", "vehicleTypeName": "E38"}
            )
        )
        rendered = render_html(db)
        self.assertIn(">G9<", rendered)
        db.close()


class TestTokenRefreshAndLifecycle(unittest.TestCase):
    def test_decide_refresh_failure_distinguishes_auth_vs_transient(self):
        self.assertEqual(
            decide_refresh_failure(BusinessCodeError(CODE_TOKEN_EXPIRED, "expired", PATH_TOKEN_REFRESH)),
            "relogin",
        )
        self.assertEqual(
            decide_refresh_failure(NotAuthenticatedError("401")),
            "relogin",
        )
        # Transient errors must keep the session alive
        self.assertEqual(decide_refresh_failure(TransportError("socket drop")), "keep-active")
        self.assertEqual(
            decide_refresh_failure(BusinessCodeError(12110009, "envelope", PATH_TOKEN_REFRESH)),
            "keep-active",
        )
        self.assertEqual(
            decide_refresh_failure(BusinessCodeError(CODE_TOKEN_EXPIRED, "other", "/biz/v5/other")),
            "keep-active",
        )

    def test_cold_start_action(self):
        now = 1_700_000_000_000.0
        # Valid non-expired access token
        s_active = SessionLifecycle("at", "eyJ.rt", now - 1000, now + 60_000, now + 86_400_000)
        self.assertEqual(cold_start_action(s_active, now_ms=now), "active")
        # Access expired, refresh still valid
        s_refresh = SessionLifecycle("at", "eyJ.rt", now - 10_000, now - 1000, now + 86_400_000)
        self.assertEqual(cold_start_action(s_refresh, now_ms=now), "refresh")
        # Refresh expired -> relogin
        s_dead = SessionLifecycle("at", "eyJ.rt", now - 20_000, now - 10_000, now - 1000)
        self.assertEqual(cold_start_action(s_dead, now_ms=now), "relogin")
        # Legacy non-JWT refresh token -> relogin
        s_legacy = SessionLifecycle("at", "WEEB-opaque", now - 1000, now + 60_000, now + 86_400_000)
        self.assertEqual(cold_start_action(s_legacy, now_ms=now), "relogin")

    def test_refresher_rotates_tokens_via_injected_transport(self):
        calls = []

        def fake_transport(path, body, *, creds, inner_extra):
            calls.append((path, body, inner_extra))
            return {
                "code": 200,
                "data": {
                    "accessToken": "wrapped:NEW-AT",
                    "refreshToken": "wrapped:NEW-RT",
                    "expiresIn": 7200,
                },
            }

        refresher = TokenRefresher(
            fake_transport,
            token_unwrapper=lambda s: s.removeprefix("wrapped:"),
            clock=lambda: 1000.0,
        )
        creds = Credentials(access_token="OLD-AT", refresh_token="OLD-RT", uid="42")
        updated = refresher.refresh(creds)
        self.assertEqual(updated.access_token, "NEW-AT")
        self.assertEqual(updated.refresh_token, "NEW-RT")
        self.assertEqual(updated.uid, "42")
        self.assertEqual(updated.expires_at, 8200.0)
        self.assertEqual(calls[0][0], PATH_TOKEN_REFRESH)
        self.assertEqual(calls[0][2], "&refreshToken=OLD-RT")

    def test_refresher_missing_rt_and_error_code(self):
        refresher = TokenRefresher(lambda *a, **kw: {"code": CODE_TOKEN_EXPIRED, "desc": "expired"})
        with self.assertRaises(MissingCredentialsError):
            refresher.refresh(Credentials(access_token="AT"))
        with self.assertRaises(BusinessCodeError) as ctx:
            refresher.refresh(Credentials(access_token="AT", refresh_token="RT"))
        self.assertEqual(decide_refresh_failure(ctx.exception), "relogin")


class TestLoginFlow(unittest.TestCase):
    def test_extract_xid_from_cookies(self):
        self.assertEqual(
            extract_xid(["Path=/", "XP-Xid=abc-session-123; HttpOnly; Path=/"]),
            "abc-session-123",
        )
        self.assertIsNone(extract_xid(["other=1"]))

    def test_three_step_sms_slider_flow(self):
        seen_paths = []

        def fake_post(path, body, *, extra_headers=None):
            seen_paths.append((path, extra_headers))
            if path == PATH_SMS_CODE and not extra_headers:
                return {"json": {"code": CODE_NEED_SLIDER}, "set_cookie": ["XP-Xid=xid-1; Path=/"]}
            if path == PATH_DRAG_VALIDATE:
                return {"json": {"code": CODE_OK, "data": {"valid": True}}}
            if path == PATH_SMS_CODE:
                return {"json": {"code": CODE_OK}}
            if path == PATH_SMS_VALIDATE:
                return {"json": {"code": CODE_OK}}
            if path == PATH_SMS_LOGIN_V5 and len([p for p, _ in seen_paths if p == PATH_SMS_LOGIN_V5]) == 1:
                return {"json": {"code": CODE_NEED_SLIDER}}
            if path == PATH_SMS_LOGIN_V3:
                return {
                    "json": {
                        "code": CODE_OK,
                        "data": {
                            "sData": {
                                "accessToken": "AT-NEW",
                                "refreshToken": "RT-NEW",
                                "uid": 9999,
                                "expiresIn": 7200,
                            }
                        },
                    }
                }
            raise AssertionError(f"unexpected call {path}")

        flow = LoginFlow(fake_post, device_id="dev-1", clock=lambda: 500.0)
        step1 = flow.start_with_slider("ticket-sms", "00000000000")
        self.assertEqual(step1.need, "sms-code")
        self.assertEqual(step1.xid, "xid-1")

        step2 = flow.submit_code("1234")
        self.assertEqual(step2.need, "slider-login")

        creds = flow.finish_with_slider("ticket-login")
        self.assertEqual(creds.access_token, "AT-NEW")
        self.assertEqual(creds.refresh_token, "RT-NEW")
        self.assertEqual(creds.uid, "9999")
        self.assertEqual(creds.device_id, "dev-1")
        self.assertEqual(creds.expires_at, 7700.0)

    def test_finish_without_start_raises(self):
        flow = LoginFlow(lambda *a, **kw: {})
        with self.assertRaises(ProtocolError):
            flow.submit_code("1234")
        with self.assertRaises(ProtocolError):
            flow.finish_with_slider("t")


class TestMqttReconnectPolicy(unittest.TestCase):
    def test_backoff_sequence_and_clamping(self):
        self.assertEqual(NETWORK_SWITCH_DEBOUNCE_S, 0.5)
        self.assertEqual(next_reconnect_delay(-1), MQTT_RECONNECT_DELAYS_S[0])
        for i, expected in enumerate(MQTT_RECONNECT_DELAYS_S):
            self.assertEqual(next_reconnect_delay(i), expected)
        self.assertEqual(next_reconnect_delay(99), MQTT_RECONNECT_DELAYS_S[-1])

    def test_network_change_decisions(self):
        self.assertEqual(
            decide_network_change_action(has_session=False, state="offline", available=True),
            "none",
        )
        self.assertEqual(
            decide_network_change_action(has_session=True, state="online", available=False),
            "pause",
        )
        self.assertEqual(
            decide_network_change_action(has_session=True, state="connecting", available=True),
            "defer-after-connect",
        )
        self.assertEqual(
            decide_network_change_action(has_session=True, state="online", available=True, switched=False),
            "none",
        )
        self.assertEqual(
            decide_network_change_action(has_session=True, state="online", available=True, switched=True),
            "reconnect-now",
        )
        self.assertEqual(
            decide_network_change_action(has_session=True, state="offline", available=True),
            "reconnect-now",
        )


class TestGcj02AndStateLocation(unittest.TestCase):
    def test_gcj02_wgs84_roundtrip_inside_china(self):
        # Synthetic point inside China (non-personal rounded reference)
        w_lat, w_lon = 31.23, 121.47
        g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
        self.assertGreater(
            haversine_m(Point(w_lat, w_lon, 0), Point(g_lat, g_lon, 0)), 50.0
        )
        back_lat, back_lon = gcj02_to_wgs84(g_lat, g_lon)
        self.assertLess(
            haversine_m(Point(w_lat, w_lon, 0), Point(back_lat, back_lon, 0)), 1.0
        )

    def test_outside_china_unchanged(self):
        lat, lon = 48.85, 2.35
        self.assertEqual(wgs84_to_gcj02(lat, lon), (lat, lon))
        self.assertEqual(gcj02_to_wgs84(lat, lon), (lat, lon))

    def test_geofence_evaluate_with_gcj02_coord_system(self):
        w_lat, w_lon = 31.23, 121.47
        g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
        fs = FenceSet([Fence(id="office", name="Office", lat=w_lat, lon=w_lon, radius_m=50.0)])
        events = fs.evaluate(Point(g_lat, g_lon, 100.0), coord_system="gcj02")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, KIND_ENTER)

    def test_state_location_persists_and_bridges_to_ha(self):
        import importlib.util

        transport_path = (
            Path(__file__).resolve().parents[1]
            / "custom_components"
            / "xpeng_mate"
            / "transport.py"
        )
        spec = importlib.util.spec_from_file_location("_xpeng_transport_iso", transport_path)
        assert spec is not None and spec.loader is not None
        transport_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(transport_mod)
        SqliteBridgeTransport = transport_mod.SqliteBridgeTransport

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "xpengmate.db"
            db = Database(db_path)
            st = VehicleState.from_payload(
                {
                    "odometer": {"total_mileage": 1234.0, "avalible_driving_distance": 350.0},
                    "charge": {"battery_soc": 80.0},
                    "location": {"latitude": 31.23, "longitude": 121.47},
                }
            )
            self.assertEqual((st.latitude, st.longitude), (31.23, 121.47))
            db.add_state("TEST-VIN-LOC", st, observed_at=1000.0)
            row = db.latest_state("TEST-VIN-LOC")
            self.assertAlmostEqual(row["latitude"], 31.23)
            self.assertAlmostEqual(row["longitude"], 121.47)
            db.close()

            bridge = SqliteBridgeTransport(db_path, vin="TEST-VIN-LOC")
            resp = asyncio.run(
                bridge.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            self.assertAlmostEqual(resp["latitude"], 31.23)
            self.assertAlmostEqual(resp["longitude"], 121.47)
            self.assertFalse(resp["sendable"])


class TestExtendedMqttCommands(unittest.TestCase):
    def test_catalog_and_builders(self):
        all_specs = all_mqtt_commands()
        self.assertEqual(len(all_specs), 16)
        self.assertFalse(READ_STATUS_MQTT.mutating)
        self.assertEqual(READ_STATUS_MQTT.service_type, 19)
        self.assertFalse(READ_SHADE_MQTT.mutating)
        self.assertEqual(get_mqtt_command("temp.park").service_type, 9)
        self.assertEqual(get_mqtt_command("hvac.quickCool").msg_content["cmd_type"], 6)
        self.assertEqual(set_temperature_mqtt(23.5).msg_content["cmd_value"], 24)
        self.assertEqual(set_sentinel_sensitivity_mqtt(2).msg_content["settings"][0]["value"], 2)
        with self.assertRaises(ValueError):
            set_sentinel_sensitivity_mqtt(4)
        with self.assertRaises(UnknownCommandError):
            get_mqtt_command("nonexistent.cmd")


if __name__ == "__main__":
    unittest.main()
