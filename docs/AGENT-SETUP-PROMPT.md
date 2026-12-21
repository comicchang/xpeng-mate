# BYO-Agent 凭据提取与配置提示词模板（Agent Setup Prompt）

> 本仓库遵循 **零密钥 / 零设备拉取脚本** 原则，不内置厂商签名密钥、解密密钥或 `adb`/`root`/越狱拉取脚本。
> 如果你使用自己的本地 AI Agent（如 Claude Code、Codex、Antigravity、OpenCode、Oh My Pi 等），可直接复制下方提示词，让 Agent **只生成并运行本地脚本/工具**，帮你从本人设备或本地备份中整理出 `.env`（参考 [`.env.template`](../.env.template)）并完成离线与单次只读校验。

## 为什么严禁大模型直接读取或经手密钥/凭据？

所有涉及密钥、token、TEE 密钥池、VIN、UID 的读取、解密与写入操作，**必须完全通过本地脚本/工具闭环完成，禁止用 `cat` / `read` / `print` 灌入大模型对话上下文**，原因有两点：

1. **中转站泄密风险**：如果你通过第三方 API 中转站或云端模型服务调用 Agent，一旦凭据明文进入对话上下文或工具返回体，账号 token 与密钥材料就可能被留存在中转日志中，存在账号泄露风险。
2. **中转站自动脱敏会导致凭据损坏不可用**：部分 API 中转站或安全网关会自动识别并打码请求/响应中的 JWT、长 hex 密钥或敏感字段（例如替换成 `***` 或 `[REDACTED]`）；如果密钥经过模型上下文中转再由模型写回 `.env` / JSON，落盘后的密钥会被静默篡改破坏，导致签名或解密必然失败。

因此，正确的工作流是：**大模型只负责编写和触发本地脚本，脚本直接读源文件并原子写入 `0600` 目标文件，终端只打印脱敏后的存在性与状态结果。**

---

## 中文提示词模板（直接复制发给你的本地 Agent · 适配 iOS 与 Android）

