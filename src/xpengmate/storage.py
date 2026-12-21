"""SQLite storage.

Design rules, in priority order:

1. **Raw payloads are retained.** Every table that mirrors a server object
   keeps the original JSON in ``raw_json``. Derived columns can be wrong (units
   are unconfirmed) and can be recomputed from ``raw_json`` without re-fetching,
   which matters because several endpoints are only available as "latest".
2. **Writes are idempotent wherever the server hands out an identifier.**
   ``trips`` is keyed on ``(vin, trip_id)`` — a real server identifier — so
   re-running a backfill updates rather than duplicates. ``charging_sessions``
   has **no server identifier to key on**: ``chargingRecord/latest`` returns no
   session id at all, so the schema falls back to ``UNIQUE (vin, started_at)``
   and ``started_at`` is a *local* time — ``ChargingCollector.poll`` writes
   ``snapshot.ts_ms / 1000`` when the snapshot carries one, otherwise this
   collector's own ``time.time()``. Two sessions opening at the same collector
   instant therefore collapse into one row, and that local-time key is the only
   thing standing in for the id the server never sent. Continuity while a charge
   runs comes from a different mechanism: ``Database.open_session`` (and the
   same lookup inside ``Database.open_charging_session``) returns the open
   ``closed = 0`` row, so a second poll updates it instead of opening another.
   Note what that implies: nothing in a normal run ever sets ``closed = 1`` —
   only ``ChargingCollector.poll(force_close=True)`` does, and no CLI command
   passes it — so ``ended_at`` stays ``NULL`` and the same row is reused for the
   life of the database. Nothing here is idempotent by server id because no
   server id exists to be idempotent by.
3. **Time is stored twice, in two different units.** Columns whose name ends in
   ``_ms`` (``start_ts_ms``, ``end_ts_ms``, ``server_ts_ms``) hold **epoch
   milliseconds**; the columns whose names do not (``observed_at``,
   ``started_at``, ``ended_at``, ``first_seen_at``, ``last_seen_at``,
   ``updated_at``) hold this collector's own clock in **seconds**. The two
   diverge when a poll is late, and that divergence is exactly what a telemetry
   system needs to reason about its own coverage. Mixing them up does not raise
   — it silently yields dates thousands of years out, which is why the column
   names carry the unit.
4. **An inferred scale is stored beside the number, not laundered into it.**
   :func:`models._ms` reads a wire value below 10^11 as seconds and multiplies
   it by 1000. That is inference from plausibility, not documentation, which
   is why it is reported in the model's ``*_unit`` field rather than applied
   invisibly — and why every ``*_ms`` column holding such a number has a
   ``*_unit`` column next to it: ``vehicle_states.server_ts_unit``,
   ``trips.start_ts_unit``, ``trips.end_ts_unit``, ``charging_samples.ts_unit``,
   ``drive_sections.start_unit`` and ``drive_sections.end_unit``.

   Those columns default to **NULL**, not ``'ms'``. NULL says "not recorded",
   and ``'ms'`` would say "the server sent a millisecond epoch" — which is one
   of the two possibilities, asserted rather than measured. A v1 row predates
   these columns entirely, and its unit is genuinely unknown; writing the
   convenient answer into it would move the guess one layer down instead of
   ending it. :func:`unit_label` is the read side of the same rule.
5. **No ORM, no migrations framework.** One ``SCHEMA_VERSION`` constant,
   ``CREATE TABLE IF NOT EXISTS`` for a brand-new file, and one declarative
   list of columns to ``ALTER`` for an existing one — see
   :data:`_MIGRATED_COLUMNS`. The schema is additive-only and small enough to
   read in one screen.
6. **Tire pressure [unverified] rides on ``vehicle_states``, not its own
   table (chosen over a separate ``tire_snapshots`` time-series table).**
   The four readings are snapshot attributes, and every consumer that matters
   (the latest-row publish path, :meth:`Database.latest_state`) already reads
   ``vehicle_states``: a side table would add a join, a second migration
   story and a second "latest" query for the same answer. Additive nullable
   columns reuse the rule-5 migration convention unchanged. The columns are
   ``tire_fl``/``tire_fr``/``tire_rl``/``tire_rr`` (``REAL``, matching the
   ``tire_*`` keys ``mqtt_inbound``/``mqttpub`` emit) and ``tire_updated_at``
   (``REAL`` seconds, this collector's clock per rule 3 — it is *when the
   reading landed*, not a server timestamp, so no ``_ms``/``_unit`` pair).
   The pressure **unit is unverified** (``models.UNKNOWN_UNIT``): values are
   stored raw, never converted, and no unit column is invented until a real
   sample pins one — rule 4's "store the guess beside the number" has no
   candidate scale to store yet. Writes go through
   :meth:`Database.add_tire_reading`, which stamps the readings onto the
   newest ``vehicle_states`` row (inserting a tire-only row when none exists
   yet) instead of rewriting history row by row; rows that predate the
   columns, or never carried a reading, keep ``NULL``.

The database is a single file. WAL mode is enabled so that a *separate process*
(or a separate ``Database`` object) reading while another writes does not block.

**Threading precondition.** ``sqlite3.connect`` keeps its default
``check_same_thread=True``, so a single ``Database`` object must be used from
the thread that opened it; using it elsewhere raises ``ProgrammingError``. Give
each thread its own ``Database`` pointed at the same path — WAL is what makes
that safe. Sharing one object across threads would be unsound regardless of
WAL, which is why this is stated rather than papered over with
``check_same_thread=False``.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .errors import SchemaVersionError
from .models import UNKNOWN_UNIT

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 2

#: Scope values for the ``cursors`` table, i.e. which piece of backfill a
#: stored position belongs to. These are this layer's vocabulary: the table
#: lives here and ``get_cursor``/``set_cursor`` take them as arguments. They
#: are defined here rather than in ``collectors``, so a read-only CSV exporter
#: can name a scope without importing the collector — and with it the
#: AES/GCM/TEE/signing stack.
CURSOR_SCOPE_TRIPS = "trips"

#: Columns introduced after schema v1, as ``(table, column)`` pairs.
#:
#: ``CREATE TABLE IF NOT EXISTS`` gives these columns to a *new* database only:
#: for a table that already exists the statement is a no-op, so a file created
#: by v1 keeps the shape v1 gave it whichever build opens it next.
#: ``ALTER TABLE ... ADD COLUMN`` is the only statement that can widen it, and
#: it has no ``IF NOT EXISTS`` — adding a column twice raises. The list is data
#: rather than code so :meth:`Database._migrate_columns` can ask
#: ``PRAGMA table_info`` what is actually there first, which is also what makes
#: running the migration twice a no-op the second time.
#:
#: Both halves are literals written in this module, never anything a caller
#: supplies, so interpolating them into the statement below cannot inject SQL.
_MIGRATED_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("vehicle_states", "server_ts_unit"),
    ("trips", "start_ts_unit"),
    ("trips", "end_ts_unit"),
    ("charging_samples", "ts_unit"),
    ("drive_sections", "start_unit"),
    ("drive_sections", "end_unit"),
)

#: Tire-pressure columns on ``vehicle_states`` (module docstring rule 6),
#: as ``(table, column, declared type)`` triples. Kept separate from
#: :data:`_MIGRATED_COLUMNS` because those are all ``TEXT`` unit columns
#: added by ``ALTER ... ADD COLUMN {column} TEXT``; these are ``REAL``.
#: ``tire_*`` is also the exact key spelling ``mqtt_inbound`` emits and
#: ``mqttpub.STATE_KEYS`` publishes, so one name serves every layer.
#: Unit [unverified]: stored raw, never converted (see rule 6).
TIRE_PRESSURE_COLUMNS: Tuple[str, ...] = (
    "tire_fl", "tire_fr", "tire_rl", "tire_rr")

_MIGRATED_TYPED_COLUMNS: Tuple[Tuple[str, str, str], ...] = (
    ("vehicle_states", "tire_fl", "REAL"),
    ("vehicle_states", "tire_fr", "REAL"),
    ("vehicle_states", "tire_rl", "REAL"),
    ("vehicle_states", "tire_rr", "REAL"),
    ("vehicle_states", "tire_updated_at", "REAL"),
    ("vehicle_states", "latitude", "REAL"),
    ("vehicle_states", "longitude", "REAL"),
)

#: TPMS "no reading" sentinel (``TpmsInfo.PRESSURE_INVALID``; the same
#: literal as ``collectors.TPMS_PRESSURE_INVALID``). Duplicated rather than
#: imported: ``collectors`` imports this module, so the reverse would cycle.
_TIRE_PRESSURE_INVALID = 701

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS vehicles (
    vin              TEXT PRIMARY KEY,
    vehicle_type_code TEXT,
    vehicle_type_name TEXT,
    plate_no          TEXT,
    total_mileage     REAL,
    relation_type     INTEGER,
    is_owner          INTEGER,
    first_seen_at     REAL NOT NULL,
    last_seen_at      REAL NOT NULL,
    raw_json          TEXT
);

-- One row per live-snapshot poll. This is the high-volume table; index it on
-- observed_at and vin rather than trying to be clever with partitions.
CREATE TABLE IF NOT EXISTS vehicle_states (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    vin                TEXT NOT NULL,
    observed_at        REAL NOT NULL,
    server_ts_ms       INTEGER,
    -- NULL means "not recorded"; see rule 4 in the module docstring.
    server_ts_unit     TEXT,
    total_mileage      REAL,
    available_distance REAL,
    range_type         INTEGER,
    battery_soc        REAL,
    charging           INTEGER,
    driver_door_lock_st INTEGER,
    hvac_on            INTEGER,
    -- Tire pressures [unverified unit]: raw readings, NULL = no reading
    -- recorded for that corner/row; see rule 6 in the module docstring.
    tire_fl            REAL,
    tire_fr            REAL,
    tire_rl            REAL,
    tire_rr            REAL,
    tire_updated_at    REAL,
    latitude           REAL,
    longitude          REAL,
    raw_json           TEXT,
    UNIQUE (vin, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_states_vin_time
    ON vehicle_states (vin, observed_at DESC);

CREATE TABLE IF NOT EXISTS trips (
    trip_id        INTEGER NOT NULL,
    vin            TEXT NOT NULL,
    start_ts_ms    INTEGER,
    start_ts_unit  TEXT,
    end_ts_ms      INTEGER,
    end_ts_unit    TEXT,
    duration_ms    INTEGER,
    distance       REAL,
    assisted_distance REAL,
    avg_speed      REAL,
    max_speed      REAL,
    energy_per_distance REAL,
    start_location TEXT,
    end_location   TEXT,
    detail_fetched INTEGER NOT NULL DEFAULT 0,
    first_seen_at  REAL NOT NULL,
    last_seen_at   REAL NOT NULL,
    raw_json       TEXT,
    PRIMARY KEY (vin, trip_id)
);
CREATE INDEX IF NOT EXISTS idx_trips_start ON trips (vin, start_ts_ms DESC);

CREATE TABLE IF NOT EXISTS trip_track_points (
    vin     TEXT NOT NULL,
    trip_id INTEGER NOT NULL,
    seq     INTEGER NOT NULL,
    x       REAL,
    y       REAL,
    PRIMARY KEY (vin, trip_id, seq)
);

CREATE TABLE IF NOT EXISTS charging_sessions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    vin            TEXT NOT NULL,
    started_at     REAL,
    ended_at       REAL,
    start_soc      REAL,
    end_soc        REAL,
    peak_power     REAL,
    energy_added   REAL,
    minutes_to_complete INTEGER,
    closed         INTEGER NOT NULL DEFAULT 0,
    first_seen_at  REAL NOT NULL,
    last_seen_at   REAL NOT NULL,
    raw_json       TEXT,
    UNIQUE (vin, started_at)
);
CREATE INDEX IF NOT EXISTS idx_charging_vin ON charging_sessions (vin, started_at DESC);

-- Samples taken while a session is open, so a curve survives even if the
-- 'latest' endpoint later returns a different session.
CREATE TABLE IF NOT EXISTS charging_samples (
    vin      TEXT NOT NULL,
    ts_ms    INTEGER,
    ts_unit  TEXT,
    soc      REAL,
    power    REAL,
    current  REAL,
    voltage  REAL,
    observed_at REAL NOT NULL,
    UNIQUE (vin, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_charging_samples
    ON charging_samples (vin, observed_at);

CREATE TABLE IF NOT EXISTS energy_reports (
    vin                TEXT NOT NULL,
    date               TEXT NOT NULL,
    total_consumption  REAL,
    drive_consumption  REAL,
    parking_consumption REAL,
    recycled_energy    REAL,
    slices_json        TEXT,
    first_seen_at      REAL NOT NULL,
    last_seen_at       REAL NOT NULL,
    raw_json           TEXT,
    PRIMARY KEY (vin, date)
);

CREATE TABLE IF NOT EXISTS drive_sections (
    vin          TEXT NOT NULL,
    date         TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    start_ms     INTEGER,
    start_unit   TEXT,
    end_ms       INTEGER,
    end_unit     TEXT,
    drive_mileage REAL,
    consumption  REAL,
    avg_power    REAL,
    PRIMARY KEY (vin, date, seq)
);

-- Resume point per vehicle so a restart does not re-scan all history.
CREATE TABLE IF NOT EXISTS cursors (
    scope      TEXT NOT NULL,
    vin        TEXT NOT NULL DEFAULT '',
    cursor_ts  INTEGER,
    updated_at REAL NOT NULL,
    note       TEXT,
    PRIMARY KEY (scope, vin)
);

-- Operational record: what was requested, what came back. Makes a long-running
-- collector debuggable after the fact instead of only in the moment.
CREATE TABLE IF NOT EXISTS poll_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vin         TEXT,
    endpoint    TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    code        TEXT,
    msg         TEXT,
    rows        INTEGER,
    duration_ms REAL,
    observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_poll_log_time ON poll_log (observed_at DESC);
"""


