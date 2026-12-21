"""Grafana PostgreSQL sync script: dry-run, DSN gate, fake-PG upserts.

No real PostgreSQL and no psycopg needed: ``sync.sync`` is exercised
against a fake connection with the psycopg cursor surface, and the CLI
paths that must not touch PostgreSQL (``--dry-run``, missing DSN) are
asserted directly.
"""

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "grafana_pg_sync.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("grafana_pg_sync", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["grafana_pg_sync"] = module
    spec.loader.exec_module(module)
    return module


sync = _load_module()
VIN = "SYNTH-VIN-0001"


@pytest.fixture
def source_db(tmp_path):
    """Minimal mate-shaped SQLite: subset columns, one NULL-key row."""
    path = tmp_path / "mate.db"
    conn = sqlite3.connect(str(path))
    try:
        # No battery_soc column: an older source schema must NULL-fill it.
        conn.execute(
            "CREATE TABLE vehicle_states (vin TEXT, observed_at REAL, "
            "charging INTEGER)")
        conn.executemany(
            "INSERT INTO vehicle_states VALUES (?, ?, ?)",
            [(VIN, 100.0, 1), (VIN, 200.0, 0)])
        conn.execute(
            "CREATE TABLE charging_sessions (id INTEGER, vin TEXT, "
            "started_at REAL, energy_added REAL)")
        conn.executemany(
            "INSERT INTO charging_sessions VALUES (?, ?, ?, ?)",
            [(1, VIN, 150.0, 12.5), (2, VIN, None, 3.0)])
        conn.commit()
    finally:
        conn.close()
    return path


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._conn.executed.append(sql)

    def executemany(self, sql, rows):
        self._conn.batches.append((sql, [tuple(row) for row in rows]))


