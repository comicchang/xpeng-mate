"""Regression tests for P0 Docker, Web dashboard, SQLite read-only, Grafana and pg_sync fixes."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xpengmate import pg_sync, server
from xpengmate.errors import SchemaVersionError
from xpengmate.models import Vehicle, VehicleState
from xpengmate.storage import SCHEMA_VERSION, Database

REPO = Path(__file__).resolve().parents[1]
COMPOSE_YML = REPO / "docker-compose.yml"
DATASOURCES_YML = REPO / "grafana" / "provisioning" / "datasources.yml"
DASH_DIR = REPO / "grafana" / "dashboards"


def _service_blocks(compose_text: str) -> dict:
    """Minimal indentation parser for top-level ``services:`` blocks."""
    lines = compose_text.splitlines()
    blocks = {}
    in_services = False
    current = None
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = raw.strip() == "services:"
            current = None
            continue
        if not in_services:
            continue
        if indent == 2 and raw.strip().endswith(":"):
            current = raw.strip()[:-1]
            blocks[current] = []
        elif current is not None:
            blocks[current].append(raw)
    return {name: "\n".join(body) for name, body in blocks.items()}


class TestDatabaseReadOnlyMode(unittest.TestCase):
    def test_missing_file_raises_without_creating_parent(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nested" / "absent.db"
            with self.assertRaises(FileNotFoundError):
                Database(missing, read_only=True)
            self.assertFalse(missing.exists())
            self.assertFalse(missing.parent.exists())

    def test_reads_succeed_and_writes_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            writer = Database(db_path)
            writer.upsert_vehicle(Vehicle(vin="SYNTH-VIN-RO001", plate_no="TEST-RO"))
            writer.close()

            ro = Database(db_path, read_only=True)
            try:
                rows = ro.vehicles()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["vin"], "SYNTH-VIN-RO001")
                with self.assertRaises(sqlite3.OperationalError):
                    ro._conn.execute("DELETE FROM vehicles")
            finally:
                ro.close()

    def test_missing_meta_table_is_skipped_in_read_only_mode(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "bare.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE vehicles (vin TEXT PRIMARY KEY)")
            conn.commit()
            conn.close()

            ro = Database(db_path, read_only=True)
            try:
                self.assertEqual(ro._conn.execute("SELECT COUNT(*) FROM vehicles").fetchone()[0], 0)
            finally:
                ro.close()

    def test_read_only_does_not_migrate_or_change_journal_mode(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
            conn.execute("CREATE TABLE vehicle_states (vin TEXT, observed_at REAL)")
            conn.commit()
            mode_before = conn.execute("PRAGMA journal_mode").fetchone()[0]
            conn.close()

            ro = Database(db_path, read_only=True)
            try:
                cols = {r["name"] for r in ro._conn.execute("PRAGMA table_info(vehicle_states)")}
                self.assertNotIn("server_ts_unit", cols)
                ver = ro._conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()[0]
                self.assertEqual(ver, "1")
                mode_after = ro._conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode_after, mode_before)
            finally:
                ro.close()

    def test_newer_schema_version_refused_and_closed(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "future.db"
            db = Database(db_path)
            db._conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'",
                (str(SCHEMA_VERSION + 5),),
            )
            db.close()

            with self.assertRaises(SchemaVersionError):
                Database(db_path, read_only=True)


class TestServerReadOnlyAndRedact(unittest.TestCase):
    def _seed_db(self, db_path: Path) -> None:
        db = Database(db_path)
        try:
            db.upsert_vehicle(Vehicle(vin="SYNTH-VIN-LONG01", vehicle_type_code="F30", plate_no="PLATE-01"))
            db.add_state(
                "SYNTH-VIN-LONG01",
                VehicleState(
                    battery_soc=76.5,
                    available_distance=380.0,
                    total_mileage=5432.1,
                    latitude=31.23,
                    longitude=121.47,
                ),
                observed_at=1_700_000_500.0,
            )
            db.upsert_vehicle(Vehicle(vin="SHORT1", vehicle_type_code="E28", plate_no="PLATE-02"))
        finally:
            db.close()

    def test_status_and_html_open_database_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            self._seed_db(db_path)
            seen = []
            real_db = server.Database

            def spy(path, *args, **kwargs):
                seen.append(kwargs.get("read_only", False))
                return real_db(path, *args, **kwargs)

            with mock.patch.object(server, "Database", side_effect=spy):
                code1, _, _ = server.dispatch_request(db_path, "/api/status")
                code2, _, _ = server.dispatch_request(db_path, "/?days=0")
            self.assertEqual(code1, 200)
            self.assertEqual(code2, 200)
            self.assertEqual(seen, [True, True])

    def test_redact_masks_vin_plate_and_coordinates(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            self._seed_db(db_path)

            plain = server.build_status_payload(db_path, redact=False)
            self.assertNotIn("redacted", plain)
            by_vin_plain = {v["vin"]: v for v in plain["vehicles"]}
            self.assertEqual(by_vin_plain["SYNTH-VIN-LONG01"]["plate_no"], "PLATE-01")
            self.assertAlmostEqual(by_vin_plain["SYNTH-VIN-LONG01"]["latest_state"]["latitude"], 31.23)

            code, _, body = server.dispatch_request(db_path, "/api/status", redact=True)
            self.assertEqual(code, 200)
            redacted = json.loads(body)
            self.assertTrue(redacted["redacted"])
            by_vin = {v["vin"]: v for v in redacted["vehicles"]}
            self.assertIn("SYNT***NG01", by_vin)
            self.assertIn("***", by_vin)
            long_v = by_vin["SYNT***NG01"]
            self.assertIsNone(long_v["plate_no"])
            self.assertIsNone(long_v["latest_state"]["latitude"])
            self.assertIsNone(long_v["latest_state"]["longitude"])
            self.assertAlmostEqual(long_v["latest_state"]["battery_soc"], 76.5)
            self.assertEqual(long_v["counts"]["states"], 1)
            self.assertIsNone(by_vin["***"]["plate_no"])

    def test_redact_on_missing_db_sets_flag(self):
        with tempfile.TemporaryDirectory() as td:
            payload = server.build_status_payload(Path(td) / "absent.db", redact=True)
            self.assertTrue(payload["redacted"])
            self.assertFalse(payload["db_exists"])
            self.assertEqual(payload["vehicles"], [])

    def test_build_server_passes_redact_to_handler(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            self._seed_db(db_path)
            httpd = server.build_server(db_path, host="127.0.0.1", port=0, redact=True)
            try:
                class _FakeSock:
                    def __init__(self, raw: bytes) -> None:
                        self._in = io.BytesIO(raw)
                        self.out = io.BytesIO()

                    def makefile(self, mode: str, *args, **kwargs):
                        return self._in if "r" in mode else self.out

                    def sendall(self, data: bytes) -> None:
                        self.out.write(data)

                    def close(self) -> None:
                        return None

                sock = _FakeSock(b"GET /api/status HTTP/1.1\r\nHost: localhost\r\n\r\n")
                httpd.RequestHandlerClass(sock, ("127.0.0.1", 0), httpd)
                header, body = sock.out.getvalue().decode("utf-8").split("\r\n\r\n", 1)
                self.assertIn("200 OK", header)
                data = json.loads(body)
                self.assertTrue(data["redacted"])
                self.assertTrue(all(v["plate_no"] is None for v in data["vehicles"]))
            finally:
                httpd.server_close()


class TestDockerComposeP0Fixes(unittest.TestCase):
    def test_compose_services_build_volumes_command_and_bind_addr(self):
        services = _service_blocks(COMPOSE_YML.read_text(encoding="utf-8"))
        for name in ("pg-sync", "web"):
            block = services[name]
            self.assertIn("build:", block, name)
            self.assertIn("dockerfile: Dockerfile", block, name)
            self.assertIn("collector-data:/data", block, name)
            self.assertNotIn("collector-data:/data:ro", block, name)

        pg_sync_block = services["pg-sync"]
        self.assertIn("xpengmate --db /data/xpengmate.db sync-pg", pg_sync_block)
        self.assertNotIn("grafana_pg_sync.py", pg_sync_block)

        self.assertIn("${XPENG_BIND_ADDR:-127.0.0.1}:${XPENG_GRAFANA_PORT:-3000}:3000", services["grafana"])
        self.assertIn("${XPENG_BIND_ADDR:-127.0.0.1}:${XPENG_MQTT_PORT:-1883}:1883", services["mosquitto"])
        self.assertIn("${XPENG_BIND_ADDR:-127.0.0.1}:${XPENG_WEB_PORT:-8080}:8080", services["web"])


class TestGrafanaTimeSeriesAndDatasource(unittest.TestCase):
    def test_datasource_and_time_series_queries(self):
        ds_text = DATASOURCES_YML.read_text(encoding="utf-8")
        self.assertIn("uid: xpeng-postgres", ds_text)
        self.assertNotIn("${DS_XPENG_POSTGRES}", ds_text)

        for path in sorted(DASH_DIR.glob("*.json")):
            raw_text = path.read_text(encoding="utf-8")
            self.assertNotIn("${DS_XPENG_POSTGRES}", raw_text, path.name)
            dash = json.loads(raw_text)
            for panel in dash["panels"]:
                for target in panel["targets"]:
                    if target.get("format") == "time_series":
                        sql = target["rawSql"]
                        with self.subTest(dashboard=path.name, panel=panel["id"]):
                            self.assertIn("AS time", sql)
                            self.assertRegex(sql, r"SELECT\s+to_timestamp\([^)]+\)\s+AS\s+time\b")


class TestPgSyncCliAndIncremental(unittest.TestCase):
    def test_parser_full_flag(self):
        parser = pg_sync.build_parser()
        self.assertFalse(parser.parse_args([]).full)
        self.assertTrue(parser.parse_args(["--full"]).full)

    def test_incremental_sync_fetches_boundary_and_newer_rows(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "inc.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE vehicle_states (vin TEXT, observed_at REAL, battery_soc REAL)")
            conn.executemany(
                "INSERT INTO vehicle_states VALUES (?, ?, ?)",
                [
                    ("SYNTH-VIN-INC01", 100.0, 40.0),
                    ("SYNTH-VIN-INC01", 200.0, 50.0),
                    ("SYNTH-VIN-INC01", 300.0, 60.0),
                ],
            )
            conn.commit()
            conn.close()

            class _Cur:
                def __init__(self, parent):
                    self._parent = parent
                    self._row = None

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def execute(self, sql, params=None):
                    self._parent.executed.append(sql)
                    self._row = (200.0,) if sql.startswith("SELECT MAX(") else None

                def fetchone(self):
                    return self._row

                def executemany(self, sql, rows):
                    self._parent.batches.append([tuple(r) for r in rows])

            class _Conn:
                def __init__(self):
                    self.executed = []
                    self.batches = []

                def cursor(self):
                    return _Cur(self)

                def commit(self):
                    return None

            source = pg_sync._open_source(str(db_path))
            try:
                fake_pg = _Conn()
                spec = pg_sync.SPECS_BY_NAME["vehicle_states"]
                out = pg_sync.sync(source, fake_pg, [spec], incremental=True)
            finally:
                source.close()

            self.assertEqual(out["vehicle_states"], {"synced": 2, "skipped": 0})
            self.assertEqual(len(fake_pg.batches), 1)
            obs_idx = spec.columns.index("observed_at")
            self.assertEqual([r[obs_idx] for r in fake_pg.batches[0]], [200.0, 300.0])


if __name__ == "__main__":
    unittest.main()
