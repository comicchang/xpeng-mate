#!/usr/bin/env python3
"""parse_ios_creds.py — Inspect iOS XPeng local session artifacts (pure stdlib).

Handles three artifact types from a user's own iOS backup or device dump:
  1. App Group plist (``group.xiaopeng.cookie.plist``): parses XML/binary plist
     and optionally decrypts ``kXPAppGroupCookiesKey*`` AES-ECB/PKCS7 values
     when the user supplies ``--appgroup-key`` (or ``XPENG_APPGROUP_KEY`` env).
  2. ``tee_store`` blobs: structural & entropy triage (bplist / JSON / DER / high-entropy).
  3. Keychain dump text/JSONL: filters third-party SDK noise and highlights app group items.

Security:
  - No decryption key is hardcoded in this script.
  - Default output is redacted (prefix + length + sha256[:16]); pass ``--full`` explicitly.
  - Pure stdlib, zero network I/O.

Usage:
  python3 scripts/extract/parse_ios_creds.py <artifact_path> [--appgroup-key KEY] [--full] [--json]
  python3 scripts/extract/parse_ios_creds.py --dir <dump_dir> [--appgroup-key KEY] [--full] [--json]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import os
import plistlib
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


XPENG_COOKIE_KEYS = {
    "kXPAppGroupCookiesKeyAccessToken",
    "kXPAppGroupCookiesKeyRefreshToken",
    "kXPAppGroupCookiesKeyUid",
    "kXPAppGroupCookiesKeyVin",
    "kXPAppGroupCookiesKeyWidgetTeeSecretKeyString",
    "kXPAppGroupCookiesKeyWidgetTeeSecretKeyData",
    "kXPAppGroupCookiesKeyAccessTokenExpireTime",
    "kXPAppGroupCookiesKeyRefreshTokenExpireTime",
    "kXPAppGroupCookiesKeyUserId",
    "kXPAppGroupCookiesKeyVehicleId",
    "kXPAppGroupCookiesKeyPhoneNumber",
    "kXPAppGroupCookiesKeyRegion",
    "kXPAppGroupCookiesKeyEnvironment",
    "kXPAppGroupCookiesKeyLastLoginTime",
    "kXPAppGroupCookiesKeySessionId",
}

XPENG_KEYCHAIN_SUFFIX = "com.xiaopeng.XiaoPengQiChe"

THIRD_PARTY_PREFIXES = (
    "com.apple.",
    "com.google.",
    "com.facebook.",
    "com.tencent.",
    "com.alibaba.",
    "com.jiguang.",
    "com.igexin.",
    "com.meizu.",
    "com.xiaomi.",
    "com.huawei.",
    "com.umeng.",
    "com.crashlytics.",
    "com.fabric.",
    "com.adjust.",
    "com.appsflyer.",
    "com.amplitude.",
    "com.mixpanel.",
    "com.sensors.",
    "com.growingio.",
    "com.bugly.",
)

_APPGROUP_KEY_PREFIX = "kXPAppGroupCookiesKey"
_PRINTABLE_RATIO = 0.85

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_INV_SBOX = (
    0x52, 0x09, 0x6A, 0xD5, 0x30, 0x36, 0xA5, 0x38, 0xBF, 0x40, 0xA3, 0x9E, 0x81, 0xF3, 0xD7, 0xFB,
    0x7C, 0xE3, 0x39, 0x82, 0x9B, 0x2F, 0xFF, 0x87, 0x34, 0x8E, 0x43, 0x44, 0xC4, 0xDE, 0xE9, 0xCB,
    0x54, 0x7B, 0x94, 0x32, 0xA6, 0xC2, 0x23, 0x3D, 0xEE, 0x4C, 0x95, 0x0B, 0x42, 0xFA, 0xC3, 0x4E,
    0x08, 0x2E, 0xA1, 0x66, 0x28, 0xD9, 0x24, 0xB2, 0x76, 0x5B, 0xA2, 0x49, 0x6D, 0x8B, 0xD1, 0x25,
    0x72, 0xF8, 0xF6, 0x64, 0x86, 0x68, 0x98, 0x16, 0xD4, 0xA4, 0x5C, 0xCC, 0x5D, 0x65, 0xB6, 0x92,
    0x6C, 0x70, 0x48, 0x50, 0xFD, 0xED, 0xB9, 0xDA, 0x5E, 0x15, 0x46, 0x57, 0xA7, 0x8D, 0x9D, 0x84,
    0x90, 0xD8, 0xAB, 0x00, 0x8C, 0xBC, 0xD3, 0x0A, 0xF7, 0xE4, 0x58, 0x05, 0xB8, 0xB3, 0x45, 0x06,
    0xD0, 0x2C, 0x1E, 0x8F, 0xCA, 0x3F, 0x0F, 0x02, 0xC1, 0xAF, 0xBD, 0x03, 0x01, 0x13, 0x8A, 0x6B,
    0x3A, 0x91, 0x11, 0x41, 0x4F, 0x67, 0xDC, 0xEA, 0x97, 0xF2, 0xCF, 0xCE, 0xF0, 0xB4, 0xE6, 0x73,
    0x96, 0xAC, 0x74, 0x22, 0xE7, 0xAD, 0x35, 0x85, 0xE2, 0xF9, 0x37, 0xE8, 0x1C, 0x75, 0xDF, 0x6E,
    0x47, 0xF1, 0x1A, 0x71, 0x1D, 0x29, 0xC5, 0x89, 0x6F, 0xB7, 0x62, 0x0E, 0xAA, 0x18, 0xBE, 0x1B,
    0xFC, 0x56, 0x3E, 0x4B, 0xC6, 0xD2, 0x79, 0x20, 0x9A, 0xDB, 0xC0, 0xFE, 0x78, 0xCD, 0x5A, 0xF4,
    0x1F, 0xDD, 0xA8, 0x33, 0x88, 0x07, 0xC7, 0x31, 0xB1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xEC, 0x5F,
    0x60, 0x51, 0x7F, 0xA9, 0x19, 0xB5, 0x4A, 0x0D, 0x2D, 0xE5, 0x7A, 0x9F, 0x93, 0xC9, 0x9C, 0xEF,
    0xA0, 0xE0, 0x3B, 0x4D, 0xAE, 0x2A, 0xF5, 0xB0, 0xC8, 0xEB, 0xBB, 0x3C, 0x83, 0x53, 0x99, 0x61,
    0x17, 0x2B, 0x04, 0x7E, 0xBA, 0x77, 0xD6, 0x26, 0xE1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0C, 0x7D,
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36, 0x6C, 0xD8, 0xAB, 0x4D)


def _xtime(a: int) -> int:
    a <<= 1
    return (a ^ 0x1B) & 0xFF if a & 0x100 else a


def _gmul(a: int, b: int) -> int:
    product = 0
    for _ in range(8):
        if b & 1:
            product ^= a
        a = _xtime(a)
        b >>= 1
    return product


def _expand_key(key: bytes) -> Tuple[List[List[int]], int]:
    if len(key) not in (16, 24, 32):
        raise ValueError("AES key must be 16, 24, or 32 bytes")
    nk = len(key) // 4
    rounds = nk + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (rounds + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [_SBOX[temp[1]], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
            temp[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    return words, rounds


def _add_round_key(state: List[int], words: List[List[int]], rnd: int) -> None:
    for c in range(4):
        w = words[4 * rnd + c]
        for r in range(4):
            state[r + 4 * c] ^= w[r]


def _shift_rows(state: List[int]) -> None:
    for r in range(1, 4):
        row = state[r::4]
        state[r::4] = row[r:] + row[:r]


def _inv_shift_rows(state: List[int]) -> None:
    for r in range(1, 4):
        row = state[r::4]
        state[r::4] = row[-r:] + row[:-r]


def _mix_columns(state: List[int]) -> None:
    for c in range(4):
        a = state[4 * c:4 * c + 4]
        state[4 * c + 0] = _gmul(a[0], 2) ^ _gmul(a[1], 3) ^ a[2] ^ a[3]
        state[4 * c + 1] = a[0] ^ _gmul(a[1], 2) ^ _gmul(a[2], 3) ^ a[3]
        state[4 * c + 2] = a[0] ^ a[1] ^ _gmul(a[2], 2) ^ _gmul(a[3], 3)
        state[4 * c + 3] = _gmul(a[0], 3) ^ a[1] ^ a[2] ^ _gmul(a[3], 2)


def _inv_mix_columns(state: List[int]) -> None:
    for c in range(4):
        a = state[4 * c:4 * c + 4]
        state[4 * c + 0] = _gmul(a[0], 14) ^ _gmul(a[1], 11) ^ _gmul(a[2], 13) ^ _gmul(a[3], 9)
        state[4 * c + 1] = _gmul(a[0], 9) ^ _gmul(a[1], 14) ^ _gmul(a[2], 11) ^ _gmul(a[3], 13)
        state[4 * c + 2] = _gmul(a[0], 13) ^ _gmul(a[1], 9) ^ _gmul(a[2], 14) ^ _gmul(a[3], 11)
        state[4 * c + 3] = _gmul(a[0], 11) ^ _gmul(a[1], 13) ^ _gmul(a[2], 9) ^ _gmul(a[3], 14)


def _encrypt_block(block: bytes, words: List[List[int]], rounds: int) -> bytes:
    state = list(block)
    _add_round_key(state, words, 0)
    for rnd in range(1, rounds):
        state = [_SBOX[b] for b in state]
        _shift_rows(state)
        _mix_columns(state)
        _add_round_key(state, words, rnd)
    state = [_SBOX[b] for b in state]
    _shift_rows(state)
    _add_round_key(state, words, rounds)
    return bytes(state)


def _decrypt_block(block: bytes, words: List[List[int]], rounds: int) -> bytes:
    state = list(block)
    _add_round_key(state, words, rounds)
    for rnd in range(rounds - 1, 0, -1):
        state = [_INV_SBOX[b] for b in state]
        _inv_shift_rows(state)
        _add_round_key(state, words, rnd)
        _inv_mix_columns(state)
    state = [_INV_SBOX[b] for b in state]
    _inv_shift_rows(state)
    _add_round_key(state, words, 0)
    return bytes(state)


def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    n = block - (len(data) % block)
    return data + bytes([n]) * n


def _pkcs7_unpad(data: bytes, block: int = 16) -> bytes:
    if not data or len(data) % block:
        raise ValueError("bad PKCS7 length")
    n = data[-1]
    if not 1 <= n <= block or data[-n:] != bytes([n]) * n:
        raise ValueError("bad PKCS7 padding")
    return data[:-n]


def aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    words, rounds = _expand_key(key)
    padded = _pkcs7_pad(data)
    return b"".join(_encrypt_block(padded[i:i + 16], words, rounds) for i in range(0, len(padded), 16))


def aes_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    words, rounds = _expand_key(key)
    if not data or len(data) % 16:
        raise ValueError("ciphertext length must be a non-zero multiple of 16")
    plain = b"".join(_decrypt_block(data[i:i + 16], words, rounds) for i in range(0, len(data), 16))
    return _pkcs7_unpad(plain)


def appgroup_key_bytes(key: str, length: int = 16) -> bytes:
    raw = key.encode("utf-8")
    if len(raw) > length:
        raise ValueError(f"app group key is longer than {length} bytes")
    return raw.ljust(length, b"\x00")


def _looks_like_plaintext(data: bytes) -> bool:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not text:
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\t\n\r")
    return printable / len(text) >= _PRINTABLE_RATIO


def _ciphertext_candidates(value: Any) -> List[Tuple[str, bytes]]:
    if isinstance(value, bytes):
        return [("data", value)]
    s = value.strip()
    candidates: List[Tuple[str, bytes]] = []
    try:
        candidates.append(("base64", base64.b64decode(s, validate=True)))
    except (binascii.Error, ValueError):
        pass
    hexs = s[2:] if s.lower().startswith("0x") else s
    if re.fullmatch(r"[0-9a-fA-F]{2,}", hexs) and len(hexs) % 2 == 0:
        candidates.append(("hex", bytes.fromhex(hexs)))
    candidates.append(("utf8", s.encode("utf-8")))
    return candidates


def decrypt_appgroup_value(value: Any, key: str) -> Tuple[Optional[str], str]:
    """Attempt AES-ECB/PKCS7 decryption (128-bit then 256-bit NUL-padded key)."""
    if not isinstance(value, (bytes, str)):
        return None, "unsupported value type"
    key_raw = key.encode("utf-8")
    for enc, blob in _ciphertext_candidates(value):
        if not blob or len(blob) % 16:
            continue
        for klen in (16, 32):
            if len(key_raw) > klen:
                continue
            try:
                plain = aes_ecb_decrypt(blob, appgroup_key_bytes(key, klen))
            except ValueError:
                continue
            if _looks_like_plaintext(plain):
                return plain.decode("utf-8"), f"AES-{klen * 8}-ECB/PKCS7 ({enc})"
    return None, "no AES-ECB candidate decrypted cleanly"


def _redact_str(val: str) -> str:
    if not val:
        return val
    h = hashlib.sha256(val.encode("utf-8")).hexdigest()[:16]
    return f"{val[:8]}...({len(val)}B,sha256:{h})"


def _redact_bytes(val: bytes) -> str:
    if not val:
        return "<empty>"
    h = hashlib.sha256(val).hexdigest()[:16]
    return f"{val[:4].hex()}...({len(val)}B,sha256:{h})"


def _redact_value(val: Any, *, full: bool = False) -> Any:
    if full:
        return val.hex() if isinstance(val, bytes) else val
    if isinstance(val, str):
        return _redact_str(val)
    if isinstance(val, bytes):
        return _redact_bytes(val)
    if isinstance(val, (int, float, bool)):
        return val
    if isinstance(val, dict):
        return {k: _redact_value(v, full=full) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_value(v, full=full) for v in val]
    return val


def parse_plist(
    path: Path, *, full: bool = False, appgroup_key: Optional[str] = None
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "type": "plist",
        "file": str(path),
        "entries": [],
        "warnings": [],
        "errors": [],
    }
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
    except Exception as e:
        result["errors"].append(f"Failed to read plist: {e}")
        return result

    if not isinstance(data, dict):
        result["warnings"].append(f"Plist root is {type(data).__name__}, not dict")
        data = {"_root": data}

    skipped_decrypt = False
    for key, value in data.items():
        entry: Dict[str, Any] = {"key": key, "xpeng_known": key in XPENG_COOKIE_KEYS}
        if key.startswith(_APPGROUP_KEY_PREFIX) and isinstance(value, (bytes, str)):
            if appgroup_key:
                plain, method = decrypt_appgroup_value(value, appgroup_key)
                if plain is not None:
                    entry["encrypted"] = True
                    entry["decrypted"] = True
                    entry["decryption"] = method
                    entry["ciphertext"] = _redact_value(value, full=full)
                    value = plain
                else:
                    entry["decrypted"] = False
                    result["warnings"].append(f"App Group key {key}: {method}")
            else:
                skipped_decrypt = True
                entry["decrypted"] = False

        if isinstance(value, bytes):
            entry["type"] = "data"
            entry["value"] = _redact_value(value, full=full)
            entry["length"] = len(value)
        elif isinstance(value, str):
            entry["type"] = "string"
            entry["value"] = _redact_value(value, full=full)
            entry["length"] = len(value)
        elif isinstance(value, (int, float, bool)):
            entry["type"] = type(value).__name__
            entry["value"] = value
        elif isinstance(value, dict):
            entry["type"] = "dict"
            entry["value"] = _redact_value(value, full=full)
        elif isinstance(value, list):
            entry["type"] = "array"
            entry["value"] = _redact_value(value, full=full)
        else:
            entry["type"] = type(value).__name__
            entry["value"] = str(value)
        result["entries"].append(entry)

    if skipped_decrypt:
        result["warnings"].append(
            "No --appgroup-key / XPENG_APPGROUP_KEY provided; App Group cookie values kept raw."
        )
    result["entry_count"] = len(result["entries"])
    result["xpeng_key_count"] = sum(1 for e in result["entries"] if e.get("xpeng_known"))
    return result


def _identify_tee_structure(data: bytes) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if len(data) < 4:
        info["structure"] = "too_small"
        return info
    if data[:6] == b"bplist":
        info["structure"] = "binary_plist"
        info["note"] = "Binary plist (possibly NSKeyedArchiver)"
        return info
    if data[0] == 0x30 and data[1] < 0x80:
        info["structure"] = "possible_asn1_der"
        return info
    stripped = data.lstrip()
    if stripped and stripped[0:1] in (b"{", b"["):
        try:
            json.loads(data)
            info["structure"] = "json"
            return info
        except (json.JSONDecodeError, ValueError):
            pass
    counts = [0] * 256
    for b in data:
        counts[b] += 1
    entropy = -sum((c / len(data)) * math.log2(c / len(data)) for c in counts if c)
    info["entropy"] = round(entropy, 2)
    info["structure"] = (
        "high_entropy_encrypted_or_compressed"
        if entropy > 7.5
        else ("moderate_entropy" if entropy > 6.0 else "low_entropy")
    )
    return info


def parse_tee_store(path: Path, *, full: bool = False) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "type": "tee_store",
        "file": str(path),
        "warnings": [],
        "errors": [],
    }
    data = path.read_bytes()
    if not data:
        result["errors"].append("Empty tee_store file")
        return result
    structure = _identify_tee_structure(data)
    result["structure"] = structure
    if structure.get("entropy", 0) > 7.5:
        result["warnings"].append("High-entropy blob; likely ciphertext or compressed data.")
    if full:
        result["raw_hex"] = data.hex()
    else:
        result["raw_preview"] = _redact_bytes(data)
    return result


def _parse_keychain_line(line: str) -> Optional[Dict[str, str]]:
    line = line.strip()
    if not line:
        return None
    if line.startswith("{"):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            pass
    entry: Dict[str, str] = {}
    for part in re.split(r",\s*", line):
        if ":" in part:
            k, v = part.split(":", 1)
            entry[k.strip()] = v.strip()
    return entry or None


def parse_keychain_dump(path: Path, *, full: bool = False) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "type": "keychain_dump",
        "file": str(path),
        "entries": [],
        "filtered_out": 0,
        "warnings": [],
        "errors": [],
    }
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        result["errors"].append(f"Failed to read keychain dump: {e}")
        return result

    kept = []
    filtered = 0
    for line in text.splitlines():
        entry = _parse_keychain_line(line)
        if entry is None:
            continue
        group = str(entry.get("agrp", entry.get("Group", entry.get("access_group", ""))))
        if any(group.startswith(p) for p in THIRD_PARTY_PREFIXES):
            filtered += 1
            continue
        redacted = {
            k: (_redact_value(v, full=full) if isinstance(v, str) and len(v) > 16 else v)
            for k, v in entry.items()
        }
        redacted["_xpeng_group"] = XPENG_KEYCHAIN_SUFFIX in group
        kept.append(redacted)

    result["entries"] = kept
    result["entry_count"] = len(kept)
    result["filtered_out"] = filtered
    result["xpeng_group_count"] = sum(1 for e in kept if e.get("_xpeng_group"))
    return result


def parse_ios_dump_dir(
    dirpath: Path, *, full: bool = False, appgroup_key: Optional[str] = None
) -> Dict[str, Any]:
    result: Dict[str, Any] = {"directory": str(dirpath), "artifacts": [], "warnings": []}
    for plist_path in sorted(dirpath.rglob("*.plist")):
        try:
            header = plist_path.read_bytes()[:6]
            if header.startswith(b"<?xml") or header.startswith(b"bplist"):
                result["artifacts"].append(
                    parse_plist(plist_path, full=full, appgroup_key=appgroup_key)
                )
        except Exception:
            pass
    for name in ("tee_store", "tee_store.dat", "tee.keychain"):
        tee_path = dirpath / name
        if tee_path.is_dir():
            for blob in sorted(p for p in tee_path.rglob("*") if p.is_file()):
                result["artifacts"].append(parse_tee_store(blob, full=full))
        elif tee_path.exists():
            result["artifacts"].append(parse_tee_store(tee_path, full=full))
    for name in ("keychain_dump.txt", "keychain-dump.txt", "keychain.json"):
        kc_path = dirpath / name
        if kc_path.exists():
            result["artifacts"].append(parse_keychain_dump(kc_path, full=full))
    if not result["artifacts"]:
        result["warnings"].append("No recognized artifacts found (*.plist, tee_store, keychain_dump.txt)")
    return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect iOS local XPeng session artifacts (pure stdlib, redacted by default)."
    )
    parser.add_argument("path", nargs="?", help="Single artifact file (plist, tee_store, keychain)")
    parser.add_argument("--dir", help="Scan a dump directory for all recognized artifact types")
    parser.add_argument("--full", action="store_true", help="Show full unredacted values")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Output JSON")
    parser.add_argument(
        "--appgroup-key",
        default=os.environ.get("XPENG_APPGROUP_KEY"),
        help="User-supplied App Group AES key (or set XPENG_APPGROUP_KEY env var)",
    )
    args = parser.parse_args(argv)

    if args.full:
        print("WARNING: --full mode: values are NOT redacted.", file=sys.stderr)

    if args.dir:
        dirpath = Path(args.dir)
        if not dirpath.is_dir():
            print(f"ERROR: {dirpath} is not a directory", file=sys.stderr)
            return 1
        result = parse_ios_dump_dir(dirpath, full=args.full, appgroup_key=args.appgroup_key)
    elif args.path:
        path = Path(args.path)
        if not path.exists():
            print(f"ERROR: {path} does not exist", file=sys.stderr)
            return 1
        if path.suffix == ".plist":
            result = parse_plist(path, full=args.full, appgroup_key=args.appgroup_key)
        elif "tee_store" in path.name:
            result = parse_tee_store(path, full=args.full)
        elif "keychain" in path.name.lower():
            result = parse_keychain_dump(path, full=args.full)
        else:
            result = parse_plist(path, full=args.full, appgroup_key=args.appgroup_key)
            if result.get("errors"):
                result = parse_tee_store(path, full=args.full)
    else:
        parser.print_help()
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
