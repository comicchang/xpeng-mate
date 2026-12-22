"""Repository hygiene, sanitization immunity, binary allowlist & doc-link gates.

Enforces open-source ship invariants completely offline:
- No unexpected binary artifacts tracked by Git (strict allowlist).
- ``.gitignore`` is self-contained without relying on ``~/.gitignore_global``.
- ``scripts/redline_scan.py`` reports 0 violations on the working tree.
- Five-way MIT License consistency across LICENSE, NOTICE, README, CONTRIBUTING, pyproject.toml.
- All relative Markdown links in top-level and docs/ markdown files resolve on disk.
- Every SVG asset under ``docs/assets/`` is well-formed XML.
- Every tracked top-level directory is documented in ``README.md``.
"""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

_BINARY_EXTS = (
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.pdf", "*.zip",
    "*.tar*", "*.dylib", "*.so", "*.jar", "*.ipa", "*.apk", "*.bin",
    "*.pt", "*.onnx", "*.db", "*.sqlite", "*.sqlite3",
)
# Strict binary allowlist: HACS brand icon + redacted HA dashboard preview PNGs.
_BINARY_ALLOWLIST: frozenset[str] = frozenset({
    "custom_components/xpeng_mate/brand/icon.png",
    "docs/assets/ha-overview-preview.png",
    "docs/assets/ha-eva-preview.png",
})

_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


