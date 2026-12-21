"""Home Assistant Lovelace Dashboard V2 generator for XPengMate.

Produces a clean-room, two-view Home Assistant ``sections`` dashboard using
Mushroom, mini-graph-card, card_mod, and native Home Assistant cards (``map``,
``gauge``, ``tile``, ``entities``, ``history-graph``, ``markdown``).

Pure standard library only; contains no secrets, private IP addresses, VINs,
user identifiers, or hard-coded coordinates.
"""

from __future__ import annotations

from typing import Any

DEFAULT_TITLE = "小鹏汽车"
DEFAULT_URL_PATH = "xpeng-mate"
DEFAULT_ENTITY_PREFIX = "xpeng_vehicle"
INTEGRATION_DOMAIN = "xpeng_mate"


def _entities(prefix: str) -> dict[str, str]:
    """Return the canonical mapping of all 23 HA entity IDs for ``prefix``."""
    p = prefix.strip()
    if not p:
        raise ValueError("entity_prefix must not be empty")
    return {
        # Core 14 entities
        "battery_level": f"sensor.{p}_battery_level",
        "remaining_range": f"sensor.{p}_remaining_range",
        "charge_status": f"sensor.{p}_charge_status",
        "location": f"sensor.{p}_location",
        "tire_pressure_fl": f"sensor.{p}_tire_pressure_fl_unverified",
        "tire_pressure_fr": f"sensor.{p}_tire_pressure_fr_unverified",
        "tire_pressure_rl": f"sensor.{p}_tire_pressure_rl_unverified",
        "tire_pressure_rr": f"sensor.{p}_tire_pressure_rr_unverified",
        "lock_state": f"binary_sensor.{p}_lock",
        "charging": f"binary_sensor.{p}_charging",
        "plugged_in": f"binary_sensor.{p}_plugged_in",
        "door_lock": f"lock.{p}_door_lock",
        "air_conditioning": f"climate.{p}_air_conditioning",
        "charging_switch": f"switch.{p}_charging",
        # Upgraded TeslaMate-grade entities (9)
        "vehicle_tracker": f"device_tracker.{p}_vehicle_tracker",
        "odometer": f"sensor.{p}_odometer",
        "cabin_temperature": f"sensor.{p}_cabin_temperature",
        "charge_power": f"sensor.{p}_charge_power",
        "charge_time_remaining": f"sensor.{p}_charge_time_remaining",
        "trunk_open": f"binary_sensor.{p}_trunk",
        "doors_open": f"binary_sensor.{p}_doors",
        "windows_open": f"binary_sensor.{p}_windows",
        "sentry_mode": f"binary_sensor.{p}_sentry_mode",
    }


def _quick_command_card(
    *,
    name: str,
    icon: str,
    icon_color: str,
    service: str,
    confirmation_text: str,
) -> dict[str, Any]:
    return {
        "type": "custom:mushroom-template-card",
        "primary": name,
        "secondary": "点击执行",
        "icon": icon,
        "icon_color": icon_color,
        "layout": "vertical",
        "fill_container": True,
        "tap_action": {
            "action": "call-service",
            "service": f"{INTEGRATION_DOMAIN}.{service}",
            "confirmation": {
                "text": confirmation_text,
            },
        },
        "card_mod": {
            "style": (
                "ha-card { border-radius: 14px; "
                "transition: transform 0.15s ease; }"
            ),
        },
    }


