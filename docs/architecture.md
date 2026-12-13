# XPengMate 架构

> 面向新贡献者的系统地图。模块职责以源码为准；非显然规则的证据出处见
> `src/xpengmate/__init__.py` 的 `PROVENANCE` 登记与 `docs/SANITIZATION.md`。

## 1. 定位

XPengMate 是小鹏（XPeng）车辆的自托管遥测采集器：以车主账号只读接口轮询车况，
规范化写入本地 SQLite，派生行程/里程/充电/能耗/胎压统计，产出纯离线 SVG HTML 报表并通过 `xpengmate serve` 提供内置轻量 Web 看板。
周边组件：Grafana 4 份仪表盘 JSON + `xpengmate sync-pg`（`pg_sync.py` / `scripts/grafana_pg_sync.py` 幂等同步至 PostgreSQL，配合 `docker-compose.yml --profile grafana` 一键运行）、Home Assistant HACS 集成（支持 `sqlite` 本地只读桥接与 `offline` 预览，含 8 控车服务与 `ControlGate`）、MQTT 发布与自有 broker 订阅层（经 `daemon --mqtt-*` 接入，见 §5），以及零内置厂商密钥的离线自提取工具集（`scripts/extract/`）。

## 2. 数据流总览

```mermaid
flowchart LR
    subgraph SRC["凭据来源"]
        IOS["iOS App Group plist"]
        MAN["manual JSON"]
        VAULT["加密 Vault"]
    end
    CREDS["Credentials<br/>（统一凭据模型）"]
    IOS --> CREDS
    MAN --> CREDS
    VAULT --> CREDS

    subgraph CORE["核心库 src/xpengmate"]
        AUTHZ["authz / signing / crypto<br/>两趟 HMAC 签名 + XP-AUTH 信封"]
        HTTP["http.ApiClient<br/>请求/退避/错误分类"]
        COL["collectors<br/>调度与回填"]
        ST["storage.Database<br/>SQLite"]
        STATS["stats / export / webreport"]
    end
    CREDS --> AUTHZ --> HTTP --> COL --> ST --> STATS

    ST --> DB[("xpengmate.db")]
    STATS --> HTML["离线 SVG 报表 &<br/>xpengmate serve Web 看板"]
    GRAF["PostgreSQL + Grafana 4 盘<br/>（xpengmate sync-pg）"]

    subgraph OUT["输出面"]
        HA["custom_components/xpeng_mate<br/>HA 集成（sqlite 只读桥接 / offline 预览 / 控车面）"]
        MQ["mqttpub / publisher / mqtt_client / mqtt_sub<br/>HA MQTT discovery 与自有 broker 订阅"]
    end
    DB -->|"幂等同步"| GRAF
    DB -->|"transport=sqlite 只读"| HA
    ST -->|daemon 每轮最新快照（--mqtt-broker 时）| MQ
```

## 3. 模块地图

