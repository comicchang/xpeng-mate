"""Tests for the health check.

Each test here guards against one shape of defect: the doctor produces a *confident*
answer that is the opposite of the truth. A health check is trusted precisely because
it is terse, so a wrong line is worse than a missing one.

* A business code in ``http.AUTH_FAILURE_CODES`` — the codes that abort a
  collection pass in production, because ``http.request`` raises
  ``NotAuthenticatedError`` and every collector re-raises it — must not be reported
  as ``warn`` with the detail "credentials and signing work". It means the
  credentials were refused, and most often that the token has expired.
* A fresh install with no database and no credentials must not report
  ``healthy=True`` on the strength of the interpreter and AES backend checks alone:
  2 ok, 3 warn, 0 fail, and a verdict of "fine".
* ``_SEVERITY`` must rank ``skip`` below ``ok``, so an install holding five trips
  and no charging sessions does not fold into ``skip`` — the healthiest possible
  coverage state, which must not read as though nothing had been verified.
* ``database`` must be emitted at most once on any run that opened a file, and
  ``checks`` is a JSON contract that consumers key by name.

The probe tests drive a stub client rather than a socket: what is under test is
how the answer is *read*, not whether the request goes out.
"""

import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from xpengmate import doctor, http
from xpengmate.authz import SecretKeyPool
from xpengmate.credentials import CREDENTIAL_FIELDS, Credentials
from xpengmate.errors import (BusinessCodeError, MissingCredentialsError,
                              NotAuthenticatedError, ProtocolError)
from xpengmate.http import AUTH_FAILURE_CODES, Response
from xpengmate.models import Vehicle
from xpengmate.storage import Database

#: A complete credential set, delivered the way an operator would deliver it.
COMPLETE_ENV = {
    "XPENG_ACCESS_TOKEN": "token",
    "XPENG_REFRESH_TOKEN": "refresh-token",
    "XPENG_APP_ID": "app-id-1",
    "XPENG_APP_SECRET": "app-secret",
    "XPENG_DEVICE_ID": "device-1",
    "XPENG_UID": "uid-1",
    "XPENG_VIN": "VIN1",
}


def _missing_db() -> str:
    return os.path.join(tempfile.mkdtemp(), "absent.db")


def _new_db() -> str:
    path = os.path.join(tempfile.mkdtemp(), "live.db")
    db = Database(path)
    db.upsert_vehicle(Vehicle(vin="V"))
    db.close()
    return path


def _check(report, name):
    """The one check line with ``name``; a KeyError if it is missing."""
    for entry in report["checks"]:
        if entry["name"] == name:
            return entry
    raise AssertionError("no check named %r in %r"
                         % (name, [e["name"] for e in report["checks"]]))


class _StubClient:
    """An ``ApiClient`` stand-in that answers with a canned envelope.

    Only the three members ``doctor._network_check`` touches are implemented;
    anything more would be the real client doing real work, which the suite's
    socket guard forbids and which these tests are not about. ``seen`` keeps
    the arguments the caller passed so a test can assert on them.
    """

    code = 0
    msg = "success"
    data = None
    seen = {}

    def __init__(self, credentials, device=None, **kwargs):
        self.credentials = credentials
        self.base_url = "https://example.invalid"
        type(self).seen = {"device": device, "credentials": credentials}

    def build_headers(self, method, url, body, extra=None):
        return {"XP-Signature": "stub"}

    def _send_with_retries(self, method, url, body, header_factory):
        headers = header_factory()  # the real API takes a callable; a dict
        assert isinstance(headers, dict)  # here would raise TypeError at send
        return Response(code=type(self).code, msg=type(self).msg,
                        data=type(self).data, status=200)


class TestWorstOrdering(unittest.TestCase):
    """``_worst`` folds several sub-results into one line."""

    def setUp(self):
        _StubClient.code = 0
        _StubClient.msg = "success"
        _StubClient.data = None

    def test_ok_outranks_skip(self):
        # skip means "not checked". Folding a verified result into it would hide the
        # only thing the line has to say.
        self.assertEqual(doctor._worst(["ok", "skip"]), doctor.OK)

    def test_only_skips_is_skip(self):
        self.assertEqual(doctor._worst(["skip", "skip"]), doctor.SKIP)

    def test_nothing_at_all_is_skip(self):
        self.assertEqual(doctor._worst([]), doctor.SKIP)

    def test_warn_and_fail_still_outrank_everything(self):
        self.assertEqual(doctor._worst(["skip", "ok", "warn"]), doctor.WARN)
        self.assertEqual(doctor._worst(["warn", "fail", "skip"]), doctor.FAIL)

    def test_stored_trips_with_no_sessions_reads_as_ok(self):
        # The state the fold must get right in practice: a collector that has been
        # running for months holds trips and rarely holds charging sessions.
        check = doctor._gaps_check([
            {"vin": "V", "row_counts": {"trips": 5, "charging_sessions": 0}},
        ])
        self.assertEqual(check["status"], doctor.OK)
        self.assertIn("5 trip(s) stored", check["detail"])


