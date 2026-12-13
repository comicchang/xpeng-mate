"""Tests for the HTTP transport path in :mod:`xpengmate.http`.

The collector's HTTP contract lives in ``ApiClient.request`` and
``_send_with_retries``, and the collector tests hand it a ``FakeApi`` that
returns canned dicts, so these paths are exercised only here. The decisions
made here decide whether a vehicle account survives a bad network day — how
many times a request is repeated, what is treated as retryable, and when an
authentication failure stops the account instead of hammering the server.

Every test here drives the public ``request()`` with ``http.client``'s connection
classes replaced by a recording fake. The fake captures each request exactly as
the transport wrote it, header names and case included, and answers with the
next scripted outcome; an exception outcome is raised from the connection, as a
socket error would be. On top of that the module installs a process-wide guard
that makes ``socket.socket.connect`` and ``socket.create_connection`` refuse, so
a stub that stopped taking effect fails loudly here instead of quietly talking
to the XPeng API. The one class that opens a socket (``TestWireHeaderCase``)
stands that guard down for its own duration and connects only to a loopback
server it starts itself.
"""

import http.client
import json
import socket
import ssl
import threading
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

# The package guard, reached through the package ``__init__`` rather than
# through this module. ``tests/__init__.py`` installs its hook at *package
# import* — before this file is read — so a reference captured here is the
# hook itself, and comparing ``socket.socket.connect`` against it proves
# nothing. ``_PRE_PATCH_*`` are the interpreter's own functions, captured by
# ``tests/__init__.py`` on the lines *above* where it patches them, and are
# what a guard assertion has to be measured against.
import tests
from tests import (
    _connect as _PACKAGE_GUARD_CONNECT,
    _connect_ex as _PACKAGE_GUARD_CONNECT_EX,
    _REAL_CONNECT as _PRE_PATCH_CONNECT,
    _REAL_CONNECT_EX as _PRE_PATCH_CONNECT_EX,
    NetworkAccessBlocked,
)

from xpengmate.clientinfo import DeviceProfile
from xpengmate.credentials import Credentials
from xpengmate.endpoints import TRIPS_LIST, VEHICLES
from xpengmate.errors import (
    BusinessCodeError,
    MissingCredentialsError,
    NotAuthenticatedError,
    ProtocolError,
    TransportError,
)
from xpengmate.http import AUTH_FAILURE_CODES, ApiClient, Response

_ACCESS_TOKEN = "test-access-token"
#: Refused, non-listening loopback endpoint. Only ever used to prove that the
#: socket guard fires; if it ever connected, the test below fails.
_LOOPBACK = "http://127.0.0.1:9/"


class NetworkAccessDenied(OSError):
    """Raised instead of opening a socket anywhere in this module."""


def _refuse(*args, **kwargs):
    raise NetworkAccessDenied(
        "a transport test attempted a real network connection")


#: ``socket.create_connection`` is deliberately *not* touched by the package
#: guard, so unlike the two references above this one is captured here and is
#: genuinely the interpreter's function — comparing against it means something.
_REAL_CREATE_CONNECTION = socket.create_connection
_GUARDS = []


def setUpModule():
    _GUARDS.append(mock.patch("socket.socket.connect", _refuse))
    _GUARDS.append(mock.patch("socket.create_connection", _refuse))
    for guard in _GUARDS:
        guard.start()


def tearDownModule():
    for guard in reversed(_GUARDS):
        guard.stop()
    _GUARDS.clear()


class _Unreadable:
    """An error page that dies half-written, as a dropped connection does."""

    def read(self, *args):
        raise OSError("peer closed the connection mid-body")


def _http_error(status, payload, headers=None, fp=None):
    """A non-2xx reply. ``fp`` replaces the body with one that fails to read."""
    return FakeResponse(fp if fp is not None else payload, status=status,
                        headers=headers)


class FakeResponse:
    """A scripted reply: a status, headers and a body.

    ``payload`` is bytes, a JSON-serialisable value, or an object whose
    ``read()`` raises, which models a body that dies part-way through.
    """

    def __init__(self, payload, status=200, headers=None):
        if isinstance(payload, bytes) or hasattr(payload, "read"):
            self._body = payload
        else:
            self._body = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = (headers if headers is not None
                        else {"Content-Type": "application/json"})

    def read(self):
        if hasattr(self._body, "read"):
            return self._body.read()
        return self._body


class _WireRequest:
    """One request as the connection received it.

    Offers the accessors the assertions use. Header names are kept exactly as
    ``putheader`` was given them; nothing here title-cases or lower-cases.
    """

    def __init__(self, host, port, context, method, target, headers, body):
        scheme = "https" if context is not None else "http"
        port_part = f":{port}" if port else ""
        self.full_url = f"{scheme}://{host}{port_part}{target}"
        self.data = body
        self._method = method
        self._headers = list(headers)

    def get_method(self):
        return self._method

    def header_items(self):
        return list(self._headers)


