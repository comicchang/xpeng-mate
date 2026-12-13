#!/usr/bin/env python3
"""parse_mmkv.py — Parse Tencent MMKV key-value files (pure stdlib).

MMKV file format (Tencent/MMKV: MMKV_IO, MiniPBCoder, CodedInputData, AESCrypt):
  [0:4]             uint32_le  actual_size — byte count of valid data after header
  [4:4+actual_size] data region:
    [4:8]           uint32_le  random item-size holder (read & discarded)
    [8:...]         append-only KV entries, last-write-wins
  [.crc companion]  MMKVMetaInfo: crc_digest(0:4), version(4:8), sequence(8:12),
                    iv(12:28), actual_size(28:32), ..., flags(100:108)

Each KV entry:
  varint(key_len) + key_bytes + varint(val_len) + val_bytes
A zero-length value is the MMKV delete marker ("tombstone": true).

Integrity:
  crc32(file[4:4+actual_size]) == .crc crc_digest.

Encrypted instances:
  AES-128-CFB-128 (or AES-256-CFB-128 for >=17B keys), zero-padded per MMKV
  AESCrypt, detected via non-zero .crc IV (version >= 3). Supply your own key
  at runtime with ``--crypt-key <hex>``; no keys are bundled in this script.

Security:
  - Output is redacted by default (pass ``--full`` to print raw values).
  - Pure stdlib, zero network I/O.

Usage:
  python3 scripts/extract/parse_mmkv.py <mmkv_dir_or_file> [--full] [--json]
                                        [--crypt-key HEX] [--strict]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


FIXED32_SIZE = 4
CRC_META_SIZE = 128
ITEM_HOLDER_SIZE = 4
MMKV_VERSION_RANDOM_IV = 3
AES_KEY_LEN = 16
AES256_KEY_LEN = 32


def _read_varint32(data: bytes, pos: int) -> Tuple[int, int]:
    """Decode a protobuf base-128 varint (up to 32-bit) from data[pos:]."""
    result = 0
    shift = 0
    consumed = 0
    while pos + consumed < len(data):
        b = data[pos + consumed]
        consumed += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result & 0xFFFFFFFF, consumed
        shift += 7
        if shift > 35:
            raise ValueError(f"varint32 too long at offset {pos}")
    raise ValueError(f"truncated varint32 at offset {pos}")


def _read_varint64(data: bytes, pos: int) -> Tuple[int, int]:
    """Decode a protobuf base-128 varint (up to 64-bit) from data[pos:]."""
    result = 0
    shift = 0
    consumed = 0
    while pos + consumed < len(data):
        b = data[pos + consumed]
        consumed += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, consumed
        shift += 7
        if shift > 70:
            raise ValueError(f"varint64 too long at offset {pos}")
    raise ValueError(f"truncated varint64 at offset {pos}")


def _build_sbox() -> List[int]:
    """Generate the FIPS-197 AES S-box in GF(2^8)."""
    def rotl8(x: int, n: int) -> int:
        return ((x << n) | (x >> (8 - n))) & 0xFF

    sbox = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        if q & 0x80:
            q ^= 0x09
        q &= 0xFF
        sbox[p] = q ^ rotl8(q, 1) ^ rotl8(q, 2) ^ rotl8(q, 3) ^ rotl8(q, 4) ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _build_sbox()


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _aes_expand_key(key: bytes) -> Tuple[List[List[int]], int]:
    """AES key schedule for 16-byte (AES-128) or 32-byte (AES-256) keys."""
    nk = len(key) // 4
    nr = nk + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [_SBOX[temp[1]] ^ rcon, _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
            rcon = _xtime(rcon)
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([a ^ b for a, b in zip(words[i - nk], temp)])
    return words, nr


def aes_encrypt_block(block: bytes, words: List[List[int]], nr: int) -> bytes:
    """Encrypt one 16-byte block (column-major AES state)."""
    s = list(block)

    def add_round_key(rnd: int) -> None:
        for c in range(4):
            w = words[rnd * 4 + c]
            for i in range(4):
                s[4 * c + i] ^= w[i]

    def shift_rows() -> None:
        orig = list(s)
        for r in range(1, 4):
            for c in range(4):
                s[r + 4 * c] = orig[r + 4 * ((c + r) % 4)]

    def mix_columns() -> None:
        for c in range(4):
            a = s[4 * c:4 * c + 4]
            t = [_xtime(a[0]), _xtime(a[1]), _xtime(a[2]), _xtime(a[3])]
            s[4 * c + 0] = t[0] ^ _xtime(a[1]) ^ a[1] ^ a[2] ^ a[3]
            s[4 * c + 1] = a[0] ^ t[1] ^ _xtime(a[2]) ^ a[2] ^ a[3]
            s[4 * c + 2] = a[0] ^ a[1] ^ t[2] ^ _xtime(a[3]) ^ a[3]
            s[4 * c + 3] = _xtime(a[0]) ^ a[0] ^ a[1] ^ a[2] ^ t[3]

    add_round_key(0)
    for rnd in range(1, nr):
        s[:] = [_SBOX[b] for b in s]
        shift_rows()
        mix_columns()
        add_round_key(rnd)
    s[:] = [_SBOX[b] for b in s]
    shift_rows()
    add_round_key(nr)
    return bytes(s)


def aes_cfb_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """AES-CFB-128 decrypt for 16-byte or 32-byte keys and 16-byte IV."""
    if len(key) not in (AES_KEY_LEN, AES256_KEY_LEN):
        raise ValueError(f"AES key must be {AES_KEY_LEN} or {AES256_KEY_LEN} bytes, got {len(key)}")
    if len(iv) != AES_KEY_LEN:
        raise ValueError(f"IV must be {AES_KEY_LEN} bytes, got {len(iv)}")
    words, nr = _aes_expand_key(key)
    out = bytearray(len(ciphertext))
    prev = iv
    for off in range(0, len(ciphertext), AES_KEY_LEN):
        keystream = aes_encrypt_block(prev, words, nr)
        chunk = ciphertext[off:off + AES_KEY_LEN]
        for i, b in enumerate(chunk):
            out[off + i] = b ^ keystream[i]
        prev = chunk.ljust(AES_KEY_LEN, b"\x00") if len(chunk) < AES_KEY_LEN else chunk
    return bytes(out)


def aes_cfb_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """AES-CFB-128 encrypt for round-trip tests and fixture generation."""
    if len(key) not in (AES_KEY_LEN, AES256_KEY_LEN):
        raise ValueError(f"AES key must be {AES_KEY_LEN} or {AES256_KEY_LEN} bytes, got {len(key)}")
    if len(iv) != AES_KEY_LEN:
        raise ValueError(f"IV must be {AES_KEY_LEN} bytes, got {len(iv)}")
    words, nr = _aes_expand_key(key)
    out = bytearray(len(plaintext))
    prev = iv
    for off in range(0, len(plaintext), AES_KEY_LEN):
        keystream = aes_encrypt_block(prev, words, nr)
        chunk = plaintext[off:off + AES_KEY_LEN]
        ct = bytes(b ^ keystream[i] for i, b in enumerate(chunk))
        out[off:off + len(ct)] = ct
        prev = ct.ljust(AES_KEY_LEN, b"\x00") if len(ct) < AES_KEY_LEN else ct
    return bytes(out)


def _pad_crypt_key(key: bytes) -> bytes:
    """MMKV AESCrypt zero-padding: <=16B -> 16B, 17-32B -> 32B, >32B truncated."""
    if len(key) <= AES_KEY_LEN:
        return key.ljust(AES_KEY_LEN, b"\x00")
    return key[:AES256_KEY_LEN].ljust(AES256_KEY_LEN, b"\x00")


def _try_varint(raw: bytes) -> Optional[int]:
    if not raw or len(raw) > 10:
        return None
    try:
        val, consumed = _read_varint64(raw, 0)
        return val if consumed == len(raw) else None
    except ValueError:
        return None


def _try_float32(raw: bytes) -> Optional[float]:
    if len(raw) != 4:
        return None
    try:
        val = struct.unpack("<f", raw)[0]
        if val != val or abs(val) == float("inf"):
            return None
        return val
    except struct.error:
        return None


def _try_double(raw: bytes) -> Optional[float]:
    if len(raw) != 8:
        return None
    try:
        val = struct.unpack("<d", raw)[0]
        if val != val or abs(val) == float("inf"):
            return None
        return val
    except struct.error:
        return None


def _try_string(raw: bytes) -> Optional[str]:
    if not raw:
        return None
    try:
        s = raw.decode("utf-8")
        non_printable = sum(1 for c in s if ord(c) < 0x20 and c not in "\t\n\r")
        if non_printable > len(s) * 0.1:
            return None
        return s
    except (UnicodeDecodeError, ValueError):
        return None


def _infer_value(raw: bytes) -> Dict[str, Any]:
    if not raw:
        return {"type": "empty", "value": None, "raw_hex": ""}
    vi = _try_varint(raw)
    if vi is not None:
        if vi <= 1 and len(raw) == 1:
            return {"type": "bool", "value": bool(vi), "raw_hex": raw.hex()}
        return {"type": "int", "value": vi, "raw_hex": raw.hex()}
    f32 = _try_float32(raw)
    if f32 is not None:
        return {"type": "float", "value": f32, "raw_hex": raw.hex()}
    d64 = _try_double(raw)
    if d64 is not None:
        return {"type": "double", "value": d64, "raw_hex": raw.hex()}
    s = _try_string(raw)
    if s is not None:
        return {"type": "string", "value": s, "raw_hex": raw.hex()}
    return {"type": "blob", "value": raw.hex(), "raw_hex": raw.hex()}


def _redact_value(entry: Dict[str, Any]) -> Dict[str, Any]:
    v = entry.get("value")
    if v is None:
        return entry
    entry = dict(entry)
    entry.pop("raw_hex", None)
    if isinstance(v, (int, float, bool)):
        entry["value"] = f"<{entry['type']}>"
    elif isinstance(v, str):
        h = hashlib.sha256(v.encode("utf-8")).hexdigest()[:16]
        entry["value"] = f"{v[:8]}...({len(v)}B,sha256:{h})"
    elif isinstance(v, bytes):
        h = hashlib.sha256(v).hexdigest()[:16]
        entry["value"] = f"<blob {len(v)}B,sha256:{h}>"
    return entry


def _parse_crc_file(crc_path: Path) -> Optional[Dict[str, Any]]:
    data = crc_path.read_bytes()
    if len(data) < 28:
        return None
    crc_digest = struct.unpack_from("<I", data, 0)[0]
    version = struct.unpack_from("<I", data, 4)[0]
    sequence = struct.unpack_from("<I", data, 8)[0]
    iv = data[12:28]
    actual_size = struct.unpack_from("<I", data, 28)[0] if len(data) >= 32 else 0
    flags = struct.unpack_from("<Q", data, 100)[0] if len(data) >= 108 else 0
    encrypted = any(iv)
    return {
        "crc_digest": crc_digest,
        "version": version,
        "sequence": sequence,
        "iv": iv.hex() if encrypted else None,
        "iv_hex": iv.hex(),
        "actual_size": actual_size,
        "flags": flags,
        "encrypted": encrypted,
    }


def _parse_kv_region(
    region: bytes, *, base_offset: int = 0
) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    entries: List[Dict[str, Any]] = []
    errors: List[str] = []
    warnings: List[str] = []
    end = len(region)

    if end < ITEM_HOLDER_SIZE:
        errors.append(
            f"data region ({end}B) smaller than {ITEM_HOLDER_SIZE}B item-size holder"
        )
        return entries, errors, warnings

    struct.unpack_from("<I", region, 0)  # discard item-size holder
    pos = ITEM_HOLDER_SIZE
    entry_index = 0

    while pos < end:
        entry_start = pos
        try:
            key_len, n = _read_varint32(region, pos)
            pos += n
        except ValueError as e:
            errors.append(f"KV #{entry_index} at offset {base_offset + entry_start}: {e}; stopping")
            break
        if key_len == 0:
            errors.append(
                f"KV #{entry_index} at offset {base_offset + entry_start}: zero-length key; stopping"
            )
            break
        if pos + key_len > end:
            errors.append(
                f"KV #{entry_index} at offset {base_offset + entry_start}: "
                f"key length {key_len} exceeds region ({end - pos}B left); stopping"
            )
            break
        key_bytes = region[pos:pos + key_len]
        pos += key_len
        try:
            key = key_bytes.decode("utf-8")
        except UnicodeDecodeError:
            key = key_bytes.hex()

        try:
            val_len, n = _read_varint32(region, pos)
            pos += n
        except ValueError as e:
            errors.append(f"KV #{entry_index} '{key}': {e}; stopping")
            break
        if pos + val_len > end:
            errors.append(
                f"KV #{entry_index} '{key}': value length {val_len} exceeds "
                f"region ({end - pos}B left); stopping"
            )
            break
        val_bytes = region[pos:pos + val_len]
        pos += val_len

        entry = _infer_value(val_bytes)
        if val_len == 0:
            entry["tombstone"] = True
        entry["key"] = key
        entry["offset"] = base_offset + entry_start
        entry["index"] = entry_index
        entries.append(entry)
        entry_index += 1

    if pos < end:
        warnings.append(f"{end - pos} unparsed trailing bytes in data region")
    return entries, errors, warnings


def parse_mmkv_file(
    path: Path,
    *,
    full: bool = False,
    crypt_key: Optional[bytes] = None,
    strict: bool = False,
) -> Dict[str, Any]:
    """Parse one MMKV file; values are redacted unless ``full=True``."""
    data = path.read_bytes()
    result: Dict[str, Any] = {
        "file": str(path),
        "file_size": len(data),
        "entries": [],
        "entry_count": 0,
        "errors": [],
        "warnings": [],
        "encrypted": False,
        "decrypted": False,
        "crc_valid": None,
    }

    if len(data) < FIXED32_SIZE:
        result["errors"].append(f"File too small ({len(data)}B)")
        return result

    crc_path = path.with_suffix(path.suffix + ".crc")
    if not crc_path.exists():
        crc_path = path.parent / (path.name + ".crc")
    crc_info = _parse_crc_file(crc_path) if crc_path.exists() else None
    if crc_info:
        result["crc_info"] = crc_info
        if crc_info["version"] < MMKV_VERSION_RANDOM_IV:
            result["warnings"].append(
                f"meta version {crc_info['version']} < {MMKV_VERSION_RANDOM_IV} "
                "(pre-RandomIV): zero IV cannot distinguish encrypted vs plaintext"
            )

    actual_size = struct.unpack_from("<I", data, 0)[0]
    result["actual_size"] = actual_size
    if actual_size == 0:
        result["warnings"].append("actual_size is 0; file is empty or uninitialized")
        return result

    if actual_size + FIXED32_SIZE > len(data):
        result["warnings"].append(
            f"actual_size ({actual_size}) + header ({FIXED32_SIZE}) > file_size ({len(data)})"
        )

    if crc_info:
        region = data[FIXED32_SIZE:FIXED32_SIZE + actual_size]
        computed = zlib.crc32(region) & 0xFFFFFFFF
        result["crc_valid"] = computed == crc_info["crc_digest"]
        if not result["crc_valid"]:
            msg = (
                f"CRC mismatch: computed 0x{computed:08x} != meta 0x{crc_info['crc_digest']:08x}"
            )
            if strict:
                result["errors"].append(msg)
                return result
            result["warnings"].append(msg)

    encrypted = bool(crc_info and crc_info["encrypted"])
    result["encrypted"] = encrypted
    if encrypted and crypt_key is None:
        result["warnings"].append(
            "ENCRYPTED: .crc meta has a non-zero IV (AES-CFB); pass --crypt-key <hex>."
        )
        return result

    region = data[FIXED32_SIZE:FIXED32_SIZE + actual_size]
    if len(region) < actual_size:
        result["errors"].append(f"data region truncated ({len(region)}B of {actual_size}B)")
        return result

    if crypt_key is not None:
        legacy = bool(crc_info and crc_info["version"] < MMKV_VERSION_RANDOM_IV)
        if not encrypted and not legacy:
            result["warnings"].append(
                "--crypt-key given but meta indicates plaintext; parsing as plaintext"
            )
        else:
            key_padded = _pad_crypt_key(crypt_key)
            iv = bytes.fromhex(crc_info["iv_hex"]) if crc_info else b"\x00" * AES_KEY_LEN
            if not any(iv):
                result["warnings"].append("IV is all-zero; decrypting with zero IV")
            region = aes_cfb_decrypt(key_padded, iv, region)
            result["decrypted"] = True

    entries, parse_errors, parse_warnings = _parse_kv_region(region, base_offset=FIXED32_SIZE)
    if not full:
        entries = [_redact_value(e) for e in entries]
    result["entries"] = entries
    result["errors"].extend(parse_errors)
    result["warnings"].extend(parse_warnings)
    if strict and parse_errors:
        result["entries"] = []
    result["entry_count"] = len(result["entries"])
    return result


def parse_mmkv_dir(
    dirpath: Path,
    *,
    full: bool = False,
    crypt_key: Optional[bytes] = None,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Parse all non-empty MMKV files in ``dirpath`` (skipping ``.crc`` files)."""
    results = []
    for f in sorted(dirpath.iterdir()):
        if f.suffix == ".crc":
            continue
        if f.is_file() and f.stat().st_size > 0:
            results.append(parse_mmkv_file(f, full=full, crypt_key=crypt_key, strict=strict))
    return results