#: A status word the ranking table does not carry: what a new severity name, a
#: future check's own word, or a typo produces.
UNRANKED = "degraded"


class TestSeverityCoverage(unittest.TestCase):
    """Every word the fold ranks is reachable, and nothing else is emitted."""

    #: Least to most severe, exactly as the health-check vocabulary reads.
    VOCABULARY = (doctor.SKIP, doctor.OK, doctor.WARN, doctor.FAIL)

    def test_a_single_status_folds_to_itself(self):
        # A status the table has never heard of still folds to itself, but only
        # because max() had one candidate to choose from: it carries no
        # severity into any comparison. Each declared word has to be rankable
        # on its own merits, which is what the next test pins down.
        for status in self.VOCABULARY:
            self.assertEqual(doctor._worst([status]), status)

    def test_the_vocabulary_is_ranked_least_to_most_severe(self):
        for index, lesser in enumerate(self.VOCABULARY):
            for greater in self.VOCABULARY[index + 1:]:
                self.assertEqual(doctor._worst([lesser, greater]), greater)
                self.assertEqual(doctor._worst([greater, lesser]), greater)

    def test_a_run_emits_nothing_outside_the_vocabulary(self):
        # The fold is only honest while every status a check emits is one of
        # the words the table ranks. This is the guard that keeps the two
        # facts together: a new check with a new word is a failure here, not
        # a silently unranked result.
        report = doctor.run_doctor(_missing_db(), environ={})
        emitted = {entry["status"] for entry in report["checks"]}
        self.assertEqual(sorted(emitted - set(self.VOCABULARY)), [])

    def test_summary_counts_only_the_four_ranked_words(self):
        # An unranked status grows summary with a fifth key instead of being
        # counted as one of the four, so the counts a consumer reads stop
        # adding up to the number of lines.
        report = doctor.run_doctor(_missing_db(), environ={})
        self.assertEqual(sorted(report["summary"]),
                         ["fail", "ok", "skip", "total", "warn"])
        self.assertEqual(report["summary"]["total"], len(report["checks"]))


