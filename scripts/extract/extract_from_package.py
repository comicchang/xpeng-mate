#!/usr/bin/env python3
"""extract_from_package.py — Static APK / IPA / DEX configuration extractor (pure stdlib).

Inspects a user's own local ``.apk``, ``.ipa``, ``.dex``, or unpacked app
directory **read-only** to discover static configuration parameters needed to
configure ``xpeng-mate`` (API gateway origins, REST paths, App Group / MMKV
storage identifiers, and candidate config entries), so the open-source
repository never has to distribute vendor keys or secrets.

Honesty & Protection Boundaries:
  - Read-only static archive/format inspection only (standard ZIP, plist,
    Dalvik DEX string pool, Mach-O load-command header check).
  - Never attempts FairPlay DRM decryption or commercial packer unpacking.
    If an IPA Mach-O binary carries ``LC_ENCRYPTION_INFO(_64)`` with
    ``cryptid != 0`` or an APK appears stub-packed, this tool reports that fact
    explicitly and skips encrypted binary sections.
  - Zero hardcoded vendor secrets, app secrets, salts, or personal paths.
  - Candidate secret-like values are redacted by default (pass ``--full`` or
    ``--emit-env`` / ``--emit-json`` locally to write a ``0600`` template).

Usage:
  python3 scripts/extract/extract_from_package.py /path/to/app.ipa [--json] [--full]
  python3 scripts/extract/extract_from_package.py /path/to/app.apk [--json] [--full]
  python3 scripts/extract/extract_from_package.py /path/to/classes.dex [--json]
  python3 scripts/extract/extract_from_package.py /path/to/app.apk --emit-env ./local.env
  python3 scripts/extract/extract_from_package.py --decode-hex-array '["36","31","36","32"]'
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import struct
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


# ── Public pattern matchers (zero vendor secret literals) ───────────────────

_HOST_RE = re.compile(r"https?://[A-Za-z0-9.-]*xiaopeng\.com(?::\d+)?")
_API_PATH_RE = re.compile(
    r"/(?:sp-[a-z0-9-]+|sso|verification|v\d+)/[A-Za-z0-9_./-]{3,120}"
)
_APP_GROUP_RE = re.compile(r"group\.xiaopeng\.[A-Za-z0-9._-]+")
_MMKV_INST_RE = re.compile(r"XP_[A-Z0-9_]+_INSTANCE|XmartV1LocalKey\d*")
_COOKIE_KEY_RE = re.compile(r"kXPAppGroupCookiesKey[A-Za-z0-9_]+")
_APP_ID_RE = re.compile(r"(?:com\.xiaopeng\.[A-Za-z0-9._-]+|xp_app_[A-Za-z0-9_]+)")
_ASCII_RUN_RE = re.compile(rb"[\x20-\x7e]{5,240}")

# Mach-O magic numbers and encryption load commands (Apple Mach-O specification)
_MACHO_MAGIC_64_LE = 0xFEEDFACF
_MACHO_MAGIC_64_BE = 0xCFFAEDFE
_MACHO_MAGIC_32_LE = 0xFEEDFACE
_MACHO_MAGIC_32_BE = 0xCEFAEDFE
_FAT_MAGIC_BE = 0xCAFEBABE
_FAT_MAGIC_LE = 0xBEBAFECA
_LC_ENCRYPTION_INFO = 0x21
_LC_ENCRYPTION_INFO_64 = 0x2C

_STUB_HINTS = (
    "com.secneo",
    "com.qihoo.util.StubApp",
    "com.tencent.StubShell",
    "com.bangcle",
    "libDexHelper",
)


def _redact(value: str) -> str:
    h = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    prefix = value[:4] if len(value) > 6 else "*"
    return f"{prefix}...({len(value)}B,sha256:{h})"


# ── Pure format helper: hex-char-array decoder ──────────────────────────────

def decode_hex_char_table(items: Sequence[str]) -> str:
    """Decode a sequence of hex-encoded ASCII byte tokens into UTF-8 text.

    Accepts either:
      - direct byte hex strings (e.g. ``["61", "62", "63"]`` -> ``"abc"``), or
      - double-hex ASCII char codes (e.g. ``["36", "31", "36", "32"]`` ->
        ``"6162"`` -> ``"ab"`` when ``bytes.fromhex`` succeeds on the first
        pass and yields pure even-length hex digits).

    Pure format conversion helper; contains no vendor keys or offsets.
    """
    cleaned = [str(x).strip().lower().removeprefix("0x") for x in items if str(x).strip()]
    if not cleaned:
        return ""
    raw = bytes(int(tok, 16) for tok in cleaned)
    text = raw.decode("utf-8", errors="strict")
    if (
        len(text) >= 2
        and len(text) % 2 == 0
        and re.fullmatch(r"[0-9a-fA-F]+", text)
    ):
        try:
            nested = bytes.fromhex(text).decode("utf-8", errors="strict")
            if nested and all(c.isprintable() for c in nested):
                return nested
        except (ValueError, UnicodeDecodeError):
            pass
    return text


# ── Standard Dalvik DEX string-pool parser (open Android format) ────────────

def _read_uleb128(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 35:
            raise ValueError("uleb128 overflow")
    raise ValueError("truncated uleb128")


def parse_dex_strings(data: bytes) -> List[str]:
    """Read the standard Dalvik DEX ``string_ids`` pool (pure stdlib).

    Supports DEX magic ``dex\\n035\\x00`` through ``dex\\n041\\x00``.
    Returns decoded strings; invalid/truncated entries are skipped safely.
    """
    if len(data) < 112 or not data.startswith(b"dex\n") or data[7:8] != b"\x00":
        raise ValueError("not a standard uncompressed Dalvik DEX header")
    string_ids_size, string_ids_off = struct.unpack_from("<II", data, 56)
    if string_ids_off + string_ids_size * 4 > len(data):
        raise ValueError("DEX string_ids table extends past EOF")

    strings: List[str] = []
    for idx in range(string_ids_size):
        str_data_off = struct.unpack_from("<I", data, string_ids_off + idx * 4)[0]
        if str_data_off >= len(data):
            continue
        try:
            _utf16_len, pos = _read_uleb128(data, str_data_off)
        except ValueError:
            continue
        end = data.find(b"\x00", pos)
        if end == -1:
            continue
        raw = data[pos:end]
        try:
            strings.append(raw.decode("utf-8", errors="replace"))
        except Exception:
            continue
    return strings


# ── Standard Mach-O encryption header inspector (read-only) ─────────────────

def inspect_macho_encryption(data: bytes) -> Dict[str, Any]:
    """Inspect Mach-O load commands for ``LC_ENCRYPTION_INFO(_64)`` cryptid.

    Read-only header check only: returns ``{"is_macho": bool, "encrypted": bool,
    "cryptid": int | None, "slices": int}``. Never decrypts anything.
    """
    if len(data) < 32:
        return {"is_macho": False, "encrypted": False, "cryptid": None, "slices": 0}

    magic_be = struct.unpack_from(">I", data, 0)[0]
    magic_le = struct.unpack_from("<I", data, 0)[0]

    slice_offsets: List[int] = []
    if magic_be == _FAT_MAGIC_BE:
        nfat = struct.unpack_from(">I", data, 4)[0]
        for i in range(min(nfat, 16)):
            entry_off = 8 + i * 20
            if entry_off + 20 > len(data):
                break
            off = struct.unpack_from(">I", data, entry_off + 8)[0]
            slice_offsets.append(off)
    elif magic_le == _FAT_MAGIC_LE:
        nfat = struct.unpack_from("<I", data, 4)[0]
        for i in range(min(nfat, 16)):
            entry_off = 8 + i * 20
            if entry_off + 20 > len(data):
                break
            off = struct.unpack_from("<I", data, entry_off + 8)[0]
            slice_offsets.append(off)
    elif magic_le in (_MACHO_MAGIC_64_LE, _MACHO_MAGIC_32_LE) or magic_be in (
        _MACHO_MAGIC_64_BE,
        _MACHO_MAGIC_32_BE,
    ):
        slice_offsets.append(0)
    else:
        return {"is_macho": False, "encrypted": False, "cryptid": None, "slices": 0}

    cryptids: List[int] = []
    for base in slice_offsets:
        if base + 32 > len(data):
            continue
        m_le = struct.unpack_from("<I", data, base)[0]
        m_be = struct.unpack_from(">I", data, base)[0]
        if m_le == _MACHO_MAGIC_64_LE:
            endian, hdr_size = "<", 32
        elif m_le == _MACHO_MAGIC_32_LE:
            endian, hdr_size = "<", 28
        elif m_be == _MACHO_MAGIC_64_BE:
            endian, hdr_size = ">", 32
        elif m_be == _MACHO_MAGIC_32_BE:
            endian, hdr_size = ">", 28
        else:
            continue
        ncmds = struct.unpack_from(f"{endian}I", data, base + 16)[0]
        pos = base + hdr_size
        for _ in range(min(ncmds, 4096)):
            if pos + 8 > len(data):
                break
            cmd, cmdsize = struct.unpack_from(f"{endian}II", data, pos)
            if cmdsize < 8 or pos + cmdsize > len(data):
                break
            if cmd in (_LC_ENCRYPTION_INFO, _LC_ENCRYPTION_INFO_64) and cmdsize >= 20:
                cryptid = struct.unpack_from(f"{endian}I", data, pos + 16)[0]
                cryptids.append(cryptid)
            pos += cmdsize

    encrypted = any(c != 0 for c in cryptids)
    return {
        "is_macho": True,
        "encrypted": encrypted,
        "cryptid": max(cryptids) if cryptids else 0,
        "slices": len(slice_offsets),
    }


# ── Shared string/text extractor ────────────────────────────────────────────

def _collect_signals(texts: Iterable[str], bucket: Dict[str, Set[str]]) -> None:
    for text in texts:
        if not text:
            continue
        for m in _HOST_RE.findall(text):
            bucket["api_hosts"].add(m.rstrip("/"))
        for m in _API_PATH_RE.findall(text):
            bucket["api_paths"].add(m)
        for m in _APP_GROUP_RE.findall(text):
            bucket["app_groups"].add(m)
        for m in _MMKV_INST_RE.findall(text):
            bucket["mmkv_instances"].add(m)
        for m in _COOKIE_KEY_RE.findall(text):
            bucket["cookie_keys"].add(m)
        for m in _APP_ID_RE.findall(text):
            bucket["app_ids"].add(m)


def _new_bucket() -> Dict[str, Set[str]]:
    return {
        "api_hosts": set(),
        "api_paths": set(),
        "app_groups": set(),
        "mmkv_instances": set(),
        "cookie_keys": set(),
        "app_ids": set(),
    }


def _scan_ascii_runs(blob: bytes) -> List[str]:
    return [m.decode("ascii", errors="ignore") for m in _ASCII_RUN_RE.findall(blob)]


def _extract_neighbor_candidates(
    strings: Sequence[str], *, full: bool = False
) -> Dict[str, List[str]]:
    """Find candidate config/key literals near known public labels."""
    out: Dict[str, List[str]] = {
        "app_secret_candidates": [],
        "app_id_candidates": [],
        "appgroup_key_candidates": [],
        "mmkv_crypt_key_candidates": [],
    }
    seen: Dict[str, Set[str]] = {k: set() for k in out}

    def _add(bucket_name: str, val: str, *, sensitive: bool = True) -> None:
        if val in seen[bucket_name]:
            return
        seen[bucket_name].add(val)
        out[bucket_name].append(val if (full or not sensitive) else _redact(val))

    for i, s in enumerate(strings):
        stripped = s.strip()
        low = stripped.lower()
        window = strings[max(0, i - 2):min(len(strings), i + 3)]
        if low in ("app_secret", "appsecret", "xp_app_secret"):
            for cand in window:
                c = cand.strip()
                if c != stripped and re.fullmatch(r"[A-Za-z0-9_-]{12,64}", c):
                    _add("app_secret_candidates", c, sensitive=True)
        elif low in ("app_id", "appid", "xp-appid", "xp_app_id"):
            for cand in window:
                c = cand.strip()
                if c != stripped and re.fullmatch(r"[A-Za-z0-9._-]{6,64}", c):
                    _add("app_id_candidates", c, sensitive=False)
        elif low in ("appgroup_key", "group.xiaopeng.cookie") or low.startswith(
            "kxpappgroupcookieskey"
        ):
            for cand in window:
                c = cand.strip()
                if (
                    c != stripped
                    and not c.startswith(("kXPAppGroup", "group.", "http", "/"))
                    and re.fullmatch(r"[A-Za-z0-9_!@#$%^&*()-]{6,32}", c)
                ):
                    _add("appgroup_key_candidates", c, sensitive=True)
        elif stripped in ("XP_TOKEN_INSTANCE", "XP_KEY_LIST_INSTANCE", "XP_MAC_INSTANCE"):
            for cand in window:
                c = cand.strip()
                if (
                    c != stripped
                    and not c.startswith(("XP_", "http", "/"))
                    and re.fullmatch(r"[\x21-\x7e]{6,32}", c)
                ):
                    _add("mmkv_crypt_key_candidates", c, sensitive=True)
    return out


# ── Package inspectors ──────────────────────────────────────────────────────

def inspect_dex(path: Path, *, full: bool = False) -> Dict[str, Any]:
    data = path.read_bytes()
    strings = parse_dex_strings(data)
    bucket = _new_bucket()
    _collect_signals(strings, bucket)
    stub_hits = [h for h in _STUB_HINTS if any(h in s for s in strings)]
    candidates = _extract_neighbor_candidates(strings, full=full)
    return {
        "kind": "dex",
        "path": str(path),
        "string_count": len(strings),
        "likely_packed": bool(stub_hits),
        "stub_indicators": stub_hits,
        "signals": {k: sorted(v) for k, v in bucket.items()},
        "candidates": candidates,
        "warnings": (
            ["DEX appears to be a packer stub; static string pool is incomplete."]
            if stub_hits
            else []
        ),
    }


def inspect_apk(path: Path, *, full: bool = False) -> Dict[str, Any]:
    bucket = _new_bucket()
    warnings: List[str] = []
    dex_files: List[str] = []
    stub_hits: Set[str] = set()
    all_dex_strings: List[str] = []

    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        for name in names:
            if any(h in name for h in _STUB_HINTS):
                stub_hits.add(name)
        for name in sorted(names):
            if re.fullmatch(r"classes\d*\.dex", name):
                dex_files.append(name)
                try:
                    strings = parse_dex_strings(zf.read(name))
                except ValueError as exc:
                    warnings.append(f"{name}: {exc}")
                    continue
                for h in _STUB_HINTS:
                    if any(h in s for s in strings):
                        stub_hits.add(h)
                _collect_signals(strings, bucket)
                all_dex_strings.extend(strings)
            elif name.startswith(("assets/", "res/raw/")) and name.endswith(
                (".json", ".xml", ".txt", ".properties", ".js", ".bundle")
            ):
                try:
                    text = zf.read(name).decode("utf-8", errors="ignore")
                except Exception:
                    continue
                _collect_signals([text], bucket)

    likely_packed = bool(stub_hits)
    if likely_packed:
        warnings.append(
            "APK contains packer/stub indicators; protected DEX classes are not "
            "inspected statically (this tool does not perform runtime unpacking)."
        )

    candidates = _extract_neighbor_candidates(all_dex_strings, full=full)
    return {
        "kind": "apk",
        "path": str(path),
        "dex_files": dex_files,
        "dex_string_count": len(all_dex_strings),
        "likely_packed": likely_packed,
        "stub_indicators": sorted(stub_hits),
        "signals": {k: sorted(v) for k, v in bucket.items()},
        "candidates": candidates,
        "warnings": warnings,
    }


def inspect_ipa(path: Path, *, full: bool = False) -> Dict[str, Any]:
    bucket = _new_bucket()
    warnings: List[str] = []
    metadata: Dict[str, Any] = {}
    macho_status: Dict[str, Any] = {"is_macho": False, "encrypted": False, "cryptid": None}
    macho_strings: List[str] = []

    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        app_dirs = sorted({
            m.group(1)
            for n in names
            for m in [re.match(r"^(Payload/[^/]+\.app/)", n)]
            if m
        })
        app_prefix = app_dirs[0] if app_dirs else ""
        info_name = f"{app_prefix}Info.plist"
        exec_name = ""

        if info_name in names:
            try:
                info = plistlib.loads(zf.read(info_name))
                metadata = {
                    "bundle_id": info.get("CFBundleIdentifier"),
                    "display_name": info.get("CFBundleDisplayName") or info.get("CFBundleName"),
                    "short_version": info.get("CFBundleShortVersionString"),
                    "bundle_version": info.get("CFBundleVersion"),
                    "executable": info.get("CFBundleExecutable"),
                }
                exec_name = str(info.get("CFBundleExecutable") or "")
                if metadata.get("bundle_id"):
                    bucket["app_ids"].add(str(metadata["bundle_id"]))
            except Exception as exc:
                warnings.append(f"Failed to parse {info_name}: {exc}")

        # Inspect main Mach-O header (read-only FairPlay cryptid check)
        if app_prefix and exec_name:
            bin_member = f"{app_prefix}{exec_name}"
            if bin_member in names:
                blob = zf.read(bin_member)
                macho_status = inspect_macho_encryption(blob)
                if macho_status["encrypted"]:
                    warnings.append(
                        f"Main binary {bin_member} is FairPlay-encrypted "
                        f"(cryptid={macho_status['cryptid']}); binary string "
                        "extraction skipped (this tool never circumvents DRM). "
                        "Unencrypted plists and JS bundles are still inspected."
                    )
                elif macho_status["is_macho"]:
                    macho_strings = _scan_ascii_runs(blob)
                    _collect_signals(macho_strings, bucket)

        # Inspect unencrypted plists, JSON configs, and JS bundles inside Payload/*.app/
        for name in sorted(names):
            if not name.startswith(app_prefix):
                continue
            low = name.lower()
            if low.endswith(".plist"):
                try:
                    raw = zf.read(name)
                    parsed = plistlib.loads(raw)
                    _collect_signals([json.dumps(parsed, default=str)], bucket)
                except Exception:
                    continue
            elif low.endswith((".json", ".jsbundle", ".bundle", ".js", ".txt")):
                try:
                    text = zf.read(name).decode("utf-8", errors="ignore")
                except Exception:
                    continue
                _collect_signals([text], bucket)

    candidates = _extract_neighbor_candidates(macho_strings, full=full)
    return {
        "kind": "ipa",
        "path": str(path),
        "metadata": metadata,
        "macho": macho_status,
        "signals": {k: sorted(v) for k, v in bucket.items()},
        "candidates": candidates,
        "warnings": warnings,
    }


def inspect_package(path: Path, *, full: bool = False) -> Dict[str, Any]:
    """Auto-detect and inspect a ``.apk``, ``.ipa``, or ``.dex`` file."""
    suffix = path.suffix.lower()
    if suffix == ".dex":
        return inspect_dex(path, full=full)
    if suffix == ".ipa":
        return inspect_ipa(path, full=full)
    if suffix == ".apk":
        return inspect_apk(path, full=full)
    # Fallback sniff by magic
    head = path.read_bytes()[:4]
    if head == b"dex\n":
        return inspect_dex(path, full=full)
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if any(n.startswith("Payload/") for n in names):
                return inspect_ipa(path, full=full)
            return inspect_apk(path, full=full)
    raise ValueError(f"Unsupported package format: {path}")


# ── Local 0600 template writer ──────────────────────────────────────────────

def _write_0600(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
    finally:
        if fd != -1:
            os.close(fd)


def _extract_session_from_backup(
    backup_dir: Path,
    *,
    appgroup_key: Optional[str] = None,
    staging_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """Optionally extract user session fields from an unencrypted iOS backup."""
    src_dir = Path(__file__).resolve().parents[2] / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    import tempfile
    from xpengmate.auth.backup import load_backup_credentials

    if staging_dir is not None:
        creds, _ = load_backup_credentials(
            backup_dir, staging_dir, appgroup_key=appgroup_key
        )
    else:
        with tempfile.TemporaryDirectory(prefix="xpeng-bk-") as td:
            creds, _ = load_backup_credentials(
                backup_dir, Path(td) / "staged", appgroup_key=appgroup_key
            )
    out: Dict[str, str] = {}
    for field in ("access_token", "refresh_token", "uid", "vin", "device_id"):
        val = getattr(creds, field, None)
        if val:
            out[field] = str(val)
    return out


def emit_env_template(
    result: Dict[str, Any],
    out_path: Path,
    *,
    session: Optional[Dict[str, str]] = None,
    appgroup_key: Optional[str] = None,
) -> None:
    """Write a local ``0600`` ``.env`` skeleton from extracted signals."""
    sigs = result.get("signals", {})
    cands = result.get("candidates", {})
    sess = session or {}
    hosts = [h for h in sigs.get("api_hosts", []) if "apigw." in h and "dev" not in h and "pre" not in h]
    base_url = hosts[0] if hosts else (sigs.get("api_hosts") or ["<api_base_url>"])[0]
    app_ids = cands.get("app_id_candidates") or sigs.get("app_ids") or ["<app_id>"]
    secrets = cands.get("app_secret_candidates") or ["<app_secret>"]
    ag_keys = ([appgroup_key] if appgroup_key else []) or cands.get("appgroup_key_candidates") or ["<appgroup_key>"]
    mmkv_keys = cands.get("mmkv_crypt_key_candidates") or []
    lines = [
        "# Generated locally by scripts/extract/extract_from_package.py (mode 0600)",
        "# Never commit this file. Fill any remaining <placeholders> from your own device.",
        f"XPENG_BASE_URL={base_url}",
        f"XPENG_APP_ID={app_ids[0]}",
        f"XPENG_APP_SECRET={secrets[0]}",
        f"XPENG_APPGROUP_KEY={ag_keys[0]}",
    ]
    if mmkv_keys:
        lines.append(f"XPENG_MMKV_CRYPT_KEY={mmkv_keys[0]}")
    lines.extend([
        f"XPENG_DEVICE_ID={sess.get('device_id', '<your-device-id>')}",
        f"XPENG_ACCESS_TOKEN={sess.get('access_token', '<your-access-token>')}",
        f"XPENG_REFRESH_TOKEN={sess.get('refresh_token', '<your-refresh-token>')}",
        f"XPENG_UID={sess.get('uid', '<your-uid>')}",
        f"XPENG_VIN={sess.get('vin', '<your-vin>')}",
        "",
    ])
    _write_0600(out_path, "\n".join(lines))


def emit_json_template(
    result: Dict[str, Any],
    out_path: Path,
    *,
    session: Optional[Dict[str, str]] = None,
) -> None:
    """Write a local ``0600`` ``credentials.json`` skeleton from extracted signals."""
    sigs = result.get("signals", {})
    cands = result.get("candidates", {})
    sess = session or {}
    app_ids = cands.get("app_id_candidates") or sigs.get("app_ids") or ["<app_id>"]
    secrets = cands.get("app_secret_candidates") or ["<app_secret>"]
    payload = {
        "app_id": app_ids[0],
        "app_secret": secrets[0],
        "device_id": sess.get("device_id", "<your-device-id>"),
        "access_token": sess.get("access_token", "<your-access-token>"),
        "refresh_token": sess.get("refresh_token", "<your-refresh-token>"),
        "uid": sess.get("uid", "<your-uid>"),
        "vin": sess.get("vin", "<your-vin>"),
    }
    _write_0600(out_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


# ── CLI ─────────────────────────────────────────────────────────────────────

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Static APK/IPA/DEX configuration extractor for xpeng-mate (pure stdlib)."
    )
    parser.add_argument("package", nargs="?", type=Path, help="Path to local .apk, .ipa, or .dex")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Output JSON report")
    parser.add_argument("--full", action="store_true", help="Show unredacted candidate values")
    parser.add_argument("--emit-env", type=Path, default=None, help="Write local 0600 .env template")
    parser.add_argument(
        "--emit-json", type=Path, default=None, help="Write local 0600 credentials JSON template"
    )
    parser.add_argument(
        "--backup",
        type=Path,
        default=None,
        help="Optional unencrypted iOS Finder/iTunes backup dir to also extract your session tokens",
    )
    parser.add_argument(
        "--appgroup-key",
        default=os.environ.get("XPENG_APPGROUP_KEY"),
        help="Optional iOS App Group AES key (used with --backup; auto-uses unique package candidate if omitted)",
    )
    parser.add_argument(
        "--decode-hex-array",
        default=None,
        help="Decode a JSON array of hex byte tokens (e.g. '[\"61\",\"62\"]')",
    )
    args = parser.parse_args(argv)

    if args.decode_hex_array is not None:
        try:
            items = json.loads(args.decode_hex_array)
            if not isinstance(items, list):
                raise ValueError("expected a JSON list of hex strings")
            decoded = decode_hex_char_table([str(x) for x in items])
        except Exception as exc:
            print(f"error: failed to decode hex array: {exc}", file=sys.stderr)
            return 2
        if args.json_output:
            print(json.dumps({"decoded": decoded if args.full else _redact(decoded)}, indent=2))
        else:
            print(decoded if args.full else _redact(decoded))
        return 0

    if not args.package:
        parser.print_help()
        return 2
    if not args.package.is_file():
        print(f"error: package file not found: {args.package}", file=sys.stderr)
        return 2

    try:
        result = inspect_package(args.package, full=args.full)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    session: Dict[str, str] = {}
    resolved_ag_key = args.appgroup_key
    if not resolved_ag_key and args.full:
        cands = result.get("candidates", {}).get("appgroup_key_candidates") or []
        if len(cands) == 1:
            resolved_ag_key = cands[0]
    if args.backup is not None:
        try:
            session = _extract_session_from_backup(
                args.backup, appgroup_key=resolved_ag_key
            )
            result["backup_session_fields"] = sorted(session.keys())
        except Exception as exc:
            print(f"error: backup extraction failed: {exc}", file=sys.stderr)
            return 1

    if args.emit_env is not None:
        emit_env_template(
            result, args.emit_env, session=session, appgroup_key=resolved_ag_key
        )
    if args.emit_json is not None:
        emit_json_template(result, args.emit_json, session=session)

    if args.json_output:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"Kind: {result['kind']}   File: {result['path']}")
        if "metadata" in result and result["metadata"]:
            print(f"Metadata: {result['metadata']}")
        if "macho" in result:
            m = result["macho"]
            print(f"Mach-O: is_macho={m['is_macho']} encrypted={m['encrypted']} cryptid={m['cryptid']}")
        if result.get("likely_packed"):
            print(f"Likely packed: True (indicators={result.get('stub_indicators')})")
        sigs = result.get("signals", {})
        for k, vals in sigs.items():
            preview = vals[:8]
            suffix = f" (+{len(vals) - 8} more)" if len(vals) > 8 else ""
            print(f"  {k} ({len(vals)}): {preview}{suffix}")
        for w in result.get("warnings", []):
            print(f"  WARN: {w}")
        if args.emit_env:
            print(f"Wrote 0600 env template: {args.emit_env}")
        if args.emit_json:
            print(f"Wrote 0600 JSON template: {args.emit_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
