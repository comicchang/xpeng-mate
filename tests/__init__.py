"""Test suite for xpengmate.

Importing this package arms a socket-level guard: ``socket.socket.connect`` and
``socket.socket.connect_ex`` raise :class:`NetworkAccessBlocked` instead of
opening a connection. The guard is armed on import and cannot be forgotten,
which is the point — see below.

Why this exists
---------------
The suite exercises code that talks to Xpeng's **production** gateway
(``apigw.dm.xiaopeng.com``) using real owner credentials, and a stub that
misses is not a failing stub. It is a live request. A patch aimed at the wrong
binding fails the same way: patching ``collectors.collector`` does nothing when
``cli.py`` binds ``Collector`` into its own module globals, and the run then
issues real HTTP calls to the production API. The only visible symptom is a
``business code 300`` buried in the output — plausible-looking, and easy to
mistake for a fixture problem rather than a test suite making billable,
credentialed, out-of-band calls against someone's real account.

That failure mode is much worse than a slow test or a skipped test, so the
default is inverted: an unintended outbound connection fails immediately, on
this machine, with an error that names the address it was about to reach.

Nothing in this suite needs a real socket. The transport is stubbed (see the
``FakeApi`` in ``test_collector.py`` and the ``mock.patch.object(ApiClient,
"request")`` in ``test_http_cli.py``), so arming the guard costs no test its
ability to run.

Escape hatch
------------
Set :data:`ALLOW_NETWORK` to ``True`` (``tests.ALLOW_NETWORK = True``) *before*
the code under test reaches for a socket. It exists for one reason only: a test
that must drive a real socket on loopback — a stub cannot reproduce what
``urllib`` does with a refused connection, a half-open connection, or a socket
timeout. It is never for reaching a third-party host; such a test belongs
against a recorded fixture or a loopback server instead. No test needs it
today, which is precisely why the default is ``False``.

Temporary files
---------------
Importing this package also redirects ``tempfile`` into a private sandbox
directory that is removed when the test process exits.

Why this exists
---------------
The suite creates roughly 250 temporary directories per run — every
``tempfile.mkdtemp()`` in ``test_collector.py`` and ``test_doctor.py`` builds a
throwaway SQLite database, and none of them are cleaned up as they go. That is
fine *while* ``tempfile`` resolves to a real system temporary directory: the
operating system reaps ``$TMPDIR`` and nothing in the repository is disturbed.

It stops being fine the moment ``tempfile.tempdir`` resolves to the repository
root. ``gettempdir()`` honours whatever ``TMPDIR``/``TEMP``/``TMP`` say without
checking that the value is absolute or even outside the current directory, so
an exported ``TMPDIR=.`` — or any shell, CI job, or editor task runner that
points those variables at the checkout — makes every one of those calls create
a ``tmpXXXXXXXX`` directory *in the working tree*. A single run leaves ~245 of
them, untracked, showing up in ``git status`` as noise over real changes. The
suite itself never does this; it is the ambient environment deciding where
"temporary" means, which is precisely the kind of decision the tests should not
inherit from whoever launched them.

So the sandbox is built here rather than left to the environment: a directory
under the *system* temporary directory, never under the repository, whatever
``TMPDIR`` claims. It is registered for ``atexit`` cleanup, so a run leaves
nothing behind rather than piling up 245 directories for the OS to find.

The one thing this must not do is paper over a genuinely broken temporary
directory. If no writable system directory outside the repository can be
found, that is a real environment fault and the suite says so instead of
quietly writing somewhere else.
"""

import atexit
import os
import shutil
import socket
import tempfile


def _system_tempdir():
    """The interpreter's own temporary root, resolved without ``TMPDIR``.

    ``tempfile.gettempdir()`` cannot be used here: it caches its answer into
    ``tempfile.tempdir`` and honours the environment variables this sandbox
    exists to distrust. It is also unusable as a *check* — this code has to run
    before anything else has decided where temporary files go, and consulting
    the cache is how that decision gets made in the first place.

    Only ``TMP``/``TEMP`` are read, and only when absolute, and only to
    discover a system directory — the answer is never taken on trust, because
    a relative value is exactly the leak being fixed. Returns ``None`` rather
    than guessing when nothing qualifies.
    """
    candidates = ["/tmp", "/var/tmp", "/usr/tmp", "/private/tmp"]
    for name in ("TMP", "TEMP"):
        # Consulted only to *find* a system directory, never trusted as the
        # answer: a relative value would reintroduce the leak.
        value = os.environ.get(name)
        if value and os.path.isabs(value):
            candidates.append(value)
    for candidate in candidates:
        if not os.path.isdir(candidate):
            continue
        if os.path.realpath(candidate).startswith(_REPO_ROOT + os.sep):
            continue                       # a system dir inside the checkout
        if os.access(candidate, os.W_OK | os.X_OK):
            return candidate
    return None


