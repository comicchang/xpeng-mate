"""Behavioral tests for live cloud keypool unwrapping, MQTT st=19 parsing, and HA SQLite bridge."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path

from xpengmate.authz import SecretKeyPool, unwrap_jwt
from xpengmate.cloud_live import (
    atomic_update_env,
    load_env_file,
    parse_live_mqtt_status,
)
from xpengmate.crypto import backend_name, gcm_encrypt
from xpengmate.storage import Database


def _load_sqlite_bridge_cls():
    mod_path = (
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "xpeng_mate"
        / "transport.py"
    )
    spec = importlib.util.spec_from_file_location("xpeng_mate_transport_standalone", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.SqliteBridgeTransport


class TestCloudLive(unittest.TestCase):
    @unittest.skipUnless(backend_name() is not None, "cryptography extra not installed")
    def test_unwrap_jwt_accepts_v1_server_envelope_with_pkcs7(self):
        key = b"\x11" * 16
        pool = SecretKeyPool((key,))
        fake_jwt = "eyJ" + "header" + "." + "payload" + "." + "sig"
        nonce = b"N" * 32
        raw_pt = nonce + fake_jwt.encode("utf-8")
        pad = 16 - (len(raw_pt) % 16)
        padded = raw_pt + bytes([pad]) * pad
        iv = b"I" * 12
        ct = gcm_encrypt(key, iv, padded)
        dev = b"0" * 32
        wire = (
            b"XA"
            + bytes([1, 0, len(dev)])
            + dev
            + bytes([len(nonce)])
            + struct.pack(">Q", 1_700_000_000_000)
            + bytes([len(iv)])
            + iv
            + ct
        )
        b64 = base64.b64encode(wire).decode("ascii")
        self.assertEqual(unwrap_jwt(b64, pool), fake_jwt)

    def test_parse_live_mqtt_status_normalises_fields_and_converts_gcj02(self):
        payload = {
            "instant": {
                "charge": {
                    "battery_soc": 68,
                    "charging_state": 15,  # observed idle enum, NOT charging
                    "charge_gun_status": 0,
                    "time_to_complete_charge_min": 0,
                },
                "odometer": {
                    "total_mileage": 12345,
                    "avalible_driving_distance": 345.64,
                    "range_type": 1,
                },
                "door": {
                    "driver_door_lock_st": 1,
                    "temp_lock_st": 0,
                    "trunk_ajar_st": -1,  # unknown must stay None
                },
                "hvac": {
                    "hvac_on": 0,
                    "hvac_temp": 24,
                    "hvac_inner_temp": 18,
                },
                "tpms": {
                    "tpms_pressure_fl": 240,
                    "tpms_pressure_fr": 701,  # invalid sentinel -> None
                    "tpms_pressure_rl": 245,
                    "tpms_pressure_rr": 0,  # non-positive -> None
                },
            },
            "interval": {
                "drive": {
                    "coordType": 2,
                    "coordValid": 1,
                    "latitude": 39.9087,
                    "longitude": 116.3975,
                }
            },
        }
        state, tires = parse_live_mqtt_status(payload)
        self.assertEqual(state.battery_soc, 68.0)
        self.assertEqual(state.available_distance, 345.6)
        self.assertEqual(state.total_mileage, 12345.0)
        self.assertFalse(state.is_charging)
        self.assertEqual(state.driver_door_lock_st, 1)
        self.assertIsNone(state.trunk_ajar_st)
        self.assertEqual(state.hvac_on, 0)
        self.assertEqual(tires["tire_fl"], 240.0)
        self.assertIsNone(tires["tire_fr"])
        self.assertEqual(tires["tire_rl"], 245.0)
        self.assertIsNone(tires["tire_rr"])
        # GCJ-02 -> WGS-84 must shift coordinates slightly rather than pass raw GCJ-02
        self.assertIsNotNone(state.latitude)
        self.assertNotEqual(state.latitude, 39.9087)

    def test_parse_live_mqtt_status_detects_active_charging_by_ttcc(self):
        payload = {
            "instant": {
                "charge": {
                    "battery_soc": 40,
                    "charging_state": 15,
                    "charge_gun_status": 1,
                    "time_to_complete_charge_min": 45,
                }
            }
        }
        state, _ = parse_live_mqtt_status(payload)
        self.assertTrue(state.is_charging)

    def test_atomic_update_env_preserves_comments_and_0600_mode(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".env"
            p.write_text("# header\nFOO='old'\nBAR='keep'\n", encoding="utf-8")
            atomic_update_env(p, {"FOO": "new", "BAZ": "added"})
            mode = stat.S_IMODE(os.stat(p).st_mode)
            self.assertEqual(mode, 0o600)
            loaded = load_env_file(p)
            self.assertEqual(loaded, {"FOO": "new", "BAR": "keep", "BAZ": "added"})
            self.assertIn("# header", p.read_text(encoding="utf-8"))

    def test_sqlite_bridge_extracts_plug_and_ac_temp_from_raw_json(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "xpengmate.db"
            payload = {
                "instant": {
                    "charge": {
                        "battery_soc": 55,
                        "charging_state": 1,
                        "charge_gun_status": 1,
                        "time_to_complete_charge_min": 30,
                    },
                    "odometer": {"total_mileage": 10000, "avalible_driving_distance": 310.5},
                    "door": {"driver_door_lock_st": 1},
                    "hvac": {"hvac_on": 1, "hvac_temp": 22.5},
                    "tpms": {"tpms_pressure_fl": 240, "tpms_pressure_fr": 241, "tpms_pressure_rl": 250, "tpms_pressure_rr": 251},
                },
                "interval": {
                    "drive": {
                        "coordType": 2,
                        "coordValid": 1,
                        "latitude": 39.9087,
                        "longitude": 116.3975,
                    }
                },
            }
            state, tires = parse_live_mqtt_status(payload)
            db = Database(db_path)
            try:
                db.add_state("VIN00000000000001", state, observed_at=1700000000.0)
                db.add_tire_reading("VIN00000000000001", tires, observed_at=1700000000.0)
            finally:
                db.close()

            SqliteBridgeTransport = _load_sqlite_bridge_cls()
            bridge = SqliteBridgeTransport(db_path)
            res = asyncio.run(bridge.request("POST", "/xp-cs-app-boot/app/vehicle/status"))
            self.assertEqual(res["batteryLevel"], 55.0)
            self.assertEqual(res["remainRange"], 310.5)
            self.assertEqual(res["chargeStatus"], 1)
            self.assertEqual(res["plugStatus"], 1)
            self.assertEqual(res["lockStatus"], 1)
            self.assertEqual(res["acStatus"], 1)
            self.assertEqual(res["acTemperature"], 22.5)
            self.assertEqual(res["tire_fl"], 240.0)
            # Both WGS-84 (for HA native map) and GCJ-02 (for Amap deep link) must be present
            self.assertEqual(res["gcj02_latitude"], 39.9087)
            self.assertEqual(res["gcj02_longitude"], 116.3975)
            self.assertNotEqual(res["latitude"], 39.9087)


if __name__ == "__main__":
    unittest.main()
