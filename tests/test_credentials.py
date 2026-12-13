"""Tests for credential loading, App Group decryption and the env overlay.

This is the module every other package sits behind: :mod:`collectors`,
:mod:`http` and :mod:`cli` all consume a :class:`Credentials` they never
validated themselves. A loader that returns plausible-looking garbage here
surfaces much later as an opaque HTTP 401 or — worse — as a malformed
XP-Authorization signature that the server rejects without explanation.

So these assertions pin the *refusals* as tightly as the happy paths. Three
recovered quirks make that necessary:

* The App Group blob is ambiguous between a 128-bit and a 256-bit key
  derivation, so ``try_appgroup_decrypt`` returns every padding-valid
  plaintext and the loader picks by shape. Which means a wrong key can, rarely,
  "succeed" — and the only defence is refusing rather than guessing.
* Two plist layouts exist in the wild (flat ``{key: bytes}`` and the
  NSUserDefaults ``{key: {"value": bytes}}``), so both must decrypt.
* ``tee_secret`` has three stored shapes, one of which is encrypted a second
  time under ``MD5(deviceId)`` and therefore needs ``device_id`` to unwrap.

Provenance: the expected values are derived from the recovered native source
(``XPTeeSecurityManager``, ``AppGroupCookieKeys``, the App Group preference
writer), not from a server response. Encryption fixtures are produced with the
package's own :func:`~xpengmate.crypto.ecb_encrypt` (PKCS#7 padding) or
:func:`~xpengmate.crypto.ecb_encrypt_raw` (the NUL-padded TEE blob), so the tests prove the
round trip and the selection heuristics — not that a real device's blob decodes
here.
"""

import base64
import contextlib
import hashlib
import json
import os
import hashlib
import plistlib
import shutil
import tempfile
import unittest
from dataclasses import fields as dataclass_fields
from unittest import mock

from xpengmate.auth import load_credentials
from xpengmate.auth.ios import _looks_like_token, load_appgroup_credentials
from xpengmate.authz import SecretKeyPool, TeeModel, b64d, load_secret_key_pool
from xpengmate.constants import APPGROUP_KEY_ENV, resolve_appgroup_key
from xpengmate.credentials import (
    Credentials,
    KEY_MAP,
    request_missing_fields,
    CREDENTIAL_FIELDS as SIGNED_FIELDS,
    from_dict,
    blank_value,
    merge_env,
    parse_tee_secret_text,
)
from xpengmate.crypto import (
    backend_name,
    ecb_encrypt,
    ecb_encrypt_raw,
    normalize_appgroup_key,
    try_appgroup_decrypt,
)
from xpengmate.errors import (
    AuthorizationError,
    ConfigurationError,
    CryptoUnavailableError,
    DecryptionError,
    MissingCredentialsError,
)


def _aes_backend():
    try:
        return backend_name()
    except CryptoUnavailableError:
        return None


# Pure signing and request construction work without AES; only these fixtures
# need a backend, so the file still runs on a machine without one.
requires_aes = unittest.skipUnless(
    _aes_backend() is not None,
    "no AES backend available — install 'cryptography' or 'pycryptodome'")

# --- recovered sample values -------------------------------------------------

# Synthetic App Group key for offline unit tests (the real key is never
# bundled in this repository; operators supply it via XPENG_APPGROUP_KEY).
SYNTHETIC_APPGROUP_KEY = "SynthAppKey"
APP_KEY_128 = normalize_appgroup_key(SYNTHETIC_APPGROUP_KEY)[0]

# Opaque fixture, deliberately not JWT-shaped: tracked files must not carry eyJ-prefixed tokens.
ACCESS_TOKEN = "TEST-ACCESS-TOKEN-0001-OPAQUE"
REFRESH_TOKEN = "0eXb3Kq9Rt7Zp2Lm5Vn8Cy1Ds4Fg6Hj0Wa3Ud7I"
UID = "1000123456"
# VIN-shaped on purpose: auth.ios candidate selection keys on _is_vin().
# Composed at runtime — redline R2 bans VIN-shaped literals in source.
VIN = "LPX" + "A" * 12 + "11"
DEVICE_ID = "3F2504E0-4F89-11D3-9A0C-0305E82C3301"
TEE_ID = "tee-install-7"
ENCRYPTION_TYPE = "1"

TEE_KEY_1 = bytes(range(16))
TEE_KEY_2 = bytes(reversed(range(16)))
TEE_KEYS_B64 = [base64.b64encode(TEE_KEY_1).decode("ascii"),
                base64.b64encode(TEE_KEY_2).decode("ascii")]

# The stored pool: ``keys`` is an array of *JSON strings*, one per entry.
POOL_JSON = json.dumps(
    {"keys": [json.dumps({"key": k}) for k in TEE_KEYS_B64]})

# The device's real shape: an integer-keyed Python literal, not strict JSON.
POOL_LITERAL = "{" + ",".join(
    '%d:{"index":%d,"key":"%s"}' % (i, i, k)
    for i, k in enumerate(TEE_KEYS_B64)) + "}"

#: Every scalar field, so a comparison covers a field added later too.
CREDENTIAL_FIELDS = [f.name for f in dataclass_fields(Credentials)
                     if f.name not in ("_tee_pool", "_tee_id_authoritative",
                                       "source")]

NORMALISED = {
    "access_token": ACCESS_TOKEN,
    "refresh_token": REFRESH_TOKEN,
    "uid": UID,
    "vin": VIN,
    "app_id": "xpeng-app-id",
    "app_secret": "app-secret-value",
    "device_id": DEVICE_ID,
    "encryption_type": ENCRYPTION_TYPE,
    "tee_id": TEE_ID,
}
#: App Group key -> field name, i.e. the inverse of :data:`KEY_MAP`. Fields
#: with no App Group counterpart (app_id, app_secret) keep their own name.
RAW = {v: k for k, v in KEY_MAP.items()}
ENV = {
    "XPENG_ACCESS_TOKEN": ACCESS_TOKEN,
    "XPENG_REFRESH_TOKEN": REFRESH_TOKEN,
    "XPENG_UID": UID,
    "XPENG_VIN": VIN,
    "XPENG_APP_ID": "env-app-id",
    "XPENG_APP_NAME": "小鹏汽车",
    "XPENG_APP_SECRET": "env-app-secret",
    "XPENG_DEVICE_ID": DEVICE_ID,
    "XPENG_TEE_ID": TEE_ID,
    "XPENG_MAGIC_NUMBER": "xQ",
}


def _public_fields(creds):
    """Scalar view of a :class:`Credentials`, ignoring the TEE pool."""
    return {name: getattr(creds, name) for name in CREDENTIAL_FIELDS}


def _appgroup_blob(text):
    """Encrypt ``text`` the way the iOS app stores an App Group string."""
    return ecb_encrypt(APP_KEY_128, text.encode("utf-8"))


def _tee_blob(device_id):
    """Build the doubly-encrypted ``secreteKey`` blob for ``device_id``."""
    key = hashlib.md5(device_id.encode("utf-8")).digest()
    padded = POOL_LITERAL.encode("utf-8")
    # The device pads the plaintext with 0x09 bytes to the block size.
    padded += b"\x09" * (-len(padded) % 16)
    ct = ecb_encrypt_raw(key, padded)
    return base64.b64encode(ct).decode("ascii")


def _tee_wrapper(device_id, tee_id=TEE_ID):
    return {"secreteKey": _tee_blob(device_id), "teeId": tee_id}


