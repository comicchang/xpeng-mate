<p align="center">
  <img src="docs/assets/social-preview.svg" alt="XPengMate — 小鹏版 TeslaMate" width="100%"/>
</p>

<p align="center">
  <strong>简体中文</strong> · <a href="README.en.md">English</a>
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

**小鹏版 TeslaMate** —— 面向小鹏（XPeng）车主的自托管遥测采集、数据分析与智能家居集成平台。周期性采集**你本人账号**的车辆数据，保留原始 JSON 写入本地 SQLite，派生行程、里程、充电曲线、驻车耗电与能耗趋势统计，一键生成零外部依赖 HTML 报表，并支持 **Docker Compose + Grafana 仪表盘**、**MQTT 状态发布/订阅** 以及 **Home Assistant 集成**（支持本地 SQLite 只读桥接与离线预览）。

> **非官方开源项目**（MIT License），与小鹏汽车无任何隶属、授权或背书关系。仅限用于你本人拥有的车辆与账号，详见[免责声明](#免责声明)。

文档导航：[核心库说明](docs/core.md) · [系统架构](docs/architecture.md) · [Agent 配置提示词模板](docs/AGENT-SETUP-PROMPT.md) · [实测与部署经验教训](docs/DEPLOYMENT-LESSONS.md) · [移动端协议研究](docs/research/README.md) · [从 APK/IPA 自提取](docs/research/extract-from-package.md) · [自提取脚本](scripts/extract/README.md) · [米家/小爱桥接](docs/mijia-bridge.md) · [设备窗口操作单](docs/DEVICE-WINDOW-RUNBOOK.md) · [脱敏与红线政策](docs/SANITIZATION.md) · [路线图](ROADMAP.md) · [变更日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [NOTICE](NOTICE)

---

## 核心特性

- **全量车况采集与 `raw_json` 留存**：覆盖车辆列表、实时快照（里程、SoC、续航、充电、门锁、空调、经纬度、四轮胎压）、行程回补与轨迹点、充电会话/采样点及按日能耗报告；SQLite 幂等写入并保留原始 JSON，派生统计随时可离线重算。
- **内置轻量 Web 看板 & TeslaMate 级纯离线 SVG 报表**：
  - `xpengmate serve`（及 `docker compose --profile web`）：零第三方依赖只读 Web 看板，默认仅绑定 `127.0.0.1:8080`（可通过 `XPENG_BIND_ADDR` 调整），提供 `/`（实时离线 HTML 报表）、`/api/status`（只读 JSON 状态）与 `/healthz`；支持 `xpengmate serve --redact` 隐藏 `/api/status` 中的 VIN / 车牌 / 坐标。
  - `xpengmate html`：单文件自包含内联 SVG 报表（零脚本/零外链），涵盖里程、SoC、能耗分桶、驻车耗电、**四轮胎压多曲线趋势**、**充电功率/SoC 采样曲线**及**最近行程等比离线 SVG 轨迹图**。
- **一键 Docker Compose + Grafana 全栈**：内置多阶段 `Dockerfile`、`docker-compose.yml`、Grafana **7 份**预置仪表盘（概览 / 行程与能耗 / 充电 / 状态与胎压 / 驻车掉电 Vampire Drain / 电池健康与月度里程 / 充电统计与成本）、PostgreSQL 自动数据源配置与 `xpengmate sync-pg`（及 `scripts/grafana_pg_sync.py`）幂等同步。
- **智能守护进程（`daemon`）**：
  - `--auto-refresh`：遇 token 过期错误按 `TokenRefresher` / `decide_refresh_failure` 轮换凭据并原子写回 `0600` JSON 或 Vault（瞬时断网保活，不误删 90 天刷新令牌）；**需注入刷新传输层，未注入时保持 fail-closed**。
  - `--sampler-interval`：接入 `SamplingPolicy` 自适应采样（充电缩短间隔、空闲拉长间隔、带抖动与相位错开）。
  - `--geofence-file` & `--geofence-coord-system {wgs84,gcj02}`：本地地理围栏进出事件计算（内置纯标准库 GCJ-02 ↔ WGS84 坐标转换，坐标不出本机），配套 `xpengmate geofence {list,add,remove}` 管理 `0600` 围栏文件。
  - `--prune-days`：每轮自动按保留期清理运行期快照（行程/充电/能耗永久保留）。
  - `--mqtt-broker` / `--mqtt-alias`：可选发布状态、可用性（LWT）与 Home Assistant MQTT Discovery 到自有 broker。
  - `--mqtt-subscribe-topics`：可选订阅自有 broker 推送（接入 `mqtt_reconnect` 指数退避），解析状态/胎压（`tire_fl/fr/rl/rr`，单位 `unverified`）落库合并，并把含 `msg_id` 的回执喂给 `CarLink`。
- **零内置厂商密钥 + 自提取脚本 + 加密 Vault**：本仓库**不分发**任何厂商签名密钥或用户令牌，提供 [`scripts/extract/`](scripts/extract/README.md) 工具集让用户直接从**自己的 APK / IPA / 设备备份**提取所需配置；支持**未加密 iOS 备份离线抽取（`import-backup`，免越狱）**、越狱 iOS App Group plist 解密、手动 JSON / `.env`，以及 AES-256-GCM 外部主密钥加密 **Vault**（`import-vault` / `vault-status`）。
- **Home Assistant 集成（支持 HACS）**：位于 `custom_components/xpeng_mate/`，提供中英双语界面：
  - **`sqlite` 本地只读桥接模式**：直接只读读取 `xpengmate.db` 最新车况与四轮胎压，零额外网络调用，让 HA 实体即时显示真实采集数据。
  - **`offline` 离线预览模式**：仅做本地配置校验，返回脱敏 dry-run 预览。
  - **显式控车面 + `ControlGate` 安全闸门**：8 个控车服务（寻车、鸣笛、双闪、开关后备箱、远程启动、启停充电）与 `lock` / `climate` / `switch` 实体方法，前置 `ControlGate`（`XPENG_CONTROL_ENABLED` + `XPENG_CONTROL_ALLOW` 默认停发）及 `CarLink` 值方向回执确认。
- **零第三方核心 + fail-closed 纪律**：核心库仅用 Python ≥ 3.9 标准库（`[crypto]` / `[mqtt]` / `[postgres]` 均为按需可选扩展）；未真机确认的量程/单位与路由全部显式标注 `unconfirmed` / `unverified`，绝不静默伪造数据。

---

## 系统架构与工程画像

<p align="center">
  <img src="docs/assets/architecture-overview.svg" alt="XPengMate 分层架构图" width="100%"/>
</p>

<p align="center">
  <img src="docs/assets/engineering-profile.svg" alt="XPengMate 工程画像与质量门禁" width="100%"/>
</p>

### 仓库目录结构

| 目录 | 职责 |
| --- | --- |
| `src/` | 零第三方依赖核心库 `xpengmate`（签名、信封、采集、SQLite 存储、统计、HTML 报表、MQTT、控车回执/闸门与 CLI） |
| `custom_components/` | HACS 兼容 Home Assistant 集成 `xpeng_mate`（`sqlite` 只读桥接、`offline` 预览、中英双语翻译、8 个控车服务与实体） |
| `homeassistant/` | 配套 Home Assistant 前端主题（双模 `xpeng-cockpit` 与可选 NERV/CRT `xpeng-eva` 主题） |
| `grafana/` | 7 份预置 Grafana 仪表盘 JSON（概览 / 行程与能耗 / 充电 / 状态与胎压 / 驻车掉电 / 电池健康 / 充电统计）与自动数据源/面板 provisioning 配置 |
| `scripts/` | 工程脚本：`grafana_pg_sync.py`、`redline_scan.py`、`device_window_prep.py` 及脱敏自提取脚本（[`scripts/extract/`](scripts/extract/README.md)） |
| `docs/` | 架构说明、核心库文档、脱敏政策、设备窗口操作单、移动端协议与自提取研究（[`docs/research/`](docs/research/README.md)）及矢量资产（`docs/assets/`） |
| `tests/` | 离线核心测试、容器打包校验、仓库卫生与二进制白名单门禁、Grafana SQL 对齐校验与 HA 行为测试 |
| `.github/` | CI 门禁（Py3.9 / Py3.12 / HA harness / Redline / HACS + hassfest）、GHCR 镜像与 Tag 自动 Release 流水线 |

---

## 能力矩阵

| 能力 | iOS | Android | 状态说明 |
| --- | :---: | :---: | --- |
| 从自有安装包静态提取配置（`extract_from_package.py`） | ✅ | ✅ | 纯标准库只读解析 APK/DEX/IPA（自动识别 FairPlay/加壳存根，零内置厂商密钥） |
| 凭据提取：未加密本地备份（`import-backup`） | ✅ | — | 免越狱，离线解析 `Manifest.db` 导出 plist 与 `tee_store/` |
| 凭据提取：自有设备本地存储（`parse_ios_creds` / `parse_mmkv`） | ✅ | ◐ | iOS plist 解密已闭环；Android 提供离线 MMKV / `tee` 解析脚本，内置自动加载器待真机闭合 |
| 手动凭据（JSON / `.env`）与加密 Vault | ✅ | ✅ | 跨平台通用；Vault 需 `[crypto]` 与外部 32 字节主密钥 |
| 请求签名（两趟 HMAC）与 `XP-Authorization` | ✅ | ✅ | 核心签名纯标准库；`XP-Authorization` 需 `[crypto]` |
| 车况快照 / 行程轨迹 / 充电曲线 / 能耗 / 胎压趋势 | ✅ | ✅ | 完整落库 + 离线 SVG 图表 + 内置 `serve` Web 看板；未校准量程显式标 `unconfirmed` |
| 地理围栏（GCJ-02 ↔ WGS84）与 `geofence` CLI | ✅ | ✅ | `vehicle_states` 支持经纬度列，`daemon --geofence-coord-system gcj02` 开箱可用 |
| Grafana 仪表盘（4 盘，含胎压）+ `sync-pg` 同步 | ✅ | ✅ | `xpengmate sync-pg` / `scripts/grafana_pg_sync.py` + Docker Compose `--profile grafana` |
| MQTT 状态发布 + 自有 Broker 订阅（指数退避） | ✅ | ✅ | `daemon --mqtt-broker` / `--mqtt-subscribe-topics`（需 `[mqtt]`）；车厂 broker 未取证 |
| Home Assistant 集成（HACS & hassfest 10/10 全绿） | ✅ | ✅ | 支持 `sqlite` 只读桥接实时展示与 `offline` 预览；真发控车待设备窗口核定 |
| 令牌自动刷新（`TokenRefresher`）与三步登录（`LoginFlow`） | ◐ | ◐ | 库级刷新轮换、`daemon --auto-refresh`、`LoginFlow` 状态机与 `login` 指引已实现，实网传输契约待真机标定 |

图例：✅ 已实现（代码与离线测试闭环）｜ ◐ 链路已实现，依赖真机标定或外部凭据 ｜ ❌ 未实现/占位。

---

## 快速开始

### 方式一：Docker Compose 一键自托管（推荐）

像 TeslaMate 一样在 NAS / 服务器 / 树莓派上长期运行：

```bash
# 1. 复制环境变量模板并收紧权限，直接填入仓库根 .env（已被 .gitignore 忽略且未追踪时跳过红线扫描）
cp .env.template .env
chmod 600 .env

# 2. 仅启动核心采集守护进程（写入命名卷中的 SQLite）
docker compose up -d
docker compose logs -f collector

# 3. 启动完整采集 + PostgreSQL + 自动同步 + Grafana 4 份仪表盘
docker compose --profile grafana up -d
# 浏览器打开 http://localhost:3000（默认账号密码 admin / admin，可通过 .env 覆盖）

# 4. 启动内置零依赖轻量 Web 看板（无需 Postgres / Grafana；默认仅绑定 127.0.0.1，可通过 XPENG_BIND_ADDR 调整）
docker compose --profile web up -d
# 浏览器打开 http://localhost:8080（提供离线 HTML 报表、/api/status 与 /healthz）

# 5. 如需本地 MQTT Broker（对接 Home Assistant MQTT Discovery）
docker compose --profile mqtt up -d

# 6. 随时生成终端汇总或自包含 HTML 报表
docker compose run --rm collector xpengmate --db /data/xpengmate.db report
docker compose run --rm collector xpengmate --db /data/xpengmate.db html --out /data/xpengmate-report.html
```

### 方式二：命令行安装（Python 3.9+）

推荐使用 `uv` 或 `pipx` 安装命令行工具 `xpengmate`：

```bash
uv tool install .                         # 仅标准库（签名 / 报表 / 导出 / 离线检查）
uv tool install '.[crypto]'               # 推荐：增加 AES 解密 + XP-Authorization + Vault
uv tool install '.[crypto,mqtt]'          # 增加 daemon MQTT 发布/订阅（paho-mqtt）
uv tool install '.[crypto,mqtt,postgres]' # 增加 Grafana PostgreSQL 同步（psycopg）
# 或 pipx install '.[crypto]'

xpengmate --version
```

### 1. 准备配置与凭据

> **原则：本仓库不分发任何厂商签名密钥（`app_secret`）或用户令牌**，而是提供离线自提取工具，让你从**自己手里的 APK / IPA 安装包**与**自己的设备备份**里生成本地 `0600` 配置。

**Step 0：从你自己的 APK / IPA 提取静态配置参数（域名 / `app_id` / 候选 `app_secret`）**：

```bash
# 只读检查你本地的 APK / IPA / DEX（默认脱敏；自动识别 FairPlay 加密或加壳存根）
python3 scripts/extract/extract_from_package.py /path/to/your-app.apk --json
python3 scripts/extract/extract_from_package.py /path/to/your-app.ipa --json

# 可选：直接生成本机 0600 模板（切勿提交进 Git），详见 docs/research/extract-from-package.md
python3 scripts/extract/extract_from_package.py /path/to/your-app.apk \
  --full --emit-env ~/.config/xpengmate/.env --emit-json ~/.config/xpengmate/credentials.json
```

**Step 1：导入你本人的登录会话（任选一种）**：

**A. 未加密 iOS 备份离线导入（免越狱，推荐）**：
使用 Finder / iTunes 做一次本机**未加密** iPhone 备份，然后离线提取（不触网、不打印凭据值）：

```bash
xpengmate import-backup /path/to/ios-backup-dir --staging ./xpengmate-extracted
# 产物默认 0700/0600，可直接封存到加密 Vault，用完删除暂存目录
```

**B. 使用你自己的 AI Agent 协助生成本地提取脚本（推荐，免手工拼装）**：
本仓库不分发针对手机的 `adb`/`root` 或越狱拉取脚本——请自行准备本人设备的备份或本地文件，也可直接复制完整模板 [docs/AGENT-SETUP-PROMPT.md](docs/AGENT-SETUP-PROMPT.md) 发给你自己的本地 AI Agent（Claude Code / Codex / Antigravity / OpenCode 等）。
> **铁律：所有密钥与凭据只准通过本地脚本/工具在磁盘上直接提取与写入，不得由大模型读取进上下文**——一方面避免经由第三方 API 中转站造成凭据泄露，另一方面避免部分中转站自动对密钥/token 脱敏打码导致写入的凭据损坏不可用。

```text
请帮我为自托管的 XPengMate 准备我本人账号的本地凭据配置（自动适配我当前的 iOS 或 Android 设备与文件）：
1. 所有密钥、token、refresh_token、app_secret、appgroup_key、MMKV 密钥、TEE 密钥、VIN 与 UID 只准由本地脚本/工具直接读取和写盘，严禁让大模型读取明文或打印到终端/对话上下文（防止中转站泄密或中转站自动脱敏导致密钥损坏不可用）。
2. 只生成一个本地提取/转换脚本，按 `.env.template` 格式写入 0600 权限的仓库根目录 `.env`（已被 `.gitignore` 忽略且未追踪时跳过红线扫描）或封存进 `xpengmate import-vault`：
   - iOS（`XPENG_PLATFORM='ios'`，`--scheme ios --client-type 2`）：优先用免越狱未加密备份 `xpengmate import-backup`，或用 `scripts/extract/parse_ios_creds.py` 解析本地 App Group plist；
   - Android（`XPENG_PLATFORM='android'`、`XPENG_AUTH='manual'`，`--scheme android --client-type 1`）：用 `scripts/extract/{parse_mmkv,extract_tee_mmkv}.py` 解析我本地导出的 `shared_prefs` / `mmkv` / `tee` 文件并填入 `.env`。
   - 静态参数（双端）：可用 `scripts/extract/extract_from_package.py` 只读解析自有 `.ipa`/`.apk`。
3. 写入后加载 `.env`，按对应平台运行 `xpengmate --scheme <ios|android> --client-type <2|1> check` 与 `python3 scripts/redline_scan.py` 做离线脱敏校验，确认签名就绪且 0 violations。
```

完整提示词与单次只读探针步骤见 [docs/AGENT-SETUP-PROMPT.md](docs/AGENT-SETUP-PROMPT.md)，本地文件格式细节见 [docs/research/credential-storage-and-pipeline.md](docs/research/credential-storage-and-pipeline.md)。

**C. 手动 `.env` / JSON / 已导出的本地 `.plist`**：

```bash
cp .env.template .env && chmod 600 .env
# 编辑仓库根目录 .env 填入凭据后导入当前 shell（或直接传入 0600 credentials.json / cookie.plist）
set -a; . ./.env; set +a
xpengmate check
```

**D. 加密 Vault（推荐长期托管）**：

```bash
# 生成 32 字节主密钥，放在 Vault 目录之外单独保管
openssl rand -hex 32 > <path/to/vault.key> && chmod 600 <path/to/vault.key>
export XPENG_VAULT_KEY_FILE='<path/to/vault.key>' XPENG_VAULT_DIR='<path/to/vault-dir>'

xpengmate --credentials <path/to/creds.json> import-vault --profile default
xpengmate vault-status
XPENG_AUTH=vault xpengmate check
```

### 2. 采集、守护与报表

```bash
# 首次完整采集（含最近 7 天能耗）
xpengmate --credentials creds.json --db xpengmate.db collect --energy-days 7

# 长期守护运行（可选：自适应采样、自动清理 90 天前快照、MQTT 推送至 Home Assistant）
XPENG_MQTT_PASS='<broker-password>' xpengmate --credentials creds.json --db xpengmate.db daemon \
  --interval 300 \
  --sampler-interval 300 \
  --prune-days 90 \
  --mqtt-broker <broker-host> \
  --mqtt-alias my-xpeng \
  --mqtt-username <user> \
  --mqtt-password-env XPENG_MQTT_PASS

# 生成报表、启动内置 Web 看板与导出
xpengmate --db xpengmate.db report
xpengmate --db xpengmate.db html --out xpengmate-report.html
xpengmate --db xpengmate.db serve --host 127.0.0.1 --port 8080
# 如需在共享环境隐藏 /api/status 中的 VIN、车牌与坐标，可加 --redact
xpengmate --db xpengmate.db serve --host 127.0.0.1 --port 8080 --redact
xpengmate --db xpengmate.db export --dataset trips --format csv

# 同步到 PostgreSQL 供 Grafana 查询（需 [postgres] 扩展）
XPENG_PG_DSN='postgresql://<user>:<pass>@<host>:5432/xpengmate' \
  xpengmate --db xpengmate.db sync-pg
```

---

## 凭据获取方式

`XPENG_AUTH` 指定策略（`device_file | manual | vault | login`）；未设置时按文件类型自动嗅探（`.plist` → `device_file`，其他 → `manual`）。优先级：`--app-id/--app-secret` > `XPENG_*` 环境变量 > 凭据文件（特例：TEE 密钥池自带的 `teeId` 优先级最高）。

| 策略 | 状态 | 说明 |
| --- | :---: | --- |
| `scripts/extract/extract_from_package.py` | ✅ | 从用户自有 `.apk` / `.ipa` / `.dex` 静态提取域名、端点与候选配置，生成 `0600` 本地模板 |
| `import-backup` + `DeviceFileSource`（iOS） | ✅ | 离线解析未加密 iOS 备份或越狱导出的 App Group plist 与 `tee_store/` |
| `vault`（`xpengmate.vault`） | ✅ | AES-256-GCM 封存完整凭据（含 TEE 密钥池），外部主密钥，原子写 `0600` |
| `ManualSource`（JSON / `.env`） | ✅ | 任意平台手动提供从自有安装包与设备提取的字段 |
| `TokenRefresher`（`daemon --auto-refresh`） | ◐ | 刷新轮换状态机与瞬时故障保活已实现并接入 `daemon`；需注入刷新传输层（未注入时保持 fail-closed），注入后自动写回 `0600` JSON/Vault |
| `LoginFlow`（`xpengmate login`） | ◐ | 三步短信 + 滑块状态机与 CLI 指引已实现；非交互 CLI 不自动过滑块，缺驱动时保持 fail-closed |
| `AndroidDeviceFileSource` | ◐ | 仅提供纯本地文件解析脚本 `scripts/extract/{parse_mmkv,extract_tee_mmkv}.py`（不提供设备拉取脚本，由用户自行准备文件或借 AI Agent 生成本地脚本）；自动加载器占位（退出码 2） |

---

## 命令速查（25 个子命令）

| 命令 | 用途 | 联网 | 写库 |
| --- | --- | :---: | :---: |
| `live-poll` | 现取 TEE 密钥池 + 自动续期 + 云端 TLS MQTT (`st=19`) 实时采集（支持 `--loop` 自适应采样、自动行程切分、自动充电会话与峰谷电价） | 是 | 是 |
| `analytics` | 计算 TeslaMate 级高阶统计（驻车掉电与哨兵关联、电池满电等效续航衰减、月度里程、充电电费汇总） | 否 | 否 |
| `ha-dashboard` | 一键生成 Home Assistant Lovelace V2 驾驶舱 JSON（含原生地图组件、零偏移高德导航与全 23 实体视图） | 否 | 否 |
| `vehicles` | 列出车辆并写入 `vehicles` 表 | 是 | 是 |
| `state` | 每车采集一次实时快照 | 是 | 是 |
| `trips` | 按时间窗回补行程（`--since` / `--until` / `--details`） | 是 | 是 |
| `charging` | 采集每车最新充电记录 | 是 | 是 |
| `energy` | 拉取按日能耗报告（`--days` / `--end-date`） | 是 | 是 |
| `collect` | 执行一轮完整采集（状态 + 充电 + 行程 + 可选能耗） | 是 | 是 |
| `daemon` | 循环采集；支持 `--interval`、`--sampler-interval`、`--auto-refresh`、`--geofence-file`、`--geofence-coord-system`、`--prune-days`、`--mqtt-*` | 是 | 是 |
| `html` | 生成单文件自包含 HTML 报表（内联 SVG：胎压趋势 / 充电曲线 / 离线行程轨迹） | 否 | 否 |
| `serve` | 启动内置零依赖只读 Web 看板（`/`、`/api/status`、`/healthz`，默认 `127.0.0.1:8080`，支持 `--redact` 隐藏 VIN/车牌/坐标） | 否 | 否 |
| `sync-pg` | 将本地 SQLite 幂等同步至 PostgreSQL 供 Grafana 查询（支持 `--dry-run`） | 否* | 否 |
| `geofence` | 管理本地 `0600` 地理围栏 JSON（`list` / `add` / `remove`，支持 `--coord-system gcj02` 自动转 WGS84） | 否 | 否 |
| `login` | 输出三步短信 + 滑块登录协议指引与免验证码备份导入推荐 | 否 | 否 |
| `report` | 输出终端 JSON 汇总 | 否 | 否 |
| `export` | 导出 `trips` / `charging` / `summary` 为 CSV 或 JSON | 否 | 否 |
| `prune` | 按保留期清理运行期快照（支持 `--dry-run`；不删行程/充电/能耗） | 否 | 是 |
| `endpoints` | 打印端点注册表及证据标注 | 否 | 否 |
| `check` | 校验凭据并离线构造签名头（拒绝占位值，退出码 1） | 否 | 否 |
| `dry-run` | 打印已脱敏的签名请求，不发网络 | 否 | 否 |
| `doctor` | 环境与数据体检（可选 `--probe-network` 实测单次请求） | 否* | 否 |
| `import-backup` | 从未加密 iOS 备份目录离线抽取凭据到 `0700/0600` 暂存目录 | 否 | 否 |
| `import-vault` | 将凭据文件加密封存为 Vault profile | 否 | 否 |
| `vault-status` | 查看 Vault profile 状态（零凭据明文输出） | 否 | 否 |

全局参数（子命令前后均可）：`-c/--credentials`、`--db`、`--base-url`、`--scheme {ios,android}`、`--client-type`、`--app-id`、`--app-secret`、`--timeout`、`--json`、`--version`。

---

## Home Assistant 集成

集成位于 `custom_components/xpeng_mate/`（域 `xpeng_mate`），自带**简体中文（`zh-Hans`）**与**英文（`en`）**界面，兼容 HACS 自定义仓库。

### 安装方式

**方式 A：通过 HACS 安装（推荐）**
1. 打开 Home Assistant → **HACS** → 右上角 **⋮** → **Custom repositories（自定义存储库）**。
2. 填入仓库地址 `https://github.com/comicchang/xpeng-mate`，类别选择 **Integration**，点击添加。
3. 搜索并安装 **XPengMate**，重启 Home Assistant。
4. 前往 **设置 → 设备与服务 → 添加集成**，搜索 `XPengMate`。

**方式 B：手动安装**
将仓库中的 `custom_components/xpeng_mate/` 复制到 Home Assistant 配置目录的 `custom_components/xpeng_mate/` 并重启。

### 传输模式

- **`sqlite`（推荐，本地只读桥接）**：配置 `db_path` 指向 `xpengmate daemon` 写入的 `xpengmate.db`（可选填 `vin` 过滤单车）。集成以只读方式实时读取最新电量、续航、充电、门锁、空调与四轮胎压，无需在 HA 中重复配置账号 token；所有变更类控车命令保持 `sendable=False` 安全拦截。
- **`offline`（离线预览）**：校验 `data_dir/shared_prefs/` 明文 XML，不创建 socket，返回脱敏 dry-run 预览（实体值均为未知）。
- **MQTT Discovery（可选替代路径）**：也可直接用 `xpengmate daemon --mqtt-broker ... --mqtt-alias ...` 通过 MQTT 自动发现将车况与胎压推送进 Home Assistant。

### 实体与控车服务（23 个实体 + 8 个服务）

- **设备追踪（1 个）**：原生 `device_tracker`（`vehicle_tracker`，提供 WGS-84 坐标直连 HA 地图与 `zone.home` 离家/回家自动化，并附带 `gcj02_latitude`/`gcj02_longitude` 供国内地图零偏移跳转）。
- **传感器（12 个）**：剩余电量（`battery`）、剩余续航（`range`）、总里程（`odometer`）、车内温度（`cabin_temperature`）、充电状态（`charge_status`）、充电功率（`charge_power`，附电压/电流属性）、剩余充电时间（`charge_time_remaining`）、位置（`location`），以及 4 个四轮胎压传感器（FL / FR / RL / RR，原值展示并标注 `unverified`）。
- **二元传感器（7 个）**：车门锁（`is_locked`）、充电中（`is_charging`）、已插枪（`is_plugged_in`）、后备箱（`trunk_open`）、车门（`doors_open`）、车窗（`windows_open`）、哨兵模式（`sentry_mode`）。
- **控制实体（3 个）**：门锁（`lock.door_lock`）、空调（`climate.air_conditioning`，16–32 °C 步进 0.5）、充电开关（`switch.charging`）。
- **控车服务（8 个）**：`find_vehicle`、`whistle`、`double_flash`、`open_trunk`、`close_trunk`、`start_vehicle`、`start_charging`、`stop_charging`。
- **配套前端面板与双主题**：运行 `xpengmate ha-dashboard --out lovelace.xpeng-mate`（可附加 `--with-eva-tab` 或 `--style eva`）即可一键生成全 23 实体的 Lovelace 驾驶舱配置；内置深/浅双模 `xpeng-cockpit` 与可选 NERV CRT 风格 `xpeng-eva` 主题（位于 `homeassistant/themes/`）。

### Home Assistant 界面示意图（已脱敏）

<table>
  <tr>
    <td align="center" width="50%">
      <strong>默认驾驶舱（TeslaMate 风格 · <code>xpeng-cockpit</code>）</strong><br/>
      <img src="docs/assets/ha-overview-preview.png" alt="XPengMate Home Assistant 默认概览示意图（已脱敏）" width="100%"/>
    </td>
    <td align="center" width="50%">
      <strong>可选主题风格（EVA / NERV CRT · <code>xpeng-eva</code>）</strong><br/>
      <img src="docs/assets/ha-eva-preview.png" alt="XPengMate Home Assistant 可选 EVA 主题示意图（已脱敏）" width="100%"/>
    </td>
  </tr>
</table>

> **安全闸门（`ControlGate`）**：所有控车动作在发往传输层前均受 `ControlGate` 拦截，**默认全部停发**。仅在明确设置 `XPENG_CONTROL_ENABLED=1` 并在 `XPENG_CONTROL_ALLOW` 中逐命令放行（且接入经真机核定的传输层）后才会放行；回执确认由 `CarLink` 校验目标值方向。真车核定流程见 [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md)。

---

## 开发与测试

```bash
# 本地默认门禁：核心测试 + 红线脱敏扫描
make check

# 带 paho-mqtt 的 MQTT 定向测试
make check-mqtt

# Home Assistant 真实 harness 集成测试（与核心 suite 分环境运行）
make test-ha
```

---

## 数据安全、Clean-Room 实现与合规边界

- **独立 Clean-Room 互操作实现**：本仓库全部 Python 代码、Home Assistant 集成与 Grafana 仪表盘均基于公开互操作协议规格**独立从零编写**，**不包含**任何厂商源码、反编译代码片段、私有二进制、证书或签名/解密密钥；亦未复制、改写或链接 TeslaMate（AGPL-3.0）或任何第三方客户端源码（详见 [NOTICE](NOTICE)）。
- **零密钥与零绕过原则**：仓库不分发 `app_secret`、解密密钥、用户凭据或 `adb`/`root`/越狱设备拉取脚本；不提供任何 DRM 绕过、脱壳、验证码/滑块自动破解、风控绕过或车机本体破解能力；所有请求强制保留 TLS 证书校验且默认不发控车指令（`ControlGate` fail-closed）。
- **所有数据留在本地**：采集器仅访问你自己的账号，无云端代收或账号托管；SQLite 主文件权限自动收紧为属主可读写，Docker 服务默认仅绑定 `127.0.0.1`；建议配合 `umask 077` 运行。
- **严禁提交任何个人数据**：`.env`、凭据文件、`*.plist`、`*.db`、`*.html` 均已加入 `.gitignore` 与 `.dockerignore`。提交 PR 或 Issue 前请务必脱敏并运行 `python3 scripts/redline_scan.py`。

## 致谢与参考

- **[dale0525/XPeng（小鹏友）](https://github.com/dale0525/XPeng)**：同领域的优秀开源小鹏车控客户端与协议研究项目。感谢作者 [@dale0525](https://github.com/dale0525) 在指令注册表、命令回执三态（`pending` / `success` / `failed` / `unconfirmed`）、增量状态合并与协议边界梳理方面提供的宝贵结构参考与公开研究（本仓库按 MIT 许可进行结构引用、全部代码独立编写，详见 [NOTICE](NOTICE)）。
- **[TeslaMate](https://github.com/teslamate-org/teslamate)**：启发了本项目「本地采集 + SQLite/PostgreSQL 数据资产 + 自托管 Grafana/报表」的整体产品形态（本项目未复制或链接 TeslaMate 代码）。

## 免责声明

本项目为社区独立开发的**非官方开源工具**，按 [MIT License](LICENSE) 按现状（AS IS）提供，不作任何明示或默示担保，与小鹏汽车及其关联方无任何关联。请仅用于你本人拥有的车辆与账号；因使用本项目产生的任何账号、设备或数据风险由使用者自行承担。静态常量与参考引用说明见 [NOTICE](NOTICE)。

<!-- 别翻了，这里真没有隐藏的 0 元超充券；倒是有份写得挺认真的自托管代码，顺手点个 Star 吧。 -->
