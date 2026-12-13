"""AES backend, imported lazily.

This package signs requests with HMAC-SHA256 (standard library). AES is only
needed for two things:

* decrypting the iOS App Group credential blob (``AES-128-ECB/PKCS7``), and
* building XP-Authorization (``AES-128-GCM``, no AAD).

We deliberately do not import AES at module import time — someone running only
offline request construction on a bare interpreter should still be able to use
this package.
"""

from __future__ import annotations

from typing import Optional

from .errors import CryptoUnavailableError, DecryptionError

_BACKEND = None


#: Backends this module can drive, in the order it prefers them.
BACKENDS = ("cryptography", "pycryptodome")


def _import_backend(name: str):
    """Return ``(name, handle)`` for one backend; ``ImportError`` if absent."""
    if name == "cryptography":
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        return ("cryptography", (Cipher, algorithms, modes))
    if name == "pycryptodome":
        import Crypto.Cipher.AES as _AES  # noqa: N813

        return ("pycryptodome", _AES)
    raise ValueError(f"unknown AES backend {name!r}; expected one of {BACKENDS}")


def _load_backend():
    """Return ("cryptography"|"pycryptodome", module) or raise.

    Tries ``cryptography`` first because it is the better-maintained and more
    widely available binding; falls back to ``pycryptodome``.
    """
    global _BACKEND
    if _BACKEND is not None:
        if _BACKEND[0] == "missing":
            raise CryptoUnavailableError(_BACKEND[1])
        return _BACKEND

    for name in BACKENDS:
        try:
            _BACKEND = _import_backend(name)
        except ImportError:
            continue
        return _BACKEND

    _BACKEND = (
        "missing",
        "no AES backend available — install 'cryptography' or 'pycryptodome'. "
        "Only needed for credential decryption and XP-Authorization; offline "
        "signing works without it.",
    )
    raise CryptoUnavailableError(_BACKEND[1])


def available_backends() -> "tuple[str, ...]":
    """Every backend in :data:`BACKENDS` importable on this interpreter.

    Tests use this to skip, and to name, the implementations they can pin.
    """
    found = []
    for name in BACKENDS:
        try:
            _import_backend(name)
        except ImportError:
            continue
        found.append(name)
    return tuple(found)


def _resolve(backend: Optional[str]):
    """The named backend when given, else the default from :func:`_load_backend`."""
    if backend is None:
        return _load_backend()
    try:
        return _import_backend(backend)
    except ImportError as exc:
        raise CryptoUnavailableError(
            f"AES backend {backend!r} is not importable: {exc}") from exc


def backend_name() -> str:
    """Name of the AES backend in use. Raises if none is available."""
    return _load_backend()[0]


def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes, block: int = 16) -> bytes:
    if not data or len(data) % block:
        raise DecryptionError("ciphertext length is not a whole number of blocks")
    pad = data[-1]
    if pad < 1 or pad > block or data[-pad:] != bytes([pad]) * pad:
        raise DecryptionError("invalid PKCS#7 padding — wrong key or not a "
                              "PKCS#7-padded ciphertext")
    return data[:-pad]


def ecb_decrypt(key: bytes, ciphertext: bytes) -> bytes:
    """AES-ECB decrypt + strip PKCS#7 padding.

    Used for the iOS App Group preference blob.

    Length is validated *before* the backend is called. Both backends raise
    their own ``ValueError`` on a non-block-aligned input, which would escape
    :func:`try_appgroup_decrypt`'s per-key-length retry loop and surface as a
    bare ``ValueError`` instead of the ``DecryptionError`` callers expect.
    """
    if len(key) not in (16, 24, 32):
        raise DecryptionError(f"AES key must be 16/24/32 bytes, got {len(key)}")
    if not ciphertext or len(ciphertext) % 16:
        raise DecryptionError(
            f"ciphertext length {len(ciphertext)} is not a positive multiple "
            "of the 16-byte AES block size — truncated or not an AES blob")
    name, mod = _load_backend()
    try:
        if name == "cryptography":
            Cipher, algorithms, modes = mod
            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            return _pkcs7_unpad(dec.update(ciphertext) + dec.finalize())
        cipher = mod.new(key, mod.MODE_ECB)
        return _pkcs7_unpad(cipher.decrypt(ciphertext))
    except DecryptionError:
        raise
    except ValueError as exc:
        # Backends signal malformed input with a bare ValueError.
        raise DecryptionError(f"AES-ECB decryption failed: {exc}") from exc


def ecb_encrypt(key: bytes, plaintext: bytes) -> bytes:
    """AES-ECB encrypt with PKCS#7 padding. Inverse of :func:`ecb_decrypt`."""
    if len(key) not in (16, 24, 32):
        raise DecryptionError(f"AES key must be 16/24/32 bytes, got {len(key)}")
    name, mod = _load_backend()
    padded = _pkcs7_pad(plaintext)
    if name == "cryptography":
        Cipher, algorithms, modes = mod
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(padded) + enc.finalize()
    return mod.new(key, mod.MODE_ECB).encrypt(padded)