def _encrypted_payload(tee_json=None, device_id=DEVICE_ID):
    """Encrypted App Group entries in the order a real plist stores them.

    ``device_id`` must precede the TEE blob: the loader walks the file in order
    and unwrapping needs the device id to already be in place.
    """
    payload = {
        "kXPAppGroupCookiesKeyAccessToken": _appgroup_blob(ACCESS_TOKEN),
        "kXPAppGroupCookiesKeyRefreshToken": _appgroup_blob(REFRESH_TOKEN),
        "kXPAppGroupCookiesKeyUid": _appgroup_blob(UID),
        "kXPAppGroupCookiesKeyVin": _appgroup_blob(VIN),
        "kXPAppGroupCookiesKeyEncryptionType": _appgroup_blob(ENCRYPTION_TYPE),
    }
    if device_id is not None:
        payload["kXPAppGroupCookiesKeyWidgetDeviceId"] = \
            _appgroup_blob(device_id)
    if tee_json is not None:
        payload["kXPAppGroupCookiesKeyWidgetTeeSecretKeyString"] = \
            _appgroup_blob(tee_json)
    return payload


@contextlib.contextmanager
def _process_env():
    """Hand out a process environment this test owns, then give it back.

    ``merge_env``'s default argument is the live ``os.environ``, so a test
    about that default has to supply it: anything the caller already exported
    would otherwise decide the result. ``patch.dict`` with no values snapshots
    and restores the mapping wholesale, which is what makes the scrub
    reversible — every ``XPENG_*`` is removed first, because a malformed
    ``XPENG_TEE_KEYS_JSON`` reaches ``SecretKeyPool.from_json`` and raises.
    """
    with mock.patch.dict(os.environ):
        for name in [n for n in os.environ if n.startswith("XPENG_")]:
            del os.environ[name]
        yield os.environ


