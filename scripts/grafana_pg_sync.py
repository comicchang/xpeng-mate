#!/usr/bin/env python3
"""Sync the mate SQLite database into PostgreSQL for Grafana dashboards.

Thin wrapper around :mod:`xpengmate.pg_sync` (also available as
``xpengmate sync-pg``). Kept here so existing Docker Compose and script
invocations remain 100% compatible.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from xpengmate.pg_sync import (  # noqa: E402, F401
    ENV_DSN,
    INSTALL_HINT,
    SPECS_BY_NAME,
    TABLE_SPECS,
    TableSpec,
    _load_psycopg,
    _open_source,
    build_parser,
    collect_ranges,
    create_table_sql,
    main,
    pg_type,
    source_columns,
    sync,
    table_range,
    upsert_sql,
)

if __name__ == "__main__":
    raise SystemExit(main())
