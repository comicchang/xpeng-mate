#!/usr/bin/env python3
"""device_pull_manifest.py — Read-only device artifact pull manifest (pure stdlib).

Generates read-only ``adb`` (rooted Android) or ``ssh`` (jailbroken iOS) pull
commands for inspecting your own device's local session files.
Defaults to ``--dry-run`` (prints commands without executing).

Security:
  - Zero hardcoded device IPs, credentials, keys, or personal paths.
  - Strictly read-only on the target device (``tar``/``scp`` pulls only).
  - Creates output directories with ``0700`` permissions when ``--run`` is used.

Usage:
  python3 scripts/extract/device_pull_manifest.py --platform android [--dry-run|--run] [--out DIR]
  python3 scripts/extract/device_pull_manifest.py --platform ios [--host HOST] [--dry-run|--run] [--out DIR]
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


ANDROID_PKG = "com.xiaopeng.mycarinfo"
ANDROID_REMOTE = f"/data/data/{ANDROID_PKG}"
IOS_APP_GROUP = "group.xiaopeng.cookie"


def build_android_steps(out_dir: Path) -> List[Dict[str, Any]]:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    base = out_dir / f"android_{ts}"
    qbase = shlex.quote(str(base))
    return [
        {
            "name": "shared_prefs",
            "description": "SharedPreferences XML stores (read-only)",
            "commands": [
                f"adb shell su -c 'tar cf - -C {ANDROID_REMOTE} shared_prefs' | tar xf - -C {qbase}",
            ],
            "local_dir": str(base / "shared_prefs"),
            "remote_path": f"{ANDROID_REMOTE}/shared_prefs",
        },
        {
            "name": "mmkv",
            "description": "MMKV key-value files (read-only)",
            "commands": [
                f"adb shell su -c 'tar cf - -C {ANDROID_REMOTE} files/mmkv' | tar xf - -C {qbase}",
            ],
            "local_dir": str(base / "files" / "mmkv"),
            "remote_path": f"{ANDROID_REMOTE}/files/mmkv",
        },
        {
            "name": "databases",
            "description": "Local SQLite databases (read-only)",
            "commands": [
                f"adb shell su -c 'tar cf - -C {ANDROID_REMOTE} databases' | tar xf - -C {qbase}",
            ],
            "local_dir": str(base / "databases"),
            "remote_path": f"{ANDROID_REMOTE}/databases",
        },
    ]


def build_ios_steps(out_dir: Path, *, host: str = "localhost") -> List[Dict[str, Any]]:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    base = out_dir / f"ios_{ts}"
    target = shlex.quote(f"root@{host}")
    qbase = shlex.quote(str(base))
    return [
        {
            "name": "app_group_plist",
            "description": f"App Group container ({IOS_APP_GROUP}, read-only)",
            "commands": [
                f"ssh {target} 'find /var/mobile/Containers/Shared/AppGroup/ -name \"*{IOS_APP_GROUP}*\" -type d' "
                f"| head -1 | while read d; do scp -r {target}:\"$d\" {qbase}/app_group/; done",
            ],
            "local_dir": str(base / "app_group"),
            "remote_path": f"/var/mobile/Containers/Shared/AppGroup/*{IOS_APP_GROUP}*",
        },
        {
            "name": "sandbox_preferences",
            "description": "App sandbox Library/Preferences plists (read-only)",
            "commands": [
                f"ssh {target} 'find /var/mobile/Containers/Data/ -path \"*/Library/Preferences/*xiaopeng*\" -type f' "
                f"| while read f; do scp {target}:\"$f\" {qbase}/preferences/; done",
            ],
            "local_dir": str(base / "preferences"),
            "remote_path": "*/Library/Preferences/*xiaopeng*",
        },
        {
            "name": "tee_store",
            "description": "App sandbox tee_store files (read-only)",
            "commands": [
                f"ssh {target} 'find /var/mobile/Containers/Data/ -name \"tee_store*\" -type f' "
                f"| while read f; do scp {target}:\"$f\" {qbase}/tee_store/; done",
            ],
            "local_dir": str(base / "tee_store"),
            "remote_path": "*/tee_store*",
        },
    ]


def _file_hash(path: Path) -> Dict[str, Any]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return {"path": str(path), "sha256": h.hexdigest(), "size": size}


def generate_manifest(extract_dir: Path) -> List[Dict[str, Any]]:
    return [_file_hash(f) for f in sorted(extract_dir.rglob("*")) if f.is_file()]


def execute_steps(
    steps: List[Dict[str, Any]], *, dry_run: bool = True, platform: str = "android"
) -> Dict[str, Any]:
    results: Dict[str, Any] = {
        "platform": platform,
        "dry_run": dry_run,
        "steps": [],
        "errors": [],
    }
    for step in steps:
        entry: Dict[str, Any] = {
            "name": step["name"],
            "description": step["description"],
            "commands": step["commands"],
            "status": "dry_run" if dry_run else "pending",
        }
        if not dry_run:
            local_dir = Path(step["local_dir"])
            local_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(local_dir, 0o700)
            ok = True
            for cmd in step["commands"]:
                try:
                    proc = subprocess.run(
                        cmd, shell=True, capture_output=True, text=True, timeout=120
                    )
                    if proc.returncode != 0:
                        entry["status"] = "error"
                        entry["error"] = proc.stderr[:200]
                        results["errors"].append(f"{step['name']}: {proc.stderr[:200]}")
                        ok = False
                        break
                except subprocess.TimeoutExpired:
                    entry["status"] = "timeout"
                    results["errors"].append(f"{step['name']}: timed out")
                    ok = False
                    break
            if ok:
                entry["status"] = "ok"
                entry["local_dir"] = str(local_dir)
        results["steps"].append(entry)
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate (or run) read-only device artifact pull commands."
    )
    parser.add_argument("--platform", required=True, choices=["android", "ios"])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Print commands only (default)")
    mode.add_argument("--run", action="store_true", help="Execute commands against local device")
    parser.add_argument("--host", default="localhost", help="SSH host for iOS (default: localhost)")
    parser.add_argument("--out", default="./xpeng-extract", help="Local output dir (default: ./xpeng-extract)")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Output JSON")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    dry_run = not args.run
    steps = (
        build_android_steps(out_dir)
        if args.platform == "android"
        else build_ios_steps(out_dir, host=args.host)
    )
    results = execute_steps(steps, dry_run=dry_run, platform=args.platform)

    if args.json_output:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        print(f"Platform: {args.platform}  Mode: {'DRY-RUN' if dry_run else 'RUN'}")
        for s in results["steps"]:
            print(f"\n[{s['name']}] {s['description']} ({s['status']})")
            for cmd in s["commands"]:
                print(f"  $ {cmd}")
        if dry_run:
            print("\nDry-run only. Re-run with --run to execute locally (never commit extracted files).")
    return 1 if results["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