class _FakeConnection:
    """Stands in for ``http.client.HTTPConnection`` / ``HTTPSConnection``.

    Records what the transport writes; ``getresponse`` answers with the next
    scripted outcome. Only the methods ``_exchange`` calls are provided.
    """

    def __init__(self, harness, host, port, context):
        self._harness = harness
        self._host = host
        self._port = port
        self._context = context
        self._method = None
        self._target = None
        self._headers = []

    def putrequest(self, method, target, skip_accept_encoding=False):
        self._method = method
        self._target = target

    def putheader(self, name, value):
        self._headers.append((name, value))

    def endheaders(self, message_body=None):
        self._harness.requests.append(_WireRequest(
            self._host, self._port, self._context, self._method,
            self._target, self._headers, message_body))

    def getresponse(self):
        return self._harness._next_outcome()

    def close(self):
        pass


class TransportTestCase(unittest.TestCase):
    """Shared harness: a recording connection stub and a scripted outcome queue.

    Outcomes are queued rather than configured per-test so that "how many
    times was the network touched" is an explicit, assertable fact in every
    test that cares about it.
    """

    #: Overridden per-test where the attempt budget matters.
    max_attempts = 4

    def setUp(self):
        self.outcomes = []
        self.requests = []
        self.calls = []
        self.slept = []
        # Every network attempt opens one connection. The attribute is named
        # ``urlopen`` after the call it stands in for; what it counts is connections.
        self.urlopen = mock.Mock(side_effect=self._connect)
        for name in ("HTTPConnection", "HTTPSConnection"):
            patcher = mock.patch.object(http.client, name, self.urlopen)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        # No test may quietly disarm the socket guard, and no test may finish
        # with the guard unmade: either would let the next run reach the API.
        # Measured against ``_PRE_PATCH_*`` — the interpreter's own functions,
        # captured before ``tests/__init__.py`` patched them. Comparing against
        # a reference taken at this module's import time would compare the
        # guard with itself and pass even with the guard deleted.
        self.assertIsNot(socket.socket.connect, _PRE_PATCH_CONNECT)
        self.assertIsNot(socket.socket.connect_ex, _PRE_PATCH_CONNECT_EX)
        self.assertIsNot(socket.create_connection, _REAL_CREATE_CONNECTION)

    # -- harness ----------------------------------------------------------

    def _connect(self, host, port=None, timeout=None, context=None):
        self.calls.append({"timeout": timeout, "context": context})
        return _FakeConnection(self, host, port, context)

    def _next_outcome(self):
        if not self.outcomes:
            raise AssertionError(
                "the network was touched more times than the test scripted")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _reset(self):
        """Clear per-subTest state; bound methods keep pointing at these."""
        self.outcomes.clear()
        self.requests.clear()
        self.calls.clear()
        self.slept.clear()
        self.urlopen.reset_mock()

    def enqueue(self, *outcomes):
        self.outcomes.extend(outcomes)

    def client(self, creds_overrides=None, **api_overrides):
        # `app_secret` is a throwaway constant: HMAC-SHA256 runs for real so
        # the header the server would see is the header we assert on, but no
        # recovered production key is involved.
        creds = Credentials(
            access_token=_ACCESS_TOKEN,
            refresh_token="test-refresh-token",
            uid="10001",
            vin="LXTESTVIN00000001",
            app_id="xp_xmart_ios",
            app_secret="TESTSECRET",
            device_id="dev-abc",
        )
        for key, value in (creds_overrides or {}).items():
            setattr(creds, key, value)
        kwargs = dict(
            device=DeviceProfile(device_id="dev-abc", app_version="5.22.0"),
            clock=lambda: 1_700_000_000_000,
            sleeper=self.slept.append,
            max_attempts=self.max_attempts,
        )
        kwargs.update(api_overrides)
        return ApiClient(creds, **kwargs)

    def headers_of(self, request):
        """Case-insensitive view of the headers written to the connection.

        Only for assertions where the name is not the point. Anything that pins
        a header's name reads ``request.header_items()`` directly, because the
        gateway is case-sensitive (see ``TestWireHeaderCase``).
        """
        return {k.lower(): v for k, v in request.header_items()}


class TestNoRealNetwork(TransportTestCase):
    """Requests made here must leave through the stub and nowhere else."""

    def test_requests_leave_through_the_stub(self):
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(len(self.requests), 1)


