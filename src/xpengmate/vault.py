"""Encrypted credential Vault: AEAD-sealed records with an external master key.

Design contract: see ``docs/architecture.md`` §4 and ``docs/SANITIZATION.md``:
§3 step 4 (the five user-visible states), §4.1 (AEAD record reusing
``crypto.gcm_encrypt``, external master key, deletion) and §4.3 (refresh state
machine). Acceptance conditions: ``docs/SANITIZATION.md``.

On-disk format, one file per profile at ``<vault_dir>/<profile>.xpvault``::

    {"format": "xpengmate-vault", "version": 1, "cipher": "AES-256-GCM",
     "nonce": "<base64, 12 random bytes>", "ciphertext": "<base64, ct || tag16>"}

The sealed plaintext is one JSON record: a status and every
:class:`~xpengmate.credentials.Credentials` field, the TEE key pool included
(§4.1: the pool belongs to the account record and must not be dropped). The GCM
associated data is ``format|version|profile``, so a file renamed to another
profile does not open.

Master key: 32 bytes, from ``XPENG_VAULT_KEY`` or from the file named by
``XPENG_VAULT_KEY_FILE``, as 64 hex digits or standard Base64. There is no default
key and none is derived from the vault path. The key file may not sit inside the
vault directory. Keeping the key out of the same backup set and config store
(§4.1, §5 item 2) is the operator's job; this module cannot check it.

Stored states: the five user-visible states of §3 step 4 (``ok``,
``refresh_pending``, ``needs_reauth``, ``protocol_error``, ``paused``). The
in-flight refresh conditions of §4.3 (``refreshing``, ``backoff``) belong to the
refresh lane at run time and are not stored. ``revoked`` (§4.6) is deletion, so
it has no record to carry.

Writes are atomic (temp file in the same directory, fsync, ``os.replace``) and
the file is mode ``0600``. :meth:`Vault.delete_profile` unlinks the ciphertext;
backup retention and rotation are outside this module (§4.6).
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Mapping, Optional, Tuple, Union

from .authz import SecretKeyPool
from .credentials import Credentials
from .crypto import gcm_decrypt, gcm_encrypt
from .errors import (AuthorizationError, ConfigurationError, DecryptionError,
                     XPengMateError)

FORMAT = "xpengmate-vault"
VERSION = 1
CIPHER = "AES-256-GCM"
SUFFIX = ".xpvault"
KEY_BYTES = 32
NONCE_BYTES = 12
#: Length of each TEE key; matches :meth:`SecretKeyPool.from_entries`.
TEE_KEY_BYTES = 16

ENV_VAULT_KEY = "XPENG_VAULT_KEY"
ENV_VAULT_KEY_FILE = "XPENG_VAULT_KEY_FILE"
ENV_VAULT_DIR = "XPENG_VAULT_DIR"
ENV_VAULT_PROFILE = "XPENG_VAULT_PROFILE"
DEFAULT_PROFILE = "default"

STATUS_OK = "ok"
STATUS_REFRESH_PENDING = "refresh_pending"
STATUS_NEEDS_REAUTH = "needs_reauth"
STATUS_PROTOCOL_ERROR = "protocol_error"
STATUS_PAUSED = "paused"
STATUSES = (STATUS_OK, STATUS_REFRESH_PENDING, STATUS_NEEDS_REAUTH,
            STATUS_PROTOCOL_ERROR, STATUS_PAUSED)

_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_HEX_KEY_RE = re.compile(r"[0-9a-fA-F]{%d}" % (KEY_BYTES * 2))
_RECORD_KEYS = frozenset({"status", "fields", "tee_pool"})
#: Every persisted credential field. ``_tee_pool`` is carried as ``tee_pool``.
_FIELD_NAMES = tuple(f.name for f in dataclasses.fields(Credentials)
                     if f.name != "_tee_pool")
_FIELD_SET = frozenset(_FIELD_NAMES)


class VaultError(XPengMateError):
    """Base class for Vault failures. Messages never carry key or credential text."""


class VaultKeyError(VaultError, ConfigurationError):
    """The master key is missing, contradictory, malformed or misplaced."""


class VaultFormatError(VaultError):
    """The file is not a Vault file, or is a version this build does not read."""


class VaultProfileError(VaultError):
    """The profile name is invalid, or no record exists under it."""


class VaultDecryptError(VaultError, DecryptionError):
    """A record failed authentication: wrong master key, or an altered or renamed file."""


@dataclass(frozen=True)
class VaultRecord:
    """One decrypted profile: its state and the credentials it holds."""

    profile: str
    status: str
    credentials: Credentials = dataclasses.field(repr=False)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64_field(envelope: dict, name: str, profile: str) -> bytes:
    value = envelope.get(name)
    if not isinstance(value, str):
        raise VaultFormatError(f"profile {profile!r}: {name} is missing")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        raise VaultFormatError(f"profile {profile!r}: {name} is not Base64") from None


def _aad(profile: str) -> bytes:
    """Associated data: binds the ciphertext to its format, version and name."""
    return f"{FORMAT}|v{VERSION}|{profile}".encode("utf-8")


def _check_status(status) -> None:
    if status not in STATUSES:
        raise VaultError(f"status {status!r} is not one of {', '.join(STATUSES)}")


def _decode_master_key(text: str, origin: str) -> bytes:
    if _HEX_KEY_RE.fullmatch(text):
        key = bytes.fromhex(text)
    else:
        try:
            key = base64.b64decode(text, validate=True)
        except ValueError:
            raise VaultKeyError(
                f"{origin} is neither {KEY_BYTES * 2} hex digits nor Base64"
            ) from None
    if len(key) != KEY_BYTES:
        raise VaultKeyError(
            f"{origin} must decode to {KEY_BYTES} bytes, got {len(key)}")
    return key


def _load_master_key(environ: Mapping[str, str],
                     directory: Path) -> Tuple[bytes, str]:
    """Return ``(key, source)`` where source is ``"env"`` or ``"file"``."""
    inline = (environ.get(ENV_VAULT_KEY) or "").strip()
    key_file = (environ.get(ENV_VAULT_KEY_FILE) or "").strip()
    if inline and key_file:
        raise VaultKeyError(
            f"set {ENV_VAULT_KEY} or {ENV_VAULT_KEY_FILE}, not both")
    if inline:
        return _decode_master_key(inline, ENV_VAULT_KEY), "env"
    if key_file:
        path = Path(key_file)
        if path.resolve().is_relative_to(directory.resolve()):
            raise VaultKeyError(
                f"{ENV_VAULT_KEY_FILE} points inside the vault directory; the "
                "master key must live outside it")
        try:
            st = path.stat()
            if (st.st_mode & 0o077) != 0:
                raise VaultKeyError(
                    f"{ENV_VAULT_KEY_FILE} at {path} has overly permissive mode "
                    f"{oct(st.st_mode & 0o777)}; run chmod 600")
            text = path.read_text(encoding="utf-8")
        except VaultKeyError:
            raise
        except (OSError, UnicodeDecodeError):
            raise VaultKeyError(
                f"cannot read {ENV_VAULT_KEY_FILE} at {path}") from None
        return _decode_master_key(text.strip(), ENV_VAULT_KEY_FILE), "file"
    raise VaultKeyError(
        f"no vault master key: set {ENV_VAULT_KEY} or {ENV_VAULT_KEY_FILE} "
        "(the key file must live outside the vault directory)")


def _encode_record(status: str, creds: Credentials) -> bytes:
    pool = creds._tee_pool
    tee_pool = None
    if pool is not None:
        keys = [bytes(key) for key in pool.keys]
        if not keys:
            raise VaultError("refusing to store an empty TEE key pool")
        for key in keys:
            if len(key) != TEE_KEY_BYTES:
                raise VaultError(
                    f"TEE key must be {TEE_KEY_BYTES} bytes, got {len(key)}")
        tee_pool = [{"key": _b64(key)} for key in keys]
    payload = {
        "status": status,
        "fields": {name: getattr(creds, name) for name in _FIELD_NAMES},
        "tee_pool": tee_pool,
    }
    return json.dumps(payload, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _decode_record(plaintext: bytes) -> Tuple[str, Credentials]:
    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except ValueError:
        raise VaultFormatError("decrypted record is not valid JSON") from None
    if not isinstance(payload, dict) or set(payload) != _RECORD_KEYS:
        raise VaultFormatError("decrypted record has an unexpected shape")
    status = payload["status"]
    if status not in STATUSES:
        raise VaultFormatError(f"decrypted record has unknown status {status!r}")
    fields = payload["fields"]
    if not isinstance(fields, dict):
        raise VaultFormatError("decrypted record: 'fields' is not an object")
    unknown = sorted(set(fields) - _FIELD_SET)
    if unknown:
        raise VaultFormatError(
            "decrypted record carries unknown credential field(s): "
            + ", ".join(unknown))
    pool = None
    tee = payload["tee_pool"]
    if tee is not None:
        if not isinstance(tee, list):
            raise VaultFormatError("decrypted record: 'tee_pool' is not a list")
        try:
            pool = SecretKeyPool.from_entries(tee)
        except AuthorizationError:
            raise VaultFormatError(
                "decrypted record: TEE key pool is malformed") from None
    return status, Credentials(**fields, _tee_pool=pool)


def _fsync_dir(directory: Path) -> None:
    """Persist a rename or unlink in the directory entry. Best effort."""
    with contextlib.suppress(OSError):
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _atomic_write(target: Path, data: bytes) -> None:
    """Replace ``target`` with ``data``: temp file, fsync, rename. Mode 0600."""
    directory = target.parent
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(directory),
                                    prefix=f".{target.name}.", suffix=".tmp")
    try:
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if fd != -1:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise
    _fsync_dir(directory)


class Vault:
    """Encrypted store of credential records, one file per profile.

    Construct with :meth:`from_environ` in normal use. ``repr`` shows the
    directory and where the key came from, never the key.
    """

    def __init__(self, directory: Union[str, Path], key: bytes,
                 key_source: str) -> None:
        if len(key) != KEY_BYTES:
            raise VaultKeyError(f"master key must be {KEY_BYTES} bytes")
        self._directory = Path(directory)
        self._key = bytes(key)
        self._key_source = key_source

    @classmethod
    def from_environ(cls,
                     vault_dir: Optional[Union[str, Path]] = None,
                     environ: Optional[Mapping[str, str]] = None) -> "Vault":
        """Open the Vault at ``vault_dir`` (else ``XPENG_VAULT_DIR``) with the
        master key taken from ``environ`` (default: ``os.environ``)."""
        env = os.environ if environ is None else environ
        directory = vault_dir or (env.get(ENV_VAULT_DIR) or "").strip()
        if not directory:
            raise VaultError(
                f"no vault directory: set {ENV_VAULT_DIR} or pass --vault-dir")
        key, source = _load_master_key(env, Path(directory))
        return cls(directory, key, source)

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def key_source(self) -> str:
        return self._key_source

    def __repr__(self) -> str:
        return (f"Vault(directory={str(self._directory)!r}, "
                f"key_source={self._key_source!r})")

    def save(self, profile: str, creds: Credentials,
             status: str = STATUS_OK) -> None:
        """Seal ``creds`` under ``profile``, replacing any earlier record atomically."""
        path = self._profile_path(profile)
        if not isinstance(creds, Credentials):
            raise TypeError(
                f"save() needs Credentials, not {type(creds).__name__}")
        _check_status(status)
        plaintext = _encode_record(status, creds)
        _atomic_write(path, self._seal(profile, plaintext))

    def read(self, profile: str) -> VaultRecord:
        """Decrypt and return the profile's status and credentials."""
        path = self._profile_path(profile)
        try:
            blob = path.read_bytes()
        except FileNotFoundError:
            raise VaultProfileError(
                f"no profile {profile!r} in the vault") from None
        status, creds = _decode_record(self._open(profile, blob))
        return VaultRecord(profile=profile, status=status, credentials=creds)

    def load(self, profile: str) -> Credentials:
        """Decrypt and return the profile's credentials."""
        return self.read(profile).credentials

    def delete_profile(self, profile: str) -> None:
        """Remove the profile's ciphertext. Afterwards :meth:`load` fails."""
        path = self._profile_path(profile)
        try:
            os.unlink(path)
        except FileNotFoundError:
            raise VaultProfileError(
                f"no profile {profile!r} in the vault") from None
        _fsync_dir(self._directory)

    def list_profiles(self) -> List[str]:
        """Profile names with a record on disk. Reads no key material."""
        if not self._directory.is_dir():
            return []
        names = []
        for entry in self._directory.iterdir():
            name = entry.name
            if name.startswith(".") or not name.endswith(SUFFIX):
                continue
            stem = name[:-len(SUFFIX)]
            if _PROFILE_RE.fullmatch(stem) and entry.is_file():
                names.append(stem)
        return sorted(names)

    def _profile_path(self, profile: str) -> Path:
        # The name becomes a path component, so it is validated before any use.
        # The rejected value is not echoed back.
        if not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile):
            raise VaultProfileError(
                "profile name must be 1-64 characters of letters, digits, '_' "
                "or '-', starting with a letter or digit")
        return self._directory / f"{profile}{SUFFIX}"

    def _seal(self, profile: str, plaintext: bytes) -> bytes:
        nonce = os.urandom(NONCE_BYTES)
        sealed = gcm_encrypt(self._key, nonce, plaintext, aad=_aad(profile))
        envelope = {
            "format": FORMAT,
            "version": VERSION,
            "cipher": CIPHER,
            "nonce": _b64(nonce),
            "ciphertext": _b64(sealed),
        }
        return (json.dumps(envelope, indent=2, sort_keys=True) + "\n").encode("utf-8")

    def _open(self, profile: str, blob: bytes) -> bytes:
        try:
            envelope = json.loads(blob.decode("utf-8"))
        except ValueError:
            raise VaultFormatError(f"profile {profile!r}: file is not JSON") from None
        if not isinstance(envelope, dict) or envelope.get("format") != FORMAT:
            raise VaultFormatError(f"profile {profile!r}: not a {FORMAT} file")
        version = envelope.get("version")
        if type(version) is not int or version != VERSION:
            raise VaultFormatError(
                f"profile {profile!r}: vault format version {version!r} is not "
                f"supported; this build reads version {VERSION}")
        if envelope.get("cipher") != CIPHER:
            raise VaultFormatError(f"profile {profile!r}: unsupported cipher")
        nonce = _b64_field(envelope, "nonce", profile)
        sealed = _b64_field(envelope, "ciphertext", profile)
        if len(nonce) != NONCE_BYTES:
            raise VaultFormatError(
                f"profile {profile!r}: nonce is not {NONCE_BYTES} bytes")
        try:
            return gcm_decrypt(self._key, nonce, sealed, aad=_aad(profile))
        except DecryptionError:
            raise VaultDecryptError(
                f"profile {profile!r}: authentication failed; the master key is "
                "wrong, or the file was altered or renamed") from None