class TestRepoHygiene(unittest.TestCase):
    def test_tracked_binary_allowlist(self):
        proc = subprocess.run(
            ["git", "ls-files", *_BINARY_EXTS],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
        unexpected = sorted(tracked - _BINARY_ALLOWLIST)
        self.assertEqual(
            unexpected,
            [],
            f"Unexpected tracked binaries outside allowlist: {unexpected}",
        )

    def test_gitignore_self_contained_without_global(self):
        probes = (
            ".env",
            ".envs/config/local.json",
            "credentials.json",
            "cookie.plist",
            "xpengmate.db",
            "artifacts/probe.bin",
            ".venv/bin/python",
            ".omp/state.json",
            "opencode.json",
        )
        proc = subprocess.run(
            ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "-v", *probes],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Self-contained .gitignore check failed:\n{proc.stdout}\n{proc.stderr}",
        )
        ignored = {
            line.split("\t", 1)[1].strip()
            for line in proc.stdout.splitlines()
            if "\t" in line
        }
        self.assertEqual(ignored, set(probes))

    def test_redline_scanner_zero_violations(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "redline_scan.py")],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"redline_scan reported violations:\n{proc.stdout}\n{proc.stderr}",
        )
        self.assertIn("violations=0", proc.stdout)

    def test_license_consistency_five_way(self):
        checks = (
            (REPO / "LICENSE", "MIT License"),
            (REPO / "NOTICE", "MIT License"),
            (REPO / "README.md", "MIT License"),
            (REPO / "CONTRIBUTING.md", "MIT 许可证"),
            (REPO / "pyproject.toml", 'license = "MIT"'),
        )
        for path, needle in checks:
            with self.subTest(path=str(path.relative_to(REPO))):
                self.assertIn(needle, path.read_text(encoding="utf-8"))

    def test_svg_assets_well_formed_xml(self):
        svgs = sorted((REPO / "docs" / "assets").glob("*.svg"))
        self.assertGreaterEqual(len(svgs), 3)
        for svg in svgs:
            with self.subTest(svg=svg.name):
                tree = ET.parse(svg)
                self.assertTrue(tree.getroot().tag.endswith("svg"))

    def test_docs_internal_links_resolve(self):
        md_files = [
            REPO / "README.md",
            REPO / "README.en.md",
            REPO / "ROADMAP.md",
            REPO / "CHANGELOG.md",
            REPO / "CONTRIBUTING.md",
            REPO / "SECURITY.md",
            *sorted((REPO / "docs").glob("*.md")),
            *sorted((REPO / "docs" / "research").glob("*.md")),
            *sorted((REPO / "scripts" / "extract").glob("*.md")),
        ]
        broken: list[str] = []
        for md in md_files:
            text = md.read_text(encoding="utf-8")
            # Strip fenced code blocks to avoid false positives on examples.
            cleaned = re.sub(r"```.*?```", "", text, flags=re.S)
            for match in _LINK_RE.finditer(cleaned):
                raw = match.group(1).strip().split()[0]
                if (
                    raw.startswith(("http://", "https://", "mailto:", "#"))
                    or "://" in raw
                ):
                    continue
                target_rel = raw.split("#", 1)[0]
                if not target_rel:
                    continue
                target = (md.parent / target_rel).resolve()
                if not target.exists():
                    broken.append(f"{md.relative_to(REPO)} -> {raw}")
        self.assertEqual(broken, [], "Broken relative Markdown links:\n" + "\n".join(broken))

    def test_top_level_directories_documented_in_readme(self):
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        )
        top_dirs = {
            line.split("/", 1)[0]
            for line in proc.stdout.splitlines()
            if "/" in line
        }
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        missing = sorted(d for d in top_dirs if f"`{d}/`" not in readme)
        self.assertEqual(
            missing,
            [],
            f"Top-level directories missing from README.md layout table: {missing}",
        )

    def test_version_consistency(self):
        import json

        pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        m_pyproj = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, flags=re.M)
        self.assertIsNotNone(m_pyproj, "Missing version in pyproject.toml")
        ver_pyproject = m_pyproj.group(1)

        init_py = (REPO / "src" / "xpengmate" / "__init__.py").read_text(encoding="utf-8")
        m_init = re.search(r'^__version__\s*=\s*"([^"]+)"', init_py, flags=re.M)
        self.assertIsNotNone(m_init, "Missing __version__ in src/xpengmate/__init__.py")
        ver_init = m_init.group(1)

        manifest = json.loads(
            (REPO / "custom_components" / "xpeng_mate" / "manifest.json").read_text(encoding="utf-8")
        )
        ver_manifest = manifest.get("version")

        compose = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
        compose_tags = re.findall(r"^\s*image:\s*xpengmate:(\S+)", compose, flags=re.M)
        self.assertTrue(compose_tags, "No xpengmate image tags found in docker-compose.yml")

        self.assertEqual(ver_init, ver_pyproject, "xpengmate.__version__ != pyproject.toml version")
        self.assertEqual(ver_manifest, ver_pyproject, "HA manifest.json version != pyproject.toml version")
        self.assertEqual(
            set(compose_tags),
            {ver_pyproject},
            f"docker-compose.yml image tags {compose_tags} != pyproject.toml version {ver_pyproject}",
        )

    def test_env_template_tracked_and_untracked_env_skipped_by_redline(self):
        import tempfile

        self.assertTrue((REPO / ".env.template").is_file())
        proc_tpl = subprocess.run(
            ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", ".env.template"],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_tpl.returncode, 0, ".env.template must not be gitignored")

        sample_jwt = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".env").write_text(f"XPENG_ACCESS_TOKEN='{sample_jwt}'\n", encoding="utf-8")
            (root / "credentials.json").write_text(f'{{"access_token":"{sample_jwt}"}}\n', encoding="utf-8")

            p_untracked = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "redline_scan.py"), "--root", str(root), "--allow", "/dev/null"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_untracked.returncode, 0, f"untracked .env should be skipped:\n{p_untracked.stdout}")

            p_strict = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "redline_scan.py"), "--root", str(root), "--allow", "/dev/null", "--strict"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_strict.returncode, 0, "--strict must scan untracked .env")

            subprocess.run(["git", "add", "-f", ".env"], cwd=root, check=True)
            p_tracked = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "redline_scan.py"), "--root", str(root), "--allow", "/dev/null"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_tracked.returncode, 0, "git-tracked .env must trigger redline violation")

            subprocess.run(["git", "rm", "--cached", "-q", ".env"], cwd=root, check=True)
            (root / ".env.template").write_text(f"XPENG_ACCESS_TOKEN='{sample_jwt}'\n", encoding="utf-8")
            p_template = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "redline_scan.py"), "--root", str(root), "--allow", "/dev/null"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_template.returncode, 0, ".env.template must always be scanned")


if __name__ == "__main__":
    unittest.main()
