"""Tests for the signing and cryptography layer.

These are the parts where a silent error is worst: a wrong signature looks
exactly like a server-side rejection, and a wrong key derivation looks like a
missing file. So the assertions here pin the recovered behaviour precisely
rather than merely checking that something was produced.

Note on provenance: the expected values are derived from the recovered native
source (``SignUtils``, ``XpSignRequestInterceptorV2``, ``AppUtils``,
``XPTeeEncryptedUtl``), not from a server response. No capture of a successful
signed request exists, so these are consistency vectors — they prove we
reproduce *the algorithm*, not that the server accepts it. That distinction is
the whole point of :data:`PROVENANCE`.
"""

import base64
import hashlib
import json
import unittest
from unittest import mock

from xpengmate.authz import (
    _parse_at,
    _plausible,
    GCM_TAG_LENGTH,
    NONCE_LENGTH,
    TEE_VERSION,
    SecretKeyPool,
    build_authorization,
    build_content,
    decrypt_authorization,
    encode_envelope,
    parse_envelope,
    TeeModel,
)
from xpengmate.clientinfo import (
    ClientInfoBuilder,
    DeviceProfile,
    add_key_value_string,
    to_human_readable_ascii,
    to_key_value_string,
)
from xpengmate.crypto import (
    available_backends,
    backend_name,
    ecb_decrypt_raw,
    ecb_encrypt_raw,
    gcm_decrypt,
    gcm_encrypt,
)
from xpengmate.errors import (
    AuthorizationError,
    DecryptionError,
    MissingCredentialsError,
    SigningError,
)
from xpengmate.signing import (
    EMPTY_BODY_MD5,
    NonceSource,
    Signer,
    body_md5_android,
    body_md5_ios,
    create_sign_content,
    dumps,
    header_parameters,
    java_sort_keys,
    query_parameters,
    sign,
    sorted_key_value_string,
)


def _pool(n: int = 10) -> SecretKeyPool:
    return SecretKeyPool.from_entries([
        {"key": base64.b64encode(bytes([i]) * 16).decode()} for i in range(n)
    ])


def _full_profile() -> DeviceProfile:
    """A :class:`DeviceProfile` with every field set and all values distinct.

    Each value is unique and of a different length so that transposing any two
    of them is visible in the serialised header. Swapping ``cn`` and ``re``,
    for instance, keeps every field present and every field meaning intact
    while still changing the bytes — exactly the class of defect that a prefix
    assertion and an ``assertIn`` on one key both miss.
    """
    return DeviceProfile(
        device_id="DEV-1",
        app_version="5.22.0",
        brand="BRANDVAL",
        model="MODELVAL",
        os_release="OSRELVAL",
        network_operator="OPVAL",
        package_name="com.example.pkg",
        channel="CHVAL",
        screen="1080X2400",
        mac_address="MACVAL",
        rom="ROMVAL",
        memory_size="MEMVAL",
        cpu_abi="CPUVAL",
        root=True,
        rvc="RVCVAL",
        pvc="PVCVAL",
        network_type="WIFI",
        location="LOCVAL",
    )


# Pinned wall clock for every fingerprint assertion below. The builder takes
# an injected clock, so the volatile `t` field is deterministic too.
_FIXED_MS = 1_700_000_000_000

# The exact ``XP-Client`` value :func:`_full_profile` produces at
# ``_FIXED_MS``. A golden vector compared whole — it pins the key set, the key
# order and each value's position simultaneously, so no field can be
# reordered, dropped, or filled from the wrong attribute without turning a
# test red.
_FIXED_CLIENT_INFO = (
    "di=DEV-1;ve=5.22.0;br=BRANDVAL;mo=MODELVAL;st=1;sv=OSRELVAL;"
    "no=OPVAL;pn=com.example.pkg;cn=CHVAL;re=1080X2400;ma=MACVAL;"
    "ro=ROMVAL;me=MEMVAL;cp=CPUVAL;cr=1;rvc=RVCVAL;pvc=PVCVAL;"
    "nt=WIFI;t=1700000000000;gp=LOCVAL"
)


class TestCanonicalOrdering(unittest.TestCase):
    """Sort order is code-point order, not the case-insensitive collation."""

    def test_sort_is_case_sensitive(self):
        # NSCaseInsensitiveSearch would order 'a' before 'B'. The real
        # comparator is NSAnchoredSearch (8) / Collections.sort, both literal.
        self.assertEqual(sorted_key_value_string({"B": "2", "a": "1"}),
                         "B=2&a=1")

    def test_separator_is_ampersand(self):
        self.assertEqual(sorted_key_value_string({"a": "1", "b": "2"}),
                         "a=1&b=2")

    def test_empty(self):
        self.assertEqual(sorted_key_value_string({}), "")

    def test_java_sort_matches_ascii_python(self):
        keys = ["XP-APPID", "xp-appid", "a", "B", "0", "_"]
        self.assertEqual(java_sort_keys(keys), sorted(keys))

    def test_java_sort_utf16_order_differs_from_python(self):
        # U+1F600 encodes as the surrogate pair D83D DE00. Its lead unit
        # (0xD83D) sits below U+E000, so Java orders it *before* a character
        # in U+E000..U+FFFF — the opposite of Python's code-point order. Only
        # XP-* ASCII headers are ever signed in practice, so this is fidelity
        # insurance rather than a live code path.
        astral = "\U0001F600"
        high_bmp = "！"
        self.assertGreater(astral, high_bmp)          # Python: astral sorts last
        self.assertEqual(java_sort_keys([high_bmp, astral]),
                         [astral, high_bmp])          # Java: astral sorts first

    def test_java_sort_agrees_with_python_inside_bmp(self):
        keys = ["Ａ", "Ｚ", "a"]
        self.assertEqual(java_sort_keys(keys), sorted(keys))


