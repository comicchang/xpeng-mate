# 变更日志

本文件记录项目的所有显著变更。格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。0.x 阶段的次版本升级可能包含不兼容变更。

> 0.1.0 之前为内部开发阶段，没有公开发布版本。

## [0.5.0] - 2026-12-22

### 新增

- **实车实时遥测闭环与动态会话引擎**：
  - `src/xpengmate/cloud_live.py` 实现临时 TEE 密钥池拉取（`POST /biz/v5/secure/teeIndiv4App`，零硬编码、零持久化）与标准 TLS MQTT `st=19` 实时只读遥测抓取，并在令牌临期时自动走 `/sso/app/v3/token/refresh`（含 `XA\x01` PKCS#7 响应解包）原子刷新 `0600` `.env`。
  - `src/xpengmate/live_sessions.py` 新增自适应采样调度（行驶/充电 60s，驻车退避 600–900s）、实时行程切分（`LiveDriveTracker`）、充电会话与功率曲线追踪（`LiveChargeTracker`）及可选分时电价估算（`TariffRule`），经 `xpengmate live-poll` 统一接入。
- **TeslaMate 级分析引擎与 7 份 Grafana 仪表盘**：
  - `src/xpengmate/analytics_ext.py` 与 `xpengmate analytics` 子命令提供驻车掉电（Vampire Drain，含哨兵关联）、100% 满电续航折算与电池健康度、月度里程及充电成本汇总，并同步透出至 `xpengmate serve` 的 `/api/status`。
  - 新增 3 份 Grafana 仪表盘（`vampire-drain.json`、`battery-health.json`、`charging-stats.json`，合计 7 份预置看板）。
- **Home Assistant 23 实体集成、TeslaMate 风格驾驶舱与双主题**：
  - `custom_components/xpeng_mate/` 扩充至 23 个实体 + 8 个服务，新增原生 WGS-84 `device_tracker`（附 `gcj02_latitude`/`gcj02_longitude` 属性供高德无偏移跳转）、`odometer`、`cabin_temperature`、`charge_power`、`charge_time_remaining` 及 `trunk/doors/windows/sentry_mode` 二元传感器；`XPengClimate.current_temperature` 接入实时座舱温度。
  - `src/xpengmate/ha_dashboard.py` 与 `xpengmate ha-dashboard` 支持生成零按钮墙的 TeslaMate 风格默认概览（状态持续时长、满电续航折算、条件行、HA Zone 地理围栏）及可选 EVA / NERV CRT 控制台（`--style eva` / `--with-eva-tab`，含 45° 斜切裁切与微扫描线）。
  - 新增配套主题 `homeassistant/themes/xpeng-cockpit.yaml`（深/浅双显式主题）与 `homeassistant/themes/xpeng-eva.yaml`，并在中英 README 附脱敏实机双版示意图。
- **部署经验与双端零明文提取提示词**：新增 [docs/DEPLOYMENT-LESSONS.md](docs/DEPLOYMENT-LESSONS.md)、`.env.template` 及适配 iOS/Android 的 [docs/AGENT-SETUP-PROMPT.md](docs/AGENT-SETUP-PROMPT.md)。

### 修复

- **签名规范化分隔符与实车枚举校准**：修正 `signing.py` 规范参数拼接符为 `&`；校准 `shift_state=4`（P 档驻车）、车窗百分比闭度（`100`=全闭）、`trunk_ajar_st_new`（`1`=闭/`2`=开）、`charging_state=15`（空闲）与冬季零下座舱温度 `hvac_inner_temp_float`（如 `-1.0 °C` 不再被误判为哨兵）。
- **Grafana 11 Provisioning 环境变量兼容**：将 `grafana/provisioning/datasources.yml` 中 bash 风格 `${VAR:-default}` 改为 Grafana 11 原生 `$VAR` 语法（默认值由 `docker-compose.yml` 注入），解决启动期 `no PostgreSQL user name specified` 报错。

## [0.4.0] - 2026-12-13

### 安全