```text
请在本机协助我从我本人已连接的设备（或本地备份/导出文件）提取我本人小鹏账号的配置与凭据，自动识别平台（iOS 或 Android），并按 `.env.template` 的格式直接写入仓库根目录的 `.env`（`chmod 600`），随后完成对应平台的离线自检与单次只读冒烟测试。

严格纪律（必须逐条遵守）：
1. 【禁止模型读取凭据明文】所有密钥、token、refresh_token、app_secret、appgroup_key、MMKV 密钥、TEE 密钥池、真实 VIN、真实 UID、车牌与精确坐标，只准通过本地脚本或命令行工具在进程内直接提取、转换并落盘；严禁由模型读取明文文件，严禁向终端输出或对话上下文打印任何明文值（原因：① 第三方 API 中转站存在泄密风险；② 部分中转站会自动对密钥/token 脱敏打码，导致经模型上下文转手的凭据损坏不可用）。
2. 【仅本人设备 + 全程只读】仅针对我本人设备、本人账号、本人车辆。严禁发送任何控车或写操作，保持 `XPENG_CONTROL_ENABLED='0'`；不关闭 TLS 校验；不做任何验证码/滑块/风控绕过。
3. 【文件权限与 Git 卫生】临时提取的原始文件放在仓库外的 `0700` 目录（如 `~/.config/xpengmate/staging/`），最终仅写入仓库根目录的 `.env`（`chmod 600`；`.env` 已在 `.gitignore` 中忽略，且未入 Git 追踪时 `scripts/redline_scan.py` 会自动跳过）。严禁执行 `git add -f .env` 或向 Git 跟踪文件写入真实值。

执行步骤：
Step 1（识别平台并仅用本地脚本提取写入 `.env`）：
- 先读取仓库内的 `.env.template` 确认全部键名与单引号格式，并确认我当前使用的是 **iOS** 还是 **Android**（以及我提供的本地文件或已连接设备类型）。
- 在 `~/.config/xpengmate/staging/` 生成并执行本地只读提取/转换脚本，按平台走对应分支：
  - **公共静态参数**：如我有本地自有 `.ipa` / `.apk` / `.dex`，可用 `scripts/extract/extract_from_package.py` 只读提取公开域名、`app_id` 等静态配置参数（全流程不打印密钥明文）。
  - **iOS 分支**（设置 `XPENG_PLATFORM='ios'`、`XPENG_AUTH='manual'` 或 `device_file`）：
    - 优先走免越狱未加密本地备份：`xpengmate import-backup <ios-backup-dir> --staging ~/.config/xpengmate/staging`；
    - 若已有本人导出的 App Group `.plist` / `tee_store/`，结合 `scripts/extract/parse_ios_creds.py`（由本地环境变量/脚本传入 `XPENG_APPGROUP_KEY`）离线解析并写入 `.env`。
  - **Android 分支**（设置 `XPENG_PLATFORM='android'`、`XPENG_AUTH='manual'`；因内置 `AndroidDeviceFileSource` 为占位，统一将解析出的字段直接写入 `.env`）：
    - 在本地脚本中处理我本人已导出/已连接 Android 设备的 `shared_prefs/*.xml`、`files/mmkv/*`（含 `*.crc`）与 `files/mmkv/tee`；
    - 结合 `scripts/extract/parse_mmkv.py`（加密实例在本地脚本内传入 `--crypt-key`）与 `scripts/extract/extract_tee_mmkv.py` 解析 `access_token`、`refresh_token`、`uid`、`vin`、`device_id`、`tee_id`、`tee_keys` 并直接写入 `.env`。
- 目标 `.env` 字段（单引号包裹）：
  - `XPENG_PLATFORM`（`ios` 或 `android`）、`XPENG_AUTH='manual'`
  - `XPENG_ACCESS_TOKEN`、`XPENG_REFRESH_TOKEN`、`XPENG_UID`、`XPENG_VIN`、`XPENG_DEVICE_ID`
  - `XPENG_APP_ID`、`XPENG_APP_NAME='XPENG'`、`XPENG_APP_SECRET`
  - `XPENG_TEE_ID`、`XPENG_MAGIC_NUMBER='XA'`、`XPENG_TEE_KEYS_JSON`（JSON 以单引号包裹）
  - 按需补充：`XPENG_WIDGET_BASE_URL='https://apps.xiaopeng.com'`、`XPENG_CA_BUNDLE`（如提取到私有中间 CA 证书）、`XPENG_EXTRA_HEADERS_JSON`（如提取到附加网关头）
- 脚本写入 `.env` 后执行 `chmod 600 .env`（如顺带生成本地 `credentials.json` 也设为 `0600`），终端只打印“平台、字段存在性布尔值与长度”，绝不打印原值。

Step 2（按对应平台加载 `.env` 做离线自检）：
- 在仓库根目录执行（iOS 用 `--scheme ios --client-type 2`；Android 用 `--scheme android --client-type 1`）：
  set -a; . ./.env; set +a
  # iOS:
  xpengmate --scheme ios --client-type 2 check --json
  xpengmate --scheme ios --client-type 2 dry-run
  # Android:
  xpengmate --scheme android --client-type 1 check --json
  xpengmate --scheme android --client-type 1 dry-run
- 确认必填字段齐备、`XP-Signature` 与 `XP-Authorization` 正常构造且输出已脱敏。

Step 3（单次只读网络探针，最多 1 轮，失败即停不重试）：
- 带对应平台的 `--scheme` / `--client-type` 执行：
  set -a; . ./.env; set +a
  xpengmate --db xpengmate.db doctor --probe-network --json
- 若探针通过，单次执行 `xpengmate --db xpengmate.db collect --no-trips --no-charging`（按平台带对应 `--scheme` / `--client-type`）验证落库。

Step 4（红线复核与脱敏汇报）：
- 运行 `python3 scripts/redline_scan.py` 与 `git status --short`，确认 0 violations 且 `.env` / `xpengmate.db` 未出现在 Git 待提交列表。
- 仅向我汇报脱敏结果：① 平台与 `check` / `doctor` 各检查项状态；② 命中的 host、HTTP 状态码、业务 `code` 与响应 JSON 字段名结构（无真实值）；③ 对比我手机 App 画面确认的单位量级（如 `battery_soc` 是 0–100 还是 0–1，里程/续航/能耗单位）。
```

---

## English Prompt Template (Copy-Paste for Your Own Local Agent · iOS & Android)

### Why Secrets Must Stay Strictly Inside Local Scripts (Never in LLM Context)

All reading, decryption, and writing of secrets (`access_token`, `refresh_token`, `app_secret`, `appgroup_key`, MMKV keys, TEE key pools, VIN, UID) **must be performed exclusively by local scripts/tools — never read or echoed into the LLM conversation context**:

1. **Relay / proxy leakage risk**: Third-party LLM API relays or cloud providers may log prompts and tool outputs, exposing your personal vehicle account tokens.
2. **Automatic secret redaction breaks credentials**: Some API relays automatically mask or rewrite JWTs, hex keys, or token-like strings (e.g. replacing them with `***`). If a secret passes through the model context before being written back to `.env`, the credential becomes silently corrupted and unusable.

```text
Help me prepare local XPengMate credentials from my own device (or local backup/exported files), automatically adapting to my platform (iOS or Android), write them into `.env` in the repository root matching `.env.template` (`chmod 600`), and run platform-matched offline + single read-only verification.

Strict Rules:
1. [ZERO LLM CONTEXT EXPOSURE] Never read, print, or echo any raw `access_token`, `refresh_token`, `app_secret`, `appgroup_key`, MMKV key, TEE key pool, real VIN, real UID, license plate, or exact coordinates into stdout or the conversation context. Only generate and run local scripts/tools that handle secrets end-to-end on disk (1. third-party LLM relays carry leakage risk; 2. some relays auto-redact secret strings, corrupting credentials if passed through model context).
2. [OWN DEVICE & READ-ONLY ONLY] Strictly my own device, account, and vehicle. Keep `XPENG_CONTROL_ENABLED='0'`, never issue mutating/control commands, never disable TLS verification, and never bypass CAPTCHAs, sliders, or anti-fraud controls.
3. [PERMISSIONS & GIT HYGIENE] Store temporary raw dumps in a `0700` directory outside this repo (e.g. `~/.config/xpengmate/staging/`). Write the final `0600` `.env` in the repo root (`.env` is gitignored and skipped by `scripts/redline_scan.py` while untracked). Never run `git add -f .env`.

Steps:
1. Read `.env.template` for exact variable names and single-quoted shell syntax, then generate and execute a local script in `~/.config/xpengmate/staging/` matching my platform:
   - Static package config (both platforms): inspect my own `.ipa`/`.apk`/`.dex` with `scripts/extract/extract_from_package.py`.
   - iOS (`XPENG_PLATFORM='ios'`, `--scheme ios --client-type 2`): prefer unencrypted Finder/iTunes backup (`xpengmate import-backup <backup-dir> --staging ~/.config/xpengmate/staging`) or parse my local App Group `.plist` / `tee_store/` via `scripts/extract/parse_ios_creds.py`.
   - Android (`XPENG_PLATFORM='android'`, `XPENG_AUTH='manual'`, `--scheme android --client-type 1`): parse my exported `shared_prefs/*.xml`, `files/mmkv/*`, and `files/mmkv/tee` via `scripts/extract/parse_mmkv.py` and `scripts/extract/extract_tee_mmkv.py`, writing all resolved fields directly into `.env`.
   Log only field presence booleans and lengths; `chmod 600 .env`.
2. Run platform-matched offline validation in the repo root:
   set -a; . ./.env; set +a
   # iOS:     xpengmate --scheme ios --client-type 2 check --json && xpengmate --scheme ios --client-type 2 dry-run
   # Android: xpengmate --scheme android --client-type 1 check --json && xpengmate --scheme android --client-type 1 dry-run
3. Run at most one read-only probe (stop on failure, do not retry loop):
   set -a; . ./.env; set +a
   xpengmate --db xpengmate.db doctor --probe-network --json
   # If healthy, run one read-only collect pass with the matching --scheme / --client-type:
   # xpengmate --db xpengmate.db collect --no-trips --no-charging
4. Run `python3 scripts/redline_scan.py` and `git status --short` to confirm 0 violations and a clean Git staging area. Report only sanitized metadata (platform, check statuses, matched host/HTTP status/business code/JSON key names, and verified unit scales).
```