class TestUnrankedStatusFailsClosed(unittest.TestCase):
    """What ``_worst`` must do with a status it cannot rank.

    ``_SEVERITY`` is a closed table: ``skip``, ``ok``, ``warn``, ``fail``. The
    day a check grows a fifth word, or a word is misspelled, the fold meets a
    status it was never taught. Scoring it ``0`` would tie it with ``skip``, the word
    that means "not checked" — so a line about a broken installation would read as a
    line about an empty one. Worse, ``healthy`` is derived from ``summary[FAIL]``
    alone, so the unranked word would walk straight through the fold and the verdict
    would report a healthy system.

    The module's own rule is that calling something healthy is the one answer
    a health check must never give. An unranked word is therefore returned
    unchanged and blocks the verdict: what cannot be interpreted is not
    evidence about the installation, it is evidence about this build.

    The assertions are written against that invariant rather than against one
    particular repair, so they hold whichever way the unknown is ranked.
    """

    def test_an_unrecognised_state_is_never_folded_into_a_known_word(self):
        # "not checked" is a claim about this install that the fold makes from
        # a word it did not recognise. It cannot be right.
        for measured in (doctor.SKIP, doctor.OK, doctor.WARN):
            folded = doctor._worst([UNRANKED, measured])
            self.assertNotIn(
                folded, (doctor.SKIP, doctor.OK, doctor.WARN),
                "unrecognised status %r was folded into the known-benign word "
                "%r beside it" % (UNRANKED, folded))

    def test_an_unrecognised_state_outranks_a_measured_ok(self):
        self.assertEqual(doctor._worst([UNRANKED, doctor.OK]), UNRANKED)

    def test_an_unrecognised_state_outranks_a_measured_warn(self):
        self.assertEqual(doctor._worst([UNRANKED, doctor.WARN]), UNRANKED)

    def test_a_vehicle_the_poller_saw_is_never_reported_as_never_seen(self):
        with mock.patch.object(doctor, "OK", UNRANKED):
            check = doctor._freshness_check([
                {"vin": "NEVER", "last_state_age_seconds": None},
                {"vin": "SEEN", "last_state_age_seconds": 60.0},
            ])
        self.assertNotEqual(check["status"], doctor.SKIP)
        self.assertIn("SEEN", check["detail"])

    def test_an_unrecognised_status_cannot_report_a_healthy_install(self):
        # The fold is only half the harm: `healthy` is computed from the
        # failure count, so an unranked word that survives the fold would still
        # be handed back as a verdict. Ask for it directly.
        path = os.path.join(tempfile.mkdtemp(), "db.sqlite")
        clean = doctor.run_doctor(path)
        self.assertEqual(clean["unranked_statuses"], [])

        with mock.patch.object(doctor, "OK", UNRANKED):
            flagged = doctor.run_doctor(path)

        self.assertEqual(flagged["unranked_statuses"], [UNRANKED])
        self.assertFalse(
            flagged["healthy"],
            "a status this build cannot rank must not be reported as healthy")

    def test_the_unranked_statuses_are_surfaced_for_a_human_to_read(self):
        # Fail-closed is only useful if the reason is visible; a silently
        # non-healthy install is the other half of the same problem.
        path = os.path.join(tempfile.mkdtemp(), "db.sqlite")
        with mock.patch.object(doctor, "OK", UNRANKED):
            report = doctor.run_doctor(path)
        self.assertIn(UNRANKED, [c["status"] for c in report["checks"]])
        self.assertEqual(report["unranked_statuses"], [UNRANKED])

    #: The one check whose emitted status the tests below replace. Swapping a
    #: single line — rather than rebinding ``doctor.OK`` for the whole module,
    #: as the tests above do — leaves the credential and schema checks still
    #: reporting real ``ok`` results. That is what makes :func:`_confirmed_ok`
    #: true in both runs, so the verdict is decided by the unrecognised word
    #: and by nothing else.
    SWAPPED_CHECK = "database_counts"

    def _run_pair(self):
        """Two ``run_doctor`` results that differ in one status word and no other.

        The same freshly-seeded database and the same complete credentials go
        into both runs, so the pair is a controlled comparison: whatever the
        verdicts disagree about, it is the one patched check.
        """
        path = _new_db()
        control = doctor.run_doctor(path, environ=COMPLETE_ENV)
        replacement = doctor._check(
            self.SWAPPED_CHECK, UNRANKED,
            "an outcome this build has no severity for")
        with mock.patch.object(doctor, "_counts_check",
                               return_value=replacement):
            flagged = doctor.run_doctor(path, environ=COMPLETE_ENV)
        return control, flagged

    def test_the_unrecognised_word_is_the_only_change_between_the_two_runs(self):
        # Isolation first: if the two runs also differed in a failure or in
        # whether a check had confirmed the install, the verdict would be
        # decided by that difference and the next test would prove nothing.
        control, flagged = self._run_pair()
        self.assertEqual(len(control["checks"]), len(flagged["checks"]))

        changed = [before["name"]
                   for before, after in zip(control["checks"],
                                            flagged["checks"])
                   if before != after]
        self.assertEqual(changed, [self.SWAPPED_CHECK])
        self.assertEqual(_check(flagged, self.SWAPPED_CHECK)["status"],
                         UNRANKED)

    def test_a_verified_install_with_one_unknown_status_is_not_healthy(self):
        # The defect this guards: `healthy` must not reduce to `summary[FAIL] == 0`,
        # or a status word nobody registered would pass straight through to the
        # verdict. Every other conjunct is asserted true *here*, in the very
        # run under test — no failures, and a check that confirms the
        # installation rather than the host. With both satisfied, only the
        # unranked status can be holding the verdict back.
        control, flagged = self._run_pair()

        for report in (control, flagged):
            self.assertEqual(report["summary"][doctor.FAIL], 0)
            self.assertTrue(
                doctor._confirmed_ok(report["checks"]),
                "this run must still hold an installation-level ok, or the "
                "verdict would be decided by _confirmed_ok instead")

        self.assertEqual(flagged["unranked_statuses"], [UNRANKED])
        self.assertFalse(
            flagged["healthy"],
            "one status this build cannot rank blocks the verdict even though "
            "nothing failed and a real check confirmed the install")

    def test_the_same_run_without_an_unknown_status_stays_healthy(self):
        # The control half of the previous test, kept as its own case: a build
        # that returned False from `healthy` unconditionally would satisfy
        # "an unknown status is never healthy" while reporting every working
        # install as broken.
        control, _ = self._run_pair()
        self.assertEqual(control["unranked_statuses"], [])
        self.assertEqual(_check(control, self.SWAPPED_CHECK)["status"],
                         doctor.OK)
        self.assertTrue(control["healthy"])