class TestParameterExtraction(unittest.TestCase):

    def test_query_keeps_original_case(self):
        # SignUtils.getQueryParameters does not upper-case; only headers do.
        self.assertEqual(query_parameters("a=1&b=2"),
                         {"a": "1", "b": "2"})
        self.assertEqual(query_parameters("MixedCase=1"),
                         {"MixedCase": "1"})

    def test_query_valueless_becomes_empty(self):
        self.assertEqual(query_parameters("flag"), {"flag": ""})

    def test_header_selects_only_xp_and_uppercases(self):
        out = header_parameters({
            "XP-Appid": "a", "xp-nonce": "b", "Authorization": "c",
            "Content-Type": "d", "XP-Signature": "e",
        })
        self.assertEqual(out, {"XP-APPID": "a", "XP-NONCE": "b",
                               "XP-SIGNATURE": "e"})


class TestBodySlot(unittest.TestCase):

    def test_android_hashes_raw_bytes_without_json_check(self):
        # Android has no JSON-validity fallback and no canonicalisation: it
        # md5s the exact bytes it is about to put on the wire. Comparing the
        # function against itself proves nothing, so each case below is pinned
        # to ``hashlib.md5(raw).hexdigest()`` — the digest of the *input*.
        #
        # The JSON fixture is deliberately not in canonical form: keys unsorted
        # and a space after every colon and separator. An implementation that
        # round-tripped the payload through ``json.loads``/``json.dumps`` would
        # hash different bytes and land on a different digest.
        # ``test_raw_bytes_are_not_canonicalised`` pins that difference down
        # directly instead of leaving it to coincidence.
        raw = b'{"b": 2, "a": 1}'
        self.assertEqual(body_md5_android(raw),
                         hashlib.md5(raw).hexdigest())
        self.assertEqual(len(body_md5_android(raw)), 32)
        # Non-JSON input is hashed too, never replaced by the iOS "{}"
        # fallback and never refused.
        self.assertEqual(body_md5_android(b"not json"),
                         hashlib.md5(b"not json").hexdigest())
        self.assertNotEqual(body_md5_android(b"not json"), EMPTY_BODY_MD5)
        self.assertNotEqual(body_md5_android(b"not json"), "")
        # Absent and empty bodies both take the empty slot, exactly.
        self.assertEqual(body_md5_android(None), "")
        self.assertEqual(body_md5_android(b""), "")
        # Distinct inputs must not collide onto one constant digest.
        self.assertNotEqual(body_md5_android(b"a"),
                            body_md5_android(b"b"))

    def test_raw_bytes_are_not_canonicalised(self):
        # Android hashes the bytes it was given; iOS-compatible normalisation
        # would not, so the two rules are distinguished at the byte level.
        raw = b'{"b": 2, "a": 1, "plate": "\xe5\xb0\x8f\xe9\xb9\x8f"}'
        canonical = json.dumps(
            json.loads(raw.decode("utf-8")),
            sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")
        # Both operands are well-formed and semantically identical...
        self.assertNotEqual(raw, canonical)
        self.assertEqual(json.loads(raw.decode("utf-8")),
                         json.loads(canonical.decode("utf-8")))
        # ...so only the bytes on the wire can tell the two rules apart.
        self.assertEqual(body_md5_android(raw),
                         hashlib.md5(raw).hexdigest())
        self.assertNotEqual(body_md5_android(raw),
                            hashlib.md5(canonical).hexdigest())
        # A canonicalising implementation would also agree on compact input,
        # so pin a byte-level mutation of otherwise valid JSON too: trailing
        # whitespace survives json.loads and must still change the digest.
        padded = raw + b" "
        self.assertEqual(json.loads(padded.decode("utf-8")),
                         json.loads(raw.decode("utf-8")))
        self.assertNotEqual(body_md5_android(padded),
                            body_md5_android(raw))

    def test_android_and_ios_differ_on_invalid_json(self):
        raw = b"<xml/>"
        self.assertEqual(body_md5_android(raw),
                         __import__("hashlib").md5(raw).hexdigest())
        self.assertEqual(body_md5_ios("POST", raw), EMPTY_BODY_MD5)

    def test_ios_empty_body_uses_fallback_for_body_methods(self):
        self.assertEqual(body_md5_ios("POST", None), EMPTY_BODY_MD5)
        self.assertEqual(body_md5_ios("PUT", b""), EMPTY_BODY_MD5)

    def test_ios_get_and_delete_use_empty(self):
        self.assertEqual(body_md5_ios("GET", b'{"a":1}'), "")
        self.assertEqual(body_md5_ios("DELETE", b'{"a":1}'), "")

    def test_ios_valid_json_hashes_bytes(self):
        import hashlib
        raw = b'{"a":1}'
        self.assertEqual(body_md5_ios("POST", raw),
                         hashlib.md5(raw).hexdigest())


class TestSignContent(unittest.TestCase):

    def test_shape_and_exclusion_of_authorization(self):
        content = create_sign_content(
            "get", "https://h/p?a=1",
            {"XP-Appid": "id", "Authorization": "Bearer x"}, scheme="android")
        self.assertTrue(content.startswith("GET&"))
        self.assertTrue(content.endswith("&"))   # empty body slot for GET
        self.assertIn("XP-APPID=id", content)
        self.assertIn("a=1", content)
        self.assertNotIn("Authorization", content)
        self.assertNotIn("Bearer", content)

    def test_method_is_uppercased(self):
        a = create_sign_content("get", "https://h/p", {}, scheme="android")
        b = create_sign_content("GET", "https://h/p", {}, scheme="android")
        self.assertEqual(a, b)

    def test_scheme_mismatch_detected(self):
        with self.assertRaises(SigningError):
            create_sign_content("GET", "https://h", {}, scheme="nope")

    def test_signature_is_deterministic(self):
        c = create_sign_content("GET", "https://h/p", {"XP-Uid": "1"})
        self.assertEqual(sign("S", c), sign("S", c))
        self.assertNotEqual(sign("S", c), sign("T", c))
        self.assertEqual(len(sign("S", c)), 64)

    def test_empty_secret_refused(self):
        with self.assertRaises(MissingCredentialsError):
            sign("", "content")


class TestNonce(unittest.TestCase):

    def test_format_and_wrap(self):
        source = NonceSource(clock=lambda: 1_700_000_000_000)
        self.assertEqual(source.next(), "17000000000000001")
        self.assertEqual(source.next(), "17000000000000002")

    def test_wraps_at_10000(self):
        source = NonceSource(clock=lambda: 1_700_000_000_000)
        for _ in range(10000):
            source.next()
        self.assertEqual(source.next(), "17000000000000001")


class TestSigner(unittest.TestCase):

    def test_single_pass(self):
        signer = Signer("SECRET", scheme="android")
        result = signer.sign("GET", "https://h/p?a=1", {"XP-Uid": "7"})
        self.assertIn("XP-Signature", result.headers)
        self.assertEqual(result.headers["XP-Uid"], "7")
        self.assertTrue(result.signature)

    def test_output_headers_refused_as_input(self):
        signer = Signer("SECRET")
        with self.assertRaises(SigningError):
            signer.sign("GET", "https://h", {"XP-Signature": "spoofed"})

    def test_two_pass_covers_authorization(self):
        signer = Signer("SECRET", scheme="android")
        calls = []

        def builder(sig):
            calls.append(sig)
            return "AUTHVALUE"

        result = signer.sign("GET", "https://h/p?a=1", {"XP-Uid": "7"},
                             authorization_builder=builder)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.headers["XP-Authorization"], "AUTHVALUE")
        # pass1 excluded the header; pass2 included it, so contents differ.
        self.assertNotIn("XP-AUTHORIZATION", result.pass1_content)
        self.assertIn("XP-AUTHORIZATION=AUTHVALUE", result.content)
        self.assertNotEqual(result.pass1_signature, result.signature)

    def test_empty_authorization_refused(self):
        signer = Signer("SECRET")
        with self.assertRaises(SigningError):
            signer.sign("GET", "https://h", {}, authorization_builder=lambda s: "")