class TestNetworkGuardIsArmed(unittest.TestCase):
    """The *package* guard — deliberately outside this module's own stubs.

    Two guards are live when this file runs. :func:`setUpModule` replaces
    ``socket.socket.connect`` with :func:`_refuse` so a transport stub that
    stopped taking effect fails loudly here; ``tests/__init__.py`` replaced the
    same attribute with its own hook at *package import*, before this file was
    ever read. A reference captured at this module's import time is therefore
    the package hook itself, and ``assertIsNot(socket.socket.connect, <that>)``
    would compare the guard with itself and pass even with the patch removed.

    So this class suspends the module stubs for the duration of each test and
    measures against ``_PRE_PATCH_*`` — the interpreter's own functions, which
    ``tests/__init__.py`` captured on the lines *above* the ones that patch
    them — and then lets a real connection attempt demonstrate the refusal.
    """

    def setUp(self):
        for guard in _GUARDS:
            guard.stop()
        self.addCleanup(self._resume_stubs)

    @staticmethod
    def _resume_stubs():
        for guard in _GUARDS:
            guard.start()

    def test_the_package_guard_replaced_the_interpreter_functions(self):
        # The references are the interpreter's own, not a second copy of the
        # hook: an untouched ``socket.socket.connect`` is the C type's method
        # descriptor, while the hook is an ordinary Python function that
        # renames itself to ``connect`` to look the part.
        self.assertIs(type(_PRE_PATCH_CONNECT), types.MethodDescriptorType)
        self.assertIs(type(_PRE_PATCH_CONNECT_EX), types.MethodDescriptorType)
        self.assertIs(type(_PACKAGE_GUARD_CONNECT), types.FunctionType)
        self.assertIs(type(_PACKAGE_GUARD_CONNECT_EX), types.FunctionType)
        # And the installed attribute really is that hook and not the
        # interpreter's function. Delete the patch and these go red.
        self.assertIsNot(socket.socket.connect, _PRE_PATCH_CONNECT)
        self.assertIsNot(socket.socket.connect_ex, _PRE_PATCH_CONNECT_EX)

    def _open_without_stranding_a_socket(self):
        """``urlopen`` to a guarded address, closing the socket it strands.

        ``socket.create_connection`` closes the socket it just built only when
        ``connect`` fails with an ``OSError``. The package guard raises
        ``RuntimeError`` on purpose — an ``OSError`` here is exactly what would
        make ``http.py`` retry a request the suite meant to stop — so the
        socket stdlib was holding is left to the collector, and an unclosed
        socket is a ResourceWarning this suite exists not to emit. Track what
        was built and close it, rather than filtering the warning at GC time.
        """
        stranded = []
        opened = socket.socket

        def _tracked(*args, **kwargs):
            sock = opened(*args, **kwargs)
            stranded.append(sock)
            return sock

        with mock.patch.object(socket, "socket", _tracked):
            try:
                urllib.request.urlopen(_LOOPBACK, timeout=1)
            finally:
                for sock in stranded:
                    sock.close()

    def test_a_real_open_would_fail_at_the_socket_layer(self):
        # Proof the guard is armed rather than merely installed: the refusal
        # must come from the *package* hook — not from this module's
        # ``_refuse`` stub, which is suspended here, and not from a refused
        # connection to a port that happens to be closed. A mistyped patch
        # target would otherwise leave the suite with real network access and
        # no failing test. ``NetworkAccessBlocked`` is a ``RuntimeError``, so
        # urllib cannot fold it into a ``URLError``; it arrives unchanged.
        with self.assertRaises(NetworkAccessBlocked) as caught:
            self._open_without_stranding_a_socket()
        self.assertNotIsInstance(caught.exception, NetworkAccessDenied)
        self.assertNotIsInstance(caught.exception, urllib.error.URLError)
        # The refusal names the target and the way out, so a run that trips it
        # says which address it was about to reach.
        self.assertIn("socket.connect()", str(caught.exception))
        self.assertIn("port 9", str(caught.exception))
        self.assertIn("ALLOW_NETWORK", str(caught.exception))

    def test_connect_ex_is_refused_rather_than_reported_as_offline(self):
        # ``connect_ex`` reports failure by *returning* an errno. Returning one
        # here would let the caller carry on believing it was merely offline,
        # and the request would still have been attempted.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        with self.assertRaises(NetworkAccessBlocked) as caught:
            sock.connect_ex(("127.0.0.1", 9))
        self.assertIn("socket.connect_ex()", str(caught.exception))
        self.assertIn("port 9", str(caught.exception))

    def test_create_connection_is_not_covered_by_the_package_guard(self):
        # The seam of the suspension: with the module stubs taken down,
        # ``socket.create_connection`` is back to the interpreter's function,
        # because nothing in ``tests/__init__.py`` ever patched it. That is
        # why the loopback attempt above reaches the *socket* hook rather than
        # being stopped one layer up, and it is the reference the module-level
        # capture is compared against.
        self.assertIs(socket.create_connection,
                      _REAL_CREATE_CONNECTION)


