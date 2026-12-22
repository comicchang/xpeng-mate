"""Home Assistant Lovelace Dashboard generator for XPengMate.

Modelled after TeslaMate's acclaimed default interface — telemetry-first,
button-free overview with contextual rows and zero visual noise:

1. ``overview`` (概览): Calm 2-column TeslaMate-style workspace with ZERO
   buttons on screen:
   - Left column: Live WGS-84 native map paired with a single crisp
     key-value Vehicle Summary card (header micro-icons for lock/plug/AC/
     sentry/ajar alerts, status with live state duration, range with
     projected 100% estimate, inline SoC progress bar, contextual charging &
     open-closure rows, cabin temperature, compact 4-wheel TPMS row, active
     HA Zone / Geo-Fence name with Amap GCJ-02 & OSM WGS-84 links, odometer,
     and last sync time).
   - Right column: 3 serene 24-hour trend cards (Battery SoC, Remaining
     Range, and Cabin Temperature) to spot vampire drain and charge curves.
2. ``controls`` (车控): Dedicated remote control view (climate, door lock,
   charging switch, charge power/ETA, and 6 confirmed quick commands).
3. ``diagnostics`` (诊断): Complete 23-entity live table, 24h multi-entity
   history graph, and Geo-Fence / Grafana / SQLite notes.

Pure standard library only; contains no secrets, private IP addresses, VINs,
user identifiers, or hard-coded coordinates.
"""

from __future__ import annotations

import json
from typing import Any

DEFAULT_TITLE = "小鹏汽车"
DEFAULT_URL_PATH = "xpeng-mate"
DEFAULT_ENTITY_PREFIX = "xpeng_vehicle"
DEFAULT_STYLE = "teslamate"
DEFAULT_THEME = "xpeng-cockpit"
EVA_THEME = "xpeng-eva"
VALID_STYLES = ("teslamate", "eva")
INTEGRATION_DOMAIN = "xpeng_mate"

_CARD_SURFACE_STYLE = (
    "ha-card {"
    " border-radius: 18px;"
    " color: var(--primary-text-color, #F1F5F9);"
    " background: var(--ha-card-background, var(--card-background-color, #121927));"
    " border: 1px solid var(--ha-card-border-color, rgba(148, 163, 184, 0.14));"
    " box-shadow: var(--ha-card-box-shadow, none);"
    "}"
)

_EVA_CARD_SURFACE_STYLE = (
    "ha-card {"
    " border-radius: 0 !important;"
    " color: #F4E8DC;"
    " border: 1px solid rgba(240, 135, 36, 0.58) !important;"
    " clip-path: polygon(0 0, calc(100% - 16px) 0, 100% 16px, 100% 100%, 16px 100%, 0 calc(100% - 16px));"
    " background:"
    "   linear-gradient(-135deg, rgba(240, 135, 36, 0.78) 12.8px, transparent 13.2px) top right / 22px 22px no-repeat,"
    "   linear-gradient(45deg, rgba(240, 135, 36, 0.78) 12.8px, transparent 13.2px) bottom left / 22px 22px no-repeat,"
    "   linear-gradient(90deg, #F08724 0, #F08724 3px, transparent 3px) 0 12px / 3px 22px no-repeat,"
    "   repeating-linear-gradient(0deg, rgba(240, 135, 36, 0.028) 0px, rgba(240, 135, 36, 0.028) 1px, transparent 1px, transparent 3px),"
    "   #0B0607 !important;"
    " box-shadow: inset 0 0 22px rgba(240, 135, 36, 0.07) !important;"
    "}"
)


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
    service: str,
    confirmation_text: str,
    accent: str = "disabled",
) -> dict[str, Any]:
    """Build a restrained quick-action button with mandatory confirmation."""
    return {
        "type": "custom:mushroom-template-card",
        "primary": name,
        "secondary": "",
        "icon": icon,
        "icon_color": accent,
        "layout": "horizontal",
        "fill_container": True,
        "tap_action": {
            "action": "perform-action",
            "perform_action": f"{INTEGRATION_DOMAIN}.{service}",
            "confirmation": {
                "text": confirmation_text,
            },
        },
        "card_mod": {
            "style": (
                "ha-card {"
                " border-radius: 16px;"
                " border: 1px solid var(--ha-card-border-color, rgba(148, 163, 184, 0.12));"
                " transition: border-color 0.15s ease;"
                "}"
                "ha-card:hover {"
                " border-color: rgba(0, 212, 170, 0.45);"
                "}"
            ),
        },
    }


