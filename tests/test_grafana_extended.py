"""Tests for extended TeslaMate-style Grafana dashboards and server analytics."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xpengmate import pg_sync, server
from xpengmate.models import Vehicle, VehicleState
from xpengmate.storage import Database

from tests.test_grafana_dashboards import (
    DASHBOARD_PANEL_TYPES,
    DS_PLACEHOLDER,
    check_sql,
    iter_sql,
    parse_schema,
)

REPO = Path(__file__).resolve().parents[1]
DASH_DIR = REPO / "grafana" / "dashboards"
STORAGE_PY = REPO / "src" / "xpengmate" / "storage.py"

NEW_DASHBOARDS = ("vampire-drain", "battery-health", "charging-stats")
PG_SCHEMA = {spec.name: set(spec.columns) for spec in pg_sync.TABLE_SPECS}


class TestExtendedGrafanaDashboards(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.storage_schema = parse_schema(STORAGE_PY.read_text(encoding="utf-8"))
        cls.all_dashboards = {
            p.stem: json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(DASH_DIR.glob("*.json"))
        }
        cls.new_dashboards = {
            name: cls.all_dashboards[name] for name in NEW_DASHBOARDS
        }

    def test_files_exist_and_unique_uids_titles(self) -> None:
        for name in NEW_DASHBOARDS:
            self.assertIn(name, self.all_dashboards)
        uids = [d["uid"] for d in self.all_dashboards.values()]
        titles = [d["title"] for d in self.all_dashboards.values()]
        self.assertEqual(len(set(uids)), len(uids))
        self.assertEqual(len(set(titles)), len(titles))

    def test_structure_datasource_templating_and_panels(self) -> None:
        for name, dash in self.new_dashboards.items():
            with self.subTest(dashboard=name):
                self.assertRegex(dash.get("uid", ""), r"^xpeng-[a-z]+$")
                self.assertTrue(dash.get("title"))
                self.assertEqual(dash.get("schemaVersion"), 39)
                self.assertTrue(dash.get("panels"))

                vars_list = dash.get("templating", {}).get("list", [])
                self.assertEqual([v["name"] for v in vars_list], ["vin"])
                self.assertEqual(vars_list[0]["type"], "query")
                self.assertEqual(vars_list[0]["datasource"]["uid"], DS_PLACEHOLDER)

                ids = [p["id"] for p in dash["panels"]]
                self.assertEqual(len(set(ids)), len(ids))
                for panel in dash["panels"]:
                    self.assertIn(panel.get("type"), DASHBOARD_PANEL_TYPES)
                    self.assertTrue(panel.get("title"))
                    self.assertEqual(panel["datasource"]["uid"], DS_PLACEHOLDER)
                    grid = panel["gridPos"]
                    self.assertGreaterEqual(grid["x"], 0)
                    self.assertLessEqual(grid["x"] + grid["w"], 24)
                    self.assertTrue(panel["targets"])
                    for target in panel["targets"]:
                        sql = target["rawSql"]
                        self.assertIn("${vin", sql)
                        if target.get("format") == "time_series":
                            self.assertRegex(
                                sql, r"SELECT\s+to_timestamp\([^)]+\)\s+AS\s+time\b"
                            )

    def test_sql_matches_storage_and_pg_sync_schemas(self) -> None:
        for name, dash in self.new_dashboards.items():
            for where, sql in iter_sql(dash):
                with self.subTest(dashboard=name, where=where):
                    self.assertEqual(check_sql(sql, self.storage_schema), [], sql)
                    self.assertEqual(check_sql(sql, PG_SCHEMA), [], sql)

    def test_topic_specific_queries(self) -> None:
        vampire_sql = "\n".join(sql for _, sql in iter_sql(self.new_dashboards["vampire-drain"]))
        self.assertIn("charging = 0", vampire_sql)
        self.assertIn("hvac_on", vampire_sql)
        self.assertIn("driver_door_lock_st", vampire_sql)
        self.assertIn("parking_consumption", vampire_sql)

        battery_sql = "\n".join(sql for _, sql in iter_sql(self.new_dashboards["battery-health"]))
        self.assertIn("available_distance / NULLIF(battery_soc / 100.0, 0)", battery_sql)
        self.assertIn("MAX(total_mileage) - MIN(total_mileage)", battery_sql)
        self.assertIn("YYYY-MM", battery_sql)

        charging_sql = "\n".join(sql for _, sql in iter_sql(self.new_dashboards["charging-stats"]))
        self.assertIn("charging_sessions", charging_sql)
        self.assertIn("charging_samples", charging_sql)
        self.assertIn("voltage", charging_sql)
        self.assertIn("current", charging_sql)
        self.assertIn("peak_power", charging_sql)
        self.assertIn("energy_added", charging_sql)
        self.assertTrue(re.search(r"duration_min|minutes_to_complete", charging_sql))


class TestServerStatusAnalytics(unittest.TestCase):
    def _seed_db(self, db_path: Path) -> None:
        db = Database(db_path)
        try:
            db.upsert_vehicle(
                Vehicle(vin="SYNTH-VIN-EXT001", vehicle_type_code="F30", plate_no="EXT-999")
            )
            db.add_state(
                "SYNTH-VIN-EXT001",
                VehicleState(
                    battery_soc=80.0,
                    available_distance=400.0,
                    total_mileage=10000.0,
                    latitude=31.2304,
                    longitude=121.4737,
                ),
                observed_at=1_700_000_200.0,
            )
        finally:
            db.close()

    def test_status_without_summary_fn_is_backward_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            self._seed_db(db_path)
            with mock.patch.object(server, "_load_teslamate_summary_fn", return_value=None):
                payload = server.build_status_payload(db_path, redact=False)
            self.assertEqual(len(payload["vehicles"]), 1)
            v = payload["vehicles"][0]
            self.assertEqual(v["vin"], "SYNTH-VIN-EXT001")
            self.assertEqual(v["plate_no"], "EXT-999")
            self.assertNotIn("analytics", v)

    def test_status_attaches_analytics_and_redacts_strictly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            self._seed_db(db_path)

            def fake_summary(db: Database, *, vin: str) -> dict:
                return {
                    "vin": vin,
                    "plate_no": "EXT-999",
                    "note": f"vehicle {vin} plate EXT-999",
                    "estimated_full_range_km": 500.0,
                    "last_point": {"lat": 31.2304, "lon": 121.4737, "label": vin},
                    "sessions": [{"energy_added": 42.5, "lng": 121.4737}],
                }

            with mock.patch.object(server, "_load_teslamate_summary_fn", return_value=fake_summary):
                plain = server.build_status_payload(db_path, redact=False)
                v_plain = plain["vehicles"][0]
                self.assertEqual(v_plain["analytics"]["estimated_full_range_km"], 500.0)
                self.assertEqual(v_plain["analytics"]["vin"], "SYNTH-VIN-EXT001")

                code, _, body = server.dispatch_request(db_path, "/api/status", redact=True)
                self.assertEqual(code, 200)
                raw_text = body.decode("utf-8")
                self.assertNotIn("SYNTH-VIN-EXT001", raw_text)
                self.assertNotIn("EXT-999", raw_text)
                self.assertNotIn("31.2304", raw_text)
                self.assertNotIn("121.4737", raw_text)

                redacted = json.loads(raw_text)
                self.assertTrue(redacted["redacted"])
                va = redacted["vehicles"][0]["analytics"]
                self.assertEqual(va["estimated_full_range_km"], 500.0)
                self.assertEqual(va["vin"], "SYNT***T001")
                self.assertIsNone(va["plate_no"])
                self.assertIsNone(va["last_point"]["lat"])
                self.assertIsNone(va["last_point"]["lon"])
                self.assertIsNone(va["sessions"][0]["lng"])

    def test_status_tolerates_failing_summary_fn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            self._seed_db(db_path)

            def boom(db: Database, *, vin: str) -> dict:
                raise RuntimeError("analytics boom")

            with mock.patch.object(server, "_load_teslamate_summary_fn", return_value=boom):
                payload = server.build_status_payload(db_path, redact=False)
            self.assertTrue(payload["ok"])
            self.assertEqual(len(payload["vehicles"]), 1)
            self.assertNotIn("analytics", payload["vehicles"][0])


if __name__ == "__main__":
    unittest.main()