def _build_hero_section(e: dict[str, str], title: str) -> dict[str, Any]:
    hero_card: dict[str, Any] = {
        "type": "custom:mushroom-template-card",
        "entity": e["battery_level"],
        "primary": (
            f"{title} · {{{{ states('{e['battery_level']}') }}}}%"
            f"  |  {{{{ states('{e['remaining_range']}') }}}} km"
        ),
        "secondary": (
            f"总里程 {{{{ states('{e['odometer']}') }}}} km"
            f" · 车内 {{{{ states('{e['cabin_temperature']}') }}}} °C"
            f" · {{{{ states('{e['charge_status']}') }}}}"
        ),
        "icon": (
            "{% set soc = states('"
            + e["battery_level"]
            + "') | float(0) %}"
            "{% if is_state('"
            + e["charging"]
            + "', 'on') %}mdi:battery-charging"
            "{% elif soc >= 80 %}mdi:battery-high"
            "{% elif soc >= 35 %}mdi:battery-medium"
            "{% else %}mdi:battery-low{% endif %}"
        ),
        "icon_color": (
            "{% set soc = states('"
            + e["battery_level"]
            + "') | float(0) %}"
            "{% if is_state('"
            + e["charging"]
            + "', 'on') %}green"
            "{% elif soc >= 50 %}teal"
            "{% elif soc >= 25 %}amber"
            "{% else %}red{% endif %}"
        ),
        "multiline_secondary": True,
        "badge_icon": (
            "{% if is_state('"
            + e["lock_state"]
            + "', 'on') %}mdi:lock"
            "{% else %}mdi:lock-open-variant{% endif %}"
        ),
        "badge_color": (
            "{% if is_state('"
            + e["lock_state"]
            + "', 'on') %}green{% else %}orange{% endif %}"
        ),
        "card_mod": {
            "style": (
                "ha-card {"
                " border-radius: 18px;"
                " padding: 6px 10px;"
                " background: linear-gradient(135deg, rgba(16,185,129,0.14), rgba(59,130,246,0.10));"
                " border: 1px solid rgba(148,163,184,0.22);"
                "}"
            ),
        },
    }

    chips_card: dict[str, Any] = {
        "type": "custom:mushroom-chips-card",
        "alignment": "start",
        "chips": [
            {
                "type": "template",
                "entity": e["lock_state"],
                "icon": (
                    "{% if is_state('"
                    + e["lock_state"]
                    + "', 'on') %}mdi:lock{% else %}mdi:lock-open-variant{% endif %}"
                ),
                "icon_color": (
                    "{% if is_state('"
                    + e["lock_state"]
                    + "', 'on') %}green{% else %}orange{% endif %}"
                ),
                "content": (
                    "{% if is_state('"
                    + e["lock_state"]
                    + "', 'on') %}已锁车{% else %}未锁车{% endif %}"
                ),
            },
            {
                "type": "template",
                "entity": e["plugged_in"],
                "icon": "mdi:ev-plug-type2",
                "icon_color": (
                    "{% if is_state('"
                    + e["plugged_in"]
                    + "', 'on') %}blue{% else %}disabled{% endif %}"
                ),
                "content": (
                    "{% if is_state('"
                    + e["plugged_in"]
                    + "', 'on') %}已插枪{% else %}未插枪{% endif %}"
                ),
            },
            {
                "type": "template",
                "entity": e["charging"],
                "icon": "mdi:lightning-bolt",
                "icon_color": (
                    "{% if is_state('"
                    + e["charging"]
                    + "', 'on') %}green{% else %}disabled{% endif %}"
                ),
                "content": (
                    "{% if is_state('"
                    + e["charging"]
                    + "', 'on') %}充电中{% else %}未充电{% endif %}"
                ),
            },
            {
                "type": "template",
                "entity": e["air_conditioning"],
                "icon": "mdi:air-conditioner",
                "icon_color": (
                    "{% if states('"
                    + e["air_conditioning"]
                    + "') not in ['off', 'unavailable', 'unknown'] %}cyan{% else %}disabled{% endif %}"
                ),
                "content": (
                    "空调 {{ states('"
                    + e["air_conditioning"]
                    + "') }}"
                ),
            },
            {
                "type": "template",
                "entity": e["sentry_mode"],
                "icon": "mdi:shield-car",
                "icon_color": (
                    "{% if is_state('"
                    + e["sentry_mode"]
                    + "', 'on') %}purple{% else %}disabled{% endif %}"
                ),
                "content": (
                    "{% if is_state('"
                    + e["sentry_mode"]
                    + "', 'on') %}哨兵开{% else %}哨兵关{% endif %}"
                ),
            },
            {
                "type": "template",
                "entity": e["doors_open"],
                "icon": "mdi:car-door",
                "icon_color": (
                    "{% if is_state('"
                    + e["doors_open"]
                    + "', 'on') %}red{% else %}teal{% endif %}"
                ),
                "content": (
                    "{% if is_state('"
                    + e["doors_open"]
                    + "', 'on') or is_state('"
                    + e["trunk_open"]
                    + "', 'on') or is_state('"
                    + e["windows_open"]
                    + "', 'on') %}门窗/箱未关{% else %}门窗/箱已闭{% endif %}"
                ),
            },
            {
                "type": "template",
                "icon": "mdi:database-sync",
                "icon_color": "indigo",
                "content": "SQLite Bridge",
                "tap_action": {
                    "action": "navigate",
                    "navigation_path": "diagnostics",
                },
            },
        ],
    }

    return {
        "type": "grid",
        "column_span": 3,
        "cards": [hero_card, chips_card],
    }


