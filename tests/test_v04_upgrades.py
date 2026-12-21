"""Unit tests for the v0.4 upgrades:
- Built-in lightweight Web Dashboard (`xpengmate.server` / `xpengmate serve`)
- HTML report TeslaMate-grade offline SVG charts (tire trends, charging curves, trip track map)
- Daemon runtime wiring (`--auto-refresh`, `--geofence-coord-system`) & MQTT reconnect backoff
- CLI subcommands (`sync-pg`, `geofence`, `login`)
- Sanitized self-extraction scripts (`scripts/extract/*`) & `scripts/device_window_prep.py`
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

from xpengmate import cli, server
from xpengmate.auth.refresh import TokenRefresher
from xpengmate.credentials import Credentials
from xpengmate.errors import BusinessCodeError
from xpengmate.geofence import Fence, FenceSet, wgs84_to_gcj02
from xpengmate.models import ChargingSnapshot, Trip, Vehicle, VehicleState
from xpengmate.mqtt_sub import PahoMqttSubscriber
from xpengmate.storage import Database
from xpengmate.webreport import render_html

REPO = Path(__file__).resolve().parents[1]


def _load_script(relpath: str, mod_name: str):
    path = REPO / relpath
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _encode_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


class TestWebDashboardServer(unittest.TestCase):
    def test_dispatch_empty_db_is_safe_and_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "absent.db"
            code, ctype, body = server.dispatch_request(db_path, "/healthz")
            self.assertEqual(code, 200)
            self.assertIn("application/json", ctype)
            data = json.loads(body)
            self.assertTrue(data["ok"])
            self.assertFalse(data["db_exists"])
            self.assertFalse(db_path.exists())

            code, _, body = server.dispatch_request(db_path, "/api/status")
            self.assertEqual(code, 200)
            status = json.loads(body)
            self.assertEqual(status["vehicles"], [])
            self.assertFalse(db_path.exists())

            code, ctype, body = server.dispatch_request(db_path, "/")
            self.assertEqual(code, 200)
            self.assertIn("text/html", ctype)
            self.assertIn("XPengMate Dashboard", body.decode("utf-8"))
            self.assertFalse(db_path.exists())

            code, _, _ = server.dispatch_request(db_path, "/nope")
            self.assertEqual(code, 404)

    def test_dispatch_populated_db_serves_html_and_status_json(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            db = Database(db_path)
            try:
                vin = "SYNTH-VIN-WEB01"
                db.upsert_vehicle(Vehicle(vin=vin, vehicle_type_code="F30", plate_no="TEST-01"))
                db.add_state(
                    vin,
                    VehicleState(
                        battery_soc=82.0,
                        available_distance=410.0,
                        total_mileage=12345.0,
                        latitude=31.2,
                        longitude=121.4,
                    ),
                    observed_at=1_700_000_100.0,
                )
                db.add_tire_reading(vin, {"tire_fl": 2.4, "tire_fr": 2.5, "tire_rl": 2.4, "tire_rr": 2.5})
            finally:
                db.close()

            code, _, body = server.dispatch_request(db_path, "/api/status")
            self.assertEqual(code, 200)
            payload = json.loads(body)
            self.assertEqual(len(payload["vehicles"]), 1)
            v = payload["vehicles"][0]
            self.assertEqual(v["vin"], "SYNTH-VIN-WEB01")
            self.assertEqual(v["model_label"], "G6")
            self.assertAlmostEqual(v["latest_state"]["tires"]["fl"], 2.4)
            self.assertAlmostEqual(v["latest_state"]["latitude"], 31.2)

            code, ctype, html_bytes = server.dispatch_request(db_path, "/?days=0")
            self.assertEqual(code, 200)
            self.assertIn("text/html", ctype)
            html_text = html_bytes.decode("utf-8")
            self.assertIn("SYNTH-VIN-WEB01", html_text)
            self.assertNotIn("<script", html_text.lower())


class TestWebReportNewCharts(unittest.TestCase):
    def test_tire_trend_charging_curve_and_trip_track_svg(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "charts.db")
            try:
                vin = "SYNTH-VIN-CHR01"
                db.upsert_vehicle(Vehicle(vin=vin, vehicle_type_code="E28"))
                t0 = 1_700_000_000.0
                for i in range(4):
                    db.add_state(
                        vin,
                        VehicleState(battery_soc=50.0 + i * 5, total_mileage=1000.0 + i * 10),
                        observed_at=t0 + i * 3600,
                    )
                    db.add_tire_reading(
                        vin,
                        {
                            "tire_fl": 2.30 + i * 0.02,
                            "tire_fr": 2.35 + i * 0.02,
                            "tire_rl": 2.40 + i * 0.01,
                            "tire_rr": 2.42 + i * 0.01,
                        },
                        observed_at=t0 + i * 3600,
                    )
                    db.add_charging_sample(
                        vin,
                        ChargingSnapshot(
                            ts_ms=int((t0 + i * 600) * 1000),
                            soc=40.0 + i * 10,
                            power=65.0 + i * 15,
                        ),
                        observed_at=t0 + i * 600,
                    )
                trip = Trip(
                    trip_id=77,
                    start_ts_ms=int(t0 * 1000),
                    end_ts_ms=int((t0 + 1800) * 1000),
                    track_points=[
                        {"x": 121.1, "y": 31.1},
                        {"x": 121.2, "y": 31.15},
                        {"x": 121.25, "y": 31.22},
                    ],
                )
                db.upsert_trip(vin, trip, detail=True)

                doc = render_html(db, days=0)
            finally:
                db.close()

            self.assertIn("四轮胎压趋势", doc)
            self.assertIn("FL 左前", doc)
            self.assertIn("最近行程离线轨迹", doc)
            self.assertIn("trip #77", doc)
            self.assertIn("<polyline", doc)
            self.assertIn("充电功率曲线", doc)
            self.assertIn("充电 SoC 曲线", doc)
            # Strict offline purity
            self.assertNotIn("<script", doc.lower())
            self.assertNotIn("http://", doc)
            self.assertNotIn("https://", doc)


class TestDaemonAndCliUpgrades(unittest.TestCase):
    def test_auto_refresh_rotates_and_persists_0600_json(self):
        with tempfile.TemporaryDirectory() as td:
            cred_file = Path(td) / "creds.json"
            creds = Credentials(
                access_token="old-access-token-12345678",
                refresh_token="old-refresh-token-12345678",
                uid="999",
                device_id="dev-01",
                app_id="app-01",
                app_secret="sec-01",
            )
            client = SimpleNamespace(credentials=creds)
            report = SimpleNamespace(errors=["HTTP 401 code=12010101 token expired"])
            args = SimpleNamespace(auto_refresh=True, credentials=str(cred_file))

            def fake_transport(path, body, *, creds, inner_extra):
                return {
                    "code": 200,
                    "data": {
                        "accessToken": "new-access-token-87654321",
                        "refreshToken": "new-refresh-token-87654321",
                    },
                }

            outcome = cli._attempt_auto_refresh(
                args, client, report, refresher=TokenRefresher(fake_transport)
            )
            self.assertEqual(outcome, "refreshed")
            self.assertEqual(client.credentials.access_token, "new-access-token-87654321")
            self.assertEqual(client.credentials.refresh_token, "new-refresh-token-87654321")
            self.assertTrue(cred_file.exists())
            self.assertEqual(os.stat(cred_file).st_mode & 0o777, 0o600)

    def test_auto_refresh_classifies_terminal_vs_transient(self):
        creds = Credentials(access_token="a", refresh_token="r")
        client = SimpleNamespace(credentials=creds)
        report = SimpleNamespace(errors=["code=12010101"])
        args = SimpleNamespace(auto_refresh=True, credentials=None)

        def fail_terminal(*_a, **_kw):
            raise BusinessCodeError(12010101, "expired", "/sso/app/v3/token/refresh")

        def fail_transient(*_a, **_kw):
            raise TimeoutError("network blip")

        self.assertEqual(
            cli._attempt_auto_refresh(args, client, report, refresher=TokenRefresher(fail_terminal)),
            "relogin",
        )
        self.assertEqual(
            cli._attempt_auto_refresh(args, client, report, refresher=TokenRefresher(fail_transient)),
            "keep-active",
        )

    def test_geofence_events_honours_gcj02_coord_system(self):
        home_lat, home_lon = 31.23, 121.47
        gcj_lat, gcj_lon = wgs84_to_gcj02(home_lat, home_lon)
        fset = FenceSet([Fence(id="home", name="Home", lat=home_lat, lon=home_lon, radius_m=100.0)])
        row = {"latitude": gcj_lat, "longitude": gcj_lon, "observed_at": 1000.0}
        # Converted GCJ-02 point lands inside the WGS84 fence and triggers enter
        events = cli._geofence_events(fset, row, coord_system="gcj02")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].fence_id, "home")
        self.assertEqual(events[0].kind, "enter")
        # Moving far away triggers exit
        away_lat, away_lon = wgs84_to_gcj02(31.50, 121.80)
        exits = cli._geofence_events(
            fset,
            {"latitude": away_lat, "longitude": away_lon, "observed_at": 1100.0},
            coord_system="gcj02",
        )
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].kind, "exit")

    def test_cli_geofence_add_list_remove_and_gcj02_conversion(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "fences.json"
            gcj_lat, gcj_lon = wgs84_to_gcj02(31.23, 121.47)
            rc = cli.main([
                "geofence", "add",
                "--file", str(f),
                "--id", "home",
                "--name", "My Home",
                "--lat", str(gcj_lat),
                "--lon", str(gcj_lon),
                "--radius-m", "120",
                "--coord-system", "gcj02",
                "--json",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
            loaded = FenceSet.load(f)
            self.assertEqual(len(loaded.fences), 1)
            self.assertAlmostEqual(loaded.fences[0].lat, 31.23, places=4)
            self.assertAlmostEqual(loaded.fences[0].lon, 121.47, places=4)

            self.assertEqual(cli.main(["geofence", "list", "--file", str(f), "--json"]), 0)
            self.assertEqual(
                cli.main(["geofence", "remove", "--file", str(f), "--id", "home", "--json"]),
                0,
            )
            self.assertEqual(len(FenceSet.load(f).fences), 0)

    def test_cli_sync_pg_dry_run_and_login_guide(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            db = Database(db_path)
            db.close()
            self.assertEqual(cli.main(["--db", str(db_path), "sync-pg", "--dry-run"]), 0)
            self.assertEqual(cli.main(["login", "--json"]), 0)

    def test_mqtt_subscriber_reconnect_backoff(self):
        sub = PahoMqttSubscriber("127.0.0.1", 1883, ["xpeng/+/telemetry"])
        self.assertEqual(sub.next_backoff_delay(), 2)
        self.assertEqual(sub.record_disconnect(), 2)
        self.assertEqual(sub.record_disconnect(), 5)
        self.assertEqual(sub.record_disconnect(), 10)
        self.assertEqual(sub.disconnects, 3)
        sub.record_connect_success()
        self.assertEqual(sub.reconnect_attempts, 0)
        self.assertEqual(sub.next_backoff_delay(), 2)


class TestExtractAndDevicePrepScripts(unittest.TestCase):
    def test_parse_mmkv_plaintext_and_encrypted_roundtrip(self):
        mmkv = _load_script("scripts/extract/parse_mmkv.py", "test_parse_mmkv_mod")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample"
            key = b"token_k"
            val = b"synthetic-secret-value-123"
            kv = _encode_varint(len(key)) + key + _encode_varint(len(val)) + val
            region = struct.pack("<I", 0) + kv
            # Plaintext write + CRC
            p.write_bytes(struct.pack("<I", len(region)) + region)
            crc = zlib.crc32(region) & 0xFFFFFFFF
            meta = struct.pack("<III", crc, 3, 1) + (b"\x00" * 16) + struct.pack("<I", len(region))
            (Path(td) / "sample.crc").write_bytes(meta)

            res = mmkv.parse_mmkv_file(p, full=False)
            self.assertTrue(res["crc_valid"])
            self.assertEqual(res["entry_count"], 1)
            self.assertIn("sha256:", res["entries"][0]["value"])  # redacted by default

            # Encrypted roundtrip with synthetic key & IV
            ep = Path(td) / "enc"
            iv = bytes(range(16))
            raw_key = b"testkey1"
            enc_region = mmkv.aes_cfb_encrypt(mmkv._pad_crypt_key(raw_key), iv, region)
            ep.write_bytes(struct.pack("<I", len(enc_region)) + enc_region)
            ecrc = zlib.crc32(enc_region) & 0xFFFFFFFF
            emeta = struct.pack("<III", ecrc, 3, 1) + iv + struct.pack("<I", len(enc_region))
            (Path(td) / "enc.crc").write_bytes(emeta)

            # Without key -> warns ENCRYPTED, 0 entries
            no_key = mmkv.parse_mmkv_file(ep)
            self.assertTrue(no_key["encrypted"])
            self.assertEqual(no_key["entry_count"], 0)
            # With key -> decrypts cleanly
            with_key = mmkv.parse_mmkv_file(ep, full=True, crypt_key=raw_key)
            self.assertTrue(with_key["decrypted"])
            self.assertEqual(with_key["entries"][0]["value"], val.decode("utf-8"))

    def test_extract_tee_mmkv_parses_synthetic_container(self):
        tee = _load_script("scripts/extract/extract_tee_mmkv.py", "test_extract_tee_mod")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tee"
            k = b"XmartV1LocalKey0"
            v = b"AAAAAAAAAAAAAAAAAAAAAA=="
            inner = _encode_varint(len(v)) + v
            rec = _encode_varint(len(k)) + k + _encode_varint(len(inner)) + inner
            buf = struct.pack("<II", len(rec), 0) + rec
            p.write_bytes(buf)
            view, records, _ = tee.load_fields(str(p))
            self.assertEqual(len(records), 1)
            self.assertIn("XmartV1LocalKey0", view)

            # Standard MMKV v3 page-padded file: actual_size includes the 4-byte
            # item-size holder at [4:8], followed by non-zero stale bytes past
            # 4 + actual_size (must not overrun by 4 bytes).
            p_v3 = Path(td) / "tee_v3"
            actual_size = 4 + len(rec)
            stale_tail = b"\xff\xff\xff\xff" + b"\x00" * 128
            buf_v3 = struct.pack("<II", actual_size, 0x12345678) + rec + stale_tail
            p_v3.write_bytes(buf_v3)
            view_v3, records_v3, _ = tee.load_fields(str(p_v3))
            self.assertEqual(len(records_v3), 1)
            self.assertIn("XmartV1LocalKey0", view_v3)

    def test_parse_ios_creds_aes_ecb_and_no_hardcoded_key(self):
        ios = _load_script("scripts/extract/parse_ios_creds.py", "test_parse_ios_mod")
        with tempfile.TemporaryDirectory() as td:
            plist_path = Path(td) / "group.xiaopeng.cookie.plist"
            synth_key = "UnitTestKey"
            ct = ios.aes_ecb_encrypt(b"synthetic-token-abcdef", ios.appgroup_key_bytes(synth_key, 16))
            plist_path.write_bytes(plistlib.dumps({"kXPAppGroupCookiesKeyAccessToken": ct}))

            # Without key: warns, stays undecrypted
            r_no_key = ios.parse_plist(plist_path)
            self.assertTrue(any("XPENG_APPGROUP_KEY" in w for w in r_no_key["warnings"]))

            # With key: decrypts & redacts by default
            r_redacted = ios.parse_plist(plist_path, appgroup_key=synth_key, full=False)
            self.assertTrue(r_redacted["entries"][0]["decrypted"])
            self.assertIn("sha256:", r_redacted["entries"][0]["value"])

            r_full = ios.parse_plist(plist_path, appgroup_key=synth_key, full=True)
            self.assertEqual(r_full["entries"][0]["value"], "synthetic-token-abcdef")

    def test_no_device_pull_script_and_agent_prompt_documented(self):
        repo = Path(__file__).resolve().parents[1]
        self.assertFalse((repo / "scripts" / "extract" / "device_pull_manifest.py").exists())
        guide = (repo / "docs" / "research" / "credential-storage-and-pipeline.md").read_text(encoding="utf-8")
        self.assertIn("credentials.json", guide)
        self.assertIn("xpengmate --credentials", guide)
        readme = (repo / "README.md").read_text(encoding="utf-8")
        self.assertIn("AI Agent", readme)
        self.assertNotIn("device_pull_manifest", readme)

    def test_device_window_prep_init_and_redline_check(self):
        prep = _load_script("scripts/device_window_prep.py", "test_prep_mod")
        self.assertTrue(prep.check_control_gate_env({})["fail_closed"])
        self.assertFalse(
            prep.check_control_gate_env({"XPENG_CONTROL_ENABLED": "1"})["fail_closed"]
        )
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td) / "window-01"
            info = prep.init_staging(staging)
            self.assertEqual(os.stat(staging).st_mode & 0o777, 0o700)
            for f in info["files"]:
                self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
            self.assertTrue(prep.verify_redline(staging)["clean"])

            # Inject a synthetic R6 private IP and verify scanner catches it
            (staging / "leak.txt").write_text("host=" + "192.168." + "9.9\n", encoding="utf-8")
            self.assertFalse(prep.verify_redline(staging)["clean"])

    def test_extract_from_package_apk_dex_ipa_and_hex_decoder(self):
        pkg = _load_script("scripts/extract/extract_from_package.py", "test_extract_pkg_mod")

        # 1. Hex char array decoder (single-hex and double-hex)
        self.assertEqual(pkg.decode_hex_char_table(["61", "62", "63"]), "abc")
        self.assertEqual(pkg.decode_hex_char_table(["36", "31", "36", "32"]), "ab")

        # Build a minimal valid synthetic Dalvik DEX 035 string pool
        strings = [
            "APP_ID",
            "com.xiaopeng.mycarinfo",
            "APP_SECRET",
            "SYNTHSECRETVALUE99",
            "https://apigw.dm.xiaopeng.com",
            "/sp-vowner-mapp/p/api/vehicle/v1/heartbeat",
            "XP_TOKEN_INSTANCE",
        ]
        header_size = 112
        ids_off = header_size
        data_off = ids_off + len(strings) * 4
        offsets = []
        str_blob = bytearray()
        for s in strings:
            offsets.append(data_off + len(str_blob))
            raw = s.encode("utf-8")
            str_blob.extend(_encode_varint(len(s)))
            str_blob.extend(raw + b"\x00")
        dex_hdr = bytearray(header_size)
        dex_hdr[0:8] = b"dex\n035\x00"
        struct.pack_into("<II", dex_hdr, 56, len(strings), ids_off)
        dex_bytes = bytes(dex_hdr) + struct.pack(f"<{len(offsets)}I", *offsets) + bytes(str_blob)

        with tempfile.TemporaryDirectory() as td:
            # 2. Synthetic APK inspection + 0600 env/json emission
            apk_path = Path(td) / "synthetic.apk"
            with zipfile.ZipFile(apk_path, "w") as zf:
                zf.writestr("classes.dex", dex_bytes)
            res = pkg.inspect_package(apk_path, full=False)
            self.assertEqual(res["kind"], "apk")
            self.assertFalse(res["likely_packed"])
            self.assertIn("https://apigw.dm.xiaopeng.com", res["signals"]["api_hosts"])
            self.assertIn(
                "/sp-vowner-mapp/p/api/vehicle/v1/heartbeat", res["signals"]["api_paths"]
            )
            self.assertIn("XP_TOKEN_INSTANCE", res["signals"]["mmkv_instances"])
            # Candidate secret is redacted by default
            self.assertTrue(res["candidates"]["app_secret_candidates"])
            self.assertIn("sha256:", res["candidates"]["app_secret_candidates"][0])

            env_out = Path(td) / "local.env"
            json_out = Path(td) / "creds.json"
            self.assertEqual(
                pkg.main([str(apk_path), "--full", "--emit-env", str(env_out), "--emit-json", str(json_out)]),
                0,
            )
            self.assertEqual(os.stat(env_out).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(json_out).st_mode & 0o777, 0o600)
            self.assertIn("XPENG_APP_SECRET=SYNTHSECRETVALUE99", env_out.read_text(encoding="utf-8"))

            # 3. Synthetic IPA with FairPlay cryptid=1 -> refuses binary scan honestly
            def _make_macho(cryptid: int, tail: bytes = b"") -> bytes:
                # 64-bit Mach-O header (32B) + LC_ENCRYPTION_INFO_64 (24B)
                hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 1, 24, 0, 0)
                lc = struct.pack("<IIIIII", 0x2C, 24, 0x4000, 0x1000, cryptid, 0)
                return hdr + lc + tail

            ipa_enc = Path(td) / "fairplay.ipa"
            info_plist = plistlib.dumps({
                "CFBundleIdentifier": "com.xiaopeng.XiaoPengQiChe",
                "CFBundleExecutable": "AppBin",
                "CFBundleShortVersionString": "5.0.0",
            })
            with zipfile.ZipFile(ipa_enc, "w") as zf:
                zf.writestr("Payload/Demo.app/Info.plist", info_plist)
                zf.writestr(
                    "Payload/Demo.app/AppBin",
                    _make_macho(1, b"https://hidden.xiaopeng.com"),
                )
                zf.writestr(
                    "Payload/Demo.app/main.jsbundle",
                    'const api = "/sso/app/v3/token/refresh"; const g = "group.xiaopeng.cookie";',
                )
            r_enc = pkg.inspect_package(ipa_enc)
            self.assertEqual(r_enc["kind"], "ipa")
            self.assertTrue(r_enc["macho"]["encrypted"])
            self.assertEqual(r_enc["macho"]["cryptid"], 1)
            self.assertNotIn("https://hidden.xiaopeng.com", r_enc["signals"]["api_hosts"])
            self.assertIn("/sso/app/v3/token/refresh", r_enc["signals"]["api_paths"])
            self.assertIn("group.xiaopeng.cookie", r_enc["signals"]["app_groups"])

            # 4. Synthetic IPA with cryptid=0 -> scans unencrypted binary strings & appgroup key candidate
            ipa_plain = Path(td) / "plain.ipa"
            with zipfile.ZipFile(ipa_plain, "w") as zf:
                zf.writestr("Payload/Demo.app/Info.plist", info_plist)
                zf.writestr(
                    "Payload/Demo.app/AppBin",
                    _make_macho(
                        0,
                        b"\x00https://apigw.dm.xiaopeng.com\x00"
                        b"group.xiaopeng.cookie\x00SynthAppKey9\x00"
                        b"kXPAppGroupCookiesKeyAccessToken\x00",
                    ),
                )
            r_plain = pkg.inspect_package(ipa_plain, full=True)
            self.assertFalse(r_plain["macho"]["encrypted"])
            self.assertIn("https://apigw.dm.xiaopeng.com", r_plain["signals"]["api_hosts"])
            self.assertIn("kXPAppGroupCookiesKeyAccessToken", r_plain["signals"]["cookie_keys"])
            self.assertIn("SynthAppKey9", r_plain["candidates"]["appgroup_key_candidates"])

            # 5. One-shot IPA + synthetic unencrypted iOS backup -> full 0600 .env & credentials.json
            import hashlib as _hl
            import sqlite3 as _sq
            from xpengmate.auth.backup import APP_GROUP_DOMAIN, APP_GROUP_PLIST_PATH
            from xpengmate.auth.ios import load_appgroup_credentials
            from xpengmate.crypto import ecb_encrypt, normalize_appgroup_key
            from xpengmate.errors import ConfigurationError

            bk = Path(td) / "ios_backup"
            bk.mkdir()
            key128 = normalize_appgroup_key("SynthAppKey9")[0]
            enc_plist = plistlib.dumps({
                "kXPAppGroupCookiesKeyAccessToken": ecb_encrypt(key128, b"SYNTH-AT-TOKEN-000123456"),
                "kXPAppGroupCookiesKeyRefreshToken": ecb_encrypt(key128, b"SYNTH-RT-TOKEN-000654321"),
                "kXPAppGroupCookiesKeyUid": ecb_encrypt(key128, b"1000999"),
            }, fmt=plistlib.FMT_BINARY)
            # Fail-closed when XPENG_APPGROUP_KEY is absent
            raw_plist_file = Path(td) / "enc.plist"
            raw_plist_file.write_bytes(enc_plist)
            with self.assertRaises(ConfigurationError):
                load_appgroup_credentials(raw_plist_file, environ={})

            fid = _hl.sha1(f"{APP_GROUP_DOMAIN}-{APP_GROUP_PLIST_PATH}".encode()).hexdigest()
            blob_p = bk / fid[:2] / fid
            blob_p.parent.mkdir(parents=True)
            blob_p.write_bytes(enc_plist)
            (bk / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
            conn = _sq.connect(bk / "Manifest.db")
            conn.execute(
                "CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)"
            )
            conn.execute(
                "INSERT INTO Files VALUES (?, ?, ?, 1, NULL)",
                (fid, APP_GROUP_DOMAIN, APP_GROUP_PLIST_PATH),
            )
            conn.commit()
            conn.close()

            combo_env = Path(td) / "combo.env"
            combo_json = Path(td) / "combo.json"
            self.assertEqual(
                pkg.main([
                    str(ipa_plain), "--full",
                    "--backup", str(bk),
                    "--emit-env", str(combo_env),
                    "--emit-json", str(combo_json),
                ]),
                0,
            )
            env_txt = combo_env.read_text(encoding="utf-8")
            self.assertIn("XPENG_APPGROUP_KEY=SynthAppKey9", env_txt)
            self.assertIn("XPENG_ACCESS_TOKEN=SYNTH-AT-TOKEN-000123456", env_txt)
            self.assertIn("XPENG_UID=1000999", env_txt)
            self.assertEqual(os.stat(combo_env).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