- **全仓零解密密钥 / 零令牌落地**：彻底移除 `src/xpengmate/constants.py` 中遗留的 `APPGROUP_KEY` 硬编码字面量及测试摘要，改为运行时经 `--appgroup-key` / `XPENG_APPGROUP_KEY` 注入（缺省 fail-closed）；同步清洗 Git 历史并下线旧版 `v0.3.0` 归档，确保全仓库与完整提交历史零解密密钥残留。

### 新增

- **零密钥静态自提取脚本（`scripts/extract/extract_from_package.py`）**：纯标准库只读检查用户自有 `.apk` / `.ipa` / `.dex`（自动识别 FairPlay `cryptid != 0` 与加壳存根并跳过，不绕过 DRM / 不做脱壳），支持提取域名/端点/候选配置、十六进制字符表解码及可选 `--backup` 一步串联生成本机 `0600` `.env` 与 `credentials.json`。
- **内置轻量只读 Web 看板（`xpengmate serve`）**：新增零第三方依赖 `src/xpengmate/server.py`，提供 `/`（实时离线 HTML 报表）、`/api/status`（只读 JSON 车况/胎压/坐标摘要）与 `/healthz`；`docker-compose.yml` 新增可选 `--profile web` 服务。
- **HTML 报表 TeslaMate 级纯离线 SVG 图表**：`webreport.py` 新增四轮胎压多曲线趋势图、充电会话功率/SoC 采样曲线（`charging_samples`）与最近行程等比归一化离线 SVG 轨迹图（`trip_track_points`，零外部地图瓦片与脚本）。
- **守护进程与 CLI 完整接线**：
  - `daemon` 新增 `--auto-refresh`（捕获过期错误并按 `TokenRefresher` / `decide_refresh_failure` 轮换并原子写回 `0600` JSON 或 Vault）与 `--geofence-coord-system {wgs84,gcj02}`。
  - `PahoMqttSubscriber` 接入 `mqtt_reconnect` 指数退避状态追踪（`next_backoff_delay` / `record_disconnect` / `record_connect_success`）。
  - 新增 `xpengmate sync-pg`（共享 `src/xpengmate/pg_sync.py`）、`xpengmate geofence {list,add,remove}`（支持 GCJ-02→WGS84 自动转换与 `0600` 落盘）与 `xpengmate login` 协议指引子命令。
- **Grafana 胎压面板与 HACS/hassfest CI（10/10 全绿）**：`grafana/dashboards/states.json` 新增四轮胎压最新值与多曲线趋势面板；新增 `.github/workflows/hacs.yml` 与仓内品牌图标 `custom_components/xpeng_mate/brand/icon.png`。
- **移动端协议脱敏研究文档与设备窗口准备脚本**：新增 `docs/research/`（签名与信封规格、本地凭据存储与导入管线含 BYO-Agent 零明文提示词、端点与错误码表、从自有 APK/IPA 提取指南）、`scripts/extract/` 纯本地文件解析脚本（`parse_mmkv.py` / `extract_tee_mmkv.py` / `parse_ios_creds.py`）及 `scripts/device_window_prep.py`（`0700`/`0600` 暂存初始化、`ControlGate` 安全预检与红线复扫）。

## [0.3.0] - 2026-12-13

### 新增

- **会话刷新、三步登录与车型映射（参考 `dale0525/XPeng`）**：
  - `xpengmate.auth.refresh` 实现 `TokenRefresher`（`POST /sso/app/v3/token/refresh` 轮换）、`decide_refresh_failure`（瞬时断网保活，仅明确拒收码 `1201xxxx` 触发重登）与 `cold_start_action`；`http.AUTH_FAILURE_CODES` 新增 `12010101`。
  - `xpengmate.auth.login` 实现三步短信 + 滑块状态机 `LoginFlow`（`start_with_slider` / `submit_code` / `finish_with_slider`）。
  - 新增 `xpengmate.vehicle_models`（50+ 内部车型平台码 → 公开车型名 `G3`/`G3i`/`P5`/`P7`/`P7i`/`P7+`/`G6`/`G7`/`G9`/`G9L`/`GX`/`X9`/`M03`/`L03`/`L05`），并在 HTML 报表展示公开车型名。
