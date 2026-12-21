"""Regression tests for lane-2 P1 fixes:
- ChargingCollector automatic session closing & CollectorReport open/close counts
- daemon --auto-refresh: _has_auth_error 12001101 rule, TEE pool JSON persistence, notice
- Multi-vehicle daemon isolation: geofence, adaptive sampling, MQTT pinned VIN
- CLI wiring for serve --redact and sync-pg --full
- Vault forward compatibility, _atomic_write fd leak protection, docstring cleanup
- HTTP DEFAULT_USER_AGENT derived from __version__
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import xpengmate
from xpengmate import cli, http, vault
from xpengmate.auth.manual import load_manual_credentials
from xpengmate.auth.refresh import TokenRefresher
from xpengmate.authz import SecretKeyPool
from xpengmate.collectors import ChargingCollector, Collector, CollectorReport
from xpengmate.credentials import Credentials, write_credentials_file
from xpengmate.errors import ConfigurationError
from xpengmate.geofence import Fence, FenceSet
from xpengmate.models import Vehicle, VehicleState
from xpengmate.storage import Database
from xpengmate.vault import Vault, VaultFormatError

SYNTH_VIN_A = "SYNTH-VIN-A"
SYNTH_VIN_B = "SYNTH-VIN-B"
SYNTH_TEE_KEYS = (b"SYNTH-TEE-KEY-11", b"SYNTH-TEE-KEY-22")


class _ScriptedApi:
    def __init__(self, responses):
        self.responses = responses

    def request(self, endpoint, query=None, body=None, **kwargs):
        value = self.responses.get(endpoint.name)
        if callable(value):
            return value(query, body)
        return value if value is not None else {}


class TestChargingAutoClose(unittest.TestCase):
    def _make_db(self) -> Database:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db = Database(Path(td.name) / "charge.db")
        self.addCleanup(db.close)
        return db

    def test_debounce_then_auto_close_then_reopen_second_session(self):
        db = self._make_db()
        state = {"charging": True, "soc": 40.0, "power": 60.0}
        api = _ScriptedApi({
            "latest_charging_record": lambda q, b: {
                "isCharging": state["charging"],
                "currentStatus": {"soc": state["soc"], "power": state["power"]},
            }
        })
        collector = ChargingCollector(
            api, db, close_after_idle_polls=2, auto_close_idle_seconds=600.0
        )
        v = Vehicle(vin=SYNTH_VIN_A)

        # Open session 1
        t0 = 1_700_000_000.0
        collector.poll(v, observed_at=t0)
        self.assertIsNotNone(db.open_session(SYNTH_VIN_A))

        # Single idle poll is debounced (not yet closed)
        state.update(charging=False, soc=80.0, power=0.0)
        collector.poll(v, observed_at=t0 + 60.0)
        self.assertIsNotNone(db.open_session(SYNTH_VIN_A))

        # Second consecutive idle poll closes session 1
        collector.poll(v, observed_at=t0 + 120.0)
        self.assertIsNone(db.open_session(SYNTH_VIN_A))
        sessions = db.charging_sessions(SYNTH_VIN_A)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["closed"], 1)
        self.assertEqual(sessions[0]["ended_at"], t0 + 120.0)

        # Charging again opens a distinct second session
        state.update(charging=True, soc=25.0, power=90.0)
        collector.poll(v, observed_at=t0 + 300.0)
        sessions = db.charging_sessions(SYNTH_VIN_A)
        self.assertEqual(len(sessions), 2)
        self.assertIsNotNone(db.open_session(SYNTH_VIN_A))

    def test_positive_power_prevents_close_and_resets_idle_count(self):
        db = self._make_db()
        state = {"charging": True, "soc": 50.0, "power": 50.0}
        api = _ScriptedApi({
            "latest_charging_record": lambda q, b: {
                "isCharging": state["charging"],
                "currentStatus": {"soc": state["soc"], "power": state["power"]},
            }
        })
        collector = ChargingCollector(
            api, db, close_after_idle_polls=2, auto_close_idle_seconds=600.0
        )
        v = Vehicle(vin=SYNTH_VIN_A)
        t0 = 1_700_000_000.0
        collector.poll(v, observed_at=t0)

        # 1st idle poll with 0 power
        state.update(charging=False, soc=51.0, power=0.0)
        collector.poll(v, observed_at=t0 + 60.0)
        self.assertIsNotNone(db.open_session(SYNTH_VIN_A))

        # Flag still False but power > 0 -> resets idle count, stays open
        state.update(charging=False, soc=52.0, power=11.0)
        collector.poll(v, observed_at=t0 + 120.0)
        self.assertIsNotNone(db.open_session(SYNTH_VIN_A))

        # Next single idle poll with 0 power should still be debounced
        state.update(charging=False, soc=52.0, power=0.0)
        collector.poll(v, observed_at=t0 + 180.0)
        self.assertIsNotNone(db.open_session(SYNTH_VIN_A))

        # Second consecutive idle poll closes it
        collector.poll(v, observed_at=t0 + 240.0)
        self.assertIsNone(db.open_session(SYNTH_VIN_A))

    def test_idle_timeout_auto_closes_in_single_poll(self):
        db = self._make_db()
        state = {"charging": True, "soc": 30.0, "power": 80.0}
        api = _ScriptedApi({
            "latest_charging_record": lambda q, b: {
                "isCharging": state["charging"],
                "currentStatus": {"soc": state["soc"], "power": state["power"]},
            }
        })
        collector = ChargingCollector(
            api, db, close_after_idle_polls=2, auto_close_idle_seconds=600.0
        )
        v = Vehicle(vin=SYNTH_VIN_A)
        t0 = 1_700_000_000.0
        collector.poll(v, observed_at=t0)

        state.update(charging=False, soc=90.0, power=0.0)
        collector.poll(v, observed_at=t0 + 600.0)
        self.assertIsNone(db.open_session(SYNTH_VIN_A))
        row = db.charging_sessions(SYNTH_VIN_A)[0]
        self.assertEqual(row["closed"], 1)
        self.assertEqual(row["ended_at"], t0 + 600.0)

    def test_run_once_counts_charging_opened_and_closed(self):
        db = self._make_db()
        state = {"charging": True, "soc": 40.0, "power": 70.0}
        api = _ScriptedApi({
            "my_vehicles": {"vehicles": [{"vin": SYNTH_VIN_A, "vehicleTypeCode": "T"}]},
            "latest_charging_record": lambda q, b: {
                "isCharging": state["charging"],
                "currentStatus": {"soc": state["soc"], "power": state["power"]},
            },
        })
        collector = Collector(api, db)
        r1 = collector.run_once(poll_state=False, backfill_trips=False, poll_charging=True)
        self.assertEqual(r1.charging_opened, 1)
        self.assertEqual(r1.charging_closed, 0)

        state.update(charging=False, soc=80.0, power=0.0)
        r2 = collector.run_once(poll_state=False, backfill_trips=False, poll_charging=True)
        self.assertEqual(r2.charging_opened, 0)
        self.assertEqual(r2.charging_closed, 0)

        r3 = collector.run_once(poll_state=False, backfill_trips=False, poll_charging=True)
        self.assertEqual(r3.charging_opened, 0)
        self.assertEqual(r3.charging_closed, 1)


class TestAutoRefreshFixes(unittest.TestCase):
    def test_has_auth_error_follows_12001101_classification_rule(self):
        false_cases = [
            "code=12001101",
            "12001101 lack header: [XP-CLIENT-TYPE]",
            "12001101 invalid XP-Client",
            "timeout waiting for gateway",
            "HTTP 502 Bad Gateway",
        ]
        for msg in false_cases:
            with self.subTest(msg=msg):
                self.assertFalse(cli._has_auth_error(CollectorReport(errors=[msg])))

        true_cases = [
            "code=12010101",
            "12001101 token header expired",
            "NotAuthenticatedError: rejected",
            "HTTP 401 from endpoint",
            "Unauthorized access",
            "access token is expired",
        ]
        for msg in true_cases:
            with self.subTest(msg=msg):
                self.assertTrue(cli._has_auth_error(CollectorReport(errors=[msg])))

    def test_write_credentials_file_round_trips_tee_pool_and_keeps_compat(self):
        with tempfile.TemporaryDirectory() as td:
            plain_path = Path(td) / "plain.json"
            plain_creds = Credentials(
                access_token="synth-at-1",
                refresh_token="synth-rt-1",
                uid="u1",
                device_id="d1",
                app_id="a1",
                app_secret="s1",
            )
            write_credentials_file(plain_path, plain_creds)
            plain_data = json.loads(plain_path.read_text(encoding="utf-8"))
            self.assertNotIn("tee_keys", plain_data)
            self.assertEqual(stat.S_IMODE(os.stat(plain_path).st_mode), 0o600)

            tee_path = Path(td) / "tee.json"
            tee_creds = Credentials(
                access_token="synth-at-2",
                refresh_token="synth-rt-2",
                uid="u2",
                device_id="d2",
                app_id="a2",
                app_secret="s2",
                _tee_pool=SecretKeyPool(SYNTH_TEE_KEYS),
            )
            write_credentials_file(tee_path, tee_creds)
            self.assertEqual(stat.S_IMODE(os.stat(tee_path).st_mode), 0o600)
            tee_data = json.loads(tee_path.read_text(encoding="utf-8"))
            self.assertIn("tee_keys", tee_data)

            loaded = load_manual_credentials(tee_path)
            self.assertEqual(loaded.access_token, "synth-at-2")
            self.assertIsNotNone(loaded._tee_pool)
            self.assertEqual(tuple(loaded._tee_pool.keys), SYNTH_TEE_KEYS)

            empty_creds = Credentials(
                access_token="a", refresh_token="r", _tee_pool=SecretKeyPool(())
            )
            with self.assertRaises(ConfigurationError):
                write_credentials_file(Path(td) / "empty.json", empty_creds)

    def test_attempt_auto_refresh_persists_json_with_tee_pool(self):
        with tempfile.TemporaryDirectory() as td:
            cred_file = Path(td) / "creds.json"
            creds = Credentials(
                access_token="old-at",
                refresh_token="old-rt",
                uid="u1",
                device_id="d1",
                app_id="a1",
                app_secret="s1",
                _tee_pool=SecretKeyPool(SYNTH_TEE_KEYS),
            )
            client = SimpleNamespace(credentials=creds)
            report = SimpleNamespace(errors=["code=12010101"])
            args = SimpleNamespace(auto_refresh=True, credentials=str(cred_file))

            def fake_transport(path, body, *, creds, inner_extra):
                return {
                    "code": 200,
                    "data": {
                        "accessToken": "new-at",
                        "refreshToken": "new-rt",
                    },
                }

            outcome = cli._attempt_auto_refresh(
                args, client, report, refresher=TokenRefresher(fake_transport)
            )
            self.assertEqual(outcome, "refreshed")
            self.assertTrue(cred_file.exists())
            reloaded = load_manual_credentials(cred_file)
            self.assertEqual(reloaded.access_token, "new-at")
            self.assertEqual(reloaded.refresh_token, "new-rt")
            self.assertIsNotNone(reloaded._tee_pool)
            self.assertEqual(tuple(reloaded._tee_pool.keys), SYNTH_TEE_KEYS)

    def test_daemon_auto_refresh_prints_fail_closed_notice(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "daemon.db"
            args = cli.build_parser().parse_args([
                "--db", str(db_path), "daemon",
                "--iterations", "1", "--interval", "0", "--auto-refresh",
            ])

            class _StubCollector:
                def __init__(self, client, db):
                    pass

                def run_once(self, energy_days=0):
                    return CollectorReport()

            import io
            from contextlib import redirect_stderr

            err = io.StringIO()
            with mock.patch.object(cli, "_client", return_value=object()), \
                    mock.patch.object(cli, "Collector", _StubCollector), \
                    mock.patch.object(cli.time, "sleep"), \
                    redirect_stderr(err):
                rc = cli.cmd_daemon(args)
            self.assertEqual(rc, 0)
            self.assertIn("TokenRefresher has no default live transport", err.getvalue())


class TestMultiVehicleDaemonIsolation(unittest.TestCase):
    def _seed_two_vehicles(self, db_path: Path):
        db = Database(db_path)
        try:
            db.upsert_vehicle(Vehicle(vin=SYNTH_VIN_A, plate_no="PLATE-A"))
            db.upsert_vehicle(Vehicle(vin=SYNTH_VIN_B, plate_no="PLATE-B"))
            # Car A: charging=1, inside fence (31.0, 121.0), older timestamp
            db.add_state(
                SYNTH_VIN_A,
                VehicleState(
                    battery_soc=60.0,
                    total_mileage=1000.0,
                    fast_charge_port_status=1,
                    latitude=31.0,
                    longitude=121.0,
                ),
                observed_at=1_700_000_000.0,
            )
            db.add_tire_reading(
                SYNTH_VIN_A,
                {"tire_fl": 2.4, "tire_fr": 2.4, "tire_rl": 2.5, "tire_rr": 2.5},
                observed_at=1_700_000_000.0,
            )
            # Car B: charging=0, far outside fence (32.0, 122.0), newer timestamp
            db.add_state(
                SYNTH_VIN_B,
                VehicleState(
                    battery_soc=90.0,
                    total_mileage=5000.0,
                    fast_charge_port_status=0,
                    latitude=32.0,
                    longitude=122.0,
                ),
                observed_at=1_700_000_100.0,
            )
            db.add_tire_reading(
                SYNTH_VIN_B,
                {"tire_fl": 2.8, "tire_fr": 2.8, "tire_rl": 2.9, "tire_rr": 2.9},
                observed_at=1_700_000_100.0,
            )
        finally:
            db.close()

    def test_publish_state_and_display_name_scoped_by_vin(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "multi.db"
            self._seed_two_vehicles(db_path)
            db = Database(db_path)
            try:
                sa = cli._latest_publish_state(db, vin=SYNTH_VIN_A)
                sb = cli._latest_publish_state(db, vin=SYNTH_VIN_B)
                assert sa is not None and sb is not None
                self.assertEqual(sa["soc"], 60.0)
                self.assertEqual(sa["tire_fl"], 2.4)
                self.assertTrue(sa["charging"])
                self.assertEqual(sb["soc"], 90.0)
                self.assertEqual(sb["tire_fl"], 2.8)
                self.assertFalse(sb["charging"])
                self.assertEqual(cli._vehicle_display_name(db, "alias", vin=SYNTH_VIN_A), "PLATE-A")
                self.assertEqual(cli._vehicle_display_name(db, "alias", vin=SYNTH_VIN_B), "PLATE-B")
            finally:
                db.close()

    def test_daemon_geofence_sampler_and_mqtt_are_isolated_per_vin(self):
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "multi.db"
            self._seed_two_vehicles(db_path)
            fence_path = Path(td) / "fences.json"
            FenceSet([
                Fence(id="home", name="Home", lat=31.0, lon=121.0, radius_m=200.0)
            ]).save(fence_path)

            class _StubCollector:
                def __init__(self, client, db):
                    pass

                def run_once(self, energy_days=0):
                    return CollectorReport(states=2)

            published = []

            class _StubAdapter:
                def __init__(self, *args, **kwargs):
                    self.connected = False

                def connect(self):
                    self.connected = True

                def close(self):
                    self.connected = False

            class _StubPublisher:
                def __init__(self, adapter, alias, vehicle_name=None, **kwargs):
                    self.vehicle_name = vehicle_name

                def sync(self, state):
                    published.append((self.vehicle_name, dict(state)))
                    return 1

                def close(self):
                    pass

            args = cli.build_parser().parse_args([
                "--db", str(db_path), "daemon",
                "--iterations", "2", "--interval", "0",
                "--geofence-file", str(fence_path),
                "--sampler-interval", "60",
                "--mqtt-broker", "broker.local", "--mqtt-alias", "fleet",
            ])
            out = io.StringIO()
            sleeps = []
            with mock.patch.object(cli, "_client", return_value=object()), \
                    mock.patch.object(cli, "Collector", _StubCollector), \
                    mock.patch.object(cli, "PahoMqttClientAdapter", _StubAdapter), \
                    mock.patch.object(cli, "StatePublisher", _StubPublisher), \
                    mock.patch.object(cli.time, "sleep", side_effect=sleeps.append), \
                    redirect_stdout(out):
                rc = cli.cmd_daemon(args)

            self.assertEqual(rc, 0)
            text = out.getvalue()
            # Car A enters home once on pass 1; Car B stays outside; no exit/enter ping-pong!
            self.assertEqual(text.count("geofence: enter home"), 1)
            self.assertNotIn("geofence: exit home", text)
            self.assertIn(f"vin={SYNTH_VIN_A}", text)
            # Car A is charging even though Car B has the newer row -> charging mode
            self.assertIn("sampler: mode=charging", text)
            # Single --mqtt-alias stays pinned to sorted first VIN (A / PLATE-A)
            self.assertEqual(len(published), 2)
            self.assertEqual(published[0][0], "PLATE-A")
            self.assertEqual(published[0][1]["soc"], 60.0)
            self.assertEqual(published[1][0], "PLATE-A")
            self.assertEqual(published[1][1]["soc"], 60.0)


class TestCliNewFlagWiring(unittest.TestCase):
    def test_serve_redact_flag_forwarded(self):
        parser = cli.build_parser()
        args_default = parser.parse_args(["serve"])
        self.assertFalse(args_default.redact)
        args_redacted = parser.parse_args(["serve", "--redact"])
        self.assertTrue(args_redacted.redact)

        from xpengmate import server
        with mock.patch.object(server, "serve_forever") as mock_serve:
            rc = cli.cmd_serve(args_redacted)
        self.assertEqual(rc, 0)
        self.assertTrue(mock_serve.call_args.kwargs["redact"])

    def test_sync_pg_full_flag_forwarded(self):
        parser = cli.build_parser()
        args_default = parser.parse_args(["sync-pg"])
        self.assertFalse(args_default.full)
        args_full = parser.parse_args(["sync-pg", "--full"])
        self.assertTrue(args_full.full)

        from xpengmate import pg_sync
        with mock.patch.object(pg_sync, "main", return_value=0) as mock_main:
            rc = cli.cmd_sync_pg(args_full)
        self.assertEqual(rc, 0)
        self.assertIn("--full", mock_main.call_args.args[0])


class TestVaultAndHttpFixes(unittest.TestCase):
    def test_vault_decode_forward_compatible_and_rejects_unknown(self):
        creds = Credentials(access_token="at", refresh_token="rt", uid="u1")
        raw = vault._encode_record(vault.STATUS_OK, creds)
        payload = json.loads(raw.decode("utf-8"))
        # Simulate an older record missing newer optional fields
        payload["fields"].pop("broker_url", None)
        payload["fields"].pop("topics", None)
        status, decoded = vault._decode_record(json.dumps(payload).encode("utf-8"))
        self.assertEqual(status, vault.STATUS_OK)
        self.assertEqual(decoded.access_token, "at")
        self.assertEqual(decoded.broker_url, "")
        self.assertEqual(decoded.topics, [])

        # Unknown field must still fail closed
        payload["fields"]["unexpected_future_secret"] = "boom"
        with self.assertRaises(VaultFormatError):
            vault._decode_record(json.dumps(payload).encode("utf-8"))

    def test_vault_atomic_write_closes_fd_if_fdopen_fails(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "record.xpvault"
            closed_fds = []
            real_close = os.close

            def spy_close(fd):
                closed_fds.append(fd)
                return real_close(fd)

            with mock.patch("xpengmate.vault.os.fdopen", side_effect=OSError("fdopen failed")), \
                    mock.patch("xpengmate.vault.os.close", side_effect=spy_close):
                with self.assertRaises(OSError):
                    vault._atomic_write(target, b"secret")
            self.assertEqual(len(closed_fds), 1)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_vault_docstring_has_no_private_doc_reference(self):
        self.assertNotIn("03-风险与合规红线.md", vault.__doc__ or "")
        self.assertIn("docs/SANITIZATION.md", vault.__doc__ or "")

    def test_default_user_agent_matches_version(self):
        self.assertEqual(http.DEFAULT_USER_AGENT, f"XPengMate/{xpengmate.__version__}")


class TestCliEdgePolish(unittest.TestCase):
    def test_endpoints_json_emits_valid_json(self):
        import io
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli.main(["endpoints", "--json"])
        self.assertEqual(rc, 0)
        items = json.loads(buf.getvalue())
        self.assertIsInstance(items, list)
        names = {item["name"] for item in items}
        self.assertIn("widget_vehicle_state", names)
        self.assertIn("my_vehicles", names)

    def test_geofence_invalid_coords_returns_exit_2_without_traceback(self):
        import io
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "fences.json"
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc = cli.main([
                    "geofence", "add", "--file", str(target),
                    "--id", "bad", "--lat", "999", "--lon", "121",
                ])
            self.assertEqual(rc, 2)
            self.assertIn("lat", err.getvalue())
            err2 = io.StringIO()
            with mock.patch("sys.stderr", err2):
                rc2 = cli.main([
                    "geofence", "add", "--file", str(target),
                    "--id", "bad", "--lat", "31", "--lon", "121",
                    "--radius-m", "-5",
                ])
            self.assertEqual(rc2, 2)
            self.assertIn("radius_m", err2.getvalue())


if __name__ == "__main__":
    unittest.main()
