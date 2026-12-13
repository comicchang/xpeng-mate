"""Tests for header assembly and the CLI's offline paths.

Header assembly is where every recovered signing rule converges. The unit tests
exercise :mod:`xpengmate.signing` and :mod:`xpengmate.authz` in isolation, so a
wiring mistake — a header that never reaches the signer, a value taken from the
wrong field — is caught only here, before a live request is rejected.
"""

import base64
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
import time
from unittest import mock

from xpengmate import endpoints
from xpengmate.cli import _load, build_parser, main
from xpengmate.clientinfo import DeviceProfile
from xpengmate.credentials import Credentials
from xpengmate.errors import (BusinessCodeError, ConfigurationError,
                              MissingCredentialsError, NotAuthenticatedError,
                              ProtocolError, XPengMateError)
from xpengmate.http import AUTH_FAILURE_CODES, ApiClient, Backoff
from xpengmate.models import Vehicle
from xpengmate.storage import Database


#: A secret key pool the parser accepts: one 16-byte AES key, Base64-encoded
#: inside the stored ``{"keys": [<json string>, ...]}`` shape. It exists so the
#: environment these tests declare is *legal*, not merely present.
TEE_POOL_JSON = json.dumps(
    {"keys": [json.dumps(
        {"key": base64.b64encode(bytes(range(16))).decode("ascii")})]})

#: The complete ``XPENG_*`` overlay the CLI tests run under. ``cli._load``
#: calls ``merge_env`` *before* any command opens its database, so a malformed
#: value in the developer's own shell — the README tells operators to export
#: these — raises ``AuthorizationError`` first and the command exits before
#: the code under test ever runs. Every class that touches ``os.environ``
#: replaces it with this instead of reading whatever happens to be exported.
CREDENTIAL_ENV = {
    "XPENG_APP_ID": "a",
    "XPENG_APP_SECRET": "s",
    "XPENG_ACCESS_TOKEN": "AT-token-value-1234567890",
    "XPENG_REFRESH_TOKEN": "RT-token-value-0987654321",
    "XPENG_UID": "1",
    "XPENG_DEVICE_ID": "d",
    "XPENG_TEE_KEYS_JSON": TEE_POOL_JSON,
}


def _owned_env(case, env=CREDENTIAL_ENV):
    """Give ``case`` exactly ``env`` for the ``XPENG_*`` prefix, then restore.

    ``patch.dict`` snapshots the mapping and restores it wholesale on stop,
    which is what makes the deletions below reversible: an operator's own
    values — including a malformed ``XPENG_TEE_KEYS_JSON`` — are back in place
    the moment the test ends, so nothing here leaks into the next one. The
    deletion is the point, not a side effect: ``clear=False`` alone would only
    add variables, leaving foreign ones to decide the outcome. It also covers
    ``XPENG_CREDENTIALS``, which ``build_parser`` reads while parsing — before
    ``--credentials`` can be overridden — and would otherwise send ``_load``
    to a file these tests never wrote.
    """
    patcher = mock.patch.dict(os.environ, dict(env), clear=False)
    patcher.start()
    case.addCleanup(patcher.stop)
    for name in [n for n in os.environ if n.startswith("XPENG_")]:
        del os.environ[name]
    os.environ.update(env)


def _client(**overrides):
    creds = Credentials(
        access_token="AT-token-value-1234567890",
        refresh_token="RT-token-value-0987654321",
        uid="10001",
        vin="LXTESTVIN00000001",
        app_id="xp_xmart_ios",
        app_secret="TESTSECRET",
        device_id="dev-abc",
    )
    # ``client_type`` and ``scheme`` are ApiClient *constructor* arguments, not
    # Credentials fields. Setting them on the credentials object — which is
    # what every other override here does — would leave the client on its iOS
    # defaults and make an "android identity" test silently assert nothing, so
    # they are forwarded to the constructor instead.
    client_type = overrides.pop("client_type", None)
    scheme = overrides.pop("scheme", None)
    for key, value in overrides.items():
        setattr(creds, key, value)
    identity = {}
    if client_type is not None:
        identity["client_type"] = client_type
    if scheme is not None:
        identity["scheme"] = scheme
    return ApiClient(
        creds,
        device=DeviceProfile(device_id="dev-abc", app_version="5.22.0"),
        clock=lambda: 1_700_000_000_000,
        sleeper=lambda s: None,
        **identity,
    )


