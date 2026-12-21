"""Regression tests for reliability & risk-control hardening aligned with xpeng-docs.

Covers:
- Dual-host endpoint routing (``widget_base_url`` for ``/biz/*`` vs default gateway).
- Custom CA bundle loading with TLS verification strictly preserved (fail-closed on missing/bad file).
- Post-signature gateway headers merged after HMAC signing without altering canonical signature or overwriting protected headers.
- Daemon circuit-breaker (``paused`` exit code 3) on unrecovered auth failure or consecutive failing passes.
- Offline ``WidgetCarStateData`` live-cache parser from iOS App Group plist (plaintext & AES-ECB encrypted).
"""

from __future__ import annotations

import io
import json
import os
import plistlib
import ssl
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from xpengmate import cli, constants, doctor, endpoints as E
from xpengmate.auth.ios import load_widget_cache
from xpengmate.clientinfo import (
    ClientInfoBuilder,
    DeviceProfile,
    IOS_CLIENT_KEYS,
    load_client_profile,
    redact_client_info,
)
from xpengmate.collectors import CollectorReport
from xpengmate.credentials import Credentials
from xpengmate.crypto import ecb_encrypt
from xpengmate.errors import ConfigurationError
from xpengmate.http import ApiClient, Response


def _test_creds() -> Credentials:
    return Credentials(
        access_token="synth-access-token-1234567890",
        refresh_token="eyJsynth-refresh-token-123456",
        uid="10000001",
        app_id="xp_xmart_ios",
        app_name="XPENG",
        app_secret="SYNTH-SECRET-KEY",
        device_id="synth-dev-0001",
    )


