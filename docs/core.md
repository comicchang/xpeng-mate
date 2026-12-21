# xpeng-mate 核心库（xpengmate）

xpeng-mate 是面向小鹏（XPeng）车辆的遥测采集库与命令行工具：周期性地通过车主账号的
接口拉取车辆数据，规范化写入本地 SQLite，并派生行程、里程、充电与能耗统计。它的目标
形态是 TeslaMate 式的「本地采集 + 自托管报表」，并可通过本地 SQLite 只读桥接或 MQTT Discovery 与 Home Assistant 集成对接（见第 8 节）。

> 免责声明：本项目与小鹏汽车无关联，不获得小鹏官方背书。仅用于操作者本人拥有的车辆与账号。
> 采集器默认只读；车辆控制仅限操作者本人车辆、经 Home Assistant 集成的显式动作触发。使用者须自行遵守相关服务条款与当地法规。

## 1. 设计约束

- **失败即关闭（fail-closed）**：凡是无法从已恢复的证据中确定的密码学或协议细节，代码抛出
  明确异常，而不是猜测。静默错误的签名比显式报错更危险，因为它看起来像一个正常工作的客户端。
- **证据可追溯**：每条非显然的规则在 `xpengmate.PROVENANCE` 中注明来源（发布版应用的类与
  文件），便于审阅。
- **可选依赖**：签名与离线请求构造只依赖标准库。AES 后端惰性导入，仅在解密凭据或构造
  `XP-Authorization` 时需要 `cryptography`。
- **只读采集**：核心采集器只做读取；不实现修改车辆状态的路由。变更车辆状态仅存在于 Home Assistant
  集成的显式控车面（8 个服务 + `lock` / `climate` / `switch` 控制方法），前置 `ControlGate`
  （默认停发）并与状态轮询共用注入 transport。

## 2. 能力矩阵

| 能力 | 状态 | 说明 |
|---|---|---|
| 从自有 APK / IPA / DEX 提取静态配置 | 已实现 | [`scripts/extract/extract_from_package.py`](../scripts/extract/extract_from_package.py)，纯标准库只读解析并生成 `0600` 模板 |
| 未加密 iOS 备份凭据提取（`import-backup`） | 已实现 | 免越狱，解析 `Manifest.db` 导出 App Group plist 与 `tee_store/` |
| iOS 设备文件凭据提取（App Group plist） | 已实现 | 面向越狱设备；需要 `[crypto]` 后端 |
| 手动提供凭据（JSON / `.env`）与加密 Vault | 已实现 | 跨平台可用；Vault 使用 AES-256-GCM + 外部主密钥 |
| Android / 本地设备文件凭据提取 | 本地格式解析器就绪 / 自动源占位 | 仅提供针对本地已有文件的离线解析工具 `scripts/extract/{parse_mmkv,extract_tee_mmkv}.py`（不提供设备拉取脚本，用户可自行提取或借 AI Agent 提示词生成本地脚本）；内置 `auth/android.py` 占位（退出码 2） |
| 令牌自动刷新（`TokenRefresher` / `daemon --auto-refresh`） | 库级已实现 | 支持 `/sso/app/v3/token/refresh` 轮换与瞬时故障保活，缺注入传输时 fail-closed |
| 交互式登录（`LoginFlow` / `xpengmate login`） | 状态机与指引已实现 | 三步短信 + 滑块状态机；非交互 CLI 不自动过滑块 |
| 请求签名（两趟 HMAC-SHA256） | 已实现 | 标准库即可 |
| `XP-Authorization` 构造（TEE 密钥池 + AES-128-GCM 信封） | 已实现 | 需要 `[crypto]`；信封 magicNumber 默认 `XA`，版本号 2 |
| 端点调用与信封解析 | 已实现 | 见下方「请求链与业务响应」 |
| 内置只读 Web 看板（`xpengmate serve`）与离线 SVG 报表 | 已实现 | 纯标准库 HTTP 看板 + 胎压趋势 / 充电曲线 / 离线行程轨迹 SVG |
| Grafana 同步（`xpengmate sync-pg`）与地理围栏（GCJ-02/WGS84） | 已实现 | `pg_sync.py` 幂等同步至 PostgreSQL；`geofence` CLI 与 `daemon --geofence-coord-system` |