- **GCJ-02 ↔ WGS84 坐标转换、位置落库与地理围栏激活**：`xpengmate.geofence` 新增纯标准库 `gcj02_to_wgs84` / `wgs84_to_gcj02` 及 `coord_system="gcj02"` 围栏求值；`vehicle_states` 自动迁移新增 `latitude`/`longitude` 列，`SqliteBridgeTransport` 同步透传经纬度给 HA `location` 传感器。
- **MQTT 重连防抖策略与扩展指令集**：新增 `xpengmate.mqtt_reconnect`（`[2, 5, 10, 20, 30, 60]s` 退避与 500ms 切网防抖决策）；`xpengmate.car_commands` 新增 16 项扩展 MQTT 指令声明（临停、车窗通风/关闭、遮阳帘开合、极速降温/升温/高温抑菌、哨兵模式/灵敏度）与免唤醒只读查询 `READ_STATUS_MQTT`。
- **米家桥接指南与 GHCR 镜像流水线**：新增 [docs/mijia-bridge.md](docs/mijia-bridge.md) 与 [.github/workflows/docker.yml](.github/workflows/docker.yml)（tag 自动构建并推送至 `ghcr.io`）。
- **Docker Compose + Grafana 自托管全栈**：新增多阶段 `Dockerfile`、`.dockerignore`、`docker-compose.yml`（支持默认采集器、`--profile grafana` 一键拉起 PostgreSQL + 自动同步 + Grafana 4 盘、以及 `--profile mqtt` 本地 Mosquitto）与 `grafana/provisioning/datasources.yml`。
- **Home Assistant 本地 SQLite 只读桥接与中文翻译**：`custom_components/xpeng_mate` 新增 `transport="sqlite"`（`SqliteBridgeTransport`），直接只读读取 `xpengmate.db` 最新车况、位置与四轮胎压（不触网、控车保持 fail-closed）；新增简体中文翻译 `translations/zh-Hans.json`，并将 `manifest.json` 版本对齐至 `0.3.0`。
- **控车真发前置安全闸门与值方向确认**：`CarLink.on_receipt` 升级为值方向判据（`lock` / `climate` / `charging` / `set_temperature` ±0.5 容差 + 线缆/模型双词汇归一）；新增默认停发的逐命令放行闸 `ControlGate`（`XPENG_CONTROL_ENABLED` + `XPENG_CONTROL_ALLOW`）。
- **胎压全链路数据流（单位 `unverified`）**：`vehicle_states` 迁移新增 `tire_fl/fr/rl/rr` 与 `tire_updated_at` 列；接入采集器、MQTT 入站回写、MQTT Discovery、HTML 自包含报表卡片与 Home Assistant 4 个胎压传感器（原值展示，不猜测单位）。
- **零碎能力运行时接线**：HA 新增 `start_charging` / `stop_charging` 服务与 `switch.charging` 实体；新增幂等同步脚本 `scripts/grafana_pg_sync.py` 与 `[postgres]` 可选扩展；`daemon` 新增 `--sampler-interval`（自适应采样）与 `--geofence-file`（本地围栏挂钩）。
- **设备窗口操作单与双语文档**：新增 [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md)、英文主页 [README.en.md](README.en.md)，重绘高质感 Hero Banner [docs/assets/social-preview.svg](docs/assets/social-preview.svg) 并新增分层架构图与工程画像 SVG（`architecture-overview.svg`、`engineering-profile.svg`）；在 `README.md` / `README.en.md` 正式致谢 `dale0525/XPeng` 与 `TeslaMate`。
- **仓库卫生与合规免疫门禁**：新增 [tests/test_repo_hygiene.py](tests/test_repo_hygiene.py)（追踪二进制白名单、`.gitignore` 脱离全局配置自洽校验、红线零违规、Markdown 零死链、五处 MIT License 一致性、SVG XML 良构性与顶层目录对照）；按七段式模板重构 `.gitignore` 并在 `Makefile` 增补 `help` / `test-hygiene`。