class TestNetworkProbe(unittest.TestCase):

    def setUp(self):
        _StubClient.code = 0
        _StubClient.msg = "success"
        _StubClient.data = None

    def _probe(self, code=0, msg="success", data=None):
        _StubClient.code = code
        _StubClient.msg = msg
        _StubClient.data = data
        with mock.patch.object(doctor, "ApiClient", _StubClient):
            return doctor.run_doctor(_missing_db(), environ=COMPLETE_ENV,
                                     probe_network=True)

    def test_the_classifier_is_imported_not_copied(self):
        # A private copy of the envelope rules would drift the moment http.py
        # learns a new code, and the drift would show up as "healthy" installs
        # that cannot collect. The probe must call the function the collector
        # calls.
        self.assertIs(doctor.rejection_for, http.rejection_for)

    def test_every_auth_failure_code_fails_the_probe(self):
        for code in sorted(AUTH_FAILURE_CODES):
            with self.subTest(code=code):
                report = self._probe(code=code)
                check = _check(report, "network_probe")
                self.assertEqual(check["status"], doctor.FAIL)
                self.assertFalse(report["healthy"],
                                 "a code that aborts a collection pass cannot "
                                 "leave the install healthy")

    def test_auth_failure_detail_blames_the_token_not_the_signing(self):
        detail = _check(self._probe(code=40101), "network_probe")["detail"]
        self.assertIn("expired", detail)
        self.assertIn("40101", detail)
        self.assertNotIn("signing work", detail)
        self.assertNotIn("credentials and signing", detail)

    def test_other_business_errors_stay_a_warning(self):
        # BusinessCodeError does not abort a pass, so neither should this.
        report = self._probe(code=50001, msg="no vehicle bound")
        self.assertEqual(_check(report, "network_probe")["status"], doctor.WARN)

    def test_bare_12001101_is_a_warning_not_a_credential_failure(self):
        # 02-凭据获取与生命周期.md §4.4: the exact token-failure signal for
        # 12001101 is unrecorded, so a bare occurrence is not evidence that the
        # credentials were refused.
        check = _check(self._probe(code=12001101, msg=""), "network_probe")
        self.assertEqual(check["status"], doctor.WARN)
        self.assertIn("12001101", check["detail"])
        self.assertNotIn("expired", check["detail"])

    def test_lack_header_12001101_is_a_header_defect_not_a_credential_failure(
            self):
        # The gateway refused the header names before it read the
        # credentials. This fails the probe, because nothing this install sends
        # is accepted until the defect is fixed; blaming the token would not be.
        check = _check(self._probe(
            code=12001101,
            msg="lack header: [XP-CLIENT-TYPE, XP-CLIENT, XP-APPID, XP-NONCE]"),
            "network_probe")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("header", check["detail"])
        self.assertNotIn("expired", check["detail"])

    def test_invalid_xp_client_12001101_is_a_header_defect(self):
        check = _check(self._probe(code=12001101, msg="invalid XP-Client"),
                       "network_probe")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertNotIn("expired", check["detail"])

    def test_probe_status_follows_the_shared_classifier(self):
        # The probe reads an answer the way ApiClient.request does: the
        # exception class http.rejection_for picks decides the status.
        cases = [
            (40101, "token expired", NotAuthenticatedError, doctor.FAIL),
            (12001101, "lack header: [XP-APPID]", ProtocolError, doctor.FAIL),
            (12001101, "invalid XP-Client", ProtocolError, doctor.FAIL),
            (12001101, "", BusinessCodeError, doctor.WARN),
            (50001, "no vehicle bound", BusinessCodeError, doctor.WARN),
        ]
        for code, msg, exc_type, status in cases:
            with self.subTest(code=code, msg=msg):
                response = Response(code=code, msg=msg, data=None, status=200)
                self.assertIs(type(http.rejection_for(response, "p")), exc_type)
                check = _check(self._probe(code=code, msg=msg), "network_probe")
                self.assertEqual(check["status"], status)

    def test_the_real_envelope_shape_fails_the_probe_at_the_header_layer(self):
        # The stub skips envelope parsing, so this test runs the real client and
        # replaces only the socket. The gateway's refusal is {"code":12001101,
        # "desc":"lack header: ..."}: read from "msg" alone the text would be empty
        # and the probe would report a benign business-code warning.
        body = json.dumps({
            "code": 12001101,
            "desc": "lack header: [XP-CLIENT-TYPE, XP-CLIENT, XP-APPID, "
                    "XP-NONCE]",
        }).encode("utf-8")
        with mock.patch.object(http, "_exchange", return_value=(200, body, {})):
            report = doctor.run_doctor(_missing_db(), environ=COMPLETE_ENV,
                                       probe_network=True)
        check = _check(report, "network_probe")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("header layer", check["detail"])
        self.assertFalse(report["healthy"])

    def test_token_header_expired_is_a_credential_refusal(self):
        # "header" alone is not a header defect: this message names an expired
        # token, the unverified candidate signal, so the credentials are blamed.
        check = _check(self._probe(code=12001101, msg="token header expired"),
                       "network_probe")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("credentials", check["detail"])
        self.assertNotIn("header layer", check["detail"])

    def test_a_generic_header_word_is_not_a_header_defect(self):
        check = _check(self._probe(code=12001101,
                                   msg="unexpected header value"),
                       "network_probe")
        self.assertEqual(check["status"], doctor.WARN)

    def test_unhashable_code_is_a_warning_not_a_traceback(self):
        check = _check(self._probe(code=[12001101], msg=""), "network_probe")
        self.assertEqual(check["status"], doctor.WARN)
        self.assertIn("[12001101]", check["detail"])

    def test_success_is_ok(self):
        report = self._probe(code=0, data={"list": []})
        self.assertEqual(_check(report, "network_probe")["status"], doctor.OK)

    def test_a_stringified_auth_code_fails_as_the_integer_does(self):
        # The probe classifies "401" as the integer does. The normalisation
        # lives in http.rejection_for, which the collector shares, so the
        # probe and the collector move together.
        report = self._probe(code="401", msg="unauthorised")
        self.assertEqual(_check(report, "network_probe")["status"], doctor.FAIL)

    def test_probe_is_skipped_unless_asked_for(self):
        report = doctor.run_doctor(_missing_db(), environ=COMPLETE_ENV)
        self.assertEqual(_check(report, "network_probe")["status"], doctor.SKIP)

    def test_app_id_is_not_sent_as_the_android_package_name(self):
        # pn is the package name from AppUtils.getClientInfo; app_id is the
        # XP-Appid header value. Putting one in the other's field signs a
        # fingerprint the server can cross-check.
        self._probe(code=0, data={"list": []})
        profile = _StubClient.seen["device"]
        self.assertIsNotNone(profile)
        self.assertEqual(profile.device_id, "device-1")
        self.assertEqual(profile.package_name, "")

    def test_missing_credentials_skip_the_probe_rather_than_failing(self):
        # Adjudicated semantics: without credentials the network probe is
        # *not attempted* — reporting FAIL would falsely imply a network fault.
        with mock.patch.object(doctor, "ApiClient", _StubClient):
            report = doctor.run_doctor(_missing_db(), environ={},
                                       probe_network=True)
        check = _check(report, "network_probe")
        self.assertEqual(check["status"], "skip")
        self.assertTrue(check["detail"])