class TestHappyPath(TransportTestCase):
    """``request()`` returns the envelope's ``data`` — that is the whole job.

    Every collector method is written against that return value, so a change
    to how it is unwrapped would surface as "every poller returns nothing"
    rather than as a failing test.
    """

    def test_post_returns_envelope_data(self):
        payload = {"vinList": [{"vin": "LXTESTVIN00000001",
                                "vehicleTypeCode": "A01"}]}
        self.enqueue(FakeResponse({"code": 200, "msg": "success",
                                   "data": payload}))
        data = self.client().request(VEHICLES, body={"accessToken": _ACCESS_TOKEN})
        self.assertEqual(data, payload)

    def test_post_puts_the_json_body_on_the_request(self):
        # The body bytes are what the signer hashed, so a transport that
        # re-serialised them would send a body the signature does not cover.
        self.enqueue(FakeResponse({"code": 200, "data": {}}))
        self.client().request(VEHICLES, body={"vin": "LXTESTVIN00000001"})
        sent = self.requests[-1]
        self.assertEqual(sent.data, b'{"vin":"LXTESTVIN00000001"}')
        self.assertEqual(sent.get_method(), "POST")
        self.assertNotIn("?", sent.full_url)

    def test_get_sends_no_body_and_urlencodes_the_query(self):
        self.enqueue(FakeResponse({"code": 0, "data": {"list": []}}))
        data = self.client().request(TRIPS_LIST,
                                     query={"vin": "V1", "startTs": 10})
        sent = self.requests[-1]
        self.assertEqual(data, {"list": []})
        self.assertIsNone(sent.data)
        self.assertEqual(sent.get_method(), "GET")
        self.assertIn("?vin=V1&startTs=10", sent.full_url)
        self.assertNotIn("Content-type", self.headers_of(sent))

    def test_none_query_values_are_dropped(self):
        # A literal `None` in the query string changes the canonical signing
        # string; the server then rejects a signature that was correct for the
        # request we meant to send.
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client().request(TRIPS_LIST, query={"vin": "V1", "endTs": None})
        url = self.requests[-1].full_url
        self.assertNotIn("endTs", url)
        self.assertTrue(url.endswith("?vin=V1"))

    def test_query_that_cleans_to_empty_adds_no_separator(self):
        # A bare trailing "?" is a different URL to sign than one without it.
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        client = self.client()
        client.request(TRIPS_LIST, query={"vin": None})
        self.assertEqual(self.requests[-1].full_url,
                         TRIPS_LIST.url(client.base_url))

    def test_unrelated_params_argument_is_dropped(self):
        # `params` is accepted for call-site compatibility but is not a field
        # any endpoint declares; forwarding it would silently sign a URL the
        # server never asked for.
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        client = self.client()
        client.request(TRIPS_LIST, query={"vin": "V1"}, params={"stray": "x"})
        self.assertTrue(self.requests[-1].full_url.endswith("?vin=V1"))

    def test_timeout_and_tls_context_reach_urlopen(self):
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client(timeout=7.5).request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.calls[-1]["timeout"], 7.5)
        self.assertIsInstance(self.calls[-1]["context"], ssl.SSLContext)

    def test_tls_verification_is_never_disabled(self):
        # The account being polled is a real person's vehicle account. If the
        # context is ever built with check_hostname off, credentials and
        # telemetry leak to whoever answers on that path, silently.
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client().request(TRIPS_LIST, query={"vin": "V1"})
        context = self.calls[-1]["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)


class TestEnvelopeParsing(TransportTestCase):
    """What the server sends back, and what we do with it.

    Every one of these shapes has been observed from a gateway or a proxy
    rather than from the API itself; mistaking one for a vehicle answer would
    either write nonsense into the database or pause a working account.
    """

    def _get(self, response):
        self.enqueue(response)
        return self.client().request(TRIPS_LIST, query={"vin": "V1"})

    def test_non_json_body_is_a_protocol_error(self):
        # Captive portals and WAFs answer HTML on the same URL.
        with self.assertRaises(ProtocolError) as caught:
            self._get(FakeResponse(b"<html>gateway</html>"))
        self.assertIn("non-JSON", str(caught.exception))

    def test_blank_body_is_a_protocol_error(self):
        # `_parse_envelope` strips first, so whitespace-only counts as empty.
        with self.assertRaises(ProtocolError) as caught:
            self._get(FakeResponse(b"   \n\t "))
        self.assertIn("empty body", str(caught.exception))

    def test_json_array_is_a_protocol_error(self):
        # A JSON array is a valid document but not an envelope; treating it as
        # success would hand the collector a list where it expects fields.
        with self.assertRaises(ProtocolError) as caught:
            self._get(FakeResponse(b'[{"vin": "V1"}]'))
        self.assertIn("expected an object", str(caught.exception))

    def test_success_without_data_is_a_protocol_error_when_data_expected(self):
        # Pollers index straight into the payload, so "success with no data"
        # would raise a KeyError deep in the collector instead of naming the
        # endpoint that misbehaved.
        with self.assertRaises(ProtocolError) as caught:
            self._get(FakeResponse({"code": 200, "msg": "ok"}))
        self.assertIn("no data field", str(caught.exception))

    def test_success_without_data_is_allowed_when_data_not_expected(self):
        # Endpoints registered for their side effect rather than their
        # payload carry no `data`; demanding one makes them unusable.
        self.enqueue(FakeResponse({"code": 200, "msg": "ok"}))
        self.assertIsNone(self.client().request(TRIPS_LIST,
                                                query={"vin": "V1"},
                                                expect_data=False))
        self.assertEqual(self.urlopen.call_count, 1)

    def test_absent_code_falls_back_to_the_http_status(self):
        # Some endpoints answer with only `data`. Treating the missing code as
        # failure would retire a working poll; treating a 404 as success would
        # archive an error page as a trip.
        self.assertEqual(
            self._get(FakeResponse({"msg": "ok", "data": {"total": 3}},
                                   status=200)),
            {"total": 3})
        self._reset()
        self.enqueue(_http_error(404, {"msg": "vehicle not found"}))
        with self.assertRaises(BusinessCodeError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(caught.exception.msg, "vehicle not found")

    def test_ret_result_and_message_aliases_are_accepted(self):
        self.assertEqual(
            self._get(FakeResponse({"ret": "0", "result": {"n": 1},
                                    "message": "fine"})),
            {"n": 1})


class TestBusinessCodeFailure(TransportTestCase):
    """A business rejection is an answer, not a fault.

    The request was well-formed and understood; repeating it cannot change the
    reply, so every retry budget spent here is an extra request against a
    rate-limited account.
    """

    def test_failure_carries_the_server_code_and_message(self):
        # The server's own words are the only useful diagnostic here, and they
        # are lost the moment we paraphrase them into "request failed".
        self.enqueue(FakeResponse({"code": 300, "msg": "缺少参数",
                                   "data": None}))
        with self.assertRaises(BusinessCodeError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(caught.exception.code, 300)
        self.assertEqual(caught.exception.msg, "缺少参数")
        self.assertEqual(caught.exception.endpoint, TRIPS_LIST.path)
        self.assertIn("缺少参数", str(caught.exception))

    def test_failure_is_not_retried(self):
        self.enqueue(FakeResponse({"code": 300, "msg": "缺少参数"}))
        with self.assertRaises(BusinessCodeError):
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.slept, [])


class TestAuthFailureIsTerminal(TransportTestCase):
    """An authentication failure must stop the account, not retry it.

    ``NotAuthenticatedError`` subclasses ``TransportError``, so the explicit
    re-raise in ``_send_with_retries`` is the only thing standing between an
    expired token and four requests to the auth endpoint — which is precisely
    the pattern that gets an owner's API access flagged as abuse.
    """

    def test_auth_failure_codes_are_not_retried(self):
        for code in sorted(AUTH_FAILURE_CODES):
            with self.subTest(code=code):
                self._reset()
                self.enqueue(FakeResponse({"code": code, "msg": "token expired",
                                           "data": None}))
                with self.assertRaises(NotAuthenticatedError) as caught:
                    self.client().request(TRIPS_LIST, query={"vin": "V1"})
                self.assertIn(str(code), str(caught.exception))
                self.assertEqual(self.urlopen.call_count, 1)
                self.assertEqual(self.slept, [])

    def test_http_401_is_not_authenticated_and_not_retried(self):
        # The body is a *successful* envelope on purpose: the transport status
        # has to win. Trusting the body here would downgrade a rejected token
        # into data, and the collector would write "no trips today" forever.
        self.enqueue(_http_error(401, {"code": 200, "msg": "ok",
                                       "data": {"list": []}}))
        with self.assertRaises(NotAuthenticatedError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertIn("401", str(caught.exception))
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.slept, [])

    def test_http_403_is_not_authenticated_and_not_retried(self):
        self.enqueue(_http_error(403, {"code": 200, "msg": "ok", "data": {}}))
        with self.assertRaises(NotAuthenticatedError):
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.slept, [])

    def test_a_permanent_http_status_is_not_retried(self):
        # 404 is not in RETRYABLE_STATUS, so its body is parsed as an envelope
        # and reported once. Repeating it cannot make the vehicle appear, and
        # a retry storm on a permanently missing resource is what trips the
        # abuse detector.
        self.enqueue(_http_error(404, {"code": 404, "msg": "no such vehicle"},
                                 headers=None))
        with self.assertRaises(BusinessCodeError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.slept, [])


class TestRetryPolicy(TransportTestCase):
    """Retry only what retrying can fix, and only the promised number of times."""

    max_attempts = 4

    def test_connection_error_is_retried_exactly_max_attempts_times(self):
        # The budget is the whole safety story against rate limiting: an
        # unbounded or off-by-one loop turns one flaky poll into a burst.
        for _ in range(self.max_attempts):
            self.enqueue(OSError("connection reset"))
        with self.assertRaises(TransportError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.urlopen.call_count, self.max_attempts)
        self.assertEqual(len(self.slept), self.max_attempts - 1,
                         "no backoff after the final attempt — nothing follows it")
        self.assertIn(f"failed after {self.max_attempts} attempts",
                      str(caught.exception))

    def test_backoff_delays_grow_between_attempts(self):
        # A constant delay keeps a fleet of vehicles polling on the same
        # schedule synchronised, and reproduces the burst that caused the
        # limiting in the first place.
        for _ in range(self.max_attempts):
            self.enqueue(OSError("connection reset"))
        with mock.patch("xpengmate.http.random.uniform",
                        side_effect=lambda low, high: high):
            with self.assertRaises(TransportError):
                self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.slept, [1.0, 2.0, 4.0])

    def test_backoff_state_resets_between_requests(self):
        # The attempt counter lives on the client, the reset does not. Without
        # the reset, an account that failed four times starts its next four
        # retries at the 16-second ceiling, so a bad afternoon turns into
        # multi-minute stalls on every poll that follows.
        client = self.client()
        first = self._fail_out(client)
        second = self._fail_out(client)
        self.assertEqual(first, [1.0, 2.0, 4.0])
        self.assertEqual(second, [1.0, 2.0, 4.0])

    def _fail_out(self, client):
        """Drive one request to exhaustion with jitter pinned to the ceiling."""
        delays = []
        client._sleep = delays.append
        self._reset()
        for _ in range(self.max_attempts):
            self.enqueue(OSError("connection reset"))
        with mock.patch("xpengmate.http.random.uniform",
                        side_effect=lambda low, high: high):
            with self.assertRaises(TransportError):
                client.request(TRIPS_LIST, query={"vin": "V1"})
        return delays

    def test_a_transient_fault_recovers_on_the_next_attempt(self):
        self.enqueue(OSError("connection reset"),
                     FakeResponse({"code": 0, "data": {"n": 7}}))
        data = self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(data, {"n": 7})
        self.assertEqual(self.urlopen.call_count, 2)
        self.assertEqual(len(self.slept), 1)

    def test_timeout_is_classified_as_a_transport_error(self):
        # A read timeout is indistinguishable from a dropped connection as far
        # as retry is concerned; letting it escape as a bare TimeoutError would
        # skip the backoff and crash the daemon.
        self.max_attempts = 1
        self.enqueue(TimeoutError("timed out"))
        with self.assertRaises(TransportError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertIn("timed out", str(caught.exception))
        self.assertEqual(self.urlopen.call_count, 1)

    def test_os_error_is_classified_as_a_transport_error(self):
        self.max_attempts = 1
        self.enqueue(OSError("no route to host"))
        with self.assertRaises(TransportError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertIn("no route to host", str(caught.exception))
        self.assertEqual(self.urlopen.call_count, 1)

    def test_a_raw_transport_error_from_send_once_is_still_retried(self):
        # `_send_once` normally translates socket faults itself. The retry loop
        # also catches a raw TransportError directly, so a future simplification
        # of `_send_once` cannot quietly turn a retryable fault into a hard stop.
        client = self.client()
        with mock.patch.object(client, "_send_once",
                               side_effect=TransportError("boom")) as send:
            with self.assertRaises(TransportError):
                client._send_with_retries("GET", _LOOPBACK, None, dict)
        self.assertEqual(send.call_count, self.max_attempts)

    def test_send_once_translates_a_socket_error_before_it_escapes(self):
        # The retry loop would catch a raw OSError too, but one reaching the
        # caller is classified as "the server said no" instead of "the network
        # failed", which sends the operator looking in the wrong place.
        self.enqueue(OSError("name resolution failed"))
        client = self.client()
        with self.assertRaises(TransportError) as caught:
            client._send_once("GET", _LOOPBACK, None, {})
        self.assertIn("name resolution failed", str(caught.exception))
        self.assertEqual(self.urlopen.call_count, 1)

    def test_max_attempts_is_floored_at_one(self):
        # A zero budget would otherwise make the loop body unreachable and the
        # error message claim "failed after 0 attempts".
        self.assertEqual(self.client(max_attempts=0).max_attempts, 1)

    def test_each_attempt_is_signed_freshly(self):
        # Replaying a byte-identical signed request is a replay: XP-Nonce,
        # the XP-Client timestamp and the signature over them must all move
        # between attempts, or the second try is indistinguishable from an
        # attacker's copy.
        self.enqueue(OSError("connection reset"),
                     FakeResponse({"code": 0, "data": {}}))
        self.client().request(TRIPS_LIST, query={"vin": "V1"})
        first, second = (self.headers_of(r) for r in self.requests)
        self.assertNotEqual(first["xp-nonce"], second["xp-nonce"])
        self.assertNotEqual(first["xp-signature"], second["xp-signature"])

    def test_a_retryable_http_status_is_retried(self):
        # 5xx and 429 are transient by contract. If they reached the caller
        # as a hard failure, one unlucky gateway moment would look identical
        # to a permanently dead endpoint and stop the poller for good.
        for _ in range(self.max_attempts):
            self.enqueue(_http_error(503, {"code": 503, "msg": "unavailable"}))
        with self.assertRaises(TransportError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.urlopen.call_count, self.max_attempts)
        self.assertIn("HTTP 503", str(caught.exception))

    def test_retry_after_is_surfaced_in_the_error(self):
        # The gateway told us how long to wait; dropping that number leaves
        # the operator guessing at the only piece of information available.
        self.max_attempts = 1
        self.enqueue(_http_error(429, b"", headers={"Retry-After": "30"}))
        with self.assertRaises(TransportError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertIn("Retry-After: 30", str(caught.exception))
        self.assertEqual(self.urlopen.call_count, 1)

    def test_an_unreadable_error_body_still_reports_cleanly(self):
        # The connection can die with the error page half-written. Reading it
        # must not raise out of the retry loop and masquerade as a fault.
        self.max_attempts = 1
        self.enqueue(_http_error(500, b"", fp=_Unreadable()))
        with self.assertRaises(TransportError) as caught:
            self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertIn("peer closed", str(caught.exception))


class TestHeadersOnTheWire(TransportTestCase):
    """The headers the server actually receives, assembled by ``request()``.

    Header assembly is covered in isolation; these tests check that the
    assembled set is the set that leaves the process. Losing one — the
    signature above all — means every request is rejected with no local
    indication why.
    """

    def test_signed_headers_reach_the_wire(self):
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client().request(VEHICLES, body={"vin": "LXTESTVIN00000001"})
        # Indexed by exact name: a KeyError here is itself the failure, since
        # the gateway would reject a request whose names differ in case.
        wire = dict(self.requests[-1].header_items())
        self.assertEqual(len(wire["XP-Signature"]), 64)
        self.assertEqual(wire["Authorization"], f"Bearer {_ACCESS_TOKEN}")
        self.assertEqual(wire["Content-Type"],
                         "application/json; charset=utf-8")
        self.assertEqual(wire["XP-Appid"], "xp_xmart_ios")
        self.assertTrue(wire["XP-Nonce"].startswith("1700000000000"))

    def test_get_request_carries_no_content_type(self):
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client().request(TRIPS_LIST, query={"vin": "V1"})
        self.assertNotIn("content-type", self.headers_of(self.requests[-1]))

    def test_extra_headers_are_sent(self):
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        self.client().request(TRIPS_LIST, query={"vin": "V1"},
                              extra_headers={"X-Trace": "t-1"})
        self.assertEqual(self.headers_of(self.requests[-1])["x-trace"], "t-1")

    def test_an_xp_extra_header_is_signed_not_merely_appended(self):
        # `XP-*` headers enter the MAC. One attached after signing leaves a
        # valid-looking signature over a request the server never agreed to,
        # and the rejection arrives with no hint that a header caused it.
        url = TRIPS_LIST.url(self.client().base_url) + "?vin=V1"
        with_extra = self.client().build_headers("GET", url, None,
                                                 {"XP-Trace-Id": "abc"})
        without = self.client().build_headers("GET", url, None)
        self.assertNotEqual(with_extra["XP-Signature"], without["XP-Signature"])
        self.assertEqual(with_extra["XP-Trace-Id"], "abc")


class TestRequestPreconditions(TransportTestCase):
    def test_unusable_credentials_fail_before_any_request(self):
        # An unsigned request would be rejected anyway; failing locally turns a
        # confusing rejection into a precise configuration error, and keeps an
        # unsigned request off the wire entirely.
        with self.assertRaises(MissingCredentialsError):
            self.client(creds_overrides={"app_secret": ""}).request(
                TRIPS_LIST, query={"vin": "V1"})
        self.assertEqual(self.urlopen.call_count, 0)


class TestLastRequestSnapshot(TransportTestCase):
    def test_snapshot_redacts_every_credential(self):
        # This snapshot is what gets pasted into a bug report. A token or a
        # signature surviving into a shared log is an account compromise, so
        # the redaction itself is the behaviour under test.
        self.enqueue(FakeResponse({"code": 0, "data": {}}))
        client = self.client()
        client.request(VEHICLES, body={"vin": "LXTESTVIN00000001"})
        snapshot = client.last_request()
        self.assertEqual(snapshot["method"], "POST")
        self.assertEqual(snapshot["body"], '{"vin":"LXTESTVIN00000001"}')
        headers = snapshot["headers"]
        self.assertEqual(headers["Authorization"],
                         {"present": True, "len": len(f"Bearer {_ACCESS_TOKEN}")})
        self.assertEqual(headers["XP-Signature"]["present"], True)
        self.assertEqual(headers["XP-Appid"], "xp_xmart_ios")
        self.assertNotIn(_ACCESS_TOKEN, json.dumps(snapshot))


class TestResponseOk(unittest.TestCase):
    def test_only_documented_success_codes_count_as_ok(self):
        # `request()` branches entirely on this predicate, so a widening or
        # narrowing of it silently changes what the collector stores.
        for code in (0, 200, "0", "200"):
            with self.subTest(code=code):
                self.assertTrue(
                    Response(code=code, msg="", data=None, status=200).ok)
        for code in (1, 300, 401, "2001", None):
            with self.subTest(code=code):
                self.assertFalse(
                    Response(code=code, msg="", data=None, status=200).ok)


class TestRetriesResign(TransportTestCase):
    """Each retry must be a genuinely new request, not a replay.

    A byte-identical resend carries the same XP-Nonce, the same XP-Client
    timestamp and therefore the same signature — indistinguishable from a
    replay to any server that de-duplicates, which is the opposite of what a
    retry is for.
    """

    def test_each_attempt_gets_a_fresh_nonce_and_signature(self):
        seen = []

        def refuse(method, url, headers, body, timeout, context):
            seen.append(dict(headers))
            raise TransportError("connection refused")
        # A clock that advances on every read. With the wall clock, three
        # retries with no backoff land inside the same millisecond and the
        # fingerprint's embedded timestamp cannot move — which would make an
        # assertion about it vacuous rather than wrong.
        ticks = iter(range(1_700_000_000_000, 1_700_000_000_100, 10))
        client = ApiClient(
            Credentials(access_token=_ACCESS_TOKEN, refresh_token="r", uid="1",
                        app_id="xp_xmart_ios", app_secret="TESTSECRET",
                        device_id="d"),
            device=DeviceProfile(device_id="d"),
            sleeper=lambda s: None, max_attempts=3,
            clock=lambda: next(ticks))
        with mock.patch("xpengmate.http._exchange", refuse):
            with self.assertRaises(TransportError):
                client.request(VEHICLES, body={})
        self.assertEqual(len(seen), 3)
        nonces = [h["XP-Nonce"] for h in seen]
        self.assertEqual(len(set(nonces)), 3, f"nonce repeated: {nonces}")
        self.assertEqual(len({h["XP-Signature"] for h in seen}), 3)
        self.assertEqual(len({h["XP-Client"] for h in seen}), 3)


class TestExtraHeadersWin(TransportTestCase):
    def test_caller_supplied_content_type_is_not_silently_dropped(self):
        # A merge that lets the defaults overwrite the caller's value would
        # discard an explicit request with no error at all.
        headers = self.client().build_headers(
            "POST", "https://example.invalid/p", b"{}",
            {"Content-Type": "application/vnd.custom"})
        self.assertEqual(headers["Content-Type"], "application/vnd.custom")

    def test_default_content_type_applies_without_an_override(self):
        headers = self.client().build_headers(
            "POST", "https://example.invalid/p", b"{}")
        self.assertEqual(headers["Content-Type"],
                         "application/json; charset=utf-8")


class TestAbsentBusinessCode(TransportTestCase):
    def test_body_without_an_envelope_is_not_reported_as_success(self):
        # The HTTP status must not stand in for a missing code: a
        # {"error": ...} body on a 200 would otherwise read as a success, and
        # its error text would claim "code=200".
        self.enqueue(FakeResponse({"error": "quota exceeded"}))
        client = self.client()
        with self.assertRaises(ProtocolError) as ctx:
            client.request(VEHICLES, body={})
        self.assertIn("no envelope", str(ctx.exception))
        self.assertNotIn("code=200", str(ctx.exception))


_OK_BODY = b'{"code":0,"msg":"success","data":{}}'
_OK_REPLY = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
             b"Content-Length: " + str(len(_OK_BODY)).encode("ascii") + b"\r\n"
             b"Connection: close\r\n\r\n" + _OK_BODY)


class _RawServer:
    """A loopback HTTP server that keeps one request's raw bytes and answers once.

    ``received`` is the request exactly as it arrived on the socket, header
    names and all, which is what the gateway would have seen.
    """

    def __init__(self, reply):
        self._reply = reply
        self.received = b""
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self._listener.settimeout(10)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def finish(self):
        self._thread.join(10)
        self._listener.close()

    def _serve(self):
        try:
            conn, _ = self._listener.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n")[1:]:
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"content-length":
                    length = int(value.strip())
            while len(rest) < length:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                rest += chunk
            self.received = head + b"\r\n\r\n" + rest
            conn.sendall(self._reply)


class TestWireHeaderCase(unittest.TestCase):
    """Header names reach the gateway exactly as written, over a real socket.

    The gateway matches names case-sensitively. ``urllib`` title-cases every
    name on its way out (``XP-Appid`` becomes ``Xp-Appid``), and the gateway
    answers ``lack header`` although every value is present. The recording
    harness never serialises a request, so it cannot show that; this class
    does. A loopback server keeps the raw bytes ``http.client`` writes.

    The package guard refuses every connection. This class stands it down for
    its own duration through ``ALLOW_NETWORK``, the documented escape hatch for
    a test that must drive a real loopback socket, and restores it afterwards.
    """

    #: Names a signed request must carry, spelled exactly as the gateway expects.
    EXPECTED_NAMES = ("XP-Appid", "XP-Client-Type", "XP-Client-Encoding",
                      "XP-Encryption-Type", "XP-Brand", "XP-Uid",
                      "XP-Tee-Version", "XP-Client", "XP-Nonce",
                      "XP-Signature", "XP-Authorization", "Authorization",
                      "User-Agent")

    def setUp(self):
        for guard in _GUARDS:
            guard.stop()
        self.addCleanup(self._resume_guards)
        was_allowed = tests.ALLOW_NETWORK
        tests.ALLOW_NETWORK = True
        self.addCleanup(setattr, tests, "ALLOW_NETWORK", was_allowed)

    @staticmethod
    def _resume_guards():
        for guard in _GUARDS:
            guard.start()

    def test_header_names_are_written_exactly_as_given(self):
        server = _RawServer(_OK_REPLY)
        server.start()
        self.addCleanup(server.finish)
        client = ApiClient(
            Credentials(access_token=_ACCESS_TOKEN, refresh_token="test-refresh",
                        uid="10001", app_name="XPENG", app_id="xp_xmart_ios",
                        app_secret="TESTSECRET", device_id="dev-abc"),
            device=DeviceProfile(device_id="dev-abc", app_version="5.22.0"),
            base_url=f"http://127.0.0.1:{server.port}",
            timeout=5, max_attempts=1,
            sleeper=lambda seconds: None,
            clock=lambda: 1_700_000_000_000)
        # The XP-Authorization envelope needs a device key pool, which is not
        # what this test is about. A fixed value stands in for it: the header
        # must still arrive under its exact name.
        with mock.patch.object(ApiClient, "_authorization_builder",
                               lambda self: (lambda signature: "envelope")):
            data = client.request(VEHICLES, body={"vin": "LXTESTVIN00000001"})
        server.finish()
        self.assertEqual(data, {})
        head, _, body = server.received.partition(b"\r\n\r\n")
        lines = head.decode("ascii").split("\r\n")
        self.assertTrue(lines[0].startswith("POST "), lines[0])
        values = dict(line.split(": ", 1) for line in lines[1:])
        for name in self.EXPECTED_NAMES:
            self.assertIn(name, values)
        self.assertEqual(values.get("Content-Length"), str(len(body)))
        self.assertEqual(values["XP-Appid"], "xp_xmart_ios")
        self.assertEqual(values["Authorization"], f"Bearer {_ACCESS_TOKEN}")
        self.assertEqual(body, b'{"vin":"LXTESTVIN00000001"}')


if __name__ == "__main__":
    unittest.main()