### 安全

- **深度脱敏清理**：移除 `tests/ha/test_static_assets.py` 中残留的拼接 UID 字面量，以及 `vault.py` / `mqttpub.py` / `http.py` / `auth/refresh.py` 中指向外部私仓路径的注释与运行时报错引用；同步 `SECURITY.md` 当前支持版本至 `0.2.0`。

### 变更

- **全仓品牌名清理**：将 Home Assistant 集成（标题、配置流、docstring）、`DEFAULT_USER_AGENT`（`XPengMate/0.2`）及测试文案中残存的历史旧名（`Xpeng Meta` / `XiaopengNMeta`）统一为 `XPengMate`。
- **开源文档全面同步**：更新 `README.md`、`ROADMAP.md`、`docs/core.md`、`docs/architecture.md`、`.env.example` 与 `NOTICE`，移除公开前的过时表述（如私有仓不支持 HACS、缺少 Grafana 同步等）并修正 `scripts/grafana_pg_sync.py` 安装提示中的包名笔误（`xpeng-mate[postgres]`）。

## [0.2.0] - 2026-12-13

### 新增

- **凭据导入**：`import-backup` 子命令——离线抽取未加密 iOS 备份（iTunes/Finder）：解析 `Manifest.db`、抽出 App Group plist 与 `Documents/tee_store/` 材料到 0700/0600 暂存目录，产物可直接交给 `import-vault` 封存；加密备份检测后显式拒绝（fail-closed），不产出半套凭据。全程无网络、输出只报字段存在性。
- **MQTT 只读发布**：`daemon` 新增 `--mqtt-broker/--mqtt-port/--mqtt-alias/--mqtt-username/--mqtt-password-env/--mqtt-min-interval`，每轮采集后把最新状态快照发布到自有 broker（state/availability/HA discovery + LWT）。仅发布、不订阅车端、不下发控车；密码只经环境变量名传入；无状态行时不发布，broker 故障只记日志、不中断采集循环。需 `[mqtt]` 扩展（paho-mqtt 惰性导入，核心仍零依赖）。
- **MQTT 订阅面（自有 broker，unverified）**：`daemon` 新增 `--mqtt-subscribe-topics`（逗号分隔模板，如 `xpeng/+/telemetry`），订阅运营者自有 broker 上推送侧消息：`mqtt_inbound` 纯函数解析到既有发布键与 `tire_fl/fr/rl/rr` 约定胎压键（未经真实样本核定），解析失败只计数；订阅状态合并进下一轮发布，`msg_id` 回执喂入 `CarLink`；胎压因 storage 无对应列暂只留内存快照。`Credentials` 新增可选 `broker_url`/`topics` 配置形状（手动/JSON 来源与 `XPENG_MQTT_BROKER_URL`/`XPENG_MQTT_TOPICS` 环境兜底），不含真实凭据值；无订阅参数时 daemon 行为不变。不向车辆下发任何命令。
- **参考引用**：结构层面引用 MIT 项目 dale0525/XPeng（作者确认，NOTICE §2）；`car_commands`/`status_merge` 仍为独立实现，未复制其代码。

### 变更

- **Home Assistant 控车面恢复**：恢复 `fffc5ab`（HA 只读化·拆控车面）移除的控车能力——`find_vehicle`（闪灯+鸣笛寻车）、`whistle`（鸣笛）、`double_flash`（双闪）、`open_trunk` / `close_trunk`、`start_vehicle` 六个服务；`lock` 实体上锁/解锁（OPEN|CLOSE）；`climate` 实体开关与目标温度（TARGET_TEMPERATURE|TURN_ON|TURN_OFF，16–32 °C、步进 0.5）。命令与状态轮询共用注入 transport；`offline` 模式下为 dry-run 预览，不触网、不改变车辆状态。

## [0.1.0] - 2026-10-15

### 新增

