"""Sync the xpeng-mate SQLite database into PostgreSQL for Grafana dashboards.

Shared implementation backing both ``xpengmate sync-pg`` and the standalone
``scripts/grafana_pg_sync.py`` wrapper. Reads the SQLite tables queried by
``grafana/dashboards/*.json`` read-only and upserts them idempotently into
PostgreSQL. ``psycopg`` is imported lazily so core installs stay dependency-free.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ENV_DSN = "XPENG_PG_DSN"
INSTALL_HINT = (
    "psycopg is not installed; install the optional extra with "
    "\"pip install 'xpeng-mate[postgres]'\" "
    "(or \"pip install 'psycopg[binary]>=3.1'\")"
)

_INT_COLUMNS = frozenset({
    "id", "trip_id", "seq", "duration_ms", "minutes_to_complete", "closed",
    "detail_fetched", "relation_type", "is_owner", "charging",
    "driver_door_lock_st", "hvac_on", "ok", "rows", "server_ts_ms", "ts_ms",
    "start_ts_ms", "end_ts_ms", "start_ms", "end_ms",
})
_REAL_COLUMNS = frozenset({
    "total_mileage", "available_distance", "battery_soc", "observed_at",
    "first_seen_at", "last_seen_at", "tire_fl", "tire_fr", "tire_rl",
    "tire_rr", "tire_updated_at", "latitude", "longitude", "started_at",
    "ended_at", "start_soc", "end_soc", "peak_power", "energy_added",
    "distance", "assisted_distance", "avg_speed", "max_speed",
    "energy_per_distance", "soc", "power", "current", "voltage",
    "total_consumption", "drive_consumption", "parking_consumption",
    "recycled_energy", "drive_mileage", "consumption", "avg_power",
})


@dataclass(frozen=True)
class TableSpec:
    """One synced table: dashboard columns, conflict key, range column."""

    name: str
    columns: Tuple[str, ...]
    key: Tuple[str, ...]
    time_column: Optional[str] = None


TABLE_SPECS: Tuple[TableSpec, ...] = (
    TableSpec(
        "vehicles",
        ("vin", "vehicle_type_code", "vehicle_type_name", "plate_no",
         "total_mileage", "relation_type", "is_owner", "first_seen_at",
         "last_seen_at"),
        ("vin",), "last_seen_at"),
    TableSpec(
        "vehicle_states",
        ("vin", "observed_at", "server_ts_ms", "total_mileage",
         "available_distance", "battery_soc", "charging",
         "driver_door_lock_st", "hvac_on", "tire_fl", "tire_fr", "tire_rl",
         "tire_rr", "tire_updated_at", "latitude", "longitude"),
        ("vin", "observed_at"), "observed_at"),
    TableSpec(
        "trips",
        ("trip_id", "vin", "start_ts_ms", "end_ts_ms", "duration_ms",
         "distance", "assisted_distance", "avg_speed", "max_speed",
         "energy_per_distance", "start_location", "end_location",
         "detail_fetched", "first_seen_at", "last_seen_at"),
        ("vin", "trip_id"), "start_ts_ms"),
    TableSpec(
        "charging_sessions",
        ("id", "vin", "started_at", "ended_at", "start_soc", "end_soc",
         "peak_power", "energy_added", "minutes_to_complete", "closed",
         "first_seen_at", "last_seen_at"),
        ("vin", "started_at"), "started_at"),
    TableSpec(
        "charging_samples",
        ("vin", "ts_ms", "soc", "power", "current", "voltage", "observed_at"),
        ("vin", "observed_at"), "observed_at"),
    TableSpec(
        "energy_reports",
        ("vin", "date", "total_consumption", "drive_consumption",
         "parking_consumption", "recycled_energy", "first_seen_at",
         "last_seen_at"),
        ("vin", "date"), "date"),
    TableSpec(
        "drive_sections",
        ("vin", "date", "seq", "start_ms", "end_ms", "drive_mileage",
         "consumption", "avg_power"),
        ("vin", "date", "seq"), "date"),
    TableSpec(
        "poll_log",
        ("id", "vin", "endpoint", "ok", "code", "msg", "rows",
         "duration_ms", "observed_at"),
        ("id",), "observed_at"),
)

SPECS_BY_NAME: Dict[str, TableSpec] = {spec.name: spec for spec in TABLE_SPECS}


def _quote(identifier: str) -> str:
    if not identifier or not identifier.replace("_", "").isalnum():
        raise ValueError(f"unsafe SQL identifier: {identifier!r}")
    return '"' + identifier + '"'


def pg_type(column: str, declared: Optional[str]) -> str:
    decl = (declared or "").upper()
    if "INT" in decl:
        return "BIGINT"
    if "REAL" in decl or "FLOA" in decl or "DOUB" in decl:
        return "DOUBLE PRECISION"
    if decl:
        return "TEXT"
    if column in _INT_COLUMNS:
        return "BIGINT"
    if column in _REAL_COLUMNS:
        return "DOUBLE PRECISION"
    return "TEXT"


def source_columns(conn: sqlite3.Connection,
                   spec: TableSpec) -> Dict[str, str]:
    rows = conn.execute(
        "PRAGMA table_info({})".format(_quote(spec.name))).fetchall()
    return {row[1]: row[2] or "" for row in rows}


def table_range(conn: sqlite3.Connection, spec: TableSpec) -> Dict[str, object]:
    columns = source_columns(conn, spec)
    result: Dict[str, object] = {
        "table": spec.name, "present": bool(columns), "count": None,
        "min": None, "max": None,
    }
    if not columns:
        return result
    if spec.time_column and spec.time_column in columns:
        count, lo, hi = conn.execute(
            "SELECT COUNT(*), MIN({t}), MAX({t}) FROM {n}".format(
                t=_quote(spec.time_column), n=_quote(spec.name))).fetchone()
        result.update(count=count, min=lo, max=hi)
    else:
        result["count"] = conn.execute(
            "SELECT COUNT(*) FROM {}".format(_quote(spec.name))).fetchone()[0]
    return result


def collect_ranges(conn: sqlite3.Connection,
                   specs: Iterable[TableSpec]) -> List[Dict[str, object]]:
    return [table_range(conn, spec) for spec in specs]


def create_table_sql(spec: TableSpec,
                     declared: Dict[str, str]) -> List[str]:
    definitions = ["{} {}".format(_quote(col), pg_type(col, declared.get(col)))
                   for col in spec.columns]
    definitions.append("PRIMARY KEY ({})".format(
        ", ".join(_quote(col) for col in spec.key)))
    statements = ["CREATE TABLE IF NOT EXISTS {} ({})".format(
        _quote(spec.name), ", ".join(definitions))]
    if spec.time_column and "vin" in spec.columns:
        statements.append(
            "CREATE INDEX IF NOT EXISTS {} ON {} (\"vin\", {})".format(
                _quote("idx_{}_vin_time".format(spec.name)),
                _quote(spec.name), _quote(spec.time_column)))
    return statements


def upsert_sql(spec: TableSpec) -> str:
    columns = ", ".join(_quote(col) for col in spec.columns)
    placeholders = ", ".join("%s" for _ in spec.columns)
    updates = [col for col in spec.columns if col not in spec.key]
    conflict = "ON CONFLICT ({})".format(
        ", ".join(_quote(col) for col in spec.key))
    if updates:
        action = "DO UPDATE SET " + ", ".join(
            "{c} = EXCLUDED.{c}".format(c=_quote(col)) for col in updates)
    else:
        action = "DO NOTHING"
    return "INSERT INTO {} ({}) VALUES ({}) {} {}".format(
        _quote(spec.name), columns, placeholders, conflict, action)


def _pg_watermark(pg_conn, spec: TableSpec) -> Optional[object]:
    """Return ``MAX(time_column)`` from target PG table, or ``None``.

    Gracefully returns ``None`` when the cursor does not expose ``fetchone``
    or yields no non-null watermark (e.g. empty table or minimal fake cursor),
    so callers fall back to a full sync without breaking existing fakes.
    """
    if not spec.time_column:
        return None
    query = "SELECT MAX({}) FROM {}".format(
        _quote(spec.time_column), _quote(spec.name))
    with pg_conn.cursor() as cur:
        cur.execute(query)
        fetchone = getattr(cur, "fetchone", None)
        if not callable(fetchone):
            return None
        row = fetchone()
    if not row:
        return None
    return row[0]


def _aligned_rows(conn: sqlite3.Connection, spec: TableSpec,
                  present: Sequence[str], batch_size: int,
                  watermark: Optional[object] = None):
    order = spec.time_column if spec.time_column in present else spec.key[0]
    assert order is not None
    where_sql = ""
    params: Tuple[object, ...] = ()
    if watermark is not None and spec.time_column and spec.time_column in present:
        where_sql = " WHERE {} >= ?".format(_quote(spec.time_column))
        params = (watermark,)
    cursor = conn.execute(
        "SELECT {} FROM {}{} ORDER BY {}".format(
            ", ".join(_quote(col) for col in present),
            _quote(spec.name), where_sql, _quote(order)),
        params)
    index = {col: spec.columns.index(col) for col in present}
    width = len(spec.columns)
    while True:
        chunk = cursor.fetchmany(batch_size)
        if not chunk:
            return
        for raw in chunk:
            row = [None] * width
            for pos, value in enumerate(raw):
                row[index[present[pos]]] = value
            yield tuple(row)


def sync(sqlite_conn: sqlite3.Connection, pg_conn, specs: Sequence[TableSpec],
         batch_size: int = 500, *,
         incremental: bool = True) -> Dict[str, Dict[str, int]]:
    declared = {spec.name: source_columns(sqlite_conn, spec) for spec in specs}
    with pg_conn.cursor() as cur:
        for spec in specs:
            for statement in create_table_sql(spec, declared[spec.name]):
                cur.execute(statement)
    pg_conn.commit()

    results: Dict[str, Dict[str, int]] = {}
    for spec in specs:
        present = [col for col in spec.columns
                   if col in declared[spec.name]]
        outcome = {"synced": 0, "skipped": 0}
        results[spec.name] = outcome
        if not present or not set(spec.key) <= set(present):
            continue
        watermark: Optional[object] = None
        if incremental and spec.time_column and spec.time_column in present:
            watermark = _pg_watermark(pg_conn, spec)
        key_positions = [spec.columns.index(col) for col in spec.key]
        statement = upsert_sql(spec)
        batch: List[Tuple[object, ...]] = []
        with pg_conn.cursor() as cur:
            for row in _aligned_rows(sqlite_conn, spec, present, batch_size,
                                     watermark=watermark):
                if any(row[pos] is None for pos in key_positions):
                    outcome["skipped"] += 1
                    continue
                batch.append(row)
                if len(batch) >= batch_size:
                    cur.executemany(statement, batch)
                    outcome["synced"] += len(batch)
                    batch = []
            if batch:
                cur.executemany(statement, batch)
                outcome["synced"] += len(batch)
        pg_conn.commit()
    return results


def _load_psycopg():
    try:
        import psycopg  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(INSTALL_HINT) from exc
    return psycopg


def _open_source(path: str) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grafana_pg_sync",
        description="Upsert the mate SQLite tables the Grafana dashboards "
                    "query into PostgreSQL (idempotent).")
    parser.add_argument("--db", default="xpengmate.db",
                        help="source SQLite database (default: xpengmate.db)")
    parser.add_argument("--tables", default=None,
                        help="comma-separated subset of: "
                             + ", ".join(sorted(SPECS_BY_NAME)))
    parser.add_argument("--batch-size", type=int, default=500,
                        help="rows per INSERT batch (default: 500)")
    parser.add_argument("--full", action="store_true",
                        help="force a full sync instead of incremental "
                             "watermark sync")
    parser.add_argument("--dry-run", action="store_true",
                        help="print per-table counts/time ranges only; "
                             "needs no XPENG_PG_DSN and no psycopg")
    return parser


def _select_specs(parser: argparse.ArgumentParser,
                  names: Optional[str]) -> List[TableSpec]:
    if not names:
        return list(TABLE_SPECS)
    wanted = [name.strip() for name in names.split(",") if name.strip()]
    unknown = [name for name in wanted if name not in SPECS_BY_NAME]
    if unknown:
        parser.error("--tables: unknown table(s): {}".format(
            ", ".join(sorted(unknown))))
    chosen = set(wanted)
    return [spec for spec in TABLE_SPECS if spec.name in chosen]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    specs = _select_specs(parser, args.tables)
    if args.batch_size < 1:
        parser.error("--batch-size must be >= 1")

    if not os.path.isfile(args.db):
        print("source database not found: {}".format(args.db),
              file=sys.stderr)
        return 2

    try:
        source = _open_source(args.db)
    except sqlite3.Error as exc:
        print("cannot open source database {}: {}".format(args.db, exc),
              file=sys.stderr)
        return 2
    try:
        if args.dry_run:
            for entry in collect_ranges(source, specs):
                if not entry["present"]:
                    print("{}: not present in source".format(entry["table"]))
                elif entry["min"] is not None or entry["max"] is not None:
                    print("{}: {} row(s), {} .. {}".format(
                        entry["table"], entry["count"], entry["min"],
                        entry["max"]))
                else:
                    print("{}: {} row(s)".format(
                        entry["table"], entry["count"]))
            return 0

        dsn = os.environ.get(ENV_DSN, "").strip()
        if not dsn:
            print("{} is not set; refusing to guess a PostgreSQL "
                  "connection (set e.g. {}=postgresql://user:pass@host/db, "
                  "or use --dry-run)".format(ENV_DSN, ENV_DSN),
                  file=sys.stderr)
            return 2
        try:
            psycopg = _load_psycopg()
        except ImportError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        try:
            pg_conn = psycopg.connect(dsn)
        except Exception as exc:
            print("cannot connect to PostgreSQL ({}): {}".format(
                ENV_DSN, exc), file=sys.stderr)
            return 1
        try:
            results = sync(source, pg_conn, specs,
                           batch_size=args.batch_size,
                           incremental=not args.full)
        except Exception as exc:
            print("sync failed: {}".format(exc), file=sys.stderr)
            return 1
        finally:
            pg_conn.close()
        for spec in specs:
            outcome = results[spec.name]
            print("{}: synced {} row(s), skipped {} (NULL key)".format(
                spec.name, outcome["synced"], outcome["skipped"]))
        return 0
    finally:
        source.close()
