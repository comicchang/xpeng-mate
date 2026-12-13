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

Docs: [Core Library (zh)](docs/core.md) · [Architecture (zh)](docs/architecture.md) · [Mobile Protocol Research](docs/research/README.md) · [Extract from APK/IPA](docs/research/extract-from-package.md) · [Extraction Scripts](scripts/extract/README.md) · [Mijia Bridge (zh)](docs/mijia-bridge.md) · [Device-Window Runbook (zh)](docs/DEVICE-WINDOW-RUNBOOK.md) · [Sanitization Policy (zh)](docs/SANITIZATION.md) · [Roadmap (zh)](ROADMAP.md) · [Changelog (zh)](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [NOTICE](NOTICE)

---

## Highlights

- **Local Telemetry Archive with `raw_json`**: Collects vehicle metadata, live snapshots (odometer, SoC, range, charging, locks, HVAC, lat/lon, TPMS tire pressures), trip backfills & track points, charging sessions/samples, and daily energy reports into SQLite so derived metrics can always be recomputed offline.
- **Built-In Lightweight Web Dashboard & Offline SVG Reports**:
  - `xpengmate serve` (and `docker compose --profile web`): zero-dependency read-only HTTP dashboard serving `/`, `/api/status`, and `/healthz` (`127.0.0.1:8080` by default).
  - `xpengmate html`: single-file air-gap HTML report with inline SVG charts (zero external CDN/fonts/scripts), including **4-corner tire pressure trends**, **charging power/SoC curves**, and an **offline SVG trip route map**.
- **One-Command Docker Compose + Grafana Stack**: Multi-stage `Dockerfile`, `docker-compose.yml`, 4 pre-built Grafana dashboards (Overview, Drives, Charges, States & Tire Pressures), PostgreSQL datasource provisioning, and idempotent SQLite-to-PostgreSQL sync (`xpengmate sync-pg` / `scripts/grafana_pg_sync.py`).
- **Smart Collector Daemon (`daemon`)**:
  - `--auto-refresh`: rotates expired tokens via `TokenRefresher` / `decide_refresh_failure` and atomically persists `0600` JSON or Vault (keeps 90-day refresh tokens alive across transient network drops).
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
| `grafana/` | 4 pre-built Grafana dashboards (Overview, Drives, Charges, States) + PostgreSQL datasource/dashboard provisioning |
| `scripts/` | Operational utilities: `grafana_pg_sync.py`, `redline_scan.py`, `device_window_prep.py`, and sanitized self-extraction tools ([`scripts/extract/`](scripts/extract/README.md)) |
| `docs/` | Architecture, core library reference, sanitization policy, device-window runbook, mobile protocol & extraction research ([`docs/research/`](docs/research/README.md)), and SVG visual assets (`docs/assets/`) |
| `tests/` | Offline unit suite, container packaging checks, repository hygiene & binary allowlist gate, Grafana SQL checks, and HA integration tests |
| `.github/` | CI workflows (Python 3.9 / 3.12 / HA harness / Redline / HACS + hassfest), GHCR Docker image & tag-triggered Release pipelines |

---

## Quick Start

### Option 1: Docker Compose (Recommended)

```bash
# 1. Create a private .env from the template and fill in your credentials
cp .env.example .env
chmod 600 .env

# 2. Run the collector daemon
docker compose up -d
docker compose logs -f collector

# 3. Run the full stack with PostgreSQL + Grafana dashboards
docker compose --profile grafana up -d
# Open http://localhost:3000 (default admin / admin)

# 4. Optional built-in lightweight Web Dashboard (zero Grafana/Postgres)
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

> This repository **never distributes** vendor signing/decryption keys or user tokens — it provides **methods and scripts only**. Extract static parameters from **your own** `.apk` / `.ipa` and your own device backup locally:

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

# Sync SQLite to PostgreSQL for Grafana dashboards (requires [postgres] extra)
XPENG_PG_DSN='postgresql://<user>:<pass>@<host>:5432/xpengmate' xpengmate --db xpengmate.db sync-pg
```

---

## Home Assistant Setup (HACS)

1. In Home Assistant, open **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/comicchang/xpeng-mate` as category **Integration**.
3. Install **XPengMate** and restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration** and search for **XPengMate**.
5. Choose **`sqlite`** transport and point `db_path` to your `xpengmate.db` for live read-only telemetry (or use `xpengmate daemon --mqtt-broker ...` for MQTT Discovery).

---

## Development & Verification

```bash
make check       # Core pytest suite + redline sanitization scanner
make check-mqtt  # MQTT tests with paho-mqtt
make test-ha     # Real Home Assistant harness integration tests
```

---

## Acknowledgments

- **[dale0525/XPeng](https://github.com/dale0525/XPeng)**: An outstanding open-source XPeng mobile control client and protocol research repository. Special thanks to [@dale0525](https://github.com/dale0525) for inspiring the command registry, multi-state command receipt loop (`pending` / `success` / `failed` / `unconfirmed`), incremental status merge discipline, and protocol research referenced structurally in this project (independent Python implementation; see [NOTICE](NOTICE)).
- **[TeslaMate](https://github.com/teslamate-org/teslamate)**: Inspired the self-hosted local telemetry + analytics + Grafana product shape (no TeslaMate source code is copied or linked).

## Disclaimer & License

Released under the [MIT License](LICENSE). Provided **AS IS** without warranty of any kind. Never commit personal credentials, tokens, VINs, license plates, or location traces — run `python3 scripts/redline_scan.py` before opening a PR. See [NOTICE](NOTICE) for static-constant provenance and third-party attributions.

<!-- Nothing secret down here — no hidden free Supercharging vouchers, just a carefully built self-hosted telemetry stack. Feel free to leave a Star! -->