def _build_teslamate_summary_card(e: dict[str, str], title: str) -> dict[str, Any]:
    """Build the TeslaMate-style clean key-value vehicle summary card.

    Design principles borrowed directly from TeslaMate's ``summary.html.heex``:
    - Zero buttons or control clutter; pure high-signal telemetry table.
    - Subtle header micro-icons (lock always shown; plug/charging/AC/sentry/
      open-closure icons appear ONLY when active or alerting).
    - Contextual rows: charging power/ETA only appear while plugged/charging;
      closure warning row only appears when a door, trunk, or window is open.
    - Live state duration (``last_changed``), projected 100% full range,
      HA Zone / Geo-Fence label, and inline Amap (GCJ-02) / OSM (WGS-84) links.
    """
    soc_id = e["battery_level"]
    range_id = e["remaining_range"]
    odo_id = e["odometer"]
    cabin_id = e["cabin_temperature"]
    power_id = e["charge_power"]
    eta_id = e["charge_time_remaining"]
    charge_status_id = e["charge_status"]
    charging_id = e["charging"]
    plugged_id = e["plugged_in"]
    lock_entity_id = e["door_lock"]
    lock_bin_id = e["lock_state"]
    doors_id = e["doors_open"]
    trunk_id = e["trunk_open"]
    windows_id = e["windows_open"]
    sentry_id = e["sentry_mode"]
    ac_id = e["air_conditioning"]
    tracker_id = e["vehicle_tracker"]
    loc_id = e["location"]
    fl_id = e["tire_pressure_fl"]
    fr_id = e["tire_pressure_fr"]
    rl_id = e["tire_pressure_rl"]
    rr_id = e["tire_pressure_rr"]

    safe_title_js = json.dumps(title, ensure_ascii=False)

    table_js = f"""[[[
      const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
      const fmtDuration = (iso) => {{
        if (!iso) return '';
        const ms = Date.now() - new Date(iso).getTime();
        if (!Number.isFinite(ms) || ms < 0) return '';
        const mins = Math.floor(ms / 60000);
        if (mins < 1) return '刚刚';
        if (mins < 60) return `${{mins}} 分钟`;
        const hrs = Math.floor(mins / 60);
        const remM = mins % 60;
        if (hrs < 24) return remM ? `${{hrs}} 小时 ${{remM}} 分` : `${{hrs}} 小时`;
        const days = Math.floor(hrs / 24);
        const remH = hrs % 24;
        return remH ? `${{days}} 天 ${{remH}} 小时` : `${{days}} 天`;
      }};
      const fmtClock = (iso) => {{
        if (!iso) return '未知';
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return '未知';
        const pad = (n) => String(n).padStart(2, '0');
        return `${{pad(d.getMonth() + 1)}}-${{pad(d.getDate())}} ${{pad(d.getHours())}}:${{pad(d.getMinutes())}}`;
      }};
      const fmtNum = (id, digits = 0) => {{
        const v = parseFloat(states[id]?.state);
        if (Number.isNaN(v)) return '--';
        return digits > 0 ? v.toFixed(digits) : (Number.isInteger(v) ? `${{v}}` : v.toFixed(1));
      }};

      const vehicleTitle = {safe_title_js};
      const lockEnt = states['{lock_entity_id}']?.state;
      const lockBin = states['{lock_bin_id}']?.state;
      const isLocked = lockEnt === 'locked' || (lockEnt !== 'unlocked' && lockBin === 'off');
      const isCharging = states['{charging_id}']?.state === 'on';
      const isPlugged = states['{plugged_id}']?.state === 'on';
      const acState = states['{ac_id}']?.state;
      const isAcOn = Boolean(acState && !['off', 'unavailable', 'unknown'].includes(acState));
      const isSentry = states['{sentry_id}']?.state === 'on';
      const doorsOpen = states['{doors_id}']?.state === 'on';
      const trunkOpen = states['{trunk_id}']?.state === 'on';
      const winOpen = states['{windows_id}']?.state === 'on';
      const openItems = [];
      if (doorsOpen) openItems.push('车门');
      if (trunkOpen) openItems.push('后备箱');
      if (winOpen) openItems.push('车窗');

      // Status & live duration (TeslaMate style)
      const chgObj = states['{charge_status_id}'];
      const rawStatus = (chgObj?.state || '').toLowerCase();
      let statusLabel = '驻车待命';
      let statusDot = '#94A3B8';
      if (isCharging || rawStatus === 'charging') {{
        statusLabel = '正在充电';
        statusDot = '#10B981';
      }} else if (rawStatus === 'completed' || rawStatus === 'full') {{
        statusLabel = '充电完成';
        statusDot = '#00D4AA';
      }} else if (isPlugged) {{
        statusLabel = '已插枪';
        statusDot = '#38BDF8';
      }} else if (rawStatus === 'driving') {{
        statusLabel = '行驶中';
        statusDot = '#00D4AA';
      }}
      const stateDur = fmtDuration(chgObj?.last_changed);
      const statusHtml = `
        <span style="display:inline-flex;align-items:center;gap:6px;">
          <span style="width:7px;height:7px;border-radius:50%;background:${{statusDot}};display:inline-block;"></span>
          <span>${{statusLabel}}</span>
          ${{stateDur ? `<span style="color:var(--secondary-text-color);font-weight:400;font-size:12px;">· 已持续 ${{stateDur}}</span>` : ''}}
        </span>
      `;

      // Battery & Range + projected 100% estimate
      const socRaw = parseFloat(states['{soc_id}']?.state);
      const socOk = !Number.isNaN(socRaw);
      const socClamped = socOk ? Math.max(0, Math.min(100, socRaw)) : 0;
      const socDisplay = socOk ? (Number.isInteger(socRaw) ? `${{socRaw}}%` : `${{socRaw.toFixed(0)}}%`) : '--';
      let barColor = '#00D4AA';
      if (isCharging) barColor = '#10B981';
      else if (socOk && socRaw < 20) barColor = '#EF4444';
      else if (socOk && socRaw < 35) barColor = '#F59E0B';

      const rngRaw = parseFloat(states['{range_id}']?.state);
      const rngOk = !Number.isNaN(rngRaw);
      const fullEst = (socOk && socRaw >= 10 && rngOk && rngRaw > 0)
        ? Math.round(rngRaw / (socRaw / 100))
        : null;
      const rangeHtml = rngOk
        ? `${{rngRaw.toFixed(1)}} km` + (fullEst ? `<span style="color:var(--secondary-text-color);font-weight:400;font-size:12px;margin-left:6px;">(满电约 ${{fullEst}} km)</span>` : '')
        : '--';

      const socHtml = `
        <span style="display:inline-flex;align-items:center;gap:10px;">
          <span style="display:inline-block;width:78px;height:6px;border-radius:999px;background:rgba(148,163,184,0.20);overflow:hidden;">
            <span style="display:block;width:${{socClamped}}%;height:100%;border-radius:999px;background:${{barColor}};"></span>
          </span>
          <span>${{socDisplay}}</span>
        </span>
      `;

      // Contextual charging row (only shown when plugged or charging)
      const pwrRaw = parseFloat(states['{power_id}']?.state);
      const etaRaw = parseFloat(states['{eta_id}']?.state);
      let chargeRow = '';
      if (isCharging || isPlugged || (!Number.isNaN(pwrRaw) && pwrRaw > 0)) {{
        const pwrText = !Number.isNaN(pwrRaw) ? `${{pwrRaw.toFixed(1)}} kW` : '已插枪';
        const etaText = (!Number.isNaN(etaRaw) && etaRaw > 0) ? ` · 预计 ${{Math.round(etaRaw)}} 分钟充满` : '';
        chargeRow = `
          <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 0;border-bottom:1px solid var(--divider-color, rgba(148,163,184,0.12));gap:12px;">
            <span style="color:var(--secondary-text-color);font-size:13px;">充电详情</span>
            <span style="color:#10B981;font-size:13.5px;font-weight:600;font-variant-numeric:tabular-nums;">${{pwrText}}${{etaText}}</span>
          </div>
        `;
      }}

      // Contextual open-closure alert row (only shown when something is open)
      const alertRow = openItems.length ? `
        <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 0;border-bottom:1px solid var(--divider-color, rgba(148,163,184,0.12));gap:12px;">
          <span style="color:var(--secondary-text-color);font-size:13px;">车身告警</span>
          <span style="color:#EF4444;font-size:13.5px;font-weight:600;">${{openItems.join(' / ')}}未关</span>
        </div>
      ` : '';

      // Cabin temperature
      const tempRaw = parseFloat(states['{cabin_id}']?.state);
      const tempHtml = (!Number.isNaN(tempRaw) ? `${{tempRaw.toFixed(1)}} °C` : '--')
        + (isAcOn ? `<span style="color:#38BDF8;font-weight:500;font-size:12px;margin-left:6px;">· 制冷中</span>` : '');

      // Compact 4-wheel TPMS row (unverified raw)
      const fl = fmtNum('{fl_id}');
      const fr = fmtNum('{fr_id}');
      const rl = fmtNum('{rl_id}');
      const rr = fmtNum('{rr_id}');
      const tpmsHtml = `
        <span style="font-variant-numeric:tabular-nums;">
          <span style="color:var(--secondary-text-color);font-size:11px;font-weight:400;margin-right:3px;">前</span>${{fl}}·${{fr}}
          <span style="color:var(--secondary-text-color);margin:0 6px;">/</span>
          <span style="color:var(--secondary-text-color);font-size:11px;font-weight:400;margin-right:3px;">后</span>${{rl}}·${{rr}}
        </span>
      `;

      // HA Zone / Geo-Fence + inline Amap (GCJ-02) & OSM (WGS-84) navigation links
      const tracker = states['{tracker_id}'];
      const trkState = tracker?.state;
      let zoneLabel = '未知';
      if (trkState === 'home') zoneLabel = '家';
      else if (trkState === 'not_home') zoneLabel = '围栏外';
      else if (trkState && !['unknown', 'unavailable'].includes(trkState)) zoneLabel = esc(trkState);

      const gcjLat = Number(tracker?.attributes?.gcj02_latitude);
      const gcjLon = Number(tracker?.attributes?.gcj02_longitude);
      const wgsLat = Number(tracker?.attributes?.latitude);
      const wgsLon = Number(tracker?.attributes?.longitude);
      const links = [];
      if (Number.isFinite(gcjLat) && Number.isFinite(gcjLon) && tracker?.attributes?.gcj02_latitude != null) {{
        links.push(`<a href="https://uri.amap.com/marker?position=${{gcjLon}},${{gcjLat}}&name=Vehicle" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()" style="color:#00D4AA;text-decoration:none;font-weight:500;">高德</a>`);
      }}
      if (Number.isFinite(wgsLat) && Number.isFinite(wgsLon) && tracker?.attributes?.latitude != null) {{
        links.push(`<a href="https://www.openstreetmap.org/?mlat=${{wgsLat}}&mlon=${{wgsLon}}#map=16/${{wgsLat}}/${{wgsLon}}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()" style="color:#38BDF8;text-decoration:none;font-weight:500;">OSM</a>`);
      }}
      const locHtml = `<span>${{zoneLabel}}</span>`
        + (links.length ? `<span style="color:var(--secondary-text-color);margin:0 6px;">·</span><span style="font-size:12.5px;">${{links.join(' / ')}}</span>` : '');

      // Odometer
      const odoRaw = parseFloat(states['{odo_id}']?.state);
      const odoHtml = !Number.isNaN(odoRaw) ? `${{Math.round(odoRaw).toLocaleString()}} km` : '--';

      // Last sync
      const syncIso = tracker?.attributes?.last_update || states['{loc_id}']?.last_updated;
      const syncClock = fmtClock(syncIso);
      const syncRel = fmtDuration(syncIso);
      const syncHtml = syncRel && syncRel !== '刚刚'
        ? `${{syncClock}} <span style="color:var(--secondary-text-color);font-weight:400;font-size:12px;">(${{syncRel}}前)</span>`
        : syncClock;

      // Header subtle conditional micro-icons (TeslaMate style)
      const microIcons = [
        `<ha-icon title="${{isLocked ? '已锁车' : '未锁车'}}" icon="${{isLocked ? 'mdi:lock' : 'mdi:lock-open-variant'}}" style="--mdc-icon-size:16px;color:${{isLocked ? 'var(--secondary-text-color)' : '#EF4444'}};"></ha-icon>`,
      ];
      if (isPlugged) microIcons.push(`<ha-icon title="已插枪" icon="mdi:ev-plug-type2" style="--mdc-icon-size:16px;color:#38BDF8;"></ha-icon>`);
      if (isCharging) microIcons.push(`<ha-icon title="充电中" icon="mdi:lightning-bolt" style="--mdc-icon-size:16px;color:#10B981;"></ha-icon>`);
      if (isAcOn) microIcons.push(`<ha-icon title="空调开启" icon="mdi:air-conditioner" style="--mdc-icon-size:16px;color:#38BDF8;"></ha-icon>`);
      if (isSentry) microIcons.push(`<ha-icon title="哨兵守护" icon="mdi:shield-car" style="--mdc-icon-size:16px;color:#38BDF8;"></ha-icon>`);
      if (openItems.length) microIcons.push(`<ha-icon title="门窗/后备箱未关" icon="mdi:car-door" style="--mdc-icon-size:16px;color:#EF4444;"></ha-icon>`);

      const row = (label, valueHtml, last = false) => `
        <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 0;${{last ? '' : 'border-bottom:1px solid var(--divider-color, rgba(148,163,184,0.12));'}}gap:12px;">
          <span style="color:var(--secondary-text-color);font-size:13px;white-space:nowrap;">${{label}}</span>
          <span style="color:var(--primary-text-color);font-size:13.5px;font-weight:600;font-variant-numeric:tabular-nums;text-align:right;">${{valueHtml}}</span>
        </div>
      `;

      return `
        <div style="width:100%;text-align:left;">
          <div style="display:flex;align-items:center;justify-content:space-between;padding-bottom:12px;margin-bottom:2px;border-bottom:1px solid var(--divider-color, rgba(148,163,184,0.16));">
            <div style="font-size:16px;font-weight:700;color:var(--primary-text-color);letter-spacing:0.2px;">${{esc(vehicleTitle)}}</div>
            <div style="display:inline-flex;align-items:center;gap:8px;">${{microIcons.join('')}}</div>
          </div>
          ${{row('状态', statusHtml)}}
          ${{row('剩余续航', rangeHtml)}}
          ${{row('剩余电量', socHtml)}}
          ${{chargeRow}}
          ${{alertRow}}
          ${{row('车内温度', tempHtml)}}
          ${{row('四轮胎压 (原始)', tpmsHtml)}}
          ${{row('地理围栏', locHtml)}}
          ${{row('总里程', odoHtml)}}
          ${{row('最近同步', syncHtml, true)}}
        </div>
      `;
    ]]]"""

    return {
        "type": "custom:button-card",
        "entity": soc_id,
        "triggers_update": [
            soc_id,
            range_id,
            odo_id,
            cabin_id,
            power_id,
            eta_id,
            charge_status_id,
            charging_id,
            plugged_id,
            lock_entity_id,
            lock_bin_id,
            doors_id,
            trunk_id,
            windows_id,
            sentry_id,
            ac_id,
            tracker_id,
            loc_id,
            fl_id,
            fr_id,
            rl_id,
            rr_id,
        ],
        "show_icon": False,
        "show_name": False,
        "show_state": False,
        "tap_action": {"action": "none"},
        "styles": {
            "card": [
                {"padding": "18px 22px 10px 22px"},
                {"border-radius": "18px"},
                {"cursor": "default"},
                {"background": "var(--ha-card-background, var(--card-background-color))"},
                {
                    "border": (
                        "1px solid var(--ha-card-border-color, "
                        "rgba(148, 163, 184, 0.12))"
                    )
                },
            ],
            "grid": [
                {"grid-template-areas": '"tbl"'},
                {"grid-template-columns": "1fr"},
            ],
            "custom_fields": {
                "tbl": [{"width": "100%"}],
            },
        },
        "custom_fields": {
            "tbl": table_js,
        },
    }


