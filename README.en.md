<p align="center">
  <img src="docs/assets/social-preview.svg" alt="XPengMate — TeslaMate for XPeng EVs" width="100%"/>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <a href="https://github.com/comicchang/xpeng-mate/actions/workflows/ci.yml"><img src="https://github.com/comicchang/xpeng-mate/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="https://github.com/comicchang/xpeng-mate/actions/workflows/hacs.yml"><img src="https://github.com/comicchang/xpeng-mate/actions/workflows/hacs.yml/badge.svg" alt="HACS & hassfest"/></a>
  <a href="https://github.com/comicchang/xpeng-mate/releases"><img src="https://img.shields.io/github/v/release/comicchang/xpeng-mate?include_prereleases" alt="Release"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT"/></a>
  <img src="https://img.shields.io/badge/Python-3.9%2B-3776ab.svg" alt="Python 3.9+"/>
  <img src="https://img.shields.io/badge/Home%20Assistant-HACS-41bdf5.svg" alt="Home Assistant HACS"/>
</p>

# XPengMate

**TeslaMate for XPeng EVs** — a self-hosted telemetry collector, analytics engine, and Home Assistant integration for XPeng vehicles. It polls **your own** XPeng account on a schedule, stores normalized telemetry alongside raw JSON payloads in SQLite, derives trip/charging/vampire-drain/efficiency analytics, renders zero-dependency HTML reports, and ships with a ready-to-run **Docker Compose + Grafana** stack, **MQTT publishing/subscription**, and a **HACS-compatible Home Assistant integration**.

> **Unofficial open-source project** (MIT License). Not affiliated with or endorsed by XPeng Motors. Use strictly with vehicles and accounts you own.

