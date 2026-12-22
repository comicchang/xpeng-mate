# 实测与生产部署经验教训（Deployment & Live Telemetry Lessons）

本文档沉淀 `xpeng-mate` 在真实车辆只读采集、令牌自动续期与 Home Assistant 生产部署中踩过的全部关键坑位与已验证解法，便于后续运维与二次排障，避免重复踩坑。

> 遵循本仓库安全红线：本文不含任何个人凭据、真实 VIN/UID、车牌、坐标或内网 IP；涉及设备控车的功能保持默认 `fail-closed`。

---

## 1. 协议签名与 TEE 密钥池实测教训

| 现象 / 错误码 | 真正根因 | 已验证解法 |
| --- | --- | --- |
| `12110005`（`无效的appId或签名数据`） | Canonical 签名参数拼接使用了 `;` 而非 `&`（或 `XP-Brand` 与包内常量不一致） | [signing.py](../src/xpengmate/signing.py) 统一用 **`&`** 拼接排序后的 `XP-*` 参数（无尾 `&`）；`XP-Brand` 保持与对应平台一致（如 `xiaopeng`） |
| Android 离线 `mmkv/tee` 的 `XmartV1LocalKey0..9` 为 32B 密文，误以为缺 TEE 密钥无法构造 `XP-Authorization` | 离线存储的 32B 密文受 AndroidKeyStore 保护，但**根本无需从手机硬件提取 TEE 密钥** | 每次请求前直接调用 `POST https://apps.xiaopeng.com/biz/v5/secure/teeIndiv4App`（body `{}`，仅需外层 `XP-Signature`、无需 `XP-Authorization`），用 `AES-128-ECB(MD5(deviceId))` 解出 10 组 16B 明文密钥（见 [cloud_live.py](../src/xpengmate/cloud_live.py) 与 [authz.py](../src/xpengmate/authz.py)） |
| `12110009`（信封解不开） | ① 缓存复用了旧的 `teeIndiv4App` 密钥池；② 在 `XP-Authorization` 信封头中写入了 `tee_id` 段 | ① 密钥池**严禁缓存**，服务端只认最近一次下发的池，每次请求现取；② 构造信封时保持 `tee_id=""`（省略 `teeId` 长度与字节段） |
| `12010104`（`登录状态已过期`）与 `12010101` 的分界 | Token 与 **`deviceId` 强绑定**：`12010104` 往往不是 token 失效，而是 `XPENG_DEVICE_ID` 与签发该 token 时的 `device_id` 不一致（例如 Android 误读了 `files/INSTALLATION` 而非 `shared_prefs/device_id.xml.xml` 中的 32 位 hex `device_id`） | 先对比空 token（预期 `12010103`）与真 token 的返回码；出现 `12010104` 优先核对 `device_id` 是否对齐。对齐后若返回 `12010101` 才属于正常的短时 `accessToken`（约 2.5 小时）过期，直接用 90 天 `refreshToken` 调 `POST /sso/app/v3/token/refresh` 即可无感续期 |
| 续期响应 `code=200` 但旧解包器报 `version=1` 失败 | 客户端上行 `XP-Authorization` 为 `XA\x02`，但服务端响应返回的令牌信封为 `XA\x01` + PKCS#7 填充，且只能用**当次请求**的密钥池解开 | 使用 [authz.py](../src/xpengmate/authz.py) 的 `unwrap_envelope` / `unwrap_jwt`（兼容 `version in (1, 2)` 与 PKCS#7 去填充），解出明文 `eyJ...` JWT 后**立即 `0600` 原子写回** `.env` |
| 主力手机与自托管采集端频繁互相顶号 | 小鹏主账号默认单会话互斥 | 为车辆授权一个**独立小鹏副账号（共享钥匙）**专供自托管采集端使用，与主力手机彻底隔离 |

---

## 2. 实时车况 MQTT（`service_type=19 / cmd_type=2`）实测教训

1. **实时全车快照优先走云端 MQTT 而非 HTTP widget 接口**：
   - `POST https://apps.xiaopeng.com/biz/v5/widget/vehicle/state` 在部分环境易返回 `500`；
   - 稳定路径为先通过现取密钥池双层签名调用 `POST https://apps.xiaopeng.com/biz/v5/mqtt/createMqttAccount/app` 获取短期 MQTT 账密，再连接 `iot-app.xiaopeng.com:8883`（标准 TLS + 账密认证，**无需 mTLS 客户端证书**，TLS 校验保持开启）。
