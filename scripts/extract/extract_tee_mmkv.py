#!/usr/bin/env python3
"""extract_tee_mmkv.py — Inspect an Android MMKV ``tee`` container (pure stdlib).

Parses the append-only MMKV v3 KV log for a user-supplied ``tee`` file and
reports field sizes, Shannon entropy, SHA-256[:16] fingerprints, and key-pool
completeness without printing secrets by default.

Container format:
  [0:4]   uint32_le payload size
  [4:8]   uint32_le in-file CRC (often stale; authoritative CRC is in ``.crc``)
  [8:8+N] append-only records:
            varint(key_len) | key bytes | varint(total) | value
          Duplicate keys follow last-write-wins semantics.

Usage:
  python3 scripts/extract/extract_tee_mmkv.py --path /path/to/mmkv/tee
  python3 scripts/extract/extract_tee_mmkv.py --path /path/to/mmkv/tee --show-all
  python3 scripts/extract/extract_tee_mmkv.py --path /path/to/mmkv/tee --json /tmp/tee.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import sys
import zlib
from typing import Dict, List, Optional, Tuple

LOCAL_KEY_PREFIX = "XmartV1LocalKey"
LOCAL_KEYS_NUM = 10


def read_varint(buf: bytes, off: int) -> Tuple[int, int]:
    """Decode protobuf LEB128 varint; return ``(value, next_off)``."""
    shift = 0
    val = 0
    while True:
        if off >= len(buf):
            raise ValueError(f"truncated varint at {off}")
        b = buf[off]
        off += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, off
        shift += 7
        if shift > 63:
            raise ValueError(f"varint too long at {off}")


def varint_len(v: int) -> int:
    n = 1
    while v >= 0x80:
        v >>= 7
        n += 1
    return n


def _parse_records(payload: bytes) -> List[Tuple[str, bytes]]:
    records: List[Tuple[str, bytes]] = []
    off = 0
    while off < len(payload):
        if payload[off] == 0:
            break
        start = off
        klen, off = read_varint(payload, off)
        if klen <= 0 or off + klen > len(payload):
            raise ValueError(f"truncated key of len {klen} at {start}")
        key = payload[off:off + klen]
        off += klen
        total, off = read_varint(payload, off)
        if off + total > len(payload):
            raise ValueError(f"truncated value for key {key!r} at {start}")
        try:
            dlen, dlen_off = read_varint(payload, off)
        except Exception:
            dlen, dlen_off = -1, off
        if dlen >= 0 and varint_len(dlen) + dlen == total:
            data = payload[dlen_off:dlen_off + dlen]
            off = dlen_off + dlen
        else:
            data = payload[off:off + total]
            off = off + total
        records.append((key.decode("utf-8", "surrogateescape"), bytes(data)))
    return records


def parse_mmkv(
    path: str,
) -> Tuple[int, int, Optional[int], Optional[bool], List[Tuple[str, bytes]]]:
    """Return ``(payload_size, in_file_crc, meta_crc, meta_ok, records)``."""
    with open(path, "rb") as f:
        buf = f.read()
    if len(buf) < 8:
        raise ValueError(f"file too short: {path}")
    size = int.from_bytes(buf[0:4], "little")
    in_crc = int.from_bytes(buf[4:8], "little")
    if len(buf) < 4 + size:
        raise ValueError(f"declared size {size} > available {len(buf) - 4}")

    if len(buf) == 8 + size:
        # Compact synthetic fixture where buf[0:4] stores record-only length.
        payload = buf[8:8 + size]
    else:
        # Standard Tencent MMKV v3: actual_size covers [4 : 4 + size]
        # (4-byte item-size holder at [4:8], KV records at [8 : 4 + size]).
        if size < 4:
            raise ValueError(f"declared MMKV actual_size {size} < 4 in {path}")
        payload = buf[8:4 + size]

    records = _parse_records(payload)

    meta_path = path + ".crc"
    meta_crc: Optional[int] = None
    meta_ok: Optional[bool] = None
    if os.path.exists(meta_path):
        with open(meta_path, "rb") as f:
            meta = f.read()
        if len(meta) >= 4:
            meta_crc = int.from_bytes(meta[0:4], "little")
            meta_ok = (zlib.crc32(buf[4:4 + size]) & 0xFFFFFFFF) == meta_crc
    return size, in_crc, meta_crc, meta_ok, records


def load_fields(path: str):
    """Return ``(last_wins_dict, all_records, raw_info)``."""
    info = parse_mmkv(path)
    view: Dict[str, bytes] = {}
    for k, v in info[4]:
        view[k] = v
    return view, info[4], info


def load_keys(path: str, occurrence="last") -> Dict[int, bytes]:
    """Extract indexed local keys using ``'last'``, ``'first'``, or 0-based int occurrence."""
    _view, all_records, _ = load_fields(path)
    out: Dict[int, bytes] = {}
    seen: Dict[int, int] = {}
    for k, v in all_records:
        if not k.startswith(LOCAL_KEY_PREFIX):
            continue
        name = k[len(LOCAL_KEY_PREFIX):]
        if not name.isdigit():
            continue
        idx = int(name)
        seen[idx] = seen.get(idx, 0) + 1
        if isinstance(occurrence, int):
            if seen[idx] - 1 == occurrence:
                out[idx] = base64.b64decode(v)
        elif occurrence == "first":
            if seen[idx] == 1:
                out[idx] = base64.b64decode(v)
        else:
            out[idx] = base64.b64decode(v)
    return out


def shannon_entropy(b: bytes) -> float:
    if not b:
        return 0.0
    counts = [0] * 256
    for x in b:
        counts[x] += 1
    n = len(b)
    return -sum((c / n) * math.log2(c / n) for c in counts if c)


def fp(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:16]


def classify(key: str, value: bytes) -> Tuple[bytes, str, int]:
    txt = value.decode("utf-8", "replace")
    if key.startswith(LOCAL_KEY_PREFIX):
        try:
            return base64.b64decode(txt), "local key pool entry", len(txt)
        except Exception:
            return value, "local key pool entry (raw)", len(txt)
    if key == "XTeeSecurityIv":
        try:
            return base64.b64decode(txt), "AES-CBC IV (16 B block size)", len(txt)
        except Exception:
            return value, "IV (raw)", len(txt)
    if key == "XTeeEncryptAesKey":
        try:
            return base64.b64decode(txt), "wrapped key blob", len(txt)
        except Exception:
            return value, "wrapped key blob (raw)", len(txt)
    if key == "IndivKeySet":
        try:
            return base64.b64decode(txt), "individual key-set id", len(txt)
        except Exception:
            return value, "individual key-set id (raw)", len(txt)
    if key == "tee_id":
        try:
            return bytes.fromhex(txt), "device tee id (hex)", len(txt)
        except ValueError:
            return value, "tee id (non-hex)", len(txt)
    return value, "opaque", len(txt)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Inspect an Android MMKV tee container (fingerprints only by default)."
    )
    ap.add_argument("--path", required=True, help="Path to local MMKV tee file")
    ap.add_argument("--show-all", action="store_true", help="List all append-log generations")
    ap.add_argument(
        "--json",
        help="Write raw values as JSON to this local path (chmod 0600; never commit)",
    )
    ap.add_argument("--b64", action="store_true", help="Print raw values to stdout (sensitive)")
    a = ap.parse_args(argv)

    if not os.path.exists(a.path):
        print(f"missing: {a.path}", file=sys.stderr)
        return 2

    size, in_crc, meta_crc, meta_ok, records = parse_mmkv(a.path)
    meta_label = (
        f"OK 0x{meta_crc:08x}"
        if meta_ok
        else (f"MISMATCH 0x{meta_crc:08x}" if meta_crc is not None else "n/a")
    )
    print(f"file: {a.path}")
    print(f"payload: {size} B   meta crc: {meta_label}   (in-file crc 0x{in_crc:08x})")
    print()

    counts: Dict[str, int] = {}
    last: Dict[str, bytes] = {}
    for k, v in records:
        counts[k] = counts.get(k, 0) + 1
        last[k] = v

    print(
        f"{'field':<18} {'txt len':<8} {'raw':<4} {'sha256[:16]':<18} {'H':<5}  interpretation"
    )
    print("-" * 100)
    keys: Dict[int, bytes] = {}
    for k, v in last.items():
        raw, meaning, tlen = classify(k, v)
        suffix = f"  [x{counts[k]} occurrences -> last wins]" if counts[k] > 1 else ""
        print(
            f"{k:<18} {tlen:<8} {len(raw):<4} {fp(raw):<18} {shannon_entropy(raw):<5.2f}  "
            f"{meaning}{suffix}"
        )
        if k.startswith(LOCAL_KEY_PREFIX) and k[len(LOCAL_KEY_PREFIX):].isdigit():
            keys[int(k[len(LOCAL_KEY_PREFIX):])] = bytes(raw)
    print()

    missing = [i for i in range(LOCAL_KEYS_NUM) if i not in keys]
    if not missing and 0 in keys:
        print(f"local keys (last-wins): 0..{LOCAL_KEYS_NUM - 1} all present, {len(keys[0])} B each")
    else:
        print(f"local keys (last-wins): missing {missing}")

    if a.show_all:
        print("\nall occurrences in write order (MMKV append log):")
        seen: Dict[str, int] = {}
        for k, v in records:
            seen[k] = seen.get(k, 0) + 1
            raw, _, _ = classify(k, v)
            print(f"  #{seen[k]} {k:<18} raw={len(raw):<4} sha256[:16]={fp(raw)}")

    if a.b64:
        print()
        for k, v in last.items():
            print(f"{k} = {v.decode('utf-8', 'replace')}")

    if a.json:
        fd = os.open(a.json, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({k: v.decode("utf-8", "replace") for k, v in last.items()}, f, indent=2)
        os.chmod(a.json, 0o600)
        print(f"\nwrote {a.json} (mode 0600)")

    return 0 if meta_ok is not False else 1


if __name__ == "__main__":
    raise SystemExit(main())
