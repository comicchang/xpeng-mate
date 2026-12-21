"""Health check for an xpengmate installation.

``check`` tells you whether a request *could* be signed; ``doctor`` answers the
question people actually have when something is not working: *which* part of
the installation is wrong. It walks the whole stack in order — interpreter, AES
backend, credentials, TEE key pool, database, cursor health, data coverage —
and reports each part as its own line, so a single failure never hides the
other nine.

Three rules shape the implementation:

**It never spends account quota unless asked.** The default run makes no
network request at all. A vehicle account is a real account with real rate
limiting, and a tool someone runs "to see why it broke" must not be the thing
that triggers the limiting. ``probe_network=True`` sends exactly one request,
to the cheapest authenticated read available, and reports the server's business
code verbatim.

**It never writes.** No collection pass, no cursor advance, no ``INSERT``, and
no ``CREATE TABLE``: the database is opened with ``create=False``, which skips
the schema script, the schema-version stamp and the WAL pragma that rewrites a
file header. Opening a 0-byte file with the normal path would silently turn it
into a 120 KB database — a diagnostic that rewrites the thing it is inspecting
is worse than one that reports it. A missing database is reported, never
created as a side effect of asking.

**It never raises.** Every check converts its own failure into a ``fail`` line
and the remaining checks still run. A diagnostic that dies on the first problem
is a diagnostic that only ever reports the first problem.

Status vocabulary, shared with the CLI's output:

``ok``    working as intended
``warn``  working, but something is off — stale data, a missing credential
          field, a stalled backfill
``fail``  not working; ``healthy`` is ``False`` while any of these remain.
          A credential field left as a ``.env.example`` placeholder is a
          ``fail`` even though every field is non-empty — see
          :func:`_credential_check`
``skip``  not attempted or not applicable — an empty database on a fresh
          install is normal, not a fault

``healthy`` is stricter than "no check failed". It also requires that some check
confirmed the *installation* itself is working — see :func:`_confirmed_ok` —
because a host with a fine interpreter, no database and no credentials passes
two checks and can run nothing, and calling that healthy is the one answer a
health check must never give. A ``warn`` deliberately does not make a run
unhealthy: that is what would teach an operator to ignore the tool after the
first week of stale readings.

The units of every figure quoted below are unconfirmed against a real vehicle.
These numbers are for comparing one vehicle against itself over time.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from . import __version__, crypto, endpoints as E
from .auth import load_credentials
from .clientinfo import DeviceProfile, load_client_profile
from .constants import CA_BUNDLE_ENV, EXTRA_HEADERS_ENV, WIDGET_BASE_ENV
from .models import UNKNOWN_UNIT
from .vehicle_models import vehicle_model_label
from .credentials import (CREDENTIAL_FIELDS, PLACEHOLDER_MARKERS,
                          REQUEST_REQUIRED_FIELDS, Credentials, blank_value,
                          merge_env, request_missing_fields)
from .errors import (BusinessCodeError, NotAuthenticatedError, ProtocolError,
                     XPengMateError)
from .http import ApiClient, rejection_for
from .signing import dumps
from .storage import CURSOR_SCOPE_TRIPS, SCHEMA_VERSION, Database

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

#: Ordering that folds several sub-results into one line. ``skip`` ranks
#: *below* ``ok`` because it means "not checked", not "checked and found
#: wanting": folding [ok, skip] into ``skip`` would make an install with five
#: stored trips and no charging sessions report as though nothing had been
#: verified.
_SEVERITY = {SKIP: 0, OK: 1, WARN: 2, FAIL: 3}

#: Anything outside :data:`_SEVERITY` sorts above ``fail`` rather than below
#: ``ok``. A default of ``0`` would tie an unrecognised word with ``skip`` and
#: make it vanish: a check emitting a status nobody has registered would fold
#: into a benign word, and ``healthy`` — computed from ``summary[FAIL]`` alone —
#: would still come back true. This module's own rule is that reporting a
#: system as healthy is the one answer a health check must never give, and a
#: status word this build cannot rank is exactly the case where the code is
#: wrong rather than the installation.
_UNRANKED_SEVERITY = max(_SEVERITY.values()) + 1

#: Checks that report on the machine this code runs on rather than on the
#: installation. Both pass on a host that has never collected anything, so
#: neither is evidence that the install works — see :func:`_confirmed_ok`.
_ENVIRONMENT_CHECKS = frozenset({"python", "aes_backend"})

#: Oldest interpreter this package supports. ``from __future__ import
#: annotations`` lets a module *write* PEP 604 unions without evaluating them
#: at import time, but it does not make them evaluable: any runtime
#: reflection (``typing.get_type_hints``, a doc generator, a validating
#: wrapper) evaluates the string on the running interpreter, and ``str | Path``
#: is a TypeError before 3.10. Every annotation below therefore spells its
#: unions out with :data:`typing.Union`, which reads the same and evaluates on
#: every version this package claims to support.
MIN_PYTHON = (3, 9)

#: Credential fields without which no request can be built *when the envelope
#: path is taken* — :data:`xpengmate.credentials.REQUEST_REQUIRED_FIELDS`. The
#: actual per-set rule (pool present ⇒ both tokens; no pool ⇒ single-pass
#: fallback needs only the signing set) lives in
#: :func:`xpengmate.credentials.request_missing_fields`, which every consumer
#: shares. Kept as a name for report formatting and tests.
REQUIRED_CREDENTIAL_FIELDS = REQUEST_REQUIRED_FIELDS

#: Credential fields reported as presence-only when blank. ``refresh_token``
#: is NOT here: the XP-Authorization envelope requires both tokens (see
#: :func:`xpengmate.authz.build_content`), so a blank one is a real defect and
#: must show up in the health report as missing. See :func:`_optional_fields`.
OPTIONAL_CREDENTIAL_FIELDS = ("uid", "vin")

#: Fields whose value can be a template rather than a credential. Imported from
#: :data:`xpengmate.credentials.CREDENTIAL_FIELDS`, the set the signing gate
#: checks, so the doctor and the gate cannot disagree about what a placeholder is.

#: No snapshot newer than this means live polling has stopped. A daemon polls
#: on the order of minutes; three hours is late enough that it is not jitter.
STALE_AFTER_SECONDS = 3 * 3600

#: How far behind the trip cursor may fall before it is called stuck.
#: ``trips/list`` has no cursor of its own, so backfill walks a 7-day timestamp
#: window at a time (``collectors.TripCollector.backfill``). Two full windows
#: of lag means the walk has stopped advancing, not that it is slow.
CURSOR_LAG_WARN_SECONDS = 14 * 86400

#: How far the cursor may trail the newest live snapshot before that is called
#: a stall rather than normal operation. A healthy collector always trails:
#: the cursor marks how far the historical walk has got, which is bounded by the
#: newest *trip*, while snapshots arrive every poll regardless of whether the
#: car moved. A poller on a one-minute interval therefore sits permanently a
#: minute behind, and flagging that would mark every working install broken.
#: One backfill window is the smallest gap that cannot be explained by polling
#: cadence alone.
BACKFILL_WINDOW_MS = 7 * 86400 * 1000


def _check(name: str, status: str, detail: str) -> Dict[str, str]:
    """One result line. ``detail`` is prose: this is meant to be read."""
    return {"name": name, "status": status, "detail": detail}


def _worst(statuses: List[str]) -> str:
    """The most severe of several sub-results, so one line can summarise many.

    The ranking is what keeps the fold honest: with ``skip`` below ``ok``, a
    run that verified part of a system and skipped the rest reports what it
    verified rather than hiding it behind the part it did not look at. An
    empty list is ``skip`` — nothing ran, which is all that can be said.

    A status outside :data:`_SEVERITY` is returned unchanged rather than
    folded into a word this build happens to know. Ranking it below
    everything is how a check that emits an unrecognised state gets reported
    as "not checked" while the vehicle it just polled reads as never seen.
    """
    if not statuses:
        return SKIP
    return max(statuses, key=lambda s: _SEVERITY.get(s, _UNRANKED_SEVERITY))


def _ago(seconds: float) -> str:
    """A duration as "3.2 h ago".

    Deliberately relative rather than an absolute stamp: on a health check the
    question is always "how stale", and "4.2 hours" answers it without making
    the reader subtract from the current time.
    """
    if seconds < 90:
        return f"{seconds:.0f} s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h ago"
    return f"{seconds / 86400:.1f} d ago"


def _confirmed_ok(checks: List[Dict[str, str]]) -> bool:
    """Whether any check confirmed the installation is in working order.

    ``healthy = (no failures)`` alone reports a fresh install as healthy: with
    no database and no credentials it still passes ``python`` and
    ``aes_backend``, so it comes out 2 ok / 3 warn / 0 fail and calls itself
    fine while nothing about it can run. Those two checks describe the host,
    not the installation, so they do not count as evidence — see
    :data:`_ENVIRONMENT_CHECKS`.

    Warns are deliberately *not* counted against the install either. Stale
    data or a stalled backfill on an otherwise working collector is exactly
    the state a health check exists to describe; painting it red would make
    the red meaningless. A warning is visible on its own line for that.
    """
    return any(entry["status"] == OK
               and entry["name"] not in _ENVIRONMENT_CHECKS
               for entry in checks)


def _redact_vin(vin: str) -> str:
    if not isinstance(vin, str) or len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def run_doctor(db_path: Union[str, Path],
               credentials_path: Optional[Union[str, Path]] = None,
               environ: Optional[Dict[str, str]] = None,
               *,
               probe_network: bool = False,
               overrides: Optional[Mapping[str, str]] = None,
               redact: bool = False) -> Dict[str, Any]:
    """Run every check and return a structured result.

    ``db_path`` and ``credentials_path`` are the same paths the CLI takes.
    ``environ`` overrides ``os.environ`` for the ``XPENG_*`` overlay; pass
    ``{}`` to check the files alone with no environment help.
    ``overrides`` carries command-line values (``app_id``, ``app_secret``). It
    is applied last, after the file and the environment, exactly as
    ``cli._load`` applies them, so ``doctor`` and ``check`` given the same
    arguments judge the same credentials.

    ``probe_network`` is the only way to cause a request, and it sends exactly
    one. Failures are reported as ``fail``/``warn`` lines, never raised: a
    health check that throws on the first problem reports only the first
    problem.

    The returned dict is plain data — ``checks``, a ``summary`` of counts per
    status, ``healthy`` (true when nothing failed *and* a check confirmed the
    installation itself works — :func:`_confirmed_ok`) and a per-vehicle
    ``vehicles`` breakdown — so the CLI can print it as JSON, a table, or
    nothing at all.
    """
    checks: List[Dict[str, str]] = []
    creds, credential_error = _load_credentials(credentials_path, environ,
                                                overrides)

    checks.append(_python_check())
    checks.append(_aes_check())
    checks.append(_credential_check(creds, credential_error, credentials_path))
    checks.append(_tee_pool_check(creds))

    db, db_error = _open_database(db_path)
    reports: List[Dict[str, Any]] = []
    if db is None:
        checks.append(db_error)
        checks.append(_skipped("database_counts",
                               "no database to read"))
        checks.append(_skipped("poll_activity",
                               "no database to read"))
        checks.append(_skipped("collection_freshness",
                               "no database to read"))
        checks.append(_skipped("trip_cursor", "no database to read"))
        checks.append(_skipped("data_gaps", "no database to read"))
    else:
        now = time.time()
        try:
            checks.append(_schema_check(db, db_path))
            reports = _vehicle_reports(db, now)
            checks.append(_counts_check(reports))
            checks.append(_poll_activity_check(db, now))
            checks.append(_freshness_check(reports))
            checks.append(_cursor_check(reports))
            checks.append(_gaps_check(reports))
        finally:
            db.close()

    checks.append(_network_check(creds, probe_network, environ=environ))

    summary = {status: 0 for status in (OK, WARN, FAIL, SKIP)}
    for entry in checks:
        summary[entry["status"]] = summary.get(entry["status"], 0) + 1
    summary["total"] = len(checks)

    # A status word this build cannot rank means some check is reporting
    # something the rest of this module was never taught to interpret. That is
    # a defect in the reporting, not evidence about the installation, so it
    # must not be allowed to pass for a healthy one.
    unranked = sorted({e["status"] for e in checks
                       if e["status"] not in _SEVERITY})

    if redact and reports:
        vin_map = {
            str(r["vin"]): _redact_vin(str(r["vin"]))
            for r in reports
            if r.get("vin")
        }
        redacted_reports: List[Dict[str, Any]] = []
        for r in reports:
            copy = dict(r)
            if copy.get("vin") in vin_map:
                copy["vin"] = vin_map[copy["vin"]]
            redacted_reports.append(copy)
        reports = redacted_reports
        for entry in checks:
            detail = entry.get("detail", "")
            for raw_vin, masked_vin in vin_map.items():
                if raw_vin in detail:
                    detail = detail.replace(raw_vin, masked_vin)
            entry["detail"] = detail

    result: Dict[str, Any] = {
        "xpengmate_version": __version__,
        "python_version": "%d.%d.%d" % sys.version_info[:3],
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "db_path": str(db_path),
        "credentials_path": str(credentials_path) if credentials_path else None,
        "probe_network": probe_network,
        "checks": checks,
        "summary": summary,
        "unranked_statuses": unranked,
        "healthy": summary[FAIL] == 0 and not unranked and _confirmed_ok(checks),
        "vehicles": reports,
    }
    if redact:
        result["redacted"] = True
    return result


# --- individual checks ------------------------------------------------------


def _unparsable_modules() -> Optional[List[str]]:
    """Modules of this package the running interpreter cannot parse.

    A version comparison answers "is this interpreter supported"; it does not
    answer "will this package load here", and those come apart the moment a
    module uses syntax the version table does not cover. Compiling the sources
    in memory is the cheapest honest test — it executes nothing, imports
    nothing and writes nothing (no ``__pycache__``), unlike ``py_compile``.

    ``None`` means there was no source to read at all, as in a frozen or
    zipped install. That is not a fault, so the check then reports the
    interpreter alone rather than guessing about a sweep it could not run.
    """
    try:
        sources = sorted(Path(__file__).resolve().parent.glob("*.py"))
    except OSError:
        return None
    if not sources:
        return None
    broken: List[str] = []
    for source in sources:
        try:
            compile(source.read_text(encoding="utf-8"), str(source), "exec")
        except (OSError, SyntaxError, ValueError) as exc:
            # ValueError covers UnicodeDecodeError; both name a file an
            # operator has to look at, which is more than a bare count does.
            broken.append(f"{source.name} ({type(exc).__name__})")
    return broken


def _python_check() -> Dict[str, str]:
    """The interpreter, and whether this package can actually load on it.

    Two questions, not one. ``MIN_PYTHON`` is the supported floor; the parse
    sweep answers the question a version tuple cannot — whether the modules on
    disk are ones *this* interpreter accepts. That is also why the too-old
    branch must not claim to have died at import time on the way here: reading
    this line at all is the proof that the import succeeded.
    """
    version = "%d.%d.%d" % sys.version_info[:3]
    broken = _unparsable_modules()
    if broken is None:
        sweep = ""
    elif broken:
        sweep = ("; %d module(s) do not parse here: %s"
                 % (len(broken), ", ".join(broken)))
    else:
        sweep = "; every module in the package parses here"

    if sys.version_info < MIN_PYTHON:
        return _check("python", FAIL,
                      f"Python {version} is older than the required "
                      f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}{sweep}. This build is "
                      "unsupported on this interpreter; the fact that you are "
                      "reading this line only means the import of "
                      "xpengmate.doctor did succeed, not that the rest of "
                      "the package will.")
    if broken:
        return _check("python", FAIL,
                      f"Python {version} on {sys.platform}{sweep}. The "
                      "interpreter is supported but the package does not load "
                      "on it, so at least one module uses syntax this "
                      "interpreter cannot read.")
    return _check("python", OK, f"Python {version} on {sys.platform}{sweep}")


def _aes_check() -> Dict[str, str]:
    """AES availability is a warning, never a failure.

    Signing, request construction and everything this module does offline are
    standard-library only. AES is needed for exactly two things: decrypting an
    extracted App Group plist, and building the XP-Authorization envelope. An
    operator who exports a decrypted JSON credentials file never needs it, and
    failing them out of a health check over a package they do not use would be
    wrong.
    """
    try:
        name = crypto.backend_name()
    except XPengMateError as exc:
        return _check("aes_backend", WARN,
                      f"no AES backend importable ({type(exc).__name__}). "
                      "Signing and offline request construction still work; "
                      "AES is only needed to decrypt App Group credentials and "
                      "to build XP-Authorization. Install it with "
                      "'pip install cryptography' if either is needed.")
    return _check("aes_backend", OK, f"AES backend: {name}")


def _load_credentials(credentials_path: Optional[Union[str, Path]],
                      environ: Optional[Dict[str, str]],
                      overrides: Optional[Mapping[str, str]]
                      ) -> Tuple[Credentials, Optional[str]]:
    """Load credentials, returning the failure instead of raising.

    A missing or malformed credentials file is one of the things this check
    exists to explain, so it becomes a ``fail`` line rather than an exception.
    Every later check still runs against the empty-but-valid ``Credentials``
    that is returned alongside it.
    """
    creds = Credentials()
    if credentials_path:
        try:
            creds = load_credentials(credentials_path)
        except Exception as exc:                       # noqa: BLE001
            # Any loader failure is a credential problem, whatever its type;
            # naming the class is more useful here than a taxonomy.
            return Credentials(), f"{type(exc).__name__}: {exc}"
    try:
        merge_env(creds, environ)
    except Exception as exc:                           # noqa: BLE001
        return creds, f"environment overlay failed — {type(exc).__name__}: {exc}"
    for name, value in (overrides or {}).items():
        if value:
            setattr(creds, name, value)
    return creds, None


def _optional_fields(creds: Credentials) -> str:
    """Presence, never value.

    The one field a credentials report must not print is a token. ``uid`` and
    ``vin`` are listed as set/absent rather than by value for the same reason:
    a doctor output gets pasted into an issue tracker far more often than it
    gets read in place.
    """
    return "; ".join("%s=%s" % (name, "absent"
                                if blank_value(getattr(creds, name, ""))
                                else "set")
                     for name in OPTIONAL_CREDENTIAL_FIELDS)


def placeholder_fields(creds: Credentials) -> List[str]:
    """Names of the credential fields still holding a template value.

    Public because ``cli.cmd_check`` answers the same question and has to
    reach the same verdict; one predicate for both tools is the point. A field
    is reported when it contains a marker from :data:`PLACEHOLDER_MARKERS` —
    an empty field is missing, not a placeholder, and the two are reported
    separately because the fixes differ.
    """
    return [name for name in CREDENTIAL_FIELDS
            if any(marker in (getattr(creds, name, "") or "")
                   for marker in PLACEHOLDER_MARKERS)]


def credentials_source(creds: Credentials,
                       credentials_path: Optional[Union[str, Path]]) -> str:
    """Where the loaded credentials came from, in one fixed wording.

    ``cli.cmd_check`` prints the same string. Two health tools describing the
    same credential differently is how an operator ends up looking at the
    wrong file.
    """
    if not credentials_path:
        return "environment/defaults (no credentials file given)"
    return creds.source or str(credentials_path)


def _credential_check(creds: Credentials, error: Optional[str],
                      credentials_path: Optional[Union[str, Path]]
                      ) -> Dict[str, str]:
    """Report every unusable signing field at once.

    ``Credentials.require_signing_material`` stops at the first one, which is
    right for a request path and wrong for a diagnostic: an operator fixing a
    setup wants the whole list, in one pass, not a game of whack-a-mole.

    A template placeholder is a ``fail``, not a ``warn``: a missing field stops
    the request, but a placeholder does not — it is present, non-empty and
    signs cleanly, so the collector sends the literal text ``<access_token>``
    as a bearer token and the server answers with an opaque rejection. Calling
    that "incomplete, but working" is the one answer a health check must never
    give.
    """
    if error is not None:
        return _check("credentials", FAIL,
                      f"could not load credentials — {error}. Nothing that "
                      "signs a request will run until this is fixed.")

    missing = list(request_missing_fields(creds))
    placeholders = placeholder_fields(creds)
    source = credentials_source(creds, credentials_path)

    if placeholders:
        return _check("credentials", FAIL,
                      "placeholder values, not real credentials — "
                      + ", ".join(placeholders)
                      + (f"; also missing {', '.join(missing)}" if missing else "")
                      + ". These are the angle-bracketed templates that ship "
                        "in .env.example, which the README tells you to copy "
                        "to .env unedited; each one has to be replaced with "
                        "the owner's own value in the credentials file or the "
                        "matching XPENG_* environment variable. Until then "
                        "the literal placeholder text is what gets signed "
                        "and sent. "
                      + f"source={source}; " + _optional_fields(creds))

    if missing:
        return _check("credentials", WARN,
                      "incomplete — missing " + ", ".join(missing)
                      + f"; source={source}; " + _optional_fields(creds))
    return _check("credentials", OK,
                  f"complete; source={source}; " + _optional_fields(creds))


def _tee_pool_check(creds: Credentials) -> Dict[str, str]:
    """Whether XP-Authorization can be constructed at all.

    ``_tee_pool`` is the attribute ``Credentials.require_authorization``
    reads and there is no public accessor for it; ``cli.cmd_check`` already
    reads it the same way.
    """
    pool = getattr(creds, "_tee_pool", None)
    if pool is None:
        return _check("tee_pool", WARN,
                      "no TEE secret key pool (tee_secret in the credentials "
                      "file, or XPENG_TEE_KEYS_JSON). XP-Authorization cannot "
                      "be constructed, so requests fall back to single-pass "
                      "signing. The telemetry endpoints may still accept that; "
                      "the network probe is what finds out.")
    try:
        size = len(pool)
    except TypeError:
        size = 0
    if size <= 0:
        return _check("tee_pool", WARN,
                      "TEE secret key pool is empty; XP-Authorization cannot "
                      "be constructed.")
    return _check("tee_pool", OK,
                  f"TEE pool holds {size} key(s); XP-Authorization can be "
                  "constructed.")


def _open_database(db_path: Union[str, Path]
                   ) -> Tuple[Optional[Database], Optional[Dict[str, str]]]:
    """Open an *existing* database read-only, or explain why it could not be.

    ``Database(target)`` creates the file, its parent directory and its whole
    schema when they are absent — so a stray 0-byte file becomes a 120 KB
    database merely by being inspected. ``create=False`` skips the schema
    script, the version stamp and the WAL pragma, leaving the file byte
    identical. A missing file is reported, never created as a side effect of
    asking.
    """
    target = Path(db_path)
    if not target.exists():
        return None, _check(
            "database", WARN,
            f"no database at {target} yet. It is created by the first "
            "collection pass, so this is normal on a fresh install; every "
            "check that needs stored data is skipped.")
    try:
        db = Database(target, create=False)
        # Opening read-only means a file that exists but was never
        # initialised (a stray 0-byte file, a truncated copy) has no tables.
        # Without this the later queries raise sqlite3.OperationalError, and a
        # diagnostic that dies is worse than one that reports.
        has_schema = db.aggregate(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='vehicles'").fetchone()[0]
        if not has_schema:
            db.close()
            return None, _check(
                "database", WARN,
                f"{target} exists but holds no xpengmate schema "
 "(no vehicles table). It is safe to delete; the next collection pass "
                "creates a fresh one. Nothing has been written to it.")
        return db, None
    except XPengMateError as exc:
        # SchemaVersionError lands here: a newer build wrote this file, and
        # opening it with this build is exactly what must not happen.
        return None, _check("database", FAIL,
                            f"cannot open {target} — {type(exc).__name__}: {exc}")
    except (sqlite3.Error, OSError) as exc:
        return None, _check("database", FAIL,
                            f"cannot open {target} — {type(exc).__name__}: {exc}")


def _schema_check(db: Database, db_path: Union[str, Path]) -> Dict[str, str]:
    """Report the schema version actually on disk.

    Named ``schema``, not ``database``: :func:`_open_database` already emits a
    ``database`` line saying whether the file could be opened, and ``checks``
    is a JSON contract that consumers key by name. Two entries both named
    ``database`` would make a dict built from that list silently keep only one.

    ``Database`` has no public accessor for the marker, and its open-time check
    only rejects a *newer* schema, so the stored value is read through
    :meth:`~xpengmate.storage.Database.aggregate`, the declared read-only
    escape hatch that ``stats.py`` and ``webreport.py`` also use.
    """
    try:
        row = db.aggregate(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.Error as exc:
        return _check("schema", FAIL,
                      f"{db_path} opened but its meta table is unreadable — "
                      f"{type(exc).__name__}: {exc}")
    if row is None:
        return _check("schema", WARN,
                      f"{db_path} opened but carries no schema_version marker; "
                      "it was probably not created by this package.")
    try:
        found = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return _check("schema", WARN,
                      f"{db_path} has an unreadable schema_version marker "
                      f"{row['value']!r}; leaving it alone is what this "
                      "package does when it opens the file.")
    if found > SCHEMA_VERSION:
        return _check("schema", FAIL,
                      f"{db_path} has schema version {found}; this build "
                      f"understands {SCHEMA_VERSION}. Opening it would write "
                      "rows the newer schema reads differently.")
    if found < SCHEMA_VERSION:
        return _check("schema", WARN,
                      f"{db_path} has schema version {found}, older than this "
                      f"build's {SCHEMA_VERSION}. The schema is additive, so "
                      "this is safe; re-running a collection pass will "
                      "backfill whatever is missing.")
    return _check("schema", OK,
                  f"{db_path} opened; schema version {found}")


def _vehicle_reports(db: Database, now: float) -> List[Dict[str, Any]]:
    """Per-vehicle facts every database check below is derived from.

    Gathered once so the counts, freshness, cursor and coverage checks all see
    the same snapshot of the file rather than three slightly different ones.
    """
    reports: List[Dict[str, Any]] = []
    for row in db.vehicles():
        vin = row["vin"]
        latest = db.latest_state(vin)
        cursor_ms = db.get_cursor(CURSOR_SCOPE_TRIPS, vin)
        observed_at = float(latest["observed_at"]) if latest else None
        state_age = (now - observed_at) if observed_at is not None else None
        # db.stats() reports 'vehicles' as a database-wide count and the rest
        # per VIN. Kept verbatim rather than reshaped, so this report and the
        # storage layer never disagree about what the number means.
        reports.append({
            "vin": vin,
            "vehicle_type_name": row["vehicle_type_name"],
            "plate_present": bool(row["plate_no"]),
            "row_counts": dict(db.stats(vin)),
            "last_state_observed_at": observed_at,
            "last_state_age_seconds": state_age,
            "trips_cursor_ms": cursor_ms,
            "trips_cursor_age_seconds": ((now - cursor_ms / 1000.0)
                                         if cursor_ms is not None else None),
            "open_charging_session": db.open_session(vin) is not None,
        })
    return reports


def _counts_check(reports: List[Dict[str, Any]]) -> Dict[str, str]:
    if not reports:
        return _check("database_counts", SKIP,
                      "no vehicles recorded; there is nothing to count")
    detail = "; ".join(
        "%s: %d trips, %d states, %d charging, %d energy reports, "
        "%d drive sections" % (
            r["vin"], r["row_counts"]["trips"], r["row_counts"]["states"],
            r["row_counts"]["charging_sessions"],
            r["row_counts"]["energy_reports"],
            r["row_counts"]["drive_sections"])
        for r in reports)
    return _check("database_counts", OK, detail)



#: How old the newest successful poll may be before the collector is declared
#: stopped. The default collection interval is 900 s, so an hour tolerates a
#: few missed cycles and a suspended laptop while still catching a daemon that
#: died days ago.
POLL_STALE_SECONDS = 3600


def _poll_activity_check(db: Database, now: float) -> Dict[str, str]:
    """Is the collector still polling, as opposed to is the car parked?

    ``collection_freshness`` cannot answer this. A vehicle that has not moved
    produces no new snapshot either, so a car parked for a week and a collector
    that stopped a week ago are indistinguishable from stored data alone —
    and the freshness check can only ever warn about both.

    ``poll_log`` is the record of *attempts*, not of movement: a parked car is
    still polled every interval. So a recent successful row proves the
    collector is alive, and its absence proves it is not. This is the only
    signal that separates the two cases, and it is what stops a long-dead
    daemon from reporting itself healthy forever.
    """
    try:
        row = db.aggregate(
            "SELECT COUNT(*), MAX(observed_at) FROM poll_log WHERE ok = 1"
        ).fetchone()
    except Exception as exc:
        return _check("poll_activity", WARN,
                      f"cannot read poll_log: {type(exc).__name__}: {exc}")
    total, newest = row[0], row[1]
    if not total or newest is None:
        return _check(
            "poll_activity", WARN,
            "no successful poll has ever been recorded. If the collector has "
            "not run yet this is expected; if it has, its log is empty.")
    age = now - float(newest)
    if age > POLL_STALE_SECONDS:
        return _check(
            "poll_activity", FAIL,
            "the last successful poll was %s, past the staleness threshold "
            "of %s — the collector is not running (or its database is not "
            "this one)" % (_ago(age), _ago(POLL_STALE_SECONDS)))
    return _check("poll_activity", OK,
                  "last successful poll %s (%d successful poll(s) recorded)"
                  % (_ago(age), total))


def _freshness_check(reports: List[Dict[str, Any]]) -> Dict[str, str]:
    """How long since each vehicle was last seen, per VIN.

    A vehicle that has not moved still reports, so age here means "the poller
    is not reaching the API", never "the car is off".
    """
    if not reports:
        return _check("collection_freshness", SKIP, "no vehicles recorded")
    statuses: List[str] = []
    details: List[str] = []
    for r in reports:
        age = r["last_state_age_seconds"]
        if age is None:
            statuses.append(SKIP)
            details.append("%s: no snapshot ever recorded" % r["vin"])
        elif age > STALE_AFTER_SECONDS:
            statuses.append(WARN)
            details.append(
                "%s: last snapshot %s — collection is not running, or is "
                "failing on every request" % (r["vin"], _ago(age)))
        else:
            statuses.append(OK)
            details.append("%s: last snapshot %s" % (r["vin"], _ago(age)))
    return _check("collection_freshness", _worst(statuses), "; ".join(details))


def _cursor_check(reports: List[Dict[str, Any]]) -> Dict[str, str]:
    """Whether trip backfill is still advancing.

    ``trips/list`` has no cursor of its own, so the collector walks a 7-day
    timestamp window and stores the resume point in ``cursors``. Two symptoms
    mean the walk has stopped: the resume point falling further behind the wall
    clock with every pass, and the resume point sitting more than one window
    *behind* the newest live snapshot while that snapshot keeps updating.

    The second test is the one that catches the confusing case — live polling
    working while historical backfill is stuck — but it needs the window
    tolerance above, because a healthy cursor trails the newest snapshot by
    design and an untoleranced comparison would fail every working install.
    """
    if not reports:
        return _check("trip_cursor", SKIP, "no vehicles recorded")
    statuses: List[str] = []
    details: List[str] = []
    for r in reports:
        vin = r["vin"]
        lag = r["trips_cursor_age_seconds"]
        if lag is None:
            statuses.append(WARN)
            details.append("%s: no trips cursor — trip backfill has never run"
                           % vin)
            continue

        cursor_ms = r["trips_cursor_ms"]
        observed_at = r["last_state_observed_at"]
        trail_ms = (observed_at * 1000.0 - cursor_ms
                    if observed_at is not None else 0.0)
        behind_snapshot = trail_ms > BACKFILL_WINDOW_MS

        if behind_snapshot:
            statuses.append(WARN)
            details.append(
                "%s: trips cursor is %s behind the newest snapshot (%s) — "
                "live polling is running while trip backfill is stuck"
                % (vin, _ago(trail_ms / 1000.0),
                   _ago(r["last_state_age_seconds"])))
        elif lag > CURSOR_LAG_WARN_SECONDS:
            statuses.append(WARN)
            details.append(
                "%s: trips cursor is %s behind now; backfill is not keeping up"
                % (vin, _ago(lag)))
        else:
            statuses.append(OK)
            details.append("%s: trips cursor %s behind now" % (vin, _ago(lag)))

    return _check("trip_cursor", _worst(statuses), "; ".join(details))


def _gaps_check(reports: List[Dict[str, Any]]) -> Dict[str, str]:
    """What the database does not have yet.

    Both empty cases are ``skip`` rather than ``fail`` because both are the
    normal state of a fresh installation, and a health check that reports a new
    user as broken teaches them to ignore it.
    """
    if not reports:
        return _check("data_gaps", SKIP,
                      "no vehicles recorded; nothing to check for gaps")
    trips = sum(r["row_counts"]["trips"] for r in reports)
    sessions = sum(r["row_counts"]["charging_sessions"] for r in reports)
    statuses: List[str] = []
    details: List[str] = []

    if trips:
        statuses.append(OK)
        details.append("%d trip(s) stored" % trips)
    else:
        statuses.append(SKIP)
        details.append(
            "no trips stored — normal on a fresh install; run the trip "
            "backfill to populate them")

    if sessions:
        statuses.append(OK)
        details.append("%d charging session(s) stored" % sessions)
    else:
        statuses.append(SKIP)
        details.append(
            "no charging sessions stored — expected rather than broken: the "
            "API exposes only the latest charging record, so a session is only "
            "ever captured if the collector polls while it is running")

    return _check("data_gaps", _worst(statuses), "; ".join(details))


def _network_check(
    creds: Credentials,
    probe: bool,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """One authenticated request, and only if one was asked for.

    The endpoint is the energy-report vehicle list: the cheapest authenticated
    read that answers with a business code, and one that touches no vehicle so
    the probe cannot itself perturb the dataset. The method comes from the
    recovered registry rather than being assumed — ``endpoints.ENERGY_VEHICLE_LIST``
    is a POST with an empty body, which is what the SDK actually calls.

    A business-code rejection has to be read the way the collector reads it.
    ``ApiClient.request`` classifies the envelope with
    :func:`xpengmate.http.rejection_for`, and every collector re-raises the
    ``NotAuthenticatedError`` it yields, aborting the whole pass. This probe
    calls that same function. Reporting the same codes as "signing works, the
    endpoint refused it" sends the operator to debug the one part that is
    working, and a second copy of the rules is how the two drift apart.
    """
    if not probe:
        return _check("network_probe", SKIP,
                      "not requested — a health check must not spend account "
                      "quota nobody asked it to spend. Re-run with the probe "
                      "option to send exactly one request.")

    missing = list(request_missing_fields(creds))
    if missing:
        # Not attempted is a skip, not a failure: nothing reached the network.
        # The credentials check reports the missing fields as FAIL/WARN itself.
        return _check("network_probe", SKIP,
                      "not attempted - cannot sign a request without "
                      + ", ".join(missing))

    endpoint = E.ENERGY_VEHICLE_LIST
    env = os.environ if environ is None else environ
    platform_val = (env.get("XPENG_PLATFORM") or "").strip().lower()
    scheme = "android" if platform_val == "android" else "ios"
    client_type = 1 if scheme == "android" else 2

    try:
        # package_name stays empty on host-detected defaults (``creds.app_id``
        # is XP-Appid, not package_name). Operators who supply
        # XPENG_CLIENT_INFO_JSON get the exact same DeviceProfile as CLI calls.
        profile = load_client_profile(
            device_id=creds.device_id,
            scheme=scheme,
            environ=env,
        )
        client_kwargs: Dict[str, Any] = {
            "device": profile,
            "max_attempts": 1,
            "scheme": scheme,
            "client_type": client_type,
        }
        ca_bundle = (env.get(CA_BUNDLE_ENV) or "").strip()
        if ca_bundle:
            client_kwargs["ca_bundle"] = ca_bundle
        widget_base = (env.get(WIDGET_BASE_ENV) or "").strip()
        if widget_base:
            client_kwargs["widget_base_url"] = widget_base
        raw_extra = (env.get(EXTRA_HEADERS_ENV) or "").strip()
        if raw_extra:
            parsed_extra = json.loads(raw_extra)
            if not isinstance(parsed_extra, dict):
                raise XPengMateError(
                    f"{EXTRA_HEADERS_ENV} must be a JSON object"
                )
            client_kwargs["post_sign_headers"] = {
                str(k): str(v) for k, v in parsed_extra.items()
            }
        # max_attempts=1: this is a probe, not a client. One request, one answer,
        # no exponential backoff turning a health check into a minute of waiting.
        client = ApiClient(creds, **client_kwargs)
        url = endpoint.url(client.base_url)
        body = dumps({}) or b""
        headers = client.build_headers(endpoint.method, url, body, None)
        # _send_with_retries returns the raw envelope, which is what carries the
        # business code. ApiClient.request() deliberately hides it behind an
        # exception, and this check is required to report the server's own
        # words rather than a paraphrase.
        response = client._send_with_retries(endpoint.method, url, body,
                                             lambda: dict(headers))
    except NotAuthenticatedError as exc:
        return _check("network_probe", FAIL,
                      f"{endpoint.method} {endpoint.path} — HTTP rejected the "
                      f"credentials ({exc}). The access token is most likely "
                      "expired; re-extract it rather than retrying.")
    except XPengMateError as exc:
        return _check("network_probe", FAIL,
                      f"{endpoint.method} {endpoint.path} — "
                      f"{type(exc).__name__}: {exc}")
    except Exception as exc:                           # noqa: BLE001
        # DNS, TLS, a proxy, a socket timeout — none of them are ours to name
        # more precisely than the class, and all of them must not end the run.
        return _check("network_probe", FAIL,
                      f"{endpoint.method} {endpoint.path} — unexpected "
                      f"{type(exc).__name__}: {exc}")

    detail = (f"{endpoint.method} {endpoint.path} — HTTP {response.status}, "
              f"business code {response.code!r}, msg {response.msg!r}")
    # Classified by the same function ApiClient.request uses, not by a copy of
    # its rules, so the probe and the collector classify one envelope alike.
    try:
        rejection = rejection_for(response, endpoint.path)
    except Exception as exc:                           # noqa: BLE001
        # rejection_for does not raise on any JSON envelope value; this guards
        # a regression in it. An answer that cannot be classified is not a
        # pass, and the run must end with a line, not a traceback.
        return _check("network_probe", FAIL,
                      detail + ". Could not classify the answer: "
                      f"{type(exc).__name__}: {exc}")
    if isinstance(rejection, NotAuthenticatedError):
        return _check("network_probe", FAIL,
                      detail + ". The signature was accepted and the request "
                      "understood — the server rejected the *credentials*, so "
                      "the access token is most likely expired. Re-extract it "
                      "rather than retrying; a retry with the same token will "
                      "be rejected the same way, and a collection pass aborts "
                      "on this code.")
    if isinstance(rejection, BusinessCodeError):
        # Tested before ProtocolError, which it subclasses.
        return _check("network_probe", WARN,
                      detail + ". Not an auth code, so this is an endpoint- or "
                      "account-state error rather than a rejected token: the "
                      "collector raises BusinessCodeError on it and carries on "
                      "with the rest of the pass.")
    if rejection is not None:
        # Header-phase 12001101: the gateway refused what this install sent,
        # before it read the credentials. Nothing it sends will be collected
        # until the header defect is fixed, so this is a fault, not a warning.
        return _check("network_probe", FAIL,
                      detail + ". Refused at the header layer, before the "
                      "credentials were read: a defect in what this client "
                      "sent. Re-extracting the token will not fix it.")
    if response.data is None:
        return _check("network_probe", WARN,
                      detail + ". Success envelope carried no data field.")
    return _check("network_probe", OK, detail)


def _skipped(name: str, reason: str) -> Dict[str, str]:
    return _check(name, SKIP, reason)


#: Maximum length for a copy-paste GitHub Issue diagnostic report.
ISSUE_REPORT_MAX_CHARS = 4000

_RE_HOME_UNIX = re.compile(r"(/(?:Users|home)/)(?!<USER>)[^/\s'\"`]+")
_RE_HOME_WIN = re.compile(r"([A-Za-z]:\\Users\\)(?!<USER>)[^\\\s'\"`]+")
_RE_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_RE_VIN = re.compile(
    r"\b(?=[A-HJ-NPR-Z0-9]{17}\b)(?=.*[A-HJ-NPR-Z])(?=.*[0-9])[A-HJ-NPR-Z0-9]{17}\b"
)
_RE_COORD = re.compile(
    r"(?i)\b(lat(?:itude)?|lon(?:gitude)?)\s*([:=])\s*[\"']?-?\d{1,3}\.\d+[\"']?"
)
_RE_LONG_TOKEN = re.compile(r"(?<![A-Za-z0-9_<])[A-Za-z0-9+_-]{48,}={0,2}(?![A-Za-z0-9_>])")
_RE_LONG_NUM = re.compile(r"\b\d{8,}\b")


def double_redact_text(text: str) -> str:
    """Idempotent second-pass redaction for shareable diagnostic reports.

    Masks local home usernames, JWTs, 17-character VINs, quoted or bare
    lat/lon coordinates, opaque 48+ char tokens, and 8+ digit numeric IDs.
    Running this function twice yields identical output.
    """
    out = _RE_HOME_UNIX.sub(r"\1<USER>", text)
    out = _RE_HOME_WIN.sub(r"\1<USER>", out)
    out = _RE_JWT.sub("<JWT>", out)
    out = _RE_COORD.sub(r"\1\2<COORD>", out)
    out = _RE_VIN.sub("<VIN>", out)
    out = _RE_LONG_TOKEN.sub("<TOKEN>", out)
    out = _RE_LONG_NUM.sub("<NUM>", out)
    return out


def format_issue_report(
    report: Mapping[str, Any],
    *,
    max_chars: int = ISSUE_REPORT_MAX_CHARS,
) -> str:
    """Render a compact, double-redacted Markdown diagnostic report (<=4000 chars).

    Designed for pasting straight into a GitHub Issue: contains zero raw VINs,
    tokens, UIDs, plates, coordinates, or local usernames, while preserving
    environment versions, commercial model labels, check statuses, row counts,
    and unit-confirmation markers.
    """
    summary = report.get("summary") or {}
    lines: List[str] = [
        "### XPengMate Diagnostic Snapshot (Redacted)",
        "",
        f"- **Version**: `xpengmate {report.get('xpengmate_version', '?')}` "
        f"| **Python**: `{report.get('python_version', '?')}` "
        f"| **OS**: `{platform.system()} {platform.machine()}`",
        f"- **Healthy**: `{bool(report.get('healthy'))}` "
        f"(`{summary.get('ok', 0)} ok / {summary.get('warn', 0)} warn / "
        f"{summary.get('fail', 0)} fail / {summary.get('skip', 0)} skip`)",
        f"- **Unit Status**: `{UNKNOWN_UNIT}` | **Network Probe**: `{bool(report.get('probe_network'))}`",
    ]

    vehicles = report.get("vehicles") or []
    if vehicles:
        lines.append("")
        lines.append("#### Vehicles (VINs & plates omitted)")
        for idx, v in enumerate(vehicles, start=1):
            label = vehicle_model_label(
                vehicle_type_name=v.get("vehicle_type_name")
            ) or "unknown"
            counts = v.get("row_counts") or {}
            lines.append(
                f"- Vehicle #{idx}: model=`{label}` | "
                f"states={counts.get('states', 0)} "
                f"trips={counts.get('trips', 0)} "
                f"charging={counts.get('charging_sessions', 0)} "
                f"energy={counts.get('energy_reports', 0)}"
            )

    lines.append("")
    lines.append("#### Checks")
    for chk in report.get("checks") or []:
        name = chk.get("name", "?")
        status = chk.get("status", "?")
        detail = double_redact_text(str(chk.get("detail", "")))
        if len(detail) > 180:
            detail = detail[:177] + "..."
        lines.append(f"- `[{status}]` **{name}**: {detail}")

    rendered = double_redact_text("\n".join(lines))
    limit = max(200, int(max_chars))
    if len(rendered) <= limit:
        return rendered
    suffix = "\n...(truncated to fit issue report limit)"
    return rendered[: limit - len(suffix)] + suffix