def _now() -> float:
    return time.time()


def _dump(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return json.dumps({"_unserialisable": repr(value)[:200]})


def _int_or_none(value: Any) -> Optional[int]:
    """``int`` of a stored marker, or ``None`` when it is not a number.

    :meth:`Database._check_schema_version` and
    :meth:`Database._stamp_schema_version` need the same parse and disagree
    about what to do with it — one refuses a newer database, the other leaves
    an unreadable marker alone — so the parse lives here and each caller keeps
    its own wording for every case.
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _unit_text(unit: Any) -> Optional[str]:
    """A model's ``TimestampUnit`` as the plain text its column stores.

    ``TimestampUnit`` is a ``str`` enum, and that is still not enough to write
    it down: ``str()`` on a mixin enum renders ``"TimestampUnit.MILLISECONDS"``
    on some supported interpreters and ``"ms"`` on others — 3.11 changed
    ``Enum.__str__`` and ``__format__`` — and this value is read back by
    :func:`unit_label` and printed in a CSV. ``.value`` is the one spelling
    that is the same on every version this package claims to run on.

    ``None`` stays ``None``. A payload carrying no timestamp produces no unit,
    and putting ``'ms'`` in that gap would assert the number is a server-native
    millisecond epoch — one of two possibilities, stated as fact.
    """
    return None if unit is None else str(getattr(unit, "value", unit))


def _tire_reading(value: Any) -> Optional[float]:
    """One stored tire reading, or ``None`` for "no reading".

    Mirrors the collector's coercion at the storage boundary: bools,
    non-numbers and non-finite values are not readings, and the TPMS
    invalid sentinel (:data:`_TIRE_PRESSURE_INVALID`) is "the sensor has
    nothing", not a pressure. The inbound MQTT path feeds raw numbers in
    without that filter, so it is applied here once for every caller.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        reading = float(value)
    except (TypeError, ValueError):
        return None
    if reading != reading or reading in (float("inf"), float("-inf")):
        return None
    return None if reading == _TIRE_PRESSURE_INVALID else reading


def _normalize_tire(pressures: Any) -> Dict[str, Optional[float]]:
    """A pressures mapping/object as ``{tire_fl: float|None, ...}``.

    Accepts the emitted ``tire_*`` keys, the collector's ``pressure_*``
    attribute spelling, a :class:`collectors.TirePressure`-like object
    (via its ``pressure_dict()`` when present, else ``pressure_*``
    attributes), or ``None``. Unknown keys are ignored; every corner is
    present in the result with ``None`` meaning "not in this reading".
    """
    out: Dict[str, Optional[float]] = {k: None for k in TIRE_PRESSURE_COLUMNS}
    source: Any = pressures
    if source is None:
        return out
    pressure_dict = getattr(source, "pressure_dict", None)
    if callable(pressure_dict):
        source = pressure_dict()
    if not isinstance(source, dict) and not hasattr(source, "keys"):
        # Attribute-shaped object without pressure_dict(): read pressure_*.
        for column in TIRE_PRESSURE_COLUMNS:
            corner = column.split("_", 1)[1]
            out[column] = _tire_reading(
                getattr(source, f"pressure_{corner}", None))
        return out
    for column in TIRE_PRESSURE_COLUMNS:
        corner = column.split("_", 1)[1]
        value = source.get(column, source.get(f"pressure_{corner}"))
        out[column] = _tire_reading(value)
    return out


def unit_label(value: Any) -> str:
    """What a stored ``*_unit`` column means to whoever reads it back.

    :func:`_unit_text` writes :class:`models.TimestampUnit` values; a consumer
    needs one token per case:

    * ``'ms'`` — the server sent a millisecond epoch and it was stored
      unscaled. The only case in which the ``*_ms`` in the column name is a
      fact about the value rather than a hope.
    * ``'s'`` — the wire value fell below the millisecond floor, so it was read
      as seconds and multiplied by 1000. The number is right if the reading
      is, and this is the token that says the reading was a guess.
    * :data:`models.UNKNOWN_UNIT` — NULL, which is every row written before
      these columns existed and every row whose payload carried no timestamp.
      Unknown is not "milliseconds", and reporting it as such is the defect
      these columns exist to fix.

    An unrecognised non-empty token is passed through rather than flattened to
    ``UNKNOWN_UNIT``: a build that recorded a unit this one has never seen did
    record something, and relabelling it would discard that instead of
    admitting it is not understood here.
    """
    if value is None or value == "":
        return UNKNOWN_UNIT
    return str(value)


@dataclass
class Database:
    """Thin, explicit wrapper. No ORM, no lazy magic."""

    path: Path

    def __init__(self, path: Union[str, Path], create: bool = True,
                 read_only: bool = False):
        """Open the database.

        ``read_only=True`` opens an existing file strictly read-only via the
        SQLite ``mode=ro`` URI and sets ``PRAGMA query_only=ON``. It creates
        nothing, does not touch ``journal_mode``, runs no migrations or version
        stamps, and does not alter file permissions. A missing file raises
        ``FileNotFoundError``. A missing ``meta`` table is safely skipped
        during the schema-version check; a newer schema version is still
        refused with :class:`SchemaVersionError`.

        ``create=False`` collects nothing: no mkdir, no ``journal_mode=WAL``
        (which rewrites the file header), no ``CREATE TABLE``. That is what a
        diagnostic tool needs — a health check that turns a stray 0-byte file
        into a 120 KB database has rewritten the very thing it was asked to
        inspect.

        One exception, because the alternative is worse: a **pending schema
        migration still runs**. It adds nullable columns and moves the version
        marker; it writes no telemetry, creates no file, and leaves the data
        exactly as found. Without it, upgrading the package and running a
        read-only command against an older database fails on the first query
        that names a column that build does not have — and the caller is
        holding a report they cannot get. A diagnostic tool that refuses to
        look because the file is one version behind is not a diagnostic tool.

        A missing file still raises in this mode, since ``sqlite3.connect``
        would otherwise create it.
        """
        self.path = Path(path)
        # Observable close state: sqlite3.Connection does not register with the
        # garbage collector's object list in a way tests can count reliably, so
        # "did this Database get closed?" is tracked explicitly. A long-running
        # daemon leaks a file descriptor per unclosed pass otherwise.
        self._closed = False
        self._close_error: Optional[BaseException] = None
        if read_only:
            if not self.path.exists():
                raise FileNotFoundError(
                    f"{self.path} does not exist (opened with read_only=True)")
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, timeout=30.0,
                                         isolation_level=None)
            try:
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA query_only=ON")
                self._check_schema_version(allow_missing_meta=True)
            except BaseException:
                self.close_quietly()
                raise
            return
        if not create and not self.path.exists():
            raise FileNotFoundError(
                f"{self.path} does not exist (opened with create=False)")
        if create and self.path.parent and str(self.path.parent) not in ("", "."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=30.0,
                                     isolation_level=None)
        try:
            self._conn.row_factory = sqlite3.Row
            if not create:
                # A pending schema migration still runs here. It adds nullable
                # columns and moves the marker; it writes no collected data,
                # creates nothing, and does not enable WAL. Without it, a
                # read-only command against an older database fails with
                # "no such column: t.start_ts_unit", and cli.main does not
                # catch sqlite3.OperationalError, so the user gets a traceback
                # instead of their report. Refusing to read until some *write*
                # command happens to run would be the same failure in nicer
                # clothing.
                self._check_schema_version()
                self._migrate_columns()
                self._stamp_schema_version()
                return
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self.initialise()
            self._harden_permissions()
        except BaseException:
            # The connection is already open by the time initialise() can
            # reject the file (e.g. a newer schema). Letting __init__ propagate
            # without closing would leak the handle on every such refusal —
            # exactly the case a long-running daemon hits when it is out of date.
            # Quiet, because the exception already in flight is the one the
            # caller needs to see.
            self.close_quietly()
            raise

    def _harden_permissions(self) -> None:
        """Restrict the database file to the owner.

        It holds VINs, plates and a time-ordered activity history, and SQLite
        creates new files with the process umask — typically 0644, i.e. world
        readable on a multi-user machine.

        The ``-wal`` and ``-shm`` sidecars are *not* covered: they are created by
        SQLite on first write and inherit the same umask, and chmod-ing them at
        open time is useless because they do not exist yet. They exist only while
        a connection is open and are removed on clean close. Running the
        collector under a restrictive umask (or in the provided container, which
        runs as a dedicated user with a private /data) closes that window.
        """
        try:
            mode = self.path.stat().st_mode
            if mode & 0o077:
                os.chmod(self.path, mode & 0o700)
        except (OSError, AttributeError) as exc:
            # Filesystems without POSIX permissions (Windows, some mounts)
            # are not a reason to refuse to collect, but the database is then
            # left with whatever mode the umask gave it, so say so.
            _LOGGER.warning("could not restrict %s to owner-only permissions; "
                            "it keeps its current mode: %s", self.path, exc)

    def initialise(self) -> None:
        # executescript() issues its own COMMIT before running, so it must not
        # be wrapped in an explicit transaction — doing so leaves us holding a
        # transaction that no longer exists and COMMIT then fails.
        self._conn.executescript(SCHEMA)
        # Order matters. The version check runs *first* so a database written
        # by a newer build is refused before this build has altered a single
        # column of it; the stamp is written last, so a migration that fails
        # half-way leaves the old marker behind and the next open retries.
        self._check_schema_version()
        self._migrate_columns()
        self._stamp_schema_version()

    def _check_schema_version(self, *, allow_missing_meta: bool = False) -> None:
        """Refuse to open a database written by a newer build.

        Opening is the dangerous moment: an older build running against a
        newer schema writes rows the newer build will later misread, and the
        corruption only surfaces days later as absurd statistics. Failing here
        is the difference between "your binary is old" and "your data is
        silently wrong".
        """
        try:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except sqlite3.OperationalError as exc:
            if allow_missing_meta and "no such table" in str(exc).lower():
                return
            raise
        if row is None:
            return                       # fresh database
        found = _int_or_none(row["value"])
        if found is None:
            return                       # unreadable marker: leave it alone
        if found > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"database at {self.path} has schema version {found}, but this "
                f"build only understands {SCHEMA_VERSION}. Upgrade "
                "xpengmate, or point --db at a different file — opening "
                "it would write rows the newer schema reads differently."
            )

    def _migrate_columns(self) -> None:
        """Add the columns a pre-v2 database is missing, and only those.

        ``executescript(SCHEMA)`` cannot do this. Every statement in it is
        ``CREATE TABLE IF NOT EXISTS``, which is a no-op for a table that
        already exists, so a file created by v1 keeps the shape v1 gave it —
        and the write paths below would then fail on every call with "no such
        column" instead of degrading.

        ``ALTER TABLE ... ADD COLUMN`` is the only statement that can widen a
        table, and it has no ``IF NOT EXISTS``: adding a column that is already
        there raises. The standard answer is to ask what is there first, which
        is what ``PRAGMA table_info`` is for — it lists the columns the table
        actually has. Catching "duplicate column name" instead would swallow
        the error for *every* ``ALTER``, turning a genuinely broken statement
        into a silent no-op that leaves the caller believing the migration
        ran.

        Nothing here depends on the stored version number, so running it twice
        is a no-op the second time — which is what makes it safe to run on every
        open rather than behind a one-shot flag. Each added column is nullable,
        so an ``ALTER`` on a large table rewrites no existing row.
        """
        for table, column in _MIGRATED_COLUMNS:
            present = {row["name"] for row in
                       self._conn.execute(f"PRAGMA table_info({table})")}
            if not present or column in present:
                # No columns at all means no such table. After the
                # ``executescript`` above that cannot happen; skipping keeps
                # the loop total if the two lists ever drift apart.
                continue
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        # Typed twins of the loop above (rule 6): same PRAGMA-first guard,
        # but the declared type is the column's own instead of TEXT.
        for table, column, declared in _MIGRATED_TYPED_COLUMNS:
            present = {row["name"] for row in
                       self._conn.execute(f"PRAGMA table_info({table})")}
            if not present or column in present:
                continue
            self._conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {declared}")

    def _stamp_schema_version(self) -> None:
        """Record this build's version, moving the marker forward only.

        Stamping on every open is what keeps the guard honest. A marker written
        only when the file is created would stay at ``1`` no matter how many
        newer builds widened it, and :meth:`_check_schema_version` would go on
        accepting a file this build has already widened. The guard is only as
        good as the marker behind it: stamping the migration is what makes a
        later refusal possible.

        Two rules, both deliberate:

        * the marker only ever moves **forward**. A build that finds a newer
          version has already raised; a build that finds its own writes
          nothing, so opening and closing a database does not rewrite a row
          for no reason.
        * an unreadable marker is left exactly as it is. Overwriting it with a
          version this build understands would destroy the only evidence that
          something else wrote it.
        """
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is not None:
            found = _int_or_none(row["value"])
            if found is None or found >= SCHEMA_VERSION:
                return
            self._conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'",
                (str(SCHEMA_VERSION),))
            return
        self._conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) "
            "VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    @contextmanager
    def transaction(self):
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            # in_transaction guards against an implicit commit having already
            # ended the transaction; a bare ROLLBACK would raise and mask the
            # original exception.
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        """Close the underlying connection. Safe to call more than once.

        ``_closed`` is set only after the close actually succeeds. Setting it
        first would make the flag self-certifying — it would report success for
        a close that raised, which is the one thing a resource-tracking flag
        exists to rule out.

        A failed close is recorded on ``_close_error`` and re-raised. Callers
        that must not mask an in-flight exception — :meth:`__exit__` above all —
        use :meth:`close_quietly`.
        """
        if self._closed:
            return
        try:
            self._conn.close()
        except sqlite3.Error as exc:
            self._close_error = exc
            raise
        self._closed = True

    def close_quietly(self) -> Optional[BaseException]:
        """Close, recording any failure instead of raising. Returns it.

        For unwinding paths. Raising here would replace whatever exception is
        already propagating — turning "the trip insert failed" into "close
        failed", which sends the reader after the wrong cause. The failure is
        still kept on ``_close_error``, so an explicit close later, or a log
        line, can surface it.
        """
        try:
            self.close()
        except sqlite3.Error as exc:
            return exc
        return self._close_error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        # Always quiet: during unwinding the original exception must survive.
        self.close_quietly()
        return False

    # -- vehicles -----------------------------------------------------------

    def upsert_vehicle(self, vehicle) -> None:
        """Insert or refresh one ``vehicles`` row.

        Callers build ``Vehicle`` objects from wildly different sources.
        ``fetch_vehicles`` yields fully-populated ones; the trip bootstrap
        builds a bare ``Vehicle`` from ``driveOverview`` that carries an
        odometer and nothing else. For that second shape every other field is
        an *absence of information*, not a fact about the car, so the conflict
        update only overwrites what the incoming write actually carries:

        * ``total_mileage`` is ``driveOverview``'s own field, so it does
          transfer. It keeps its ``COALESCE`` guard for the case where the
          overview omitted the odometer.
        * The descriptive columns fall back to the stored value when the new
          one is empty. ``Vehicle.vehicle_type_code`` defaults to ``''`` rather
          than ``None``, which ``COALESCE`` alone does not catch — so an empty
          code from the bootstrap must not blank a real type code.
        * ``raw_json`` and ``is_owner`` are derived from the payload itself
          (``is_owner`` is the *absence* of a ``permissions`` block), so an
          empty ``raw`` would otherwise wipe the server's record and report
          every shared car as one this account owns. The ``IS NULL`` test is
          the single signal for "this write carries no payload"; the insert
          path is unaffected, where there is no stored value to protect.
        """
        now = _now()
        payload = _dump(vehicle.raw)
        # An empty payload is stored as NULL so the conflict update can tell
        # "nothing to say" apart from "the server said {}". ``json.dumps({})``
        # is the only serialisation an empty ``raw`` can produce.
        payload = None if payload in (None, "", "{}") else payload
        with self.transaction() as c:
            c.execute(
                """INSERT INTO vehicles (vin, vehicle_type_code, vehicle_type_name,
                       plate_no, total_mileage, relation_type, is_owner,
                       first_seen_at, last_seen_at, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(vin) DO UPDATE SET
                       vehicle_type_code=COALESCE(NULLIF(excluded.vehicle_type_code, ''), vehicle_type_code),
                       vehicle_type_name=COALESCE(excluded.vehicle_type_name, vehicle_type_name),
                       plate_no=COALESCE(excluded.plate_no, plate_no),
                       total_mileage=COALESCE(excluded.total_mileage, total_mileage),
                       relation_type=COALESCE(excluded.relation_type, relation_type),
                       is_owner=CASE WHEN excluded.raw_json IS NULL
                                     THEN is_owner ELSE excluded.is_owner END,
                       last_seen_at=excluded.last_seen_at,
                       raw_json=COALESCE(excluded.raw_json, raw_json)""",
                (vehicle.vin, vehicle.vehicle_type_code,
                 vehicle.vehicle_type_name, vehicle.plate_no,
                 vehicle.total_mileage, vehicle.relation_type,
                 1 if vehicle.is_owner else 0, now, now, payload),
            )

    # -- analytics ----------------------------------------------------------

    def aggregate(self, sql: str, params: Sequence[Any] = ()
                  ) -> sqlite3.Cursor:
        """Run a read-only query and return its cursor.

        The escape hatch for :mod:`xpengmate.stats`, :mod:`webreport` and
        :mod:`doctor`, which need cross-table aggregates and windowed reads that
        a per-row API deliberately does not carry. Those three modules are the
        callers this seam is declared for: a named method keeps that dependency
        visible, where a private ``db._conn`` access would hide it.

        Declaring the seam is the honest option. Folding the SQL behind named
        helpers here instead would be the other option, but it would put
        analytics queries in the layer whose docstring says it has none, and
        most of these SQL strings are multi-CTE bodies with one caller.

        Read-only by intent: the connection is in autocommit mode, so a stray
        write here would escape the transaction helper that keeps multi-statement
        writes atomic. Callers must therefore issue ``SELECT`` only.
        """
        return self._conn.execute(sql, tuple(params))

    def vehicles(self) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM vehicles ORDER BY vin"))

    def vin(self, vin: str) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM vehicles WHERE vin=?", (vin,)).fetchone()

    # -- live state ---------------------------------------------------------

    def add_state(self, vin: str, state, observed_at: Optional[float] = None
                  ) -> None:
        """Record one live-snapshot observation.

        Unit convention, because the schema mixes two and getting it wrong
        produces a date in the year 55000 rather than an error: ``observed_at``
        is a Unix timestamp in **seconds** (it is what this collector observed,
        defaulting to ``time.time()``), whereas ``server_ts_ms`` holds epoch
        **milliseconds**. Callers passing a millisecond value will not be
        rejected — they will be recorded as a far-future observation.

        ``server_ts_ms`` is ``state.timer_ms``, which :func:`models._ms` may
        have produced by reading a wire value below the millisecond floor as
        seconds and multiplying by 1000. ``state.timer_unit`` says whether it
        did, and it is stored beside the number: without it the row asserts
        that the server sent a millisecond epoch, which is one of two readings
        and is the half that is a guess. The value may be ``NULL`` — a payload
        with no ``timer`` has neither number nor unit.
        """
        observed = observed_at if observed_at is not None else _now()
        # Tire readings ride along when the state object carries them
        # (``state.tire`` mapping/TirePressure-like, or direct ``tire_*``
        # attributes); a plain VehicleState has neither and lands NULLs.
        # Unit [unverified] — stored raw via _normalize_tire (rule 6).
        tire_source = getattr(state, "tire", None)
        if tire_source is None and any(
                hasattr(state, c) for c in TIRE_PRESSURE_COLUMNS):
            tire_source = state
        tire = _normalize_tire(tire_source)
        tire_at = observed if any(v is not None for v in tire.values()) \
            else None
        lat = getattr(state, "latitude", None)
        lon = getattr(state, "longitude", None)
        with self.transaction() as c:
            c.execute(
                """INSERT OR IGNORE INTO vehicle_states
                   (vin, observed_at, server_ts_ms, server_ts_unit,
                    total_mileage, available_distance, range_type, battery_soc,
                    charging, driver_door_lock_st, hvac_on,
                    tire_fl, tire_fr, tire_rl, tire_rr, tire_updated_at,
                    latitude, longitude, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (vin, observed, state.timer_ms,
                 _unit_text(state.timer_unit),
                 state.total_mileage,
                 state.available_distance, state.range_type, state.battery_soc,
                 1 if state.is_charging else 0, state.driver_door_lock_st,
                 state.hvac_on,
                 tire["tire_fl"], tire["tire_fr"], tire["tire_rl"],
                 tire["tire_rr"], tire_at, lat, lon, _dump(state.raw)),
            )

    def add_tire_reading(self, vin: Optional[str], pressures: Any,
                         observed_at: Optional[float] = None) -> bool:
        """Stamp one tire-pressure reading [unverified unit] onto storage.

        ``pressures`` is a mapping keyed by :data:`TIRE_PRESSURE_COLUMNS`
        (the ``mqtt_inbound``/``mqttpub`` spelling), by the collector's
        ``pressure_*`` spelling, or a TirePressure-like object — see
        :func:`_normalize_tire`. ``None``/non-numeric corners and the TPMS
        invalid sentinel are dropped here, once, for every caller.

        Shape of the write (rule 6): the reading lands on the newest
        ``vehicle_states`` row for ``vin`` — corners present in this
        reading overwrite, absent corners keep their stored value — with
        ``tire_updated_at`` set to ``observed_at`` (seconds, default now).
        When no row exists yet a tire-only row is inserted, so an inbound
        MQTT reading that arrives before the first poll is not lost.
        ``vin=None``/``""`` targets the newest row overall and is how the
        single-vehicle daemon, which has no VIN handy, backfills the row
        its publish path is about to read.

        Returns ``True`` when at least one corner was stored, ``False``
        for an empty/all-invalid reading (nothing written).
        """
        tire = _normalize_tire(pressures)
        if not any(v is not None for v in tire.values()):
            return False
        observed = observed_at if observed_at is not None else _now()
        with self.transaction() as c:
            if vin:
                row = c.execute(
                    "SELECT id FROM vehicle_states WHERE vin=? "
                    "ORDER BY observed_at DESC LIMIT 1", (vin,)).fetchone()
            else:
                row = c.execute(
                    "SELECT id FROM vehicle_states "
                    "ORDER BY observed_at DESC LIMIT 1").fetchone()
            values = [tire[k] for k in TIRE_PRESSURE_COLUMNS]
            if row is not None:
                c.execute(
                    """UPDATE vehicle_states SET
                           tire_fl=COALESCE(?, tire_fl),
                           tire_fr=COALESCE(?, tire_fr),
                           tire_rl=COALESCE(?, tire_rl),
                           tire_rr=COALESCE(?, tire_rr),
                           tire_updated_at=?
                       WHERE id=?""",
                    (*values, observed, row["id"]))
            else:
                c.execute(
                    """INSERT OR IGNORE INTO vehicle_states
                       (vin, observed_at, tire_fl, tire_fr, tire_rl,
                        tire_rr, tire_updated_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (vin or "", observed, *values, observed))
        return True

    def states(self, vin: str, limit: int = 100) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM vehicle_states WHERE vin=? "
            "ORDER BY observed_at DESC LIMIT ?", (vin, limit)))

    def latest_state(self, vin: str) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM vehicle_states WHERE vin=? "
            "ORDER BY observed_at DESC LIMIT 1", (vin,)).fetchone()

    # -- trips --------------------------------------------------------------

    def upsert_trip(self, vin: str, trip, detail: bool = False
                    ) -> Optional[bool]:
        """Insert or update a trip.

        Returns ``True`` when a new row was created, ``False`` when an existing
        row was updated, and ``None`` when the payload was **dropped** because
        it carries no ``trip_id``. Three outcomes rather than two: a trip with
        no identifier cannot be keyed or deduplicated, so treating that the same
        as "already existed" would hide a malformed response behind a value that
        reads like success.

        ``detail=True`` marks the row as enriched. It must be set by the
        caller that fetched ``trips/detail``, because a detail response with no
        track points is still a successful fetch — inferring completion from
        the presence of track points would re-fetch such trips forever.

        ``start_ts_unit`` and ``end_ts_unit`` carry
        ``trip.start_ts_unit`` / ``trip.end_ts_unit`` — whether
        :func:`models._ms` read the wire value as milliseconds or scaled it
        from seconds. On a re-fetch the unit follows its own timestamp rather
        than being ``COALESCE``d independently of it: a second payload for the
        same ``trip_id`` may well carry the same instant at a different scale,
        and pairing a fresh number with a stale reading would assert a scale
        for a value that was never measured at it.
        """
        if trip.trip_id is None:
            return None
        now = _now()
        row = self._conn.execute(
            "SELECT detail_fetched FROM trips WHERE vin=? AND trip_id=?",
            (vin, trip.trip_id)).fetchone()
        is_new = row is None
        with self.transaction() as c:
            c.execute(
                """INSERT INTO trips (vin, trip_id, start_ts_ms, start_ts_unit,
                       end_ts_ms, end_ts_unit, duration_ms, distance,
                       assisted_distance, avg_speed, max_speed,
                       energy_per_distance, start_location, end_location,
                       detail_fetched, first_seen_at, last_seen_at, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
                   ON CONFLICT(vin, trip_id) DO UPDATE SET
                       start_ts_ms=COALESCE(excluded.start_ts_ms, start_ts_ms),
                       start_ts_unit=CASE WHEN excluded.start_ts_ms IS NULL
                                          THEN start_ts_unit
                                          ELSE excluded.start_ts_unit END,
                       end_ts_ms=COALESCE(excluded.end_ts_ms, end_ts_ms),
                       end_ts_unit=CASE WHEN excluded.end_ts_ms IS NULL
                                        THEN end_ts_unit
                                        ELSE excluded.end_ts_unit END,
                       duration_ms=COALESCE(excluded.duration_ms, duration_ms),
                       distance=COALESCE(excluded.distance, distance),
                       assisted_distance=COALESCE(excluded.assisted_distance, assisted_distance),
                       avg_speed=COALESCE(excluded.avg_speed, avg_speed),
                       max_speed=COALESCE(excluded.max_speed, max_speed),
                       energy_per_distance=COALESCE(excluded.energy_per_distance, energy_per_distance),
                       start_location=COALESCE(excluded.start_location, start_location),
                       end_location=COALESCE(excluded.end_location, end_location),
                       last_seen_at=excluded.last_seen_at,
                       raw_json=excluded.raw_json""",
                (vin, trip.trip_id, trip.start_ts_ms,
                 _unit_text(trip.start_ts_unit),
                 trip.end_ts_ms, _unit_text(trip.end_ts_unit),
                 trip.duration_ms, trip.distance, trip.assisted_distance,
                 trip.avg_speed, trip.max_speed,
                 trip.avg_energy_power_by_distance, trip.start_location,
                 trip.end_location, now, now, _dump(trip.raw)),
            )
            if trip.track_points:
                c.execute("DELETE FROM trip_track_points WHERE vin=? AND trip_id=?",
                          (vin, trip.trip_id))
                c.executemany(
                    """INSERT INTO trip_track_points (vin, trip_id, seq, x, y)
                       VALUES (?,?,?,?,?)""",
                    [(vin, trip.trip_id, i, p.get("x"), p.get("y"))
                     for i, p in enumerate(trip.track_points)],
                )
            if detail:
                c.execute(
                    "UPDATE trips SET detail_fetched=1 WHERE vin=? AND trip_id=?",
                    (vin, trip.trip_id))
        return is_new

    def trips(self, vin: str, limit: int = 200) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM trips WHERE vin=? ORDER BY start_ts_ms DESC LIMIT ?",
            (vin, limit)))

    def trips_needing_detail(self, vin: str, limit: int = 50
                             ) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM trips WHERE vin=? AND detail_fetched=0 "
            "ORDER BY start_ts_ms DESC LIMIT ?", (vin, limit)))

    def trip_count(self, vin: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM trips WHERE vin=?", (vin,)).fetchone()[0]

    def trip_distance_total(self, vin: str) -> Optional[float]:
        row = self._conn.execute(
            "SELECT SUM(distance) FROM trips WHERE vin=?", (vin,)).fetchone()
        return row[0] if row and row[0] is not None else None

    # -- charging -----------------------------------------------------------

    def open_charging_session(self, vin: str, started_at: float,
                              start_soc: Optional[float]) -> Optional[int]:
        existing = self._conn.execute(
            "SELECT id FROM charging_sessions WHERE vin=? AND closed=0 "
            "ORDER BY started_at DESC LIMIT 1", (vin,)).fetchone()
        if existing:
            return existing["id"]
        now = _now()
        with self.transaction() as c:
            cur = c.execute(
                """INSERT OR IGNORE INTO charging_sessions
                   (vin, started_at, start_soc, closed, first_seen_at, last_seen_at)
                   VALUES (?,?,?,0,?,?)""",
                (vin, started_at, start_soc, now, now),
            )
            if cur.lastrowid:
                return cur.lastrowid
        row = self._conn.execute(
            "SELECT id FROM charging_sessions WHERE vin=? AND started_at=?",
            (vin, started_at)).fetchone()
        return row["id"] if row else None

    def update_charging_session(self, session_id: int, *,
                                soc=None, power=None,
                                minutes_to_complete=None, close=False,
                                ended_at=None, raw=None) -> None:
        """Update an open charging session.

        Only the columns actually supplied are touched, so a poll that sees a
        partial snapshot cannot blank a field an earlier poll filled in.
        ``soc`` writes ``end_soc`` — the endpoint exposes a single current-SoC
        reading, which is both the session's start value (captured when the
        session opened) and its latest value.
        """
        sets: List[str] = ["last_seen_at=?"]
        args: List[Any] = [_now()]
        if soc is not None:
            sets.append("end_soc=COALESCE(?, end_soc)")
            args.append(soc)
        if power is not None:
            # peak_power only ever grows; MAX keeps it monotonic.
            sets.append("peak_power=MAX(COALESCE(peak_power, 0), ?)")
            args.append(power)
        if minutes_to_complete is not None:
            sets.append("minutes_to_complete=COALESCE(?, minutes_to_complete)")
            args.append(minutes_to_complete)
        if raw is not None:
            sets.append("raw_json=?")
            args.append(_dump(raw))
        if close:
            sets.append("closed=1")
            sets.append("ended_at=COALESCE(?, ended_at)")
            args.append(ended_at if ended_at is not None else _now())
        args.append(session_id)
        with self.transaction() as c:
            c.execute(
                f"UPDATE charging_sessions SET {', '.join(sets)} WHERE id=?",
                args,
            )

    def add_charging_sample(self, vin: str, snapshot, observed_at: float) -> None:
        with self.transaction() as c:
            c.execute(
                """INSERT OR IGNORE INTO charging_samples
                   (vin, ts_ms, ts_unit, soc, power, current, voltage,
                    observed_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (vin, snapshot.ts_ms, _unit_text(snapshot.ts_unit),
                 snapshot.soc, snapshot.power,
                 snapshot.current, snapshot.voltage, observed_at),
            )

    def charging_sessions(self, vin: str, limit: int = 100) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM charging_sessions WHERE vin=? "
            "ORDER BY started_at DESC LIMIT ?", (vin, limit)))

    def open_session(self, vin: str) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM charging_sessions WHERE vin=? AND closed=0 "
            "ORDER BY started_at DESC LIMIT 1", (vin,)).fetchone()

    # -- energy -------------------------------------------------------------

    def upsert_energy_report(self, vin: str, date: str, report) -> None:
        now = _now()
        slices = {
            "drive_this": [s.__dict__ for s in report.drive_this_cycle],
            "drive_last": [s.__dict__ for s in report.drive_last_cycle],
            "parking_this": [s.__dict__ for s in report.parking_this_cycle],
            "parking_last": [s.__dict__ for s in report.parking_last_cycle],
        }
        with self.transaction() as c:
            c.execute(
                """INSERT INTO energy_reports (vin, date, total_consumption,
                       drive_consumption, parking_consumption, recycled_energy,
                       slices_json, first_seen_at, last_seen_at, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(vin, date) DO UPDATE SET
                       total_consumption=COALESCE(excluded.total_consumption, total_consumption),
                       drive_consumption=COALESCE(excluded.drive_consumption, drive_consumption),
                       parking_consumption=COALESCE(excluded.parking_consumption, parking_consumption),
                       recycled_energy=COALESCE(excluded.recycled_energy, recycled_energy),
                       slices_json=excluded.slices_json,
                       last_seen_at=excluded.last_seen_at,
                       raw_json=excluded.raw_json""",
                (vin, date, report.total_consumption,
                 report.drive_total_consumption,
                 report.parking_total_consumption, report.recycled_energy,
                 _dump(slices), now, now, _dump(report.raw)),
            )

    def replace_drive_sections(self, vin: str, date: str,
                               sections: Sequence) -> None:
        with self.transaction() as c:
            c.execute("DELETE FROM drive_sections WHERE vin=? AND date=?",
                      (vin, date))
            c.executemany(
                """INSERT INTO drive_sections (vin, date, seq, start_ms,
                       start_unit, end_ms, end_unit, drive_mileage,
                       consumption, avg_power)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [(vin, date, i, s.start_ms, _unit_text(s.start_unit),
                  s.end_ms, _unit_text(s.end_unit), s.drive_mileage,
                  s.drive_energy_consumption, s.avg_drive_power)
                 for i, s in enumerate(sections)],
            )

    def energy_reports(self, vin: str, limit: int = 90) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM energy_reports WHERE vin=? ORDER BY date DESC LIMIT ?",
            (vin, limit)))

    # -- cursors ------------------------------------------------------------

    def get_cursor(self, scope: str, vin: str = "") -> Optional[int]:
        row = self._conn.execute(
            "SELECT cursor_ts FROM cursors WHERE scope=? AND vin=?",
            (scope, vin)).fetchone()
        return row["cursor_ts"] if row else None

    def set_cursor(self, scope: str, cursor_ts: int, vin: str = "",
                   note: str = "") -> None:
        with self.transaction() as c:
            c.execute(
                """INSERT INTO cursors (scope, vin, cursor_ts, updated_at, note)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(scope, vin) DO UPDATE SET
                       cursor_ts=excluded.cursor_ts,
                       updated_at=excluded.updated_at,
                       note=excluded.note""",
                (scope, vin, cursor_ts, _now(), note),
            )

    # -- observability ------------------------------------------------------

    def log_poll(self, endpoint: str, ok: bool, vin: str = "",
                 code: Any = None, msg: str = "", rows: Optional[int] = None,
                 duration_ms: Optional[float] = None) -> None:
        with self.transaction() as c:
            c.execute(
                """INSERT INTO poll_log (vin, endpoint, ok, code, msg, rows,
                       duration_ms, observed_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (vin, endpoint, 1 if ok else 0, str(code) if code is not None
                 else None, msg[:500], rows, duration_ms, _now()),
            )

    def recent_polls(self, limit: int = 20) -> List[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT * FROM poll_log ORDER BY observed_at DESC LIMIT ?", (limit,)))

    def stats(self, vin: str) -> Dict[str, int]:
        def count(table: str) -> int:
            return self._conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE vin=?", (vin,)).fetchone()[0]
        return {
            "vehicles": self._conn.execute(
                "SELECT COUNT(*) FROM vehicles").fetchone()[0],
            "states": count("vehicle_states"),
            "trips": count("trips"),
            "charging_sessions": count("charging_sessions"),
            "energy_reports": count("energy_reports"),
            "drive_sections": count("drive_sections"),
        }

    # -- retention ----------------------------------------------------------

    #: Tables that grow without bound but carry little long-term value. A
    #: poll every 15 minutes is ~35k state rows and ~35k poll-log rows per year
    #: per vehicle; the trip and charging tables hold the actual dataset and are
    #: never pruned.
    PRUNABLE = (("poll_log", "observed_at"),
                ("vehicle_states", "observed_at"),
                ("charging_samples", "observed_at"))

    def prune(self, days: int, dry_run: bool = False) -> Dict[str, int]:
        """Delete prunable rows older than ``days``. Returns rows removed per table.

        Only the high-volume operational tables are touched. Trips, charging
        sessions, energy reports and cursors are the dataset this whole package
        exists to collect; dropping them would quietly destroy the thing a
        retention policy is supposed to protect.
        """
        if days <= 0:
            return {table: 0 for table, _ in self.PRUNABLE}
        cutoff = _now() - days * 86400.0
        removed: Dict[str, int] = {}
        if dry_run:
            for table, column in self.PRUNABLE:
                removed[table] = self._conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column} < ?",
                    (cutoff,)).fetchone()[0]
            return removed
        with self.transaction() as c:
            for table, column in self.PRUNABLE:
                cur = c.execute(
                    f"DELETE FROM {table} WHERE {column} < ?", (cutoff,))
                removed[table] = cur.rowcount if cur.rowcount > 0 else 0
        return removed