def ecb_decrypt_raw(key: bytes, ciphertext: bytes,
                    backend: Optional[str] = None) -> bytes:
    """AES-ECB decrypt with no padding removal.

    For blobs whose padding is not PKCS#7 (the TEE ``secreteKey`` is NUL-padded
    to the block size). The caller strips whatever padding applies. ``backend``
    pins one implementation; by default the one :func:`backend_name` reports.
    """
    if len(key) not in (16, 24, 32):
        raise DecryptionError(f"AES key must be 16/24/32 bytes, got {len(key)}")
    if not ciphertext or len(ciphertext) % 16:
        raise DecryptionError(
            f"ciphertext length {len(ciphertext)} is not a positive multiple "
            "of the 16-byte AES block size")
    name, mod = _resolve(backend)
    try:
        if name == "cryptography":
            Cipher, algorithms, modes = mod
            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            return dec.update(ciphertext) + dec.finalize()
        return mod.new(key, mod.MODE_ECB).decrypt(ciphertext)
    except ValueError as exc:
        raise DecryptionError(f"AES-ECB decryption failed: {exc}") from exc


def ecb_encrypt_raw(key: bytes, plaintext: bytes,
                    backend: Optional[str] = None) -> bytes:
    """AES-ECB encrypt with no padding added. Inverse of :func:`ecb_decrypt_raw`.

    ``plaintext`` must already be a whole number of blocks. ``backend`` pins one
    implementation, as in :func:`ecb_decrypt_raw`.
    """
    if len(key) not in (16, 24, 32):
        raise DecryptionError(f"AES key must be 16/24/32 bytes, got {len(key)}")
    if not plaintext or len(plaintext) % 16:
        raise DecryptionError(
            f"plaintext length {len(plaintext)} is not a positive multiple "
            "of the 16-byte AES block size")
    name, mod = _resolve(backend)
    if name == "cryptography":
        Cipher, algorithms, modes = mod
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(plaintext) + enc.finalize()
    return mod.new(key, mod.MODE_ECB).encrypt(plaintext)


def gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes,
                aad: bytes = b"", backend: Optional[str] = None) -> bytes:
    """AES-GCM encrypt, returning ``ciphertext || tag``.

    ``aad`` defaults to empty because the recovered iOS chain performs GCM
    with no additional authenticated data. ``backend`` pins one implementation.
    """
    if len(nonce) != 12:
        raise DecryptionError(f"AES-GCM nonce must be 12 bytes, got {len(nonce)}")
    name, mod = _resolve(backend)
    if name == "cryptography":
        Cipher, algorithms, modes = mod
        enc = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
        if aad:
            enc.authenticate_additional_data(aad)
        ct = enc.update(plaintext) + enc.finalize()
        return ct + enc.tag
    cipher = mod.new(key, mod.MODE_GCM, nonce=nonce, mac_len=16)
    if aad:
        cipher.update(aad)
    ct, tag = cipher.encrypt_and_digest(plaintext)
    return ct + tag


def gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes,
                aad: bytes = b"", backend: Optional[str] = None) -> bytes:
    """AES-GCM decrypt; ``ciphertext`` is ``ct || tag``. Verifies the tag."""
    if len(nonce) != 12:
        raise DecryptionError(f"AES-GCM nonce must be 12 bytes, got {len(nonce)}")
    if len(ciphertext) < 16:
        raise DecryptionError("ciphertext shorter than the GCM tag")
    ct, tag = ciphertext[:-16], ciphertext[-16:]
    name, mod = _resolve(backend)
    if name == "cryptography":
        from cryptography.exceptions import InvalidTag

        Cipher, algorithms, modes = mod
        dec = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
        if aad:
            dec.authenticate_additional_data(aad)
        try:
            return dec.update(ct) + dec.finalize()
        except InvalidTag as exc:
            raise DecryptionError("AES-GCM authentication failed — wrong key "
                                  "or tampered ciphertext") from exc
    cipher = mod.new(key, mod.MODE_GCM, nonce=nonce, mac_len=16)
    if aad:
        cipher.update(aad)
    try:
        return cipher.decrypt_and_verify(ct, tag)
    except ValueError as exc:
        raise DecryptionError("AES-GCM authentication failed — wrong key or "
                              "tampered ciphertext") from exc


def normalize_appgroup_key(raw: str) -> bytes:
    """Turn the App Group key string into a 16- or 32-byte AES key.

    The iOS app derives its key from the user-supplied App Group key string
    (``XPENG_APPGROUP_KEY``) and NUL-pads it to 16 or 32 bytes.
    to the AES key length. The recovered source is ambiguous between a 128-bit
    and a 256-bit call, so both candidate lengths are returned for the caller to
    try, shortest first.
    """
    if isinstance(raw, bytes):
        raw_bytes = raw
    else:
        raw_bytes = raw.encode("utf-8")
    out = []
    for size in (16, 32):
        candidate = raw_bytes[:size].ljust(size, b"\x00")
        out.append(candidate)
    return out  # type: ignore[return-value]


def try_appgroup_decrypt(raw_key: str, ciphertext: bytes) -> "list[bytes]":
    """Decrypt ``ciphertext`` trying 128- then 256-bit key derivations.

    Returns every successful plaintext, so a caller can pick using a known
    plaintext shape (e.g. a JWT-looking ``eyJ`` prefix) rather than trusting
    padding alone — ECB decryption of a wrong key usually fails the padding
    check, but not always.
    """
    results = []
    for key in normalize_appgroup_key(raw_key):
        try:
            results.append(ecb_decrypt(key, ciphertext))
        except DecryptionError:
            continue
    return results