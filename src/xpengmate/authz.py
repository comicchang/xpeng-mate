"""XP-Authorization construction.

This is the one header that sits *inside* the signature: the Android client
signs once without it, wraps that first signature into XP-Authorization, then
signs again. Getting it wrong therefore does not produce a merely-unauthorised
request, it produces a signature the server will reject as malformed — which is
why this module is strict rather than forgiving.

Recovered pipeline (iOS ``-[XPTeeSecurityManager encode4Network:isNeedToken:]``
@0x103f67374)::

    sig_json  = {"xpSign": "<pass1 signature>"}
    sig_b64   = base64(sig_json)
    content   = sig_b64 + "&accessToken=..." + "&refreshToken=..."
    key       = base64decode(secretKeys[keyIndex]["key"])        # 16 bytes
    nonce     = 32 random characters
    plaintext = nonce_bytes + content_bytes
    body      = AES-128-GCM(key, iv=<12 random chars>, plaintext)  # ct||tag16

wrapped in a length-prefixed binary envelope, then Base64'd.

Envelope layout (``encodeTeeEncrypedModel:`` @0x103fccce68, decoder
``teeDecryptedModelDencodeData:`` @0x103fcd144)::

    [1B teeId_len][teeId]        omitted entirely when teeId == ""
    [2B magicNumber]             exactly two bytes, UTF-8
    [1B version]                 2
    [1B keyIndex]
    [1B deviceId_len][deviceId]
    [1B nonceLength]             32
    [8B timestamp]               epoch millis, big-endian, zero-padded
    [1B iv_len][iv]              12
    [GCM ciphertext || tag16]

The 8-byte timestamp is a big-endian *magnitude* (``hexDataWithLong:length:8``
@0x103fcd40c), not a little-endian integer and not ASCII hex.

The key pool itself is stored twice-encrypted: the App Group field
``WidgetTeeSecretKeyString`` carries ``secreteKey`` as Base64 ciphertext which
AES-128-ECB/PKCS7 with ``MD5(deviceId)`` reveals as a list of per-entry JSON
objects; each entry's ``key`` is 24 characters of Base64 decoding to the 16
byte AES-GCM key. :func:`load_secret_key_pool` performs that unwrapping.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from .crypto import ecb_decrypt_raw, gcm_encrypt
from .errors import AuthorizationError, DecryptionError, MissingCredentialsError

TEE_VERSION = 2
NONCE_LENGTH = 32
IV_LENGTH = 12
GCM_TAG_LENGTH = 16

# 'accessToken' / 'refreshToken' are the ids passed to tokenOperateIds on the
# isNeedToken=YES path (@0x103fced90). Order is significant: it determines the
# order of the '&'-joined fragments in the plaintext that gets encrypted.
TOKEN_OPERATE_IDS = ("accessToken", "refreshToken")

#: Both tokens are required in the proven envelope format
#: (``sign1&accessToken=…&refreshToken=…``); the native code refuses a missing
#: token on the isNeedToken path, and so does this builder. Blank-optional
#: omission applies to *header* fields only, never to envelope content.


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    """Strict Base64 decode.

    Whitespace is dropped first, so a payload wrapped across lines still
    decodes. Any other stray character is refused rather than skipped: silently
    ignoring it would hand the server different bytes than the device signed.
    """
    try:
        return base64.b64decode("".join(text.split()), validate=True)
    except ValueError as exc:  # binascii.Error is a ValueError subclass
        raise DecryptionError("payload is not valid Base64") from exc


def _random_ascii(n: int) -> bytes:
    """``n`` random printable-ASCII characters.

    The native helper draws from a printable alphabet rather than raw bytes,
    because these values end up Base64'd anyway and staying inside ASCII
    avoids any encoding ambiguity in the intermediate representation.
    """
    alphabet = ("ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                "abcdefghijklmnopqrstuvwxyz"
                "0123456789")
    raw = os.urandom(n)
    # bytes() needs code points, not characters — indexing the alphabet yields
    # a 1-character str, which bytes() rejects.
    return bytes(ord(alphabet[b % len(alphabet)]) for b in raw)


@dataclass(frozen=True)
class SecretKeyPool:
    """The per-install pool of AES-GCM keys used by the TEE envelope.

    ``keys`` is the ordered list of 16-byte AES keys exactly as they appear in
    the stored pool; index selection is the native client's choice and is not
    required to match.
    """

    keys: Sequence[bytes]

    def __len__(self) -> int:
        return len(self.keys)

    def __getitem__(self, index: int) -> bytes:
        return self.keys[index]

    @classmethod
    def from_entries(cls, entries: Sequence[dict]) -> "SecretKeyPool":
        keys = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise AuthorizationError(
                    f"secret key entry is {type(entry).__name__}, expected dict")
            raw = entry.get("key")
            if not isinstance(raw, str) or not raw:
                raise AuthorizationError("secret key entry has no string 'key' field")
            try:
                decoded = b64d(raw)
            except Exception as exc:
                raise AuthorizationError(
                    "secret key 'key' field is not valid Base64") from exc
            if len(decoded) != 16:
                raise AuthorizationError(
                    f"AES-GCM key must be 16 bytes, decoded {len(decoded)}")
            keys.append(decoded)
        if not keys:
            raise AuthorizationError("secret key pool is empty")
        return cls(tuple(keys))

    @classmethod
    def from_json(cls, raw: str) -> "SecretKeyPool":
        """Parse the decrypted pool.

        Three shapes are accepted, all reduced to the same ordered entries:

        * ``{"keys": [...]}``, whose value must be a list; each element is an
          entry object or a JSON string holding one;
        * a bare list of entry objects;
        * an index-keyed mapping, ``{0: {...}}`` as a literal or ``{"0": {...}}``
          as JSON; see :func:`_index_ordered_entries`.
        """
        parsed = _parse_pool_literal(raw)

        if isinstance(parsed, dict) and "keys" in parsed:
            raw_entries = parsed["keys"]
            if not isinstance(raw_entries, list):
                raise AuthorizationError(
                    "secret key pool 'keys' must be a list, got "
                    f"{type(raw_entries).__name__}")
        elif isinstance(parsed, list):
            raw_entries = parsed
        elif isinstance(parsed, dict) and parsed:
            raw_entries = _index_ordered_entries(parsed)
        else:
            raise AuthorizationError(
                "secret key pool must be {\"keys\": [...]}, a list, or an "
                "index-keyed mapping")

        entries = []
        for item in raw_entries:
            if isinstance(item, str):
                try:
                    entries.append(json.loads(item))
                except (ValueError, RecursionError, MemoryError) as exc:
                    raise AuthorizationError(
                        "secret key pool entry is a string but not JSON") from exc
            elif isinstance(item, dict):
                entries.append(item)
            else:
                raise AuthorizationError(
                    f"unsupported secret key entry type "
                    f"{type(item).__name__}")
        return cls.from_entries(entries)


_POOL_PADDING = b"\x00\x09"


def _parse_pool_literal(raw: str):
    """Decode the pool text: strict JSON first, then a restricted Python literal.

    The device's integer-keyed mapping is not valid JSON. It is accepted only
    as a literal whose keys are ints (bools excluded) and whose values are
    dicts; :func:`ast.literal_eval` executes no code, but its result is still
    checked before anything else sees it.
    """
    try:
        return json.loads(raw)
    except ValueError:
        pass
    except (RecursionError, MemoryError) as exc:
        raise AuthorizationError(
            "secret key pool is too deeply nested or too large to parse") from exc
    try:
        literal = ast.literal_eval(raw)
    except (ValueError, SyntaxError, TypeError, MemoryError,
            RecursionError) as exc:
        raise AuthorizationError(
            "secret key pool is not valid JSON and not a Python literal") from exc
    if not isinstance(literal, dict) or not literal:
        raise AuthorizationError(
            "secret key pool literal must be a non-empty integer-keyed mapping")
    for key, value in literal.items():
        if not isinstance(key, int) or isinstance(key, bool):
            raise AuthorizationError("secret key pool literal keys must be integers")
        if not isinstance(value, dict):
            raise AuthorizationError(
                "secret key pool literal values must be entry objects")
    return literal


def _index_of(key) -> Optional[int]:
    """The entry index a mapping key denotes, or ``None`` if it denotes none.

    A literal key is an int; a JSON object key is the canonical decimal string
    of one. Bools, signs, leading zeros and non-ASCII digits are not indices.
    """
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key
    if isinstance(key, str) and key.isascii() and key.isdigit():
        try:
            index = int(key)
        except ValueError:  # beyond the int-string length limit
            return None
        if str(index) == key:
            return index
    return None


def _index_ordered_entries(mapping: dict) -> list:
    """Normalise an index-keyed mapping to its entries in index order.

    ``{0: {...}}`` (literal) and ``{"0": {...}}`` (JSON) mean the same thing.
    Indices must be exactly ``0..n-1``: a gap would renumber the entries, and
    ``key_index`` would then select the wrong AES key without any error.
    """
    by_index: dict = {}
    for key, value in mapping.items():
        index = _index_of(key)
        if index is None:
            raise AuthorizationError(
                "secret key pool contains a key that is not an entry index")
        if index in by_index:
            raise AuthorizationError(f"secret key pool index {index} appears twice")
        if not isinstance(value, dict):
            raise AuthorizationError(
                f"secret key pool entry {index} is {type(value).__name__}, "
                "expected dict")
        by_index[index] = value
    if sorted(by_index) != list(range(len(by_index))):
        raise AuthorizationError(
            "secret key pool indices must run 0..n-1 without gaps")
    entries = []
    for index in range(len(by_index)):
        entry = by_index[index]
        declared = entry.get("index", index)
        if type(declared) is not int or declared != index:
            raise AuthorizationError(
                f"secret key pool entry {index} declares index {declared!r}")
        entries.append(entry)
    return entries


def load_secret_key_pool(secrete_key_b64: str, device_id: str) -> SecretKeyPool:
    """Unwrap the doubly-encrypted ``secreteKey`` blob from the App Group.

    ``secrete_key_b64`` is the Base64 ciphertext stored in
    ``WidgetTeeSecretKeyString.secreteKey``; ``device_id`` is the same device id
    that the envelope later carries, used here as the ECB key via
    ``MD5(UTF-8 deviceId)``.
    """
    if not device_id:
        raise MissingCredentialsError(
            "deviceId is required to unwrap the secret key pool — it is the "
            "MD5 key for the outer AES-128-ECB layer")
    try:
        ciphertext = b64d(secrete_key_b64)
    except Exception as exc:
        raise DecryptionError("secreteKey is not valid Base64") from exc
    if len(ciphertext) % 16:
        raise DecryptionError(
            f"secreteKey ciphertext length {len(ciphertext)} is not a "
            "multiple of the 16-byte AES block size")

    key = hashlib.md5(device_id.encode("utf-8")).digest()
    # The blob is block-padded with NUL or 0x09 bytes, not PKCS#7. Strip those
    # and require the object to close: a wrong key or other padding fails here.
    plaintext = ecb_decrypt_raw(key, ciphertext).rstrip(_POOL_PADDING)
    if not plaintext.endswith(b"}"):
        raise DecryptionError(
            "decrypted secret key pool does not end with '}' after removing "
            "padding — wrong deviceId or unknown padding")

    try:
        text = plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DecryptionError(
            "decrypted secret key pool is not UTF-8 — wrong deviceId") from exc
    return SecretKeyPool.from_json(text)


@dataclass
class TeeModel:
    """The fields that get serialised around the ciphertext."""

    device_id: str
    magic_number: str = "XA"
    version: int = TEE_VERSION
    tee_id: str = ""
    key_index: int = 0
    nonce_length: int = NONCE_LENGTH
    timestamp_ms: int = 0
    iv: bytes = b""


def encode_envelope(model: TeeModel, ciphertext: bytes) -> bytes:
    """Serialise :class:`TeeModel` plus ``ciphertext`` into the wire format."""
    magic = model.magic_number.encode("utf-8")
    if len(magic) != 2:
        raise AuthorizationError(
            f"magicNumber must be exactly 2 UTF-8 bytes, got {len(magic)} "
            f"({model.magic_number!r})")

    device = model.device_id.encode("utf-8")
    if len(device) > 255:
        raise AuthorizationError(
            "deviceId exceeds the 255-byte length prefix")
    if model.timestamp_ms < 0 or model.timestamp_ms >= 1 << 64:
        raise AuthorizationError(
            f"timestamp {model.timestamp_ms} does not fit the 8-byte field")

    out = bytearray()
    if model.tee_id:
        tee = model.tee_id.encode("utf-8")
        if len(tee) > 255:
            raise AuthorizationError("teeId exceeds the 255-byte length prefix")
        out += bytes([len(tee)]) + tee
    # magicNumber is fixed-width: no length prefix, truncated to fit the field.
    out += magic[:2]
    out += bytes([model.version & 0xFF])
    out += bytes([model.key_index & 0xFF])
    out += bytes([len(device)]) + device
    out += bytes([model.nonce_length & 0xFF])
    out += struct.pack(">Q", model.timestamp_ms)
    out += bytes([len(model.iv)]) + model.iv
    out += ciphertext
    return bytes(out)


def build_content(signature: str, tokens: dict,
                  include_tokens: bool = True) -> str:
    """Build the plaintext that becomes the envelope's payload.

    ``signature`` is the *first-pass* MAC. It is embedded as
    ``{"xpSign": sig}``, Base64'd, and — when ``include_tokens`` — followed by
    ``&id=value`` fragments in :data:`TOKEN_OPERATE_IDS` order. Both tokens are
    required: a missing or blank one is an error, never an empty fragment,
    because the native code raises on a missing token and a truncated envelope
    would fail in a far more opaque way.
    """
    sig_json = json.dumps({"xpSign": signature}, separators=(",", ":"))
    content = b64e(sig_json.encode("utf-8"))
    if not include_tokens:
        return content
    for token_id in TOKEN_OPERATE_IDS:
        value = tokens.get(token_id) or ""
        if not value.strip():
            raise MissingCredentialsError(
                f"token {token_id!r} is required to build XP-Authorization "
                f"(isNeedToken=YES path, @0x103fced90)")
        content += f"&{token_id}={value}"
    return content


def build_authorization(signature: str,
                        pool: SecretKeyPool,
                        device_id: str,
                        tokens: Optional[dict] = None,
                        magic_number: str = "XA",
                        tee_id: str = "",
                        include_tokens: bool = True,
                        clock: Optional[Callable[[], int]] = None,
                        rand: Optional[Callable[[int], bytes]] = None,
                        key_index: Optional[int] = None) -> str:
    """Produce the ``XP-Authorization`` header value.

    ``clock`` and ``rand`` are injectable so tests can pin the timestamp and
    the random nonce/IV, which is the only way to get a deterministic value out
    of this function.
    """
    if not signature:
        raise AuthorizationError("first-pass signature is required")
    if pool is None or len(pool) == 0:
        raise AuthorizationError(
            "no TEE secret key pool available — XP-Authorization wraps the "
            "first-pass signature in an AES-GCM envelope keyed from that "
            "pool, so it cannot be built without it. Supply the App Group "
            "tee_secret or XPENG_TEE_KEYS_JSON.")
    import time as _time
    clock = clock or (lambda: int(_time.time() * 1000))
    rand = rand or _random_ascii

    index = key_index if key_index is not None else (int.from_bytes(
        os.urandom(4), "big") % len(pool))
    if not 0 <= index < len(pool):
        raise AuthorizationError(
            f"key_index {index} outside pool of {len(pool)} keys")
    key = pool[index]

    nonce = rand(NONCE_LENGTH)
    iv = rand(IV_LENGTH)
    content = build_content(signature, tokens or {}, include_tokens)
    plaintext = nonce + content.encode("utf-8")

    ciphertext = gcm_encrypt(key, iv, plaintext)

    model = TeeModel(
        device_id=device_id,
        magic_number=magic_number,
        tee_id=tee_id,
        key_index=index,
        nonce_length=len(nonce),
        timestamp_ms=clock(),
        iv=iv,
    )
    return b64e(encode_envelope(model, ciphertext))


def _parse_at(data: bytes, start: int, tee_id_present: bool) -> dict:
    """Parse assuming a specific answer to the optional-teeId question."""
    pos = start

    def take(n: int) -> bytes:
        nonlocal pos
        if n < 0 or pos + n > len(data):
            raise DecryptionError(
                f"truncated envelope: wanted {n} bytes at offset {pos}, "
                f"only {max(0, len(data) - pos)} remain")
        chunk = data[pos:pos + n]
        pos += n
        return chunk

    out: dict = {"tee_id": ""}
    if tee_id_present:
        out["tee_id"] = take(take(1)[0]).decode("utf-8", "replace")
    out["magic_number"] = take(2).decode("utf-8", "replace")
    out["version"] = take(1)[0]
    out["key_index"] = take(1)[0]
    out["device_id"] = take(take(1)[0]).decode("utf-8", "replace")
    out["nonce_length"] = take(1)[0]
    out["timestamp_ms"] = struct.unpack(">Q", take(8))[0]
    iv_len = take(1)[0]
    out["iv"] = take(iv_len)
    out["ciphertext"] = data[pos:]
    return out


def _plausible(fields: dict, pool_size: Optional[int]) -> bool:
    """Sanity checks that distinguish the two teeId interpretations.

    With no length prefix for an absent teeId, the first byte of the envelope
    is the first byte of magicNumber — usually printable ASCII, i.e. a value
    no sane teeId length would take. So a wrong guess shows up either as a
    non-printable magic, a wrong version, or a trailing ciphertext that is not
    at least a GCM tag long.
    """
    magic = fields.get("magic_number", "")
    if len(magic) != 2 or not all(32 < ord(c) < 127 for c in magic):
        return False
    if fields.get("version") != TEE_VERSION:
        return False
    if not fields.get("device_id"):
        return False
    if len(fields.get("iv", b"")) not in (0, IV_LENGTH):
        return False
    if len(fields.get("ciphertext", b"")) < GCM_TAG_LENGTH:
        return False
    if pool_size is not None and fields.get("key_index", 0) >= pool_size:
        return False
    return True


def parse_envelope(data: bytes, pool_size: Optional[int] = None) -> dict:
    """Decode an XP-Authorization payload. Inverse of :func:`encode_envelope`.

    The ``teeId`` field is written only when non-empty and carries no
    presence flag, so the encoding is genuinely ambiguous: the same bytes are
    valid under both readings. Both are attempted and the one that yields a
    structurally valid envelope wins. Pass ``pool_size`` to additionally
    disambiguate via ``keyIndex``.

    Provided so a captured header can be validated against this implementation
    rather than taken on faith.
    """
    errors = []
    for tee_present in (False, True):
        try:
            fields = _parse_at(data, 0, tee_present)
        except DecryptionError as exc:
            errors.append(str(exc))
            continue
        if _plausible(fields, pool_size):
            return fields
        errors.append(
            f"teeId_present={tee_present}: magic={fields.get('magic_number')!r} "
            f"version={fields.get('version')} "
            f"ciphertext={len(fields.get('ciphertext', b''))}B")
    raise DecryptionError(
        "XP-Authorization envelope did not parse under either teeId "
        "interpretation: " + "; ".join(errors))


def decrypt_authorization(header_value: str, pool: SecretKeyPool,
                           device_id: Optional[str] = None) -> str:
    """Decrypt an XP-Authorization header back to its content string.

    For verification only. Requires the same key pool that produced it.
    """
    from .crypto import gcm_decrypt
    # Passing the pool size makes the key-index bound in `_plausible` reachable.
    # Without it, an out-of-range index parses cleanly and escapes below as a
    # bare IndexError, which is not a contract this module offers.
    fields = parse_envelope(b64d(header_value), len(pool))
    if device_id and fields["device_id"] != device_id:
        raise DecryptionError(
            f"envelope deviceId {fields['device_id']!r} does not match the "
            f"supplied {device_id!r}")
    key = pool[fields["key_index"]]
    plaintext = gcm_decrypt(key, fields["iv"], fields["ciphertext"])
    nonce_len = fields["nonce_length"]
    return plaintext[nonce_len:].decode("utf-8", "replace")


def _strip_pkcs7(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data.endswith(bytes([pad]) * pad):
        return data[:-pad]
    return data


def unwrap_envelope(b64_value: str, pool: SecretKeyPool) -> bytes:
    """Decrypt a server-returned ``XA`` response envelope (version 1 or 2).

    Server token-refresh and login responses wrap payloads in a ``XA`` envelope
    using the request's ephemeral key pool with ``version=1`` (no ``teeId``
    prefix) and PKCS#7 padding over ``<nonce><payload>``.
    """
    from .crypto import gcm_decrypt

    raw = b64d(b64_value)
    if len(raw) < 20:
        raise DecryptionError(f"response envelope too short ({len(raw)} bytes)")
    magic = raw[:2]
    if magic != b"XA":
        raise DecryptionError(f"unexpected response envelope magic {magic!r}")
    version = raw[2]
    if version not in (1, 2):
        raise DecryptionError(f"unsupported response envelope version {version}")
    key_index = raw[3]
    if not 0 <= key_index < len(pool):
        raise DecryptionError(
            f"response envelope key_index {key_index} outside pool of {len(pool)}"
        )
    dev_len = raw[4]
    pos = 5 + dev_len
    if pos + 10 > len(raw):
        raise DecryptionError("truncated response envelope header")
    nonce_len = raw[pos]
    pos += 1 + 8  # nonce_len + 8B big-endian timestamp
    iv_len = raw[pos]
    pos += 1
    if pos + iv_len + GCM_TAG_LENGTH > len(raw):
        raise DecryptionError("truncated response envelope IV/ciphertext")
    iv = raw[pos:pos + iv_len]
    ciphertext = raw[pos + iv_len:]
    plaintext = gcm_decrypt(pool[key_index], iv, ciphertext)
    unpadded = _strip_pkcs7(plaintext)
    if len(unpadded) < nonce_len:
        raise DecryptionError("response envelope plaintext shorter than nonce")
    return unpadded[nonce_len:]


def unwrap_jwt(b64_value: str, pool: SecretKeyPool) -> str:
    """Unwrap a server-returned ``XA`` envelope carrying a JWT string."""
    payload = unwrap_envelope(b64_value, pool)
    try:
        token = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DecryptionError("unwrapped token is not valid UTF-8") from exc
    if not token.startswith("eyJ"):
        raise DecryptionError("unwrapped payload does not look like a JWT")
    return token