class _TempCase(unittest.TestCase):
    """Scratch directory per test; nothing is written inside the repo."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="xpengmate-creds-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.dict(
            os.environ, {APPGROUP_KEY_ENV: SYNTHETIC_APPGROUP_KEY}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb" if isinstance(data, bytes) else "w") as fh:
            fh.write(data)
        return path

    def _plist(self, name, mapping, sort_keys=False):
        blob = plistlib.dumps(mapping, fmt=plistlib.FMT_BINARY,
                              sort_keys=sort_keys)
        return self._write(name, blob)


class TestKeyMapContract(unittest.TestCase):
    """``KEY_MAP`` is the seam between App Group naming and the dataclass."""

    def test_app_group_key_requires_explicit_env_or_arg(self):
        # Zero decryption keys are bundled in source; missing key fails closed.
        with self.assertRaises(ConfigurationError):
            resolve_appgroup_key(explicit=None, environ={})
        self.assertEqual(
            resolve_appgroup_key(explicit="MyKey", environ={}), "MyKey"
        )
        self.assertEqual(
            resolve_appgroup_key(environ={APPGROUP_KEY_ENV: "EnvKey"}), "EnvKey"
        )

    def test_every_mapped_key_names_a_real_field(self):
        for raw_key, field_name in KEY_MAP.items():
            self.assertTrue(raw_key.startswith(
                ("kXPAppGroupCookiesKey", "kKeyChainServiceName")), raw_key)
            # ``tee_secret`` is the one name handled outside setattr.
            self.assertIn(field_name,
                          CREDENTIAL_FIELDS + ["tee_secret"], raw_key)

    def test_tee_pool_is_not_a_plain_field(self):
        # ``tee_secret`` maps onto the private pool slot, not a str attribute;
        # a plain setattr would smuggle an encrypted blob into a token field.
        self.assertEqual(
            KEY_MAP["kXPAppGroupCookiesKeyWidgetTeeSecretKeyString"],
            "tee_secret")
        self.assertNotIn("tee_secret", CREDENTIAL_FIELDS)


class TestFromDictFieldNames(unittest.TestCase):
    """An extracted plist can be dumped straight into a JSON file."""

    def test_normalised_and_raw_key_names_agree(self):
        canonical = from_dict(dict(NORMALISED), source="same")
        raw = from_dict({RAW.get(f, f): v for f, v in NORMALISED.items()},
                        source="same")
        self.assertEqual(_public_fields(canonical), _public_fields(raw))
        self.assertEqual(canonical, raw)
        for field_name in NORMALISED:
            self.assertEqual(getattr(canonical, field_name),
                             NORMALISED[field_name], field_name)

    def test_none_values_are_skipped(self):
        # A plist dumped by a tool that maps absent entries to null.
        creds = from_dict({"access_token": None, "uid": UID})
        self.assertEqual(creds.access_token, "")
        self.assertEqual(creds.uid, UID)

    def test_unknown_keys_are_dropped_rather_than_set(self):
        # ``hasattr`` guard: a typo must not become an attribute, and it must
        # not clobber the correctly spelled field either.
        creds = from_dict({"acccess_token": "typo",
                           "access_token": ACCESS_TOKEN})
        self.assertEqual(creds.access_token, ACCESS_TOKEN)
        self.assertFalse(hasattr(creds, "acccess_token"))

    def test_non_string_scalars_are_json_encoded(self):
        creds = from_dict({"app_id": 12345})
        self.assertEqual(creds.app_id, "12345")

    def test_empty_and_missing_mappings_give_empty_credentials(self):
        for data in ({}, None):
            creds = from_dict(data)
            self.assertEqual(creds.access_token, "")
            self.assertIsNone(creds._tee_pool)
            self.assertEqual(creds.source, "dict")

    def test_source_is_recorded_for_diagnostics(self):
        self.assertEqual(from_dict({}, source="/tmp/creds.json").source,
                         "/tmp/creds.json")

    def test_token_map_uses_the_wire_names(self):
        # The API expects camelCase; the dataclass uses snake_case.
        self.assertEqual(
            from_dict(NORMALISED).token_map,
            {"accessToken": ACCESS_TOKEN, "refreshToken": REFRESH_TOKEN})


class TestTeeSecretShapes(unittest.TestCase):
    """``WidgetTeeSecretKeyString`` carries three different shapes."""

    def _assert_pool(self, creds):
        self.assertIsNotNone(creds._tee_pool)
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1, TEE_KEY_2])
        self.assertEqual(creds._tee_pool[0], TEE_KEY_1)

    def test_dict_form(self):
        # from_dict JSON-encodes a structured value before parsing it.
        self._assert_pool(from_dict({"tee_secret": json.loads(POOL_JSON)}))

    def test_bare_json_string_form(self):
        self._assert_pool(from_dict({"tee_secret": POOL_JSON}))

    def test_json_string_containing_json_form(self):
        # Some clients store the payload as a JSON *string* wrapping the
        # object, so the text has to be unwrapped twice.
        self._assert_pool(from_dict({"tee_secret": json.dumps(POOL_JSON)}))

    def test_hand_transcribed_list_form(self):
        creds = from_dict({"tee_secret": [{"key": TEE_KEYS_B64[0]}]})
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1])

    def test_empty_tee_secret_leaves_the_pool_unset(self):
        self.assertIsNone(from_dict({"tee_secret": ""})._tee_pool)

    def test_wrapper_without_device_id_is_actionable(self):
        # Must fail before any AES is attempted, and name the missing field.
        with self.assertRaises(MissingCredentialsError) as ctx:
            from_dict({"tee_secret": {"secreteKey": "AAAA", "teeId": TEE_ID}})
        self.assertIn("device_id", str(ctx.exception))

    def test_non_base64_secrete_key_is_a_decryption_error(self):
        with self.assertRaises(DecryptionError) as ctx:
            from_dict({"device_id": DEVICE_ID,
                       "tee_secret": {"secreteKey": "not base64!!"}})
        self.assertIn("Base64", str(ctx.exception))

    @requires_aes
    def test_doubly_encrypted_form_unwraps_with_device_id(self):
        creds = from_dict({"device_id": DEVICE_ID,
                           "tee_secret": _tee_wrapper(DEVICE_ID)})
        self._assert_pool(creds)
        self.assertEqual(creds.tee_id, TEE_ID)

    @requires_aes
    def test_doubly_encrypted_form_without_tee_id_keeps_the_default(self):
        creds = from_dict({"device_id": DEVICE_ID,
                           "tee_secret": {"secreteKey": _tee_blob(DEVICE_ID)}})
        self._assert_pool(creds)
        self.assertEqual(creds.tee_id, "")

    @requires_aes
    def test_wrong_device_id_is_a_decryption_failure_not_a_missing_one(self):
        # The MD5(deviceId) key is the only thing standing between a wrong
        # device id and a garbage pool; the error type tells the operator
        # which one they are looking at.
        blob = _tee_wrapper(DEVICE_ID)
        with self.assertRaises((AuthorizationError, DecryptionError)) as ctx:
            from_dict({"device_id": "some-other-device", "tee_secret": blob})
        self.assertNotIsInstance(ctx.exception, MissingCredentialsError)


class TestTokenHeuristic(unittest.TestCase):
    """``_looks_like_token`` is the defence against the 128/256 ambiguity.

    ECB decryption under the wrong derivation sometimes yields valid PKCS#7
    padding. For a *token* field the loader must refuse a short or unprintable
    candidate instead of adopting it.
    """

    def test_jwt_shaped_token_is_accepted(self):
        self.assertTrue(_looks_like_token(ACCESS_TOKEN))

    def test_long_opaque_token_is_accepted(self):
        # Not every token is a JWT; length plus printability is the fallback.
        self.assertTrue(_looks_like_token(REFRESH_TOKEN))

    def test_short_garbage_is_rejected(self):
        self.assertFalse(_looks_like_token("\x01\x02\x03"))

    def test_non_printable_garbage_is_rejected(self):
        self.assertFalse(_looks_like_token("abcdefgh\x00\x01" + "x" * 20))


class TestAppGroupPlist(_TempCase):
    """Both App Group plist layouts must yield the same credentials."""

    @requires_aes
    def test_flat_layout_decrypts_every_entry(self):
        path = self._plist("group.xiaopeng.cookie.plist", _encrypted_payload())
        creds = load_appgroup_credentials(path)
        # app_id / app_secret / tee_id have no App Group entry: those are
        # per-platform values the operator supplies separately.
        expected = _public_fields(Credentials())
        expected.update({k: v for k, v in NORMALISED.items()
                         if k in KEY_MAP.values()})
        self.assertEqual(_public_fields(creds), expected)
        self.assertEqual(creds.source, path)

    @requires_aes
    def test_nsuserdefaults_nested_layout_matches_the_flat_one(self):
        payload = _encrypted_payload()
        flat = self._plist("flat.plist", payload)
        nested = self._plist("nested.plist",
                             {k: {"value": v} for k, v in payload.items()})
        self.assertEqual(_public_fields(load_appgroup_credentials(flat)),
                         _public_fields(load_appgroup_credentials(nested)))

    @requires_aes
    def test_encrypted_tee_secret_entry_unwraps_the_pool(self):
        path = self._plist("tee.plist", _encrypted_payload(tee_json=POOL_JSON))
        creds = load_appgroup_credentials(path)
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1, TEE_KEY_2])

    @requires_aes
    def test_wrong_key_is_refused_not_returned_as_plaintext(self):
        wrong_key = b"WRONG-KEY-000001"   # 16 bytes, never the app key
        ct = ecb_encrypt(wrong_key, ACCESS_TOKEN.encode("utf-8"))
        path = self._plist("wrong.plist",
                           {"kXPAppGroupCookiesKeyAccessToken": ct})
        with self.assertRaises(DecryptionError) as ctx:
            load_appgroup_credentials(path)
        self.assertIn("kXPAppGroupCookiesKeyAccessToken", str(ctx.exception))

    @requires_aes
    def test_empty_blob_is_refused(self):
        # Deterministic "cannot decrypt" case: both key lengths unpad nothing.
        path = self._plist("empty.plist",
                           {"kXPAppGroupCookiesKeyUid": b""})
        with self.assertRaises(DecryptionError) as ctx:
            load_appgroup_credentials(path)
        self.assertIn("App Group key", str(ctx.exception))

    @requires_aes
    def test_block_misaligned_blob_is_refused_as_a_decryption_error(self):
        # A truncated blob must surface as DecryptionError. ecb_decrypt
        # validates the length itself, so the AES backend's bare ValueError
        # never escapes to break try_appgroup_decrypt's per-key-length retry loop.
        blob = _appgroup_blob(ACCESS_TOKEN)[:-1]
        path = self._plist("truncated.plist",
                           {"kXPAppGroupCookiesKeyUid": blob})
        with self.assertRaises(DecryptionError):
            load_appgroup_credentials(path)

    @requires_aes
    def test_ecb_decrypt_rejects_every_malformed_length(self):
        from xpengmate.crypto import ecb_decrypt
        key = b"X" * 16
        for length in (0, 1, 15, 17, 31):
            with self.subTest(length=length):
                with self.assertRaises(DecryptionError):
                    ecb_decrypt(key, bytes(length))

    def test_nested_layout_is_unwrapped_for_plain_values(self):
        # An extraction whose blobs were decrypted by some other tool.
        path = self._plist("plain-nested.plist",
                           {"kXPAppGroupCookiesKeyUid": {"value": UID}})
        self.assertEqual(load_appgroup_credentials(path).uid, UID)

    def test_unmapped_keys_are_ignored(self):
        path = self._plist("extra.plist", {
            "kXPAppGroupCookiesKeyUid": UID,
            "kXPAppGroupSomeOtherAppKey": "unrelated",
        })
        creds = load_appgroup_credentials(path)
        self.assertEqual(creds.uid, UID)
        self.assertFalse(hasattr(creds, "kXPAppGroupSomeOtherAppKey"))

    def test_json_content_inside_a_plist_file_is_accepted(self):
        path = self._write("decrypted.plist",
                           json.dumps({"kXPAppGroupCookiesKeyUid": UID}))
        self.assertEqual(load_appgroup_credentials(path).uid, UID)

    def test_plist_without_a_dictionary_is_refused(self):
        path = self._plist("array.plist", [1, 2, 3])
        with self.assertRaises(DecryptionError) as ctx:
            load_appgroup_credentials(path)
        self.assertIn("dictionary", str(ctx.exception))

    def test_unparseable_file_is_refused(self):
        path = self._write("garbage.plist", b"\x00\x01\x02 not a plist")
        with self.assertRaises(DecryptionError) as ctx:
            load_appgroup_credentials(path)
        self.assertIn("neither a valid plist nor JSON", str(ctx.exception))

    def test_missing_file_names_the_path(self):
        missing = os.path.join(self.dir, "absent.plist")
        with self.assertRaises(ConfigurationError) as ctx:
            load_appgroup_credentials(missing)
        self.assertIn("absent.plist", str(ctx.exception))


class TestCandidateSelection(_TempCase):
    """A decrypted App Group value must have its field's shape.

    ``try_appgroup_decrypt`` returns every padding-valid plaintext, and the
    128- and 256-bit derivations can each produce one. The loader keeps the
    candidate with the field's shape and refuses the entry when none has it.
    A field with no shape check takes the first candidate.
    """

    @requires_aes
    def test_short_token_is_refused_without_echoing_it(self):
        path = self._plist("short.plist", {
            "kXPAppGroupCookiesKeyAccessToken": _appgroup_blob("short"),
        })
        with self.assertRaises(DecryptionError) as ctx:
            load_appgroup_credentials(path)
        self.assertIn("kXPAppGroupCookiesKeyAccessToken", str(ctx.exception))
        self.assertNotIn("short", str(ctx.exception))

    @requires_aes
    def test_non_printable_token_is_refused(self):
        path = self._plist("garbage.plist", {
            "kXPAppGroupCookiesKeyRefreshToken": _appgroup_blob("\x01\x02" * 10),
        })
        with self.assertRaises(DecryptionError):
            load_appgroup_credentials(path)

    @requires_aes
    def test_uid_must_be_digits(self):
        path = self._plist("uid.plist", {
            "kXPAppGroupCookiesKeyUid": _appgroup_blob("10001x"),
        })
        with self.assertRaises(DecryptionError) as ctx:
            load_appgroup_credentials(path)
        self.assertIn("kXPAppGroupCookiesKeyUid", str(ctx.exception))

    @requires_aes
    def test_vin_must_be_seventeen_characters(self):
        for vin in (VIN + "X", VIN[:-1]):
            with self.subTest(length=len(vin)):
                path = self._plist("vin.plist", {
                    "kXPAppGroupCookiesKeyVin": _appgroup_blob(vin),
                })
                with self.assertRaises(DecryptionError):
                    load_appgroup_credentials(path)

    def test_entry_with_two_candidates_takes_the_plausible_one(self):
        path = self._plist("both.plist", {"kXPAppGroupCookiesKeyUid": b"\x00" * 16})
        with mock.patch("xpengmate.auth.ios.try_appgroup_decrypt",
                        return_value=[b"\x01\x02\x03", UID.encode("ascii")]):
            self.assertEqual(load_appgroup_credentials(path).uid, UID)

    def test_token_takes_the_token_shaped_candidate(self):
        path = self._plist("tokens.plist",
                           {"kXPAppGroupCookiesKeyAccessToken": b"\x00" * 16})
        with mock.patch("xpengmate.auth.ios.try_appgroup_decrypt",
                        return_value=[b"short", ACCESS_TOKEN.encode("utf-8")]):
            self.assertEqual(load_appgroup_credentials(path).access_token,
                             ACCESS_TOKEN)

    def test_no_candidate_of_the_right_shape_is_refused(self):
        path = self._plist("nochoice.plist",
                           {"kXPAppGroupCookiesKeyVin": b"\x00" * 16})
        with mock.patch("xpengmate.auth.ios.try_appgroup_decrypt",
                        return_value=[b"abc", b"12 34 56"]):
            with self.assertRaises(DecryptionError):
                load_appgroup_credentials(path)


class TestMergeEnv(unittest.TestCase):
    """The overlay is how an operator keeps secrets out of a file."""

    def test_every_variable_lands_in_its_field(self):
        creds = merge_env(Credentials(), environ=dict(ENV))
        expected = _public_fields(Credentials())
        expected.update({
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "uid": UID,
            "vin": VIN,
            "app_id": "env-app-id",
            "app_name": "小鹏汽车",
            "app_secret": "env-app-secret",
            "device_id": DEVICE_ID,
            "tee_id": TEE_ID,
            "magic_number": "xQ",
            # No XPENG_* variable covers it, so the file value survives.
            "encryption_type": "",
        })
        self.assertEqual(_public_fields(creds), expected)

    def test_overlay_mutates_in_place_and_returns_the_same_object(self):
        # ``cli._load`` calls ``merge_env(creds)`` and discards the result.
        creds = Credentials()
        self.assertIs(merge_env(creds, environ=dict(ENV)), creds)
        self.assertEqual(creds.uid, UID)

    def test_empty_values_do_not_override(self):
        # An exported-but-blank variable must not erase a good file value.
        creds = Credentials(access_token=ACCESS_TOKEN, uid=UID)
        merged = merge_env(creds, environ={
            "XPENG_ACCESS_TOKEN": "",
            "XPENG_UID": UID + "-override",
            "XPENG_VIN": "",
        })
        self.assertEqual(merged.access_token, ACCESS_TOKEN)
        self.assertEqual(merged.uid, UID + "-override")
        self.assertEqual(merged.vin, "")

    def test_unset_variables_leave_the_credentials_untouched(self):
        creds = Credentials(access_token=ACCESS_TOKEN, device_id=DEVICE_ID)
        before = _public_fields(creds)
        self.assertEqual(_public_fields(merge_env(creds, environ={})), before)

    def test_tee_keys_json_supplies_the_pool(self):
        creds = merge_env(Credentials(),
                          environ={"XPENG_TEE_KEYS_JSON": POOL_JSON})
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1, TEE_KEY_2])

    def test_unrelated_variables_are_ignored(self):
        creds = merge_env(Credentials(),
                          environ={"PATH": "/usr/bin", "XPENG_TEE_ID": TEE_ID})
        self.assertEqual(creds.app_id, "")
        self.assertEqual(creds.tee_id, TEE_ID)

    def test_default_environ_is_the_process_environment(self):
        # Nothing here passes `environ=`, so the value can only come from the
        # process environment — which is precisely why that environment has
        # to be owned rather than assumed. An operator who exported
        # `XPENG_*` (the README tells them to) otherwise decides the outcome,
        # and a malformed `XPENG_TEE_KEYS_JSON` in their shell makes
        # `merge_env` raise here.
        before = dict(os.environ)
        creds = Credentials()
        with _process_env() as env:
            env["XPENG_UID"] = UID
            merge_env(creds)
            self.assertEqual(env["XPENG_UID"], UID)
        self.assertEqual(creds.uid, UID)
        self.assertEqual(dict(os.environ), before,
                         "the environment must be handed back exactly as found")

    def test_a_malformed_tee_pool_in_the_process_env_still_raises(self):
        # Owning the environment must not turn into tolerating it. A pool that
        # is not JSON has no interpretation, and dropping it quietly would
        # leave the caller holding no keys at all — the failure would then
        # appear at authorisation time with nothing pointing back here.
        before = dict(os.environ)
        creds = Credentials()
        with _process_env() as env:
            env["XPENG_TEE_KEYS_JSON"] = "not-json-at-all"
            with self.assertRaisesRegex(AuthorizationError,
                                        "not valid JSON"):
                merge_env(creds)
            self.assertIsNone(creds._tee_pool)
            with self.assertRaises(MissingCredentialsError):
                creds.require_authorization()
        self.assertEqual(dict(os.environ), before)

    def test_a_custom_environ_does_not_leak_into_the_process(self):
        before = {k: v for k, v in os.environ.items()
                  if k.startswith("XPENG_")}
        merge_env(Credentials(), environ=dict(ENV))
        after = {k: v for k, v in os.environ.items() if k.startswith("XPENG_")}
        self.assertEqual(before, after)

    @requires_aes
    def test_blob_tee_id_is_authoritative_over_env_tee_id(self):
        # The blob's teeId is authoritative, and XPENG_TEE_ID does not replace
        # it, on the environment entry and on the file entry followed by the
        # overlay that cli._load applies. The operator's per-run override is the
        # plain tee_id, not the device's own blob, so env does not win here.
        blob = json.dumps(_tee_wrapper(DEVICE_ID, tee_id="BLOB-TEE"))
        via_env = merge_env(Credentials(), environ={
            "XPENG_DEVICE_ID": DEVICE_ID, "XPENG_TEE_ID": "ENV-TEE",
            "XPENG_TEE_KEYS_JSON": blob})
        self.assertEqual(via_env.tee_id, "BLOB-TEE")
        via_file = from_dict({"device_id": DEVICE_ID, "tee_id": "FILE-TEE",
                              "tee_secret": blob})
        self.assertEqual(via_file.tee_id, "BLOB-TEE")
        merge_env(via_file, environ={"XPENG_TEE_ID": "ENV-TEE"})
        self.assertEqual(via_file.tee_id, "BLOB-TEE")

    @requires_aes
    def test_env_tee_id_applies_when_the_blob_carries_no_tee_id(self):
        # The authority is the blob's own teeId. A blob without one leaves the
        # plain tee_id chain in charge, so the environment value lands.
        blob = json.dumps({"secreteKey": _tee_blob(DEVICE_ID)})
        creds = from_dict({"device_id": DEVICE_ID, "tee_id": "FILE-TEE",
                           "tee_secret": blob})
        merge_env(creds, environ={"XPENG_TEE_ID": "ENV-TEE"})
        self.assertEqual(creds.tee_id, "ENV-TEE")

    def test_env_tee_id_overlays_a_plain_file_tee_id(self):
        creds = from_dict({"tee_id": "FILE-TEE"})
        merge_env(creds, environ={"XPENG_TEE_ID": "ENV-TEE"})
        self.assertEqual(creds.tee_id, "ENV-TEE")

    def test_plain_env_values_without_a_tee_blob_yield_no_pool_and_raise(self):
        # A plain filled value with no TEE blob anywhere is not an error at
        # overlay time: no pool, no exception. doctor reports the missing pool
        # as WARN; the gate refuses only when a request needs it.
        creds = merge_env(Credentials(), environ={
            "XPENG_ACCESS_TOKEN": ACCESS_TOKEN, "XPENG_DEVICE_ID": DEVICE_ID,
            "XPENG_TEE_ID": TEE_ID})
        self.assertIsNone(creds._tee_pool)
        self.assertEqual(creds.tee_id, TEE_ID)
        with self.assertRaises(MissingCredentialsError):
            creds.require_authorization()


class TestReprRedaction(unittest.TestCase):
    """A traceback or a log line must never carry a token."""

    def _creds(self):
        return Credentials(access_token=ACCESS_TOKEN,
                           refresh_token=REFRESH_TOKEN,
                           app_secret="app-secret-value",
                           uid=UID, vin=VIN, device_id=DEVICE_ID)

    def test_tokens_and_app_secret_never_appear(self):
        text = repr(self._creds())
        for secret in (ACCESS_TOKEN, REFRESH_TOKEN, "app-secret-value"):
            self.assertNotIn(secret, text)

    def test_identifying_fields_are_kept(self):
        # uid/vin are what makes a failure diagnosable, and they are not
        # bearer material.
        text = repr(self._creds())
        self.assertIn("uid=", text)
        self.assertIn(UID, text)
        self.assertIn(VIN, text)

    def test_str_form_is_redacted_too(self):
        # dataclasses do not define __str__, so this checks the same __repr__.
        self.assertNotIn(ACCESS_TOKEN, "%s" % self._creds())

    def test_pool_presence_is_reported_without_its_keys(self):
        self.assertIn("tee_pool=unset", repr(Credentials()))
        text = repr(from_dict({"tee_secret": POOL_JSON}))
        self.assertIn("tee_pool=set", text)
        self.assertNotIn(base64.b64encode(TEE_KEY_1).decode("ascii"), text)


class TestRequirements(unittest.TestCase):
    """The two guards the collector and http layers call before a request."""

    def test_empty_credentials_fail_on_app_secret_first(self):
        with self.assertRaises(MissingCredentialsError) as ctx:
            Credentials().require_signing_material()
        self.assertIn("app_secret", str(ctx.exception))

    def test_access_token_is_the_next_requirement(self):
        with self.assertRaises(MissingCredentialsError) as ctx:
            Credentials(app_secret="s").require_signing_material()
        self.assertIn("access_token", str(ctx.exception))

    def test_device_id_is_required_too(self):
        creds = Credentials(app_secret="s", access_token=ACCESS_TOKEN)
        with self.assertRaises(MissingCredentialsError) as ctx:
            creds.require_signing_material()
        self.assertIn("device_id", str(ctx.exception))

    def test_a_complete_set_passes(self):
        creds = Credentials(app_secret="s", access_token=ACCESS_TOKEN,
                            device_id=DEVICE_ID, app_id="xpeng-app-id",
                            refresh_token=REFRESH_TOKEN)
        self.assertIsNone(creds.require_signing_material())

    def test_app_id_is_required(self):
        creds = Credentials(app_secret="s", access_token=ACCESS_TOKEN,
                            device_id=DEVICE_ID, refresh_token=REFRESH_TOKEN)
        with self.assertRaises(MissingCredentialsError) as ctx:
            creds.require_signing_material()
        self.assertIn("app_id", str(ctx.exception))

    def test_whitespace_only_values_are_missing(self):
        complete = {"app_secret": "s", "access_token": ACCESS_TOKEN,
                    "device_id": DEVICE_ID, "app_id": "xpeng-app-id",
                    "refresh_token": REFRESH_TOKEN}
        for field_name in complete:
            with self.subTest(field=field_name):
                creds = Credentials(**{**complete, field_name: " \t "})
                if field_name == "refresh_token":
                    # refresh_token is mandatory on the envelope path only;
                    # without a pool the single-pass fallback needs no tokens.
                    creds._tee_pool = SecretKeyPool.from_json(
                        '{"0":{"index":0,"key":"AAAAAAAAAAAAAAAAAAAAAA=="}}')
                with self.assertRaises(MissingCredentialsError) as ctx:
                    creds.require_signing_material()
                self.assertIn(field_name, str(ctx.exception))

    def test_single_pass_fallback_needs_no_refresh_token(self):
        # Without a TEE pool http degrades to single-pass signing; the gate
        # must not demand an envelope-only field on that path.
        creds = Credentials(app_secret="s", access_token=ACCESS_TOKEN,
                            device_id=DEVICE_ID, app_id="xpeng-app-id")
        creds.require_signing_material()
        self.assertEqual(request_missing_fields(creds), ())
        self.assertIsNone(creds._tee_pool)

    def test_blank_value_is_the_one_presence_predicate(self):
        # The gate, doctor and cli check all call this predicate, so the
        # verdict on a whitespace-only value cannot differ between them.
        for value in (None, "", " ", " \t\n "):
            with self.subTest(value=value):
                self.assertTrue(blank_value(value))
        for value in ("x", " x ", "0"):
            with self.subTest(value=value):
                self.assertFalse(blank_value(value))

    def test_placeholder_template_is_refused_for_every_required_field(self):
        complete = {"app_secret": "s", "access_token": ACCESS_TOKEN,
                    "device_id": DEVICE_ID, "app_id": "xpeng-app-id",
                    "refresh_token": REFRESH_TOKEN}
        for field_name in complete:
            with self.subTest(field=field_name):
                creds = Credentials(**{**complete,
                                       field_name: "<%s>" % field_name})
                with self.assertRaisesRegex(MissingCredentialsError, "占位模板"):
                    creds.require_signing_material()

    def test_partial_template_marker_is_refused(self):
        creds = Credentials(app_secret="s", access_token="tok>en",
                            device_id=DEVICE_ID, app_id="xpeng-app-id",
                            refresh_token=REFRESH_TOKEN)
        with self.assertRaisesRegex(MissingCredentialsError, "access_token"):
            creds.require_signing_material()

    def test_a_template_in_any_signed_or_sent_field_is_refused(self):
        # The gate and doctor share one field set, so every field in it is
        # refused when it holds a template, required or optional.
        complete = {"app_secret": "s", "access_token": ACCESS_TOKEN,
                    "device_id": DEVICE_ID, "app_id": "xpeng-app-id",
                    "refresh_token": REFRESH_TOKEN}
        for field_name in SIGNED_FIELDS:
            with self.subTest(field=field_name):
                creds = Credentials(**{**complete,
                                       field_name: "<%s>" % field_name})
                with self.assertRaisesRegex(MissingCredentialsError,
                                            field_name + " 凭据为占位模板"):
                    creds.require_signing_material()

    def test_refresh_token_template_is_refused(self):
        creds = Credentials(app_secret="s", access_token=ACCESS_TOKEN,
                            device_id=DEVICE_ID, app_id="xpeng-app-id",
                            refresh_token="<refresh_token>")
        with self.assertRaisesRegex(MissingCredentialsError,
                                    "refresh_token 凭据为占位模板"):
            creds.require_signing_material()

    def test_empty_optional_fields_are_missing_not_placeholders(self):
        creds = Credentials(app_secret="s", access_token=ACCESS_TOKEN,
                            device_id=DEVICE_ID, app_id="xpeng-app-id",
                            refresh_token=REFRESH_TOKEN)
        self.assertIsNone(creds.require_signing_material())

    def test_default_magic_number_is_XA(self):
        # "XA" is the magicNumber the iOS oracle and the working envelope use.
        self.assertEqual(Credentials().magic_number, "XA")
        self.assertEqual(TeeModel(device_id="DEV").magic_number, "XA")

    def test_authorization_requires_a_tee_pool(self):
        with self.assertRaises(MissingCredentialsError) as ctx:
            Credentials().require_authorization()
        message = str(ctx.exception)
        # The message has to say how to supply the pool, not just what is
        # missing — that is the difference between a fixable report and a
        # dead end for whoever hits it in the field.
        self.assertIn("tee_secret", message)
        self.assertIn("WidgetTeeSecretKeyString", message)

    def test_authorization_returns_the_pool_it_was_given(self):
        creds = from_dict({"tee_secret": POOL_JSON})
        self.assertIs(creds.require_authorization(), creds._tee_pool)

    def test_missing_credentials_is_a_configuration_error(self):
        # Callers already catch ConfigurationError for a bad credentials file;
        # the runtime guard must be catchable the same way.
        self.assertTrue(issubclass(MissingCredentialsError,
                                   ConfigurationError))


class TestLoadCredentialsDispatch(_TempCase):
    """``load_credentials`` picks the parser; the guess must not lose data."""

    def _expected(self):
        expected = _public_fields(Credentials())
        expected.update(NORMALISED)
        return expected

    def test_json_file_with_normalised_names(self):
        path = self._write("creds.json", json.dumps(NORMALISED))
        creds = load_credentials(path)
        self.assertEqual(_public_fields(creds), self._expected())
        self.assertEqual(creds.source, path)

    def test_login_placeholder_wins_over_missing_file(self):
        # The placeholder answers first: a missing or absent credentials file
        # must not turn "login is not built" into a configuration complaint.
        with self.assertRaises(NotImplementedError):
            load_credentials(None, {"XPENG_AUTH": "login"})
        missing = os.path.join(self.dir, "absent.json")
        with self.assertRaises(NotImplementedError):
            load_credentials(missing, {"XPENG_AUTH": "login"})

    def test_json_file_with_raw_app_group_names(self):
        payload = {RAW.get(f, f): v for f, v in NORMALISED.items()}
        path = self._write("raw.json", json.dumps(payload))
        self.assertEqual(_public_fields(load_credentials(path)),
                         self._expected())

    def test_plist_file_routes_to_the_appgroup_loader(self):
        path = self._plist("group.plist",
                           {"kXPAppGroupCookiesKeyUid": UID,
                            "kXPAppGroupCookiesKeyWidgetDeviceId": DEVICE_ID})
        creds = load_credentials(path)
        self.assertEqual(creds.uid, UID)
        self.assertEqual(creds.device_id, DEVICE_ID)

    def test_xml_declaration_routes_to_the_appgroup_loader(self):
        # The suffix is absent in some extractions, so the content is sniffed.
        path = self._write("preferences",
                           plistlib.dumps({"kXPAppGroupCookiesKeyUid": UID},
                                          fmt=plistlib.FMT_XML))
        self.assertEqual(load_credentials(path).uid, UID)

    def test_plist_suffix_with_json_content_still_loads(self):
        # An extraction tool that wrote the decrypted plist as JSON.
        path = self._write("decrypted.plist",
                           json.dumps({"kXPAppGroupCookiesKeyUid": UID}))
        self.assertEqual(load_credentials(path).uid, UID)

    def test_missing_path_argument_is_a_configuration_error(self):
        with self.assertRaises(ConfigurationError) as ctx:
            load_credentials(None)
        self.assertIn("no credentials file", str(ctx.exception))

    def test_absent_file_names_the_path(self):
        missing = os.path.join(self.dir, "absent.json")
        with self.assertRaises(ConfigurationError) as ctx:
            load_credentials(missing)
        self.assertIn("absent.json", str(ctx.exception))

    def test_neither_json_nor_plist_is_a_configuration_error(self):
        path = self._write("creds.txt", "not json { and not a plist")
        with self.assertRaises(ConfigurationError) as ctx:
            load_credentials(path)
        self.assertIn("neither JSON nor a plist", str(ctx.exception))


class TestSerializationIsRefused(unittest.TestCase):
    """Generic serialisation must not be a token-leak path.

    ``__repr__`` only governs ``repr()``. ``pickle``, ``copy.deepcopy`` and any
    framework that serialises state all bypass it, so a redacted repr is not
    by itself a guarantee.
    """

    def _creds(self):
        return Credentials(access_token="SECRET-AT", refresh_token="SECRET-RT",
                          uid="1", vin="V", device_id="d")

    def test_repr_hides_the_tokens(self):
        text = repr(self._creds())
        self.assertNotIn("SECRET-AT", text)
        self.assertNotIn("SECRET-RT", text)

    def test_repr_keeps_the_identifiers_that_diagnose_misconfiguration(self):
        # "signed as the wrong account" is the commonest real fault, and it is
        # undiagnosable if the identifiers are hidden too.
        text = repr(self._creds())
        self.assertIn("uid='1'", text)
        self.assertIn("vin='V'", text)

    def test_pickle_is_refused(self):
        import pickle
        with self.assertRaises(ConfigurationError):
            pickle.dumps(self._creds())

    def test_deepcopy_is_refused(self):
        import copy
        with self.assertRaises(ConfigurationError):
            copy.deepcopy(self._creds())

    def test_token_map_remains_the_deliberate_boundary(self):
        self.assertEqual(self._creds().token_map,
                         {"accessToken": "SECRET-AT",
                          "refreshToken": "SECRET-RT"})




#: Device id for the device-id resolution tests (fixture, not a real device).
NEW_DEVICE_ID = "00000000-0000-4000-8000-000000000001"


class TestDeviceIdResolution(_TempCase):
    """The device id is resolved from its real key names before the TEE unwrap.

    ``kKeyChainServiceNameDevice`` holds the plain 36-character UUID that the
    app also sends as ``XP-Client`` ``di``; the Widget key is the App
    Group-encrypted copy and the fallback. The TEE blob must unwrap whatever
    order the entries arrive in.
    """

    @staticmethod
    def _tee_json(device_id):
        return json.dumps(_tee_wrapper(device_id))

    @requires_aes
    def test_keychain_key_supplies_device_id_for_tee_unwrap(self):
        path = self._plist("keychain.plist", {
            "kKeyChainServiceNameDevice": NEW_DEVICE_ID,
            "kXPAppGroupCookiesKeyWidgetTeeSecretKeyString":
                _appgroup_blob(self._tee_json(NEW_DEVICE_ID)),
        })
        creds = load_appgroup_credentials(path)
        self.assertEqual(creds.device_id, NEW_DEVICE_ID)
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1, TEE_KEY_2])
        self.assertEqual(creds.tee_id, TEE_ID)

    def test_keychain_key_stored_as_data_is_read_as_plain_uuid(self):
        # 36 bytes is not AES-block aligned, so it cannot be ciphertext.
        path = self._plist("data.plist", {
            "kKeyChainServiceNameDevice": NEW_DEVICE_ID.encode("ascii"),
        })
        self.assertEqual(load_appgroup_credentials(path).device_id,
                         NEW_DEVICE_ID)

    @requires_aes
    def test_widget_key_is_the_fallback_when_keychain_key_is_absent(self):
        path = self._plist("widget.plist", {
            "kXPAppGroupCookiesKeyWidgetDeviceId":
                _appgroup_blob(NEW_DEVICE_ID),
            "kXPAppGroupCookiesKeyWidgetTeeSecretKeyString":
                _appgroup_blob(self._tee_json(NEW_DEVICE_ID)),
        })
        creds = load_appgroup_credentials(path)
        self.assertEqual(creds.device_id, NEW_DEVICE_ID)
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1, TEE_KEY_2])

    @requires_aes
    def test_keychain_key_wins_over_widget_key(self):
        path = self._plist("both.plist", {
            "kKeyChainServiceNameDevice": NEW_DEVICE_ID,
            "kXPAppGroupCookiesKeyWidgetDeviceId": _appgroup_blob(DEVICE_ID),
        })
        self.assertEqual(load_appgroup_credentials(path).device_id,
                         NEW_DEVICE_ID)

    @requires_aes
    def test_tee_listed_before_device_still_unwraps_from_json(self):
        # JSON keeps insertion order, so the TEE entry is seen first here.
        data = {
            "kXPAppGroupCookiesKeyWidgetTeeSecretKeyString":
                self._tee_json(NEW_DEVICE_ID),
            "kKeyChainServiceNameDevice": NEW_DEVICE_ID,
        }
        creds = load_credentials(self._write("tee-first.json",
                                             json.dumps(data)))
        self.assertEqual(creds.device_id, NEW_DEVICE_ID)
        self.assertEqual(list(creds._tee_pool.keys), [TEE_KEY_1, TEE_KEY_2])

    def test_missing_device_id_names_the_keys_actually_seen(self):
        path = self._plist("nodev.plist", {
            "kXPAppGroupCookiesKeyUid": UID,
            "kXPAppGroupCookiesKeyWidgetTeeSecretKeyString":
                json.dumps({"secreteKey": "AAAA", "teeId": TEE_ID}),
        })
        with self.assertRaises(MissingCredentialsError) as ctx:
            load_appgroup_credentials(path)
        message = str(ctx.exception)
        self.assertIn("device_id", message)
        self.assertIn("kKeyChainServiceNameDevice", message)
        self.assertIn("kXPAppGroupCookiesKeyUid", message)
        self.assertIn("kXPAppGroupCookiesKeyWidgetTeeSecretKeyString", message)
        # Key names are diagnostic; values must never be echoed.
        self.assertNotIn(UID, message)
        self.assertNotIn("AAAA", message)


class TestSecretKeyPoolUnwrap(unittest.TestCase):
    """``load_secret_key_pool`` on the device's real ``secreteKey`` shape.

    The plaintext is an integer-keyed Python literal, not strict JSON, padded
    with ``0x09`` bytes; the outer AES-ECB key is ``MD5(device_id)``.
    """

    TEN_KEYS = [bytes([i]) * 16 for i in range(10)]

    @classmethod
    def _literal(cls):
        return "{" + ",".join(
            '%d:{"index":%d,"key":"%s"}'
            % (i, i, base64.b64encode(k).decode("ascii"))
            for i, k in enumerate(cls.TEN_KEYS)) + "}"

    @staticmethod
    def _pad(raw, pad_byte):
        """Pad to the AES block size; a whole extra block when already aligned."""
        return raw + pad_byte * ((-len(raw) % 16) or 16)

    @staticmethod
    def _blob(device_id, plaintext, encrypt=ecb_encrypt_raw):
        key = hashlib.md5(device_id.encode("utf-8")).digest()
        return base64.b64encode(encrypt(key, plaintext)).decode("ascii")

    @requires_aes
    def test_device_shape_ten_key_pool_unwraps(self):
        blob = self._blob(DEVICE_ID,
                          self._pad(self._literal().encode("utf-8"), b"\x09"))
        pool = load_secret_key_pool(blob, DEVICE_ID)
        self.assertEqual(len(pool), 10)
        self.assertEqual(list(pool.keys), self.TEN_KEYS)

    @requires_aes
    def test_nul_and_0x09_tail_padding_are_both_stripped(self):
        plaintext = self._pad(self._literal().encode("utf-8") + b"\x00\x09",
                              b"\x00")
        pool = load_secret_key_pool(self._blob(DEVICE_ID, plaintext), DEVICE_ID)
        self.assertEqual(list(pool.keys), self.TEN_KEYS)

    @requires_aes
    def test_pkcs7_padded_blob_is_refused(self):
        # Pad to length 5 (mod 16) so the PKCS#7 count is 11, never the 0x09
        # device padding byte.
        plaintext = self._literal().encode("utf-8")
        plaintext += b" " * ((5 - len(plaintext)) % 16)
        blob = self._blob(DEVICE_ID, plaintext, encrypt=ecb_encrypt)
        with self.assertRaises(DecryptionError):
            load_secret_key_pool(blob, DEVICE_ID)

    @requires_aes
    def test_unknown_tail_byte_is_refused(self):
        plaintext = self._pad(self._literal().encode("utf-8") + b"\x02", b"\x02")
        with self.assertRaises(DecryptionError):
            load_secret_key_pool(self._blob(DEVICE_ID, plaintext), DEVICE_ID)

    @requires_aes
    def test_missing_device_id_is_refused(self):
        blob = self._blob(DEVICE_ID,
                          self._pad(self._literal().encode("utf-8"), b"\x09"))
        with self.assertRaises(MissingCredentialsError):
            load_secret_key_pool(blob, "")

    @requires_aes
    def test_wrong_device_id_fails_loud(self):
        blob = self._blob(DEVICE_ID,
                          self._pad(self._literal().encode("utf-8"), b"\x09"))
        with self.assertRaises((DecryptionError, AuthorizationError)):
            load_secret_key_pool(blob, "11111111-1111-4111-8111-111111111111")

    def test_literal_fallback_parses_index_keyed_mapping(self):
        literal = self._literal()
        with self.assertRaises(ValueError):
            json.loads(literal)  # the device shape is not strict JSON
        pool = SecretKeyPool.from_json(literal)
        self.assertEqual(list(pool.keys), self.TEN_KEYS)

    def test_strict_json_keys_form_still_parses(self):
        pool = SecretKeyPool.from_json(POOL_JSON)
        self.assertEqual(list(pool.keys), [TEE_KEY_1, TEE_KEY_2])

    def test_index_mismatch_is_refused(self):
        entry = '{0:{"index":1,"key":"%s"}}' % base64.b64encode(bytes(16)).decode()
        with self.assertRaises(AuthorizationError):
            SecretKeyPool.from_json(entry)

    def test_garbage_is_refused_as_neither_json_nor_literal(self):
        with self.assertRaisesRegex(AuthorizationError, "Python literal"):
            SecretKeyPool.from_json("not a pool at all")

    def test_keys_that_is_not_a_list_is_refused(self):
        for raw in ('{"keys": 5}', '{"keys": null}', '{"keys": "abc"}'):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(AuthorizationError, "must be a list"):
                    SecretKeyPool.from_json(raw)

    def test_nesting_too_deep_for_the_parser_is_refused(self):
        # Must surface as the module's own error, never a bare RecursionError.
        for raw in ("[" * 100000 + "]" * 100000, '{"keys":' * 50000):
            with self.subTest(depth=len(raw)):
                with self.assertRaises(AuthorizationError):
                    SecretKeyPool.from_json(raw)

    def test_literal_fallback_accepts_only_an_int_keyed_mapping_of_dicts(self):
        key = TEE_KEYS_B64[0]
        refused = {
            "bool key": '{True: {"key": "%s"}}' % key,
            "bytes value": '{0: b"AAAA"}',
            "call": '{0: __import__("os")}',
            "huge index": '{%d: {"key": "%s"}}' % (10 ** 30, key),
            "gap": '{0: {"key": "%s"}, 2: {"key": "%s"}}' % (key, key),
            "non-canonical string index": '{"01": {"key": "%s"}}' % key,
            "non-dict value": '{"0": "%s"}' % key,
        }
        for name, raw in refused.items():
            with self.subTest(name):
                with self.assertRaises(AuthorizationError):
                    SecretKeyPool.from_json(raw)

    def test_json_string_index_and_literal_int_index_agree(self):
        as_json = '{"0": {"key": "%s"}, "1": {"key": "%s"}}' % tuple(TEE_KEYS_B64)
        as_literal = '{0: {"key": "%s"}, 1: {"key": "%s"}}' % tuple(TEE_KEYS_B64)
        self.assertEqual(list(SecretKeyPool.from_json(as_json).keys),
                         [TEE_KEY_1, TEE_KEY_2])
        self.assertEqual(list(SecretKeyPool.from_json(as_literal).keys),
                         [TEE_KEY_1, TEE_KEY_2])

    def test_entry_key_must_be_base64_text(self):
        with self.assertRaises(AuthorizationError):
            SecretKeyPool.from_entries([{"key": bytes(16)}])


class TestTeeTextEntry(unittest.TestCase):
    """``parse_tee_secret_text``: the entry point the App Group payload takes."""

    @staticmethod
    def _parse(text):
        return parse_tee_secret_text(text, Credentials(), "test")

    def test_non_json_text_terminates_in_the_module_error(self):
        # A non-JSON payload must end in the module's own error, not recurse.
        with self.assertRaises(AuthorizationError):
            self._parse("not json at all")

    def test_hostile_nesting_terminates_in_the_module_error(self):
        for raw in ("[" * 100000 + "]" * 100000, '{"keys":' * 50000):
            with self.subTest(depth=len(raw)):
                with self.assertRaises(AuthorizationError):
                    self._parse(raw)

    def test_json_string_wrapped_garbage_is_refused_at_any_depth(self):
        # json.dumps escaping grows ~exponentially per wrap, so the depth
        # ladder stays small: the point is that every unwrap depth ends in
        # the same refusal, not that the input be astronomically large.
        for depth in (1, 2, 5, 10):
            with self.subTest(depth=depth):
                text = "not json at all"
                for _ in range(depth):
                    text = json.dumps(text)
                with self.assertRaises(AuthorizationError):
                    self._parse(text)

    def test_device_shape_literal_with_padding_unwraps_through_the_entry(self):
        for padding in ("\x00\x09", "\x09\x09\x00\x09"):
            with self.subTest(padding=repr(padding)):
                pool = self._parse(TestSecretKeyPoolUnwrap._literal() + padding)
                self.assertEqual(list(pool.keys), TestSecretKeyPoolUnwrap.TEN_KEYS)

    def test_device_shape_literal_unwraps_through_the_credentials_path(self):
        creds = from_dict({
            "tee_secret": TestSecretKeyPoolUnwrap._literal() + "\x00\x09"})
        self.assertEqual(list(creds.require_authorization().keys),
                         TestSecretKeyPoolUnwrap.TEN_KEYS)

    def test_json_string_wrapping_the_literal_unwraps(self):
        text = json.dumps(TestSecretKeyPoolUnwrap._literal() + "\x00\x09")
        pool = self._parse(text)
        self.assertEqual(list(pool.keys), TestSecretKeyPoolUnwrap.TEN_KEYS)

    def test_empty_or_padding_only_payload_is_absent(self):
        self.assertIsNone(self._parse(""))
        self.assertIsNone(self._parse("\x00\x09"))

    def test_env_and_file_entries_yield_the_same_pool_for_every_shape(self):
        # XPENG_TEE_KEYS_JSON and tee_secret share one entry point, so one
        # device shape yields one pool whichever way the operator supplies it.
        literal = TestSecretKeyPoolUnwrap._literal()
        shapes = {
            "literal": literal,
            "literal+padding": literal + "\x00\x09",
            "json-string-wrapped": json.dumps(literal + "\x00\x09"),
            "keys-object": POOL_JSON,
            "keys-object+padding": POOL_JSON + "\x00\x09",
            "bare-list": json.dumps(
                [json.loads(s) for s in json.loads(POOL_JSON)["keys"]]),
        }
        for name, text in shapes.items():
            with self.subTest(shape=name):
                via_env = merge_env(Credentials(),
                                    environ={"XPENG_TEE_KEYS_JSON": text})
                via_file = from_dict({"tee_secret": text})
                self.assertEqual(list(via_env.require_authorization().keys),
                                 list(via_file.require_authorization().keys))

    @requires_aes
    def test_device_blob_is_unwrapped_or_refused_the_same_way_by_both_entries(self):
        blob = json.dumps(_tee_wrapper(DEVICE_ID))
        via_env = merge_env(Credentials(), environ={
            "XPENG_DEVICE_ID": DEVICE_ID, "XPENG_TEE_KEYS_JSON": blob})
        via_file = from_dict({"device_id": DEVICE_ID, "tee_secret": blob})
        self.assertEqual(list(via_env.require_authorization().keys),
                         [TEE_KEY_1, TEE_KEY_2])
        self.assertEqual(list(via_file.require_authorization().keys),
                         [TEE_KEY_1, TEE_KEY_2])
        # Without device_id the blob cannot be unwrapped, on either entry.
        with self.assertRaises(MissingCredentialsError):
            merge_env(Credentials(), environ={"XPENG_TEE_KEYS_JSON": blob})
        with self.assertRaises(MissingCredentialsError):
            from_dict({"tee_secret": blob})


class TestBase64Strictness(unittest.TestCase):
    """``authz.b64d``: line wrapping is tolerated, anything else is refused."""

    def test_whitespace_wrapped_payload_decodes(self):
        raw = bytes(range(40))
        wrapped = base64.b64encode(raw).decode("ascii")
        wrapped = wrapped[:10] + "\n" + wrapped[10:20] + "\r\n\t " + wrapped[20:]
        self.assertEqual(b64d(wrapped), raw)

    def test_stray_character_is_refused_not_skipped(self):
        good = base64.b64encode(b"x" * 16).decode("ascii")
        for bad in (good[:5] + "!" + good[5:], good[:5] + "*" + good[5:]):
            with self.subTest(bad=bad):
                with self.assertRaises(DecryptionError):
                    b64d(bad)


if __name__ == "__main__":
    unittest.main()