class TestHealthy(unittest.TestCase):

    def setUp(self):
        _StubClient.code = 0
        _StubClient.msg = "success"
        _StubClient.data = None

    def test_fresh_install_is_not_healthy(self):
        report = doctor.run_doctor(_missing_db(), environ={})
        self.assertEqual(report["summary"][doctor.FAIL], 0)
        self.assertFalse(
            report["healthy"],
            "2 ok / 3 warn / 0 fail describes a host with nothing installed")

    def test_environment_checks_alone_are_not_evidence(self):
        self.assertFalse(doctor._confirmed_ok([
            {"name": "python", "status": doctor.OK, "detail": ""},
            {"name": "aes_backend", "status": doctor.OK, "detail": ""},
            {"name": "database", "status": doctor.SKIP, "detail": ""},
        ]))

    def test_one_installation_check_is_enough(self):
        self.assertTrue(doctor._confirmed_ok([
            {"name": "python", "status": doctor.OK, "detail": ""},
            {"name": "schema", "status": doctor.OK, "detail": ""},
        ]))

    def test_warnings_alone_never_make_it_unhealthy(self):
        # Otherwise the first week of stale readings teaches an operator to
        # ignore the tool, and the next real failure goes unread.
        self.assertTrue(doctor._confirmed_ok([
            {"name": "schema", "status": doctor.OK, "detail": ""},
            {"name": "collection_freshness", "status": doctor.WARN, "detail": ""},
            {"name": "trip_cursor", "status": doctor.WARN, "detail": ""},
        ]))

    def test_install_that_has_collected_once_stays_healthy(self):
        report = doctor.run_doctor(_new_db(), environ=COMPLETE_ENV)
        self.assertEqual(report["summary"][doctor.FAIL], 0)
        self.assertGreaterEqual(report["summary"][doctor.WARN], 1)
        self.assertTrue(report["healthy"])

    def test_a_failed_check_is_unhealthy_whatever_else_passed(self):
        with mock.patch.object(doctor, "ApiClient", _StubClient):
            _StubClient.code = 40101
            _StubClient.msg = "token expired"
            report = doctor.run_doctor(_new_db(), environ=COMPLETE_ENV,
                                       probe_network=True)
        _StubClient.code = 0
        self.assertTrue(_check(report, "schema")["status"] == doctor.OK)
        self.assertFalse(report["healthy"])


