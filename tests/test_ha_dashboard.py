"""Tests for the TeslaMate-inspired Home Assistant Lovelace Dashboard generator."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from xpengmate.ha_dashboard import DEFAULT_THEME, EVA_THEME, build_lovelace_dashboard

EXPECTED_ENTITIES_TEMPLATE = (
    # Core 14
    "sensor.{p}_battery_level",
    "sensor.{p}_remaining_range",
    "sensor.{p}_charge_status",
    "sensor.{p}_location",
    "sensor.{p}_tire_pressure_fl_unverified",
    "sensor.{p}_tire_pressure_fr_unverified",
    "sensor.{p}_tire_pressure_rl_unverified",
    "sensor.{p}_tire_pressure_rr_unverified",
    "binary_sensor.{p}_lock",
    "binary_sensor.{p}_charging",
    "binary_sensor.{p}_plugged_in",
    "lock.{p}_door_lock",
    "climate.{p}_air_conditioning",
    "switch.{p}_charging",
    # Upgraded 9
    "device_tracker.{p}_vehicle_tracker",
    "sensor.{p}_odometer",
    "sensor.{p}_cabin_temperature",
    "sensor.{p}_charge_power",
    "sensor.{p}_charge_time_remaining",
    "binary_sensor.{p}_trunk",
    "binary_sensor.{p}_doors",
    "binary_sensor.{p}_windows",
    "binary_sensor.{p}_sentry_mode",
)


def _walk_cards(obj: Any) -> list[dict[str, Any]]:
    """Recursively collect every dict that looks like a Lovelace card."""
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if "type" in obj and isinstance(obj["type"], str):
            found.append(obj)
        for value in obj.values():
            found.extend(_walk_cards(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_walk_cards(item))
    return found


def test_storage_envelope_true_and_false() -> None:
    wrapped = build_lovelace_dashboard(
        title="我的小鹏",
        url_path="my-xpeng",
        storage_envelope=True,
    )
    assert wrapped["version"] == 1
    assert wrapped["minor_version"] == 1
    assert wrapped["key"] == "lovelace.my-xpeng"
    assert set(wrapped["data"].keys()) == {"config"}

    raw = build_lovelace_dashboard(
        title="我的小鹏",
        url_path="my-xpeng",
        storage_envelope=False,
    )
    assert "version" not in raw
    assert raw == wrapped["data"]["config"]
    assert raw["title"] == "我的小鹏"


def test_three_sections_views_structure_and_theme() -> None:
    config = build_lovelace_dashboard(storage_envelope=False)
    views = config["views"]
    assert len(views) == 3

    overview, controls, diagnostics = views
    assert overview["path"] == "overview"
    assert overview["title"] == "概览"
    assert overview["type"] == "sections"
    assert overview["max_columns"] == 2
    assert overview["theme"] == DEFAULT_THEME
    assert len(overview["sections"]) == 2

    assert controls["path"] == "controls"
    assert controls["title"] == "车控"
    assert controls["type"] == "sections"
    assert controls["max_columns"] == 2
    assert controls["theme"] == DEFAULT_THEME
    assert len(controls["sections"]) == 2

    assert diagnostics["path"] == "diagnostics"
    assert diagnostics["title"] == "诊断"
    assert diagnostics["type"] == "sections"
    assert diagnostics["max_columns"] == 2
    assert diagnostics["theme"] == DEFAULT_THEME
    assert len(diagnostics["sections"]) == 2

    # Empty or None theme omits the per-view theme key across all views
    no_theme = build_lovelace_dashboard(theme="", storage_envelope=False)
    for view in no_theme["views"]:
        assert "theme" not in view


@pytest.mark.parametrize("prefix", ["xpeng_vehicle", "g6_custom"])
def test_all_23_entities_referenced_with_prefix(prefix: str) -> None:
    config = build_lovelace_dashboard(entity_prefix=prefix, storage_envelope=False)
    serialized = json.dumps(config, ensure_ascii=False)
    expected = [tpl.format(p=prefix) for tpl in EXPECTED_ENTITIES_TEMPLATE]
    assert len(expected) == 23

    for entity_id in expected:
        assert entity_id in serialized, f"missing entity in dashboard: {entity_id}"

    # Verify diagnostics entities card lists all 23 entities with secondary_info
    diagnostics = config["views"][2]
    entities_cards = [
        c for c in _walk_cards(diagnostics) if c["type"] == "entities"
    ]
    assert len(entities_cards) == 1
    rows = entities_cards[0]["entities"]
    assert len(rows) == 23
    assert [r["entity"] for r in rows] == expected
    assert all(r["secondary_info"] == "last-updated" for r in rows)


def test_teslamate_button_free_overview_and_dedicated_controls() -> None:
    config = build_lovelace_dashboard(storage_envelope=False)
    overview, controls, diagnostics = config["views"]

    overview_cards = _walk_cards(overview["sections"])
    overview_types = {c["type"] for c in overview_cards}
    assert overview_types == {
        "grid",
        "map",
        "custom:button-card",
        "custom:mini-graph-card",
    }

    # Zero buttons, switches, chips, or headings on the TeslaMate-style Overview
    for forbidden in (
        "heading",
        "tile",
        "custom:mushroom-chips-card",
        "custom:mushroom-template-card",
        "custom:mushroom-lock-card",
        "custom:mushroom-climate-card",
    ):
        assert forbidden not in overview_types

    # Single TeslaMate key-value vehicle summary card with correct LOCK polarity,
    # live state duration, projected 100% range, Geo-Fence, and Amap/OSM links
    button_cards = [c for c in overview_cards if c["type"] == "custom:button-card"]
    assert len(button_cards) == 1
    tbl_js = button_cards[0]["custom_fields"]["tbl"]
    assert "lockEnt === 'locked'" in tbl_js
    assert "lockBin === 'off'" in tbl_js
    assert "last_changed" in tbl_js
    assert "满电约" in tbl_js
    assert "uri.amap.com/marker" in tbl_js
    assert "openstreetmap.org" in tbl_js
    assert "gcj02_latitude" in tbl_js
    assert "gcj02_longitude" in tbl_js

    # Native HA map card plotting vehicle_tracker
    map_cards = [c for c in overview_cards if c["type"] == "map"]
    assert len(map_cards) == 1
    assert map_cards[0]["entities"] == ["device_tracker.xpeng_vehicle_vehicle_tracker"]

    # Three calm 24h mini-graph cards on right column (SoC, range, cabin temp)
    mini_graphs = [c for c in overview_cards if c["type"] == "custom:mini-graph-card"]
    assert len(mini_graphs) == 3

    # Dedicated controls view holds climate, lock, charging & 6 confirmed commands
    control_cards = _walk_cards(controls)
    climate_cards = [c for c in control_cards if c["type"] == "custom:mushroom-climate-card"]
    assert len(climate_cards) == 1
    assert climate_cards[0]["hvac_modes"] == ["cool", "off"]
    cmd_cards = [
        c
        for c in control_cards
        if c.get("tap_action", {}).get("action") == "perform-action"
    ]
    assert len(cmd_cards) == 6
    for cmd in cmd_cards:
        assert cmd["tap_action"]["perform_action"].startswith("xpeng_mate.")
        assert cmd["tap_action"]["confirmation"]["text"]

    # History graph in diagnostics covers battery, range, cabin temp, charge power, TPMS
    diag_cards = _walk_cards(diagnostics)
    history_cards = [c for c in diag_cards if c["type"] == "history-graph"]
    assert len(history_cards) == 1
    hg_entities = set(history_cards[0]["entities"])
    assert {
        "sensor.xpeng_vehicle_battery_level",
        "sensor.xpeng_vehicle_remaining_range",
        "sensor.xpeng_vehicle_cabin_temperature",
        "sensor.xpeng_vehicle_charge_power",
        "sensor.xpeng_vehicle_tire_pressure_fl_unverified",
        "sensor.xpeng_vehicle_tire_pressure_fr_unverified",
        "sensor.xpeng_vehicle_tire_pressure_rl_unverified",
        "sensor.xpeng_vehicle_tire_pressure_rr_unverified",
    }.issubset(hg_entities)


def test_cockpit_theme_file_exists_and_has_dark_and_light_modes() -> None:
    theme_path = Path("homeassistant/themes/xpeng-cockpit.yaml")
    assert theme_path.is_file()
    text = theme_path.read_text(encoding="utf-8")
    assert f"{DEFAULT_THEME}:" in text
    assert f"{DEFAULT_THEME}-light:" in text
    assert "#0B0F17" in text
    assert "#F2F5F9" in text

    eva_path = Path("homeassistant/themes/xpeng-eva.yaml")
    assert eva_path.is_file()
    eva_text = eva_path.read_text(encoding="utf-8")
    assert f"{EVA_THEME}:" in eva_text
    assert "#060405" in eva_text
    assert "#F08724" in eva_text
    assert "#E31C18" in eva_text


def test_optional_eva_style_and_extra_tab() -> None:
    # Full EVA preset uses xpeng-eva theme and MAGI overview
    eva_full = build_lovelace_dashboard(style="eva", storage_envelope=False)
    assert len(eva_full["views"]) == 3
    assert eva_full["views"][0]["theme"] == EVA_THEME
    assert eva_full["views"][0]["title"] == "MAGI // 概览"
    eva_cards = _walk_cards(eva_full["views"][0]["sections"])
    eva_btn = [c for c in eva_cards if c["type"] == "custom:button-card"]
    assert len(eva_btn) == 1
    eva_js = eva_btn[0]["custom_fields"]["eva"]
    assert "NERV // MAGI-01 MELCHIOR" in eva_js
    assert "A.T. FIELD" in eva_js
    assert "UMBILICAL" in eva_js
    assert "ENTRY PLUG" in eva_js
    assert "lockEnt === 'locked'" in eva_js
    assert "lockBin === 'off'" in eva_js

    # Optional 4th EVA tab appended to calm TeslaMate default
    hybrid = build_lovelace_dashboard(
        style="teslamate",
        include_eva_view=True,
        storage_envelope=False,
    )
    assert len(hybrid["views"]) == 4
    assert [v["path"] for v in hybrid["views"]] == [
        "overview",
        "controls",
        "diagnostics",
        "eva",
    ]
    assert hybrid["views"][0]["theme"] == DEFAULT_THEME
    assert hybrid["views"][3]["theme"] == EVA_THEME

    with pytest.raises(ValueError, match="unsupported style"):
        build_lovelace_dashboard(style="unknown")


def test_empty_prefix_rejected() -> None:
    with pytest.raises(ValueError, match="entity_prefix"):
        build_lovelace_dashboard(entity_prefix="   ")


def test_no_private_ips_vins_or_secrets() -> None:
    dashboard = build_lovelace_dashboard(include_eva_view=True, storage_envelope=True)
    text = json.dumps(dashboard, ensure_ascii=False)
    module_text = Path("src/xpengmate/ha_dashboard.py").read_text(encoding="utf-8")
    theme_text = Path("homeassistant/themes/xpeng-cockpit.yaml").read_text(
        encoding="utf-8"
    )
    eva_theme_text = Path("homeassistant/themes/xpeng-eva.yaml").read_text(
        encoding="utf-8"
    )

    private_ip = re.compile(
        r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])"
    )
    vin_shape = re.compile(
        r"(?<![A-Za-z0-9])"
        r"(?=[A-HJ-NPR-Z0-9]{0,16}[A-HJ-NPR-Z])"
        r"(?=[A-HJ-NPR-Z0-9]{0,16}[0-9])"
        r"[A-HJ-NPR-Z0-9]{17}"
        r"(?![A-Za-z0-9])"
    )
    coord_pair = re.compile(r"(?<![\d.])\d{1,3}\.\d{4,},\s*\d{1,3}\.\d{4,}(?![\d.])")

    for label, blob in (
        ("dashboard_json", text),
        ("module_source", module_text),
        ("theme_yaml", theme_text),
        ("eva_theme_yaml", eva_theme_text),
    ):
        assert not private_ip.search(blob), f"private IP found in {label}"
        assert not vin_shape.search(blob), f"VIN shape found in {label}"
        assert not coord_pair.search(blob), f"coordinate pair found in {label}"
