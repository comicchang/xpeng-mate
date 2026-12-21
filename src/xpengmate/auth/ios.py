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
from ..models import VehicleState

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


#: App Group plist keys observed to hold the widget's cached vehicle snapshots.
_WIDGET_CACHE_KEYS = (
    "WidgetCarStateData",
    "kXPAppGroupCookiesKeyWidgetCarStateData",
)


def _state_from_widget_cache_entry(payload: Mapping[str, object]) -> VehicleState:
    """Convert one ``WidgetCarStateData`` per-VIN dict into a :class:`VehicleState`."""
    state = VehicleState.from_payload(dict(payload))
    # Some widget cache builds store camelCase or snake_case aliases outside
    # the live-endpoint vocabulary; fill only missing fields without inventing.
    if state.battery_soc is None:
        raw_soc = payload.get("battery_soc", payload.get("batterySoc", payload.get("soc")))
        if isinstance(raw_soc, (int, float)) and not isinstance(raw_soc, bool):
            state.battery_soc = float(raw_soc)
    if state.total_mileage is None:
        raw_odo = payload.get("total_mileage", payload.get("totalMileage", payload.get("mileage")))
        if isinstance(raw_odo, (int, float)) and not isinstance(raw_odo, bool):
            state.total_mileage = float(raw_odo)
    if state.available_distance is None:
        raw_rng = payload.get("available_distance", payload.get("availableDistance", payload.get("remainRange")))
        if isinstance(raw_rng, (int, float)) and not isinstance(raw_rng, bool):
            state.available_distance = float(raw_rng)
    return state


def load_widget_cache(
    path: Union[str, Path],
    *,
    appgroup_key: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, VehicleState]:
    """Read offline ``WidgetCarStateData`` snapshots from an iOS App Group plist.

    Returns a ``{vin: VehicleState}`` mapping (empty dict when the cache key is
    absent). Makes zero network requests; decrypts encrypted plist entries via
    ``appgroup_key`` / ``XPENG_APPGROUP_KEY`` when needed.
    """
    p = Path(path)
    if not p.exists():
        raise ConfigurationError(f"widget cache file not found: {p}")
    raw = p.read_bytes()
    try:
        parsed = plistlib.loads(raw)
    except Exception:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise DecryptionError(f"{p} is neither a valid plist nor JSON") from exc
    if not isinstance(parsed, dict):
        raise DecryptionError(f"{p} does not contain a dictionary")

    blob: object = None
    for key in _WIDGET_CACHE_KEYS:
        if key in parsed:
            blob = parsed[key]
            break
    if blob is None:
        return {}
    if isinstance(blob, dict) and "value" in blob and len(blob) <= 2:
        blob = blob["value"]

    decoded: object = blob
    if isinstance(blob, (bytes, bytearray)):
        raw_bytes = bytes(blob)
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            resolved_key = resolve_appgroup_key(appgroup_key, environ)
            candidates = try_appgroup_decrypt(resolved_key, raw_bytes)
            decoded = None
            for cand in candidates:
                try:
                    decoded = json.loads(cand.decode("utf-8"))
                    break
                except Exception:
                    continue
            if decoded is None:
                raise DecryptionError(
                    "could not decrypt WidgetCarStateData with the supplied App Group key"
                )
    elif isinstance(blob, str):
        try:
            decoded = json.loads(blob)
        except ValueError as exc:
            raise DecryptionError("WidgetCarStateData is not valid JSON") from exc

    if not isinstance(decoded, dict):
        return {}
    out: Dict[str, VehicleState] = {}
    for vin, entry in decoded.items():
        if isinstance(vin, str) and vin.strip() and isinstance(entry, dict):
            out[vin.strip()] = _state_from_widget_cache_entry(entry)
    return out