def _build_battery_section(e: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "grid",
        "cards": [
            {
                "type": "heading",
                "heading": "电量与充电",
                "heading_style": "title",
                "icon": "mdi:battery-charging-100",
            },
            {
                "type": "gauge",
                "entity": e["battery_level"],
                "name": "当前电量 (SoC)",
                "min": 0,
                "max": 100,
                "needle": True,
                "segments": [
                    {"from": 0, "color": "#ef4444"},
                    {"from": 20, "color": "#f59e0b"},
                    {"from": 60, "color": "#10b981"},
                ],
                "card_mod": {
                    "style": "ha-card { border-radius: 16px; }",
                },
            },
            {
                "type": "grid",
                "columns": 2,
                "square": False,
                "cards": [
                    {
                        "type": "tile",
                        "entity": e["remaining_range"],
                        "name": "剩余续航",
                        "icon": "mdi:map-marker-distance",
                        "color": "teal",
                    },
                    {
                        "type": "tile",
                        "entity": e["odometer"],
                        "name": "总里程",
                        "icon": "mdi:counter",
                        "color": "blue",
                    },
                    {
                        "type": "tile",
                        "entity": e["charge_status"],
                        "name": "充电状态",
                        "icon": "mdi:ev-station",
                        "color": "green",
                    },
                    {
                        "type": "tile",
                        "entity": e["charge_power"],
                        "name": "充电功率",
                        "icon": "mdi:flash",
                        "color": "amber",
                    },
                    {
                        "type": "tile",
                        "entity": e["charge_time_remaining"],
                        "name": "剩余充满",
                        "icon": "mdi:timer-sand",
                        "color": "cyan",
                    },
                    {
                        "type": "tile",
                        "entity": e["charging_switch"],
                        "name": "充电开关",
                        "icon": "mdi:power-plug",
                        "color": "green",
                        "features": [{"type": "toggle"}],
                    },
                ],
            },
        ],
    }