class TestDualHostRoutingAndCaBundle(unittest.TestCase):
    def test_widget_host_family_routes_biz_endpoints_when_configured(self):
        client = ApiClient(
            _test_creds(),
            base_url=constants.PRODUCTION_BASE,
            widget_base_url=constants.WIDGET_BASE,
        )
        self.assertEqual(E.VEHICLES.host_family, "widget")
        self.assertEqual(E.WIDGET_VEHICLE_STATE.host_family, "widget")
        self.assertEqual(E.TRIPS_LIST.host_family, "gateway")
        self.assertEqual(client._base_for(E.VEHICLES), constants.WIDGET_BASE)
        self.assertEqual(client._base_for(E.WIDGET_VEHICLE_STATE), constants.WIDGET_BASE)
        self.assertEqual(client._base_for(E.TRIPS_LIST), constants.PRODUCTION_BASE)

    def test_without_widget_base_url_everything_stays_on_base_url(self):
        client = ApiClient(_test_creds(), base_url="https://mock.example.test")
        self.assertEqual(client._base_for(E.VEHICLES), "https://mock.example.test")
        self.assertEqual(client._base_for(E.TRIPS_LIST), "https://mock.example.test")

    def test_ca_bundle_missing_or_invalid_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nope.pem"
            with self.assertRaises(ConfigurationError):
                ApiClient(_test_creds(), ca_bundle=missing)

            bad = Path(td) / "bad.pem"
            bad.write_text("not a certificate", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                ApiClient(_test_creds(), ca_bundle=bad)

    def test_post_sign_headers_do_not_alter_signature_or_overwrite_protected(self):
        clock = lambda: 1_700_000_000_000  # noqa: E731
        c1 = ApiClient(_test_creds(), clock=clock)
        c2 = ApiClient(
            _test_creds(),
            clock=clock,
            post_sign_headers={
                "source": "21",
                "appid": "20005003",
                "Authorization": "Bearer evil-override",
                "XP-Signature": "evil-sig",
            },
        )
        url = E.TRIPS_LIST.url()
        h1 = c1.build_headers("GET", url, None)
        h2 = c2.build_headers("GET", url, None)
        self.assertEqual(h1["XP-Signature"], h2["XP-Signature"])
        self.assertEqual(h2["source"], "21")
        self.assertEqual(h2["appid"], "20005003")
        self.assertEqual(h2["Authorization"], h1["Authorization"])

    def test_extra_headers_env_invalid_json_fails_closed(self):
        with mock.patch.dict(os.environ, {constants.EXTRA_HEADERS_ENV: "not-json"}):
            with self.assertRaises(ConfigurationError):
                cli._load_extra_headers()
        with mock.patch.dict(os.environ, {constants.EXTRA_HEADERS_ENV: '["list"]'}):
            with self.assertRaises(ConfigurationError):
                cli._load_extra_headers()
        with mock.patch.dict(os.environ, {constants.EXTRA_HEADERS_ENV: '{"source":"21"}'}):
            self.assertEqual(cli._load_extra_headers(), {"source": "21"})


class TestDaemonCircuitBreaker(unittest.TestCase):
    def test_daemon_pauses_immediately_on_unrecovered_auth_failure(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "daemon.db"
            args = cli.build_parser().parse_args([
                "--db", str(db_path), "daemon",
                "--iterations", "5", "--interval", "0",
            ])

            calls = {"n": 0}

            class _AuthFailCollector:
                def __init__(self, client, db):
                    pass

                def run_once(self, energy_days=0):
                    calls["n"] += 1
                    return CollectorReport(errors=["HTTP 401 unauthorized"])

            err = io.StringIO()
            with mock.patch.object(cli, "_client", return_value=object()), \
                    mock.patch.object(cli, "Collector", _AuthFailCollector), \
                    mock.patch.object(cli.time, "sleep"), \
                    redirect_stderr(err):
                rc = cli.cmd_daemon(args)

            self.assertEqual(rc, 3)
            self.assertEqual(calls["n"], 1)
            self.assertIn("daemon paused: authentication failure", err.getvalue())

    def test_daemon_pauses_after_max_consecutive_errors_and_resets_on_ok(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "daemon.db"
            args = cli.build_parser().parse_args([
                "--db", str(db_path), "daemon",
                "--iterations", "10", "--interval", "0",
                "--max-consecutive-errors", "2",
            ])

            seq = [
                CollectorReport(errors=["protocol error 1"]),
                CollectorReport(states=1),  # resets counter
                CollectorReport(errors=["protocol error 2"]),
                CollectorReport(errors=["protocol error 3"]),
                CollectorReport(states=1),  # should not be reached
            ]
            idx = {"i": 0}

            class _SeqCollector:
                def __init__(self, client, db):
                    pass

                def run_once(self, energy_days=0):
                    rep = seq[idx["i"]]
                    idx["i"] += 1
                    return rep

            err = io.StringIO()
            with mock.patch.object(cli, "_client", return_value=object()), \
                    mock.patch.object(cli, "Collector", _SeqCollector), \
                    mock.patch.object(cli.time, "sleep"), \
                    redirect_stderr(err):
                rc = cli.cmd_daemon(args)

            self.assertEqual(rc, 3)
            self.assertEqual(idx["i"], 4)
            self.assertIn("2 consecutive failing passes", err.getvalue())


class TestWidgetCarStateCacheParser(unittest.TestCase):
    def test_load_widget_cache_plaintext_and_encrypted_plist(self):
        synth_vin = "TEST-VIN-WIDGET-01"
        payload = {
            synth_vin: {
                "total_mileage": 23098.0,
                "battery_soc": 61.0,
                "available_distance": 320.0,
                "latitude": 31.23,
                "longitude": 121.47,
            }
        }
        with tempfile.TemporaryDirectory() as td:
            # Plaintext JSON plist entry
            plain_plist = Path(td) / "plain.plist"
            plain_plist.write_bytes(plistlib.dumps({
                "WidgetCarStateData": json.dumps(payload).encode("utf-8"),
            }))
            states = load_widget_cache(plain_plist)
            self.assertIn(synth_vin, states)
            self.assertEqual(states[synth_vin].total_mileage, 23098.0)
            self.assertEqual(states[synth_vin].battery_soc, 61.0)
            self.assertEqual(states[synth_vin].available_distance, 320.0)

            # AES-ECB encrypted plist entry
            synth_key = "SYNTHWIDGETKEY16"
            key16 = synth_key.encode("utf-8").ljust(16, b"\x00")[:16]
            enc_plist = Path(td) / "enc.plist"
            enc_plist.write_bytes(plistlib.dumps({
                "WidgetCarStateData": ecb_encrypt(key16, json.dumps(payload).encode("utf-8")),
            }))
            states_enc = load_widget_cache(enc_plist, appgroup_key=synth_key)
            self.assertEqual(states_enc[synth_vin].total_mileage, 23098.0)
            self.assertEqual(states_enc[synth_vin].battery_soc, 61.0)


class TestClientInfoConfigAndRedaction(unittest.TestCase):
    def test_unset_or_empty_object_falls_back_to_host_detect(self):
        p_unset = load_client_profile(device_id="synth-dev-1", environ={})
        self.assertEqual(p_unset.device_id, "synth-dev-1")
        self.assertEqual(p_unset.package_name, "")
        self.assertEqual(p_unset.key_format, "default")

        p_empty = load_client_profile(
            device_id="synth-dev-1",
            environ={constants.CLIENT_INFO_ENV: "{}"},
        )
        self.assertEqual(p_empty.device_id, "synth-dev-1")
        self.assertEqual(p_empty.key_format, "default")

    def test_invalid_client_info_json_fails_closed(self):
        for bad in (
            "not-json",
            '["list"]',
            '{"format": "unknown"}',
            '{"key_order": []}',
            '{"key_order": [123]}',
            '{"cr": "maybe"}',
        ):
            with self.assertRaises(ConfigurationError, msg=bad):
                load_client_profile(environ={constants.CLIENT_INFO_ENV: bad})

    def test_ios_layout_order_dynamic_timestamp_and_no_host_leakage(self):
        cfg = {
            "br": "SynthBrand",
            "cn": "SynthStore",
            "cp": "ARM64E",
            "cr": "0",
            "ma": "",
            "me": "100000000000",
            "mo": "SynthPhone",
            "no": "6553565535",
            "nt": "Wifi",
            "pn": "com.example.synth",
            "re": "1000*2000",
            "ro": "SynthOS1.0",
            "st": "2",
            "sv": "1.0",
            "ve": "5.99.0",
            "tz": "Asia/Shanghai",
            "t": "1111111111111",  # must be ignored in favor of per-request clock
        }
        profile = load_client_profile(
            device_id="synth-uuid-99",
            scheme="ios",
            environ={constants.CLIENT_INFO_ENV: json.dumps(cfg)},
        )
        self.assertEqual(profile.key_format, "ios")
        self.assertEqual(profile.device_id, "synth-uuid-99")

        ticks = iter([1_700_000_000_001, 1_700_000_000_002])
        builder = ClientInfoBuilder(profile, clock=lambda: next(ticks))
        hdr1 = builder.build()
        hdr2 = builder.build()

        pairs1 = [seg.split("=", 1) for seg in hdr1.split(";")]
        keys1 = tuple(k for k, _ in pairs1)
        self.assertEqual(keys1, IOS_CLIENT_KEYS + ("tz",))
        kv1 = dict(pairs1)
        self.assertEqual(kv1["di"], "synth-uuid-99")
        self.assertEqual(kv1["pn"], "com.example.synth")
        self.assertEqual(kv1["st"], "2")
        self.assertEqual(kv1["t"], "1700000000001")
        self.assertEqual(kv1["tz"], "Asia/Shanghai")
        self.assertEqual(kv1["gp"], "")
        self.assertNotIn("rvc", kv1)
        self.assertNotIn("pvc", kv1)
        self.assertIn("t=1700000000002", hdr2)
        self.assertNotIn("1111111111111", hdr1)

    def test_custom_key_order_and_android_format(self):
        cfg = {
            "key_order": ["br", "di", "t", "tz"],
            "br": "SynthAndroid",
            "tz": "UTC",
        }
        profile = load_client_profile(
            device_id="dev-order-1",
            scheme="android",
            environ={constants.CLIENT_INFO_ENV: json.dumps(cfg)},
        )
        out = ClientInfoBuilder(profile, clock=lambda: 12345).build()
        self.assertEqual(out, "br=SynthAndroid;di=dev-order-1;t=12345;tz=UTC")

        android_cfg = {
            "format": "android",
            "br": "SynthDroid",
            "pn": "com.example.android",
            "ve": "5.22.0",
        }
        ap = load_client_profile(
            device_id="dev-a1",
            scheme="android",
            environ={constants.CLIENT_INFO_ENV: json.dumps(android_cfg)},
        )
        a_out = ClientInfoBuilder(ap, clock=lambda: 999).build()
        self.assertTrue(a_out.startswith("di=dev-a1;ve=5.22.0;br=SynthDroid;"))
        self.assertIn(";pn=com.example.android;", a_out)
        self.assertIn(";rvc=;pvc=;nt=WIFI;t=999;gp=", a_out)

    def test_cli_client_uses_client_info_and_does_not_put_app_id_in_pn(self):
        env = {
            "XPENG_APP_ID": "synth_appid",
            "XPENG_APP_SECRET": "SYNTH-SECRET-KEY",
            "XPENG_ACCESS_TOKEN": "synth-token-abcdef",
            "XPENG_REFRESH_TOKEN": "synth-refresh-abcdef",
            "XPENG_DEVICE_ID": "synth-dev-42",
        }
        args = cli.build_parser().parse_args(["check"])
        with mock.patch.dict(os.environ, env, clear=True):
            client = cli._client(args)
            self.assertEqual(client.device.profile.package_name, "")

        env_with_profile = dict(
            env,
            XPENG_CLIENT_INFO_JSON=json.dumps({
                "br": "SynthBrand",
                "pn": "com.example.mobile",
                "ve": "5.23.0",
                "tz": "Asia/Shanghai",
            }),
        )
        with mock.patch.dict(os.environ, env_with_profile, clear=True):
            client = cli._client(args)
            self.assertEqual(client.device.profile.key_format, "ios")
            self.assertEqual(client.device.profile.package_name, "com.example.mobile")

    def test_check_and_dry_run_redact_masks_identifiers(self):
        env = {
            "XPENG_APP_ID": "synth_appid",
            "XPENG_APP_SECRET": "SYNTH-SECRET-KEY",
            "XPENG_ACCESS_TOKEN": "synth-token-abcdef",
            "XPENG_REFRESH_TOKEN": "synth-refresh-abcdef",
            "XPENG_UID": "9988776655",
            "XPENG_VIN": "SYNTHVIN000012345",
            "XPENG_DEVICE_ID": "SYNTH-DEVICE-UUID-9999",
            "XPENG_CLIENT_INFO_JSON": json.dumps({
                "br": "SynthBrand",
                "gp": "31.23,121.47",
                "pn": "com.example.mobile",
                "ve": "5.23.0",
                "tz": "Asia/Shanghai",
            }),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["check", "--redact", "--json"])
            self.assertEqual(rc, 0)
            raw_check = out.getvalue()
            payload = json.loads(raw_check)
            self.assertIs(payload["redacted"], True)
            self.assertEqual(payload["uid"], {"present": True, "len": len("9988776655")})
            self.assertEqual(payload["vin"], {"present": True, "len": len("SYNTHVIN000012345")})
            self.assertEqual(
                payload["device_id"],
                {"present": True, "len": len("SYNTH-DEVICE-UUID-9999")},
            )
            for secret in ("9988776655", "SYNTHVIN000012345", "SYNTH-DEVICE-UUID-9999", "31.23,121.47"):
                self.assertNotIn(secret, raw_check)

            out_dr = io.StringIO()
            with redirect_stdout(out_dr):
                rc_dr = cli.main(["dry-run", "--redact"])
            self.assertEqual(rc_dr, 0)
            raw_dr = out_dr.getvalue()
            dr_payload = json.loads(raw_dr)
            self.assertIs(dr_payload["redacted"], True)
            self.assertIn("di=<redacted:len=", dr_payload["headers"]["XP-Client"])
            self.assertIn("gp=<redacted:len=", dr_payload["headers"]["XP-Client"])
            for secret in ("9988776655", "SYNTH-DEVICE-UUID-9999", "31.23,121.47"):
                self.assertNotIn(secret, raw_dr)

    def test_doctor_network_probe_uses_client_info_env(self):
        seen = {}

        class _CaptureClient:
            def __init__(self, creds, device=None, **kwargs):
                seen["device"] = device
                seen["kwargs"] = kwargs
                self.base_url = "https://example.invalid"

            def build_headers(self, method, url, body, extra=None):
                return {"XP-Signature": "stub"}

            def _send_with_retries(self, method, url, body, header_factory):
                header_factory()
                return Response(code=0, msg="ok", data={"list": []}, status=200)

        env = {
            "XPENG_PLATFORM": "ios",
            "XPENG_APP_ID": "synth_appid",
            "XPENG_APP_SECRET": "SYNTH-SECRET-KEY",
            "XPENG_ACCESS_TOKEN": "synth-token-abcdef",
            "XPENG_REFRESH_TOKEN": "synth-refresh-abcdef",
            "XPENG_DEVICE_ID": "synth-dev-doc",
            "XPENG_CLIENT_INFO_JSON": json.dumps({
                "br": "SynthBrand",
                "pn": "com.example.doc",
                "ve": "5.23.0",
                "tz": "Asia/Shanghai",
            }),
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(doctor, "ApiClient", _CaptureClient):
                report = doctor.run_doctor(
                    Path(td) / "missing.db",
                    environ=env,
                    probe_network=True,
                )
        self.assertEqual(seen["device"].key_format, "ios")
        self.assertEqual(seen["device"].package_name, "com.example.doc")
        self.assertEqual(seen["kwargs"]["scheme"], "ios")
        self.assertEqual(seen["kwargs"]["client_type"], 2)
        probe_line = [c for c in report["checks"] if c["name"] == "network_probe"][0]
        self.assertEqual(probe_line["status"], "ok")

    def test_doctor_redact_masks_vin_in_vehicles_and_check_details(self):
        from xpengmate.models import Vehicle
        from xpengmate.storage import Database

        synth_vin = "SYNTHVIN000099999"
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "doc_redact.db"
            with Database(db_path) as db:
                db.upsert_vehicle(Vehicle(vin=synth_vin, vehicle_type_name="G6"))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["--db", str(db_path), "doctor", "--redact", "--json"])
            self.assertIn(rc, (0, 1))
            raw = out.getvalue()
            payload = json.loads(raw)
            self.assertIs(payload["redacted"], True)
            self.assertNotIn(synth_vin, raw)
            self.assertEqual(payload["vehicles"][0]["vin"], "SYNT***9999")


if __name__ == "__main__":
    unittest.main()