class TestHeaderAssembly(unittest.TestCase):

    def _headers(self, client, body=None):
        return client.build_headers(
            "GET", "https://apigw.dm.xiaopeng.com/flow/cv2/h5/"
                   "adTripsReport/trips/list?vin=V1", body)

    def test_all_required_headers_present(self):
        h = self._headers(_client())
        for name in ("XP-Appid", "XP-Client-Type", "XP-Client-Encoding",
                     "XP-Encryption-Type", "XP-Brand", "XP-Uid",
                     "XP-Tee-Version", "XP-Client", "XP-Nonce",
                     "XP-Signature", "Authorization", "User-Agent"):
            self.assertIn(name, h)

    def test_brand_is_app_name_not_app_id(self):
        # AppEnv.getAppName() and AppEnv.getAppId() are distinct values; a
        # captured iOS request sends XP-Brand=XPENG with XP-Appid=xp_xmart_ios.
        h = self._headers(_client())
        self.assertEqual(h["XP-Brand"], "XPENG")
        self.assertEqual(h["XP-Appid"], "xp_xmart_ios")
        self.assertNotEqual(h["XP-Brand"], h["XP-Appid"])

    def test_brand_honours_override(self):
        h = self._headers(_client(app_name="CUSTOM"))
        self.assertEqual(h["XP-Brand"], "CUSTOM")

    def test_client_type_reflects_identity(self):
        # ``client_type``/``scheme`` are ApiClient constructor arguments, not
        # Credentials fields, so building the android client out of the same
        # credentials without passing them yields the iOS defaults. Construct it
        # explicitly.
        ios = _client()
        android = _client(client_type=1, scheme="android")

        # The identity is stored as given ...
        self.assertEqual(ios.client_type, 2)
        self.assertEqual(ios.scheme, "ios")
        self.assertEqual(android.client_type, 1)
        self.assertEqual(android.scheme, "android")

        # ... and reaches the wire. Both are asserted on their own expected
        # value, so pinning one cannot be satisfied by the other.
        self.assertEqual(self._headers(ios)["XP-Client-Type"], "2")
        self.assertEqual(self._headers(android)["XP-Client-Type"], "1")

        # Same credentials on both sides: the header can only differ because
        # the client was told which identity to present.
        self.assertEqual(ios.credentials.app_id, android.credentials.app_id)
        self.assertNotEqual(self._headers(ios)["XP-Client-Type"],
                            self._headers(android)["XP-Client-Type"])

    def test_literal_header_values(self):
        h = self._headers(_client())
        self.assertEqual(h["XP-Client-Encoding"], "None")
        self.assertEqual(h["XP-Encryption-Type"], "2")
        self.assertEqual(h["XP-Tee-Version"], "2")

    def test_authorization_is_bearer(self):
        h = self._headers(_client())
        self.assertTrue(h["Authorization"].startswith("Bearer "))

    def test_signature_is_hex_sha256(self):
        h = self._headers(_client())
        sig = h["XP-Signature"]
        self.assertEqual(len(sig), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in sig))

    def test_client_header_carries_pinned_clock(self):
        client = _client()
        self.assertIn("t=1700000000000", self._headers(client)["XP-Client"])

    def test_client_header_tracks_wall_clock_without_injection(self):
        # Without an injected clock the fingerprint embeds real time, so it
        # must be rebuilt per request — a cached value would send a stale `t`.
        creds = Credentials(access_token="AT-token-value-1234567890",
                            refresh_token="RT-token-value-0987654321",
                            uid="10001", app_id="xp_xmart_ios",
                            app_secret="S", device_id="d")
        client = ApiClient(creds, device=DeviceProfile(device_id="d"))
        first = self._headers(client)["XP-Client"]
        self.assertIn("t=", first)
        time.sleep(0.002)
        self.assertNotEqual(first, self._headers(client)["XP-Client"])

    def test_nonce_advances(self):
        client = _client()
        first = self._headers(client)["XP-Nonce"]
        second = self._headers(client)["XP-Nonce"]
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith("0002"))

    def test_content_type_only_with_body(self):
        client = _client()
        self.assertNotIn("Content-Type", self._headers(client, None))
        self.assertIn("Content-Type", self._headers(client, b'{"vin":"V1"}'))

    def test_without_tee_pool_still_signs(self):
        # The telemetry endpoints may not require XP-Authorization, so a
        # missing pool degrades to single-pass rather than refusing to sign.
        h = self._headers(_client(_tee_pool=None))
        self.assertIn("XP-Signature", h)
        self.assertNotIn("XP-Authorization", h)

    def test_missing_credentials_refused(self):
        client = _client(access_token="")
        with self.assertRaises(MissingCredentialsError):
            self._headers(client)

    def test_missing_app_secret_refused(self):
        client = _client(app_secret="")
        with self.assertRaises(MissingCredentialsError):
            self._headers(client)

    def test_credentials_repr_hides_secrets(self):
        text = repr(_client().credentials)
        self.assertNotIn("AT-token-value", text)
        self.assertNotIn("RT-token-value", text)
        self.assertIn("uid=", text)


class TestEnvelopeRejectionClassification(unittest.TestCase):
    """What ``request()`` raises for a non-success envelope, end to end.

    Only the socket is replaced, so the path is the real one: ``request`` ->
    ``_send_with_retries`` -> ``_send_once`` -> ``_parse_envelope`` ->
    ``rejection_for``. 12001101 is not a credential verdict until its exact
    token-failure signal is recorded (02-凭据获取与生命周期.md §4.4). The only
    credential verdict it gets here is a message naming an expired token, which
    is a candidate.

    Assertions compare the exact class. ``BusinessCodeError`` subclasses
    ``ProtocolError`` and ``NotAuthenticatedError`` subclasses
    ``TransportError``, so an ``assertIsInstance`` against the parent passes
    for the wrong class.
    """

    def _rejection_for_body(self, body):
        raw = json.dumps(body)
        with mock.patch("xpengmate.http._exchange",
                        return_value=(200, raw.encode("utf-8"), {})):
            with self.assertRaises(XPengMateError) as caught:
                _client().request(endpoints.ENERGY_VEHICLE_LIST, body={})
        return caught.exception

    def _rejection(self, code, msg):
        return self._rejection_for_body(
            {"code": code, "msg": msg, "data": None})

    def test_lack_header_12001101_is_not_a_credential_failure(self):
        error = self._rejection(
            12001101,
            "lack header: [XP-CLIENT-TYPE, XP-CLIENT, XP-APPID, XP-NONCE]")
        self.assertIs(type(error), ProtocolError)
        self.assertNotIsInstance(error, NotAuthenticatedError)
        self.assertNotIn("expired", str(error))

    def test_real_refusal_under_desc_key_is_a_protocol_error(self):
        # The observed envelope is {"code":12001101,"desc":"lack header: [...]"}.
        # The text sits under "desc"; reading "msg" alone yields an empty string,
        # and the refusal would reach the operator as a benign business-code warning.
        error = self._rejection_for_body({
            "code": 12001101,
            "desc": "lack header: [XP-CLIENT-TYPE, XP-CLIENT, XP-APPID, "
                    "XP-NONCE]",
        })
        self.assertIs(type(error), ProtocolError)
        self.assertIn("lack header", str(error))

    def test_each_message_key_is_read(self):
        for key in ("desc", "msg", "message"):
            with self.subTest(key=key):
                error = self._rejection_for_body(
                    {"code": 12001101, key: "invalid XP-Client"})
                self.assertIs(type(error), ProtocolError)

    def test_invalid_xp_client_12001101_is_not_a_credential_failure(self):
        error = self._rejection(12001101, "invalid XP-Client")
        self.assertIs(type(error), ProtocolError)
        self.assertNotIsInstance(error, NotAuthenticatedError)
        self.assertNotIn("expired", str(error))

    def test_bare_12001101_is_not_a_credential_failure(self):
        error = self._rejection(12001101, "")
        self.assertIs(type(error), BusinessCodeError)
        self.assertNotIsInstance(error, NotAuthenticatedError)
        self.assertEqual(error.code, 12001101)

    def test_generic_header_word_is_not_a_header_defect(self):
        error = self._rejection(12001101, "unexpected header value")
        self.assertIs(type(error), BusinessCodeError)

    def test_token_header_expired_is_a_credential_failure(self):
        # Holds the word "header", which a bare-word rule would read as a
        # header defect. Token plus expired is the candidate signal [未验证].
        error = self._rejection(12001101, "token header expired")
        self.assertIs(type(error), NotAuthenticatedError)

    def test_40101_still_raises_not_authenticated(self):
        error = self._rejection(40101, "token expired")
        self.assertIs(type(error), NotAuthenticatedError)
        self.assertIn("40101", str(error))

    def test_quoted_40101_is_the_same_verdict_as_the_integer(self):
        error = self._rejection("40101", "")
        self.assertIs(type(error), NotAuthenticatedError)
        self.assertIn("40101", str(error))

    def test_quoted_12001101_is_the_same_header_defect_as_the_integer(self):
        error = self._rejection("12001101", "invalid XP-Client")
        self.assertIs(type(error), ProtocolError)

    def test_unhashable_code_is_a_business_error_not_a_traceback(self):
        for code in ([12001101], {"value": 40101}):
            with self.subTest(code=code):
                error = self._rejection(code, "")
                self.assertIs(type(error), BusinessCodeError)
                self.assertEqual(error.code, code)

    def test_12001101_is_not_an_auth_failure_code(self):
        self.assertNotIn(12001101, AUTH_FAILURE_CODES)