def _print_report(r: Dict[str, Any]) -> None:
    print(f"\n{'=' * 60}")
    print(f"File: {r['file']}")
    print(f"Size: {r['file_size']}B")
    if "actual_size" in r:
        print(f"Actual data size: {r['actual_size']}B")
    if r.get("crc_valid") is not None:
        print(f"CRC check: {'OK' if r['crc_valid'] else 'MISMATCH'}")
    if "crc_info" in r:
        ci = r["crc_info"]
        print(
            f"CRC companion: version={ci['version']}, sequence={ci['sequence']}, "
            f"crc=0x{ci['crc_digest']:08x}"
        )
        if ci.get("encrypted"):
            print(f"  ENCRYPTED (IV={ci['iv']})")
    if r.get("decrypted"):
        print("Decrypted with --crypt-key (AES-CFB)")
    for w in r.get("warnings", []):
        print(f"  WARN: {w}")
    for e in r.get("errors", []):
        print(f"  ERROR: {e}")
    print(f"Entries: {r.get('entry_count', len(r['entries']))}")
    print("-" * 60)
    for e in r["entries"]:
        marker = " [DELETED]" if e.get("tombstone") else ""
        print(f"  [{e['offset']:6d}] {e['key']} = ({e['type']}) {e['value']}{marker}")
    print()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse Tencent MMKV key-value files (pure stdlib, redacted by default)."
    )
    parser.add_argument("path", help="MMKV data file or directory containing MMKV files")
    parser.add_argument("--full", action="store_true", help="Show full unredacted values")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Output JSON")
    parser.add_argument(
        "--crypt-key",
        dest="crypt_key",
        help="User-supplied AES key in hex for encrypted instances (AES-CFB)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero on CRC mismatch or parse errors",
    )
    args = parser.parse_args(argv)

    crypt_key: Optional[bytes] = None
    if args.crypt_key:
        try:
            crypt_key = bytes.fromhex(args.crypt_key)
        except ValueError:
            print(f"ERROR: --crypt-key is not valid hex: {args.crypt_key!r}", file=sys.stderr)
            return 1

    target = Path(args.path)
    if not target.exists():
        print(f"ERROR: {target} does not exist", file=sys.stderr)
        return 1

    if args.full:
        print("WARNING: --full mode: values are NOT redacted.", file=sys.stderr)

    if target.is_dir():
        results = parse_mmkv_dir(target, full=args.full, crypt_key=crypt_key, strict=args.strict)
    else:
        results = [parse_mmkv_file(target, full=args.full, crypt_key=crypt_key, strict=args.strict)]

    if args.json_output:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for r in results:
            _print_report(r)

    if args.strict and any(r["errors"] for r in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