def _build_overview_left_section(e: dict[str, str], title: str) -> dict[str, Any]:
    """Left column of Overview: live Map + TeslaMate key-value summary card."""
    return {
        "type": "grid",
        "cards": [
            {
                "type": "map",
                "entities": [e["vehicle_tracker"]],
                "default_zoom": 15,
                "hours_to_show": 24,
                "aspect_ratio": "16:9",
                "dark_mode": True,
                "card_mod": {
                    "style": (
                        "ha-card {"
                        " border-radius: 18px;"
                        " overflow: hidden;"
                        " border: 1px solid var(--ha-card-border-color, rgba(148, 163, 184, 0.12));"
                        "}"
                    ),
                },
            },
            _build_teslamate_summary_card(e, title),
        ],
    }


def _build_overview_right_section(e: dict[str, str]) -> dict[str, Any]:
    """Right column of Overview: 3 serene TeslaMate-style 24h telemetry curves."""
    def _graph(
        *,
        name: str,
        icon: str,
        entity_id: str,
        color: str,
        height: int = 115,
    ) -> dict[str, Any]:
        return {
            "type": "custom:mini-graph-card",
            "name": name,
            "icon": icon,
            "height": height,
            "hours_to_show": 24,
            "points_per_hour": 4,
            "line_width": 2.2,
            "smoothing": True,
            "hour24": True,
            "entities": [
                {
                    "entity": entity_id,
                    "color": color,
                }
            ],
            "show": {
                "extrema": True,
                "average": False,
                "fill": "fade",
                "labels": False,
            },
            "card_mod": {"style": _CARD_SURFACE_STYLE},
        }

    return {
        "type": "grid",
        "cards": [
            _graph(
                name="电量 SoC (24h)",
                icon="mdi:battery-charging-medium",
                entity_id=e["battery_level"],
                color="#00D4AA",
                height=96,
            ),
            _graph(
                name="剩余续航 (24h)",
                icon="mdi:map-marker-distance",
                entity_id=e["remaining_range"],
                color="#38BDF8",
                height=96,
            ),
            _graph(
                name="座舱温度 (24h)",
                icon="mdi:thermometer",
                entity_id=e["cabin_temperature"],
                color="#F59E0B",
                height=88,
            ),
        ],
    }