class TestBackoff(unittest.TestCase):

    def test_ceiling_grows(self):
        b = Backoff(base=1.0, cap=8.0)
        for _ in range(6):
            b.next_delay()
        self.assertGreaterEqual(b._attempt, 5)

    def test_delays_stay_within_cap(self):
        b = Backoff(base=1.0, cap=4.0)
        for _ in range(20):
            self.assertLessEqual(b.next_delay(), 4.0)

    def test_reset(self):
        b = Backoff()
        b.next_delay()
        b.next_delay()
        b.reset()
        self.assertEqual(b._attempt, 0)


class TestCliOffline(unittest.TestCase):
    """Commands that must work with no network and no credentials."""

    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "cli.db")

    def _run(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(argv)
        return rc, buf.getvalue()

    def test_endpoints_needs_nothing(self):
        rc, out = self._run(["--db", self.db, "endpoints"])
        self.assertEqual(rc, 0)
        self.assertIn("/flow/cv2/h5/adTripsReport/trips/list", out)

    def test_report_on_empty_db(self):
        rc, out = self._run(["--db", self.db, "report"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["vehicles"], [])
        self.assertIn("per_vehicle", payload)

    def test_report_after_seeding(self):
        db = Database(self.db)
        db.upsert_vehicle(Vehicle.from_payload({"vin": "V1",
                                                "totalMileage": 10}))
        db.close()
        rc, out = self._run(["--db", self.db, "report"])
        payload = json.loads(out)
        self.assertEqual(len(payload["vehicles"]), 1)
        self.assertEqual(payload["per_vehicle"]["V1"]["trips"], 0)

    def test_check_reports_missing_credentials(self):
        # Strip every XPENG_* for the duration of this test, then restore them.
        # Popping names from os.environ directly would delete the operator's own
        # values for the rest of the process and leave any exported name the
        # list omits in place. `credentials_present` must be decided by an
        # environment this test owns, not by the developer's shell.
        _owned_env(self, {})
        rc, out = self._run(["--db", self.db, "check"])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertFalse(payload["credentials_present"])
        self.assertTrue(any("app_secret" in p for p in payload["problems"]))

    def test_version_flag(self):
        with self.assertRaises(SystemExit) as ctx:
            build_parser().parse_args(["--version"])
        self.assertEqual(ctx.exception.code, 0)

    def test_subcommand_required(self):
        with self.assertRaises(SystemExit):
            build_parser().parse_args([])


class TestGlobalOptionPlacement(unittest.TestCase):
    """Global options must work on either side of the subcommand.

    `xpengmate report --db x.db` is the first thing anyone types, so the
    global options must parse on either side of the subcommand. argparse
    rejects `--db` after the subcommand unless the parser accepts it there
    too, with "unrecognized arguments".
    """

    def _parse(self, argv):
        return build_parser().parse_args(argv)

    def test_global_after_subcommand(self):
        args = self._parse(["report", "--db", "x.db"])
        self.assertEqual(args.command, "report")
        self.assertEqual(args.db, "x.db")

    def test_global_before_subcommand(self):
        args = self._parse(["--db", "x.db", "report"])
        self.assertEqual(args.db, "x.db")

    def test_mixed_positions_do_not_clobber_defaults(self):
        # --db before, --json after: both must take effect.
        args = self._parse(["--db", "a.db", "report", "--json"])
        self.assertEqual(args.db, "a.db")
        self.assertTrue(args.json)

    def test_subcommand_specific_option_not_overwritten_by_global_copy(self):
        # Both `prune` and the global set define --days; the subcommand's own
        # default must survive when the user gives no --days at all.
        args = self._parse(["prune", "--db", "a.db"])
        self.assertEqual(args.days, 90)
        args = self._parse(["--db", "a.db", "prune", "--days", "7"])
        self.assertEqual(args.days, 7)

    def test_every_command_accepts_the_global_set(self):
        for command in ("report", "prune", "html", "check", "dry-run",
                        "vehicles", "state", "trips", "charging", "energy",
                        "collect", "daemon", "endpoints"):
            with self.subTest(command=command):
                args = self._parse([command, "--db", "a.db", "--json"])
                self.assertEqual(args.db, "a.db")
                self.assertTrue(args.json)


class TestContainerPackaging(unittest.TestCase):
    """Structural checks on the deployment files.

    `docker build` is not available in every environment, and a Dockerfile that
    silently lost its CMD line still parses as text — the failure only surfaces
    as a container that exits immediately. These assertions are cheap and catch
    that class of mistake at test time.
    """

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    #: Repo-root files these tests inspect. They are deliberately absent from
    #: the wheel, and from the sdist too: they describe how the repository is
    #: deployed, not what the package does. Running from an unpacked sdist is a
    #: legitimate thing to do, so the absence is a skip rather than a failure.
    _REPO_FILES = ("Dockerfile", "docker-compose.yml", ".dockerignore",
                   ".env.example", "pyproject.toml")

    @classmethod
    def setUpClass(cls):
        missing = [n for n in cls._REPO_FILES
                   if not os.path.exists(os.path.join(cls.ROOT, n))]
        if missing:
            raise unittest.SkipTest(
                "not running from the source tree (missing: %s); these "
                "assertions describe the repository, not the package"
                % ", ".join(missing))

    def _dockerfile_instructions(self):
        import re
        path = os.path.join(self.ROOT, "Dockerfile")
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        out = []
        for line in lines:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            match = re.match(r"([A-Z]+)\b", text)
            if match:
                out.append((match.group(1), text))
        return out

    def test_dockerfile_exists_and_has_default_command(self):
        instructions = self._dockerfile_instructions()
        keywords = [k for k, _ in instructions]
        self.assertIn("FROM", keywords)
        self.assertTrue(
            any(k == "CMD" for k, _ in instructions),
            "Dockerfile has no CMD; the image would inherit nothing and exit "
            "immediately on `docker run`")

    def test_dockerfile_runs_as_non_root(self):
        instructions = self._dockerfile_instructions()
        users = [t for k, t in instructions if k == "USER"]
        self.assertTrue(users, "Dockerfile never drops privileges")
        self.assertNotIn("root", users[-1].split()[1].lower())

    def test_dockerfile_does_not_copy_bulk_artifacts(self):
        for _, text in self._dockerfile_instructions():
            if not text.startswith("COPY"):
                continue
            for forbidden in ("artifacts", "analysis", "xpeng-docs", "work/"):
                self.assertNotIn(
                    forbidden, text,
                    f"COPY would pull {forbidden}/ into the image: {text}")

    def test_dockerignore_blocks_sensitive_material(self):
        path = os.path.join(self.ROOT, ".dockerignore")
        with open(path, encoding="utf-8") as handle:
            body = handle.read()
        for required in ("artifacts", "credentials.json", ".env"):
            self.assertIn(required, body,
                          f".dockerignore must exclude {required}")

    def test_compose_reads_credentials_from_env_file_not_literals(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("pyyaml not installed")
        path = os.path.join(self.ROOT, "docker-compose.yml")
        with open(path, encoding="utf-8") as handle:
            doc = yaml.safe_load(handle)
        collector = doc["services"]["collector"]
        self.assertIn(".env", str(collector.get("env_file")))
        # Credentials must come from env_file only. Checking the *parsed*
        # environment rather than the raw text is deliberate: the file's comment
        # block documents the .env template, and a placeholder in a comment is
        # documentation, whereas a value under `environment:` would be a leak.
        env = collector.get("environment") or {}
        for name in ("XPENG_ACCESS_TOKEN", "XPENG_REFRESH_TOKEN",
                     "XPENG_APP_SECRET"):
            self.assertNotIn(
                name, env,
                f"{name} must come from env_file, not be set in compose")

    def test_env_is_ignored_but_the_template_is_not(self):
        """`.env` holds real credentials; `.env.example` must stay committable.

        The negation is one line in .gitignore and easy to break without any
        test noticing, so it is asserted explicitly.
        """
        import subprocess
        env = os.path.join(self.ROOT, ".env")
        template = os.path.join(self.ROOT, ".env.example")
        self.assertTrue(os.path.exists(template),
                        "docker-compose.yml tells users to `cp .env.example "
                        ".env`, so the template must exist")

        def ignored(path):
            result = subprocess.run(
                ["git", "check-ignore", "--no-index", path],
                cwd=self.ROOT, capture_output=True, text=True)
            if result.returncode != 0:
                return False
            # A matching negation rule still exits 0, so inspect the rule.
            rule = result.stdout.strip().split("\t")[0]
            return not rule.endswith("!" + os.path.basename(path))

        self.assertTrue(ignored(env), ".env must be gitignored")
        self.assertFalse(ignored(template),
                         ".env.example must remain committable")

    def test_env_template_carries_no_real_values(self):
        template = os.path.join(self.ROOT, ".env.example")
        with open(template, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                if name in ("XPENG_ACCESS_TOKEN", "XPENG_REFRESH_TOKEN",
                            "XPENG_APP_SECRET"):
                    self.assertTrue(value.startswith("<") or not value,
                                    f"{name} in .env.example must stay a "
                                    f"placeholder, got {value!r}")

    def test_version_is_consistent_across_all_three_copies(self):
        """The version is written out in three places by necessity.

        ``__init__.__version__`` is the runtime truth, pyproject mirrors it for
        the wheel, and compose tags the image. Nothing enforces their
        agreement, so it is asserted here.
        """
        import re
        import xpengmate

        def first(path, pattern):
            with open(os.path.join(self.ROOT, path), encoding="utf-8") as fh:
                match = re.search(pattern, fh.read())
            self.assertIsNotNone(match, f"no version found in {path}")
            return match.group(1)

        version = xpengmate.__version__
        self.assertEqual(first("pyproject.toml", r'version = "([^"]+)"'), version)
        self.assertEqual(
            first("docker-compose.yml", r"image: xpengmate:([0-9][^\s]*)"),
            version)


class TestDaemonRetention(unittest.TestCase):
    """`daemon --prune-days N` must actually prune, and default to not doing so.

    The retention prune is only useful if the long-running command runs it:
    without it a daemon grows vehicle_states and poll_log without bound, which
    is the problem prune exists to solve.
    """

    def setUp(self):
        self.db_path = os.path.join(tempfile.mkdtemp(), "daemon.db")
        self.calls = []
        self.runs = []

    def _run_daemon(self, prune_days):
        from unittest import mock
        from xpengmate import cli as cli_mod
        from xpengmate.cli import main

        # daemon builds its client — and therefore validates signing material —
        # before entering the loop, so the stub has to come with credentials.
        # `_owned_env` also removes the variables the caller did not declare:
        # adding to the environment leaves an exported `XPENG_TEE_KEYS_JSON`
        # in charge, and a malformed one aborts the daemon before the first
        # pass, which reads as "prune never ran".
        _owned_env(self)

        class StubCollector:
            def __init__(_collector, client, db, **kwargs):
                pass

            def run_once(_collector, **kwargs):
                # Count the pass. "Prune never ran" only means something
                # beside "the loop ran" — otherwise a daemon that dies before
                # its first pass is indistinguishable from one that chose not
                # to prune.
                self.runs.append(1)
                from xpengmate.collectors import CollectorReport
                return CollectorReport()

        # cli.py binds Collector at import time, so the module attribute is not
        # what cmd_daemon looks up — patch the name where it is used.
        with mock.patch.object(cli_mod, "Collector", StubCollector):
            from xpengmate import storage as storage_mod
            original = storage_mod.Database.prune

            def recording_prune(inner_self, days, dry_run=False):
                self.calls.append(days)
                return original(inner_self, days, dry_run=dry_run)

            with mock.patch.object(storage_mod.Database, "prune",
                                   recording_prune):
                with mock.patch("xpengmate.cli.time.sleep"):
                    main(["--db", self.db_path, "daemon", "--iterations", "2",
                          "--prune-days", str(prune_days)])

    def test_prune_runs_once_per_pass_when_enabled(self):
        self._run_daemon(30)
        self.assertEqual(self.calls, [30, 30],
                         "retention must run on every collection pass")

    def test_prune_disabled_by_default(self):
        self._run_daemon(0)
        # An empty prune log also describes a daemon that exited before its
        # first pass, which this test says nothing about. Pin "ran the passes"
        # separately so "never reached" and "reached and did not prune" become
        # two distinct failures instead of one green line.
        self.assertGreaterEqual(
            len(self.runs), 2,
            "the daemon never completed its configured passes, so an empty "
            "prune log proves nothing about --prune-days")
        self.assertEqual(self.calls, [],
                         "a daemon must not delete rows nobody asked it to")

    def test_daemon_default_prune_days_is_zero(self):
        from xpengmate.cli import build_parser
        args = build_parser().parse_args(["daemon"])
        self.assertEqual(args.prune_days, 0)



class TestCliClosesDatabasesOnFailure(unittest.TestCase):
    """A command that fails must still close its database deterministically.

    CPython's refcounting would eventually release an abandoned handle anyway,
    so this is not a leak in the strict sense — but relying on refcounting means
    the file descriptor is held for an unbounded stretch on any implementation
    that does not collect that way, and every abandoned handle emits a
    ResourceWarning that drowns real output. A daemon runs the same command on a
    loop, so "closes deterministically" is the property worth pinning.
    """

    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "close.db")
        # These commands reach their database only if `cli._load` gets through
        # `merge_env`, which runs first and reads the whole process
        # environment. Inheriting the developer's exported `XPENG_*` made that
        # a precondition of this test: a malformed `XPENG_TEE_KEYS_JSON`
        # aborts the command before it opens anything, and "never opened a
        # database" then arrives as a failure of the closing logic instead.
        # The env is declared here, so the class tests what it says it does.
        _owned_env(self)

    def _run_failing_command(self, command):
        """Run a command whose first network call fails; return exit code."""
        from unittest import mock
        from xpengmate import errors as errs
        from xpengmate import http as http_mod
        boom = errs.TransportError("simulated network failure")
        with mock.patch.object(http_mod.ApiClient, "request",
                               side_effect=boom):
            # main converts XPengMateError into exit code 2, so failure
            # surfaces as a return value, not an exception.
            return main(["--db", self.db, command])

    def _assert_closes_deterministically(self, command):
        from unittest import mock
        created = []
        original_init = Database.__init__

        def recording_init(inner_self, path):
            original_init(inner_self, path)
            created.append(inner_self)

        with mock.patch.object(Database, "__init__", recording_init):
            code = self._run_failing_command(command)

        self.assertEqual(code, 2, f"`{command}` should report the failure")
        self.assertTrue(created, f"`{command}` never opened a database")
        for index, db in enumerate(created):
            # Ask the connection, not the flag. `close()` sets `_closed = True`
            # before it touches `_conn`, so an assertion on the flag is graded
            # by the same line it is grading: delete `_conn.close()` and it
            # stays green while every daemon pass leaks a descriptor. A closed
            # sqlite3 handle refuses work with ProgrammingError; a live one
            # answers "select 1" without complaint.
            with self.subTest(command=command, db=index):
                with self.assertRaises(sqlite3.ProgrammingError):
                    db._conn.execute("select 1")

    def test_collect_closes_on_failure(self):
        self._assert_closes_deterministically("collect")

    def test_state_closes_on_failure(self):
        self._assert_closes_deterministically("state")

    def test_trips_closes_on_failure(self):
        self._assert_closes_deterministically("trips")

    def test_charging_closes_on_failure(self):
        self._assert_closes_deterministically("charging")

    def test_energy_closes_on_failure(self):
        self._assert_closes_deterministically("energy")

    def test_close_is_idempotent(self):
        """close() twice must not raise, and must still leave a dead handle.

        `with Database(...)` closes in __exit__ and cmd_daemon's finally
        closes the same handle again; whichever runs second would otherwise
        turn a clean shutdown into a traceback. Re-checking the connection
        keeps this from repeating the flag-only mistake — idempotence is only
        interesting if the connection is genuinely closed after the repeat.
        """
        db = Database(self.db)
        db.close()
        db.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            db._conn.execute("select 1")


# --- placeholder credentials ----------------------------------------------

#: The six commented-out lines ``.env.example`` ships, seen as an environment.
#: Every value is non-empty, and that is the whole point: a presence test
#: passes, a signature is computable, and the literal text ``<access_token>``
#: goes on the wire as a bearer token. Nothing about the *shape* of these
#: strings gives them away; only a predicate that reads the value can.
PLACEHOLDER_ENV = {
    "XPENG_APP_ID": "<app_id>",
    "XPENG_APP_SECRET": "<app_secret>",
    "XPENG_ACCESS_TOKEN": "<access_token>",
    "XPENG_REFRESH_TOKEN": "<refresh_token>",
    "XPENG_UID": "<uid>",
    "XPENG_DEVICE_ID": "<device_id>",
    # Deliberately a *legal* pool. An unparseable one makes ``merge_env`` raise
    # before any command runs, and then "check refused these credentials"
    # passes for a reason that has nothing to do with placeholders.
    "XPENG_TEE_KEYS_JSON": TEE_POOL_JSON,
}

#: The fields those six lines fill. ``vin`` is absent from the template and
#: empty here on purpose: an empty field is *missing*, which the checks below
#: already cover, and must not be counted as a placeholder.
PLACEHOLDER_FIELDS = ("app_id", "app_secret", "access_token", "device_id",
                      "uid", "refresh_token")

#: The same six fields once the owner has filled them in: a three-segment
#: JWT-shaped token, a 32-character hex device id, a numeric app_id. Not one of
#: them can contain a bracket, so the placeholder predicate has to let them
#: through. Without this control an implementation that rejected every
#: credential would satisfy every assertion above.
REAL_ENV = {
    "XPENG_APP_ID": "1234567890",
    "XPENG_APP_SECRET": "b7e1f04c9a3d5e82f60c",
    "XPENG_ACCESS_TOKEN": "$$JWT_0AXEJ68KXRNOQ:M$$",
    "XPENG_REFRESH_TOKEN": "$$JWT_0Y1455E5QNL0R:M$$",
    "XPENG_UID": "10001",
    "XPENG_VIN": "LXTESTVIN00000001",
    "XPENG_DEVICE_ID": "0123456789abcdef0123456789abcdef",
    "XPENG_TEE_KEYS_JSON": TEE_POOL_JSON,
}


def _run_cli(argv):
    """Run ``main(argv)`` and return ``(exit code, stdout, stderr)``.

    ``cmd_check`` writes its placeholder warning to stderr, so a helper
    capturing stdout alone would print it into the test log and then assert
    nothing about it.
    """
    from contextlib import redirect_stderr

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestCliPlaceholderCredentials(unittest.TestCase):
    """``cp .env.example .env`` must not pass either health tool.

    The README's first instruction produces an environment of angle-bracketed
    templates. Those values are present, non-empty and signable, so a presence
    check alone waves them through, and ``check`` would print a sample header
    set containing ``Authorization: Bearer <access_token>`` — the literal
    template, signed and ready to send. Both commands ask
    ``doctor.placeholder_fields`` the same question and answer it identically.
    """

    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "placeholder.db")

    def _credentials_line(self, payload):
        for entry in payload["checks"]:
            if entry["name"] == "credentials":
                return entry
        self.fail("doctor reported no `credentials` line at all")

    def test_check_rejects_every_placeholder_field(self):
        _owned_env(self, PLACEHOLDER_ENV)
        rc, out, _ = _run_cli(["--db", self.db, "check"])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertIs(payload["credentials_present"], False)
        # One line per offending field, and each names the field it is about:
        # an operator has six lines to fix and the report must not make them
        # work out which one it meant.
        self.assertEqual(len(payload["problems"]), len(PLACEHOLDER_FIELDS))
        self.assertEqual(sorted(p.split(" ", 1)[0] for p in payload["problems"]),
                         sorted(PLACEHOLDER_FIELDS))
        for problem in payload["problems"]:
            self.assertIn("placeholder", problem)

    def test_check_does_not_sign_a_placeholder(self):
        # The header set is the damage itself: `Authorization: Bearer
        # <access_token>` plus an XP-Signature computed over it. What matters
        # is that `check` never built one, so the absence of the key — not its
        # contents — is what is asserted.
        _owned_env(self, PLACEHOLDER_ENV)
        rc, out, _ = _run_cli(["--db", self.db, "check"])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertNotIn("sample_headers", payload)
        self.assertNotIn("signature_present", payload)

    def test_check_says_on_stderr_which_fields_to_replace(self):
        _owned_env(self, PLACEHOLDER_ENV)
        rc, out, err = _run_cli(["--db", self.db, "check"])
        self.assertEqual(rc, 1)
        for name in PLACEHOLDER_FIELDS:
            self.assertIn(f"{name} = ", err)

    def test_check_accepts_real_shaped_credentials(self):
        _owned_env(self, REAL_ENV)
        rc, out, err = _run_cli(["--db", self.db, "check"])
        self.assertEqual(err, "")
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertIs(payload["credentials_present"], True)
        self.assertEqual(payload["problems"], [])
        self.assertIs(payload["signature_present"], True)
        self.assertIn("Authorization", payload["sample_headers"])

    def test_check_reports_a_whitespace_signing_field_as_missing(self):
        # check uses the same blank predicate as the gate and doctor, so a
        # whitespace-only app_id is a problem here too, not a present value.
        _owned_env(self, dict(REAL_ENV, XPENG_APP_ID="   "))
        rc, out, _ = _run_cli(["--db", self.db, "check"])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertIs(payload["credentials_present"], False)
        self.assertIn("missing app_id", payload["problems"])

    def test_doctor_calls_a_placeholder_a_failure_not_a_warning(self):
        _owned_env(self, PLACEHOLDER_ENV)
        rc, out, _ = _run_cli(["--db", self.db, "doctor", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertIs(payload["healthy"], False)
        line = self._credentials_line(payload)
        # `warn` is the verdict a *missing* field gets, because a missing field
        # stops the request before it is sent. A placeholder does not stop
        # anything: it is signed and transmitted, and the server's rejection
        # of the literal text is the first sign anything is wrong. So the
        # stronger word is the only honest one.
        self.assertEqual(line["status"], "fail")
        for name in PLACEHOLDER_FIELDS:
            self.assertIn(name, line["detail"])

    def test_dry_run_refuses_to_build_a_request_from_a_placeholder(self):
        # The signing gate refuses templates, so dry-run (which signs) stops
        # with the usual refusal status and prints no headers.
        _owned_env(self, PLACEHOLDER_ENV)
        rc, out, err = _run_cli(["--db", self.db, "dry-run"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("占位模板", err)

    def test_doctor_is_healthy_on_real_shaped_credentials(self):
        _owned_env(self, REAL_ENV)
        Database(self.db).close()      # an initialised database to read
        rc, out, _ = _run_cli(["--db", self.db, "doctor", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertIs(payload["healthy"], True)
        self.assertEqual(self._credentials_line(payload)["status"], "ok")


class TestCliSampleRequestHonoursBaseUrl(unittest.TestCase):
    """``check`` must describe the request ``--base-url`` asks for.

    The sample request is built from the same base URL the operator's client
    uses, through ``cli._sample_request(endpoint, client.base_url)``. A sample
    signed against a hard-coded production URL would report on a request no
    operator would make, and could point at production while the operator is
    pointed at a staging host.
    """

    #: A name that cannot resolve, so a check that "worked" by reaching the
    #: real gateway could not pass here.
    BASE = "https://example.invalid"

    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "baseurl.db")
        _owned_env(self, REAL_ENV)

    def _run_recording_signed_urls(self, argv):
        """Return ``(exit code, stdout, every URL handed to the signer)``.

        The URL is an argument to ``ApiClient.build_headers`` and nothing else
        in ``check``'s output carries it, so that call is the only place the
        value under test is observable. Spying leaves the real client in
        place: the headers are still assembled and signed, and what is
        recorded is what actually went into the signature.
        """
        seen = []
        original = ApiClient.build_headers

        def recording(client, method, url, body, extra=None):
            seen.append(url)
            return original(client, method, url, body, extra)

        with mock.patch.object(ApiClient, "build_headers", recording):
            rc, out, _ = _run_cli(argv)
        return rc, out, seen

    def test_check_signs_the_url_the_option_names(self):
        rc, out, seen = self._run_recording_signed_urls(
            ["--db", self.db, "--base-url", self.BASE, "check"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith(self.BASE + "/"), seen[0])
        # Named separately from the assertion above because that one alone
        # would also pass on a base of "https://example.invalid.evil.test".
        self.assertNotIn("apigw.dm.xiaopeng.com", seen[0])

    def test_check_and_dry_run_describe_one_and_the_same_request(self):
        # `dry-run` prints the URL it built and signs it, which makes it the
        # control: the two commands answer "would this request be well
        # formed", and they can only give the same answer if they are
        # describing the same request.
        _, check_out, seen = self._run_recording_signed_urls(
            ["--db", self.db, "--base-url", self.BASE, "check"])
        rc, dry_out, dry_seen = self._run_recording_signed_urls(
            ["--db", self.db, "--base-url", self.BASE, "dry-run"])
        self.assertEqual(rc, 0)
        self.assertIs(json.loads(check_out)["signature_present"], True)
        printed = json.loads(dry_out)["url"]
        self.assertEqual(dry_seen, [printed])
        self.assertEqual(seen[0], printed)



class TestTheEndpointRegistrySaysWhichVerbsAreGuesses(unittest.TestCase):
    """An inferred HTTP method must not print like a recovered one.

    Three paths appear in the binaries as bare strings with no surrounding
    call, so their verb is a guess. The guess is recorded in an ``[INFERENCE]``
    comment in ``endpoints.py``, which a reader of the source sees and a user
    running ``xpengmate endpoints`` does not. The listing must therefore mark
    them itself; unmarked, they print as a plain ``GET``, identical to the
    twenty endpoints whose verb is recovered.

    Test-only construction: marking an attested endpoint as inferred must not
    be possible to do by accident, and a recovered one must stay unmarked.
    """

    INFERRED = ("TIRE_DATA", "MONA_VEHICLE_STATUS", "MONA_REPAIR_MODE")

    def test_exactly_three_verbs_are_marked(self):
        flagged = sorted(
            name for name in dir(endpoints)
            if name.isupper()
            and getattr(getattr(endpoints, name, None), "method_inferred",
                        False)
        )
        self.assertEqual(flagged, sorted(self.INFERRED))

    def test_an_inferred_verb_is_marked_in_the_printed_registry(self):
        text = endpoints.describe()
        for name in self.INFERRED:
            ep = getattr(endpoints, name)
            self.assertTrue(ep.method_inferred, name)
            self.assertIn(ep.method + "?", text, name)

    def _line_for(self, name):
        """The registry's printed line for one endpoint, and nothing else.

        Checking the whole blob for "GET?" would be meaningless: the three
        inferred endpoints print exactly that. The question is whether *this*
        endpoint's line is marked.
        """
        ep = getattr(endpoints, name)
        for line in endpoints.describe().splitlines():
            if ep.path in line:
                return line.strip()
        self.fail("%s (%s) not present in describe()" % (name, ep.path))

    def test_a_recovered_verb_is_not_marked(self):
        # Both ends confirmed for this one, per the registry's own note.
        self.assertFalse(endpoints.REPAIR_MODE_INFO.method_inferred)
        self.assertFalse(endpoints.TRIPS_LIST.method_inferred)
        for name in ("TRIPS_LIST", "REPAIR_MODE_INFO"):
            line = self._line_for(name)
            self.assertNotIn("?", line, line)
            self.assertTrue(line.startswith(getattr(endpoints, name).method),
                            line)

    def test_every_inferred_endpoint_carries_the_reason(self):
        text = endpoints.describe()
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if any(ep.method + "?" in line
                   for ep in (getattr(endpoints, n) for n in self.INFERRED)):
                tail = "\n".join(lines[i:i + 3])
                self.assertIn("[INFERENCE]", tail)
                self.assertIn("\u52a8\u8bcd\u672a\u8bc1\u5b9e", tail)

    def test_the_flag_defaults_to_false(self):
        # A new endpoint is "recovered" unless someone says otherwise, and
        # nothing about construction should set it.
        fresh = endpoints.Endpoint("x", "GET", "/x")
        self.assertFalse(fresh.method_inferred)


class TestDryRunAndCheckNeverPrintACredential(unittest.TestCase):
    """``dry-run`` and ``check`` print the request headers; no token may come out.

    Both pass the header set through ``http.redact_headers``, which reduces a
    credential to ``{"present": true, "len": N}``. A prefix of a value is never
    printed, because even 40 characters of the access token reveal its start.
    """

    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "redaction.db")
        _owned_env(self, REAL_ENV)

    def test_dry_run_redacts_every_credential_header(self):
        rc, out, _ = _run_cli(["dry-run"])
        self.assertEqual(rc, 0)
        for secret in (REAL_ENV["XPENG_ACCESS_TOKEN"],
                       REAL_ENV["XPENG_REFRESH_TOKEN"]):
            self.assertNotIn(secret, out)
        headers = json.loads(out)["headers"]
        bearer = f"Bearer {REAL_ENV['XPENG_ACCESS_TOKEN']}"
        self.assertEqual(headers["Authorization"],
                         {"present": True, "len": len(bearer)})
        self.assertEqual(headers["XP-Authorization"]["present"], True)
        self.assertEqual(headers["XP-Signature"]["present"], True)
        self.assertEqual(headers["XP-Appid"], REAL_ENV["XPENG_APP_ID"])

    def test_check_sample_headers_carry_no_token_prefix(self):
        rc, out, _ = _run_cli(["--db", self.db, "check"])
        self.assertEqual(rc, 0)
        self.assertNotIn(REAL_ENV["XPENG_ACCESS_TOKEN"], out)
        sample = json.loads(out)["sample_headers"]
        self.assertEqual(sample["Authorization"],
                         {"present": True,
                          "len": len(f"Bearer {REAL_ENV['XPENG_ACCESS_TOKEN']}")})


class TestPlaceholderSourcesAreRefusedNotCrashed(unittest.TestCase):
    """A credential source that is not built is a refusal, not a traceback.

    ``LoginFlow`` and ``AndroidDeviceFileSource`` raise ``NotImplementedError`` by
    design. ``main`` maps it to one ``error:`` line and exit status 2, the same
    as every other refusal.
    """

    def setUp(self):
        self.creds = os.path.join(tempfile.mkdtemp(), "creds.json")
        with open(self.creds, "w", encoding="utf-8") as fh:
            fh.write("{}")

    def _assert_refused(self, selectors):
        _owned_env(self, {**CREDENTIAL_ENV, **selectors})
        rc, out, err = _run_cli(["--credentials", self.creds, "dry-run"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("未实现/占位：", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)

    def test_login_placeholder_exits_two(self):
        self._assert_refused({"XPENG_AUTH": "login"})

    def test_login_placeholder_without_credentials_file(self):
        # XPENG_AUTH=login alone must reach the placeholder, not fall through
        # to "app_secret is required" with an empty Credentials().
        _owned_env(self, {**CREDENTIAL_ENV, "XPENG_AUTH": "login"})
        with self.assertRaises(NotImplementedError):
            _load(build_parser().parse_args(["dry-run"]))

    def test_android_device_file_placeholder_exits_two(self):
        self._assert_refused({"XPENG_PLATFORM": "android",
                              "XPENG_AUTH": "device_file"})


class TestSelectorsAreValidatedWithoutACredentialsFile(unittest.TestCase):
    """An unknown ``XPENG_AUTH``/``XPENG_PLATFORM`` must not be ignored.

    Validation runs inside the credentials loader, which does not run when
    --credentials is absent, so without a separate check a typo would be
    silently dropped.
    """

    def test_unknown_auth_mode_is_refused_without_a_file(self):
        _owned_env(self, {**CREDENTIAL_ENV, "XPENG_AUTH": "manul"})
        with self.assertRaises(ConfigurationError):
            _load(build_parser().parse_args(["dry-run"]))

    def test_unknown_platform_is_refused_without_a_file(self):
        _owned_env(self, {**CREDENTIAL_ENV, "XPENG_PLATFORM": "windows"})
        with self.assertRaises(ConfigurationError):
            _load(build_parser().parse_args(["dry-run"]))

    def test_unknown_auth_mode_exits_two_through_main(self):
        _owned_env(self, {**CREDENTIAL_ENV, "XPENG_AUTH": "manul"})
        rc, out, err = _run_cli(["dry-run"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("XPENG_AUTH must be one of", err)



if __name__ == "__main__":
    unittest.main()