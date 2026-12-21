"""HTTP transport, header assembly and envelope handling.

Header set per request, assembled the way the native clients do::

    XP-Appid            <app id>
    XP-Client-Type      2 (iOS) or 1 (Android)
    XP-Client-Encoding  "None"          (a literal, not a derived value)
    XP-Encryption-Type  2               (TEE)
    XP-Brand            <app name>          (omitted when blank)
    XP-Uid              <uid>               (omitted when blank)
    XP-Tee-Version      <tee version>
    XP-Client           <device fingerprint, rebuilt per request>
    XP-Nonce            <millis><counter>
    XP-Authorization    <TEE envelope around the first-pass signature>
    XP-Signature        <second-pass signature>
    Authorization       Bearer <access token>
    Content-Type        application/json; charset=utf-8   (bodies only)

Only ``XP-*`` headers enter the signature; ``Authorization`` is excluded
because it is a transport credential rather than a signed parameter. That is
deliberate and matches ``SignUtils.getHeaderParameters``.

Retries are deliberately conservative. A vehicle account is a real account with
real rate limiting and real fraud detection, so this module backs off, refuses
to retry a request that may have had an effect, and never retries on an
authentication failure.
"""

from __future__ import annotations

import http.client
import json
import random
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union

from . import __version__
from .authz import build_authorization
from .clientinfo import ClientInfoBuilder, DeviceProfile
from .credentials import Credentials, blank_value
from .endpoints import Endpoint, PRODUCTION_BASE
from .errors import (
    BusinessCodeError,
    ConfigurationError,
    NotAuthenticatedError,
    ProtocolError,
    TransportError,
    XPengMateError,
)
from .signing import NonceSource, Signer, dumps

# Business codes observed to mean "credentials are not acceptable". Treated as
# terminal: retrying an auth failure only invites rate limiting.
#
# 12001101 is deliberately not here. The same code also reports header-phase
# refusals (``lack header``, ``invalid XP-Client``), so it is judged by message
# in :func:`rejection_for`. Only a message naming an expired token counts as a
# credential verdict, and that rule is a candidate, not a recorded signal.
# See docs/architecture.md §9.
# 12010101 is the gateway's explicit token-expired rejection code.
AUTH_FAILURE_CODES = frozenset({401, 403, 40101, 40301, 12010101})

#: The ambiguous business code of §4.4, as an int (see :func:`_business_code`).
_AMBIGUOUS_CODE = 12001101

#: Message phrases, matched case-insensitively, that place a 12001101 rejection
#: in the header phase. These are the gateway's own words.
#: "header" alone is not on the list: "token header expired" contains it and
#: is a credential problem, not a header one.
_HEADER_PHASE_FRAGMENTS = ("lack header", "invalid xp-client")

#: Words that together name an expired token. [未验证:候选失效信号] This is a
#: candidate for the token-failure verdict, not a recorded signal
#: (see docs/architecture.md §9).
_EXPIRED_TOKEN_WORDS = ("token", "expired")

# HTTP statuses that mean "the server or the gateway failed us, try again".
# These are transient by contract, so they must reach the retry loop as
# TransportError.
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
DEFAULT_USER_AGENT = f"XPengMate/{__version__}"

#: Header names whose values are credentials or request signatures, compared
#: case-insensitively. A header whose name contains one of _SENSITIVE_FRAGMENTS
#: is redacted too, so a token-shaped header added later does not leak by default.
SENSITIVE_HEADERS = frozenset({
    "authorization",
    "xp-authorization",
    "xp-signature",
    "xp-ex-signature",
})
_SENSITIVE_FRAGMENTS = ("token", "secret", "password")