2. **MQTT 建连与查询报文的两处关键细节**：
   - MQTT 3.1.1 `CONNECT` flags 必须设置 **`0xC2`**（Username `0x80` | Password `0x40` | CleanSession `0x02`）；漏设账密标志会导致 broker 返回 `CONNACK rc=5`（Not Authorized）；
   - `clientId` 须附加客户端版本后缀（如 `<clientId>:2.0:V5.19.0:com.xpengmobile`）；
   - 订阅 `Xmart/Msg/User/<uid>` 与 `Xp/Msg/Push/<deviceId>` 后，向 `Xmart/Send/User/<uid>` 发布只读 `service_type=19, msg_type=2, msg_content={"cmd_type": 2}`；车端会先回一条**不含 `instant`** 的受理确认帧，随后返回带完整 `instant` / `interval` 的第二段快照，采集端必须跳过首段确认帧继续等待完整快照。
3. **字段语义与边界陷阱（已固化进 [cloud_live.py](../src/xpengmate/cloud_live.py) 与单测）**：
   - **充电中判据**：`instant.charge.charging_state` 是多态枚举（实车空闲态可出现 `15` 等非零值），**不可**简单按 `bool(charging_state)` 判定；须以 `time_to_complete_charge_min > 0` 或 `charging_state == 1` 为准；插枪状态独立读取 `charge_gun_status > 0`。
   - **门锁与空调三态**：`driver_door_lock_st` 与 `hvac_on` 可能出现 `-1` 等未同步哨兵值，须严格仅认 `1`（开/已锁）与 `0`（关/未锁），其余一律保留 `None`（HA 显示 `unknown`），严禁将 `-1` 误判为“未锁”。
   - **四轮胎压与冬季零下车内温度**：四轮胎压过滤 `<= 0` 及协议无效哨兵 `701`，原值落库不强行假设单位（界面保留 raw 标注）；车内温度须优先读取浮点字段 `instant.hvac.hvac_inner_temp_float`（允许真实冬季零下 `-1.0 °C / -1.5 °C`，有效范围 `-60..100 °C`），避免旧整数字段把真实 `-1 °C` 误当作 `-1` 无效哨兵丢弃。
   - **档位、车窗、后备箱与充电功率实车校准**：实车静止锁车报文实证——① `instant.drive.shift_state=4` 为 **P 档（驻车）**（非行驶！切勿用 `shift_state > 0` 判行驶，应与 `car_igon_state`/`car_power_state` 联动，仅 `1/2/3` 视为非 P 档）；② `instant.window.*_window_position` 为**闭合百分比**（`100` = 全关，`0..99` = 开启/未关严，`255` 为无效哨兵）；③ 新版 `door.trunk_ajar_st_new` 使用 `1` = 关闭、`2` = 开启（旧字段 `trunk_ajar_st` 为 `0` 关 / `1` 开）；④ `interval.charge.power` 为瞬时功率（静止为 `0.0`，而 `charge_rate` 静止时为 `-1.0` 哨兵），应优先读取 `power >= 0`。
4. **双坐标系基准（GCJ-02 vs WGS-84）不可混用**：
   - `interval.drive` 在 `coordType == 2` 时上报的是中国大陆 **GCJ-02（火星坐标）**；
   - **数据库列 `vehicle_states.latitude/longitude` 与 HA 原生实体属性 `latitude/longitude`** 应统一存为 **WGS-84**（经 [geofence.py](../src/xpengmate/geofence.py) `gcj02_to_wgs84` 转换），确保 Home Assistant 原生 `map` 卡片（OpenStreetMap）、Grafana GeoMap 与标准 GPX 轨迹**零偏移**；
   - **高德地图等国内地图跳转外链** 必须读取原始 **GCJ-02** 属性（`gcj02_latitude` / `gcj02_longitude`，由 [transport.py](../custom_components/xpeng_mate/transport.py) 从 `raw_json` 透出），严禁把 WGS-84 坐标直接塞进高德链接，否则会偏移 300–500 米。

---

## 3. Home Assistant 与宿主机生产部署教训

1. **凭据与私有 CA 链严格三隔离**：
   - `.env` 与私有 PKI CA 链（`ca-bundle.pem`，需包含完整 **Root CA + Intermediate CA**）应存放在 **HA `/config` 之外、且任何 Git 仓库之外** 的专用目录（如 `~/.config/xpengmate/`，目录 `0700`、`.env` `0600`），避免被 HA `auto_backup` 打包、被 `/config/www` 静态暴露或被运维仓库误提交；
   - 将 `.env` 从开发机迁移到目标服务器时，**务必同步复制 `ca-bundle.pem` 并修正 `.env` 中的 `XPENG_CA_BUNDLE` 路径**，否则目标机启动即报 CA 文件不存在。
