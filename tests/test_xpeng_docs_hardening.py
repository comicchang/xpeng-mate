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
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from xpengmate import cli, constants, endpoints as E
from xpengmate.auth.ios import load_widget_cache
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


if __name__ == "__main__":
    unittest.main()