class TestClientInfo(unittest.TestCase):

    def test_key_value_format(self):
        self.assertEqual(to_key_value_string(("a", 1, "b", 2)), "a=1;b=2")

    def test_odd_length_yields_empty(self):
        self.assertEqual(to_key_value_string(("a", 1, "b")), "")

    def test_add_joins_with_semicolon(self):
        self.assertEqual(add_key_value_string("x=1", ("y", "2")), "x=1;y=2")

    def test_add_rejects_prejoined_string(self):
        with self.assertRaises(TypeError):
            add_key_value_string("x=1", "y=2")

    def test_ascii_sanitiser(self):
        self.assertEqual(to_human_readable_ascii("ok\x01\x7f中"), "ok???")

    def test_full_header_shape(self):
        builder = ClientInfoBuilder(DeviceProfile(
            device_id="D1", app_version="5.22.0", brand="B", model="M 13",
            os_release="14", package_name="com.x", cpu_abi="arm64-v8a",
            network_type="WIFI",
        ))
        value = builder.build(timestamp_ms=1_759_660_000_000,
                              location="31.2,121.4")
        self.assertTrue(value.startswith("di=D1;ve=5.22.0;br=B;mo=M 13;st=1"))
        self.assertTrue(value.endswith("nt=WIFI;t=1759660000000;gp=31.2,121.4"))

    def test_full_fingerprint_is_byte_exact(self):
        """Whole-string equality over a fully populated, frozen profile.

        The prefix/suffix assertions in this class fix the head and the tail of
        the header and leave the middle unchecked, so a value-preserving
        transposition in the middle — two fields swapped, none missing — stays
        green. Comparing against the complete expected string closes that gap.
        """
        builder = ClientInfoBuilder(_full_profile(),
                                    clock=lambda: _FIXED_MS)
        self.assertEqual(
            builder.build(timestamp_ms=_FIXED_MS, network_type="WIFI",
                          location="LOCVAL"),
            _FIXED_CLIENT_INFO)

    def test_fingerprint_bytes_are_covered_by_the_signature(self):
        """Altering the fingerprint alters the signature. That is the point.

        ``XP-Client`` is an ``XP-`` header, so the signer lifts it into the
        canonical string and therefore into the HMAC input. The guarded
        property is exactly "you cannot change what you signed": any field
        reordered, dropped or refilled below changes this digest, and the
        server would reject the request as malformed rather than merely
        unauthorised.

        The clock is injected, so even the volatile ``t`` field is pinned and
        the device fields are the only thing left that could move.
        """
        builder = ClientInfoBuilder(_full_profile(),
                                    clock=lambda: _FIXED_MS)
        client = builder.build()  # timestamp_ms comes from the pinned clock
        result = Signer("SECRET-FOR-FIXED-SIGNATURE", scheme="android").sign(
            "GET", "https://api.example.com/vehicle/status?ver=1",
            {"XP-Client": client, "XP-Uid": "7"})
        self.assertEqual(client, _FIXED_CLIENT_INFO)
        self.assertEqual(
            result.content,
            "GET&XP-CLIENT=" + _FIXED_CLIENT_INFO + "&XP-UID=7&ver=1&")
        import hashlib, hmac

        expected_sig = hmac.new(
            b"SECRET-FOR-FIXED-SIGNATURE",
            result.content.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(result.headers["XP-Signature"], expected_sig)

    def test_root_flag_toggles_cr(self):
        plain = ClientInfoBuilder(DeviceProfile(device_id="D")).build(0)
        rooted = ClientInfoBuilder(DeviceProfile(device_id="D", root=True)).build(0)
        self.assertIn(";cr=0;", plain + ";")
        self.assertIn(";cr=1;", rooted + ";")

    def test_timestamp_varies(self):
        builder = ClientInfoBuilder(DeviceProfile(device_id="D"))
        self.assertNotEqual(builder.build(1), builder.build(2))


class TestAuthorization(unittest.TestCase):

    def test_content_shape(self):
        content = build_content("SIG", {"accessToken": "A", "refreshToken": "R"})
        decoded = base64.b64decode(content.split("&")[0])
        self.assertIn(b'"xpSign"', decoded)
        self.assertIn(b"SIG", decoded)
        self.assertTrue(content.endswith("&accessToken=A&refreshToken=R"))

    def test_missing_token_refused(self):
        with self.assertRaises(MissingCredentialsError):
            build_content("SIG", {"accessToken": "A"})

    def test_roundtrip_without_tee_id(self):
        pool = _pool()
        header = build_authorization(
            "SIG" * 8, pool, "DEV", {"accessToken": "A", "refreshToken": "R"},
            clock=lambda: 1_759_660_000_000, rand=lambda n: b"X" * n,
            key_index=0)
        fields = parse_envelope(base64.b64decode(header), pool_size=len(pool))
        self.assertEqual(fields["tee_id"], "")
        self.assertEqual(fields["device_id"], "DEV")
        self.assertEqual(fields["timestamp_ms"], 1_759_660_000_000)
        self.assertEqual(fields["nonce_length"], 32)
        self.assertEqual(len(fields["iv"]), 12)
        content = decrypt_authorization(header, pool, "DEV")
        self.assertIn("&accessToken=A", content)

    def test_roundtrip_with_tee_id(self):
        pool = _pool()
        header = build_authorization(
            "SIG" * 8, pool, "DEV", {"accessToken": "A", "refreshToken": "R"},
            tee_id="TEE-1", clock=lambda: 1_000, rand=lambda n: b"Z" * n,
            key_index=3)
        fields = parse_envelope(base64.b64decode(header), pool_size=len(pool))
        self.assertEqual(fields["tee_id"], "TEE-1")
        self.assertEqual(fields["key_index"], 3)

    def test_version_and_key_index_occupy_fixed_byte_positions(self):
        """Byte 2 is ``version``, byte 3 is ``keyIndex`` — never the reverse.

        The envelope layout is a positional contract: the decoder reads two
        one-byte constants at fixed offsets, after the two magic bytes. Swapping
        the two writes *and* the two matching reads in the parser still
        roundtrips perfectly — it is invisible to every roundtrip assertion in
        this class — so only a byte-level check can see it. The values are
        deliberately unequal (2 vs 7) so the swap cannot hide behind them
        coinciding.
        """
        model = TeeModel(device_id="DEV", version=TEE_VERSION, key_index=7)
        blob = encode_envelope(model, b"\x00" * (GCM_TAG_LENGTH + 4))
        self.assertEqual(blob[0:2], b"XA")       # magicNumber, fixed width
        self.assertEqual(blob[2], TEE_VERSION)  # 2
        self.assertEqual(blob[3], 7)            # keyIndex
        self.assertEqual(blob[4], 3)            # deviceId length prefix
        self.assertEqual(blob[5:8], b"DEV")
        # 2 magic + 1 version + 1 keyIndex + 1+3 deviceId + 1 nonceLength
        # + 8 timestamp + 1 ivLength + 0-byte iv + 20 bytes of ciphertext.
        self.assertEqual(len(blob), 2 + 1 + 1 + 1 + 3 + 1 + 8 + 1 + 20)
        fields = parse_envelope(blob, pool_size=10)
        self.assertEqual(fields["version"], TEE_VERSION)
        self.assertEqual(fields["key_index"], 7)
        self.assertEqual(fields["device_id"], "DEV")

    def test_decrypted_content_equals_build_content_exactly(self):
        """Exact equality, not ``assertIn``.

        The plaintext is ``nonce || content`` and decryption strips exactly the
        declared nonce length off the front. Equality pins both halves of that
        at once: a missing nonce prefix (the strip then eats the first 32 bytes
        of the content) and any extra bytes smuggled in around the content both
        turn this red.
        """
        pool = _pool()
        tokens = {"accessToken": "TOK-A", "refreshToken": "TOK-R"}
        signature = "SIG" * 8
        expected = build_content(signature, tokens)
        header = build_authorization(
            signature, pool, "DEV", tokens,
            clock=lambda: 1_759_660_000_000, rand=lambda n: b"X" * n,
            key_index=0)
        self.assertEqual(decrypt_authorization(header, pool, "DEV"), expected)
        self.assertEqual(decrypt_authorization(header, pool), expected)

    def test_ciphertext_length_accounts_for_nonce_content_and_tag(self):
        """``len(ct) == NONCE_LENGTH + len(content_utf8) + GCM_TAG_LENGTH``.

        GCM is a stream mode, so the ciphertext length *is* the plaintext
        length. Dropping the nonce prefix shortens the ciphertext by exactly
        32 bytes, which shows up here even before decryption gets a chance to
        complain.
        """
        pool = _pool()
        tokens = {"accessToken": "TOK-A", "refreshToken": "TOK-R"}
        signature = "SIG" * 8
        header = build_authorization(
            signature, pool, "DEV", tokens,
            clock=lambda: 1_759_660_000_000, rand=lambda n: b"X" * n,
            key_index=0)
        fields = parse_envelope(base64.b64decode(header), pool_size=len(pool))
        self.assertEqual(fields["nonce_length"], NONCE_LENGTH)
        self.assertEqual(
            len(fields["ciphertext"]),
            NONCE_LENGTH
            + len(build_content(signature, tokens).encode("utf-8"))
            + GCM_TAG_LENGTH)

    def test_timestamp_is_big_endian_magnitude(self):
        model = TeeModel(device_id="D", timestamp_ms=1)
        blob = encode_envelope(model, b"\x00" * 16)
        # locate the 8-byte field: 2 magic + 1 version + 1 key + 1+len dev
        offset = 2 + 1 + 1 + 1 + len("D") + 1
        self.assertEqual(blob[offset:offset + 8], b"\x00" * 7 + b"\x01")

    def test_magic_must_be_two_bytes(self):
        with self.assertRaises(AuthorizationError):
            encode_envelope(TeeModel(device_id="D", magic_number="TOOLONG"),
                            b"\x00" * 16)

    def test_key_index_bounds_checked(self):
        with self.assertRaises(AuthorizationError):
            build_authorization("S", _pool(3), "D", {}, key_index=9)

    def test_pool_rejects_bad_key_length(self):
        with self.assertRaises(AuthorizationError):
            SecretKeyPool.from_entries(
                [{"key": base64.b64encode(b"short").decode()}])

    def test_default_random_and_clock_produce_valid_envelope(self):
        """Exercise the real nonce/IV generator, not a stub.

        Every other test in this class injects ``rand``/``clock``, which is what
        let a defect in the default generator go unnoticed until the CLI first
        built a header for real.
        """
        pool = _pool()
        header = build_authorization("SIG" * 8, pool, "DEV",
                                     {"accessToken": "A", "refreshToken": "R"})
        fields = parse_envelope(base64.b64decode(header), pool_size=len(pool))
        self.assertEqual(len(fields["iv"]), 12)
        self.assertEqual(fields["nonce_length"], 32)
        self.assertGreater(fields["timestamp_ms"], 1_600_000_000_000)
        content = decrypt_authorization(header, pool, "DEV")
        self.assertIn("&accessToken=A", content)

    def test_two_calls_differ(self):
        """Fresh nonce and IV per call — a repeated envelope is a replay."""
        pool = _pool()
        tokens = {"accessToken": "A", "refreshToken": "R"}
        a = build_authorization("S" * 8, pool, "DEV", tokens)
        b = build_authorization("S" * 8, pool, "DEV", tokens)
        self.assertNotEqual(a, b)

    def test_missing_pool_refused_clearly(self):
        with self.assertRaises(AuthorizationError):
            build_authorization("S", None, "DEV", {})


class TestEnvelopePlausibilityGate(unittest.TestCase):
    """Negative coverage for :func:`xpengmate.authz._plausible`.

    ``parse_envelope`` accepts an envelope as soon as *one* of the two teeId
    readings survives ``_plausible``. A gate that always returned ``True``
    would therefore leave every roundtrip assertion in this file green while
    silently accepting malformed headers — a check that exists but enforces
    nothing. Each test below breaks exactly one of the gate's conditions and
    pins both halves of the rejection: ``_plausible`` returns ``False`` for
    the teeId-absent reading, *and* ``parse_envelope`` refuses the envelope.

    Byte offsets of a teeId-less envelope with deviceId "DEV"::

        0-1 magicNumber  2 version  3 keyIndex  4 deviceId length
        5-7 deviceId     8 nonceLength  9-16 timestampMs  17 iv length
        18+ iv, then the ciphertext
    """

    _DEVICE = "DEV"
    _OFF_MAGIC = slice(0, 2)
    _OFF_VERSION = 2
    _OFF_KEY_INDEX = 3
    _OFF_DEVICE_LEN = 4
    # 2 magic + 1 version + 1 keyIndex + 1 + len("DEV") + 1 nonceLength + 8
    _OFF_IV_LEN = 2 + 1 + 1 + 1 + len(_DEVICE) + 1 + 8

    def _blob(self):
        """Canonical envelope: no teeId, empty IV, 16-byte ciphertext."""
        return encode_envelope(
            TeeModel(device_id=self._DEVICE), b"\x00" * GCM_TAG_LENGTH)

    def _poked(self, where, value, extra=b""):
        """The canonical envelope with one byte (or span) replaced."""
        blob = bytearray(self._blob())
        blob[where] = value
        return bytes(blob) + extra

    def _assert_gate_rejects(self, blob, pool_size=10):
        """Both halves of a rejection, attributed to the right cause.

        ``teeId_present=False: magic=`` is the diagnostic the gate itself
        appends; a structurally broken envelope reports ``truncated
        envelope`` under that key instead. Asserting the former proves the
        envelope reached the gate and was turned away *there*.
        """
        self.assertIs(_plausible(_parse_at(blob, 0, False), pool_size), False)
        with self.assertRaises(DecryptionError) as caught:
            parse_envelope(blob, pool_size=pool_size)
        self.assertIn("teeId_present=False: magic=", str(caught.exception))

    # -- positive control ------------------------------------------------

    def test_control_canonical_envelope_is_accepted(self):
        """The counterpart of every test below: nothing is over-rejected.

        A gate that refused everything would satisfy all the negative tests
        in this class, so the accepting path is pinned with exact values.
        """
        blob = self._blob()
        self.assertEqual(len(blob), 2 + 1 + 1 + 1 + 3 + 1 + 8 + 1 + 16)
        self.assertIs(_plausible(_parse_at(blob, 0, False), 10), True)
        fields = parse_envelope(blob, pool_size=10)
        self.assertEqual(fields["tee_id"], "")
        self.assertEqual(fields["magic_number"], "XA")
        self.assertEqual(fields["version"], TEE_VERSION)
        self.assertEqual(fields["key_index"], 0)
        self.assertEqual(fields["device_id"], "DEV")
        self.assertEqual(fields["nonce_length"], NONCE_LENGTH)
        self.assertEqual(fields["timestamp_ms"], 0)
        self.assertEqual(fields["iv"], b"")
        self.assertEqual(fields["ciphertext"], b"\x00" * GCM_TAG_LENGTH)

    # -- condition 1: magicNumber decodes to exactly two characters ------

    def test_magic_of_two_bytes_that_decode_to_one_character_is_refused(self):
        """``len(magic) != 2`` is measured on the *decoded string*.

        ``b"\\xc3\\xa9"`` is two bytes but the UTF-8 decoder turns it into one
        character, so the wire-level length is right while the decoded one is
        not. A gate that checked the raw bytes instead would accept it.
        """
        blob = self._poked(self._OFF_MAGIC, b"\xc3\xa9")
        self.assertEqual(len(blob), len(self._blob()))
        fields = _parse_at(blob, 0, False)
        self.assertEqual(fields["magic_number"], "\u00e9")
        self.assertEqual(len(fields["magic_number"]), 1)
        self._assert_gate_rejects(blob)

    def test_absent_or_empty_magic_is_refused(self):
        fields = _parse_at(self._blob(), 0, False)
        self.assertIs(_plausible({**fields, "magic_number": ""}, 10), False)
        without = {k: v for k, v in fields.items() if k != "magic_number"}
        self.assertIs(_plausible(without, 10), False)

    # -- condition 2: magicNumber is printable ASCII, space excluded -----

    def test_magic_must_be_printable_ascii_excluding_space_and_del(self):
        """``32 < ord(c) < 127``: 0x21..0x7e only.

        Both ends of the range are asserted, so widening the bounds by one
        (accepting 0x20 space or 0x7f DEL) turns this red.
        """
        fields = _parse_at(self._blob(), 0, False)
        for refused in ("x ", "x\x00", "x\x1f", "x\x7f", "\x7f\x7f", " x"):
            with self.subTest(magic=refused):
                self.assertIs(
                    _plausible({**fields, "magic_number": refused}, 10), False)
        # Two characters only: a longer string trips the length rule first.
        for allowed in ("XA", "x!", "x~", "ab", "01", "?P"):
            with self.subTest(magic=allowed):
                self.assertIs(
                    _plausible({**fields, "magic_number": allowed}, 10), True)
        self._assert_gate_rejects(self._poked(self._OFF_MAGIC, b"x\x00"))

    # -- condition 3: version == TEE_VERSION -----------------------------

    def test_version_must_equal_tee_version(self):
        fields = _parse_at(self._blob(), 0, False)
        for refused in (0, 1, 3, 4, 255):
            with self.subTest(version=refused):
                self.assertIs(_plausible({**fields, "version": refused}, 10),
                              False)
        without = {k: v for k, v in fields.items() if k != "version"}
        self.assertIs(_plausible(without, 10), False)

    def test_wrong_version_is_refused_end_to_end(self):
        blob = self._poked(self._OFF_VERSION, 3)
        self.assertEqual(_parse_at(blob, 0, False)["version"], 3)
        self._assert_gate_rejects(blob)
        with self.assertRaises(DecryptionError) as caught:
            parse_envelope(blob, pool_size=10)
        self.assertIn("version=3", str(caught.exception))

    # -- condition 4: deviceId is non-empty ------------------------------

    def test_empty_device_id_is_refused(self):
        blob = self._poked(self._OFF_DEVICE_LEN, 0)
        self.assertEqual(_parse_at(blob, 0, False)["device_id"], "")
        self._assert_gate_rejects(blob)
        fields = _parse_at(self._blob(), 0, False)
        self.assertIs(_plausible({**fields, "device_id": ""}, 10), False)
        without = {k: v for k, v in fields.items() if k != "device_id"}
        self.assertIs(_plausible(without, 10), False)

    # -- condition 5: iv length is 0 or IV_LENGTH ------------------------

    def test_iv_length_must_be_zero_or_twelve(self):
        fields = _parse_at(self._blob(), 0, False)
        for allowed in (0, 12):
            with self.subTest(iv_length=allowed):
                self.assertIs(_plausible({**fields, "iv": b"\x00" * allowed},
                                          10), True)
        for refused in (1, 11, 13, 16, 32):
            with self.subTest(iv_length=refused):
                self.assertIs(_plausible({**fields, "iv": b"\x00" * refused},
                                          10), False)

    def test_absent_iv_key_is_read_as_a_zero_length_iv(self):
        """``fields.get("iv", b"")``: a missing key must not raise.

        ``_parse_at`` always sets ``iv``, so this branch is reachable only
        from a direct gate call — but the default is what keeps such a dict
        from blowing up, and pinning it says which value it substitutes.
        """
        fields = _parse_at(self._blob(), 0, False)
        without = {k: v for k, v in fields.items() if k != "iv"}
        self.assertIs(_plausible(without, 10), True)
        self.assertIs(_plausible({**without, "iv": b"\x00" * 11}, 10), False)

    def test_wrong_iv_length_is_refused_end_to_end(self):
        """11-byte IV, padded so the ciphertext still clears its own rule.

        Without the padding the ciphertext would drop below
        ``GCM_TAG_LENGTH`` and the test would pass for the wrong reason.
        """
        blob = self._poked(self._OFF_IV_LEN, 11, extra=b"\x00" * 11)
        fields = _parse_at(blob, 0, False)
        self.assertEqual(len(fields["iv"]), 11)
        self.assertEqual(len(fields["ciphertext"]), GCM_TAG_LENGTH)
        self._assert_gate_rejects(blob)

    # -- condition 6: ciphertext is at least a GCM tag --------------------

    def test_ciphertext_shorter_than_a_gcm_tag_is_refused(self):
        """``< 16`` — one byte short must already be refused."""
        blob = self._blob()
        short = blob[:-1]
        self.assertEqual(len(_parse_at(short, 0, False)["ciphertext"]),
                         GCM_TAG_LENGTH - 1)
        self._assert_gate_rejects(short)
        fields = _parse_at(blob, 0, False)
        for refused in (0, 1, GCM_TAG_LENGTH - 1):
            with self.subTest(ciphertext_length=refused):
                self.assertIs(
                    _plausible({**fields, "ciphertext": b"\x00" * refused}, 10),
                    False)
        self.assertIs(
            _plausible(
                {**fields, "ciphertext": b"\x00" * (GCM_TAG_LENGTH + 1)}, 10),
            True)

    # -- condition 7: keyIndex < pool_size -------------------------------

    def test_key_index_must_be_below_the_pool_size(self):
        """``keyIndex == pool_size`` is out: the bound is exclusive."""
        fields = _parse_at(self._blob(), 0, False)
        self.assertIs(_plausible({**fields, "key_index": 8}, 9), True)
        self.assertIs(_plausible({**fields, "key_index": 9}, 9), False)
        self.assertIs(_plausible({**fields, "key_index": 9}, 10), True)
        self.assertIs(_plausible({**fields, "key_index": 255}, 256), True)

    def test_key_index_bound_is_skipped_when_the_pool_size_is_unknown(self):
        """``pool_size=None`` means "cannot check", not "reject everything"."""
        fields = _parse_at(self._blob(), 0, False)
        self.assertIs(_plausible({**fields, "key_index": 255}, None), True)
        without = {k: v for k, v in fields.items() if k != "key_index"}
        self.assertIs(_plausible(without, 0), False)
        self.assertIs(_plausible(without, 1), True)

    def test_same_envelope_passes_at_pool_ten_and_fails_at_pool_nine(self):
        """Byte-identical envelope: the pool size is the only difference.

        This is what proves the rejection above comes from the keyIndex
        bound and not from anything else about the bytes.
        """
        blob = self._poked(self._OFF_KEY_INDEX, 9)
        self.assertEqual(parse_envelope(blob, pool_size=10)["key_index"], 9)
        self._assert_gate_rejects(blob, pool_size=9)

    # -- the gate's actual job: telling the two teeId readings apart ------

    def test_tee_id_present_envelope_fails_the_absent_prefix_reading(self):
        """A one-byte teeId length prefix is not printable ASCII.

        With teeId "T" the envelope opens ``0x01 'T' 'x' 'P'``, so reading it
        without the prefix decodes magicNumber as ``"\\x01T"`` — exactly the
        non-printable case the charset rule exists to catch.
        """
        blob = encode_envelope(
            TeeModel(device_id=self._DEVICE, tee_id="T"),
            b"\x00" * GCM_TAG_LENGTH)
        self.assertIs(_plausible(_parse_at(blob, 0, True), 10), True)
        self.assertIs(_plausible(_parse_at(blob, 0, False), 10), False)
        self.assertEqual(parse_envelope(blob, pool_size=10)["tee_id"], "T")

    def test_long_tee_id_wrong_reading_is_caught_by_length_not_by_the_gate(self):
        """teeId "TEE-1": its length prefix is the byte 5, which is printable,
        so the wrong reading's magicNumber "5T" sails straight past the
        charset rule and only dies on truncation. Both defences are needed —
        the charset rule is what fires in the one-byte-teeId case above.
        """
        blob = encode_envelope(
            TeeModel(device_id=self._DEVICE, tee_id="TEE-1"),
            b"\x00" * GCM_TAG_LENGTH)
        with self.assertRaises(DecryptionError) as caught:
            _parse_at(blob, 0, False)
        self.assertIn("truncated envelope", str(caught.exception))
        self.assertIs(_plausible(_parse_at(blob, 0, True), 10), True)
        self.assertEqual(parse_envelope(blob, pool_size=10)["tee_id"], "TEE-1")

    def test_when_both_readings_pass_the_gate_the_absent_prefix_wins(self):
        """The genuinely ambiguous case: a 120-byte teeId keeps both
        readings plausible, and ``parse_envelope`` reports the teeId-absent
        one first. Pins the documented preference order."""
        head = (b"x" + b"P" + bytes([2, 7, 1]) + b"D" + bytes([NONCE_LENGTH])
                + b"\x00" * 8 + bytes([0]))
        data = bytearray(head + bytes([0]) * (121 - len(head)))
        data += (b"XA" + bytes([2, 4, 1]) + b"D" + bytes([NONCE_LENGTH])
                 + b"\x00" * 8 + bytes([0]) + b"\x00" * GCM_TAG_LENGTH)
        self.assertEqual(len(data), 153)
        self.assertIs(_plausible(_parse_at(bytes(data), 0, False), 10), True)
        self.assertIs(_plausible(_parse_at(bytes(data), 0, True), 10), True)
        fields = parse_envelope(bytes(data), pool_size=10)
        self.assertEqual(fields["tee_id"], "")
        self.assertEqual(fields["key_index"], 7)

    # -- what the gate deliberately does not check ------------------------

    def test_gate_ignores_magic_value_nonce_length_and_timestamp(self):
        """Characterisation of the gate's gaps.

        ``_plausible`` constrains magicNumber only by length and character
        class — never by the value "XA" — and never looks at ``nonce_length``,
        ``timestamp_ms`` or the shape of ``device_id``. Pinning the gaps
        means tightening any of them later is a deliberate, reviewed change
        that shows up as a red test rather than a silent behaviour shift.
        """
        fields = _parse_at(self._blob(), 0, False)
        for accepted in (
                {"magic_number": "AB"},
                {"nonce_length": 0},
                {"nonce_length": 255},
                {"timestamp_ms": 0},
                {"timestamp_ms": (1 << 64) - 1},
                {"device_id": " "},
                {"device_id": "D" * 255},
        ):
            with self.subTest(field=accepted):
                self.assertIs(_plausible({**fields, **accepted}, 10), True)


class TestAesGcm(unittest.TestCase):

    def test_roundtrip(self):
        key, nonce = b"k" * 16, b"n" * 12
        ct = gcm_encrypt(key, nonce, b"hello")
        self.assertEqual(len(ct), len(b"hello") + 16)
        self.assertEqual(gcm_decrypt(key, nonce, ct), b"hello")

    def test_tamper_detected(self):
        key, nonce = b"k" * 16, b"n" * 12
        ct = bytearray(gcm_encrypt(key, nonce, b"hello"))
        ct[0] ^= 1
        with self.assertRaises(Exception):
            gcm_decrypt(key, nonce, bytes(ct))

    def test_wrong_key_is_reported_as_authentication_failure(self):
        ct = gcm_encrypt(b"k" * 16, b"n" * 12, b"hello")
        with self.assertRaises(DecryptionError) as caught:
            gcm_decrypt(b"x" * 16, b"n" * 12, ct)
        self.assertIn("authentication failed", str(caught.exception))

    @unittest.skipUnless("cryptography" in available_backends(),
                         "exercises the cryptography backend specifically")
    def test_programming_error_is_not_reported_as_authentication_failure(self):
        # Only an authentication-tag mismatch may become "authentication
        # failed". A bug inside the backend must surface as itself.
        decryptor = mock.MagicMock()
        decryptor.update.side_effect = TypeError("bug in caller")
        cipher = mock.MagicMock()
        cipher.return_value.decryptor.return_value = decryptor
        mod = (cipher, mock.MagicMock(), mock.MagicMock())
        with mock.patch("xpengmate.crypto._resolve",
                        return_value=("cryptography", mod)):
            with self.assertRaises(TypeError):
                gcm_decrypt(b"k" * 16, b"n" * 12, b"\x00" * 16)


class TestAesBackendsAgreeOnKnownVectors(unittest.TestCase):
    """Drive each AES backend by name against published vectors.

    The default backend (``cryptography``, then ``pycryptodome``) hides the other
    one, so each backend gets its own test. The vectors are FIPS-197 Appendix C.1
    (AES-128 ECB) and NIST GCM test case 2 (AES-128-GCM, zero key, zero IV). A
    backend that is not importable skips its own test, labelled unverified.
    """

    KEY = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    PLAIN = bytes.fromhex("00112233445566778899aabbccddeeff")
    CIPHER = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    GCM_KEY = bytes(16)
    GCM_IV = bytes(12)
    GCM_PLAIN = bytes(16)
    GCM_OUT = bytes.fromhex("0388dace60b6a392f328c2b971b2fe78"
                            "ab6e47d42cec13bdf53a67b21257bddf")

    def _require(self, backend):
        if backend not in available_backends():
            self.skipTest(f"unverified-backend: {backend} is not importable here")

    def _assert_vectors(self, backend):
        self.assertEqual(
            ecb_encrypt_raw(self.KEY, self.PLAIN, backend=backend), self.CIPHER)
        self.assertEqual(
            ecb_decrypt_raw(self.KEY, self.CIPHER, backend=backend), self.PLAIN)
        self.assertEqual(
            gcm_encrypt(self.GCM_KEY, self.GCM_IV, self.GCM_PLAIN,
                        backend=backend),
            self.GCM_OUT)
        self.assertEqual(
            gcm_decrypt(self.GCM_KEY, self.GCM_IV, self.GCM_OUT,
                        backend=backend),
            self.GCM_PLAIN)

    def test_cryptography_backend_matches_known_vectors(self):
        self._require("cryptography")
        self._assert_vectors("cryptography")

    def test_pycryptodome_backend_matches_known_vectors_unverified_backend(self):
        self._require("pycryptodome")
        self._assert_vectors("pycryptodome")

    def test_default_backend_is_the_first_importable_one(self):
        found = available_backends()
        if not found:
            self.skipTest("unverified-backend: no AES backend importable here")
        self.assertEqual(backend_name(), found[0])


class TestDumps(unittest.TestCase):

    def test_compact_json(self):
        self.assertEqual(dumps({"a": 1, "b": "x"}), b'{"a":1,"b":"x"}')

    def test_none_is_none(self):
        self.assertIsNone(dumps(None))

    def test_nan_rejected(self):
        with self.assertRaises(SigningError):
            dumps({"a": float("nan")})

    def test_passthrough_bytes(self):
        self.assertEqual(dumps(b"raw"), b"raw")



class TestDecryptAuthorizationWiresThePoolSize(unittest.TestCase):
    """The key-index bound must be reached from the only caller.

    ``_plausible`` refuses ``key_index >= pool_size``, but ``pool_size`` is
    optional and only ``decrypt_authorization`` knows the pool's length.
    Exercising the gate directly proves nothing about the wiring: drop the
    argument at the call site and an out-of-range index parses cleanly, then
    escapes from the next line as a bare ``IndexError`` -- which is not a
    failure this module offers its callers.
    """

    def _header(self, key_index):
        model = TeeModel(magic_number="XA", version=TEE_VERSION,
                         key_index=key_index, device_id="DEV", iv=b"",
                         nonce_length=0, timestamp_ms=1)
        return base64.b64encode(
            encode_envelope(model, b"x" * 32)).decode("ascii")

    def test_a_key_index_the_pool_cannot_satisfy_is_a_decryption_error(self):
        pool = SecretKeyPool((b"\x00" * 16,))
        with self.assertRaises(DecryptionError):
            decrypt_authorization(self._header(9), pool)

    def test_the_failure_is_not_an_index_error(self):
        # The pool subscript must not raise on the next line before anything
        # here can turn it into the module's own error.
        pool = SecretKeyPool((b"\x00" * 16,))
        try:
            decrypt_authorization(self._header(9), pool)
        except IndexError as exc:
            self.fail("escaped as IndexError: %r" % (exc,))
        except DecryptionError:
            pass
        else:
            self.fail("an unsatisfiable key index was accepted")

    def test_a_key_index_inside_the_pool_is_not_rejected_by_the_bound(self):
        # The bound must not become so eager that it refuses valid envelopes.
        # A zero-length IV is refused downstream, which is what proves the
        # index itself got past the gate.
        pool = SecretKeyPool((b"\x00" * 16, b"\x01" * 16, b"\x02" * 16))
        with self.assertRaises(DecryptionError) as caught:
            decrypt_authorization(self._header(2), pool)
        self.assertNotIn(
            "keyIndex", str(caught.exception),
            "a valid index was refused by the pool-size bound")


if __name__ == "__main__":
    unittest.main()