"""Unified credential model.

:class:`Credentials` is the one shape every credential strategy produces: the
device-file extractors (:mod:`xpengmate.auth.ios`, :mod:`xpengmate.auth.android`),
the user-supplied manual source (:mod:`xpengmate.auth.manual`) and the token
refresher (:mod:`xpengmate.auth.refresh`). This module owns the model, the
JSON/mapping field vocabulary, the ``XPENG_*`` environment overlay and the one
deliberate plaintext writer. How credentials are *obtained* lives in
:mod:`xpengmate.auth`.

Nothing in this module logs a token, and no exception message embeds one. The
``repr`` of :class:`Credentials` is redacted for the same reason.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, NoReturn, Optional, Sequence, Union

from .authz import SecretKeyPool, load_secret_key_pool
from .errors import ConfigurationError, MissingCredentialsError

#: Raw key -> normalised field. Accepts the App Group key names so that an
#: extracted plist can be dumped straight into a JSON file.
KEY_MAP = {
    "kXPAppGroupCookiesKeyAccessToken": "access_token",
    "kXPAppGroupCookiesKeyRefreshToken": "refresh_token",
    "kXPAppGroupCookiesKeyUid": "uid",
    "kXPAppGroupCookiesKeyVin": "vin",
    "kXPAppGroupCookiesKeyEncryptionType": "encryption_type",
    "kXPAppGroupCookiesKeyWidgetDeviceId": "device_id",
    "kKeyChainServiceNameDevice": "device_id",
    "kXPAppGroupCookiesKeyWidgetTeeSecretKeyString": "tee_secret",
}

#: Keys that can carry the device id, most authoritative first; the first one
#: present with a non-empty value wins. ``kKeyChainServiceNameDevice`` holds a
#: plain 36-character UUID, the same value the app sends as ``XP-Client`` ``di``.
#: ``kXPAppGroupCookiesKeyWidgetDeviceId`` is the App Group-encrypted copy and is
#: the fallback. ``device_id`` is the normalised name used by JSON and paste input.
DEVICE_ID_KEYS = (
    "kKeyChainServiceNameDevice",
    "kXPAppGroupCookiesKeyWidgetDeviceId",
    "device_id",
)

#: The App Group-independent key whose value is a plain UUID rather than
#: ciphertext. The iOS loader checks it before attempting decryption.
KEYCHAIN_DEVICE_KEY = "kKeyChainServiceNameDevice"

#: Fields a plain mapping (JSON file, paste, environment) may set. Anything else
#: in the input is ignored: a typo must not silently create state.
INPUT_FIELDS = frozenset({
    "access_token", "refresh_token", "uid", "vin", "app_id", "app_name",
    "app_secret", "device_id", "encryption_type", "tee_id", "magic_number",
    "mqtt_account", "broker_url", "topics",
})

#: The signing half of the request requirements — the fields every request
#: needs. The full per-set rule (envelope path also needs ``refresh_token``)
#: lives in :func:`request_missing_fields`, shared by the gate, ``doctor`` and
#: ``cli check`` so they can never contradict each other.
SIGNING_REQUIRED_FIELDS = ("app_secret", "access_token", "device_id", "app_id")

#: Fields a request cannot be built without on the envelope path: the signing
#: set plus both envelope tokens — :func:`authz.build_content` refuses a blank
#: ``refreshToken`` on the isNeedToken path.
REQUEST_REQUIRED_FIELDS = SIGNING_REQUIRED_FIELDS + ("refresh_token",)


def request_missing_fields(creds) -> tuple:
    """Fields missing for the request this credential set can actually build.

    Two legitimate request shapes exist:

    * **envelope path** — a TEE pool is present, so XP-Authorization is built
      and :func:`authz.build_content` needs *both* tokens;
    * **single-pass fallback** — no TEE pool: ``http`` degrades to a
      one-pass signature without the envelope, which needs only the signing
      set.

    The blank refusal is therefore conditional on the pool. Reports and the
    signing gate share this one rule so they can never contradict each other.
    """
    required = REQUEST_REQUIRED_FIELDS if getattr(creds, "_tee_pool",
                                                  None) is not None \
        else SIGNING_REQUIRED_FIELDS
    return tuple(name for name in required
                 if blank_value(getattr(creds, name, "")))


#: Credential fields a request is built from. The first four are the ones
#: :meth:`Credentials.require_signing_material` refuses when blank. The rest are
#: sent or signed as well: ``app_name`` is ``XP-Brand``, ``uid`` is ``XP-Uid``,
#: ``access_token`` and ``refresh_token`` are carried in the XP-Authorization
#: envelope, and ``tee_id`` and ``magic_number`` frame that envelope. ``vin`` is
#: never sent from here, but it is hand-written and doctor has always reported a
#: template in it, so it stays in the set.
CREDENTIAL_FIELDS = SIGNING_REQUIRED_FIELDS + (
    "app_name", "uid", "vin", "refresh_token", "tee_id", "magic_number")

#: The refusal each blank required field earns. Keys mirror
#: :data:`SIGNING_REQUIRED_FIELDS`.
_BLANK_REFUSALS = {
    "app_secret": "app_secret is required — pass --app-secret or set it in the "
                  "credentials file (recovered values are per-platform)",
    "access_token": "access_token is required — the API is not usable anonymously",
    "device_id": "device_id is required — it seeds the XP-Client fingerprint "
                 "and is the key for unwrapping the TEE secret pool",
    "app_id": "app_id is required — it is the XP-Appid header; pass --app-id "
              "or set it in the credentials file",
    "refresh_token": "refresh_token is required — the XP-Authorization "
                     "envelope carries both tokens on the isNeedToken path",
}

#: A credential value containing either of these is a template, not a secret.
#: ``.env.example`` ships six angle-bracketed lines and the README's first
#: instruction is ``cp .env.example .env``, so the unmodified copy is a set of
#: non-empty strings that a truthiness check accepts and that then get signed
#: and sent. Nothing this package recovers (a token, a hex device id, a numeric
#: app id) can contain a bracket. Shared with :mod:`xpengmate.doctor`.
PLACEHOLDER_MARKERS = ("<", ">")


def blank_value(value: Optional[str]) -> bool:
    """True for an absent or whitespace-only text value.

    The one predicate every presence check in this package uses: the signing
    gate, ``doctor`` and ``cli check``. A whitespace-only value is refused by
    all three, so the three tools cannot disagree about whether a field is set.
    """
    return not (value or "").strip()


@dataclass
class Credentials:
    """Everything needed to sign and authorise a request.

    ``expires_at`` is epoch seconds when the
    producer knew it, ``None`` when it did not. ``degraded`` lists capabilities
    the producer could *not* supply — a risk-control header, say — so a
    consumer can see the gap instead of discovering it as a rejected request.
    """

    access_token: str = ""
    refresh_token: str = ""
    uid: str = ""
    vin: str = ""
    app_id: str = ""
    # XP-Brand is the human-facing app name, not the app id. The native
    # clients read it from AppEnv.getAppName() (AppUtils metadata), while
    # XP-Appid comes from AppEnv.getAppId() — two distinct values.
    app_name: str = "XPENG"
    app_secret: str = ""
    device_id: str = ""
    encryption_type: str = ""
    tee_id: str = ""
    magic_number: str = "XA"
    mqtt_account: str = ""
    # Operator's-own-broker subscribe shape (MQTT B inbound): configuration
    # only, never a car-side credential or endpoint value. ``topics`` is a
    # list of MQTT topic patterns from manual/JSON input or the environment
    # fallback in :func:`merge_env`.
    broker_url: str = ""
    topics: List[str] = field(default_factory=list)
    expires_at: Optional[float] = None
    degraded: List[str] = field(default_factory=list)
    _tee_pool: Optional[SecretKeyPool] = field(default=None, repr=False)
    # Set when ``tee_id`` came from a TEE blob's ``teeId``. That value is
    # authoritative: ``merge_env`` does not let ``XPENG_TEE_ID`` replace it.
    _tee_id_authoritative: bool = field(default=False, repr=False, compare=False)
    source: str = ""

    def __repr__(self) -> str:
        """Redacted so tokens never reach a log or a traceback.

        ``uid``, ``vin`` and ``device_id`` are printed deliberately. They are
        account identifiers, not secrets, and hiding them would remove the one
        thing needed to diagnose the commonest real fault — signing as the
        wrong account or the wrong car. The tokens and the app secret are the
        sensitive half, and those are withheld.
        """
        return (f"Credentials(uid={self.uid!r}, vin={self.vin!r}, "
                f"app_id={self.app_id!r}, device_id={self.device_id!r}, "
                f"expires_at={self.expires_at!r}, "
                f"degraded={len(self.degraded)}, "
                f"access_token=***, refresh_token=***, "
                f"tee_pool={'set' if self._tee_pool else 'unset'})")

    def __getstate__(self) -> NoReturn:
        """Refuse generic serialisation rather than let it leak.

        ``__repr__`` only governs ``repr()``; ``pickle``, ``copy.deepcopy`` and
        any framework that serialises state for caching or for handing work to
        another process all bypass it and would happily write both tokens to
        disk. Stripping them instead would be worse than refusing: the result
        is a ``Credentials`` that looks fine and then fails at signing time
        with an unrelated error.

        Note ``dataclasses.asdict`` is *not* intercepted here — it is an
        explicit deep copy chosen by the caller, and there is no hook a
        dataclass can offer. :attr:`token_map` is the one deliberate boundary
        where plaintext tokens are handed out, and it says so.
        """
        raise ConfigurationError(
            "Credentials cannot be pickled or deep-copied: it holds the "
            "access and refresh tokens, and both pickling and copy.deepcopy "
            "go around __repr__. Extract the fields you need explicitly, or "
            "use Credentials.token_map, which is the deliberate boundary "
            "where plaintext is handed out.")

    def require_signing_material(self) -> None:
        """Raise unless signing and authorisation are both possible.

        Every field in :data:`SIGNING_REQUIRED_FIELDS` must be non-blank: a
        whitespace-only value is as unusable as an absent one, and would
        otherwise be sent verbatim. Then every field in :data:`CREDENTIAL_FIELDS`
        is refused if it holds a template such as ``<access_token>``, required
        or not: an optional field that is sent is sent as literal text too.
        """
        missing = request_missing_fields(self)
        if missing:
            raise MissingCredentialsError(_BLANK_REFUSALS[missing[0]])
        for name in CREDENTIAL_FIELDS:
            value = getattr(self, name) or ""
            if any(marker in value for marker in PLACEHOLDER_MARKERS):
                raise MissingCredentialsError(
                    f"{name} 凭据为占位模板（仍含 .env.example 的尖括号文本），"
                    "不是真实值；替换为真实值后再签名或发送请求")

    def require_authorization(self) -> "SecretKeyPool":
        if self._tee_pool is None:
            raise MissingCredentialsError(
                "XP-Authorization needs the TEE secret key pool; supply "
                "tee_secret (WidgetTeeSecretKeyString) or a plain 'keys' JSON")
        return self._tee_pool

    @property
    def token_map(self) -> Dict[str, str]:
        return {
            "accessToken": self.access_token,
            "refreshToken": self.refresh_token,
        }


def from_dict(data: dict, source: str = "dict") -> Credentials:
    """Build credentials from a plain mapping (JSON file, paste, fixture).

    Accepts both the normalised field names and the raw App Group key names
    (see :data:`KEY_MAP`). Unknown keys are ignored; ``None`` values are
    skipped.
    """
    entries: Dict[str, str] = {}
    for raw_key, value in (data or {}).items():
        if value is None:
            continue
        text = value if isinstance(value, str) else json.dumps(value)
        entries[raw_key] = text
    return apply_entries(Credentials(source=source), entries, source)


def apply_entries(creds: Credentials, entries: Mapping[str, str],
                  source: str) -> Credentials:
    """Apply decoded ``raw_key -> text`` entries to ``creds``.

    The device id is resolved first and the TEE blob is parsed last, so the
    resulting pool never depends on where a key sits in the input. JSON, paste
    and a decrypted App Group plist all come through here and agree.
    """
    device_candidates: Dict[str, str] = {}
    tee_text: Optional[str] = None
    for raw_key, text in entries.items():
        if raw_key in DEVICE_ID_KEYS:
            device_candidates[raw_key] = text
            continue
        field_name = KEY_MAP.get(raw_key, raw_key)
        if field_name == "tee_secret":
            tee_text = text
        elif field_name == "tee_keys":
            if tee_text is None:
                tee_text = text
        elif field_name == "tee_id":
            # Blank means absent (README: "留空则省略"): stripped here, so the
            # envelope's `if tee_id` omits it rather than framing whitespace.
            creds.tee_id = text.strip()
        elif field_name == "topics":
            try:
                raw_topics = json.loads(text)
            except ValueError:
                raw_topics = None
            if isinstance(raw_topics, list):
                creds.topics = [str(t).strip() for t in raw_topics
                                if str(t).strip()]
            else:
                creds.topics = [t.strip() for t in text.split(",")
                                if t.strip()]
        elif field_name in INPUT_FIELDS:
            setattr(creds, field_name, text)
    for key in DEVICE_ID_KEYS:
        if device_candidates.get(key):
            creds.device_id = device_candidates[key]
            break
    if tee_text is not None:
        creds._tee_pool = parse_tee_secret_text(
            tee_text, creds, source, seen_keys=sorted(entries))
    return creds


#: Trailing bytes the device appends to the TEE payload: NUL, then 0x09. This is
#: the padding :func:`authz.load_secret_key_pool` strips from the encrypted blob.
_TEE_PADDING_CHARS = "\x00\x09"


def parse_tee_secret_text(text: str, creds: Credentials, source: str,
                          seen_keys: Sequence[str] = (),
                          ) -> Optional[SecretKeyPool]:
    """Interpret the ``WidgetTeeSecretKeyString`` payload.

    Three shapes are seen in practice: a JSON object with a ready ``keys``
    array, a JSON string holding such an object, or the doubly-encrypted
    ``secreteKey`` blob that needs ``device_id`` to unwrap. A payload that is
    not JSON at all is the device's integer-keyed literal, handed to
    :meth:`SecretKeyPool.from_json`, which owns the refusals for it.

    Unwrapping a JSON string is a loop, not a recursive call. Each unwrap
    yields strictly shorter text, so the loop terminates, and no input depth
    can exhaust the interpreter stack.
    """
    while True:
        text = (text or "").rstrip(_TEE_PADDING_CHARS)
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError, MemoryError):
            return SecretKeyPool.from_json(text)
        if not isinstance(parsed, str):
            break
        text = parsed
    if isinstance(parsed, dict):
        if "secreteKey" in parsed:
            blob_tee = str(parsed.get("teeId") or "").strip()
            if blob_tee:
                creds.tee_id = blob_tee
                creds._tee_id_authoritative = True
            if not creds.device_id:
                raise MissingCredentialsError(
                    "tee secret blob needs device_id to unwrap, and none of "
                    f"{', '.join(DEVICE_ID_KEYS)} was found. Keys present: "
                    f"{', '.join(seen_keys) or 'none'}. Supply device_id "
                    "alongside the blob.")
            return load_secret_key_pool(parsed["secreteKey"], creds.device_id)
        if "keys" in parsed:
            return SecretKeyPool.from_json(json.dumps(parsed))
    return SecretKeyPool.from_json(text)


def merge_env(creds: Credentials, environ: Optional[dict] = None) -> Credentials:
    """Overlay ``XPENG_*`` environment variables.

    Lets an operator keep the long-lived secrets out of a file while still
    supplying the per-run device id.

    Precedence for ``tee_id``, highest first:

    1. the ``teeId`` inside a TEE blob (``XPENG_TEE_KEYS_JSON`` here, or the
       file's ``tee_secret``). It is authoritative: ``XPENG_TEE_ID`` does not
       replace it, on either entry point. Deliberate, and locked by tests.
    2. ``XPENG_TEE_ID``, overlaid on the file's ``tee_id``.
    3. the file's ``tee_id``.

    A variable that is set but empty overrides nothing; so does a whitespace-only
    ``XPENG_TEE_ID``. A plain value with no TEE blob anywhere (``XPENG_TEE_ID``
    alone, say) yields no pool and raises nothing: ``doctor`` reports the missing
    pool as WARN, and the signing gate refuses only when a request is actually
    made.
    """
    env = environ if environ is not None else os.environ
    mapping = {
        "XPENG_ACCESS_TOKEN": "access_token",
        "XPENG_REFRESH_TOKEN": "refresh_token",
        "XPENG_UID": "uid",
        "XPENG_VIN": "vin",
        "XPENG_APP_ID": "app_id",
        "XPENG_APP_NAME": "app_name",
        "XPENG_APP_SECRET": "app_secret",
        "XPENG_DEVICE_ID": "device_id",
        "XPENG_TEE_ID": "tee_id",
        "XPENG_MAGIC_NUMBER": "magic_number",
        "XPENG_MQTT_ACCOUNT": "mqtt_account",
        "XPENG_MQTT_BROKER_URL": "broker_url",
    }
    for env_key, field_name in mapping.items():
        value = env.get(env_key)
        if field_name == "tee_id" and value is not None:
            value = value.strip()
        if not value:
            continue
        if field_name == "tee_id" and creds._tee_id_authoritative:
            continue
        setattr(creds, field_name, value)
    topics_env = env.get("XPENG_MQTT_TOPICS")
    if topics_env:
        parsed_topics = [t.strip() for t in topics_env.split(",")
                         if t.strip()]
        if parsed_topics:
            creds.topics = parsed_topics
    tee_text = env.get("XPENG_TEE_KEYS_JSON")
    if tee_text:
        # Same entry point as the App Group payload, so one device shape yields
        # one pool whichever way the operator supplies it.
        pool = parse_tee_secret_text(
            tee_text, creds, "environment (XPENG_TEE_KEYS_JSON)",
            seen_keys=sorted(name for name, value in env.items()
                             if value and name.startswith("XPENG_")))
        if pool is not None:
            creds._tee_pool = pool
    return creds


#: Fields :func:`write_credentials_file` always persists. When a TEE key
#: pool is present it is additionally written under ``tee_keys``.
_WRITTEN_FIELDS = (
    "access_token", "refresh_token", "uid", "vin", "app_id", "app_name",
    "app_secret", "device_id", "encryption_type", "tee_id", "magic_number",
    "mqtt_account", "broker_url", "topics",
)


def write_credentials_file(path: Union[str, Path], creds: Credentials) -> None:
    """Persist credentials to a user-named JSON file, mode ``0600``.

    This is the one deliberate plaintext boundary for the credential model: the
    operator asked for the file by path, and the file is created owner-only
    even when it already exists with looser permissions. Nothing else in the
    package writes credentials. When a TEE secret pool is present it is
    serialised under ``tee_keys`` in the standard ``{"keys": [{"key": ...}]}``
    shape so :func:`from_dict` round-trips it cleanly; an empty pool is
    refused rather than written silently.
    """
    payload: Dict[str, object] = {
        name: getattr(creds, name) for name in _WRITTEN_FIELDS
    }
    if creds._tee_pool is not None:
        keys = [bytes(key) for key in creds._tee_pool.keys]
        if not keys:
            raise ConfigurationError(
                "refusing to write an empty TEE secret pool to a credentials file")
        payload["tee_keys"] = {
            "keys": [{"key": base64.b64encode(key).decode("ascii")} for key in keys]
        }
    target = os.fspath(path)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    finally:
        if fd != -1:
            os.close(fd)
