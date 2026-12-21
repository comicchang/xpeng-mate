#!/usr/bin/env python3
"""Redline scanner for the xpeng-mate working tree (see docs/SANITIZATION.md).

The scanner looks for *shapes* of sensitive data (VIN, plate, private IP,
home path, JWT, phone number, 32+ hex, UUID, coordinate pairs). It contains no
real values. Exact literals (e.g. app-embedded constants) can be checked by
passing a private file with ``--literals``; that file must never be committed.

Exit status
    Number of violations (hits not covered by the allowlist), capped at 125.
    ``0`` means the tree is clean. ``--self-test`` exits ``0`` only if every
    pattern fires on its own synthetic sample and a benign sample stays silent.

Allowlist
    ``scripts/redline_allow.tsv``: ``category<TAB>relpath<TAB>max<TAB>reason``.
    Up to ``max`` hits of ``category`` in ``relpath`` are reported as allowed;
    anything beyond that is a violation. Matched text is never printed, only its
    length and location.

Usage
    python3 scripts/redline_scan.py [--root DIR] [--allow FILE]
                                         [--literals FILE] [--self-test]
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

SELF_PATH = Path(__file__).resolve()
DEFAULT_ALLOW = SELF_PATH.parent / "redline_allow.tsv"

EXCLUDED_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache",
    ".mypy_cache", "htmlcov", "artifacts", ".eggs",
})
EXCLUDED_SUFFIXES = (".egg-info",)
EXCLUDED_FILES = frozenset({"uv.lock"})

#: Local runtime/config paths ignored by ``.gitignore`` that operators may keep
#: in the repository root for convenience (e.g. ``.env``, ``credentials.json``,
#: local Agent overlays). They are skipped ONLY when scanning a Git repository
#: AND the path is NOT tracked by Git (``git ls-files``). Tracked templates
#: (``.env.template``, ``.env.example``) and any accidentally ``git add -f``'d
#: secret file are ALWAYS scanned, and ``--strict`` disables skipping entirely.
LOCAL_IGNORED_DIRS = frozenset({
    ".envs", "xpengmate-extracted",
    ".agents", ".claude", ".codex", ".dotai", ".omp", ".omo",
    ".serena", ".memsearch", ".code-review-graph",
})
LOCAL_IGNORED_FILE_GLOBS = (
    ".env",
    ".env.*",
    "credentials*.json",
    "creds*.json",
    "*.credentials.json",
    "tee*.json",
    "*.plist",
    "*.token",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.sqlite",
    "*.sqlite3",
    "*.mmkv",
    "xpengmate-report.html",
    "opencode.json",
)
ALWAYS_SCAN_NAMES = frozenset({".env.example", ".env.template"})

# Category -> (human description, compiled pattern)
PATTERNS: Dict[str, Tuple[str, "re.Pattern[str]"]] = {
    "R2": ("17-char VIN shape (needs letters and digits)", re.compile(
        r"(?<![A-Za-z0-9])"
        r"(?=[A-HJ-NPR-Z0-9]{0,16}[A-HJ-NPR-Z])"
        r"(?=[A-HJ-NPR-Z0-9]{0,16}[0-9])"
        r"[A-HJ-NPR-Z0-9]{17}"
        r"(?![A-Za-z0-9])")),
    "R4": ("licence plate shape (province + letter + 5)", re.compile(
        r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
        r"[A-Z][A-Z0-9]{5}")),
    "R5": ("coordinate pair with >=4 decimals", re.compile(
        r"(?<![\d.])\d{1,3}\.\d{4,},\s*\d{1,3}\.\d{4,}(?![\d.])")),
    "R6": ("private IPv4 address", re.compile(
        r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])")),
    "R7": ("absolute home directory path", re.compile(
        r"/Users/[A-Za-z0-9._-]+|/home/[a-z][a-z0-9._-]*|[A-Za-z]:\\+Users\\+")),
    "R9": ("JWT-shaped token", re.compile(
        r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    "R10": ("mainland mobile number shape (11 digits)", re.compile(
        r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    "R11": ("32+ hex run (key / signature / device id shape)", re.compile(
        r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32,}(?![0-9A-Fa-f])")),
    "R13": ("UUID-shaped identifier", re.compile(
        r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}"
        r"-[0-9A-Fa-f]{12}")),
}

#: Synthetic positive samples, assembled at run time so that this file never
#: contains a literal that looks like a finding. Each must hit its category.
SELF_TEST_SAMPLES: Dict[str, str] = {
    "R2": "TESTVN" + "A123456789A",
    "R4": "京" + "A" + "12345",
    "R5": "31." + "2304" + ", " + "121." + "4737",
    "R6": "10." + "0.0.1",
    "R7": "/Users/" + "tester/notes",
    "R9": "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12,
    "R10": "1" + "3" + "9" * 9,
    "R11": "0123456789abcdef" * 2,
    "R13": "12345678-1234-1234-1234-" + "123456789abc",
}
SELF_TEST_BENIGN = "version 1.2.3, loopback 127.0.0.1, sha 3f, path docs/x.md, 2026-10-15"


@dataclass(frozen=True)
class Hit:
    category: str
    relpath: str
    line: int
    length: int


@dataclass(frozen=True)
class AllowRule:
    category: str
    relpath: str
    maximum: int
    reason: str


def load_allow(path: Optional[Path]) -> Dict[Tuple[str, str], AllowRule]:
    rules: Dict[Tuple[str, str], AllowRule] = {}
    if path is None or not path.exists():
        return rules
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) < 4:
            raise SystemExit(f"allowlist line needs 4 tab-separated fields: {raw!r}")
        rule = AllowRule(parts[0].strip(), parts[1].strip(), int(parts[2]),
                         parts[3].strip())
        rules[(rule.category, rule.relpath)] = rule
    return rules


def load_literals(path: Optional[Path]) -> List[str]:
    if path is None:
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def _git_tracked_files(root: Path) -> Optional[FrozenSet[str]]:
    """Return relative POSIX paths tracked by Git under ``root``, or ``None``."""
    if not (root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(root),
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw = proc.stdout.decode("utf-8", errors="replace")
    return frozenset(p for p in raw.split("\0") if p)


def _is_local_ignored_file(name: str) -> bool:
    if name in ALWAYS_SCAN_NAMES:
        return False
    return any(fnmatch.fnmatch(name, pat) for pat in LOCAL_IGNORED_FILE_GLOBS)


def iter_files(root: Path, *, strict: bool = False) -> Iterable[Path]:
    tracked = None if strict else _git_tracked_files(root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        kept_dirs: List[str] = []
        for d in sorted(dirnames):
            if d in EXCLUDED_DIRS or d.endswith(EXCLUDED_SUFFIXES):
                continue
            if tracked is not None and d in LOCAL_IGNORED_DIRS:
                prefix = (rel_dir / d).as_posix() + "/"
                if not any(p.startswith(prefix) for p in tracked):
                    continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name in EXCLUDED_FILES:
                continue
            path = Path(dirpath) / name
            if path.resolve() == SELF_PATH:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            relpath = path.relative_to(root).as_posix()
            if (
                tracked is not None
                and _is_local_ignored_file(name)
                and relpath not in tracked
            ):
                continue
            yield path


def scan_text(text: str, relpath: str, literals: Sequence[str] = ()) -> List[Hit]:
    hits: List[Hit] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for cat, (_desc, pattern) in PATTERNS.items():
            for m in pattern.finditer(line):
                hits.append(Hit(cat, relpath, lineno, len(m.group(0))))
        for lit in literals:
            if lit and lit in line:
                hits.append(Hit("LIT", relpath, lineno, len(lit)))
    return hits


def scan_tree(
    root: Path,
    literals: Sequence[str],
    *,
    strict: bool = False,
) -> List[Hit]:
    hits: List[Hit] = []
    for path in iter_files(root, strict=strict):
        data = path.read_bytes()
        if b"\0" in data:
            continue
        relpath = path.relative_to(root).as_posix()
        hits.extend(scan_text(data.decode("utf-8", errors="replace"),
                              relpath, literals))
    return hits


def self_test() -> int:
    failures: List[str] = []
    for cat, sample in SELF_TEST_SAMPLES.items():
        got = [h.category for h in scan_text(sample, "<self-test>")]
        if cat not in got:
            failures.append(f"{cat}: synthetic sample not detected")
    benign = scan_text(SELF_TEST_BENIGN, "<self-test>")
    if benign:
        failures.append(f"benign sample produced {len(benign)} hit(s): "
                        f"{sorted({h.category for h in benign})}")
    if failures:
        for msg in failures:
            print(f"self-test FAIL: {msg}", file=sys.stderr)
        return 1
    print(f"self-test OK: {len(SELF_TEST_SAMPLES)} pattern(s) fire on their "
          "synthetic samples; benign sample silent")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path,
                    default=SELF_PATH.parents[1],
                    help="tree to scan (default: repository root)")
    ap.add_argument("--allow", type=Path, default=DEFAULT_ALLOW,
                    help="allowlist TSV (default: next to this script)")
    ap.add_argument("--literals", type=Path, default=None,
                    help="private file of exact literals, one per line; never commit")
    ap.add_argument("--strict", action="store_true",
                    help="scan every file including untracked local .env / "
                         "credential files (automatic outside a Git repo)")
    ap.add_argument("--self-test", action="store_true",
                    help="prove the patterns fire on synthetic samples and exit")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    root = args.root.resolve()
    allow = load_allow(args.allow)
    literals = load_literals(args.literals)
    hits = scan_tree(root, literals, strict=args.strict)

    per_key: Dict[Tuple[str, str], List[Hit]] = {}
    for h in hits:
        per_key.setdefault((h.category, h.relpath), []).append(h)

    violations: List[Hit] = []
    allowed = 0
    for key, group in sorted(per_key.items()):
        rule = allow.get(key)
        cap = rule.maximum if rule else 0
        allowed += min(cap, len(group))
        violations.extend(group[cap:])

    for (cat, rel), group in sorted(per_key.items()):
        rule = allow.get((cat, rel))
        if rule and len(group) <= rule.maximum:
            print(f"allowed  {cat:<4} {rel}  x{len(group)}  ({rule.reason})")

    for h in violations:
        print(f"VIOLATION {h.category:<4} {h.relpath}:{h.line}  match-len={h.length}")

    print(f"scanned {root}: raw hits={len(hits)} allowed={allowed} "
          f"violations={len(violations)}")
    return min(len(violations), 125)


if __name__ == "__main__":
    raise SystemExit(main())
