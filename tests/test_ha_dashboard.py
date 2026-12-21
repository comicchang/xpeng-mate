"""Tests for the Home Assistant Lovelace Dashboard V2 generator."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from xpengmate.ha_dashboard import build_lovelace_dashboard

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


def test_two_sections_views_structure() -> None:
    config = build_lovelace_dashboard(storage_envelope=False)
    views = config["views"]
    assert len(views) == 2

    cockpit, diagnostics = views
    assert cockpit["path"] == "cockpit"
    assert cockpit["title"] == "驾驶舱"
    assert cockpit["type"] == "sections"
    assert cockpit["max_columns"] == 3
    assert len(cockpit["sections"]) == 5

    assert diagnostics["path"] == "diagnostics"
    assert diagnostics["title"] == "实体与诊断"
    assert diagnostics["type"] == "sections"
    assert diagnostics["max_columns"] == 2
    assert len(diagnostics["sections"]) == 2


@pytest.mark.parametrize("prefix", ["xpeng_vehicle", "g6_custom"])
def test_all_23_entities_referenced_with_prefix(prefix: str) -> None:
    config = build_lovelace_dashboard(entity_prefix=prefix, storage_envelope=False)
    serialized = json.dumps(config, ensure_ascii=False)
    expected = [tpl.format(p=prefix) for tpl in EXPECTED_ENTITIES_TEMPLATE]
    assert len(expected) == 23

    for entity_id in expected:
        assert entity_id in serialized, f"missing entity in dashboard: {entity_id}"

    # Verify diagnostics entities card lists all 23 entities with secondary_info
    diagnostics = config["views"][1]
    entities_cards = [
        c for c in _walk_cards(diagnostics) if c["type"] == "entities"
    ]
    assert len(entities_cards) == 1
    rows = entities_cards[0]["entities"]
    assert len(rows) == 23
    assert [r["entity"] for r in rows] == expected
    assert all(r["secondary_info"] == "last-updated" for r in rows)


def test_cockpit_cards_map_amap_and_confirmations() -> None:
    config = build_lovelace_dashboard(storage_envelope=False)
    cockpit = config["views"][0]
    cards = _walk_cards(cockpit)
    card_types = {c["type"] for c in cards}

    for required_type in (
        "custom:mushroom-template-card",
        "custom:mushroom-chips-card",
        "custom:mushroom-climate-card",
        "custom:mushroom-lock-card",
        "custom:mini-graph-card",
        "gauge",
        "tile",
        "map",
        "markdown",
    ):
        assert required_type in card_types, f"missing card type: {required_type}"

    # Native HA map card plotting vehicle_tracker
    map_cards = [c for c in cards if c["type"] == "map"]
    assert len(map_cards) == 1
    map_card = map_cards[0]
    assert map_card["entities"] == ["device_tracker.xpeng_vehicle_vehicle_tracker"]
    assert map_card["default_zoom"] == 15
    assert map_card["hours_to_show"] == 24
    assert map_card["aspect_ratio"] == "16:10"

    # Markdown action bar with Amap (GCJ-02) & OSM (WGS-84) links
    md_cards = [c for c in cards if c["type"] == "markdown"]
    assert len(md_cards) == 1
    md_text = md_cards[0]["content"]
    assert "uri.amap.com/marker" in md_text
    assert "gcj02_latitude" in md_text
    assert "gcj02_longitude" in md_text
    assert "openstreetmap.org" in md_text

    # All 6 quick command buttons must carry confirmation dialogs
    cmd_cards = [
        c
        for c in cards
        if c.get("tap_action", {}).get("action") == "call-service"
    ]
    assert len(cmd_cards) == 6
    for cmd in cmd_cards:
        assert cmd["tap_action"]["service"].startswith("xpeng_mate.")
        assert cmd["tap_action"]["confirmation"]["text"]

    # Dual mini-graph-card for battery & remaining range
    mini_graphs = [c for c in cards if c["type"] == "custom:mini-graph-card"]
    assert len(mini_graphs) == 2

    # History graph in diagnostics covers battery, range, cabin temp, charge power, TPMS
    diag_cards = _walk_cards(config["views"][1])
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


def test_empty_prefix_rejected() -> None:
    with pytest.raises(ValueError, match="entity_prefix"):
        build_lovelace_dashboard(entity_prefix="   ")


def test_no_private_ips_vins_or_secrets() -> None:
    dashboard = build_lovelace_dashboard(storage_envelope=True)
    text = json.dumps(dashboard, ensure_ascii=False)
    module_text = Path("src/xpengmate/ha_dashboard.py").read_text(encoding="utf-8")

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

    for label, blob in (("dashboard_json", text), ("module_source", module_text)):
        assert not private_ip.search(blob), f"private IP found in {label}"
        assert not vin_shape.search(blob), f"VIN shape found in {label}"
        assert not coord_pair.search(blob), f"coordinate pair found in {label}"