class _FakePgConn:
    def __init__(self):
        self.executed = []
        self.batches = []
        self.commits = 0
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def test_dry_run_needs_no_dsn(source_db, monkeypatch, capsys):
    monkeypatch.delenv("XPENG_PG_DSN", raising=False)
    rc = sync.main(["--db", str(source_db), "--dry-run",
                    "--tables", "vehicle_states,charging_sessions"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "vehicle_states: 2 row(s), 100.0 .. 200.0" in out
    assert "charging_sessions: 2 row(s)" in out


def test_missing_dsn_is_exit_2(source_db, monkeypatch, capsys):
    monkeypatch.delenv("XPENG_PG_DSN", raising=False)
    rc = sync.main(["--db", str(source_db)])
    assert rc == 2
    assert "XPENG_PG_DSN is not set" in capsys.readouterr().err


def test_missing_source_is_exit_2(tmp_path, monkeypatch):
    monkeypatch.setenv("XPENG_PG_DSN", "postgresql://u:p@h/db")
    assert sync.main(["--db", str(tmp_path / "absent.db"), "--dry-run"]) == 2


def test_unknown_table_is_usage_error(source_db):
    with pytest.raises(SystemExit) as excinfo:
        sync.main(["--db", str(source_db), "--dry-run", "--tables", "nope"])
    assert excinfo.value.code == 2


def test_psycopg_missing_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(ImportError) as excinfo:
        sync._load_psycopg()
    assert "xpeng-mate[postgres]" in str(excinfo.value)


def test_sync_upserts_idempotently_with_fake_pg(source_db):
    source = sync._open_source(str(source_db))
    try:
        pg = _FakePgConn()
        specs = [sync.SPECS_BY_NAME["vehicle_states"],
                 sync.SPECS_BY_NAME["charging_sessions"],
                 sync.SPECS_BY_NAME["trips"]]
        results = sync.sync(source, pg, specs)
    finally:
        source.close()

    assert results["vehicle_states"] == {"synced": 2, "skipped": 0}
    # The NULL started_at row cannot ON CONFLICT-match; it is skipped, never
    # duplicated on re-run.
    assert results["charging_sessions"] == {"synced": 1, "skipped": 1}
    # A table absent from the source still gets its target schema.
    assert results["trips"] == {"synced": 0, "skipped": 0}

    created = "\n".join(pg.executed)
    assert '"battery_soc" DOUBLE PRECISION' in created
    assert 'PRIMARY KEY ("vin", "observed_at")' in created
    assert "CREATE TABLE IF NOT EXISTS \"trips\"" in created

    upserts = {sql: rows for sql, rows in pg.batches}
    state_sql = next(sql for sql in upserts
                     if '"vehicle_states"' in sql)
    assert 'ON CONFLICT ("vin", "observed_at") DO UPDATE' in state_sql
    assert "EXCLUDED.\"battery_soc\"" in state_sql

    spec = sync.SPECS_BY_NAME["vehicle_states"]
    rows = upserts[state_sql]
    assert len(rows) == 2
    assert all(len(row) == len(spec.columns) for row in rows)
    # battery_soc is absent from this source schema: created but NULL-filled.
    assert all(row[spec.columns.index("battery_soc")] is None for row in rows)
    assert rows[0][spec.columns.index("observed_at")] == 100.0


def test_specs_cover_dashboard_columns():
    """The target schema is the contract the dashboards read."""
    states = set(sync.SPECS_BY_NAME["vehicle_states"].columns)
    assert {"vin", "observed_at", "battery_soc", "total_mileage",
            "available_distance", "charging", "hvac_on"} <= states
    sessions = set(sync.SPECS_BY_NAME["charging_sessions"].columns)
    assert {"vin", "started_at", "ended_at", "energy_added", "peak_power",
            "start_soc", "end_soc", "minutes_to_complete", "closed",
            "id"} <= sessions
    samples = set(sync.SPECS_BY_NAME["charging_samples"].columns)
    assert {"vin", "observed_at", "soc", "power"} <= samples
    trips = set(sync.SPECS_BY_NAME["trips"].columns)
    assert {"vin", "trip_id", "start_ts_ms", "distance",
            "energy_per_distance", "max_speed"} <= trips


class _WatermarkCursor(_FakeCursor):
    def __init__(self, conn, watermarks):
        super().__init__(conn)
        self._watermarks = watermarks
        self._last_result = None

    def execute(self, sql, params=None):
        super().execute(sql, params)
        self._last_result = None
        if sql.startswith("SELECT MAX("):
            for table, val in self._watermarks.items():
                if f'FROM "{table}"' in sql:
                    self._last_result = val
                    break

    def fetchone(self):
        return self._last_result


class _WatermarkPgConn(_FakePgConn):
    def __init__(self, watermarks):
        super().__init__()
        self._watermarks = watermarks

    def cursor(self):
        return _WatermarkCursor(self, self._watermarks)


def test_sync_incremental_uses_watermark_and_full_bypasses(source_db):
    source = sync._open_source(str(source_db))
    try:
        pg = _WatermarkPgConn({"vehicle_states": (200.0,)})
        specs = [sync.SPECS_BY_NAME["vehicle_states"]]
        res = sync.sync(source, pg, specs)
        assert res["vehicle_states"] == {"synced": 1, "skipped": 0}
        assert len(pg.batches) == 1
        assert pg.batches[0][1][0][1] == 200.0
        assert any('SELECT MAX("observed_at") FROM "vehicle_states"' in s for s in pg.executed)

        # None / (None,) watermark falls back to full sync.
        for empty_wm in (None, (None,)):
            pg_empty = _WatermarkPgConn({"vehicle_states": empty_wm})
            res_empty = sync.sync(source, pg_empty, specs)
            assert res_empty["vehicle_states"] == {"synced": 2, "skipped": 0}

        # incremental=False skips watermark query entirely.
        pg_full = _WatermarkPgConn({"vehicle_states": (200.0,)})
        res_full = sync.sync(source, pg_full, specs, incremental=False)
        assert res_full["vehicle_states"] == {"synced": 2, "skipped": 0}
        assert not any(s.startswith("SELECT MAX(") for s in pg_full.executed)
    finally:
        source.close()