class TestCheckNames(unittest.TestCase):

    def setUp(self):
        _StubClient.code = 0
        _StubClient.msg = "success"
        _StubClient.data = None

    def _names(self, db_path, environ):
        report = doctor.run_doctor(db_path, environ=environ)
        names = [entry["name"] for entry in report["checks"]]
        self.assertEqual(len(names), len(set(names)),
                         "duplicate name in the checks contract: %r" % names)
        return names

    def test_names_are_unique_without_a_database(self):
        self._names(_missing_db(), {})

    def test_names_are_unique_with_a_database(self):
        self._names(_new_db(), COMPLETE_ENV)

    def test_an_opened_file_is_reported_as_schema(self):
        names = self._names(_new_db(), COMPLETE_ENV)
        self.assertIn("schema", names)
        self.assertNotIn("database", names)

    def test_an_unopenable_file_is_still_reported_as_database(self):
        names = self._names(_missing_db(), {})
        self.assertIn("database", names)
        self.assertNotIn("schema", names)

    def test_every_run_reports_the_same_number_of_checks(self):
        without = len(self._names(_missing_db(), {}))
        with_db = len(self._names(_new_db(), COMPLETE_ENV))
        self.assertEqual(without, with_db)


class TestPythonCheck(unittest.TestCase):

    def test_ok_on_the_interpreter_running_the_tests(self):
        check = doctor._python_check()
        self.assertEqual(check["name"], "python")
        self.assertEqual(check["status"], doctor.OK)
        self.assertIn(sys.platform, check["detail"])

    def test_this_package_parses_here(self):
        self.assertEqual(doctor._unparsable_modules(), [])

    def test_sweep_names_a_module_the_interpreter_cannot_parse(self):
        root = Path(tempfile.mkdtemp())
        (root / "good.py").write_text("x = 1\n", encoding="utf-8")
        (root / "bad.py").write_text("def f(:\n", encoding="utf-8")
        with mock.patch.object(doctor, "__file__", str(root / "doctor.py")):
            broken = doctor._unparsable_modules()
        self.assertEqual(broken, ["bad.py (SyntaxError)"])

    def test_sweep_says_nothing_when_the_sources_are_unreadable(self):
        # A frozen or zipped install has no sources to read; that is not a
        # fault, so the sweep must not invent one.
        root = Path(tempfile.mkdtemp()) / "not-a-package"
        with mock.patch.object(doctor, "__file__", str(root / "doctor.py")):
            self.assertIsNone(doctor._unparsable_modules())

    def test_an_unparsable_module_fails_the_check(self):
        root = Path(tempfile.mkdtemp())
        (root / "bad.py").write_text("def f(:\n", encoding="utf-8")
        with mock.patch.object(doctor, "__file__", str(root / "doctor.py")):
            check = doctor._python_check()
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("bad.py", check["detail"])

    def test_old_interpreter_message_matches_what_the_branch_can_mean(self):
        # The message must not say 3.8 "fails at import time rather than here": that
        # makes the branch unreachable by its own account, while the branch is
        # the only thing that can report an unsupported interpreter at all.
        fake = types.SimpleNamespace(version_info=(3, 8, 10), platform="linux")
        with mock.patch.object(doctor, "sys", fake):
            check = doctor._python_check()
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("3.8.10", check["detail"])
        self.assertIn("%d.%d" % doctor.MIN_PYTHON, check["detail"])
        self.assertNotIn("import time rather than here", check["detail"])