def _build_cabin_control_section(e: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "grid",
        "cards": [
            {
                "type": "heading",
                "heading": "座舱与车控",
                "heading_style": "title",
                "icon": "mdi:car-cog",
            },
            {
                "type": "grid",
                "columns": 2,
                "square": False,
                "cards": [
                    {
                        "type": "custom:mushroom-climate-card",
                        "entity": e["air_conditioning"],
                        "name": "车载空调",
                        "show_temperature_control": True,
                        "hvac_modes": ["off", "cool", "heat", "auto"],
                        "collapsible_controls": False,
                    },
                    {
                        "type": "tile",
                        "entity": e["cabin_temperature"],
                        "name": "车内温度",
                        "icon": "mdi:thermometer",
                        "color": "orange",
                        "vertical": True,
                    },
                ],
            },
            {
                "type": "custom:mushroom-lock-card",
                "entity": e["door_lock"],
                "name": "车门锁控制",
            },
            {
                "type": "grid",
                "columns": 4,
                "square": False,
                "cards": [
                    {
                        "type": "tile",
                        "entity": e["doors_open"],
                        "name": "车门",
                        "icon": "mdi:car-door",
                        "color": "red",
                        "vertical": True,
                    },
                    {
                        "type": "tile",
                        "entity": e["trunk_open"],
                        "name": "后备箱",
                        "icon": "mdi:car-back",
                        "color": "amber",
                        "vertical": True,
                    },
                    {
                        "type": "tile",
                        "entity": e["windows_open"],
                        "name": "车窗",
                        "icon": "mdi:car-door-lock-open",
                        "color": "blue",
                        "vertical": True,
                    },
                    {
                        "type": "tile",
                        "entity": e["sentry_mode"],
                        "name": "哨兵",
                        "icon": "mdi:shield-car",
                        "color": "purple",
                        "vertical": True,
                    },
                ],
            },
            {
                "type": "grid",
                "columns": 3,
                "square": False,
                "cards": [
                    _quick_command_card(
                        name="寻车",
                        icon="mdi:car-connected",
                        icon_color="blue",
                        service="find_vehicle",
                        confirmation_text="确认发送「寻车」指令？",
                    ),
                    _quick_command_card(
                        name="鸣笛",
                        icon="mdi:bullhorn",
                        icon_color="amber",
                        service="whistle",
                        confirmation_text="确认发送「鸣笛」指令？",
                    ),
                    _quick_command_card(
                        name="双闪",
                        icon="mdi:car-light-high",
                        icon_color="orange",
                        service="double_flash",
                        confirmation_text="确认发送「双闪」指令？",
                    ),
                    _quick_command_card(
                        name="开后备箱",
                        icon="mdi:car-back",
                        icon_color="teal",
                        service="open_trunk",
                        confirmation_text="确认发送「开启后备箱」指令？",
                    ),
                    _quick_command_card(
                        name="关后备箱",
                        icon="mdi:car-hatchback",
                        icon_color="cyan",
                        service="close_trunk",
                        confirmation_text="确认发送「关闭后备箱」指令？",
                    ),
                    _quick_command_card(
                        name="启动车辆",
                        icon="mdi:power",
                        icon_color="red",
                        service="start_vehicle",
                        confirmation_text="确认发送「远程启动车辆」指令？",
                    ),
                ],
            },
        ],
    }