def _build_controls_view(
    e: dict[str, str],
    *,
    theme: str | None = DEFAULT_THEME,
) -> dict[str, Any]:
    """Dedicated remote controls tab (keeps the Overview completely calm)."""
    view: dict[str, Any] = {
        "title": "车控",
        "path": "controls",
        "icon": "mdi:car-cog",
        "type": "sections",
        "max_columns": 2,
        "sections": [
            {
                "type": "grid",
                "cards": [
                    {
                        "type": "heading",
                        "heading": "座舱与充电",
                        "heading_style": "subtitle",
                        "icon": "mdi:air-conditioner",
                    },
                    {
                        "type": "custom:mushroom-climate-card",
                        "entity": e["air_conditioning"],
                        "name": "车载空调",
                        "show_temperature_control": True,
                        "hvac_modes": ["cool", "off"],
                        "collapsible_controls": False,
                        "card_mod": {"style": _CARD_SURFACE_STYLE},
                    },
                    {
                        "type": "grid",
                        "columns": 2,
                        "square": False,
                        "cards": [
                            {
                                "type": "custom:mushroom-lock-card",
                                "entity": e["door_lock"],
                                "name": "车门锁",
                                "card_mod": {"style": _CARD_SURFACE_STYLE},
                            },
                            {
                                "type": "tile",
                                "entity": e["charging_switch"],
                                "name": "充电开关",
                                "icon": "mdi:ev-station",
                                "color": "teal",
                                "card_mod": {"style": _CARD_SURFACE_STYLE},
                            },
                        ],
                    },
                    {
                        "type": "grid",
                        "columns": 2,
                        "square": False,
                        "cards": [
                            {
                                "type": "tile",
                                "entity": e["charge_power"],
                                "name": "充电功率",
                                "icon": "mdi:flash-outline",
                                "color": "cyan",
                                "card_mod": {"style": _CARD_SURFACE_STYLE},
                            },
                            {
                                "type": "tile",
                                "entity": e["charge_time_remaining"],
                                "name": "剩余充满",
                                "icon": "mdi:timer-outline",
                                "color": "cyan",
                                "card_mod": {"style": _CARD_SURFACE_STYLE},
                            },
                        ],
                    },
                ],
            },
            {
                "type": "grid",
                "cards": [
                    {
                        "type": "heading",
                        "heading": "远程指令（需二次确认）",
                        "heading_style": "subtitle",
                        "icon": "mdi:remote",
                    },
                    {
                        "type": "grid",
                        "columns": 2,
                        "square": False,
                        "cards": [
                            _quick_command_card(
                                name="寻车",
                                icon="mdi:car-connected",
                                service="find_vehicle",
                                confirmation_text="确认发送「寻车」指令？",
                                accent="teal",
                            ),
                            _quick_command_card(
                                name="鸣笛",
                                icon="mdi:bullhorn-outline",
                                service="whistle",
                                confirmation_text="确认发送「鸣笛」指令？",
                                accent="disabled",
                            ),
                            _quick_command_card(
                                name="双闪",
                                icon="mdi:car-light-high",
                                service="double_flash",
                                confirmation_text="确认发送「双闪」指令？",
                                accent="disabled",
                            ),
                            _quick_command_card(
                                name="开后备箱",
                                icon="mdi:car-back",
                                service="open_trunk",
                                confirmation_text="确认发送「开启后备箱」指令？",
                                accent="disabled",
                            ),
                            _quick_command_card(
                                name="关后备箱",
                                icon="mdi:car-hatchback",
                                service="close_trunk",
                                confirmation_text="确认发送「关闭后备箱」指令？",
                                accent="disabled",
                            ),
                            _quick_command_card(
                                name="启动车辆",
                                icon="mdi:power",
                                service="start_vehicle",
                                confirmation_text="确认发送「远程启动车辆」指令？",
                                accent="red",
                            ),
                        ],
                    },
                ],
            },
        ],
    }
    if theme:
        view["theme"] = theme
    return view


