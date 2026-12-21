"""Static checks for the XPengMate HA integration assets.

Verifies manifest/hacs.json shape, translation consistency, that every
entity translation_key exists in strings.json, and the redaction red lines
(no private hosts, real VINs, absolute workstation paths, or JWTs).
No Home Assistant import is needed.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
COMPONENT = REPO_ROOT / "custom_components" / "xpeng_mate"

# Built by concatenation so this file does not itself contain the markers.
_FORBIDDEN_SUBSTRINGS = (
    "/" + "Users" + "/",
    "192" + ".168.",
    "ey" + "J",
)
_FORBIDDEN_RE = re.compile("L" + r"1N[0-9A-Z]{14}\b")

_PLATFORM_FILES = (
    "sensor",
    "binary_sensor",
    "climate",
    "lock",
    "switch",
    "device_tracker",
)
_KEY_RE = re.compile(
    r'_attr_translation_key = "([a-z_]+)"|super\(\)\.__init__\(coordinator, entry, "([a-z_]+)"\)'
)

_CONTROL_SURFACE_RE = re.compile(
    r"find_vehicle|whistle|double_flash|open_trunk|close_trunk|start_vehicle"
    r"|CAR_[A-Z]|climate/(?:start|stop|temperature)|charge/(?:start|stop)"
    r"|_send_command|\basync_(?:lock|unlock|open|turn_on|turn_off|set_temperature"
    r"|set_hvac_mode|climate_on|climate_off|start_charging|stop_charging)\b"
    r"|(?:LockEntityFeature|ClimateEntityFeature)\.(?:OPEN|CLOSE|TURN_ON|TURN_OFF|TARGET_TEMPERATURE)"
)
del _CONTROL_SURFACE_RE


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _component_and_hacs_files() -> list[Path]:
    files = [p for p in COMPONENT.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    files.append(REPO_ROOT / "hacs.json")
    return files


class TestManifestAndHacs(unittest.TestCase):
    def test_manifest_domain_matches_directory(self):
        manifest = _load(COMPONENT / "manifest.json")
        self.assertEqual(manifest["domain"], COMPONENT.name)
        self.assertEqual(manifest["domain"], "xpeng_mate")

    def test_manifest_required_fields(self):
        manifest = _load(COMPONENT / "manifest.json")
        for key in ("domain", "name", "codeowners", "config_flow", "documentation",
                    "iot_class", "issue_tracker", "requirements", "version"):
            self.assertIn(key, manifest)
        self.assertTrue(manifest["config_flow"])
        self.assertEqual(manifest["iot_class"], "local_polling")
        import xpengmate

        self.assertEqual(manifest["version"], xpengmate.__version__)

    def test_hacs_json_parses(self):
        hacs = _load(REPO_ROOT / "hacs.json")
        self.assertEqual(hacs["name"], "XPengMate")
        self.assertNotIn("homeassistant", hacs)


class TestTranslations(unittest.TestCase):
    def test_en_json_mirrors_strings_json(self):
        self.assertEqual(
            _load(COMPONENT / "strings.json"),
            _load(COMPONENT / "translations" / "en.json"),
        )

    def test_zh_hans_json_covers_all_keys(self):
        strings = _load(COMPONENT / "strings.json")
        zh = _load(COMPONENT / "translations" / "zh-Hans.json")

        def _key_paths(obj: dict, prefix: str = "") -> set[str]:
            paths: set[str] = set()
            for key, val in obj.items():
                path = f"{prefix}.{key}" if prefix else key
                if isinstance(val, dict):
                    paths |= _key_paths(val, path)
                else:
                    paths.add(path)
            return paths

        self.assertEqual(_key_paths(zh), _key_paths(strings))

    def test_every_translation_key_is_defined(self):
        strings = _load(COMPONENT / "strings.json")
        for platform in _PLATFORM_FILES:
            source = (COMPONENT / f"{platform}.py").read_text(encoding="utf-8")
            used = {a or b for a, b in _KEY_RE.findall(source)}
            self.assertTrue(used, f"{platform}.py declares no translation keys")
            defined = set(strings.get("entity", {}).get(platform, {}))
            self.assertEqual(used, defined, f"entity keys mismatch for {platform}")
            for key in used:
                self.assertIn("name", strings["entity"][platform][key])

    def test_services_declared_and_translated(self):
        """Control services are declared in services.yaml, code, and translations."""
        init_src = (COMPONENT / "__init__.py").read_text(encoding="utf-8")
        services = _load(COMPONENT / "strings.json").get("services", {})
        expected = {
            "find_vehicle",
            "whistle",
            "double_flash",
            "open_trunk",
            "close_trunk",
            "start_vehicle",
            "start_charging",
            "stop_charging",
        }

        # services.yaml exists and declares exactly these services, no fields.
        # Each entry must be exactly "<name>: {}" — parse line-wise so the
        # test does not depend on a YAML library.
        services_path = COMPONENT / "services.yaml"
        self.assertTrue(services_path.exists())
        entries: dict[str, str] = {}
        for raw in services_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            self.assertRegex(line, r"^[a-z_]+: \{\}$", f"unexpected services.yaml line: {raw!r}")
            name, _, value = line.partition(":")
            entries[name] = value.strip()
        self.assertEqual(set(entries), expected)
        self.assertTrue(all(v == "{}" for v in entries.values()))

        # services are registered in code via _CONTROL_SERVICES
        import ast

        tree = ast.parse(init_src)
        declared_services: set[str] | None = None
        for node in tree.body:
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "_CONTROL_SERVICES"
                and node.value is not None
            ):
                declared_services = set(ast.literal_eval(node.value))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "_CONTROL_SERVICES":
                        declared_services = set(ast.literal_eval(node.value))
        self.assertEqual(declared_services, expected)
        self.assertIn("hass.services.async_register(", init_src)

        # strings.json services section matches the declared set with name+description
        self.assertEqual(set(services), expected)
        for entry in services.values():
            self.assertIn("name", entry)
            self.assertIn("description", entry)


class TestRedactionRedLines(unittest.TestCase):
    def test_no_sensitive_markers_in_shipped_files(self):
        hits: list[str] = []
        for path in _component_and_hacs_files():
            if path.suffix not in {".py", ".json", ".yaml", ".md"}:
                continue
            text = path.read_text(encoding="utf-8")
            for marker in _FORBIDDEN_SUBSTRINGS:
                if marker in text:
                    hits.append(f"{path.name}: {marker!r}")
            if _FORBIDDEN_RE.search(text):
                hits.append(f"{path.name}: VIN-like token")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
