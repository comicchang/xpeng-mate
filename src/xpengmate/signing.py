"""Request signing.

Two recovered schemes share one canonical-string shape:

**Android** (``SignUtils``, dex14) — fully specified::

    content = METHOD.upper() + "&" + sorted_kv(query ∪ body ∪ headers) + "&" + body_md5
    sig     = HMAC-SHA256(secret, content).hex()          # lowercase hex

    sign₁ = sig(content_without("XP-Authorization"))
    XP-Authorization = wrap('{"xpSign":"' + sign₁ + '"}')   # native/TEE
    sign₂ = sig(content_with("XP-Authorization"))
    XP-Signature = sign₂

**iOS** (``signatureWithParams:bodyParams:method:appSecret:`` @0x103f5928c)
— same structure, but the body slot falls back to the MD5 of ``"{}"`` for
POST/PUT with an absent or invalid-JSON body, and uses the empty string for
GET/DELETE.

Canonical ordering — the rule that is easiest to get wrong:

    iOS  compare:options:8  ==  NSAnchoredSearch  (macOS SDK NSString.h:56)
    Android  Collections.sort(List<String>)      == String.compareTo

Both are **literal, case-sensitive** order over the UTF-16 code units.
``NSCaseInsensitiveSearch`` is ``1``, not ``8``.

Python's ``str`` sorts by code point, which agrees with UTF-16 code-unit order
for every ASCII key — and all XP-* header names are ASCII — but diverges for
supplementary-plane characters. :func:`java_sort_keys` implements the exact
ordering anyway so the MAC cannot drift if a non-ASCII query parameter ever
appears.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Mapping, Optional
from urllib.parse import urlsplit

from .errors import MissingCredentialsError, SigningError

EMPTY_BODY_MD5 = "99914b932bd37a50b983c5e7c90ae93b"  # MD5("{}") — iOS fallback
NONCE_WRAP = 10000
BODY_METHODS = frozenset({"POST", "PUT"})

# Headers the signer refuses to accept as input, because the native clients set
# them *after* signing (XP-Signature @0x103f59110 vs 0x103f59128).
OUTPUT_ONLY_HEADERS = frozenset({"XP-Signature", "XP-Ex-Signature"})

# Non-XP headers that must never enter the canonical string even if someone
# passes a full header dict.
_AUTHORIZATION = "Authorization"


def java_sort_keys(keys: Iterable[str]) -> List[str]:
    """Sort exactly as ``java.util.Collections.sort(List<String>)`` does.

    ``String.compareTo`` compares UTF-16 code units. Python compares code
    points. For ASCII these agree; for astral characters (U+10000+) they do
    not, because UTF-16 encodes them as surrogates in the range D800-DFFF, which
    sorts *before* U+E000..U+FFFF. Encoding to ``utf-16-be`` with ``errors``
    would break on lone surrogates, so the code unit is computed directly.
    """
    def sort_key(s: str):
        units = s.encode("utf-16-be", "surrogatepass")
        return tuple(
            int.from_bytes(units[i:i + 2], "big") for i in range(0, len(units), 2)
        )
    return sorted(keys, key=sort_key)


class NonceSource:
    """``<epoch_millis>`` + zero-padded counter wrapping at 10000.

    Matches the recovered ``HttpRequestHeader.nonceAutoIncrement`` behaviour.
    Not thread-safe: give each thread its own instance, or guard externally.
    """

    def __init__(self, clock: Optional[Callable[[], int]] = None):
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._counter = 0

    def next(self) -> str:
        self._counter = (self._counter + 1) % NONCE_WRAP
        return f"{self._clock()}{self._counter:04d}"


def query_parameters(query: str) -> Dict[str, str]:
    """Parse a URL query string into the signer's parameter map.

    Keys keep their original case (SignUtils.getQueryParameters,
    SignUtils.java:99-112). A parameter with no ``=`` maps to the empty
    string, matching the native behaviour.
    """
    out: Dict[str, str] = {}
    if not query:
        return out
    for chunk in query.split("&"):
        if not chunk:
            continue
        parts = chunk.split("=")
        if len(parts) > 1:
            out[parts[0]] = parts[1]
        else:
            out[parts[0]] = ""
    return out


def header_parameters(headers: Mapping[str, str]) -> Dict[str, str]:
    """Select ``XP-``/``xp-`` headers and upper-case their names.

    SignUtils.getHeaderParameters (SignUtils.java:87-97). Case-insensitive on
    the prefix check, upper-casing on the stored key — so ``xp-appid`` and
    ``XP-Appid`` collide, with the later one winning, exactly as a ``HashMap``
    would.
    """
    out: Dict[str, str] = {}
    for name, value in headers.items():
        if name.startswith("XP-") or name.startswith("xp-"):
            out[name.upper()] = value
    return out


def body_parameters(form: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """Form-encoded body parameters, keys lower-cased.

    SignUtils.getBodyParameters (SignUtils.java:74-85). Only ``FormBody`` bodies
    participate; JSON bodies contribute nothing here because their content is
    covered by the body-MD5 slot instead.
    """
    if not form:
        return {}
    return {k.lower(): v for k, v in form.items()}


def sorted_key_value_string(params: Mapping[str, str]) -> str:
    """``{'b':'2','a':'1'}`` -> ``'a=1&b=2'`` — joined with ``'&'`` (no trailing ``'&'``).

    Matches both Android ``SignUtils`` and iOS ``signatureWithParams`` wire
    canonicalisation (verified live against ``apps.xiaopeng.com``).
    """
    if not params:
        return ""
    keys = java_sort_keys(params.keys())
    return "&".join(f"{k}={params[k]}" for k in keys)


def body_md5_android(body: Optional[bytes]) -> str:
    """Android body slot: md5 of raw bytes for PUT/POST with a body, else "".

    SignUtils.getBodyMd5 (SignUtils.java:52-72). Note there is **no** JSON
    validity check here — the Android client hashes whatever bytes it sends.
    """
    if body and len(body) > 0:
        return hashlib.md5(body).hexdigest()
    return ""


def body_md5_ios(method: str, body: Optional[bytes]) -> str:
    """iOS body slot: method-aware, with the ``"{}"`` fallback.

    PUT/POST with an absent or invalid-JSON body falls back to the constant
    ``MD5("{}")``; GET/DELETE use the empty string.
    """
    method = method.upper()
    if method not in BODY_METHODS:
        return ""
    if not body:
        return EMPTY_BODY_MD5
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return EMPTY_BODY_MD5
    if not isinstance(parsed, (dict, list)):
        return EMPTY_BODY_MD5
    return hashlib.md5(body).hexdigest()


def create_sign_content(method: str, url: str, headers: Mapping[str, str],
                        body: Optional[bytes] = None,
                        form: Optional[Mapping[str, str]] = None,
                        scheme: str = "android") -> str:
    """Build the canonical string that gets HMAC'd.

    ``scheme`` selects the body-slot rule: ``"android"`` hashes raw bytes,
    ``"ios"`` applies the JSON-validity fallback. Everything else is identical
    between the two clients.
    """
    parts = urlsplit(url)
    params: Dict[str, str] = {}
    params.update(query_parameters(parts.query))
    params.update(body_parameters(form))
    params.update(header_parameters(headers))

    method = method.upper()
    if scheme == "ios":
        body_slot = body_md5_ios(method, body)
    elif scheme == "android":
        body_slot = body_md5_android(body)
    else:
        raise SigningError(f"unknown signing scheme {scheme!r}; "
                           "expected 'android' or 'ios'")

    canonical = sorted_key_value_string(params)
    return f"{method}&{canonical}&{body_slot}"


def sign(secret: str, content: str) -> str:
    """HMAC-SHA256, lowercase hex (SignUtils.sign, SignUtils.java:114-123)."""
    if not secret:
        raise MissingCredentialsError("app_secret is required to sign — "
                                      "never guess or default it")
    return hmac.new(secret.encode("utf-8"), content.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def reject_nan_inf(node, path: str = "$") -> None:
    """Recursively reject NaN/Inf.

    Both native clients serialise with strict JSON writers that refuse
    non-finite numbers, and a body containing one would be hashed but not
    transmittable. Failing here beats producing a signature over bytes that
    will never be sent.
    """
    if isinstance(node, float):
        if math.isnan(node) or math.isinf(node):
            raise SigningError(f"NaN/Inf is not valid JSON and cannot be "
                              f"serialised (at {path})")
    elif isinstance(node, Mapping):
        for key, value in node.items():
            reject_nan_inf(value, f"{path}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            reject_nan_inf(value, f"{path}[{index}]")


def dumps(body) -> Optional[bytes]:
    """Serialise a JSON body to the exact bytes that will be transmitted.

    The signer hashes these bytes, so this function is the single place where
    byte-level decisions are made. ``separators`` are tightened because the
    native writers emit compact JSON and byte parity with them is
    cheaper to approximate than to leave to the default spacing.
    """
    if body is None:
        return None
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    reject_nan_inf(body)
    return json.dumps(body, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


@dataclass
class SignedRequest:
    """Result of signing: the headers to send and the canonical string used."""

    headers: Dict[str, str] = field(default_factory=dict)
    content: str = ""
    signature: str = ""
    pass1_content: str = ""
    pass1_signature: str = ""


class Signer:
    """Signs one request at a time.

    Deliberately stateless with respect to credentials beyond the secret it is
    constructed with: it holds no tokens, so it cannot leak them through a
    repr or a log line by accident.
    """

    def __init__(self, app_secret: str, scheme: str = "android"):
        if not app_secret:
            raise MissingCredentialsError("app_secret is required")
        self._secret = app_secret
        self.scheme = scheme

    def sign(self, method: str, url: str,
             headers: Optional[Mapping[str, str]] = None,
             body: Optional[bytes] = None,
             form: Optional[Mapping[str, str]] = None,
             authorization_builder: Optional[Callable[[str], str]] = None
             ) -> SignedRequest:
        """Sign ``url`` and return the full header set to transmit.

        ``authorization_builder`` receives the first-pass signature and returns
        the ``XP-Authorization`` value. When it is ``None`` the one-pass
        (iOS-style) form is used. See :mod:`xpengmate.authz`.
        """
        base_headers = dict(headers or {})
        for forbidden in OUTPUT_ONLY_HEADERS:
            if forbidden in base_headers:
                raise SigningError(
                    f"{forbidden} is an output header and must not be "
                    "supplied as signing input — the native clients set it "
                    "after computing the signature"
                )
        base_headers.pop(_AUTHORIZATION, None)

        if authorization_builder is None:
            content = create_sign_content(method, url, base_headers, body,
                                          form, self.scheme)
            signature = sign(self._secret, content)
            out = dict(base_headers)
            out["XP-Signature"] = signature
            return SignedRequest(headers=out, content=content,
                                 signature=signature)

        # Two-pass: the second pass covers XP-Authorization itself.
        pass1_content = create_sign_content(method, url, base_headers, body,
                                            form, self.scheme)
        pass1_signature = sign(self._secret, pass1_content)
        authorization = authorization_builder(pass1_signature)
        if not authorization:
            raise SigningError(
                "authorization_builder returned an empty value; refusing to "
                "send an XP-Signature that does not cover XP-Authorization"
            )
        with_auth = dict(base_headers)
        with_auth["XP-Authorization"] = authorization
        content = create_sign_content(method, url, with_auth, body, form,
                                      self.scheme)
        signature = sign(self._secret, content)
        out = dict(with_auth)
        out["XP-Signature"] = signature
        return SignedRequest(headers=out, content=content, signature=signature,
                             pass1_content=pass1_content,
                             pass1_signature=pass1_signature)