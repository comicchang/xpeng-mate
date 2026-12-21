"""Command-line interface.

Subcommands
-----------
:func:`build_parser` is the list of record — one ``add()`` call per command —
and :data:`COMMANDS` below binds each name to its handler. This docstring
deliberately does not restate the names. A hand-kept copy of a registry is
wrong the first time a command is added, and the person who finds out is a
user grepping the source for a command they were told exists; ``--help`` and
the README's command table are where that list stays current.

Two things are worth knowing without running ``--help``. Every global option
is accepted on either side of the subcommand name, so ``xpengmate report
--db x.db`` and ``--db x.db report`` are the same invocation. And several
commands need neither credentials nor a network request, which is the fastest
way to confirm an installation is sane — the README's command table carries
the per-command network and write columns.

Units
-----
Values whose unit the server documents as a *type* but never as a *unit* are
printed as the server sent them, tagged :data:`~models.UNKNOWN_UNIT` instead
of named. ``soc=0.62`` may be 62 % on a 0–100 scale or 0.62 % on a 0–1 scale
and nothing so far rules either out, so a ``%`` here is not a rounding
convention — it is an unproven claim made to look settled, which is exactly
what this package exists to avoid. See :func:`_unconfirmed`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from . import __version__, endpoints as E
from .constants import CA_BUNDLE_ENV, EXTRA_HEADERS_ENV, WIDGET_BASE_ENV
from .auth import load_credentials, select_choice
from .clientinfo import DeviceProfile, load_client_profile, redact_client_info
from .collectors import Collector
from .credentials import (Credentials, merge_env, request_missing_fields)
from .errors import ConfigurationError, XPengMateError
from .http import ApiClient, redact_headers
from .models import UNKNOWN_UNIT, parse_vehicles
from .mqtt_client import PahoMqttClientAdapter
from .publisher import StatePublisher
from .car_link import CarLink
from .mqtt_inbound import TelemetryAccumulator
from .mqtt_sub import PahoMqttSubscriber, parse_topics
from .geofence import (FILE_FORMAT_VERSION, Fence, FenceSet,
                       GeofenceFileError, Point, gcj02_to_wgs84)
from .sampler import (MAX_INTERVAL_S, MIN_INTERVAL_S, MODE_CHARGING,
                      MODE_ERROR, MODE_IDLE, SamplingPolicy)
from .storage import Database
from .webreport import render_html

DEFAULT_DB = "xpengmate.db"
DEFAULT_HTML = "xpengmate-report.html"


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _unconfirmed(value) -> str:
    """Render a value whose unit this package refuses to guess.

    The server fixes the *type* of ``battery_soc``, ``total_mileage`` and
    ``timeToCompleteCharge`` but documents no unit for any of them, and no
    live capture has pinned one. Appending ``%`` — or ``km``, or ``min`` —
    therefore asserts something unproven, and a confidently wrong unit is
    worse than a missing one because it survives into whatever the reader
    does next.

    So the number is shown as received and tagged with
    :data:`~models.UNKNOWN_UNIT`, quoted from ``models`` rather than retyped
    so it cannot drift from what ``stats``, ``export`` and the HTML report
    call the same thing. ``None`` is tagged too: "the server did not send
    this" deserves the same honesty as "the unit is unknown", and neither
    becomes a zero.
    """
    return f"{value} [{UNKNOWN_UNIT}]"


def _units_note() -> str:
    """What the ``[unconfirmed]`` tags on one line of output mean."""
    return (f"[{UNKNOWN_UNIT}] marks a value whose unit the server documents "
            "as a type but never as a unit, and which no live capture has "
            "pinned. It is the raw field as sent: compare this vehicle "
            "against itself over time, never against km, % or minutes.")


def _add_global_options(p: argparse.ArgumentParser,
                        suppress: bool = False) -> None:
    """Add the options that apply to every command.

    ``suppress=True`` is used for the per-subcommand copies: argparse's
    SUPPRESS default means an option the user did not type is not written into
    the namespace at all, so the top-level value survives. Without this,
    ``xpengmate report --db x.db`` — the invocation every user reaches for
    first — fails with "unrecognized arguments", while ``--db x.db report``
    works. Both spellings are accepted.
    """

    def default(value):
        return argparse.SUPPRESS if suppress else value

    p.add_argument("--credentials", "-c",
                   default=default(os.environ.get("XPENG_CREDENTIALS")),
                   help="JSON or App Group .plist credential file")
    p.add_argument("--db", default=default(os.environ.get("XPENG_DB",
                                                          DEFAULT_DB)),
                   help=f"SQLite path (default: {DEFAULT_DB})")
    p.add_argument("--base-url", default=default(E.PRODUCTION_BASE),
                   help="API base URL")
    p.add_argument("--widget-base-url",
                   default=default(os.environ.get(WIDGET_BASE_ENV)),
                   help="optional base URL for /biz/* widget endpoints "
                        "(e.g. https://apps.xiaopeng.com)")
    p.add_argument("--ca-bundle",
                   default=default(os.environ.get(CA_BUNDLE_ENV)),
                   help="optional PEM CA bundle path for private intermediate "
                        "CAs (TLS verification always stays enabled)")
    p.add_argument("--scheme", choices=("ios", "android"),
                   default=default("ios"),
                   help="signing scheme; affects the body-MD5 slot only")
    p.add_argument("--client-type", type=int, default=default(2),
                   help="XP-Client-Type: 2 for iOS identity, 1 for Android")
    p.add_argument("--app-id", default=default(None),
                   help="override XP-Appid from the credential file")
    p.add_argument("--app-secret", default=default(None),
                   help="override app_secret from the credential file")
    p.add_argument("--appgroup-key", default=default(os.environ.get("XPENG_APPGROUP_KEY")),
                   help="user-supplied iOS App Group plist AES key (or set XPENG_APPGROUP_KEY)")
    p.add_argument("--timeout", type=float, default=default(20.0))
    p.add_argument("--json", action="store_true",
                   default=default(False), help="machine-readable output")


def _iso_date(text: str) -> str:
    """Validate ``--end-date`` at the argument boundary.

    Parsed here, at the argument boundary, a typo — ``2026-02-30``, one
    character off — would otherwise surface deep inside the collector as a
    ``ValueError`` that nothing on the way out catches: ``main`` handles
    ``XPengMateError`` and Ctrl-C, so the user would get a traceback instead of
    a sentence about what they typed.
    argparse turns a ``TypeError`` or ``ValueError`` from a ``type=`` into
    ``error: argument --end-date: ...`` and exit 2, which is what a wrong
    argument is.
    """
    try:
        datetime.strptime(text.strip(), "%Y-%m-%d")
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError(
            "%r is not an ISO date; expected YYYY-MM-DD, e.g. 2026-02-28"
            % (text,))
    return text.strip()


class _DaemonParser(argparse.ArgumentParser):
    """Daemon parser that cross-validates its MQTT options after parsing.

    ``--mqtt-broker`` without ``--mqtt-alias`` is a usage error (exit 2 via
    :meth:`error`), enforced here so both ``main()`` and a bare
    ``build_parser().parse_args(...)`` see it.
    """

    def parse_known_args(
        self, args: Optional[Iterable[str]] = None,
        namespace: Optional[argparse.Namespace] = None,
    ) -> Tuple[argparse.Namespace, List[str]]:
        namespace, remaining = super().parse_known_args(args, namespace)
        assert namespace is not None  # argparse always builds one when None
        if (getattr(namespace, "mqtt_broker", None)
                and not getattr(namespace, "mqtt_alias", None)):
            self.error("--mqtt-alias is required when --mqtt-broker is set")
        port = getattr(namespace, "mqtt_port", None)
        if port is not None and not 1 <= port <= 65535:
            self.error("--mqtt-port must be between 1 and 65535")
        if (getattr(namespace, "mqtt_subscribe_topics", None)
                and not getattr(namespace, "mqtt_broker", None)):
            self.error("--mqtt-subscribe-topics requires --mqtt-broker")
        sampler_interval = getattr(namespace, "sampler_interval", None)
        if sampler_interval is not None and sampler_interval < 0:
            self.error("--sampler-interval must be >= 0 (0 disables "
                       "adaptive sampling)")
        if sampler_interval and not (
                MIN_INTERVAL_S <= sampler_interval <= MAX_INTERVAL_S):
            self.error("--sampler-interval must be 0 or between "
                       f"{MIN_INTERVAL_S:g} and {MAX_INTERVAL_S:g} s")
        min_interval = getattr(namespace, "mqtt_min_interval", None)
        if min_interval is not None and min_interval < 0:
            self.error("--mqtt-min-interval must be >= 0")
        return namespace, remaining


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="xpengmate",
        description="XPeng vehicle telemetry collector (Tesla-Mate equivalent)",
    )
    p.add_argument("--version", action="version", version=__version__)
    _add_global_options(p)

    # parser_class is an add_subparsers() option (add_parser rejects it). It
    # applies to every subparser, but _DaemonParser's checks only fire when
    # the mqtt_* attributes exist, which only the daemon subcommand defines.
    sub = p.add_subparsers(dest="command", required=True,
                           parser_class=_DaemonParser)
    created = []

    def add(name, help_text):
        parser = sub.add_parser(name, help=help_text)
        created.append(parser)
        return parser

    add("vehicles", "list vehicles")
    add("state", "one live snapshot per vehicle")
    add("charging", "latest charging record per vehicle")

    t = add("trips", "backfill trips")
    t.add_argument("--since", help="ISO date or epoch-ms lower bound")
    t.add_argument("--until", help="ISO date or epoch-ms upper bound")
    t.add_argument("--limit", type=int, default=200, help="fetchSize")
    t.add_argument("--details", type=int, default=50,
                   help="how many recent trips to enrich")

    e = add("energy", "per-day energy report")
    e.add_argument("--days", type=int, default=7)
    e.add_argument("--end-date", type=_iso_date, metavar="YYYY-MM-DD",
                   help="inclusive ISO date; a typo here is rejected before "
                        "any request is sent")

    c = add("collect", "one full pass")
    c.add_argument("--energy-days", type=int, default=0)
    c.add_argument("--no-state", action="store_true")
    c.add_argument("--no-charging", action="store_true")
    c.add_argument("--no-trips", action="store_true")

    d = add("daemon", "repeat collect on an interval")
    d.add_argument("--interval", type=float, default=900.0,
                   help="seconds between passes (default 15 min)")
    d.add_argument("--energy-days", type=int, default=0)
    d.add_argument("--iterations", type=int, default=0,
                   help="0 means run forever")
    d.add_argument("--prune-days", type=int, default=0,
                   help="also delete operational rows older than N days "
                        "after each pass; 0 disables (default)")
    d.add_argument("--sampler-interval", type=float, default=0.0,
                   help="adaptive sampling base interval in seconds "
                        "(0 disables, default); when > 0, "
                        "xpengmate.sampler.SamplingPolicy observes the "
                        "latest state after each pass (charging shortens "
                        "the interval, errors mark the mode) and its "
                        "next interval replaces --interval. No backoff "
                        "delay is fed to the policy, so the interval "
                        "never floors on transport backoff")
    d.add_argument("--geofence-file", default=None,
                   help="geofence JSON file in xpengmate.geofence format; "
                        "loaded at startup (an invalid file is fatal) and "
                        "evaluated after each pass when the newest state "
                        "carries a position")
    d.add_argument("--geofence-coord-system", choices=("wgs84", "gcj02"),
                   default="wgs84",
                   help="coordinate datum of incoming vehicle_states lat/lon "
                        "(default: wgs84; use gcj02 for mainland China API "
                        "coordinates so they convert to WGS84 before matching)")
    d.add_argument("--auto-refresh", action="store_true",
                   help="attempt TokenRefresher token rotation when a pass "
                        "reports an authentication/expiry error and a "
                        "refresh_token is available")
    d.add_argument("--max-consecutive-errors", type=int, default=3,
                   help="pause and exit with code 3 after an unrecovered auth "
                        "failure or N consecutive failing passes to avoid "
                        "risk-control loops (0 disables, default: 3)")
    d.add_argument("--mqtt-broker", default=None,
                   help="MQTT broker host; publish-only state/discovery "
                        "(requires the mqtt extra and --mqtt-alias)")
    d.add_argument("--mqtt-port", type=int, default=1883,
                   help="MQTT broker port (default 1883)")
    d.add_argument("--mqtt-alias", default=None,
                   help="vehicle alias slug for MQTT topics (required "
                        "with --mqtt-broker)")
    d.add_argument("--mqtt-username", default=None,
                   help="MQTT broker username (default: anonymous)")
    d.add_argument("--mqtt-password-env", default=None, metavar="VAR",
                   help="name of the environment variable holding the MQTT "
                        "password; the secret never goes on the command line")
    d.add_argument("--mqtt-min-interval", type=float, default=0.0,
                   help="minimum seconds between state publishes (default 0)")
    d.add_argument("--mqtt-subscribe-topics", default=None,
                   help="comma-separated MQTT topic patterns to subscribe "
                        "on your own broker (e.g. xpeng/+/telemetry); inbound "
                        "state is merged into the next publish and msg_id "
                        "receipts feed CarLink (requires --mqtt-broker)")

    h = add("html", "render a self-contained HTML report from the database")
    h.add_argument("--vin", default=None, help="one VIN (default: all)")
    h.add_argument("--out", default=DEFAULT_HTML,
                   help=f"output file (default: {DEFAULT_HTML})")
    h.add_argument("--days", type=int, default=30,
                   help="window in days, 0 for all history (default: 30)")

    sv = add("serve", "serve the read-only HTML dashboard and /api/status JSON")
    sv.add_argument("--host", default="127.0.0.1",
                    help="bind address (default: 127.0.0.1)")
    sv.add_argument("--port", type=int, default=8080,
                    help="listen port (default: 8080)")
    sv.add_argument("--days", type=int, default=30,
                    help="default report window in days, 0 for all history "
                         "(default: 30)")
    sv.add_argument("--redact", action="store_true", default=False,
                    help="redact VIN, plate number, and coordinates in "
                         "/api/status output")

    sp = add("sync-pg", "idempotently sync SQLite telemetry into PostgreSQL "
                        "for Grafana dashboards")
    sp.add_argument("--tables", default=None,
                    help="comma-separated table subset (default: all)")
    sp.add_argument("--batch-size", type=int, default=500,
                    help="rows per INSERT batch (default: 500)")
    sp.add_argument("--dry-run", action="store_true",
                    help="print per-table counts/time ranges only; needs no "
                         "XPENG_PG_DSN and no psycopg")
    sp.add_argument("--full", action="store_true", default=False,
                    help="force a full resync instead of incremental sync")

    gf = add("geofence", "manage local geofence JSON files (list / add / remove)")
    gf.add_argument("action", choices=("list", "add", "remove"),
                    help="geofence operation")
    gf.add_argument("--file", required=True,
                    help="geofence JSON file path (written with mode 0600)")
    gf.add_argument("--id", dest="fence_id", default=None,
                    help="fence identifier (required for add / remove)")
    gf.add_argument("--name", default=None,
                    help="human label for the fence (default: same as --id)")
    gf.add_argument("--lat", type=float, default=None,
                    help="fence center latitude (required for add)")
    gf.add_argument("--lon", type=float, default=None,
                    help="fence center longitude (required for add)")
    gf.add_argument("--radius-m", type=float, default=150.0,
                    help="fence radius in metres (default: 150)")
    gf.add_argument("--coord-system", choices=("wgs84", "gcj02"),
                    default="wgs84",
                    help="input coordinate datum for add (gcj02 converts to "
                         "WGS84 before saving; default: wgs84)")

    lg = add("login", "guided 3-step SMS + slider login overview & status")
    lg.add_argument("--mobile", default=None,
                    help="optional phone number (never logged)")

    lp = add("live-poll", "poll live vehicle status via ephemeral TEE key pool + MQTT st=19")
    lp.add_argument("--env-file", default=None,
                    help="path to 0600 .env file (tokens updated atomically on refresh)")
    lp.add_argument("--loop", action="store_true", default=False,
                    help="run continuously with adaptive or fixed interval")
    lp.add_argument("--interval", type=float, default=300.0,
                    help="fixed interval in seconds when --no-adaptive is set (default: 300)")
    lp.add_argument("--no-adaptive", action="store_true", default=False,
                    help="disable adaptive driving/charging/idle sampling intervals")
    lp.add_argument("--active-interval", type=float, default=60.0,
                    help="polling interval in seconds while driving or charging (default: 60)")
    lp.add_argument("--idle-interval", type=float, default=600.0,
                    help="base polling interval in seconds while parked/idle (default: 600)")
    lp.add_argument("--max-idle-interval", type=float, default=900.0,
                    help="maximum idle polling interval in seconds (default: 900)")
    lp.add_argument("--geofence-file", default=None,
                    help="optional 0600 geofence JSON file for drive start/end labels")
    lp.add_argument("--tariff-file", default=None,
                    help="optional 0600 charge tariff JSON file for per-kWh cost estimation")
    lp.add_argument("--redact", action="store_true", default=True,
                    help="redact VIN in stdout output (default: true)")

    an = add("analytics", "compute TeslaMate-style vampire drain, battery health, mileage & charge costs")
    an.add_argument("--vin", default=None, help="target VIN (default: all vehicles in DB)")
    an.add_argument("--rate", type=float, default=0.0,
                    help="fallback electricity rate per kWh when session has no tariff (default: 0.0)")

    hd = add("ha-dashboard", "generate Home Assistant Lovelace cockpit dashboard JSON")
    hd.add_argument("--title", default="小鹏汽车", help="dashboard title")
    hd.add_argument("--url-path", default="xpeng-mate", help="dashboard url_path (must include '-')")
    hd.add_argument("--entity-prefix", default="xpeng_vehicle", help="HA entity prefix")
    hd.add_argument("--style", choices=("teslamate", "eva"), default="teslamate",
                    help="visual preset: teslamate (default) or eva (NERV/MAGI CRT style)")
    hd.add_argument("--theme", default=None,
                    help="view theme override (default: xpeng-cockpit or xpeng-eva; pass '' to inherit global HA theme)")
    hd.add_argument("--with-eva-tab", action="store_true", default=False,
                    help="append an optional EVA / NERV CRT tab to the teslamate dashboard")
    hd.add_argument("--raw", action="store_true", default=False,
                    help="emit raw Lovelace config without .storage envelope")
    hd.add_argument("--out", default=None, help="write JSON to path instead of stdout")

    add("report", "summarise the local database")

    pr = add("prune", "delete operational rows older than N days "
                      "(trips are never touched)")
    pr.add_argument("--days", type=int, default=90,
                    help="retention window in days (default: 90)")
    pr.add_argument("--dry-run", action="store_true",
                    help="report what would be deleted without deleting")

    add("endpoints", "dump the endpoint registry")

    doc = add("doctor", "health check: python, crypto, credentials, database")
    doc.add_argument("--probe-network", action="store_true",
                     help="also send one real signed request (spends a little "
                          "of the owner's API quota)")
    doc.add_argument("--redact", action="store_true", default=False,
                     help="redact VINs in vehicle summaries and check details")
    doc.add_argument("--issue-report", action="store_true", default=False,
                     help="print a compact double-redacted Markdown snapshot "
                          "(<=4000 chars) safe to paste into a GitHub Issue")

    ex = add("export", "write trips / charging / summary to CSV or JSON")
    ex.add_argument("--dataset", choices=("trips", "charging", "summary"),
                    default="trips")
    ex.add_argument("--format", choices=("csv", "json"), default="csv")
    ex.add_argument("--out", default=None,
                    help="output path (default: <dataset>.<format> in cwd)")
    ex.add_argument("--vin", default=None, help="one VIN (default: all)")

    ck = add("check", "verify credentials and signing only")
    ck.add_argument("--redact", action="store_true", default=False,
                    help="redact uid, vin, device_id, XP-Uid, and XP-Client "
                         "device/location fields in output")
    dr = add("dry-run", "print a signed request without sending it")
    dr.add_argument("--redact", action="store_true", default=False,
                    help="redact XP-Uid and XP-Client device/location fields "
                         "in output")

    iv = add("import-vault", "seal a credentials file into a Vault profile")
    iv.add_argument("--profile", default=None,
                    help="Vault profile name (default: default)")
    iv.add_argument("--vault-dir", default=None,
                    help="Vault directory (default: $XPENG_VAULT_DIR)")
    vs = add("vault-status", "list Vault profiles and their state; prints "
                             "no credential values")
    vs.add_argument("--vault-dir", default=None,
                    help="Vault directory (default: $XPENG_VAULT_DIR)")

    ib = add("import-backup", "extract credentials from an unencrypted iOS "
                              "backup (offline; values are never printed)")
    ib.add_argument("backup", help="iTunes/Finder backup directory "
                                   "(the one containing Manifest.db)")
    ib.add_argument("--staging", default="xpengmate-extracted",
                    help="where extracted files are written (mode 0700/0600; "
                         "default: ./xpengmate-extracted)")

    for parser in created:
        _add_global_options(parser, suppress=True)

    return p


def _load(args) -> Credentials:
    # Validated on every path, including when no --credentials is given: an
    # unknown XPENG_AUTH or XPENG_PLATFORM must not be silently ignored.
    _, auth = select_choice()
    creds = load_credentials(
        args.credentials, appgroup_key=getattr(args, "appgroup_key", None)
    ) if args.credentials or auth in ("vault", "login") else Credentials()
    merge_env(creds)
    if args.app_id:
        creds.app_id = args.app_id
    if args.app_secret:
        creds.app_secret = args.app_secret
    return creds


def _load_extra_headers() -> Optional[Dict[str, str]]:
    raw = (os.environ.get(EXTRA_HEADERS_ENV) or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ConfigurationError(
            f"{EXTRA_HEADERS_ENV} is not valid JSON: {exc}"
        ) from None
    if not isinstance(parsed, dict):
        raise ConfigurationError(
            f"{EXTRA_HEADERS_ENV} must be a JSON object of header name/value pairs"
        )
    return {str(k): str(v) for k, v in parsed.items()}


def _client(args) -> ApiClient:
    creds = _load(args)
    profile = load_client_profile(
        device_id=creds.device_id,
        scheme=args.scheme,
    )
    return ApiClient(
        creds,
        device=profile,
        base_url=args.base_url,
        scheme=args.scheme,
        client_type=args.client_type,
        timeout=args.timeout,
        widget_base_url=getattr(args, "widget_base_url", None),
        ca_bundle=getattr(args, "ca_bundle", None),
        post_sign_headers=_load_extra_headers(),
    )


def _open_readonly(path) -> Tuple[Database, bool]:
    """Open the database for a command that only ever reads it.

    ``Database`` defaults to ``create=True``, which mkdirs the parent
    directory, switches the file to WAL, runs the whole schema script and
    stamps ``schema_version`` — 120 KB written by a command whose entire
    promise is that it writes nothing. ``report``, ``html`` and ``export``
    are documented as read-only, so they open with ``create=False``.

    When there is no file at all they report against an in-memory schema
    instead of conjuring one on disk: "nothing collected yet" is an answer
    these commands can give, and the empty schema produces it through the same
    code path as a real database rather than a hand-built empty payload that
    would drift from the real one field by field.

    The flag says which of the two happened. Without it a mistyped ``--db``
    prints exactly what a car that has never moved prints, which is the one
    answer a report must never give by accident.
    """
    try:
        return Database(path, create=False), True
    except FileNotFoundError:
        return Database(":memory:"), False


def _sample_request(endpoint, base_url: str) -> str:
    """The exact URL ``check`` signs and ``dry-run`` prints.

    Both commands exist to answer "would this request be well-formed", so they
    must describe the same request. Signing a hard-coded production URL while
    ``--base-url`` sends ``dry-run`` somewhere else would make ``check`` report
    on a request nobody ever makes.
    """
    query = {"vin": "VIN_PLACEHOLDER", "startTs": 0, "endTs": 0,
             "fetchSize": 200}
    query = {k: str(v) for k, v in query.items()}
    return f"{endpoint.url(base_url)}?{urllib.parse.urlencode(query)}"


def _parse_bound(text: Optional[str]) -> Optional[int]:
    """Accept an ISO date, an epoch-ms integer, or nothing."""
    if not text:
        return None
    text = text.strip()
    if text.isdigit():
        value = int(text)
        return value * 1000 if value < 100_000_000_000 else value
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    raise SystemExit(f"cannot parse date {text!r}; use YYYY-MM-DD or epoch ms")


# --- commands ---------------------------------------------------------------

def cmd_endpoints(args) -> int:
    if getattr(args, "json", False):
        _out([
            {
                "name": ep.name,
                "method": ep.method,
                "path": ep.path,
                "style": ep.style,
                "summary": ep.summary,
                "method_inferred": ep.method_inferred,
            }
            for ep in sorted(E.REGISTRY.values(), key=lambda e: e.path)
        ])
    else:
        print(E.describe())
    return 0


def cmd_vehicles(args) -> int:
    client = _client(args)
    data = client.request(E.VEHICLES, body={})
    vehicles = parse_vehicles(data)
    with Database(args.db) as db:
        for v in vehicles:
            db.upsert_vehicle(v)
    if args.json:
        _out([{"vin": v.vin, "type_code": v.vehicle_type_code,
               "type_name": v.vehicle_type_name, "plate": v.plate_no,
               "total_mileage": v.total_mileage,
               "total_mileage_unit": UNKNOWN_UNIT,
               "owner": v.is_owner}
              for v in vehicles])
    else:
        if vehicles:
            print(_units_note())
        for v in vehicles:
            print(f"{v.vin}  {v.vehicle_type_name or '?':<20} "
                  f"{v.plate_no or '-':<10} "
                  f"odo={_unconfirmed(v.total_mileage)} "
                  f"typeCode={v.vehicle_type_code} "
                  f"{'owner' if v.is_owner else 'shared'}")
        if not vehicles:
            print("no vehicles returned")
    return 0


def cmd_state(args) -> int:
    client = _client(args)
    with Database(args.db) as db:
        collector = Collector(client, db)
        vehicles = collector.vehicles.refresh()
        rows = []
        for v in vehicles:
            state = collector.states.poll(v)
            if state is None:
                continue
            rows.append({
                "vin": v.vin,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "total_mileage": state.total_mileage,
                "total_mileage_unit": UNKNOWN_UNIT,
                "available_distance": state.available_distance,
                "available_distance_unit": UNKNOWN_UNIT,
                "battery_soc": state.battery_soc,
                # Not just an unconfirmed unit: whether SoC arrives on a
                # 0–100 or a 0–1 scale is itself unconfirmed, which is why
                # `stats.ChargingSummary` names a `soc_scale` and why no
                # consumer may render this number as a percentage.
                "battery_soc_unit": UNKNOWN_UNIT,
                "charging": state.is_charging,
                "locked": state.is_locked,
            })
    if args.json:
        _out(rows)
    else:
        if rows:
            print(_units_note())
        for r in rows:
            print(f"{r['vin']}  "
                  f"odo={_unconfirmed(r['total_mileage'])}  "
                  f"soc={_unconfirmed(r['battery_soc'])}  "
                  f"range={_unconfirmed(r['available_distance'])}  "
                  f"charging={r['charging']}  locked={r['locked']}")
    return 0


def cmd_trips(args) -> int:
    client = _client(args)
    since = _parse_bound(args.since)
    until = _parse_bound(args.until)
    with Database(args.db) as db:
        collector = Collector(client, db)
        vehicles = collector.vehicles.refresh()
        for v in vehicles:
            collector.trips.backfill(v, since_ms=since, until_ms=until)
            count = db.trip_count(v.vin)
            collector.trips.fetch_details(v, limit=args.details)
            print(f"{v.vin}: {count} trips, "
                  f"{_unconfirmed(db.trip_distance_total(v.vin))} total "
                  f"distance")
        summary = {v.vin: db.stats(v.vin) for v in vehicles}
    if args.json:
        _out(summary)
    return 0


def cmd_charging(args) -> int:
    client = _client(args)
    with Database(args.db) as db:
        collector = Collector(client, db)
        vehicles = collector.vehicles.refresh()
        rows = []
        for v in vehicles:
            snap = collector.charging.poll(v)
            if snap:
                rows.append({"vin": v.vin, "is_charging": snap.is_charging,
                             "soc": snap.soc, "soc_unit": UNKNOWN_UNIT,
                             "power": snap.power,
                             "power_unit": UNKNOWN_UNIT,
                             "voltage": snap.voltage,
                             "voltage_unit": UNKNOWN_UNIT,
                             "curve_points": len(snap.soc_curve),
                             "minutes_to_complete":
                                 snap.time_to_complete_minutes,
                             # The field is *named* `timeToCompleteCharge`,
                             # which is not a unit statement: it does not say
                             # whether the count is minutes, seconds or
                             # seconds-of-wall-clock-with-rounding. The HTML
                             # report already calls it 服务端自报，单位未确认.
                             "minutes_to_complete_unit": UNKNOWN_UNIT})
    if args.json:
        _out(rows)
    else:
        if rows:
            print(_units_note())
        for r in rows:
            print(f"{r['vin']}  charging={r['is_charging']}  "
                  f"soc={_unconfirmed(r['soc'])}  "
                  f"power={_unconfirmed(r['power'])}  "
                  f"curve={r['curve_points']}pts  "
                  f"eta={_unconfirmed(r['minutes_to_complete'])}")
        if not rows:
            print("no charging data returned")
    return 0


def cmd_energy(args) -> int:
    client = _client(args)
    with Database(args.db) as db:
        collector = Collector(client, db)
        vehicles = collector.vehicles.refresh()
        summary = {}
        for v in vehicles:
            n = collector.energy.collect_days(v, days=args.days,
                                              end_date=args.end_date)
            summary[v.vin] = n
            print(f"{v.vin}: {n} day(s) collected")
    if args.json:
        _out(summary)
    return 0


def cmd_collect(args) -> int:
    client = _client(args)
    with Database(args.db) as db:
        report = Collector(client, db).run_once(
            poll_state=not args.no_state,
            poll_charging=not args.no_charging,
            backfill_trips=not args.no_trips,
            energy_days=args.energy_days,
        )
    if args.json:
        _out({"summary": report.summary(), "errors": report.errors})
    else:
        print(report.summary())
        for err in report.errors:
            print(f"  ! {err}", file=sys.stderr)
    return 0 if report.ok else 1


def _row_value(row, key):
    """``row[key]`` or ``None`` when the column is absent/NULL-shaped."""
    try:
        return row[key]
    except Exception:
        return None


def _latest_publish_state(db, vin: Optional[str] = None) -> Optional[Dict[str, object]]:
    """Latest ``vehicle_states`` row as a publishable state dict, or None.

    When ``vin`` is supplied, queries are scoped to that vehicle so multi-car
    accounts do not interleave snapshots across vehicles.

    Column mapping (verified against ``storage.SCHEMA``/``models``):
    ``soc`` <- ``battery_soc``, ``mileage`` <- ``total_mileage``,
    ``range_km`` <- ``available_distance``, ``charging`` <- ``charging``
    (int flag), ``locked`` <- ``driver_door_lock_st`` (int, truthy = locked,
    same semantics as ``VehicleState.is_locked``). ``None`` values are kept
    in the dict; the publisher filters them out.

    Tire pressures [unverified unit] come from the newest row that carries
    a reading (``tire_updated_at`` set), which may be older than the newest
    live row — a poll between tire readings must not blank them. Falling
    back to the base row's own ``tire_*`` covers rows written before
    ``tire_updated_at`` was stamped.
    """
    try:
        if vin:
            row = db.aggregate(
                "SELECT * FROM vehicle_states WHERE vin = ? "
                "ORDER BY observed_at DESC LIMIT 1",
                (vin,),
            ).fetchone()
        else:
            row = db.aggregate(
                "SELECT * FROM vehicle_states ORDER BY observed_at DESC LIMIT 1"
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    locked = _row_value(row, "driver_door_lock_st")
    charging = _row_value(row, "charging")
    state: Dict[str, object] = {
        "soc": _row_value(row, "battery_soc"),
        "mileage": _row_value(row, "total_mileage"),
        "range_km": _row_value(row, "available_distance"),
        "locked": None if locked is None else bool(locked),
        "charging": None if charging is None else bool(charging),
    }
    tire_row = row
    try:
        if vin:
            queried = db.aggregate(
                "SELECT tire_fl, tire_fr, tire_rl, tire_rr FROM vehicle_states "
                "WHERE vin = ? AND tire_updated_at IS NOT NULL "
                "ORDER BY tire_updated_at DESC, observed_at DESC LIMIT 1",
                (vin,),
            ).fetchone()
        else:
            queried = db.aggregate(
                "SELECT tire_fl, tire_fr, tire_rl, tire_rr FROM vehicle_states "
                "WHERE tire_updated_at IS NOT NULL "
                "ORDER BY tire_updated_at DESC, observed_at DESC LIMIT 1"
            ).fetchone()
        if queried is not None:
            tire_row = queried
    except Exception:
        pass
    for key in ("tire_fl", "tire_fr", "tire_rl", "tire_rr"):
        value = _row_value(tire_row, key)
        state[key] = value if value is not None else _row_value(row, key)
    return state


def _vehicle_display_name(db, alias: str, vin: Optional[str] = None) -> str:
    """Display name for HA discovery: a vehicles-row field, else ``alias``.

    The ``vehicles`` table has no ``name`` column; try ``name`` anyway (for
    forward compatibility), then ``plate_no`` / ``vehicle_type_name``.
    """
    try:
        target_vin = vin
        if not target_vin:
            row = db.aggregate(
                "SELECT vin FROM vehicle_states ORDER BY observed_at DESC LIMIT 1"
            ).fetchone()
            target_vin = _row_value(row, "vin") if row is not None else None
        vrow = db.vin(target_vin) if target_vin else None
        if vrow is not None:
            for key in ("name", "plate_no", "vehicle_type_name"):
                value = _row_value(vrow, key)
                if isinstance(value, str) and value.strip():
                    return value
    except Exception:
        pass
    return alias


def _latest_vin_charging(db) -> Tuple[Optional[object], Optional[object]]:
    """``(vin, charging)`` of the newest ``vehicle_states`` row, else Nones."""
    try:
        row = db.aggregate(
            "SELECT vin, charging FROM vehicle_states "
            "ORDER BY observed_at DESC LIMIT 1"
        ).fetchone()
    except Exception:
        return None, None
    if row is None:
        return None, None
    return _row_value(row, "vin"), _row_value(row, "charging")


def _daemon_vins(db) -> List[str]:
    """Sorted list of known VINs, falling back to ``vehicle_states``."""
    vins: List[str] = []
    try:
        vins = sorted({str(r["vin"]) for r in db.vehicles() if _row_value(r, "vin")})
    except Exception:
        vins = []
    if vins:
        return vins
    try:
        rows = db.aggregate(
            "SELECT DISTINCT vin FROM vehicle_states WHERE vin IS NOT NULL ORDER BY vin"
        ).fetchall()
        return sorted({str(_row_value(r, "vin")) for r in rows if _row_value(r, "vin")})
    except Exception:
        return []


def _daemon_sampling_target(db) -> Tuple[Optional[object], bool]:
    """Pick the sampling target across all vehicles.

    If any vehicle's newest state is charging, enter charging mode for the
    fastest cadence; otherwise pick the first vehicle deterministically.
    """
    vins = _daemon_vins(db)
    if not vins:
        return _latest_vin_charging(db)[0], False
    first_with_state: Optional[str] = None
    for vin in vins:
        try:
            row = db.aggregate(
                "SELECT charging FROM vehicle_states WHERE vin = ? "
                "ORDER BY observed_at DESC LIMIT 1",
                (vin,),
            ).fetchone()
        except Exception:
            continue
        if row is None:
            continue
        if first_with_state is None:
            first_with_state = vin
        if bool(_row_value(row, "charging")):
            return vin, True
    if first_with_state is not None:
        return first_with_state, False
    vin_now, charging_now = _latest_vin_charging(db)
    return vin_now, bool(charging_now)


def _sampler_sleep(policy, vin, charging, failed) -> float:
    """One cli-side tick of :class:`SamplingPolicy` after a collect pass.

    ``sampler`` is a pure decision object (no loop, no clock), so the
    daemon owns the sleep and this wrapper only feeds it the observed
    mode: error when the pass reported errors, charging when the newest
    stored state says so, idle otherwise. A clean pass also clears the
    backoff floor; no external backoff delay is fed in, because the
    collector's internal retries are not visible here.
    """
    policy.observe(MODE_ERROR if failed else
                   MODE_CHARGING if charging else MODE_IDLE)
    if not failed:
        policy.reset_backoff()
    return policy.next_interval(vin)


def _geofence_events(fence_set, row, *, coord_system: str = "wgs84") -> Tuple:
    """Evaluate the newest state row against ``fence_set``; ``()`` if inert.

    A row with no numeric lat/lon (``lat``/``lon``, falling back to
    ``latitude``/``longitude``) yields no events. Invalid coordinates are
    skipped, not fatal. ``coord_system`` may be ``"wgs84"`` or ``"gcj02"``.
    """
    if fence_set is None or row is None:
        return ()
    lat = _row_value(row, "lat")
    lon = _row_value(row, "lon")
    if lat is None:
        lat = _row_value(row, "latitude")
    if lon is None:
        lon = _row_value(row, "longitude")
    if lat is None or lon is None:
        return ()
    ts = _row_value(row, "observed_at")
    try:
        point = Point(lat=float(lat), lon=float(lon),
                      ts=float(ts) if ts is not None else time.time())
    except (TypeError, ValueError):
        return ()
    return fence_set.evaluate(point, coord_system=coord_system)


def _has_auth_error(report) -> bool:
    """True when a collect report recorded an auth/token-expiry error.

    Follows :func:`xpengmate.http.rejection_for`: bare ``12001101`` is
    ambiguous (it also reports header-phase refusals such as ``lack header``
    and ``invalid XP-Client``) and only counts when paired with both
    ``"token"`` and ``"expired"``.
    """
    for err in getattr(report, "errors", ()) or ():
        low = str(err).lower()
        if any(marker in low for marker in (
                "12010101", "notauthenticated", "unauthorized", "http 401")):
            return True
        if "token" in low and "expired" in low:
            return True
    return False


def _persist_refreshed_credentials(args, creds: Credentials) -> Optional[str]:
    """Persist rotated credentials back to JSON (0600) or Vault when possible."""
    from .credentials import write_credentials_file

    cred_path = getattr(args, "credentials", None)
    if cred_path and str(cred_path).lower().endswith(".json"):
        write_credentials_file(cred_path, creds)
        return f"json:{cred_path}"
    vault_dir = os.environ.get("XPENG_VAULT_DIR")
    if vault_dir:
        from .vault import DEFAULT_PROFILE, STATUS_OK, Vault
        vault = Vault.from_environ(vault_dir)
        profile = os.environ.get("XPENG_VAULT_PROFILE") or DEFAULT_PROFILE
        vault.save(profile, creds, STATUS_OK)
        return f"vault:{profile}"
    return None


def _attempt_auto_refresh(
    args,
    client,
    report,
    *,
    refresher=None,
) -> str:
    """Attempt ``TokenRefresher`` rotation after an auth failure.

    Returns ``"skipped"``, ``"refreshed"``, ``"relogin"``, or ``"keep-active"``.
    Never raises into the daemon loop.
    """
    from .auth.refresh import TokenRefresher, decide_refresh_failure

    if not getattr(args, "auto_refresh", False) or not _has_auth_error(report):
        return "skipped"
    creds = getattr(client, "credentials", None)
    if creds is None or not getattr(creds, "refresh_token", ""):
        return "skipped"
    active_refresher = refresher or TokenRefresher()
    try:
        updated = active_refresher.refresh(creds)
    except NotImplementedError as exc:
        print(f"  ! auto-refresh unavailable: {exc}",
              file=sys.stderr, flush=True)
        return "keep-active"
    except Exception as exc:
        decision = decide_refresh_failure(exc)
        print(f"  ! auto-refresh failed ({decision}): {exc}",
              file=sys.stderr, flush=True)
        return decision

    client.credentials = updated
    try:
        saved = _persist_refreshed_credentials(args, updated)
        suffix = f" (persisted to {saved})" if saved else ""
    except Exception as exc:
        suffix = f" (persist warning: {exc})"
    print(f"  auth: refreshed access/refresh token pair{suffix}", flush=True)
    return "refreshed"


def cmd_daemon(args) -> int:
    client = _client(args)
    db = Database(args.db)
    collector = Collector(client, db)
    iteration = 0
    adapter = None
    publisher = None
    subscriber = None
    inbound = None
    car_link = None
    tire_stored: Optional[Dict[str, object]] = None
    sampler_policy = None
    fence_set = None
    fence_sets_by_vin: Dict[str, FenceSet] = {}
    mqtt_vin: Optional[str] = None
    try:
        # Adaptive sampling and geofences are opt-in (defaults off). A
        # hand-built namespace may predate these options, hence getattr.
        # An invalid geofence file is fatal BEFORE the loop: silently
        # running without fences the user asked for would be worse.
        if getattr(args, "auto_refresh", False):
            print(
                "  note: --auto-refresh is enabled, but TokenRefresher has no "
                "default live transport; automatic rotation runs only when a "
                "custom refresher transport is injected (otherwise it fails "
                "closed and logs a notice).",
                file=sys.stderr,
                flush=True,
            )
        if getattr(args, "sampler_interval", 0):
            try:
                sampler_policy = SamplingPolicy(args.sampler_interval)
            except ValueError as exc:
                print(f"  ! sampler policy failed: {exc}",
                      file=sys.stderr, flush=True)
                return 2
        if getattr(args, "geofence_file", None):
            try:
                fence_set = FenceSet.load(args.geofence_file)
            except (OSError, GeofenceFileError, ValueError) as exc:
                print(f"  ! geofence file failed to load: {exc}",
                      file=sys.stderr, flush=True)
                return 2
        if getattr(args, "mqtt_broker", None):
            password = (os.environ.get(args.mqtt_password_env)
                             if args.mqtt_password_env else None)
            adapter = PahoMqttClientAdapter(
                args.mqtt_broker, args.mqtt_port, alias=args.mqtt_alias,
                username=args.mqtt_username, password=password)
            try:
                adapter.connect()
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"  ! mqtt connect failed: {exc}",
                      file=sys.stderr, flush=True)
            subscribe_topics = parse_topics(
                getattr(args, "mqtt_subscribe_topics", None))
            if subscribe_topics:
                inbound = TelemetryAccumulator()
                car_link = CarLink()

                def _on_inbound(topic, payload, parsed):
                    inbound.apply(parsed)
                    msg_id = parsed.get("msg_id")
                    if msg_id:
                        outcome = car_link.on_receipt(
                            msg_id, inbound.receipt_fields(parsed))
                        if outcome is not None:
                            print(f"  mqtt-sub: receipt {msg_id} -> "
                                  f"{outcome.result}", flush=True)

                subscriber = PahoMqttSubscriber(
                    args.mqtt_broker, args.mqtt_port, subscribe_topics,
                    _on_inbound, username=args.mqtt_username,
                    password=password)
                try:
                    subscriber.connect()
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"  ! mqtt subscribe failed: {exc}",
                          file=sys.stderr, flush=True)
                    subscriber.close()
                    subscriber = None
        max_err = max(0, int(getattr(args, "max_consecutive_errors", 3)))
        consecutive_errors = 0
        while args.iterations == 0 or iteration < args.iterations:
            iteration += 1
            report = collector.run_once(energy_days=args.energy_days)
            print(f"[{datetime.now(timezone.utc).isoformat()}] "
                  f"pass {iteration}: {report.summary()}", flush=True)
            for err in report.errors:
                print(f"  ! {err}", file=sys.stderr, flush=True)
            auth_failed = _has_auth_error(report)
            refresh_status = "skipped"
            if getattr(args, "auto_refresh", False) and auth_failed:
                refresh_status = _attempt_auto_refresh(args, client, report)
            if report.ok:
                consecutive_errors = 0
            else:
                consecutive_errors += 1
                if max_err > 0 and auth_failed and refresh_status != "refreshed":
                    print(
                        "  ! daemon paused: authentication failure was not "
                        "recovered; stopping immediately to avoid account "
                        "risk-control loops (re-import credentials or pass "
                        "--max-consecutive-errors 0 to override)",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 3
                if max_err > 0 and consecutive_errors >= max_err:
                    print(
                        f"  ! daemon paused: {consecutive_errors} consecutive "
                        f"failing passes reached --max-consecutive-errors="
                        f"{max_err}; stopping to avoid blind retries",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 3
            # Retention runs on the same schedule as collection. Default 0
            # keeps it off: a daemon that silently deleted rows nobody asked it
            # to delete would be worse than one that grows.
            if args.prune_days:
                removed = db.prune(args.prune_days)
                total = sum(removed.values())
                if total:
                    print(f"  pruned {total} operational row(s) older than "
                          f"{args.prune_days}d: {removed}", flush=True)
            # Geofence transitions are tracked independently per VIN so a
            # multi-vehicle account never ping-pongs fence state between cars.
            # Trouble here must never kill the collector loop.
            if fence_set is not None:
                try:
                    coord_system = getattr(args, "geofence_coord_system",
                                           "wgs84")
                    for vin in _daemon_vins(db):
                        vin_fences = fence_sets_by_vin.get(vin)
                        if vin_fences is None:
                            vin_fences = FenceSet(fence_set.fences)
                            fence_sets_by_vin[vin] = vin_fences
                        grow = db.aggregate(
                            "SELECT * FROM vehicle_states WHERE vin = ? "
                            "ORDER BY observed_at DESC LIMIT 1",
                            (vin,),
                        ).fetchone()
                        for event in _geofence_events(
                                vin_fences, grow, coord_system=coord_system):
                            print(f"  geofence: {event.kind} {event.fence_id} "
                                  f"(vin={vin})", flush=True)
                except Exception as exc:  # never kill the loop
                    print(f"  ! geofence failed: {exc}",
                          file=sys.stderr, flush=True)
            # Publish-only MQTT side channel: lock onto the first sorted VIN
            # when vehicles are known so multi-vehicle accounts do not
            # overwrite a single --mqtt-alias topic with alternating cars.
            if adapter is not None:
                try:
                    if not adapter.connected:
                        adapter.connect()
                    if mqtt_vin is None:
                        known_vins = _daemon_vins(db)
                        if known_vins:
                            mqtt_vin = known_vins[0]
                    # Backfill inbound tire readings [unverified unit]
                    # into vehicle_states.tire_* on this (main) thread —
                    # the subscriber callback runs on paho's thread, and
                    # Database is single-threaded. Only a changed reading
                    # is written, so tire_updated_at is receipt-ish, not
                    # refreshed on every publish.
                    if (inbound is not None and inbound.tire
                            and inbound.tire != tire_stored):
                        try:
                            if db.add_tire_reading(mqtt_vin, inbound.tire):
                                tire_stored = dict(inbound.tire)
                        except Exception as exc:  # never kill the loop
                            print(f"  ! mqtt tire store failed: {exc}",
                                  file=sys.stderr, flush=True)
                    state = _latest_publish_state(db, vin=mqtt_vin)
                    # Inbound (subscribe-side) state overlays the stored
                    # snapshot for the next publish, tire included.
                    if inbound is not None:
                        state = inbound.merged_state(state)
                    if state:
                        if publisher is None:
                            publisher = StatePublisher(
                                adapter, args.mqtt_alias,
                                _vehicle_display_name(
                                    db, args.mqtt_alias, vin=mqtt_vin),
                                min_interval=args.mqtt_min_interval)
                        sent = publisher.sync(state)
                        print(f"  mqtt: published {sent} message(s)",
                              flush=True)
                        if subscriber is not None:
                            print(f"  mqtt-sub: received={subscriber.received} "
                                  f"parsed={subscriber.parsed_ok} "
                                  f"errors={subscriber.errors} "
                                  f"tire={'set' if inbound is not None and inbound.tire else 'unset'}",
                                  flush=True)
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"  ! mqtt publish failed: {exc}",
                          file=sys.stderr, flush=True)
            if args.iterations and iteration >= args.iterations:
                break
            sleep_s = args.interval
            if sampler_policy is not None:
                try:
                    vin_now, charging_now = _daemon_sampling_target(db)
                    if vin_now:
                        sleep_s = _sampler_sleep(
                            sampler_policy, vin_now, bool(charging_now),
                            bool(report.errors))
                        print(f"  sampler: mode={sampler_policy.mode} "
                              f"next pass in {sleep_s:.1f}s", flush=True)
                except Exception as exc:  # never kill the loop
                    print(f"  ! sampler failed: {exc}",
                          file=sys.stderr, flush=True)
                    sleep_s = args.interval
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
    finally:
        if publisher is not None:
            try:
                publisher.close()
            except Exception as exc:
                print(f"  ! mqtt close failed: {exc}",
                      file=sys.stderr, flush=True)
        if subscriber is not None:
            try:
                subscriber.close()
            except Exception as exc:
                print(f"  ! mqtt subscribe close failed: {exc}",
                      file=sys.stderr, flush=True)
        if adapter is not None:
            try:
                adapter.close()
            except Exception:
                pass
        db.close()
    return 0


def cmd_report(args) -> int:
    """Read-only summary. Needs no credentials."""
    db, db_exists = _open_readonly(args.db)
    try:
        payload = {
            # Read straight from the filesystem, not from "did I end up with
            # rows": a mistyped --db and a car that has never moved otherwise
            # produce byte-identical output.
            "database": {"path": str(args.db), "exists": db_exists},
            "vehicles": [dict(r) for r in db.vehicles()],
            "stats": {r["vin"]: db.stats(r["vin"]) for r in db.vehicles()},
        }
        per_vehicle = {}
        for row in db.vehicles():
            vin = row["vin"]
            latest = db.latest_state(vin)
            per_vehicle[vin] = {
                "trips": db.trip_count(vin),
                "trip_distance_total": db.trip_distance_total(vin),
                "charging_sessions": len(db.charging_sessions(vin, limit=10000)),
                "open_session": (dict(db.open_session(vin))
                                 if db.open_session(vin) else None),
                "latest_state": dict(latest) if latest else None,
            }
        payload["per_vehicle"] = per_vehicle
        payload["recent_polls"] = [dict(r) for r in db.recent_polls(10)]
        _out(payload)
    finally:
        db.close()
    return 0


def cmd_prune(args) -> int:
    """Apply a retention window to the operational tables. Local only.

    Trips, charging sessions and energy reports are deliberately untouched:
    they are the dataset this package exists to collect, and a retention policy
    that quietly deleted them would be worse than no policy at all.
    """
    db = Database(args.db)
    try:
        removed = db.prune(args.days, dry_run=args.dry_run)
    finally:
        db.close()
    _out({"window_days": args.days,
          "dry_run": bool(args.dry_run),
          "rows": removed,
          "preserved": ["trips", "charging_sessions", "energy_reports",
                        "drive_sections", "vehicles", "cursors"]})
    return 0


def cmd_html(args) -> int:
    """Render the offline HTML report. Read-only; needs no credentials."""
    db, db_exists = _open_readonly(args.db)
    try:
        document = render_html(db, args.vin, days=args.days)
        out = Path(args.out)
        if str(out.parent) not in ("", "."):
            out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(document, encoding="utf-8")
    finally:
        db.close()
    print(f"wrote {out} ({len(document):,} bytes)")
    if not db_exists:
        print(f"note: no database at {args.db} — nothing has been collected "
              f"yet, so this is an empty report. Run 'collect' to create one.",
              file=sys.stderr)
    return 0


def cmd_doctor(args) -> int:
    """Holistic health check. Offline unless --probe-network is given."""
    from .doctor import format_issue_report, run_doctor
    issue_report = bool(getattr(args, "issue_report", False))
    report = run_doctor(args.db, credentials_path=args.credentials,
                        environ=dict(os.environ),
                        probe_network=args.probe_network,
                        overrides={"app_id": args.app_id,
                                   "app_secret": args.app_secret},
                        redact=bool(getattr(args, "redact", False)) or issue_report)
    if issue_report:
        print(format_issue_report(report))
    elif args.json:
        _out(report)
    else:
        for check in report["checks"]:
            print(f"[{check['status']:<5}] {check['name']}: {check['detail']}")
        summary = report["summary"]
        print(f"\n{summary['ok']} ok / {summary['warn']} warn / "
              f"{summary['fail']} fail / {summary['skip']} skip")
    return 0 if report["healthy"] else 1


def cmd_export(args) -> int:
    """Export trips, charging sessions or a summary as CSV or JSON."""
    from .export import (
        export_charging_sessions,
        export_trips,
        export_vehicle_summary,
        write_csv,
        write_json,
    )
    db, db_exists = _open_readonly(args.db)
    with db:
        # export_* take a single vin; --vin defaults to every vehicle, which is
        # the fleet case this command exists for.
        targets = ([args.vin] if args.vin
                   else [row["vin"] for row in db.vehicles()])
        rows = []
        for vin in targets:
            if args.dataset == "summary":
                rows.append(export_vehicle_summary(db, vin))
            elif args.dataset == "charging":
                rows.extend(export_charging_sessions(db, vin))
            else:
                rows.extend(export_trips(db, vin))

    if not rows:
        print(f"nothing to export for dataset={args.dataset!r}"
              + ("" if db_exists else f" (no database at {args.db} — nothing "
                                       f"has been collected yet)"),
              file=sys.stderr)
        return 1

    columns = list(rows[0])
    out = Path(args.out or f"{args.dataset}.{args.format}")
    if str(out.parent) not in ("", "."):
        out.parent.mkdir(parents=True, exist_ok=True)
    if args.format == "json":
        write_json(rows, out)
    else:
        write_csv(rows, columns, out)
    print(f"wrote {out} ({len(rows)} row(s))")
    return 0


def _redact_identifier(value: Optional[str]) -> Dict[str, object]:
    text = value or ""
    return {"present": bool(text), "len": len(text)}


def _redact_headers_for_cli(headers: Dict[str, str], *, redact: bool) -> Dict[str, object]:
    shown = redact_headers(headers)
    if not redact:
        return shown
    out: Dict[str, object] = {}
    for k, v in shown.items():
        low = k.lower()
        if low == "xp-uid" and isinstance(v, str):
            out[k] = _redact_identifier(v)
        elif low == "xp-client" and isinstance(v, str):
            out[k] = redact_client_info(v)
        else:
            out[k] = v
    return out


def cmd_check(args) -> int:
    """Verify everything except the network."""
    from .doctor import credentials_source, placeholder_fields

    redact = bool(getattr(args, "redact", False))
    creds = _load(args)
    problems = []
    for name in request_missing_fields(creds):
        problems.append(f"missing {name}")
    # A placeholder is present, non-empty and signs cleanly, so the loop above
    # passes it: `cp .env.example .env` produces a set of strings that are then
    # signed and sent as `Bearer <access_token>`. Same verdict as doctor, same
    # predicate — see doctor.placeholder_fields.
    placeholders = placeholder_fields(creds)
    problems += [
        f"{name} holds the placeholder {getattr(creds, name)!r}, not a real "
        f"credential — replace it with the owner's own value"
        for name in placeholders]
    pool = creds._tee_pool
    checks = {
        "credentials_present": not problems,
        "problems": problems,
        # Where these came from, in doctor's wording: two health tools that
        # describe the same credential differently send the operator to the
        # wrong file.
        "source": credentials_source(creds, args.credentials),
        "uid": _redact_identifier(creds.uid) if redact else creds.uid,
        "vin": _redact_identifier(creds.vin) if redact else creds.vin,
        "device_id": _redact_identifier(creds.device_id) if redact else creds.device_id,
        "app_id": creds.app_id,
        "tee_pool_size": len(pool) if pool else 0,
        "authorization_available": pool is not None,
    }
    if redact:
        checks["redacted"] = True
    if not problems:
        client = _client(args)
        endpoint = E.TRIPS_LIST
        headers = client.build_headers(
            endpoint.method,
            _sample_request(endpoint, client.base_url),
            None,
        )
        shown = _redact_headers_for_cli(headers, redact=redact)
        checks["sample_headers"] = {
            k: (v if isinstance(v, dict)
                else v[:40] + "..." if len(v) > 40 else v)
            for k, v in shown.items()}
        checks["signature_present"] = bool(headers.get("XP-Signature"))
    if placeholders:
        print(
            "error: these credential fields still hold the angle-bracketed "
            "templates from .env.example:\n  "
            + "\n  ".join(f"{name} = {getattr(creds, name)!r}"
                          for name in placeholders)
            + "\nReplace each with the owner's own token / app_id / app_secret /"
              " device_id, in the credentials file or the matching XPENG_*"
              " environment variable. Left as they are they sign cleanly and"
              " are sent to the server as literal text.",
            file=sys.stderr)
    _out(checks)
    return 0 if not problems else 1


def cmd_dry_run(args) -> int:
    """Build a signed request and print it; sends nothing."""
    redact = bool(getattr(args, "redact", False))
    client = _client(args)
    endpoint = E.TRIPS_LIST
    full = _sample_request(endpoint, client.base_url)
    headers = client.build_headers(endpoint.method, full, None)
    payload = {
        "method": endpoint.method,
        "url": full,
        "headers": _redact_headers_for_cli(headers, redact=redact),
        "note": "Nothing was sent. XP-Signature covers the XP-* headers and "
                "the query parameters shown above.",
    }
    if redact:
        payload["redacted"] = True
    _out(payload)
    return 0


def cmd_import_vault(args) -> int:
    """Seal a credentials file into a Vault profile; the source file is kept."""
    from .vault import DEFAULT_PROFILE, STATUS_OK, Vault
    creds = load_credentials(
        args.credentials, appgroup_key=getattr(args, "appgroup_key", None)
    )
    vault = Vault.from_environ(args.vault_dir)
    profile = args.profile or DEFAULT_PROFILE
    vault.save(profile, creds, STATUS_OK)
    _out({"profile": profile, "status": STATUS_OK,
          "vault": str(vault.directory), "key_source": vault.key_source})
    return 0


def cmd_vault_status(args) -> int:
    """List Vault profiles and their stored state; prints no credential values."""
    from .vault import Vault
    vault = Vault.from_environ(args.vault_dir)
    profiles = [{"profile": name, "status": vault.read(name).status}
                for name in vault.list_profiles()]
    _out({"vault": str(vault.directory), "key_source": vault.key_source,
          "profiles": profiles})
    return 0


def cmd_import_backup(args) -> int:
    """Extract an unencrypted iOS backup and report recovered field names.

    Prints presence booleans only — never a credential value.  The staging
    plist path is returned so the caller can seal it into a Vault
    (``import-vault --credentials <staging>/group.xiaopeng.cookie.plist``)
    and then remove the staging copy.
    """
    from .auth.backup import load_backup_credentials

    creds, result = load_backup_credentials(
        args.backup,
        args.staging,
        appgroup_key=getattr(args, "appgroup_key", None),
    )
    fields = {name: bool(getattr(creds, name, None))
              for name in ("access_token", "refresh_token", "uid", "vin",
                           "device_id", "app_id")}
    _out({
        "app_group_plist": str(result.app_group_plist),
        "tee_store_files": len(result.tee_store_files),
        "staging": str(result.staging_dir),
        "bytes_copied": result.bytes_copied,
        "fields_present": fields,
        "next": "xpengmate import-vault --credentials "
                + str(result.app_group_plist),
    })
    return 0


def cmd_serve(args) -> int:
    """Start the built-in read-only lightweight Web Dashboard server."""
    from .server import serve_forever

    if not 1 <= int(args.port) <= 65535:
        print("error: --port must be between 1 and 65535", file=sys.stderr)
        return 2
    print(
        f"XPengMate Web Dashboard listening on http://{args.host}:{args.port}/ "
        f"(db={args.db}, default_days={args.days})",
        flush=True,
    )
    serve_forever(
        Path(args.db),
        host=args.host,
        port=int(args.port),
        default_days=int(args.days),
        redact=bool(getattr(args, "redact", False)),
    )
    return 0


def cmd_sync_pg(args) -> int:
    """Sync SQLite telemetry tables into PostgreSQL for Grafana dashboards."""
    from . import pg_sync

    argv: List[str] = ["--db", str(args.db), "--batch-size", str(args.batch_size)]
    if args.tables:
        argv.extend(["--tables", args.tables])
    if args.dry_run:
        argv.append("--dry-run")
    if getattr(args, "full", False):
        argv.append("--full")
    return pg_sync.main(argv)


def _save_geofence_file(path: Path, fences: List[Fence]) -> None:
    payload = {
        "version": FILE_FORMAT_VERSION,
        "fences": [
            {
                "id": f.id,
                "name": f.name,
                "lat": round(f.lat, 7),
                "lon": round(f.lon, 7),
                "radius_m": f.radius_m,
            }
            for f in fences
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    finally:
        if fd != -1:
            os.close(fd)


def cmd_geofence(args) -> int:
    """List, add, or remove entries in a local geofence JSON file (mode 0600)."""
    target = Path(args.file)
    if args.action == "list":
        if not target.exists():
            if args.json:
                _out({"file": str(target), "fences": []})
            else:
                print(f"{target}: (file does not exist; 0 fences)")
            return 0
        fset = FenceSet.load(target)
        rows = [
            {"id": f.id, "name": f.name, "lat": f.lat, "lon": f.lon,
             "radius_m": f.radius_m}
            for f in fset.fences
        ]
        if args.json:
            _out({"file": str(target), "fences": rows})
        else:
            for r in rows:
                print(f"{r['id']}\t{r['name']}\t({r['lat']:.6f}, {r['lon']:.6f})\tr={r['radius_m']}m")
        return 0

    if not args.fence_id:
        print("error: --id is required for geofence add/remove", file=sys.stderr)
        return 2

    existing: List[Fence] = list(FenceSet.load(target).fences) if target.exists() else []
    if args.action == "remove":
        kept = [f for f in existing if f.id != args.fence_id]
        if len(kept) == len(existing):
            print(f"error: fence {args.fence_id!r} not found in {target}", file=sys.stderr)
            return 1
        _save_geofence_file(target, kept)
        if args.json:
            _out({"action": "remove", "id": args.fence_id, "remaining": len(kept)})
        else:
            print(f"removed {args.fence_id} ({len(kept)} remaining)")
        return 0

    # action == "add"
    if args.lat is None or args.lon is None:
        print("error: --lat and --lon are required for geofence add", file=sys.stderr)
        return 2
    lat, lon = float(args.lat), float(args.lon)
    if args.coord_system == "gcj02":
        lat, lon = gcj02_to_wgs84(lat, lon)
    try:
        new_fence = Fence(
            id=args.fence_id,
            name=args.name or args.fence_id,
            lat=lat,
            lon=lon,
            radius_m=float(args.radius_m),
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    updated = [f for f in existing if f.id != new_fence.id] + [new_fence]
    _save_geofence_file(target, updated)
    if args.json:
        _out({
            "action": "add",
            "id": new_fence.id,
            "name": new_fence.name,
            "lat": round(new_fence.lat, 7),
            "lon": round(new_fence.lon, 7),
            "radius_m": new_fence.radius_m,
            "converted_from": args.coord_system,
            "total": len(updated),
        })
    else:
        print(
            f"saved {new_fence.id} ({new_fence.name}) at "
            f"({new_fence.lat:.6f}, {new_fence.lon:.6f}) r={new_fence.radius_m}m "
            f"-> {target}"
        )
    return 0


def cmd_login(args) -> int:
    """Display the 3-step SMS + slider login protocol guide & alternatives."""
    from .auth.login import (
        PATH_DRAG_VALIDATE,
        PATH_SMS_CODE,
        PATH_SMS_LOGIN_V5,
        PATH_SMS_VALIDATE,
    )

    guide = {
        "status": "interactive_slider_required",
        "steps": [
            f"1. Probe {PATH_SMS_CODE} to capture XP-Xid cookie, verify SMS slider on {PATH_DRAG_VALIDATE}, dispatch SMS",
            f"2. Submit 4-digit SMS code to {PATH_SMS_VALIDATE}",
            f"3. Exchange login slider + session on {PATH_SMS_LOGIN_V5} via xpengmate.auth.login.LoginFlow",
        ],
        "recommended_offline_paths": [
            "xpengmate import-backup <ios-backup-dir>  # zero jailbreak",
            "xpengmate import-vault --credentials <plist-or-json>",
        ],
        "note": (
            "CLI cannot solve interactive visual sliders automatically. "
            "Use LoginFlow(transport) in Python with your own slider UI, or "
            "import your existing device backup/credentials."
        ),
    }
    if args.json:
        _out(guide)
    else:
        print("XPengMate Login Flow (3-step SMS + Slider):")
        for step in guide["steps"]:
            print(" ", step)
        print("\nRecommended zero-CAPTCHA credential import:")
        for cmd in guide["recommended_offline_paths"]:
            print("  $", cmd)
        print("\nNote:", guide["note"])
    return 0


def cmd_live_poll(args) -> int:
    """Poll real-time vehicle state via ephemeral key pool + MQTT st=19."""
    from .cloud_live import poll_once_to_db, run_live_loop

    db_path = Path(args.db)
    env_path = Path(args.env_file) if args.env_file else None
    geofence_file = Path(args.geofence_file) if args.geofence_file else None
    tariff_file = Path(args.tariff_file) if args.tariff_file else None
    if args.loop:
        return run_live_loop(
            db_path,
            env_path=env_path,
            interval=args.interval,
            timeout=args.timeout,
            redact=True,
            adaptive=not args.no_adaptive,
            active_interval=args.active_interval,
            idle_interval=args.idle_interval,
            max_idle_interval=args.max_idle_interval,
            geofence_file=geofence_file,
            tariff_file=tariff_file,
        )
    summary = poll_once_to_db(
        db_path,
        env_path=env_path,
        timeout=args.timeout,
        redact=True,
    )
    _out(summary)
    return 0


def cmd_analytics(args) -> int:
    """Print TeslaMate-style vampire drain, battery health, mileage & charge costs."""
    from .analytics_ext import build_teslamate_summary

    db = Database(args.db)
    try:
        if args.vin:
            vins = [args.vin]
        else:
            vins = [row["vin"] for row in db.vehicles()]
        result = {
            vin: build_teslamate_summary(db, vin, default_rate=args.rate)
            for vin in vins
        }
    finally:
        db.close()
    _out(result)
    return 0


def cmd_ha_dashboard(args) -> int:
    """Generate the Home Assistant Lovelace V2 dashboard JSON."""
    from .ha_dashboard import build_lovelace_dashboard

    payload = build_lovelace_dashboard(
        title=args.title,
        url_path=args.url_path,
        entity_prefix=args.entity_prefix,
        style=args.style,
        theme=args.theme,
        include_eva_view=bool(args.with_eva_tab),
        storage_envelope=not args.raw,
    )
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text, end="")
    return 0


COMMANDS = {
    "vehicles": cmd_vehicles,
    "state": cmd_state,
    "trips": cmd_trips,
    "charging": cmd_charging,
    "energy": cmd_energy,
    "collect": cmd_collect,
    "daemon": cmd_daemon,
    "live-poll": cmd_live_poll,
    "analytics": cmd_analytics,
    "ha-dashboard": cmd_ha_dashboard,
    "report": cmd_report,
    "prune": cmd_prune,
    "html": cmd_html,
    "serve": cmd_serve,
    "sync-pg": cmd_sync_pg,
    "geofence": cmd_geofence,
    "login": cmd_login,
    "doctor": cmd_doctor,
    "export": cmd_export,
    "endpoints": cmd_endpoints,
    "check": cmd_check,
    "dry-run": cmd_dry_run,
    "import-backup": cmd_import_backup,
    "import-vault": cmd_import_vault,
    "vault-status": cmd_vault_status,
}


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    handler = COMMANDS[args.command]
    try:
        return handler(args)
    except XPengMateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except NotImplementedError as exc:
        # A placeholder, not a crash: one line, the guidance the raising module
        # already carries, and the same exit status as any other refusal.
        print("error: 未实现/占位：" + " ".join(str(exc).split()),
              file=sys.stderr)
        return 2
    except (RecursionError, MemoryError) as exc:
        # Pathologically nested or oversized input: one line and the usual
        # refusal status, never a traceback.
        print("error: 输入结构过深或过大，无法解析（" + type(exc).__name__ + "）",
              file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())