def load_vault_credentials(environ: Optional[Mapping[str, str]] = None
                           ) -> Credentials:
    """Credentials of the profile named by ``XPENG_VAULT_PROFILE``.

    The profile defaults to :data:`DEFAULT_PROFILE`. The directory and master key
    come from the environment, as in :meth:`Vault.from_environ`.
    """
    env = os.environ if environ is None else environ
    profile = (env.get(ENV_VAULT_PROFILE) or "").strip() or DEFAULT_PROFILE
    return Vault.from_environ(environ=env).load(profile)


__all__ = [
    "CIPHER",
    "DEFAULT_PROFILE",
    "ENV_VAULT_DIR",
    "ENV_VAULT_KEY",
    "ENV_VAULT_KEY_FILE",
    "ENV_VAULT_PROFILE",
    "FORMAT",
    "STATUSES",
    "STATUS_NEEDS_REAUTH",
    "STATUS_OK",
    "STATUS_PAUSED",
    "STATUS_PROTOCOL_ERROR",
    "STATUS_REFRESH_PENDING",
    "SUFFIX",
    "VERSION",
    "Vault",
    "VaultDecryptError",
    "VaultError",
    "VaultFormatError",
    "VaultKeyError",
    "VaultProfileError",
    "VaultRecord",
    "load_vault_credentials",
]