# ``realpath`` on both sides: on macOS ``/tmp`` is a symlink to ``/private/tmp``,
# so a plain string comparison would fail to notice a system directory that is
# really inside the checkout.
_REPO_ROOT = os.path.realpath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SANDBOX_PARENT = _system_tempdir()

if _SANDBOX_PARENT is None:
    raise RuntimeError(
        "no usable system temporary directory outside the repository; "
        "refusing to let the suite scatter scratch databases through "
        f"{_REPO_ROOT}"
    )

# One directory per run, cleaned up on exit. Deliberately *not*
# ``tempfile.mkdtemp()``: this runs before ``tempfile.tempdir`` is redirected,
# so it would be the one call still subject to the environment.
_SANDBOX = os.path.join(
    _SANDBOX_PARENT, "xpengmate-tests-%d" % os.getpid())
os.makedirs(_SANDBOX, mode=0o700, exist_ok=True)

# Redirect every subsequent ``mkdtemp``/``mkstemp``/``NamedTemporaryFile`` into
# the sandbox. This is a module-global assignment rather than an environment
# edit on purpose: it covers the in-process tests, and unlike ``TMPDIR`` it
# cannot be observed or undone by a test that scrubs ``os.environ`` (see the
# ``_owned_env`` helper in ``test_http_cli.py``).
tempfile.tempdir = _SANDBOX


def _remove_sandbox():
    """Delete the sandbox and everything the suite put in it."""
    shutil.rmtree(_SANDBOX, ignore_errors=True)


atexit.register(_remove_sandbox)


#: Where this run's scratch files live. Tests may use it directly; it is
#: removed at interpreter exit.
TEMP_SANDBOX = _SANDBOX


#: Set to ``True`` to let the suite open real sockets. See "Escape hatch" in
#: the module docstring for the one situation that justifies flipping it.
ALLOW_NETWORK = False

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex

# ``AF_UNIX`` is absent on some Windows builds; compare against ``None`` so a
# missing constant can never be mistaken for a socket family.
_UNIX_FAMILY = getattr(socket, "AF_UNIX", None)


class NetworkAccessBlocked(RuntimeError):
    """The socket guard refused an outbound connection.

    Deliberately **not** an :class:`OSError` subclass. ``http.py`` catches
    ``OSError`` and retries with backoff, so an ``OSError`` here would turn
    one stray request into three before anything failed loudly.
    """


def _describe(address):
    """Name a ``connect`` target the way a human would read it."""
    if isinstance(address, tuple) and len(address) >= 2:
        return f"{address[0]!r} on port {address[1]}"
    return repr(address)


def _refusal(method, address):
    return NetworkAccessBlocked(
        f"test suite blocked socket.{method}() to "
        f"{_describe(address)}. XPengMate talks to Xpeng's production "
        f"gateway with real owner credentials, so tests must never reach the "
        f"network. Stub the transport instead (e.g. "
        f"mock.patch.object(ApiClient, 'request'), or a FakeApi), or set "
        f"tests.ALLOW_NETWORK = True if this test genuinely needs a "
        f"loopback socket."
    )


def _is_local(sock):
    """Whether this socket is a filesystem socket rather than a network one.

    A ``AF_UNIX`` address cannot leave the machine, so blocking it would buy
    no isolation while breaking any test that serves a local socket.
    """
    return _UNIX_FAMILY is not None \
        and getattr(sock, "family", None) == _UNIX_FAMILY


def _connect(self, address, *args, **kwargs):
    if ALLOW_NETWORK or _is_local(self):
        return _REAL_CONNECT(self, address, *args, **kwargs)
    raise _refusal("connect", address)


def _connect_ex(self, address, *args, **kwargs):
    # ``connect_ex`` reports failure by *returning* an errno. Returning one
    # here would be useless: the caller would carry on believing it was merely
    # offline, and the request would still have been attempted. Raising is
    # what makes the attempt fail.
    if ALLOW_NETWORK or _is_local(self):
        return _REAL_CONNECT_EX(self, address, *args, **kwargs)
    raise _refusal("connect_ex", address)


_connect.__name__ = "connect"
_connect.__doc__ = "Guarded ``socket.socket.connect``; see NetworkAccessBlocked."
_connect_ex.__name__ = "connect_ex"
_connect_ex.__doc__ = "Guarded ``socket.socket.connect_ex``; raises instead of returning an errno."
_connect_ex.__qualname__ = "socket.connect_ex"

socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