def _build_map_and_tpms_section(e: dict[str, str]) -> dict[str, Any]:
    tracker = e["vehicle_tracker"]
    loc = e["location"]
    map_action_md = (
        "{% set gcj_lat = state_attr('" + tracker + "', 'gcj02_latitude') %}\n"
        "{% set gcj_lon = state_attr('" + tracker + "', 'gcj02_longitude') %}\n"
        "{% set wgs_lat = state_attr('" + tracker + "', 'latitude') %}\n"
        "{% set wgs_lon = state_attr('" + tracker + "', 'longitude') %}\n"
        "{% set ts = states['" + loc + "'].last_updated "
        "if states['" + loc + "'] is defined else none %}\n"
        "**位置快捷导航** · 更新时间："
        "{{ as_timestamp(ts) | timestamp_custom('%m-%d %H:%M', true) if ts else '未知' }}\n\n"
        "{% if gcj_lat is not none and gcj_lon is not none %}"
        "[高德地图 (无偏移)]"
        "(https://uri.amap.com/marker?position={{ gcj_lon }},{{ gcj_lat }}&name=Vehicle)"
        "{% else %}高德地图（等待 GCJ-02 坐标）{% endif %}"
        "  ·  "
        "{% if wgs_lat is not none and wgs_lon is not none %}"
        "[OpenStreetMap (WGS-84)]"
        "(https://www.openstreetmap.org/?mlat={{ wgs_lat }}&mlon={{ wgs_lon }}#map=16/{{ wgs_lat }}/{{ wgs_lon }})"
        "{% else %}OpenStreetMap（等待 WGS-84 坐标）{% endif %}"
    )

    return {
        "type": "grid",
        "cards": [
            {
                "type": "heading",
                "heading": "实时地图与四轮胎压",
                "heading_style": "title",
                "icon": "mdi:map-marker-radius",
            },
            {
                "type": "map",
                "entities": [tracker],
                "default_zoom": 15,
                "hours_to_show": 24,
                "aspect_ratio": "16:10",
                "card_mod": {
                    "style": "ha-card { border-radius: 16px; overflow: hidden; }",
                },
            },
            {
                "type": "markdown",
                "content": map_action_md,
                "card_mod": {
                    "style": "ha-card { border-radius: 12px; font-size: 0.9em; }",
                },
            },
            {
                "type": "grid",
                "columns": 2,
                "square": False,
                "cards": [
                    {
                        "type": "tile",
                        "entity": e["tire_pressure_fl"],
                        "name": "左前 FL (未校验)",
                        "icon": "mdi:car-tire-alert",
                        "color": "blue-grey",
                    },
                    {
                        "type": "tile",
                        "entity": e["tire_pressure_fr"],
                        "name": "右前 FR (未校验)",
                        "icon": "mdi:car-tire-alert",
                        "color": "blue-grey",
                    },
                    {
                        "type": "tile",
                        "entity": e["tire_pressure_rl"],
                        "name": "左后 RL (未校验)",
                        "icon": "mdi:car-tire-alert",
                        "color": "blue-grey",
                    },
                    {
                        "type": "tile",
                        "entity": e["tire_pressure_rr"],
                        "name": "右后 RR (未校验)",
                        "icon": "mdi:car-tire-alert",
                        "color": "blue-grey",
                    },
                ],
            },
        ],
    }


def _build_trends_section(e: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "grid",
        "column_span": 3,
        "cards": [
            {
                "type": "heading",
                "heading": "24 小时遥测趋势",
                "heading_style": "title",
                "icon": "mdi:chart-line",
            },
            {
                "type": "grid",
                "columns": 2,
                "square": False,
                "cards": [
                    {
                        "type": "custom:mini-graph-card",
                        "name": "电量 SoC (24h)",
                        "icon": "mdi:battery",
                        "entities": [
                            {
                                "entity": e["battery_level"],
                                "name": "SoC",
                                "color": "#10b981",
                            }
                        ],
                        "hours_to_show": 24,
                        "points_per_hour": 4,
                        "line_width": 2.5,
                        "hour24": True,
                        "show": {
                            "extrema": True,
                            "average": True,
                            "fill": "fade",
                        },
                        "card_mod": {
                            "style": "ha-card { border-radius: 16px; }",
                        },
                    },
                    {
                        "type": "custom:mini-graph-card",
                        "name": "剩余续航 (24h)",
                        "icon": "mdi:map-marker-distance",
                        "entities": [
                            {
                                "entity": e["remaining_range"],
                                "name": "续航",
                                "color": "#3b82f6",
                            }
                        ],
                        "hours_to_show": 24,
                        "points_per_hour": 4,
                        "line_width": 2.5,
                        "hour24": True,
                        "show": {
                            "extrema": True,
                            "average": True,
                            "fill": "fade",
                        },
                        "card_mod": {
                            "style": "ha-card { border-radius: 16px; }",
                        },
                    },
                ],
            },
        ],
    }