### 请求链与业务响应

**请求链进展 ≠ 业务响应闭环。** 请求的构造、签名与发送成功，只说明客户端的请求链路
走通了，并不代表业务数据已经被正确获取。一个 HTTP 200 且响应体为空，或信封中 `code`
表示成功但 `data` 为空，都不算业务响应闭环。采集器与诊断输出据此区分两类状态：

- 「已发送，未确认业务响应」：请求链完成，但响应未达到已知的业务成功形态；
- 「业务响应闭环」：仅对已有真机证据的端点计为闭环。

## 3. 凭据来源与选择

凭据通过 `xpengmate.auth.load_credentials(path)` 加载。凭据文件由 `--credentials` 或
`XPENG_CREDENTIALS` 指定；来源策略由环境变量选择（也可写入 `.env` 后导出到 shell，程序本身
不读取 `.env`）：

| 变量 | 取值 | 含义 |
|---|---|---|
| `XPENG_PLATFORM` | `ios`（默认）、`android` | 凭据加载时校验；仅在设备文件分支生效，决定走 iOS 解密还是 Android 占位源 |
| `XPENG_AUTH` | `device_file`、`manual`、`login` | 凭据来源；未设置时由文件内容决定：plist 走设备文件，其余走手动 JSON |

未知取值直接报 `ConfigurationError`，不会静默回退到其他来源。`login` 为占位。

单个字段也可以通过 `XPENG_*` 环境变量覆盖（如 `XPENG_ACCESS_TOKEN`、`XPENG_VIN`），便于把
长期密钥留在文件之外，只在运行时注入每次变化的设备标识。优先级：命令行 `--app-id` /
`--app-secret` > `XPENG_*` 环境变量 > 凭据文件。`XPENG_TEE_KEYS_JSON` 的接受形式见 README
「配置」节。

`tee_id` 有一条例外：密钥池 blob（App Group 或 `XPENG_TEE_KEYS_JSON`）自带的 `teeId` 是权威值，覆盖 `XPENG_TEE_ID` 与文件中的 `tee_id`，实际链为 **blob teeId > env > 文件**。该例外与 README「配置」节一致。

## 4. 静态常量与敏感数据政策

- **用户凭据零容忍**：令牌、密码、车辆识别号、车牌等用户级数据不得出现在仓库的任何被跟踪
  文件中，包括代码、测试、文档与示例。示例一律使用明显的虚构值（如 `TEST-VIN-0001`、
  `TEST-PLATE-0001`、`uid 10000000`）。
- **零密钥与公开常量（v0.4.0 口径）**：本仓库**不分发**任何 App Group 解密密钥、MMKV 密钥、
  盐值或签名密钥（`app_secret`）。`xpengmate/constants.py` 仅保留公开生产 API 域名
  （`PRODUCTION_BASE`）与运行时环境变量名（`XPENG_APPGROUP_KEY`）；所需应用级与用户级参数由
  使用者通过 `scripts/extract/extract_from_package.py` 从本人合法持有的 IPA / APK / 设备备份
  中在本地离线提取，并在运行时经命令行、环境变量、本地 `0600` 配置文件或加密 Vault 注入。
  与 [NOTICE](../NOTICE) §1 及 [docs/SANITIZATION.md](SANITIZATION.md) §4 保持一致。
- 红线扫描与复现方法见 `docs/SANITIZATION.md`；脚本为 `scripts/redline_scan.py`。

## 5. 模块结构