class TestCredentialsNeverLeak(unittest.TestCase):

    def test_token_value_never_appears_in_the_report(self):
        env = dict(COMPLETE_ENV, XPENG_ACCESS_TOKEN="super-secret-token",
                   XPENG_REFRESH_TOKEN="super-secret-refresh")
        report = doctor.run_doctor(_new_db(), environ=env)
        blob = repr(report)
        self.assertNotIn("super-secret-token", blob)
        self.assertNotIn("super-secret-refresh", blob)
        # ...but its absence is still reported. access_token is a required
        # field and is not listed at all; the optional ones are listed by
        # presence.
        detail = _check(report, "credentials")["detail"]
        # refresh_token is now a required field: its completeness folds into
        # "complete" instead of a presence line (see test above for the leak
        # assertions — those are the point of this test).
        self.assertIn("uid=set", detail)

    def test_unreadable_credentials_file_fails_without_raising(self):
        path = os.path.join(tempfile.mkdtemp(), "credentials.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        report = doctor.run_doctor(_new_db(), credentials_path=path,
                                   environ={})
        check = _check(report, "credentials")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertFalse(report["healthy"])


class TestReadOnly(unittest.TestCase):

    def test_a_missing_database_is_never_created(self):
        path = _missing_db()
        doctor.run_doctor(path, environ=COMPLETE_ENV)
        self.assertFalse(os.path.exists(path))

    def test_an_existing_database_is_not_rewritten(self):
        path = _new_db()
        before = (os.stat(path).st_size, os.stat(path).st_mtime_ns)
        with open(path, "rb") as handle:
            digest_before = handle.read()
        doctor.run_doctor(path, environ=COMPLETE_ENV)
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), digest_before)
        after = (os.stat(path).st_size, os.stat(path).st_mtime_ns)
        self.assertEqual(before, after)

    def test_a_zero_byte_file_is_reported_and_left_alone(self):
        path = os.path.join(tempfile.mkdtemp(), "stray.db")
        open(path, "wb").close()
        report = doctor.run_doctor(path, environ=COMPLETE_ENV)
        check = _check(report, "database")
        self.assertIn(check["status"], (doctor.WARN, doctor.FAIL))
        self.assertEqual(os.stat(path).st_size, 0)


class TestCredentialObjects(unittest.TestCase):
    """Guards the fields the probe and the credential report depend on."""

    def test_required_fields_are_all_set_by_a_complete_environment(self):
        creds = Credentials()
        doctor.merge_env(creds, COMPLETE_ENV)
        for name in doctor.REQUIRED_CREDENTIAL_FIELDS:
            self.assertTrue(getattr(creds, name), name)

    def test_app_id_and_app_name_are_different_fields(self):
        creds = Credentials()
        doctor.merge_env(creds, dict(COMPLETE_ENV, XPENG_APP_NAME="XPENG"))
        self.assertNotEqual(creds.app_id, creds.app_name)

    def test_doctor_reports_exactly_the_fields_the_gate_refuses(self):
        # One field set: a template in any field the gate checks is reported
        # by doctor under that name and refused by the gate; a clean set passes both.
        complete = {"app_secret": "s", "access_token": "tok",
                    "device_id": "dev", "app_id": "app",
                    "refresh_token": "RT-fixture"}
        for name in CREDENTIAL_FIELDS:
            with self.subTest(field=name):
                creds = Credentials(**{**complete, name: "<%s>" % name})
                self.assertEqual(doctor.placeholder_fields(creds), [name])
                with self.assertRaises(MissingCredentialsError):
                    creds.require_signing_material()
        clean = Credentials(**complete)
        self.assertEqual(doctor.placeholder_fields(clean), [])
        clean.require_signing_material()