- **采集**：`vehicles`、`state`、`charging`、`trips`、`energy`、`collect` 子命令；`daemon` 按 `--interval` 循环 `collect`，默认间隔 900 秒。
- **存储**：SQLite 幂等写入，保留原始 JSON（`raw_json`）；WAL 模式；建库后收紧主文件的组与其他用户权限位；新库使用声明式 schema，旧库由迁移逻辑补齐。
- **运行期清理**：`prune` 子命令与 `daemon --prune-days`，按保留期删除过期运行期数据；`prune --dry-run` 只报告不删除。
- **派生统计**：行程汇总、充电汇总、每公里能耗、驻车耗电、效率趋势（按 day / week / month 分桶）、电池健康、车龄；单位不可信时显式标注。
- **报表与导出**：`html` 子命令输出自包含 HTML 报表（内联 SVG，零外部资源）；`report` 汇总本地库；`export` 把 `trips`、`charging`、`summary` 导出为 CSV 或 JSON。
- **凭据来源**：iOS 越狱设备文件（App Group plist 解密）；手动 JSON 与 `XPENG_*` 环境变量；加密 Vault（`XPENG_AUTH=vault`），由 `import-vault` 封存、`vault-status` 查看状态。Vault 使用 AES-256-GCM，主密钥来自外部环境变量或密钥文件，无默认密钥。
- **请求签名与授权**：两趟 HMAC-SHA256 请求签名；`XP-Authorization` 构造（需 `[crypto]` 扩展）。
- **诊断**：`doctor`（可选 `--probe-network`）、`check`、`dry-run`、`endpoints`。
- **Home Assistant 集成**（`custom_components/xpeng_mate/`）：配置流程只做本地校验；`sensor`、`binary_sensor`、`lock`、`climate` 实体均为只读；当前仅 `offline` 传输。
- **Grafana 仪表盘**：4 份仪表盘 JSON（概览、行程与能耗、充电、车辆状态与数据新鲜度），SQL 与存储 schema 对齐。查询数据源为 PostgreSQL 模板变量，仓库不含 SQLite 到 PostgreSQL 的同步组件。
- **库内模块（尚未接入 CLI 与 `daemon`）**：
  - 地理围栏（`geofence.FenceSet`）：基于位置点计算进出事件；事件只含围栏 ID、类型与时间戳，不含坐标；围栏文件以 `0600` 原子写入。坐标系假设为 WGS84，尚未与小鹏 App 地图输出核对。
  - MQTT 只读状态发布层（`mqttpub`、`publisher.StatePublisher`）：构建状态消息、可用性消息、遗嘱消息与 Home Assistant discovery 消息，并只在状态变化时发布。主题键为本地别名，不包含 VIN、UID、手机号或车牌。发布目标为用户自己的 broker；车端 MQTT 订阅未实现。
  - 自适应采样策略（`sampler.SamplingPolicy`）：空闲与充电两种模式的间隔、抖动、按 VIN 的相位错开与退避下限。它是纯决策对象，不包含时钟、循环或网络访问。

### 安全

- **fail-closed**：无法从证据确证的协议细节直接报错，不猜测签名或字段。
- **凭据不进日志**：`Credentials` 的 `repr` 脱敏；异常消息不嵌入 token；`dry-run` 与 `check` 中的 token 类头只显示存在性与长度。
- **文件权限**：数据库主文件清除组与其他用户权限位；Vault 密文与围栏文件以 `0600` 写入。
- **占位保护**：未替换的占位值被 `check` 与 `doctor` 拒绝；`.env` 与凭据文件已列入 `.gitignore`。
- **只读**：采集器只读取车况，不提供任何控车接口；Home Assistant 集成不注册服务。

### 已知限制

- Android 设备文件凭据、交互式登录（`XPENG_AUTH=login`）与 token 刷新均为占位，调用时以退出码 2 报出。
- 车端 MQTT 订阅未实现，因此胎压不可用。
- Home Assistant 集成的真实 HTTP 传输未实现；`offline` 模式下实体已注册，但车况值均为 `None`（未知），不反映真实车况。
- 地理围栏、MQTT 发布层与采样策略目前只以库函数形式存在，`daemon` 与各子命令不调用。
- 多数车况量程与单位标注为 `unconfirmed`，尚未经真机确认。