| 模块 | 职责 |
|---|---|
| `auth/` | 凭据来源与会话：`ios`（App Group plist）、`backup`（未加密备份）、`manual`、`vault`、`refresh`（`TokenRefresher`）、`login`（`LoginFlow`）、`android`（占位） |
| `constants.py` | 应用内公开静态常量集中地（不包含任何用户凭据或签名密钥 `app_secret`） |
| `crypto.py` | AES 后端（`cryptography` / `pycryptodome`），惰性导入 |
| `clientinfo.py` | 构造 `XP-Client` 设备指纹（明文 `k=v;` 串，非密文） |
| `signing.py` | 两趟 HMAC-SHA256 签名与规范化字符串 |
| `authz.py` | `XP-Authorization`：TEE 密钥池解包（JSON / 索引映射）、AES-128-GCM 与二进制信封（magicNumber `XA`，版本 2） |
| `credentials.py` | 凭据模型、字段映射、环境变量合并、`0600` 写盘（仅 `write_credentials_file`） |
| `vault.py` | AEAD 加密凭据库（AES-256-GCM，外部 32B 主密钥，原子 `0600`） |
| `endpoints.py` | 端点注册表（方法、路径、参数风格、用途），唯一来源 |
| `models.py` / `vehicle_models.py` | 响应 dataclass（含经纬度/胎压，保留原始 JSON）与 50+ 车型平台码映射 |
| `http.py` | HTTP 传输、请求头装配、头部脱敏（`{"present", "len"}` 形态）、信封解析与保守重试 |
| `storage.py` | SQLite：schema（含经纬度/四轮胎压自动迁移）、幂等写入、WAL、保留期与权限收紧 |
| `collectors.py` / `sampler.py` | 采集编排、游标推进与自适应采样策略 `SamplingPolicy` |
| `geofence.py` | 本地地理围栏引擎与纯标准库 GCJ-02 ↔ WGS84 坐标转换 |
| `stats.py` / `export.py` | 派生统计（能耗/驻车/充电/行程）与 CSV/JSON 导出 |
| `webreport.py` / `server.py` | 自包含离线 HTML 报表（内联 SVG：胎压趋势/充电曲线/轨迹图）与内置只读 Web 看板 |
| `pg_sync.py` | SQLite → PostgreSQL 幂等同步核心（支撑 `xpengmate sync-pg` 与 `scripts/grafana_pg_sync.py`） |
| `mqttpub.py` / `publisher.py` / `mqtt_client.py` / `mqtt_sub.py` / `mqtt_inbound.py` / `mqtt_reconnect.py` | HA MQTT Discovery 发布、自有 broker 订阅入站解析与指数退避策略 |
| `car_commands.py` / `car_link.py` / `control_gate.py` | HTTP/MQTT 指令注册表、值方向回执跟踪与默认停发安全闸门 |
| `doctor.py` / `cli.py` | 全链健康体检；22 个 CLI 子命令与全局参数 |

## 6. 依赖与运行

- Python ≥ 3.9；核心依赖为空。
- 可选：`pip install "xpeng-mate[crypto]"` 安装 AES 后端。
- 开发与测试（uv）：

  ```
  uv run --with pytest --with cryptography python -m pytest tests -q
  ```

## 7. 数据存放

采集数据库、导出文件与报表默认写入操作者指定的目录，不写入源码树。数据库路径可通过
命令行参数或 `XPENG_DB` 指定（未设置时为 `xpengmate.db`）。

## 8. Home Assistant 集成（`custom_components/xpeng_mate/`）

- 配置项：`data_dir`（必填）、`scan_interval`（默认 60 秒，范围 30–600）、`transport`（支持 `sqlite` 本地只读桥接与 `offline` 离线预览，默认 `offline`）、可选 `db_path` 与 `vin`（用于 `sqlite` 模式）。配置流程只做本地校验，不发起网络请求。
- 传输：
  - `SqliteBridgeTransport`（`transport="sqlite"`）：以只读模式读取 `xpengmate.db` 最新 `vehicle_states` 行（含电量、续航、充电、门锁、空调与四轮胎压），不创建网络 socket，所有变更类路由保持 `sendable=False` 拦截。
  - `OfflineTransport`（`transport="offline"`）：不创建 socket，返回带 `dry_run` 标记的预览信封（实体值为未知）。
  - 真实 HTTP 控车传输仍待设备窗口核定（见 `docs/DEVICE-WINDOW-RUNBOOK.md`）。
- 实体与控车：8 个传感器（含 4 个标 `unverified` 的胎压传感器）、3 个二元传感器、`lock`、`climate`、`switch`（充电开关），以及 8 个显式控车服务（`find_vehicle`、`whistle`、`double_flash`、`open_trunk`、`close_trunk`、`start_vehicle`、`start_charging`、`stop_charging`）；所有变更动作均先过 `ControlGate`（默认停发）与 `CarLink` 值方向确认。
- 翻译与发布：提供简体中文（`zh-Hans`）与英文（`en`）翻译；支持通过 HACS 自定义仓库或手动复制安装。