Docs: [Core Library (zh)](docs/core.md) · [Architecture (zh)](docs/architecture.md) · [Agent Setup Prompt](docs/AGENT-SETUP-PROMPT.md) · [Deployment & Live Lessons (zh)](docs/DEPLOYMENT-LESSONS.md) · [Mobile Protocol Research](docs/research/README.md) · [Extract from APK/IPA](docs/research/extract-from-package.md) · [Extraction Scripts](scripts/extract/README.md) · [Mijia Bridge (zh)](docs/mijia-bridge.md) · [Device-Window Runbook (zh)](docs/DEVICE-WINDOW-RUNBOOK.md) · [Sanitization Policy (zh)](docs/SANITIZATION.md) · [Roadmap (zh)](ROADMAP.md) · [Changelog (zh)](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [NOTICE](NOTICE)

---

## Highlights

- **Local Telemetry Archive with `raw_json`**: Collects vehicle metadata, live snapshots (odometer, SoC, range, charging, locks, HVAC, lat/lon, TPMS tire pressures), trip backfills & track points, charging sessions/samples, and daily energy reports into SQLite so derived metrics can always be recomputed offline.
- **Built-In Lightweight Web Dashboard & Offline SVG Reports**:
  - `xpengmate serve` (and `docker compose --profile web`): zero-dependency read-only HTTP dashboard bound to `127.0.0.1:8080` by default (override via `XPENG_BIND_ADDR`), serving `/`, `/api/status`, and `/healthz`; pass `--redact` to omit VIN, license plate, and coordinates from `/api/status`.
  - `xpengmate html`: single-file air-gap HTML report with inline SVG charts (zero external CDN/fonts/scripts), including **4-corner tire pressure trends**, **charging power/SoC curves**, and an **offline SVG trip route map**.
- **One-Command Docker Compose + Grafana Stack**: Multi-stage `Dockerfile`, `docker-compose.yml`, **7 pre-built Grafana dashboards** (Overview, Drives, Charges, States & Tire Pressures, Vampire Drain, Battery Health & Monthly Mileage, Charging Stats & Cost), PostgreSQL datasource provisioning, and idempotent SQLite-to-PostgreSQL sync (`xpengmate sync-pg` / `scripts/grafana_pg_sync.py`).
- **Live Cloud Telemetry & TeslaMate-Grade Analytics**:
  - `xpengmate live-poll --loop`: fetches ephemeral TEE key pools on demand (`/biz/v5/secure/teeIndiv4App`), auto-rotates expiring tokens atomically (`0600`), polls live full-vehicle telemetry over TLS MQTT (`service_type=19`), adapts polling cadence (`60s` driving/charging ↔ `600–900s` idle), and automatically segments drives, charging sessions/curves, and geofence TOU electricity costs.
  - `xpengmate analytics` & `xpengmate ha-dashboard`: computes vampire drain (with sentry correlation), projected 100% range degradation, monthly mileage, and charging cost rollups, and exports a ready-to-use 23-entity Home Assistant Lovelace V2 cockpit dashboard.
- **Smart Collector Daemon (`daemon`)**:
  - `--auto-refresh`: rotates expired tokens via `TokenRefresher` / `decide_refresh_failure` and atomically persists `0600` JSON or Vault (keeps 90-day refresh tokens alive across transient network drops); **requires an injected refresh transport and fails closed when none is wired**.
  - `--sampler-interval`: Adaptive polling via `SamplingPolicy` (faster while charging, relaxed while idle, jittered per VIN).
  - `--geofence-file` & `--geofence-coord-system {wgs84,gcj02}`: Local geofence entry/exit evaluation with pure-stdlib GCJ-02 ↔ WGS84 conversion (`xpengmate geofence {list,add,remove}`).
  - `--prune-days`: Rolling retention cleanup for operational snapshots without touching trips, charging, or energy history.
  - `--mqtt-broker` / `--mqtt-alias`: Publish state, availability (LWT), and Home Assistant MQTT Discovery to your own broker.
  - `--mqtt-subscribe-topics`: Subscribe to telemetry topics on your own broker (with exponential reconnect backoff), merge state/tire pressure readings, and feed `msg_id` receipts into `CarLink`.
- **Zero-Key Self-Extraction Tooling & Encrypted Vault**:
  - **Methods & scripts only, zero vendor keys**: [`scripts/extract/`](scripts/extract/README.md) lets you inspect **your own** `.apk` / `.ipa` / device backups locally without shipping vendor signing/encryption keys in this repo.
  - **Unencrypted iOS backup extraction (`import-backup`)** — no jailbreak required.
  - Manual JSON / `.env` environment overrides (`XPENG_AUTH=manual`) and **AES-256-GCM Encrypted Vault** (`import-vault` / `vault-status`, external 32-byte master key).
- **Home Assistant Integration (HACS-ready, English & Simplified Chinese)**:
  - **`sqlite` read-only bridge**: Reads the latest vehicle snapshot and tire pressures directly from `xpengmate.db` with zero extra API calls.
  - **`offline` preview mode**: Local-only dry-run mode without opening network sockets.
  - **Explicit Control Surface + `ControlGate`**: 8 services (`find_vehicle`, `whistle`, `double_flash`, `open_trunk`, `close_trunk`, `start_vehicle`, `start_charging`, `stop_charging`) and `lock` / `climate` / `switch` entities protected by default-deny `ControlGate` (`XPENG_CONTROL_ENABLED` + `XPENG_CONTROL_ALLOW`) and value-direction receipt tracking (`CarLink`).
- **Zero-Dependency Core & Fail-Closed Discipline**: Pure Python 3.9+ stdlib core (`[crypto]`, `[mqtt]`, `[postgres]` are optional extras). Unverified units or provisional control routes are explicitly marked rather than guessed.

---

## Architecture & Engineering Profile

<p align="center">
  <img src="docs/assets/architecture-overview.svg" alt="XPengMate Layered Architecture" width="100%"/>
</p>

<p align="center">
  <img src="docs/assets/engineering-profile.svg" alt="XPengMate Engineering Profile" width="100%"/>
</p>

### Repository Layout

| Directory | Responsibility |
| --- | --- |
| `src/` | Zero-dependency Python 3.9+ core package `xpengmate` (signing, TEE authz, collectors, SQLite storage, stats, HTML reports, MQTT, `CarLink`/`ControlGate`, CLI) |
| `custom_components/` | HACS-ready Home Assistant integration `xpeng_mate` (`sqlite` read-only bridge, `offline` preview, `en`/`zh-Hans` translations, 8 control services & entities) |
| `homeassistant/` | Companion Home Assistant frontend themes (dual-mode `xpeng-cockpit` and optional NERV/CRT `xpeng-eva` theme) |
| `grafana/` | 7 pre-built Grafana dashboards (Overview, Drives, Charges, States, Vampire Drain, Battery Health, Charging Stats) + PostgreSQL datasource/dashboard provisioning |
| `scripts/` | Operational utilities: `grafana_pg_sync.py`, `redline_scan.py`, `device_window_prep.py`, and sanitized self-extraction tools ([`scripts/extract/`](scripts/extract/README.md)) |
| `docs/` | Architecture, core library reference, sanitization policy, device-window runbook, mobile protocol & extraction research ([`docs/research/`](docs/research/README.md)), and SVG visual assets (`docs/assets/`) |
| `tests/` | Offline unit suite, container packaging checks, repository hygiene & binary allowlist gate, Grafana SQL checks, and HA integration tests |
| `.github/` | CI workflows (Python 3.9 / 3.12 / HA harness / Redline / HACS + hassfest), GHCR Docker image & tag-triggered Release pipelines |

---

## Capability Matrix

| Capability | iOS | Android | Status Notes |
| --- | :---: | :---: | --- |
| Static config extraction from your own APK/IPA (`extract_from_package.py`) | ✅ | ✅ | Pure-stdlib read-only APK/DEX/IPA parser (detects FairPlay / packer stubs; zero bundled vendor keys) |
| Credential extraction: unencrypted local backup (`import-backup`) | ✅ | — | No jailbreak required; offline `Manifest.db` parsing exports plist & `tee_store/` |
| Credential extraction: device local storage (`parse_ios_creds` / `parse_mmkv`) | ✅ | ◐ | iOS plist decryption implemented; offline MMKV / `tee` scripts provided for Android, auto-loader pending device verification |
| Manual credentials (JSON / `.env`) & Encrypted Vault | ✅ | ✅ | Cross-platform; Vault requires `[crypto]` and an external 32-byte master key |
| Request signing (two-pass HMAC) & `XP-Authorization` | ✅ | ✅ | Core signing is stdlib-only; `XP-Authorization` requires `[crypto]` |
| Snapshots / trip tracks / charging curves / energy / TPMS trends | ✅ | ✅ | Full SQLite archive + offline SVG charts + built-in `serve` dashboard; uncalibrated units explicitly marked `unconfirmed` |
| Geofencing (GCJ-02 ↔ WGS84) & `geofence` CLI | ✅ | ✅ | Lat/lon columns in `vehicle_states`; `daemon --geofence-coord-system gcj02` ready out of the box |
| Grafana dashboards (4, incl. TPMS) + `sync-pg` | ✅ | ✅ | `xpengmate sync-pg` / `scripts/grafana_pg_sync.py` + Docker Compose `--profile grafana` |
| MQTT publishing + own-broker subscription (exp. backoff) | ✅ | ✅ | `daemon --mqtt-broker` / `--mqtt-subscribe-topics` (requires `[mqtt]`); OEM broker not yet verified |
| Home Assistant integration (HACS & hassfest green) | ✅ | ✅ | `sqlite` read-only bridge & `offline` preview; live control pending device-window verification |
| Token auto-refresh (`TokenRefresher`) & 3-step login (`LoginFlow`) | ◐ | ◐ | Library rotation logic, `daemon --auto-refresh`, `LoginFlow` state machine & `login` guide implemented; refresh transport must be injected (fail-closed otherwise) |

Legend: ✅ Implemented (code & offline tests complete) | ◐ Pipeline implemented, awaiting device verification or external transport | ❌ Not implemented / stub.

---

## Quick Start

### Option 1: Docker Compose (Recommended)

```bash
# 1. Create a private .env from .env.template in the repo root (gitignored & skipped by redline_scan while untracked)
cp .env.template .env
chmod 600 .env

# 2. Run the collector daemon
docker compose up -d
docker compose logs -f collector

# 3. Run the full stack with PostgreSQL + Grafana dashboards
docker compose --profile grafana up -d
# Open http://localhost:3000 (default admin / admin)

# 4. Optional built-in lightweight Web Dashboard (zero Grafana/Postgres; binds 127.0.0.1 by default, override via XPENG_BIND_ADDR)
docker compose --profile web up -d
# Open http://localhost:8080 (offline HTML dashboard + /api/status + /healthz)

# 5. Optional local Mosquitto broker for Home Assistant MQTT discovery
docker compose --profile mqtt up -d

# 6. Generate terminal summary or self-contained HTML report
docker compose run --rm collector xpengmate --db /data/xpengmate.db report
docker compose run --rm collector xpengmate --db /data/xpengmate.db html --out /data/xpengmate-report.html
```

### Option 2: CLI Installation (Python 3.9+)

```bash
uv tool install .                         # stdlib-only core
uv tool install '.[crypto]'               # + AES decryption, XP-Authorization, Vault
uv tool install '.[crypto,mqtt]'          # + MQTT publish/subscribe (paho-mqtt)
uv tool install '.[crypto,mqtt,postgres]' # + Grafana PostgreSQL sync (psycopg)
xpengmate --version
```

#### Extract Static Config & Credentials, Then Run

> This repository **never distributes** vendor signing/decryption keys, user tokens, or `adb`/`root`/jailbreak device-pulling scripts — it ships **pure local file parsers and input contracts only**. Prepare files from **your own** device or unencrypted Finder/iTunes backup yourself, or hand the full template in [docs/AGENT-SETUP-PROMPT.md](docs/AGENT-SETUP-PROMPT.md) to your own local AI coding agent so it **only generates a local extraction script** and never reads/echoes secrets into the model context (protecting against both API relay leakage and relay auto-redaction corrupting keys):
>
> ```text
> Help me prepare local XPengMate credentials for my own vehicle and account (adapt to my platform: iOS or Android):
> 1. Keep all secrets (tokens, refresh_token, app_secret, appgroup_key, MMKV keys, TEE keys, VIN, UID) strictly inside local scripts/tools — never read or print raw secrets into stdout or conversation context (avoids API relay leakage and relay auto-redaction corrupting credentials).
> 2. Only generate a local helper script to write my credentials into a 0600 `.env` (following `.env.template`, gitignored & skipped by `redline_scan.py` while untracked) or seal via `xpengmate import-vault`:
>    - iOS (`XPENG_PLATFORM='ios'`, `--scheme ios --client-type 2`): prefer unencrypted backup (`xpengmate import-backup`) or `scripts/extract/parse_ios_creds.py`.
>    - Android (`XPENG_PLATFORM='android'`, `XPENG_AUTH='manual'`, `--scheme android --client-type 1`): parse exported `shared_prefs` / `mmkv` / `tee` files with `scripts/extract/{parse_mmkv,extract_tee_mmkv}.py`.
>    - Static config (both): inspect my own `.ipa`/`.apk` via `scripts/extract/extract_from_package.py`.
> 3. Verify offline with `xpengmate --scheme <ios|android> --client-type <2|1> check` and `python3 scripts/redline_scan.py`.
> ```

```bash
# Step 0: Inspect your own APK/IPA/DEX and emit a local 0600 template (never commit)
python3 scripts/extract/extract_from_package.py /path/to/your-app.apk \
  --full --emit-env ~/.config/xpengmate/.env --emit-json ~/.config/xpengmate/credentials.json

# Option A: Extract personal session offline from an unencrypted local iOS Finder/iTunes backup
xpengmate import-backup /path/to/ios-backup-dir --staging ./xpengmate-extracted

# Option B: Validate credentials without hitting the network
xpengmate --credentials creds.json check

# Run a single collection pass (including 7 days of energy reports)
xpengmate --credentials creds.json --db xpengmate.db collect --energy-days 7

# Manage local 0600 geofences (auto-converts GCJ-02 to WGS84)
xpengmate geofence add --file fences.json --id home --name Home --lat 31.23 --lon 121.47 --coord-system gcj02

# Render a self-contained HTML report (or launch the built-in read-only Web Dashboard)
xpengmate --db xpengmate.db html --out xpengmate-report.html
xpengmate --db xpengmate.db serve --host 127.0.0.1 --port 8080
# Pass --redact to omit VIN, license plate, and coordinates from /api/status
xpengmate --db xpengmate.db serve --host 127.0.0.1 --port 8080 --redact

# Sync SQLite to PostgreSQL for Grafana dashboards (requires [postgres] extra)
XPENG_PG_DSN='postgresql://<user>:<pass>@<host>:5432/xpengmate' xpengmate --db xpengmate.db sync-pg
```

---

## CLI Command Reference (22 subcommands)

| Command | Purpose | Network | Writes DB |
| --- | --- | :---: | :---: |
| `vehicles` | List vehicles and upsert into `vehicles` | Yes | Yes |
| `state` | Collect one live snapshot per vehicle | Yes | Yes |
| `trips` | Backfill trips by window (`--since` / `--until` / `--details`) | Yes | Yes |
| `charging` | Collect the latest charging sessions per vehicle | Yes | Yes |
| `energy` | Fetch daily energy reports (`--days` / `--end-date`) | Yes | Yes |
| `collect` | Run one full cycle (state + charging + trips + optional energy) | Yes | Yes |
| `daemon` | Loop collection (`--interval`, `--sampler-interval`, `--auto-refresh`, `--geofence-file`, `--geofence-coord-system`, `--prune-days`, `--mqtt-*`) | Yes | Yes |
| `html` | Render a single-file offline HTML report (inline SVG: TPMS / charging curves / trip track) | No | No |
| `serve` | Launch the zero-dependency read-only Web Dashboard (`/`, `/api/status`, `/healthz`; defaults to `127.0.0.1:8080`; supports `--redact`) | No | No |
| `sync-pg` | Idempotently sync SQLite to PostgreSQL for Grafana (supports `--dry-run`) | No* | No |
| `geofence` | Manage local `0600` geofence JSON (`list` / `add` / `remove`; `--coord-system gcj02` auto-converts to WGS84) | No | No |
| `login` | Print the 3-step SMS + captcha login protocol guide & backup import recommendation | No | No |
| `report` | Print terminal JSON summary | No | No |
| `export` | Export `trips` / `charging` / `summary` as CSV or JSON | No | No |
| `prune` | Prune operational snapshots by retention (`--dry-run`; never deletes trips/charging/energy) | No | Yes |
| `endpoints` | Print the endpoint registry with provenance markers | No | No |
| `check` | Validate credentials and build signing headers offline (rejects placeholders, exit 1) | No | No |
| `dry-run` | Print redacted signed requests without sending network traffic | No | No |
| `doctor` | Environment & DB diagnostics (optional `--probe-network` for one live probe) | No* | No |
| `import-backup` | Extract credentials offline from an unencrypted iOS backup to `0700/0600` staging | No | No |
| `import-vault` | Seal a credentials file into an encrypted Vault profile | No | No |
| `vault-status` | Inspect Vault profile metadata (never prints secret values) | No | No |

Global flags (accepted before or after subcommands): `-c/--credentials`, `--db`, `--base-url`, `--scheme {ios,android}`, `--client-type`, `--app-id`, `--app-secret`, `--timeout`, `--json`, `--version`.

\* `sync-pg` connects only to your configured PostgreSQL DSN; `doctor` touches the network only with `--probe-network`.

---

## Home Assistant Integration (HACS)

Located at `custom_components/xpeng_mate/` (domain `xpeng_mate`) with **English (`en`)** and **Simplified Chinese (`zh-Hans`)** translations, compatible with HACS custom repositories.

### Installation

**Option A: HACS (Recommended)**
1. In Home Assistant, open **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/comicchang/xpeng-mate` as category **Integration**.
3. Install **XPengMate** and restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration** and search for **XPengMate**.

**Option B: Manual**
Copy `custom_components/xpeng_mate/` into your Home Assistant config directory's `custom_components/xpeng_mate/` and restart.

### Transport Modes

- **`sqlite` (recommended, read-only bridge)**: Point `db_path` to the `xpengmate.db` maintained by `xpengmate daemon` (optional `vin` filter). Reads live battery, range, charging, locks, HVAC, and tire pressures read-only without extra API calls or duplicating tokens in HA; all mutating control routes remain blocked (`sendable=False`).
- **`offline` (preview)**: Validates plaintext XML under `data_dir/shared_prefs/` without opening network sockets and returns redacted dry-run envelopes (entity values remain unknown).
- **MQTT Discovery (alternative)**: Use `xpengmate daemon --mqtt-broker ... --mqtt-alias ...` to publish telemetry and tire pressures via Home Assistant MQTT Discovery.

### Entities & Control Services (23 Entities + 8 Services)

- **Device tracker (1)**: Native `device_tracker` (`vehicle_tracker`) exposing WGS-84 coordinates for HA maps and `zone.home` automations, plus `gcj02_latitude` / `gcj02_longitude` attributes for zero-offset Amap deep links.
- **Sensors (12)**: `battery`, `range`, `odometer`, `cabin_temperature`, `charge_status`, `charge_power` (with voltage/current attributes), `charge_time_remaining`, `location`, plus 4 TPMS tire pressure sensors (FL / FR / RL / RR, raw values marked `unverified`).
- **Binary sensors (7)**: `is_locked`, `is_charging`, `is_plugged_in`, `trunk_open`, `doors_open`, `windows_open`, `sentry_mode`.
- **Control entities (3)**: `lock.door_lock`, `climate.air_conditioning` (16–32 °C, step 0.5), `switch.charging`.
- **Control services (8)**: `find_vehicle`, `whistle`, `double_flash`, `open_trunk`, `close_trunk`, `start_vehicle`, `start_charging`, `stop_charging`.
- **Companion Lovelace Dashboard & Themes**: Run `xpengmate ha-dashboard --out lovelace.xpeng-mate` (add `--with-eva-tab` or `--style eva` for the optional NERV CRT console) together with the bundled themes in `homeassistant/themes/` (`xpeng-cockpit` / `xpeng-cockpit-light` / `xpeng-eva`).

### Home Assistant Dashboard Previews (Redacted)

<table>
  <tr>
    <td align="center" width="50%">
      <strong>Default Cockpit (TeslaMate-style · <code>xpeng-cockpit</code>)</strong><br/>
      <img src="docs/assets/ha-overview-preview.png" alt="XPengMate Home Assistant default overview preview (redacted)" width="100%"/>
    </td>
    <td align="center" width="50%">
      <strong>Optional Theme (EVA / NERV CRT · <code>xpeng-eva</code>)</strong><br/>
      <img src="docs/assets/ha-eva-preview.png" alt="XPengMate Home Assistant optional EVA theme preview (redacted)" width="100%"/>
    </td>
  </tr>
</table>

> **Safety Gate (`ControlGate`)**: Every mutating command passes through `ControlGate` and is **denied by default**. Commands are dispatched only when `XPENG_CONTROL_ENABLED=1`, explicitly listed in `XPENG_CONTROL_ALLOW`, and paired with a device-verified transport. Receipt confirmation checks target value direction via `CarLink`. See [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md) for the verification procedure.

---

## Development & Verification

```bash
make check       # Core pytest suite + redline sanitization scanner
make check-mqtt  # MQTT tests with paho-mqtt
make test-ha     # Real Home Assistant harness integration tests
```

---

## Clean-Room Implementation & Security Compliance

- **Independent Clean-Room Interoperability Implementation**: All Python modules, Home Assistant integration code, and Grafana dashboards in this repository are **written independently from scratch** against documented protocol specifications. The repository contains **zero** vendor source code, decompiled snippets, proprietary binaries, certificates, or signing/decryption keys, and copies or links no code from TeslaMate (AGPL-3.0) or other third-party clients (see [NOTICE](NOTICE)).
- **Zero-Key & Zero-Bypass Policy**: This repository distributes no `app_secret`, decryption keys, user credentials, or `adb`/`root`/jailbreak device-pulling scripts, and includes zero DRM circumvention, unpacking, CAPTCHA/slider bypass, anti-fraud bypass, or head-unit exploit code. TLS certificate verification is always enforced and vehicle control remains fail-closed by default (`ControlGate`).
- **Local-First Privacy**: All telemetry stays on your own machine with zero cloud relay or third-party account hosting. Docker ports bind `127.0.0.1` by default, Vault/config files enforce `0600` permissions, and `python3 scripts/redline_scan.py` gates every PR for zero leaked credentials or PII.

## Acknowledgments

- **[dale0525/XPeng](https://github.com/dale0525/XPeng)**: An outstanding open-source XPeng mobile control client and protocol research repository. Special thanks to [@dale0525](https://github.com/dale0525) for inspiring the command registry, multi-state command receipt loop (`pending` / `success` / `failed` / `unconfirmed`), incremental status merge discipline, and protocol research referenced structurally in this project (independent Python implementation; see [NOTICE](NOTICE)).
- **[TeslaMate](https://github.com/teslamate-org/teslamate)**: Inspired the self-hosted local telemetry + analytics + Grafana product shape (no TeslaMate source code is copied or linked).

## Disclaimer & License

Released under the [MIT License](LICENSE). Provided **AS IS** without warranty of any kind. Never commit personal credentials, tokens, VINs, license plates, or location traces — run `python3 scripts/redline_scan.py` before opening a PR. See [NOTICE](NOTICE) for static-constant provenance and third-party attributions.

<!-- Nothing secret down here — no hidden free Supercharging vouchers, just a carefully built self-hosted telemetry stack. Feel free to leave a Star! -->
