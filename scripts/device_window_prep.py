#!/usr/bin/env python3
"""device_window_prep.py — Staging & safety preflight for a real-device test window.

Prepares a local ``0700`` staging directory (outside Git) with ``0600``
structured templates before plugging in a real phone or running a live
telemetry/control verification window:

- Verifies ``ControlGate`` environment variables (``XPENG_CONTROL_ENABLED``,
  ``XPENG_CONTROL_ALLOW``) are fail-closed by default.
- Checks whether the repository working tree is clean.
- Initializes ``window-meta.md``, ``E3-mqtt-shape.tsv``, and ``control-log.md``
  inside a ``0700`` staging directory (all files ``0600``).
- Provides ``--verify-redline <staging_dir>`` to run ``scripts/redline_scan.py``
  against staging notes before anything is summarized into repository docs.

Usage:
  python3 scripts/device_window_prep.py init --out /tmp/xpeng-window-01
  python3 scripts/device_window_prep.py check
  python3 scripts/device_window_prep.py verify-redline --dir /tmp/xpeng-window-01
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


REPO_ROOT = Path(__file__).resolve().parents[1]
REDLINE_SCANNER = REPO_ROOT / "scripts" / "redline_scan.py"

CONTROL_GATE_VARS = ("XPENG_CONTROL_ENABLED", "XPENG_CONTROL_ALLOW")

_WINDOW_META_TMPL = """# Device Capture Window Metadata

- Window ID: {window_id}
- Created (UTC): {created_utc}
- Platform: [ ] iOS unencrypted backup  [ ] Android rooted dump  [ ] Live telemetry
- Scope:
  - [ ] Read-only telemetry & unit calibration (SoC / range / tire pressure / energy)
  - [ ] E3 MQTT payload shape observation (subscribe-only)
  - [ ] Opt-in control verification (requires explicit ControlGate env)

## Redline Reminders (NEVER commit raw dumps)
- Keep all dumps, plists, MMKV files, tokens, VINs, plates, and GPS pairs inside this 0700 folder.
- Before copying any summary into the repo, run:
  `python3 scripts/device_window_prep.py verify-redline --dir {staging_dir}`
"""

_E3_SHAPE_TSV = (
    "topic_pattern\tpayload_kind\tobserved_keys\tunit_notes\tverified\n"
    "# example: xpeng/<alias>/telemetry\tjson\tsoc,tire_fl,tire_fr,tire_rl,tire_rr\tconfirm bar vs kPa\tno\n"
)

_CONTROL_LOG_TMPL = """# Opt-In Control Verification Log

| UTC Time | Command ID | Gate Env (`ENABLED` / `ALLOW`) | Result | Receipt / Notes |
|---|---|---|---|---|
| (pending) | `lock` / `ac_on` / ... | fail-closed by default | pending | Fill after explicit opt-in test |
"""


def check_control_gate_env(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Verify ControlGate environment variables are unset/falsy (fail-closed)."""
    source = os.environ if env is None else env
    active = {
        k: source.get(k, "")
        for k in CONTROL_GATE_VARS
        if source.get(k, "").strip() not in ("", "0", "false", "False", "no")
    }
    return {
        "fail_closed": len(active) == 0,
        "active_vars": sorted(active.keys()),
    }


def check_git_clean(repo: Path = REPO_ROOT) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=15,
        )
        dirty = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        return {"ok": proc.returncode == 0, "clean": len(dirty) == 0, "dirty_count": len(dirty)}
    except Exception as exc:
        return {"ok": False, "clean": False, "error": str(exc)}


def _write_0600(path: Path, content: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
    finally:
        if fd != -1:
            os.close(fd)


def init_staging(out_dir: Path, *, window_id: Optional[str] = None) -> Dict[str, Any]:
    """Create a ``0700`` staging directory with ``0600`` capture templates."""
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wid = window_id or out_dir.name

    files = {
        "window-meta.md": _WINDOW_META_TMPL.format(
            window_id=wid, created_utc=now_utc, staging_dir=out_dir
        ),
        "E3-mqtt-shape.tsv": _E3_SHAPE_TSV,
        "control-log.md": _CONTROL_LOG_TMPL,
    }
    created: List[str] = []
    for name, body in files.items():
        p = out_dir / name
        _write_0600(p, body)
        created.append(str(p))

    return {
        "staging_dir": str(out_dir),
        "dir_mode": oct(os.stat(out_dir).st_mode & 0o777),
        "files": created,
        "control_gate": check_control_gate_env(),
    }


def verify_redline(staging_dir: Path) -> Dict[str, Any]:
    """Run ``scripts/redline_scan.py`` against ``staging_dir`` with an empty allowlist."""
    proc = subprocess.run(
        [
            sys.executable,
            str(REDLINE_SCANNER),
            "--root",
            str(staging_dir),
            "--allow",
            str(staging_dir / "__no_allowlist__"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return {
        "clean": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prepare a 0700/0600 staging workspace and preflight checks for a real-device window."
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_check = sub.add_parser("check", help="Verify ControlGate is fail-closed and repo state")
    p_check.add_argument("--json", action="store_true", dest="json_output")

    p_init = sub.add_parser("init", help="Create 0700 staging directory and 0600 templates")
    p_init.add_argument("--out", required=True, type=Path, help="Staging directory path (outside repo)")
    p_init.add_argument("--window-id", default=None, help="Optional window label")
    p_init.add_argument("--json", action="store_true", dest="json_output")

    p_ver = sub.add_parser("verify-redline", help="Run redline_scan on a staging directory")
    p_ver.add_argument("--dir", required=True, type=Path, help="Staging directory to scan")
    p_ver.add_argument("--json", action="store_true", dest="json_output")

    args = parser.parse_args(argv)

    if args.action == "check":
        res = {
            "control_gate": check_control_gate_env(),
            "git": check_git_clean(),
        }
        if args.json_output:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"ControlGate fail-closed: {res['control_gate']['fail_closed']} "
                  f"(active={res['control_gate']['active_vars']})")
            print(f"Git clean: {res['git'].get('clean')} (dirty={res['git'].get('dirty_count', '?')})")
        return 0 if res["control_gate"]["fail_closed"] else 1

    if args.action == "init":
        res = init_staging(args.out, window_id=args.window_id)
        if args.json_output:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Initialized staging dir: {res['staging_dir']} (mode {res['dir_mode']})")
            for f in res["files"]:
                print(f"  - {f} (0600)")
            print(f"ControlGate fail-closed: {res['control_gate']['fail_closed']}")
        return 0

    # verify-redline
    if not args.dir.is_dir():
        print(f"error: staging directory not found: {args.dir}", file=sys.stderr)
        return 2
    res = verify_redline(args.dir)
    if args.json_output:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(res["stdout"] or res["stderr"])
    return 0 if res["clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