def _build_diagnostics_view(e: dict[str, str], entity_prefix: str) -> dict[str, Any]:
    all_rows = [
        {"entity": entity_id, "secondary_info": "last-updated"}
        for entity_id in e.values()
    ]
    notes_md = (
        "### XPengMate 集成与同步说明\n\n"
        f"- **集成域**: `{INTEGRATION_DOMAIN}`\n"
        f"- **实体前缀**: `{entity_prefix}`（共 {len(e)} 个实体）\n"
        "- **位置坐标系**: `device_tracker` 向 HA 原生地图提供 WGS-84 坐标，"
        "同时在属性 `gcj02_latitude` / `gcj02_longitude` 中保留 GCJ-02 供高德地图无偏移跳转。\n"
        "- **SQLite 桥接**: 推荐在宿主机将采集数据库挂载至集成配置路径（例如 `data/xpengmate.db`），"
        "并通过 Home Assistant Recorder 保留历史遥测。\n"
        "- **安全提示**: 四轮 TPMS 当前标注为 `unverified` 原始读数；"
        "所有车控指令均已启用确认弹窗，避免误触。"
    )

    return {
        "title": "实体与诊断",
        "path": "diagnostics",
        "icon": "mdi:stethoscope",
        "type": "sections",
        "max_columns": 2,
        "sections": [
            {
                "type": "grid",
                "cards": [
                    {
                        "type": "heading",
                        "heading": "全部车辆实体",
                        "heading_style": "title",
                        "icon": "mdi:format-list-bulleted",
                    },
                    {
                        "type": "entities",
                        "title": f"XPengMate 实体清单 ({len(e)})",
                        "show_header_toggle": False,
                        "entities": all_rows,
                    },
                ],
            },
            {
                "type": "grid",
                "cards": [
                    {
                        "type": "heading",
                        "heading": "24 小时历史曲线与说明",
                        "heading_style": "title",
                        "icon": "mdi:history",
                    },
                    {
                        "type": "history-graph",
                        "title": "24 小时核心遥测与胎压",
                        "hours_to_show": 24,
                        "entities": [
                            e["battery_level"],
                            e["remaining_range"],
                            e["cabin_temperature"],
                            e["charge_power"],
                            e["tire_pressure_fl"],
                            e["tire_pressure_fr"],
                            e["tire_pressure_rl"],
                            e["tire_pressure_rr"],
                        ],
                    },
                    {
                        "type": "markdown",
                        "content": notes_md,
                    },
                ],
            },
        ],
    }


def build_lovelace_dashboard(
    *,
    title: str = DEFAULT_TITLE,
    url_path: str = DEFAULT_URL_PATH,
    entity_prefix: str = DEFAULT_ENTITY_PREFIX,
    storage_envelope: bool = True,
) -> dict[str, Any]:
    """Build the XPengMate Lovelace V2 dashboard configuration.

    Parameters
    ----------
    title:
        Dashboard display title shown in the Home Assistant UI.
    url_path:
        Lovelace dashboard URL path; used as ``lovelace.{url_path}`` in the
        storage envelope key.
    entity_prefix:
        Prefix binding all 23 XPengMate entity IDs (default ``xpeng_vehicle``).
    storage_envelope:
        When ``True``, wrap the config in Home Assistant's ``.storage/lovelace.*``
        envelope (``version``, ``minor_version``, ``key``, ``data.config``).
        When ``False``, return the raw Lovelace config dict.
    """
    e = _entities(entity_prefix)
    config: dict[str, Any] = {
        "title": title,
        "views": [
            {
                "title": "驾驶舱",
                "path": "cockpit",
                "icon": "mdi:car-electric",
                "type": "sections",
                "max_columns": 3,
                "sections": [
                    _build_hero_section(e, title),
                    _build_battery_section(e),
                    _build_cabin_control_section(e),
                    _build_map_and_tpms_section(e),
                    _build_trends_section(e),
                ],
            },
            _build_diagnostics_view(e, entity_prefix),
        ],
    }

    if not storage_envelope:
        return config

    return {
        "version": 1,
        "minor_version": 1,
        "key": f"lovelace.{url_path}",
        "data": {
            "config": config,
        },
    }


__all__ = [
    "DEFAULT_ENTITY_PREFIX",
    "DEFAULT_TITLE",
    "DEFAULT_URL_PATH",
    "INTEGRATION_DOMAIN",
    "build_lovelace_dashboard",
]
