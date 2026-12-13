"""iOS device-file credential source: the App Group cookie plist.

Platform: iOS (unencrypted local backup or jailbroken device). The file is
``<AppGroup>/Library/Preferences/group.xiaopeng.cookie.plist`` as extracted
from the operator's own device/backup. Encrypted string values are
AES-ECB/PKCS7 ciphertext under the app's App Group key string (NUL-padded to
16 or 32 bytes), supplied at runtime via ``--appgroup-key`` or
``XPENG_APPGROUP_KEY`` (never bundled in this repository). Both 128-bit and
256-bit derivations are tried and :func:`load_appgroup_credentials` selects
among them using field-shape validation rather than trusting padding alone.

The TEE secret pool (``WidgetTeeSecretKeyString``) travels in the same plist
and is parsed into the credential's pool; see :mod:`xpengmate.credentials`.
"""

from __future__ import annotations

import json
import plistlib
import re
from pathlib import Path
from typing import Dict, Mapping, Optional, Union

from ..constants import resolve_appgroup_key
from ..credentials import (
    KEYCHAIN_DEVICE_KEY,
    KEY_MAP,
    Credentials,
    apply_entries,
)
from ..crypto import try_appgroup_decrypt
from ..errors import ConfigurationError, DecryptionError

#: A plain device UUID as stored under ``kKeyChainServiceNameDevice``.
_UUID_BYTES = re.compile(rb"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                         rb"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


def _looks_like_token(value: str) -> bool:
    """Heuristic for choosing among candidate decryptions.

    Access tokens on this platform are JWT-shaped (three Base64 segments
    separated by dots) or otherwise long opaque strings. Requiring length > 16
    rejects the classic wrong-key result: a block that happens to end in valid
    PKCS#7 padding and decodes to short garbage.
    """
    stripped = value.strip()
    if len(stripped) < 16:
        return False
    if stripped.count(".") == 2 and stripped.startswith("ey"):
        return True
    return all(c.isprintable() or c.isspace() for c in stripped)


#: Format a decrypted App Group value must have. A field listed here has no
#: fallback: when no decryption candidate passes, the entry is refused.
_DIGITS = re.compile(r"[0-9]+")
_VIN = re.compile(r"[A-Za-z0-9]{17}")


def _is_uid(text: str) -> bool:
    return _DIGITS.fullmatch(text) is not None


def _is_vin(text: str) -> bool:
    return _VIN.fullmatch(text) is not None


_FIELD_FORMATS = {
    "access_token": _looks_like_token,
    "refresh_token": _looks_like_token,
    "uid": _is_uid,
    "vin": _is_vin,
}


def _select_candidate(raw_key: str, field_name: str, texts: list) -> str:
    """Pick the decryption candidate for one App Group entry.

    ``try_appgroup_decrypt`` returns every padding-valid plaintext, and the
    128- and 256-bit derivations can both yield one. A field with a format
    check takes the first candidate that passes it and is refused if none
    does; a field without one takes the first candidate.
    """
    check = _FIELD_FORMATS.get(field_name)
    if check is None:
        return texts[0]
    for text in texts:
        if check(text):
            return text
    raise DecryptionError(
        f"no decryption of {raw_key} is a plausible {field_name} value — "
        "the blob may use the other key derivation, or the wrong key")


def load_appgroup_credentials(
    path: Union[str, Path],
    *,
    appgroup_key: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Credentials:
    """Load credentials from an iOS App Group ``.plist``.

    Handles both a plist container (``{key: {value: bytes}}``, the
    ``NSUserDefaults`` layout) and a flat ``{key: bytes}`` mapping. When
    encrypted ``bytes`` values are present, ``appgroup_key`` (or
    ``XPENG_APPGROUP_KEY`` in ``environ``) is required.
    """
    path = Path(path)
    if not path.exists():
        raise ConfigurationError(f"credential file not found: {path}")
    raw = path.read_bytes()
    try:
        parsed = plistlib.loads(raw)
    except Exception:
        # Some extractions store the decrypted plist as JSON instead.
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise DecryptionError(
                f"{path} is neither a valid plist nor JSON") from exc
    if not isinstance(parsed, dict):
        raise DecryptionError(f"{path} does not contain a dictionary")

    resolved_key: Optional[str] = None
    entries: Dict[str, str] = {}
    for raw_key, value in parsed.items():
        if raw_key not in KEY_MAP:
            continue
        field_name = KEY_MAP[raw_key]
        # NSUserDefaults layout nests the payload one level down.
        if isinstance(value, dict) and "value" in value:
            value = value["value"]
        is_plain_uuid = (raw_key == KEYCHAIN_DEVICE_KEY
                         and isinstance(value, (bytes, bytearray))
                         and _UUID_BYTES.fullmatch(bytes(value)) is not None)
        if is_plain_uuid:
            # Plain text, not ciphertext: 36 bytes cannot be AES-ECB output.
            value = bytes(value).decode("ascii")
        if isinstance(value, (bytes, bytearray)):
            if resolved_key is None:
                resolved_key = resolve_appgroup_key(appgroup_key, environ)
            candidates = try_appgroup_decrypt(resolved_key, bytes(value))
            if not candidates:
                raise DecryptionError(
                    f"could not decrypt {raw_key} with the supplied App Group "
                    "key — verify XPENG_APPGROUP_KEY or check if the plist is "
                    "already decrypted")
            texts = [candidate.decode("utf-8", "replace")
                     for candidate in candidates]
            value = _select_candidate(raw_key, field_name, texts)
        entries[raw_key] = str(value)

    # Device id is resolved before the TEE blob is unwrapped, whatever order
    # the entries came in; see credentials.apply_entries.
    return apply_entries(Credentials(source=str(path)), entries, str(path))
