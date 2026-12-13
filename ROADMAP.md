# 路线图

短版状态账：只记有证据出处的已完成与待办，不设时间表、不编造排期。能力边界以 [README 能力矩阵](README.md#能力矩阵) 为准。

## 当前态

- **v0.4.0 已就绪**（全仓及完整 Git 历史零解密密钥、内置轻量 Web 看板、TeslaMate 级纯离线 SVG 图表、`daemon` / CLI 全量接线、HACS & hassfest 10/10 绿灯、移动端研究文档与 APK/IPA 静态自提取工具集），详见 [CHANGELOG.md](CHANGELOG.md)。

## 已完成线

| 线 | 状态 | 证据出处 |
| --- | --- | --- |
| 核心采集 / SQLite `raw_json` / 统计报表 / iOS 备份导入 / Vault | 已落地 | [docs/core.md](docs/core.md)、[docs/architecture.md](docs/architecture.md) |
| 内置轻量 Web 看板（`xpengmate serve` + Docker `--profile web`） | 已落地 | `src/xpengmate/server.py`、`docker-compose.yml`、`tests/test_v04_upgrades.py` |
| HTML 报表纯离线 SVG 图表（四轮胎压趋势 / 充电曲线 / 行程离线轨迹） | 已落地 | `src/xpengmate/webreport.py`、`tests/test_webreport.py`、`tests/test_v04_upgrades.py` |
| 地理围栏 + GCJ-02↔WGS84 + `vehicle_states` 经纬度列 + `geofence` CLI | 已落地 | `src/xpengmate/geofence.py`、`src/xpengmate/storage.py`、`src/xpengmate/cli.py` |
| `TokenRefresher`（`daemon --auto-refresh`）与 `LoginFlow`（`xpengmate login`） | 库级与 CLI 接线已落地 | `src/xpengmate/auth/refresh.py`、`src/xpengmate/auth/login.py`、`src/xpengmate/cli.py` |
| MQTT 发布 + 自有 broker 订阅（胎压回填、回执喂 `CarLink`、指数退避） | 已落地（unverified 边界） | `src/xpengmate/mqtt_sub.py`、`src/xpengmate/mqtt_inbound.py`、`src/xpengmate/mqtt_reconnect.py` |
| 控车前置判据与安全闸门（8 服务 + `lock`/`climate`/`switch` + `ControlGate` + 值方向确认） | 代码已落地，真发待核定 | `src/xpengmate/control_gate.py`、`src/xpengmate/car_link.py`、`docs/DEVICE-WINDOW-RUNBOOK.md` |
| Grafana 4 盘（含四轮胎压）+ `xpengmate sync-pg` + Docker Compose 自托管栈 | 已落地 | `src/xpengmate/pg_sync.py`、`grafana/dashboards/states.json`、`docker-compose.yml` |
| Home Assistant `sqlite` 只读桥接 + HACS & hassfest CI（10/10）+ 中英双语 | 已落地 | `custom_components/xpeng_mate/`、`.github/workflows/hacs.yml`、`README.en.md` |
| 移动端协议研究文档、APK/IPA 自提取脚本与真机窗口准备脚本 | 已落地 | [docs/research/README.md](docs/research/README.md)、[scripts/extract/README.md](scripts/extract/README.md)、`scripts/device_window_prep.py` |

## 待办（真机窗口与协议闭合项）

- **车端 MQTT 订阅取证**：使用 `python3 scripts/device_window_prep.py init --out <0700-dir>` 建暂存目录后，按 [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md) 第 2 节确认车厂 broker / topic / 鉴权形状与胎压真实单位。
- **控车路由真机核定与实发传输**：按 [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md) 第 3 节核定路由请求形状与响应 `code` 语义，确认后再评估实发 HTTP 传输实现。
- **真机标定 `unconfirmed` 量程与单位**：确认 `battery_soc`（0–100 或 0–1）、里程、能耗与胎压单位，并将结果同步至 `stats`、`webreport` 与 HA 实体。
- **实网刷新/登录传输对接与 Android 自动加载器**：在本人设备窗口验证实网刷新与登录响应封装，并按需补齐 `auth/android.py` 自动加载器。