| 模块 | 职责 | 关键类型 |
|---|---|---|
| `auth/` | 凭据来源与会话：`ios`、`backup`、`manual`、`vault`、`refresh`（`TokenRefresher`）、`login`（`LoginFlow`）；`android` 占位 | `TokenRefresher`、`LoginFlow` |
| `credentials.py` | 统一凭据模型、字段词表、`XPENG_*` 环境覆盖、条件化必填谓词 | `Credentials`、`request_missing_fields` |
| `vault.py` | AEAD 加密凭据库：主密钥外置、原子写 0600、profile 列表/删除 | `Vault`、`VaultRecord` |
| `authz.py` | XP-Authorization 信封与 TEE 密钥池 | `SecretKeyPool`、`build_content` |
| `signing.py` | 两趟 HMAC-SHA256 签名（sign₁→xpSign 包装→sign₂） | `sign` 系列 |
| `crypto.py` | AES 后端（惰性导入，仅凭据解密/信封构造需要） | — |
| `constants.py` | 公开域名与运行时密钥环境变量解析（零解密密钥 / 零 `app_secret` / 零用户凭据；见 NOTICE） | `PRODUCTION_BASE`、`resolve_appgroup_key` |
| `http.py` | `ApiClient`：请求构造、`Backoff`（full jitter）、错误分类（含 `12010101`） | `ApiClient`、`Backoff` |
| `endpoints.py` | 端点登记表；证据等级以源码注释标注（如 `[INFERENCE]`） | — |
| `models.py` / `vehicle_models.py` | 响应解析、数据模型（含经纬度/胎压）与 50+ 车型平台码映射 | `VehicleState`、`vehicle_model_label` |
| `collectors.py` | 采集调度：状态/充电/行程滑窗回填/能耗 | `Collector`、`EnergyCollector` |
| `storage.py` | SQLite schema（自动迁移经纬度与胎压列）、写入、聚合、prune、权限收紧 | `Database` |
| `stats.py` / `export.py` / `webreport.py` | 能耗/驻车统计、CSV/JSON 导出、纯离线 SVG 报表（胎压趋势/充电曲线/行程轨迹） | `render_html` |
| `server.py` | 内置零依赖只读 Web 看板（`/`、`/api/status`、`/healthz`） | `dispatch_request`、`build_server` |
| `pg_sync.py` | SQLite → PostgreSQL 幂等同步核心（`xpengmate sync-pg` 与脚本共用） | `sync`、`TABLE_SPECS` |
| `sampler.py` | 采样自适应策略：模式机、抖动、每 VIN 相位、退避地板（已接入 `daemon --sampler-interval`） | `SamplingPolicy` |
| `geofence.py` | 本地地理围栏与纯标准库 GCJ-02 ↔ WGS84 坐标转换（已接入 `daemon` 与 `geofence` CLI） | `Fence`、`FenceSet`、`gcj02_to_wgs84` |
| `mqttpub.py` / `publisher.py` | HA MQTT discovery 消息构造、差量发布运行时；daemon 经 `mqtt_client` 接入（可选） | `StatePublisher` |
| `mqtt_client.py` / `mqtt_sub.py` / `mqtt_inbound.py` / `mqtt_reconnect.py` | paho-mqtt 惰性适配（发布 + 自有 broker 订阅解析、胎压/回执提取与指数退避） | `PahoMqttSubscriber`、`next_reconnect_delay` |
| `car_commands.py` / `car_link.py` / `control_gate.py` | HTTP/MQTT 指令注册表、值方向回执跟踪器与默认停发逐命令放行闸 | `CarLink`、`ControlGate` |
| `doctor.py` / `cli.py` | 全链健康检查；22 个子命令入口（含 `serve`/`sync-pg`/`geofence`/`login`/`import-backup`） | — |
| `errors.py` | 显式错误分类（凭据/传输/协议/业务码分立） | `XPengMateError` 基类 |

## 4. 凭据流与加密边界

```mermaid
flowchart TD
    A["iOS App Group plist<br/>（AES-128-ECB，密钥经 XPENG_APPGROUP_KEY 注入）"] --> D["Credentials"]
    B["manual JSON（操作者提供）"] --> D
    C["Vault profile（AEAD 密文）"] --> D
    E["Android 设备文件 [占位]"] -.->|未验证布局| D
    F["交互式登录 [占位]"] -.->|协议未恢复| D
    G["token 刷新 [占位]"] -.->|刷新契约待真机闭合| D
    D --> H{"request_missing_fields<br/>条件化必填"}
    H -->|有 TEE 池| I["信封路径：双 token 必填"]
    H -->|无池| J["单遍签名降级"]
```

- **Vault**：AESGCM 全量序列化（含 TEE 密钥池，不静默丢弃）；主密钥只来自环境或独立
  key 文件；原子写 0600；`repr`/异常零明文；delete 后不可解密。
- **凭据卫生**：凭据文件权限 0600，不入版本库、不进 issue/日志/报表。

## 5. Home Assistant 集成（`custom_components/xpeng_mate/`）

- **transport 门（fail-closed）**：`transport` 缺省或取值非法 → `async_setup_entry`
  返回 `False`、零实体注册、零网络。支持两种本地模式：
  - `sqlite`（`SqliteBridgeTransport`）：以只读模式打开 `db_path`（默认 `data_dir/xpengmate.db`）并读取最新 `vehicle_states` 行（含胎压），不触网且变更路由恒为 `sendable=False`。
  - `offline`（`OfflineTransport`）：校验明文 `shared_prefs/` 后注册预览实体，车况字段均为 `None`（未知）。
- **实体面**：sensor ×8（基础 4 项 + 4 轮胎压 `unverified`）、binary_sensor ×3、lock ×1、climate ×1、switch ×1（充电起停）。**控车面**：8 个服务
  （`find_vehicle` / `whistle` / `double_flash` / `open_trunk` / `close_trunk` / `start_vehicle` / `start_charging` / `stop_charging`）
  与 `lock`（OPEN|CLOSE）、`climate`（TARGET_TEMPERATURE|TURN_ON|TURN_OFF）、`switch`（充电起停）控制方法；
  命令经注入 transport 发送，仅由显式服务/实体调用触发，均须先过 `ControlGate`（默认停发）。