2. **解耦架构：外部 `systemd` 采集 + HA 只读 SQLite 桥接 + TimescaleDB/Grafana 归档**：
   - 在宿主机部署 `xpengmate live-poll --env-file ... --db .../xpengmate.db --geofence-file .../geofences.json --loop --interval 60 --idle-interval 600`（如独立 `systemd` 服务，安装代码与 HA 配置目录分离，默认 `UMask=0022` 以便 HA 容器只读读取 WAL/SHM，同时 `.env` 续期写回在代码内强制 `0600` 原子替换；脚本内部通过 `Path(__file__).resolve().parent` 解析源码目录，避免迁移安装路径后失效）；
   - HA 侧使用 `custom_components/xpeng_mate` 的 `transport: sqlite` 模式只读轮询 `xpengmate.db`（每 60 秒读取最新状态行与 `raw_json`），**无需在 HA 内保存任何小鹏账号 token**，且全部控车服务保持 `fail-closed` 保护；
   - 长期历史遥测通过独立 `systemd` timer（如每 15 分钟）执行 `xpengmate pg-sync` 增量同步至 TimescaleDB / PostgreSQL 供 Grafana 消费，与 SQLite 采集解耦。
3. **Home Assistant 主题、地理围栏与 Grafana 11 常见坑位**：
   - **先停 HA 再改 `.storage/`**：切勿在 Home Assistant 运行中手工修改 `.storage/core.config`、`.storage/core.config_entries` 或 `.storage/lovelace_dashboards` 再重启，否则 HA 优雅退出时会用内存快照覆盖磁盘修改；改前务必先备份；
   - **HA `zone.home` 坐标系与 `device_tracker` 对齐**：中国大陆若早年直接把国内地图（GCJ-02）经纬度填进了 `zone.home`，而 `xpeng-mate` 统一输出 **WGS-84**，300–500 m 的坐标系偏移会导致车辆停在家却被判为 `not_home`；须将 `zone.home` 校准为标准 WGS-84（如用 OpenStreetMap 取点），并保持 `geofences.json` 与 `zone.home` 同源 WGS-84；
   - **HA 视图级主题 `modes:` 对比度陷阱**：在 Lovelace 视图级指定 `theme:` 时，若主题仅靠 `modes: {light, dark}` 切换，部分浏览器/客户端可能落回 `modes.light` 导致卡片文字白底白字；推荐拆为独立命名主题（如 [xpeng-cockpit.yaml](../homeassistant/themes/xpeng-cockpit.yaml) 的 `xpeng-cockpit` 与 `xpeng-cockpit-light`）全量显式声明前景色与表面色 token；
   - **Grafana 11 Provisioning 环境变量语法**：Grafana 11 数据源配置文件（如 [datasources.yml](../grafana/provisioning/datasources.yml)）**不支持** Bash 默认值语法 `${VAR:-default}`（会导致 `no PostgreSQL user name specified`），须统一使用 `$VAR` 并在 Docker Compose / `.env` 中显式注入；
   - **Storage 仪表盘命名约束**：HA `DashboardsCollection` 校验要求自定义仪表盘 `url_path` 必须包含连字符 `-`（如 `xpeng-mate`），对应存储文件为 `.storage/lovelace.<id>`；
   - **实体 ID 以 `core.entity_registry` 为准**：HA 按英文 `strings.json` 名称生成实体 ID（如 `sensor.xpeng_vehicle_battery_level`、`sensor.xpeng_vehicle_remaining_range`、`binary_sensor.xpeng_vehicle_lock`），而非按 `translation_key` 猜测；编写 Lovelace 卡片与自动化前务必先核对实际注册表（尤其注意 `binary_sensor.*_lock` 的标准 HA 极性：`off` = 已锁、`on` = 未锁）；
   - **二进制门禁兼容**：单元测试引用 `custom_components/xpeng_mate/transport.py` 时如无需 `homeassistant` 依赖，可通过 `importlib.util.spec_from_file_location` 独立加载，避免在无 HA 依赖的纯核心 CI 环境中触发 `ModuleNotFoundError: homeassistant`；
   - **HA `2026.12` 向前兼容观察**：预检发现 [climate.py](../custom_components/xpeng_mate/climate.py) 的 `_attr_temperature_unit` / `current_temperature` / `target_temperature` 在 HA `2026.12` 仍完全可用，但 HA 提示将在 `2027.11` 废弃并建议迁移至 `native_*` 属性（后续随最低支持 HA 版本升级统一迁移）。