class TestBlankAndPoolVerdicts(unittest.TestCase):
    """One predicate, one verdict across doctor, the gate and check."""

    COMPLETE = {"app_secret": "s", "access_token": "tok",
                "device_id": "dev", "app_id": "app",
                "refresh_token": "RT-fixture"}

    def test_whitespace_required_field_is_missing_to_doctor_and_refused_by_gate(self):
        # Whitespace is absent for every consumer, so doctor and the gate must agree
        # on it: doctor must not count it present while the gate refuses it.
        # refresh_token is only mandatory on the envelope path, so that subtest gets a pool.
        for name in doctor.REQUIRED_CREDENTIAL_FIELDS:
            with self.subTest(field=name):
                creds = Credentials(**{**self.COMPLETE, name: "   "})
                if name == "refresh_token":
                    creds._tee_pool = SecretKeyPool.from_json(
                        '{"0":{"index":0,"key":"AAAAAAAAAAAAAAAAAAAAAA=="}}')
                with self.assertRaises(MissingCredentialsError):
                    creds.require_signing_material()
                check = doctor._credential_check(creds, None, None)
                self.assertEqual(check["status"], doctor.WARN)
                self.assertIn("missing " + name, check["detail"])

    def test_whitespace_app_id_reaches_the_report_as_missing(self):
        env = dict(COMPLETE_ENV, XPENG_APP_ID="   ")
        report = doctor.run_doctor(_missing_db(), environ=env)
        check = _check(report, "credentials")
        self.assertEqual(check["status"], doctor.WARN)
        self.assertIn("missing app_id", check["detail"])

    def test_blank_refresh_token_is_missing_because_the_envelope_requires_it(self):
        # Envelope path (pool present): the XP-Authorization envelope refuses a
        # blank refresh_token, so the report must not call the set "complete".
        # Fallback path (no pool): single-pass signing needs no refresh_token.
        pool_literal = "{0:{\"index\":0,\"key\":\"AAAAAAAAAAAAAAAAAAAAAA==\"}}"
        env = {k: v for k, v in COMPLETE_ENV.items()
               if k != "XPENG_REFRESH_TOKEN"}
        env["XPENG_TEE_KEYS_JSON"] = pool_literal
        report = doctor.run_doctor(_missing_db(), environ=env)
        check = _check(report, "credentials")
        self.assertIn("missing refresh_token", check["detail"])
        env["XPENG_REFRESH_TOKEN"] = "   "
        report = doctor.run_doctor(_missing_db(), environ=env)
        check = _check(report, "credentials")
        self.assertIn("missing refresh_token", check["detail"])
        env = {k: v for k, v in COMPLETE_ENV.items()
               if k != "XPENG_REFRESH_TOKEN"}
        report = doctor.run_doctor(_missing_db(), environ=env)
        check = _check(report, "credentials")
        self.assertNotIn("missing refresh_token", check["detail"])

    def test_plain_env_without_a_tee_blob_is_a_pool_warning_not_an_error(self):
        # A filled plain value and no TEE blob yields no pool and no
        # exception; doctor makes the absence observable as WARN.
        env = dict(COMPLETE_ENV, XPENG_TEE_ID="tee-install-1")
        report = doctor.run_doctor(_missing_db(), environ=env)
        self.assertEqual(_check(report, "tee_pool")["status"], doctor.WARN)




class TestPollActivity(unittest.TestCase):
    """A stopped collector must not report itself healthy.

    Snapshot freshness cannot distinguish a parked car from a dead daemon —
    both simply stop producing rows. poll_log records *attempts*, so it can.
    """

    def _seeded(self):
        path = os.path.join(tempfile.mkdtemp(), "poll.db")
        db = Database(path)
        db.upsert_vehicle(Vehicle.from_payload({"vin": "V1",
                                                "vehicleTypeCode": "T"}))
        db.log_poll("/x", True, "V1")
        return path, db

    def test_recent_poll_is_ok(self):
        path, db = self._seeded()
        db.close()
        report = doctor.run_doctor(path, environ=COMPLETE_ENV)
        self.assertEqual(_check(report, "poll_activity")["status"], doctor.OK)
        self.assertTrue(report["healthy"])

    def test_stale_poll_fails_and_makes_the_run_unhealthy(self):
        path, db = self._seeded()
        db._conn.execute("UPDATE poll_log SET observed_at = ?",
                         (time.time() - 5 * 86400,))
        db.close()
        report = doctor.run_doctor(path, environ=COMPLETE_ENV)
        self.assertEqual(_check(report, "poll_activity")["status"],
                         doctor.FAIL)
        self.assertFalse(report["healthy"],
                         "a collector that stopped five days ago is not healthy")

    def test_never_polled_is_a_warning_not_a_failure(self):
        path = os.path.join(tempfile.mkdtemp(), "empty.db")
        Database(path).close()
        report = doctor.run_doctor(path, environ=COMPLETE_ENV)
        self.assertEqual(_check(report, "poll_activity")["status"],
                         doctor.WARN)

    def test_check_names_stay_unique_with_and_without_a_database(self):
        seeded = os.path.join(tempfile.mkdtemp(), "a.db")
        Database(seeded).close()
        missing = os.path.join(tempfile.mkdtemp(), "nope.db")
        for path in (seeded, missing):
            with self.subTest(path=os.path.basename(path)):
                names = [c["name"]
                         for c in doctor.run_doctor(path,
                                                    environ=COMPLETE_ENV)["checks"]]
                self.assertEqual(len(names), len(set(names)), names)

if __name__ == "__main__":
    unittest.main()