def _build_diagnostics_view(
    e: dict[str, str],
    entity_prefix: str,
    *,
    theme: str | None = DEFAULT_THEME,
) -> dict[str, Any]:
    all_rows = [
        {"entity": entity_id, "secondary_info": "last-updated"}
        for entity_id in e.values()
    ]
    notes_md = (
        "### XPengMate · TeslaMate 风格遥测说明\n\n"
        f"- **集成域**: `{INTEGRATION_DOMAIN}`（前缀 `{entity_prefix}`，共 {len(e)} 个实体）\n"
        "- **地理围栏 (Geo-Fences)**: 直接在 Home Assistant「设置 → 区域 (Zones)」添加家/公司等围栏，"
        "概览页「地理围栏」行会自动显示围栏名称。\n"
        "- **双坐标系**: `device_tracker` 使用 WGS-84 供 HA 原生地图与 OSM 零偏移定位，"
        "属性 `gcj02_latitude` / `gcj02_longitude` 保留 GCJ-02 供高德地图直达。\n"
        "- **深度分析**: 吸血鬼耗电（Vampire Drain）、电池衰减（Battery Health）、月度里程与分时电价充电成本"
        "可通过 `xpengmate analytics` 或配套 Grafana 仪表板查看。\n"
        "- **安全提示**: 四轮 TPMS 为 `unverified` 原始读数；全部远程车控指令均受 `ControlGate` 保护并带确认弹窗。"
    )

    view: dict[str, Any] = {
        "title": "诊断",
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
                        "heading_style": "subtitle",
                        "icon": "mdi:format-list-bulleted",
                    },
                    {
                        "type": "entities",
                        "title": f"XPengMate 实体清单 ({len(e)})",
                        "show_header_toggle": False,
                        "entities": all_rows,
                        "card_mod": {"style": _CARD_SURFACE_STYLE},
                    },
                ],
            },
            {
                "type": "grid",
                "cards": [
                    {
                        "type": "heading",
                        "heading": "24 小时综合曲线与说明",
                        "heading_style": "subtitle",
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
                        "card_mod": {"style": _CARD_SURFACE_STYLE},
                    },
                    {
                        "type": "markdown",
                        "content": notes_md,
                        "card_mod": {"style": _CARD_SURFACE_STYLE},
                    },
                ],
            },
        ],
    }
    if theme:
        view["theme"] = theme
    return view


