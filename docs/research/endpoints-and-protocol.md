# HTTP & MQTT Endpoint Taxonomy and Protocol Notes

Structured overview of the mobile client's cloud telemetry surface as modeled
in [`src/xpengmate/http.py`](../../src/xpengmate/http.py),
[`src/xpengmate/car_commands.py`](../../src/xpengmate/car_commands.py), and
[`src/xpengmate/auth/refresh.py`](../../src/xpengmate/auth/refresh.py).

## 1. Production Origin

- Production API gateway: `https://apigw.dm.xiaopeng.com` (public hostname in
  `src/xpengmate/constants.py`; override with `XPENG_BASE_URL` for local mock
  servers or testing).

## 2. Endpoint Families

| Domain | Representative Paths | Mode in `xpeng-mate` |
|---|---|---|
| Session & Token Refresh | `/sso/app/v3/token/refresh`, SMS login 3-step flow (`auth/login.py`) | Implemented (`TokenRefresher`, `LoginFlow`) |
| Vehicle Inventory & State | Vehicle list, heartbeat (`/sp-vowner-mapp/p/api/vehicle/v1/heartbeat`), latest state | Read-only collector (`collect`, `daemon`) |
| Trips & Track History | Trip list, trip summary, drive sections, track points | Read-only collector + backfill cursor |
| Charging Telemetry | Latest charging record, session samples | Read-only collector |
| Remote Climate & Control (HTTP) | `/sp-vowner-mapp/p/api/ac/*`, `/sp-vowner-mapp/p/api/charge/*`, lock/unlock/trunk/window/whistle | **Fail-closed** (`ControlGate`, opt-in only) |
| Remote Telemetry & Control (MQTT) | Subscribe push (`mqtt_sub.py`), extended MQTT command specs (`car_commands.EXTENDED_MQTT_COMMANDS`) | Subscribe supported; commands fail-closed |

> **Verification Honesty**: Static path recovery proves a route exists in a
> client build, **not** that a given server response shape or unit is pinned.
> Every unverified physical unit (e.g. tire pressure raw scale, energy/range
> scaling) is preserved raw in SQLite alongside `raw_json` and labeled
> `unconfirmed` (`UNKNOWN_UNIT`) until verified against live telemetry.

## 3. Envelope Status Codes

The API wraps payloads in a JSON envelope (`{"code": <int>, "msg": ..., "data": ...}`):

| Code | Meaning | `xpeng-mate` Handling |
|---|---|---|
| `200` | Success | Parse `data` payload |
| `12001101` | Ambiguous gateway rejection (`lack header` / `invalid XP-Client` vs. expired token) | Excluded from `http.AUTH_FAILURE_CODES`; header-phase messages raise `ProtocolError`, `token`+`expired` is a candidate `NotAuthenticatedError` signal (`[unverified]`), and all other `12001101` replies raise `BusinessCodeError` |
| `12010101` | Token expired (needs refresh) | Triggers `TokenRefresher` when `daemon --auto-refresh` is enabled |
| `12040101` | Login requires slider verification challenge | Handled by `LoginFlow.finish_with_slider` (`CODE_NEED_SLIDER`) |
| `12040106` | Slider ticket rejected / expired | Handled by `LoginFlow` (`CODE_SLIDER_FAILED`) |
| `12001402` | SMS verification code invalid | Handled by `LoginFlow` (`CODE_SMS_INVALID`) |

## 4. Coordinate System Note (GCJ-02 vs WGS-84)

- Mainland China vehicle GPS coordinates returned by the mobile cloud API are
  typically encoded in **GCJ-02** (Mars coordinates), whereas Grafana GeoMap,
  Home Assistant `device_tracker`, and standard GPX tools expect **WGS-84**.
- [`src/xpengmate/geofence.py`](../../src/xpengmate/geofence.py) provides
  pure-stdlib `gcj02_to_wgs84` / `wgs84_to_gcj02` conversion and
  `daemon --geofence-coord-system {gcj02,wgs84}` so geofence matching works
  accurately regardless of which datum your stored fences use.