- **身份稳定与双语**：`unique_id` 由 config entry 确定性派生；全部实体归组到一台设备；提供 `en` 与 `zh-Hans` 完整翻译。
- **MQTT 通道（已接入 `daemon`，可选）**：`mqttpub`/`publisher`/`mqtt_client` 提供 HA MQTT discovery 发布层（topic 用稳定别名，禁 VIN/UID 明文；availability/LWT；retained discovery 可清理）。`daemon --mqtt-broker/--mqtt-alias` 每轮 collect 后发布最新状态快照；密码经 `--mqtt-password-env` 环境变量名传入；broker 故障只记日志、不中断采集循环；无状态行时不发布。
- **MQTT 订阅面（已接入 `daemon`，可选，unverified）**：`mqtt_inbound`（纯函数解析：状态键仅 `STATE_KEYS`；胎压输出 `tire_fl/fr/rl/rr` 约定名，接受 `tpms_pressure_*` 等源拼写；`msg_id` 提取）与 `mqtt_sub`（paho 惰性订阅适配，回调分发、失败计数不抛）订阅运营者在自有 broker 上配置的 topic 前缀（`--mqtt-subscribe-topics`，模板如 `xpeng/+/telemetry`，须按实际推送侧核对）。`daemon` 将订阅状态与胎压回写进 SQLite 并合并进下一轮发布快照，`msg_id` 回执喂入 `CarLink.on_receipt`。topic/字段命名与胎压单位均为本地约定，未经真实推送样本核定 [unverified]；不向车辆下发命令，车端 MQTT 凭据/端点待设备窗口核定。

## 6. 存储与生命周期

主表：`vehicles`、`vehicle_states`（快照）、`trips` + `trip_track_points`、
`charging_sessions`、`energy_reports`（含 `parking_consumption`）、`poll_log`
（采集器自体检）。`prune` 按保留期删运行期行，行程数据不删；建库即收紧文件权限。

## 7. 设计原则

1. **fail-closed**：缺凭据、缺合法传输、占位能力一律显式报错或显式 `NotImplementedError`（HA 的 `offline` 预览模式不发送任何请求，见 §5），
   绝不静默降级成“看起来能用”。
2. **显式错误分类**：凭据失效、传输失败、协议不匹配、业务码非成功分立异常；不把
   协议错误误判成凭据失效（12001101 分类陷阱见设计文档）。
3. **证据溯源**：恢复自发布版 App 的规则在 `PROVENANCE` 登记来源。
4. **零第三方核心**：核心库仅标准库；`cryptography` 与 `paho-mqtt`（`[mqtt]`，仅 daemon 发布路径）均为惰性可选依赖。

## 8. 测试策略

两套环境**必须分跑**（HA harness 的 asyncio 策略会污染 unittest 套件）：

```bash
# 核心 suite（用例数随版本变化，以 pytest 输出为准）
uv run --with pytest --with cryptography python -m pytest tests

# HA 集成行为测试（真 Home Assistant harness）
uv run --with cryptography --with pytest-homeassistant-custom-component \
  python -m pytest tests/test_ha_integration.py --asyncio-mode=auto
```

红线扫描（发布闸门之一）：`python scripts/redline_scan.py`。

## 9. 已知限制与标签

| 项 | 标签 | 说明 |
|---|---|---|
| 空成功信封会清空车况快照 | BLOCKED | 行为决策待空 200 语义真机判定；现行为=显示 None（不伪造旧值） |
| 值形状守卫仅拦字符串 | APPROXIMATION | 数值（里程/时间戳）直接放行；数值形 UID 经语义键透传为接受的权衡（误杀里程是常态风险） |
| `token+expired` → 凭据失效 | [未验证] | 候选失效信号，待真机抓包固化；其余 12001101 一律非凭据失效 |
| tests/ha 与 HA harness 分进程 | ADAPTATION | tests/ha 的 sys.modules mock 与 harness 事件循环互斥；两套命令分跑 |
| mqttpub/publisher 抛 ValueError 族 | P2 | daemon 每轮捕获并记日志、不中断循环；仍不映射 XPengMateError |
| publisher 非线程安全 | P2 | 单线程契约（docstring 已述） |
| vault mkstemp→fdopen 失败边缘 fd 泄漏 | P2 | 极窄路径 |
| offline 预览 last_update 时间戳 | P2 | 值全 None 但时间戳显示“刚刚”，语义张力已知 |
| 同批次重复 topic 全发 | P2 | broker 保留末条；设计注记 |
| VIN 守卫粘连绕过 | P2 | 形如 `x…17位…x` 的粘连串可过（两侧边界法）；当前状态键均为数值/布尔，不可达 |
| `int(str)` 归一宽松 | P2 | 全角数字/下划线可归一成功；服务端不会发此类值，防御性问题 |
| 控车守卫依赖显式调用面 | P2 | `_request(mutating=…)` 参数保留未用；控车路由仅由服务/实体方法入口触发，无自动调用路径 |
| trip 回填 NotAuth 不写 poll_log | P2 | 与 energy 分支记录不对称 |