def redact_headers(headers: Mapping[str, str]) -> Dict[str, Any]:
    """Return ``headers`` with every credential value replaced by its shape.

    A redacted value becomes ``{"present": true, "len": N}``: enough to show that
    the header was attached and how long it was, without the value. This is the
    one redaction used by ``last_request()`` and by the CLI's ``dry-run`` and
    ``check`` output, so the three cannot drift apart.
    """
    out: Dict[str, Any] = {}
    for name, value in headers.items():
        lowered = name.lower()
        sensitive = (lowered in SENSITIVE_HEADERS
                     or any(f in lowered for f in _SENSITIVE_FRAGMENTS))
        out[name] = {"present": bool(value), "len": len(value)} if sensitive else value
    return out


def _exchange(method: str, url: str, headers: Mapping[str, str],
              body: Optional[bytes], timeout: float,
              context: ssl.SSLContext) -> Tuple[int, bytes, Dict[str, str]]:
    """Perform one HTTP exchange and return ``(status, body, headers)``.

    Sent through :mod:`http.client`, not :mod:`urllib.request`, and that is
    load-bearing. ``urllib`` passes every header name through ``str.title()``
    on its way out (``XP-Appid`` becomes ``Xp-Appid``), and the gateway matches
    header names case-sensitively: a request sent that way is refused with
    ``lack header`` although every value is present. ``putheader`` writes each
    name exactly as given.

    Leaving urllib has two consequences: ``HTTP(S)_PROXY`` is not consulted,
    and redirects are not followed (``_send_once`` refuses them).

    Every transport failure is raised as :class:`TransportError`, the one
    exception the retry loop catches.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            parts.hostname, parts.port, timeout=timeout, context=context)
    elif parts.scheme == "http":
        conn = http.client.HTTPConnection(parts.hostname, parts.port,
                                          timeout=timeout)
    else:
        raise ConfigurationError(
            f"unsupported URL scheme {parts.scheme!r} in {url!r}")
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    try:
        # urllib never sent Accept-Encoding; keep the wire the same.
        conn.putrequest(method, target, skip_accept_encoding=True)
        for name, value in headers.items():
            conn.putheader(name, value)
        if body is not None and not any(n.lower() == "content-length"
                                       for n in headers):
            # endheaders does not derive it; without it the body is
            # undelimited on the wire and readers must guess.
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(message_body=body)
        response = conn.getresponse()
        payload = response.read()
        return response.status, payload, dict(response.headers.items())
    except (OSError, http.client.HTTPException) as exc:
        raise TransportError(f"{method} {url}: {exc}") from exc
    finally:
        conn.close()


@dataclass
class Response:
    """A decoded envelope.

    ``code_present`` distinguishes "the server answered 200 and we invented a
    business code from the HTTP status" from "the server's envelope said 200".
    The flag keeps a non-envelope body such as ``{"error": "quota exceeded"}`` from
    looking like a success, and keeps messages from reporting a ``code=200`` that
    the server never sent.
    """

    code: Any
    msg: str
    data: Any
    status: int
    headers: Dict[str, str] = field(default_factory=dict)
    code_present: bool = True

    @property
    def ok(self) -> bool:
        if not self.code_present:
            # No envelope: only the HTTP status is meaningful, and only 2xx.
            return 200 <= self.status < 300
        return self.code in (0, 200, "0", "200")


def _business_code(code: Any) -> Optional[int]:
    """``code`` as an int, or ``None`` when it does not name one.

    The envelope normally carries a JSON number, but a quoted ``"40101"`` means
    the same code. A list, a dict or any other value that will not parse names
    no code this client knows, so it is ``None``. An integral float such as
    ``40101.0`` is taken as its int, which is how it compared before this
    normalisation existed.
    """
    if isinstance(code, float) and code.is_integer():
        return int(code)
    try:
        return int(str(code).strip())
    except ValueError:
        return None


def _refused_credentials(code: Any, msg: str) -> NotAuthenticatedError:
    return NotAuthenticatedError(
        f"server rejected our credentials: code={code} msg={msg!r}. "
        "The access token is likely expired; re-extract it rather than "
        "retrying")


def rejection_for(response: Response,
                  endpoint: Optional[str] = None) -> Optional[XPengMateError]:
    """Return the exception a non-success envelope maps to, or ``None``.

    The one function that classifies a business-level rejection.
    ``ApiClient.request`` and the doctor's network probe both call it, so one
    envelope gets the same classification in both. What each caller does with
    the result (raise it, or report a line) is its own business.

    The code is normalised by :func:`_business_code` first, so ``40101`` and
    ``"40101"`` get the same verdict. A code that names no integer is not a
    credential verdict: it becomes ``BusinessCodeError`` with the value kept
    verbatim. No value a JSON envelope can hold makes this function raise.

    ``NotAuthenticatedError``
        A code in ``AUTH_FAILURE_CODES``: the credentials were refused. Also a
        message containing both "token" and "expired" [未验证:候选失效信号].
    ``ProtocolError``
        Code 12001101 whose message is one of the gateway's header refusals
        (``lack header: [...]``, ``invalid XP-Client``). The gateway refused
        what we sent before it read the credentials, so the defect is in the
        request, not the token.
    ``BusinessCodeError``
        Any other non-success code, message kept verbatim. A bare 12001101
        lands here: until its exact token-failure signal is recorded it is no
        evidence about the credentials (see docs/architecture.md §9).

    ``BusinessCodeError`` subclasses ``ProtocolError``, so test it first.
    """
    code, msg = response.code, str(response.msg)
    number = _business_code(code)
    if number in AUTH_FAILURE_CODES:
        return _refused_credentials(code, msg)
    if response.ok:
        return None
    lowered = msg.lower()
    if number == _AMBIGUOUS_CODE and any(
            f in lowered for f in _HEADER_PHASE_FRAGMENTS):
        return ProtocolError(
            f"{endpoint or 'request'} refused our headers: code={code} "
            f"msg={msg!r}. A header-phase refusal is a defect in the header "
            "names or values this client sent, not a credential rejection; "
            "re-extracting the token will not fix it. See "
            "docs/architecture.md §9.")
    # [未验证:候选失效信号] Both words together are the expiry signal. It runs
    # after the header phase, so a header refusal that mentions a token stays a
    # header defect, and after ``ok``, so a success envelope never reaches it.
    if all(word in lowered for word in _EXPIRED_TOKEN_WORDS):
        return _refused_credentials(code, msg)
    return BusinessCodeError(code, msg, endpoint)


class Backoff:
    """Exponential backoff with full jitter.

    Full jitter (rather than a fixed exponential) is used deliberately: with a
    handful of vehicles polling on the same schedule, deterministic backoff
    keeps their retries synchronised and reproduces the burst that triggered the
    limiting in the first place.
    """

    def __init__(self, base: float = 1.0, cap: float = 60.0):
        self.base = base
        self.cap = cap
        self._attempt = 0

    def reset(self) -> None:
        self._attempt = 0

    def next_delay(self) -> float:
        ceiling = min(self.cap, self.base * (2 ** self._attempt))
        self._attempt += 1
        return random.uniform(0, ceiling)


class ApiClient:
    """Signs, sends and decodes requests against the XPeng owner API."""

    _PROTECTED_POST_SIGN_HEADERS = frozenset({
        "authorization",
        "xp-authorization",
        "xp-signature",
        "xp-ex-signature",
        "xp-nonce",
        "xp-client",
    })

    def __init__(self,
                 credentials: Credentials,
                 device: Optional[DeviceProfile] = None,
                 base_url: str = PRODUCTION_BASE,
                 scheme: str = "ios",
                 client_type: int = 2,
                 timeout: float = 20.0,
                 max_attempts: int = 4,
                 sleeper: Optional[Callable[[float], None]] = None,
                 rng: Optional[Callable[[int], bytes]] = None,
                 clock: Optional[Callable[[], int]] = None,
                 user_agent: str = DEFAULT_USER_AGENT,
                 widget_base_url: Optional[str] = None,
                 ca_bundle: Optional[Union[str, Path]] = None,
                 post_sign_headers: Optional[Mapping[str, str]] = None):
        self.credentials = credentials
        self.scheme = scheme
        self.client_type = client_type
        self.base_url = base_url.rstrip("/")
        self.widget_base_url = (
            widget_base_url.strip().rstrip("/")
            if isinstance(widget_base_url, str) and widget_base_url.strip()
            else None
        )
        self.ca_bundle = Path(ca_bundle) if ca_bundle else None
        self._ssl_context: Optional[ssl.SSLContext] = (
            self._build_ssl_context(self.ca_bundle) if self.ca_bundle else None
        )
        self.post_sign_headers: Dict[str, str] = (
            {str(k): str(v) for k, v in post_sign_headers.items()}
            if post_sign_headers
            else {}
        )
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self._sleep = sleeper or time.sleep
        self._rng = rng
        self._clock = clock
        self.user_agent = user_agent
        self.nonce = NonceSource(clock=clock)
        self.device = ClientInfoBuilder(device or DeviceProfile.detect(),
                                        clock=clock)
        self.backoff = Backoff()
        self._signer_cache: Dict[str, Signer] = {}
        self._last_request: Optional[Dict[str, Any]] = None

    @staticmethod
    def _build_ssl_context(ca_bundle: Path) -> ssl.SSLContext:
        if not ca_bundle.is_file():
            raise ConfigurationError(f"CA bundle file not found: {ca_bundle}")
        ctx = ssl.create_default_context()
        try:
            ctx.load_verify_locations(cafile=str(ca_bundle))
        except (OSError, ssl.SSLError) as exc:
            raise ConfigurationError(
                f"invalid CA bundle {ca_bundle}: {exc}"
            ) from exc
        return ctx

    def _base_for(self, endpoint: Endpoint) -> str:
        if (
            self.widget_base_url
            and getattr(endpoint, "host_family", "gateway") == "widget"
        ):
            return self.widget_base_url
        return self.base_url

    # -- signing ------------------------------------------------------------

    def _signer(self) -> Signer:
        if self.scheme not in self._signer_cache:
            self._signer_cache[self.scheme] = Signer(
                self.credentials.app_secret, scheme=self.scheme)
        return self._signer_cache[self.scheme]

    def _authorization_builder(self) -> Optional[Callable[[str], str]]:
        """Return a builder for XP-Authorization, or None when unavailable.

        When the TEE pool is absent we fall back to single-pass signing rather
        than raising, because the telemetry endpoints may not require the
        envelope at all. If the server does require it, it answers with a
        specific error, which is far easier to diagnose than a refusal here.
        """
        pool = self.credentials._tee_pool
        if pool is None:
            return None
        creds = self.credentials

        def build(signature: str) -> str:
            return build_authorization(
                signature, pool, creds.device_id, creds.token_map,
                magic_number=creds.magic_number or "XA",
                tee_id=(creds.tee_id or "").strip(), clock=self._clock,
                rand=self._rng,
            )
        return build

    def build_headers(self, method: str, url: str,
                      body: Optional[bytes],
                      extra: Optional[Mapping[str, str]] = None
                      ) -> Dict[str, str]:
        """Assemble and sign the complete header set for one request.

        Raises
        ------
        MissingCredentialsError
            When app_secret, access_token or device_id is absent. Raised here
            rather than deferred, because an unsigned request would be rejected
            by the server with a far less specific message.

        Notes
        -----
        With no TEE key pool configured, signing degrades to a single pass and
        no ``XP-Authorization`` header is produced. Whether the telemetry
        endpoints accept that is not known statically — see the README's known
        limitations — so it degrades rather than refuses.

        ``extra`` is merged *after* the defaults so a caller can deliberately
        override Content-Type. Merging in the other order would silently discard a
        caller-supplied Content-Type whenever a body is present, which is the worst
        way to lose an explicit request.

        Only ``XP-*`` headers enter the signature. ``Authorization`` and
        ``User-Agent`` are added afterwards and are deliberately outside it.
        """
        creds = self.credentials
        creds.require_signing_material()

        headers: Dict[str, str] = {
            "XP-Appid": creds.app_id,
            "XP-Client-Type": str(self.client_type),
            "XP-Client-Encoding": "None",
            "XP-Encryption-Type": "2",
        }
        # Optional identity fields are sent only when set. A blank value means
        # absent everywhere in this package (doctor reports it so), so the
        # header is omitted and therefore not signed either.
        if not blank_value(creds.app_name):
            headers["XP-Brand"] = creds.app_name
        if not blank_value(creds.uid):
            headers["XP-Uid"] = creds.uid
        headers.update({
            "XP-Tee-Version": "2",
            "XP-Client": self.device.build(),
            "XP-Nonce": self.nonce.next(),
        })
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if extra:
            headers.update(extra)

        signed = self._signer().sign(
            method, url, headers, body=body,
            authorization_builder=self._authorization_builder(),
        )
        out = dict(signed.headers)
        if creds.access_token:
            out["Authorization"] = f"Bearer {creds.access_token}"
        out["User-Agent"] = self.user_agent
        if self.post_sign_headers:
            for k, v in self.post_sign_headers.items():
                if k.lower() in self._PROTECTED_POST_SIGN_HEADERS:
                    continue
                out[k] = v
        return out

    # -- request ------------------------------------------------------------

    def request(self, endpoint: Endpoint,
                query: Optional[Mapping[str, Any]] = None,
                body: Any = None,
                params: Optional[Mapping[str, Any]] = None,
                extra_headers: Optional[Mapping[str, str]] = None,
                expect_data: bool = True) -> Any:
        """Call ``endpoint`` and return the envelope's ``data`` field.

        ``query`` is used for ``@Query`` endpoints and ``body`` for JSON ones;
        which applies is decided by ``endpoint.style``. Unknown non-None values
        are dropped rather than sent, because a stray parameter changes the
        canonical string and invalidates the signature.
        """
        self.credentials.require_signing_material()
        url = endpoint.url(self._base_for(endpoint))
        body_bytes = dumps(body) if endpoint.style == "body" else None

        if endpoint.style == "query" and query:
            cleaned = {k: str(v) for k, v in query.items() if v is not None}
            if cleaned:
                url = f"{url}?{urllib.parse.urlencode(cleaned)}"

        # A fresh header set per attempt: XP-Nonce advances, XP-Client's
        # embedded timestamp moves, and XP-Signature covers both. Replaying a
        # byte-identical signed request is a replay even when the failure was
        # transient.
        def fresh_headers() -> Dict[str, str]:
            return self.build_headers(endpoint.method, url, body_bytes,
                                      extra_headers)

        raw = self._send_with_retries(endpoint.method, url, body_bytes,
                                      fresh_headers)
        response = raw

        rejection = rejection_for(response, endpoint.path)
        if rejection is not None:
            raise rejection
        if not expect_data:
            return None
        if response.data is None:
            if not response.code_present:
                raise ProtocolError(
                    f"{endpoint.path} answered HTTP {response.status} with no "
                    "envelope: neither 'code' nor 'ret' was present and "
                    "there is no 'data' field. This is not a success response "
                    "with missing data — it is a body this client cannot "
                    f"interpret. Raw message: {response.msg!r}")
            raise ProtocolError(
                f"{endpoint.path} returned success with no data field "
                f"(code={response.code})")
        return response.data

    def _send_with_retries(self, method: str, url: str,
                           body: Optional[bytes],
                           header_factory: Callable[[], Dict[str, str]]
                           ) -> Response:
        """Send, retrying only on transport faults.

        A business-level rejection is not retried: it means the request was
        well-formed and understood, and repeating it will not change the answer.

        ``header_factory`` is called once per attempt rather than being given a
        fixed mapping. Every attempt therefore carries a fresh XP-Nonce, a
        refreshed XP-Client timestamp and a signature covering both — a byte
        identical resend would be a replay to any server that de-duplicates.
        """
        self.backoff.reset()
        last: Optional[Exception] = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return self._send_once(method, url, body, header_factory())
            except NotAuthenticatedError:
                raise
            except TransportError as exc:
                last = exc
                if attempt == self.max_attempts:
                    break
                delay = self.backoff.next_delay()
                self._sleep(delay)
        raise TransportError(f"{method} {url} failed after "
                             f"{self.max_attempts} attempts: {last}")

    def _send_once(self, method: str, url: str,
                   body: Optional[bytes],
                   headers: Mapping[str, str]) -> Response:
        # Verification is left at the default: this client talks to a vehicle
        # owner's own account and must not be able to silently downgrade.
        context = self._ssl_context or ssl.create_default_context()

        self._last_request = {
            "method": method, "url": url,
            "headers": redact_headers(headers),
            "body": body.decode("utf-8", "replace") if body else None,
        }
        status, payload, resp_headers = _exchange(
            method, url, headers, body, self.timeout, context)

        if status in (401, 403):
            raise NotAuthenticatedError(f"HTTP {status} from {url}")
        if status in RETRYABLE_STATUS:
            hint = ""
            retry_after = resp_headers.get("Retry-After")
            if retry_after:
                hint = f" (Retry-After: {retry_after})"
            # TransportError is what the retry loop catches. Raising it here
            # is what makes the backoff apply to gateway hiccups instead of
            # only to connection-level failures.
            raise TransportError(f"HTTP {status} from {url}{hint}")
        if 300 <= status < 400:
            # Refused rather than followed: the signed headers are bound to
            # this URL and must not be replayed to a Location chosen by a
            # response. The raw status is reported instead.
            raise ProtocolError(
                f"{url} answered HTTP {status}, a redirect; redirects are not "
                "followed because the signed request must not be re-sent to "
                "another location")
        # Keep the body: statuses that are neither auth failures nor
        # retryable (400, 404, ...) fall through to envelope parsing, which
        # reports the server's own error message rather than a bare status.
        return self._parse_envelope(payload, status, resp_headers, url)

    def _parse_envelope(self, payload: bytes, status: int,
                        headers: Dict[str, str], url: str) -> Response:
        text = payload.decode("utf-8", "replace").strip()
        if not text:
            raise ProtocolError(f"{url} returned an empty body (HTTP {status})")
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            snippet = text[:200].replace("\n", " ")
            raise ProtocolError(
                f"{url} returned non-JSON (HTTP {status}): {snippet!r}") from exc
        if not isinstance(parsed, dict):
            raise ProtocolError(
                f"{url} returned {type(parsed).__name__}, expected an object")

        # Record whether an envelope code was actually present. The HTTP status is
        # never presented as a business code the server did not send, so messages
        # quote only codes the server returned.
        raw_code = parsed.get("code", parsed.get("ret"))
        code_present = raw_code is not None
        code = raw_code if code_present else status
        # The gateway's refusal text is under "desc" (e.g.
        # {"code":12001101,"desc":"lack header: [...]"}). "msg" and "message"
        # are the other spellings.
        msg = (parsed.get("desc") or parsed.get("msg")
               or parsed.get("message") or "")
        data = parsed.get("data", parsed.get("result"))
        return Response(code=code, msg=str(msg), data=data, status=status,
                        headers=headers, code_present=code_present)

    def last_request(self) -> Optional[Dict[str, Any]]:
        """The most recent request with credentials redacted, for debugging."""
        return self._last_request