def _build_eva_summary_card(e: dict[str, str], title: str) -> dict[str, Any]:
    """Build the Evangelion / NERV MAGI CRT vehicle telemetry console card.

    Visual system modelled after https://www.ff.bio/ui/evangelion:
    - True CRT near-black ``#060405`` / ``#0B0607`` with ``#F08724`` NERV amber,
      ``#5EE39B`` cel-mint nominal state, ``#E31C18`` vermilion emergency alert,
      and ``#4C96FF`` MAGI telemetry blue.
    - Sharp 0-2px geometry, top hazard stripe (amber normal / vermilion alert),
      20-segment CRT battery power bar, MAGI 3-cell sub-status matrix
      (``A.T. FIELD`` / ``UMBILICAL`` / ``ENTRY PLUG``), and concise monospace
      telemetry readout with zero button-wall clutter.
    """
    soc_id = e["battery_level"]
    range_id = e["remaining_range"]
    odo_id = e["odometer"]
    cabin_id = e["cabin_temperature"]
    power_id = e["charge_power"]
    eta_id = e["charge_time_remaining"]
    charge_status_id = e["charge_status"]
    charging_id = e["charging"]
    plugged_id = e["plugged_in"]
    lock_entity_id = e["door_lock"]
    lock_bin_id = e["lock_state"]
    doors_id = e["doors_open"]
    trunk_id = e["trunk_open"]
    windows_id = e["windows_open"]
    sentry_id = e["sentry_mode"]
    ac_id = e["air_conditioning"]
    tracker_id = e["vehicle_tracker"]
    loc_id = e["location"]
    fl_id = e["tire_pressure_fl"]
    fr_id = e["tire_pressure_fr"]
    rl_id = e["tire_pressure_rl"]
    rr_id = e["tire_pressure_rr"]

    safe_title_js = json.dumps(title, ensure_ascii=False)

    eva_js = f"""[[[
      const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
      const fmtDuration = (iso) => {{
        if (!iso) return '';
        const ms = Date.now() - new Date(iso).getTime();
        if (!Number.isFinite(ms) || ms < 0) return '';
        const mins = Math.floor(ms / 60000);
        if (mins < 1) return 'JUST NOW';
        if (mins < 60) return `${{String(mins).padStart(2, '0')}}M`;
        const hrs = Math.floor(mins / 60);
        const remM = mins % 60;
        if (hrs < 24) return `${{String(hrs).padStart(2, '0')}}H ${{String(remM).padStart(2, '0')}}M`;
        const days = Math.floor(hrs / 24);
        return `${{days}}D ${{hrs % 24}}H`;
      }};
      const fmtClock = (iso) => {{
        if (!iso) return '--:--';
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return '--:--';
        const pad = (n) => String(n).padStart(2, '0');
        return `${{pad(d.getMonth() + 1)}}-${{pad(d.getDate())}} ${{pad(d.getHours())}}:${{pad(d.getMinutes())}}`;
      }};
      const fmtNum = (id) => {{
        const v = parseFloat(states[id]?.state);
        return Number.isNaN(v) ? '--' : (Number.isInteger(v) ? `${{v}}` : v.toFixed(1));
      }};

      const vehicleTitle = {safe_title_js};
      const lockEnt = states['{lock_entity_id}']?.state;
      const lockBin = states['{lock_bin_id}']?.state;
      const isLocked = lockEnt === 'locked' || (lockEnt !== 'unlocked' && lockBin === 'off');
      const isCharging = states['{charging_id}']?.state === 'on';
      const isPlugged = states['{plugged_id}']?.state === 'on';
      const acState = states['{ac_id}']?.state;
      const isAcOn = Boolean(acState && !['off', 'unavailable', 'unknown'].includes(acState));
      const isSentry = states['{sentry_id}']?.state === 'on';
      const openItems = [];
      if (states['{doors_id}']?.state === 'on') openItems.push('车门');
      if (states['{trunk_id}']?.state === 'on') openItems.push('后备箱');
      if (states['{windows_id}']?.state === 'on') openItems.push('车窗');

      const socRaw = parseFloat(states['{soc_id}']?.state);
      const socOk = !Number.isNaN(socRaw);
      const socClamped = socOk ? Math.max(0, Math.min(100, socRaw)) : 0;
      const socText = socOk ? `${{Math.round(socRaw)}}` : '--';

      const rngRaw = parseFloat(states['{range_id}']?.state);
      const rngOk = !Number.isNaN(rngRaw);
      const fullEst = (socOk && socRaw >= 10 && rngOk && rngRaw > 0)
        ? Math.round(rngRaw / (socRaw / 100))
        : null;

      const isEmergency = (!isLocked) || openItems.length > 0 || (socOk && socRaw < 20);
      const isCaution = !isEmergency && socOk && socRaw < 35;

      const stripeColor = isEmergency ? '#E31C18' : '#F08724';
      const stampText = isEmergency ? 'EMERGENCY' : (isCharging ? 'EXTERNAL' : (isCaution ? 'CAUTION' : 'NORMAL'));
      const stampColor = isEmergency ? '#E31C18' : (isCharging ? '#5EE39B' : (isCaution ? '#F08724' : '#5EE39B'));
      const stampBg = isEmergency ? '#4A0700' : 'rgba(18, 9, 10, 0.9)';
      const stampGlow = isEmergency ? '0 0 12px rgba(227,28,24,0.55)' : '0 0 10px rgba(94,227,155,0.28)';

      // 20-segment CRT internal power bar
      const segCount = 20;
      const filledSegs = Math.round((socClamped / 100) * segCount);
      const activeSegColor = isCharging ? '#5EE39B' : (socOk && socRaw < 20 ? '#E31C18' : '#F08724');
      let segHtml = '';
      for (let i = 0; i < segCount; i++) {{
        const on = i < filledSegs;
        const bg = on ? activeSegColor : 'rgba(240,135,36,0.14)';
        const shadow = on ? `box-shadow:0 0 6px ${{activeSegColor}}66;` : '';
        segHtml += `<span style="flex:1;height:11px;background:${{bg}};${{shadow}}"></span>`;
      }}

      // MAGI 3-cell sub-status matrix
      const atText = !isLocked ? 'BREACH · 未锁' : (openItems.length ? 'OPEN · 未闭' : 'LOCKED · 已锁');
      const atColor = (!isLocked || openItems.length) ? '#E31C18' : '#5EE39B';
      const atBg = (!isLocked || openItems.length) ? '#4A0700' : '#12090A';

      const umbText = isCharging ? 'EXTERNAL · 充电中' : (isPlugged ? 'LINKED · 已插枪' : 'INTERNAL · 内部電源');
      const umbColor = isCharging ? '#5EE39B' : (isPlugged ? '#4C96FF' : '#F08724');

      const tempRaw = parseFloat(states['{cabin_id}']?.state);
      const tempText = !Number.isNaN(tempRaw) ? `${{tempRaw.toFixed(1)}} °C` : '-- °C';
      const plugText = isAcOn ? `${{tempText}} · COOL` : (isSentry ? `${{tempText}} · SENTRY` : tempText);
      const plugColor = (isAcOn || isSentry) ? '#4C96FF' : '#F4E8DC';

      // Status & live duration
      const chgObj = states['{charge_status_id}'];
      const rawStatus = (chgObj?.state || '').toLowerCase();
      let modeLabel = 'STANDBY // 驻车待命';
      if (isCharging || rawStatus === 'charging') modeLabel = 'CHARGING // 外部供电中';
      else if (rawStatus === 'completed' || rawStatus === 'full') modeLabel = 'COMPLETE // 充电完成';
      else if (isPlugged) modeLabel = 'PLUGGED // 电缆已接';
      else if (rawStatus === 'driving') modeLabel = 'ACTIVE // 行驶中';
      const dur = fmtDuration(chgObj?.last_changed);

      // Contextual charging & alert rows
      const pwrRaw = parseFloat(states['{power_id}']?.state);
      const etaRaw = parseFloat(states['{eta_id}']?.state);
      let chargeRow = '';
      if (isCharging || isPlugged || (!Number.isNaN(pwrRaw) && pwrRaw > 0)) {{
        const pwrStr = !Number.isNaN(pwrRaw) ? `${{pwrRaw.toFixed(1)}} kW` : 'CONNECTED';
        const etaStr = (!Number.isNaN(etaRaw) && etaRaw > 0) ? ` · ETA ${{Math.round(etaRaw)}}M` : '';
        chargeRow = `
          <div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid rgba(240,135,36,0.22);gap:10px;">
            <span style="color:rgba(244,232,220,0.62);font-size:11.5px;letter-spacing:0.6px;">POWER // 外部供給</span>
            <span style="color:#5EE39B;font-size:12.5px;font-weight:700;font-variant-numeric:tabular-nums;">${{pwrStr}}${{etaStr}}</span>
          </div>
        `;
      }}

      const alertRow = openItems.length ? `
        <div style="display:flex;justify-content:space-between;align-items:center;padding:8px 8px;margin:4px -8px;background:#4A0700;border:1px solid #E31C18;gap:10px;">
          <span style="color:#F4E8DC;font-size:11.5px;font-weight:700;letter-spacing:0.8px;">WARNING // 隔壁開放</span>
          <span style="color:#E31C18;font-size:12.5px;font-weight:700;">${{openItems.join(' / ')}}未关</span>
        </div>
      ` : '';

      // Geo-Fence + Amap/OSM tactical links
      const tracker = states['{tracker_id}'];
      const trkState = tracker?.state;
      let sectorLabel = 'UNKNOWN';
      if (trkState === 'home') sectorLabel = 'GEOFRONT · 家';
      else if (trkState === 'not_home') sectorLabel = 'SECTOR-OUT · 围栏外';
      else if (trkState && !['unknown', 'unavailable'].includes(trkState)) sectorLabel = esc(trkState);

      const gcjLat = Number(tracker?.attributes?.gcj02_latitude);
      const gcjLon = Number(tracker?.attributes?.gcj02_longitude);
      const wgsLat = Number(tracker?.attributes?.latitude);
      const wgsLon = Number(tracker?.attributes?.longitude);
      const navLinks = [];
      if (Number.isFinite(gcjLat) && Number.isFinite(gcjLon) && tracker?.attributes?.gcj02_latitude != null) {{
        navLinks.push(`<a href="https://uri.amap.com/marker?position=${{gcjLon}},${{gcjLat}}&name=Vehicle" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()" style="color:#F08724;text-decoration:none;font-weight:700;">[高德]</a>`);
      }}
      if (Number.isFinite(wgsLat) && Number.isFinite(wgsLon) && tracker?.attributes?.latitude != null) {{
        navLinks.push(`<a href="https://www.openstreetmap.org/?mlat=${{wgsLat}}&mlon=${{wgsLon}}#map=16/${{wgsLat}}/${{wgsLon}}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()" style="color:#4C96FF;text-decoration:none;font-weight:700;">[OSM]</a>`);
      }}

      const fl = fmtNum('{fl_id}');
      const fr = fmtNum('{fr_id}');
      const rl = fmtNum('{rl_id}');
      const rr = fmtNum('{rr_id}');
      const odoRaw = parseFloat(states['{odo_id}']?.state);
      const odoText = !Number.isNaN(odoRaw) ? `${{Math.round(odoRaw).toLocaleString()}} KM` : '-- KM';
      const syncIso = tracker?.attributes?.last_update || states['{loc_id}']?.last_updated;
      const syncText = `${{fmtClock(syncIso)}}${{fmtDuration(syncIso) ? ' · ' + fmtDuration(syncIso) : ''}}`;

      const kv = (k, v, last = false) => `
        <div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;${{last ? '' : 'border-bottom:1px solid rgba(240,135,36,0.22);'}}gap:10px;">
          <span style="color:rgba(244,232,220,0.62);font-size:11.5px;letter-spacing:0.5px;white-space:nowrap;">${{k}}</span>
          <span style="color:#F4E8DC;font-size:12.5px;font-weight:600;font-variant-numeric:tabular-nums;text-align:right;">${{v}}</span>
        </div>
      `;

      return `
        <div style="width:100%;text-align:left;font-family:'SF Mono','JetBrains Mono','Hiragino Mincho ProN',ui-monospace,monospace;">
          <div style="height:4px;margin:0 0 12px 0;background:repeating-linear-gradient(-45deg,${{stripeColor}} 0px,${{stripeColor}} 6px,#060405 6px,#060405 12px);opacity:0.88;"></div>
          <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding-bottom:12px;border-bottom:1px solid rgba(240,135,36,0.45);">
            <div>
              <div style="font-size:10px;letter-spacing:1.4px;color:#F08724;font-weight:700;">NERV // MAGI-01 MELCHIOR</div>
              <div style="font-size:17px;font-weight:800;color:#F4E8DC;letter-spacing:0.6px;margin-top:2px;font-family:'Hiragino Mincho ProN','Songti SC',serif;">${{esc(vehicleTitle)}} · 車両監視</div>
            </div>
            <span style="padding:3px 10px;border:1.5px solid ${{stampColor}};background:${{stampBg}};color:${{stampColor}};font-size:11px;font-weight:800;letter-spacing:1.2px;box-shadow:${{stampGlow}};clip-path:polygon(0 0,calc(100% - 7px) 0,100% 7px,100% 100%,7px 100%,0 calc(100% - 7px));white-space:nowrap;">${{stampText}}</span>
          </div>

          <div style="padding:14px 0 12px 0;border-bottom:1px solid rgba(240,135,36,0.28);">
            <div style="display:flex;justify-content:space-between;align-items:flex-end;gap:12px;margin-bottom:10px;">
              <div>
                <div style="font-size:10px;letter-spacing:1px;color:rgba(244,232,220,0.62);">INTERNAL POWER // 残余電力</div>
                <div style="display:flex;align-items:baseline;gap:4px;margin-top:2px;">
                  <span style="font-size:40px;font-weight:800;line-height:1;color:#F08724;text-shadow:0 0 12px rgba(240,135,36,0.42);font-variant-numeric:tabular-nums;">${{socText}}</span>
                  <span style="font-size:15px;font-weight:700;color:#F08724;">%</span>
                </div>
              </div>
              <div style="text-align:right;">
                <div style="font-size:10px;letter-spacing:1px;color:rgba(244,232,220,0.62);">RANGE // 航続距離</div>
                <div style="display:flex;align-items:baseline;justify-content:flex-end;gap:4px;margin-top:2px;">
                  <span style="font-size:30px;font-weight:700;line-height:1;color:#F4E8DC;font-variant-numeric:tabular-nums;">${{rngOk ? rngRaw.toFixed(1) : '--'}}</span>
                  <span style="font-size:12px;color:rgba(244,232,220,0.62);">KM</span>
                </div>
                ${{fullEst ? `<div style="font-size:10px;color:rgba(244,232,220,0.52);margin-top:2px;">MAX EST. ${{fullEst}} KM</div>` : ''}}
              </div>
            </div>
            <div style="display:flex;gap:3px;width:100%;">${{segHtml}}</div>
          </div>

          <div style="display:grid;grid-template-columns:repeat(3, minmax(0, 1fr));gap:6px;padding:12px 0;border-bottom:1px solid rgba(240,135,36,0.28);">
            <div style="background:${{atBg}};border:1px solid rgba(240,135,36,0.36);padding:7px 8px;clip-path:polygon(0 0,calc(100% - 8px) 0,100% 8px,100% 100%,0 100%);">
              <div style="font-size:9.5px;letter-spacing:0.8px;color:rgba(244,232,220,0.56);">A.T. FIELD</div>
              <div style="font-size:11.5px;font-weight:700;color:${{atColor}};margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{atText}}</div>
            </div>
            <div style="background:#12090A;border:1px solid rgba(240,135,36,0.36);padding:7px 8px;clip-path:polygon(0 0,calc(100% - 8px) 0,100% 8px,100% 100%,0 100%);">
              <div style="font-size:9.5px;letter-spacing:0.8px;color:rgba(244,232,220,0.56);">UMBILICAL</div>
              <div style="font-size:11.5px;font-weight:700;color:${{umbColor}};margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{umbText}}</div>
            </div>
            <div style="background:#12090A;border:1px solid rgba(240,135,36,0.36);padding:7px 8px;clip-path:polygon(0 0,calc(100% - 8px) 0,100% 8px,100% 100%,0 100%);">
              <div style="font-size:9.5px;letter-spacing:0.8px;color:rgba(244,232,220,0.56);">ENTRY PLUG</div>
              <div style="font-size:11.5px;font-weight:700;color:${{plugColor}};margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{plugText}}</div>
            </div>
          </div>

          <div style="padding-top:4px;">
            ${{kv('STATUS // 状態', modeLabel + (dur ? ` · ${{dur}}` : ''))}}
            ${{chargeRow}}
            ${{alertRow}}
            ${{kv('TPMS // 接地圧', `F ${{fl}}·${{fr}} / R ${{rl}}·${{rr}}`)}}
            ${{kv('SECTOR // 囲欄', sectorLabel + (navLinks.length ? ' ' + navLinks.join(' ') : ''))}}
            ${{kv('ODO // 総走行', odoText)}}
            ${{kv('SYNC // 同期', syncText, true)}}
          </div>
        </div>
      `;
    ]]]"""

    return {
        "type": "custom:button-card",
        "entity": soc_id,
        "triggers_update": [
            soc_id,
            range_id,
            odo_id,
            cabin_id,
            power_id,
            eta_id,
            charge_status_id,
            charging_id,
            plugged_id,
            lock_entity_id,
            lock_bin_id,
            doors_id,
            trunk_id,
            windows_id,
            sentry_id,
            ac_id,
            tracker_id,
            loc_id,
            fl_id,
            fr_id,
            rl_id,
            rr_id,
        ],
        "show_icon": False,
        "show_name": False,
        "show_state": False,
        "tap_action": {"action": "none"},
        "styles": {
            "card": [
                {"padding": "16px 20px 12px 20px"},
                {"border-radius": "0px"},
                {"cursor": "default"},
                {"border": "1px solid rgba(240, 135, 36, 0.58)"},
                {
                    "clip-path": (
                        "polygon(0 0, calc(100% - 16px) 0, 100% 16px, "
                        "100% 100%, 16px 100%, 0 calc(100% - 16px))"
                    )
                },
                {
                    "background": (
                        "linear-gradient(-135deg, rgba(240, 135, 36, 0.78) 12.8px, transparent 13.2px) top right / 22px 22px no-repeat, "
                        "linear-gradient(45deg, rgba(240, 135, 36, 0.78) 12.8px, transparent 13.2px) bottom left / 22px 22px no-repeat, "
                        "repeating-linear-gradient(0deg, rgba(240, 135, 36, 0.028) 0px, rgba(240, 135, 36, 0.028) 1px, transparent 1px, transparent 3px), "
                        "#0B0607"
                    )
                },
                {"box-shadow": "inset 0 0 22px rgba(240, 135, 36, 0.07)"},
                {"overflow": "hidden"},
            ],
            "grid": [
                {"grid-template-areas": '"eva"'},
                {"grid-template-columns": "1fr"},
            ],
            "custom_fields": {
                "eva": [{"width": "100%"}],
            },
        },
        "custom_fields": {
            "eva": eva_js,
        },
    }


def _build_eva_overview_view(
    e: dict[str, str],
    title: str,
    *,
    path: str = "eva",
    view_title: str = "EVA",
    theme: str | None = EVA_THEME,
) -> dict[str, Any]:
    """Build the Evangelion / NERV MAGI CRT tactical overview view."""
    def _eva_graph(
        *,
        name: str,
        icon: str,
        entity_id: str,
        color: str,
        height: int = 118,
    ) -> dict[str, Any]:
        return {
            "type": "custom:mini-graph-card",
            "name": name,
            "icon": icon,
            "height": height,
            "hours_to_show": 24,
            "points_per_hour": 4,
            "line_width": 2.0,
            "smoothing": False,
            "hour24": True,
            "entities": [
                {
                    "entity": entity_id,
                    "color": color,
                }
            ],
            "show": {
                "extrema": True,
                "average": False,
                "fill": "fade",
                "labels": False,
            },
            "card_mod": {"style": _EVA_CARD_SURFACE_STYLE},
        }

    view: dict[str, Any] = {
        "title": view_title,
        "path": path,
        "icon": "mdi:hexagon-outline",
        "type": "sections",
        "max_columns": 2,
        "sections": [
            {
                "type": "grid",
                "cards": [
                    {
                        "type": "map",
                        "entities": [e["vehicle_tracker"]],
                        "default_zoom": 15,
                        "hours_to_show": 24,
                        "aspect_ratio": "16:9",
                        "dark_mode": True,
                        "card_mod": {
                            "style": (
                                "ha-card {"
                                " position: relative;"
                                " border-radius: 0 !important;"
                                " overflow: hidden;"
                                " background: #0B0607;"
                                " border: 1px solid rgba(240, 135, 36, 0.58) !important;"
                                " clip-path: polygon(0 0, calc(100% - 16px) 0, 100% 16px, 100% 100%, 16px 100%, 0 calc(100% - 16px));"
                                "}"
                                "ha-card::before {"
                                " content: 'GEOFRONT // TAC-MAP';"
                                " position: absolute;"
                                " top: 10px;"
                                " left: 48px;"
                                " z-index: 5;"
                                " padding: 2px 8px;"
                                " background: rgba(6, 4, 5, 0.82);"
                                " border: 1px solid rgba(240, 135, 36, 0.58);"
                                " color: #F08724;"
                                " font: 700 10px/1.4 'SF Mono', ui-monospace, monospace;"
                                " letter-spacing: 1.2px;"
                                " pointer-events: none;"
                                "}"
                                "ha-card::after {"
                                " content: '';"
                                " position: absolute;"
                                " inset: 0;"
                                " z-index: 5;"
                                " pointer-events: none;"
                                " background:"
                                "   linear-gradient(-135deg, rgba(240, 135, 36, 0.84) 12.8px, transparent 13.2px) top right / 22px 22px no-repeat,"
                                "   linear-gradient(45deg, rgba(240, 135, 36, 0.84) 12.8px, transparent 13.2px) bottom left / 22px 22px no-repeat;"
                                "}"
                            ),
                        },
                    },
                    _build_eva_summary_card(e, title),
                ],
            },
            {
                "type": "grid",
                "cards": [
                    _eva_graph(
                        name="INTERNAL POWER // 24H SOC",
                        icon="mdi:battery-charging-medium",
                        entity_id=e["battery_level"],
                        color="#F08724",
                        height=96,
                    ),
                    _eva_graph(
                        name="OPERATIONAL RANGE // 24H KM",
                        icon="mdi:map-marker-distance",
                        entity_id=e["remaining_range"],
                        color="#4C96FF",
                        height=96,
                    ),
                    _eva_graph(
                        name="ENTRY PLUG TEMP // 24H °C",
                        icon="mdi:thermometer",
                        entity_id=e["cabin_temperature"],
                        color="#5EE39B",
                        height=88,
                    ),
                ],
            },
        ],
    }
    if theme:
        view["theme"] = theme
    return view


def build_lovelace_dashboard(
    *,
    title: str = DEFAULT_TITLE,
    url_path: str = DEFAULT_URL_PATH,
    entity_prefix: str = DEFAULT_ENTITY_PREFIX,
    style: str = DEFAULT_STYLE,
    theme: str | None = None,
    include_eva_view: bool = False,
    storage_envelope: bool = True,
) -> dict[str, Any]:
    """Build the XPengMate Lovelace dashboard configuration.

    Parameters
    ----------
    title:
        Dashboard display title shown in the Home Assistant UI.
    url_path:
        Lovelace dashboard URL path; used as ``lovelace.{url_path}`` in the
        storage envelope key.
    entity_prefix:
        Prefix binding all 23 XPengMate entity IDs (default ``xpeng_vehicle``).
    style:
        Visual preset: ``"teslamate"`` (default calm automotive layout) or
        ``"eva"`` (Evangelion / NERV MAGI CRT console inspired by
        ``https://www.ff.bio/ui/evangelion``).
    theme:
        Optional Home Assistant view theme name. Defaults to ``xpeng-cockpit``
        for ``style="teslamate"`` and ``xpeng-eva`` for ``style="eva"``.
        Pass ``""`` to inherit the user's global HA theme.
    include_eva_view:
        When ``True`` with ``style="teslamate"``, appends an optional ``EVA``
        tab (using ``xpeng-eva`` theme) for one-click switching between the
        calm default overview and the NERV MAGI CRT console.
    storage_envelope:
        When ``True``, wrap the config in Home Assistant's ``.storage/lovelace.*``
        envelope (``version``, ``minor_version``, ``key``, ``data.config``).
        When ``False``, return the raw Lovelace config dict.
    """
    resolved_style = style.strip().lower()
    if resolved_style not in VALID_STYLES:
        raise ValueError(
            f"unsupported style {style!r}; expected one of {VALID_STYLES}"
        )

    e = _entities(entity_prefix)
    if theme is None:
        resolved_theme: str | None = (
            EVA_THEME if resolved_style == "eva" else DEFAULT_THEME
        )
    else:
        stripped = theme.strip()
        resolved_theme = stripped if stripped else None

    if resolved_style == "eva":
        primary_view = _build_eva_overview_view(
            e,
            title,
            path="overview",
            view_title="MAGI // 概览",
            theme=resolved_theme,
        )
    else:
        primary_view = {
            "title": "概览",
            "path": "overview",
            "icon": "mdi:car-electric",
            "type": "sections",
            "max_columns": 2,
            "sections": [
                _build_overview_left_section(e, title),
                _build_overview_right_section(e),
            ],
        }
        if resolved_theme:
            primary_view["theme"] = resolved_theme

    views: list[dict[str, Any]] = [
        primary_view,
        _build_controls_view(e, theme=resolved_theme),
        _build_diagnostics_view(e, entity_prefix, theme=resolved_theme),
    ]

    if include_eva_view and resolved_style != "eva":
        views.append(
            _build_eva_overview_view(
                e,
                title,
                path="eva",
                view_title="EVA",
                theme=EVA_THEME,
            )
        )

    config: dict[str, Any] = {
        "title": title,
        "views": views,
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
    "DEFAULT_STYLE",
    "DEFAULT_THEME",
    "DEFAULT_TITLE",
    "DEFAULT_URL_PATH",
    "EVA_THEME",
    "INTEGRATION_DOMAIN",
    "VALID_STYLES",
    "build_lovelace_dashboard",
]
