# BYO-Agent 凭据提取与配置提示词模板（Agent Setup Prompt）

> 本仓库遵循 **零密钥 / 零设备拉取脚本** 原则，不内置厂商签名密钥、解密密钥或 `adb`/`root`/越狱拉取脚本。
> 如果你使用自己的本地 AI Agent（如 Claude Code、Codex、Antigravity、OpenCode、Oh My Pi 等），可直接复制下方提示词，让 Agent **只生成并运行本地脚本/工具**，帮你从本人设备或本地备份中整理出 `.env`（参考 [`.env.template`](../.env.template)）并完成离线与单次只读校验。

## 为什么严禁大模型直接读取或经手密钥/凭据？

所有涉及密钥、token、TEE 密钥池、VIN、UID 的读取、解密与写入操作，**必须完全通过本地脚本/工具闭环完成，禁止用 `cat` / `read` / `print` 灌入大模型对话上下文**，原因有两点：

1. **中转站泄密风险**：如果你通过第三方 API 中转站或云端模型服务调用 Agent，一旦凭据明文进入对话上下文或工具返回体，账号 token 与密钥材料就可能被留存在中转日志中，存在账号泄露风险。
2. **中转站自动脱敏会导致凭据损坏不可用**：部分 API 中转站或安全网关会自动识别并打码请求/响应中的 JWT、长 hex 密钥或敏感字段（例如替换成 `***` 或 `[REDACTED]`）；如果密钥经过模型上下文中转再由模型写回 `.env` / JSON，落盘后的密钥会被静默篡改破坏，导致签名或解密必然失败。

因此，正确的工作流是：**大模型只负责编写和触发本地脚本，脚本直接读源文件并原子写入 `0600` 目标文件，终端只打印脱敏后的存在性与状态结果。**

---

## 实测避坑与防鬼打墙经验教训（已内置到下方提示词）

### A. 提取与协议坑位
1. **先备份旧 `.env`，字段未齐备前严禁覆盖**：切换平台或重提时先备份现有 `.env` 至仓库外 `0600` 文件；字段有缺口时仅写 `staging/env.<platform>.partial`，避免把可用 `.env` 覆写成半成品，也不要在缺字段时浪费单次网络探针。
2. **脱敏范围覆盖文件名、键名、原始缓冲与 CLI 输出**：缓存文件名和 MMKV 键名可能嵌入 17 位 VIN / 8 位 UID，任何列表输出都需正则脱敏；严禁打印原始抓包/文件窗口文本（易带出坐标）；离线校验统一用 `check --redact --json` 与 `dry-run --redact`。
3. **跨平台 Token 形态不同，勿套错模板**：iOS App Group plist 中的 token 可能是 `XA\x01` 二次包裹后的 ~1440 字符 Base64 串，而运行时明文会话 token 可以是 ~968 字符的 HS256 JWT（header `{"type":1,"version":"1.0.0","alg":"HS256"}`，payload 仅含 `sub`）；且 V2/TEE 请求通过 `XP-Authorization` 信封承载双 token，**不一定会发送 `Authorization: Bearer ...` 头**。
4. **私有 PKI CA 链（`XPENG_CA_BUNDLE`）需完整 Root + Intermediate CA**：`apps.xiaopeng.com` 使用私有 PKI 且服务端可能仅发 leaf 证书；OpenSSL 验证要求链终止于自签名 Root CA（只配中间 CA 仍会报 `unable to get issuer certificate`）。必须保持 TLS 校验开启。
5. **宿主机指纹会触发 `invalid XP-Client`，需配置 `XPENG_CLIENT_INFO_JSON`**：默认 `DeviceProfile.detect()` 会上报 macOS/Linux 宿主机信息；需按平台填入非敏感设备属性 JSON（`di` 自动沿用 `XPENG_DEVICE_ID`，`t` 自动每请求刷新，**不填坐标 `gp`**）：
   - **iOS**：`"format": "ios"`（18 键字典序 + 尾部 `tz`）；
   - **Android**：`"format": "android"`（20 键 `di..gp` 原生序，**不带尾部 `tz`**；若实网报 `invalid XP-Client` 优先检查键集与是否多余 `tz`）。
6. **`XPENG_APP_NAME`（`XP-Brand`）与双端密钥隔离**：Android 与 iOS 的 `app_id`/`app_secret` 不可混用，`XP-Brand` 参与 HMAC 签名需与包内运行时值一致（如 `xiaopeng` vs `XPENG`）。
7. **Android 新版离线提取边界、现取 TEE 密钥池与 `device_id` 强绑定**：
   - 动态定位实际安装包名（如 `com.xiaopeng.mycarinfo`），不写死单一旧包名；
   - **无需从手机硬件 TEE 提取密钥池**：即使 `mmkv/tee` 中的 `XmartV1LocalKey0..9` 是 AndroidKeyStore 包装后的 32B 密文，`XPENG_TEE_KEYS_JSON` 可直接留空——运行时 `xpengmate live-poll` 会通过 `POST https://apps.xiaopeng.com/biz/v5/secure/teeIndiv4App` 按 `deviceId` 现取最新 10×16B 密钥池（不可缓存，信封不带 `tee_id` 段）；
   - **`device_id` 强绑定排障**：Android 端签发 token 绑定的是 `shared_prefs/device_id.xml.xml` 中的 32 位 hex `device_id`，而非 `files/INSTALLATION`。若 `XPENG_DEVICE_ID` 错配，真实有效 token 也会返回 `12010104`（对齐后会变为正常 `200` 或短时过期 `12010101`，随后可用 90 天 `refreshToken` 调 `/sso/app/v3/token/refresh` 自动续期）；
   - 长期自托管运行推荐为车辆授权独立**副账号（共享钥匙）**，避免与主力手机单会话互踢；更多实测与 Home Assistant 部署排障详见 [docs/DEPLOYMENT-LESSONS.md](DEPLOYMENT-LESSONS.md)。

### B. 防鬼打墙（Anti-Loop）硬纪律
1. **先花 1 秒验前置条件，再做耗时操作**：执行前先核对设备连接、备份完整性、目标文件/应用就绪状态，禁止在前提未就绪（如设备未连、文件不存在或应用处于静默/未登录状态）下反复空跑重扫描。
2. **有界重试 + 超时即熔断**：任何单个提取或解析步骤最多尝试 **2 种明确不同的假设**，单次命令超时或连续 2 次 0 命中必须**立刻停下并汇报根因**，严禁通过不断新建 `v2`/`v3`/`fast`/`watch` 变体脚本陷入无限循环。
3. **先离线解析已落盘产物，已命中即刻收口**：每次采样/导出落盘后，必须先离线跑完解析与协议核验（如按字段名、长度、信封结构交叉互证）；一旦已拿到所需字段，立刻进入 `.env` 写入与验证阶段，**禁止“数据已在盘上却回头重复采集”**。
4. **单次实网探针 + 必做收尾清理**：网络验证严格各 1 次、失败即停不重试；无论成功还是中止，结束前必须清理所有临时脚本（如 `/tmp/*.sh`）与临时进程，再输出最终脱敏结论。

---

## 中文提示词模板（直接复制发给你的本地 Agent · 适配 iOS 与 Android）

```text
请在本机协助我从我本人已连接的设备（或本地备份/导出文件）提取我本人小鹏账号的配置与凭据，自动识别平台（iOS 或 Android），并按 `.env.template` 的格式整理写入仓库根目录的 `.env`（`chmod 600`），随后完成对应平台的离线脱敏自检与单次只读冒烟测试。

严格纪律（必须逐条遵守，违背任何一条立即停手）：
1. 【禁止模型读取或打印任何凭据明文】所有密钥、token、refresh_token、app_secret、appgroup_key、MMKV 密钥、TEE 密钥池、真实 VIN、真实 UID、车牌与精确坐标，只准通过本地脚本或命令行工具在进程内直接提取、转换并落盘；严禁由模型读取明文文件，严禁向终端输出任何明文值或原始文本窗口（原因：① 第三方 API 中转站存在泄密风险；② 部分中转站会自动对密钥/token 脱敏打码，导致经模型上下文转手的凭据损坏不可用）。
   - 列举文件列表、MMKV/plist 键名或摘要时，也必须对路径/文件名/键名中嵌入的 17 位 VIN 与 8 位及以上数字 UID 做正则脱敏。
2. 【防鬼打墙 / 有界止损】
   - 先核对前置条件（设备连接、备份路径、目标文件就绪）再执行耗时操作，禁止在前提未就绪时反复空扫；
   - 任何单步解析或提取最多允许 **2 次不同假设尝试**，遇到超时、物理加密边界或 2 次无果必须**立即 fail-closed 停下并如实汇报根因**，严禁不断新建变体脚本或轮询哨兵自我循环；
   - 每次导出/落盘后先做本地离线解析与协议交叉验证，已拿到所需字段即刻进入下一步，禁止在数据已落盘后回头重复采集。
3. 【仅本人设备 + 全程只读 + 边界不越界】仅针对我本人设备、本人账号、本人车辆。严禁发送任何控车或写操作，保持 `XPENG_CONTROL_ENABLED='0'`；不关闭 TLS 校验；不做任何验证码/滑块/风控绕过；未经我另行明确授权，严禁向设备写入文件或插桩运行中进程。
4. 【备份保护 + 权限 + Git 卫生】
   - 所有临时原始文件放在仓库外的 `0700` 目录（如 `~/.config/xpengmate/staging/`），敏感文件设为 `0600`；
   - 修改前先将仓库根目录已有 `.env` 备份至 `~/.config/xpengmate/staging/env.bak`（`chmod 600`）；
   - **必填字段未齐备前，严禁覆盖现有可用的 `.env`**（先写入 `~/.config/xpengmate/staging/env.<platform>.partial` 并如实报告阻塞项）；
   - `.env` 已在 `.gitignore` 中忽略且未入 Git 时 `scripts/redline_scan.py` 会自动跳过；严禁执行 `git add -f .env` 或向 Git 跟踪文件写入真实值。

执行步骤（严格线性执行，不循环）：

Step 1（核对前置条件、识别平台并仅用本地脚本提取）：
- 先读取仓库内的 `.env.template` 确认全部键名与单引号格式，并确认我当前使用的是 **iOS** 还是 **Android** 以及本地备份/设备是否就绪。
- 若仓库已有 `.env`，先备份至 `~/.config/xpengmate/staging/env.bak`（`chmod 600`）。
- 在 `~/.config/xpengmate/staging/` 生成并执行本地只读提取/转换脚本，按平台走对应分支：
  - **公共静态参数与跨平台识别注意**：
    - 如我有本地自有 `.ipa` / `.apk` / `.dex`，可用 `scripts/extract/extract_from_package.py` 只读提取公开域名、`app_id` 等静态配置参数（不打印密钥明文）；注意 Android 与 iOS 的 `XPENG_APP_ID` / `XPENG_APP_SECRET` 相互独立，不可混用，且 `XPENG_APP_NAME`（`XP-Brand`）参与签名，需与包内运行时配置一致。
    - 不要用单一平台的 token 形态去否决另一平台：iOS plist 中 token 可能是 ~1440 字符的 `XA\x01` 二次包裹 Base64 串，而明文会话 token 可能是 ~968 字符的 HS256 JWT（`{"type":1,"version":"1.0.0","alg":"HS256"}`），且 V2/TEE 请求不一定发送 `Authorization: Bearer` 头。
  - **iOS 分支**（`XPENG_PLATFORM='ios'`、`XPENG_AUTH='manual'` 或 `device_file`；**离线最稳妥路线，无需越狱**）：
    - 优先走免越狱未加密本地备份：`xpengmate import-backup <ios-backup-dir> --staging ~/.config/xpengmate/staging`；
    - 若已有本人导出的 App Group `.plist` / `tee_store/`，结合 `scripts/extract/parse_ios_creds.py`（由本地环境变量/脚本传入 `XPENG_APPGROUP_KEY`）离线解析提取 `access_token`、`refresh_token`、`uid`、`vin`、`device_id`、`tee_id` 与 16 字节 `tee_keys`。
  - **Android 分支**（`XPENG_PLATFORM='android'`、`XPENG_AUTH='manual'`；内置 `AndroidDeviceFileSource` 为占位，统一写入 `.env`）：
    - 动态定位实际安装包名（如 `com.xiaopeng.mycarinfo` 等），不写死单一旧包名；
    - 在本地脚本中处理我本人已导出/已连接 Android 设备的 `files/mmkv/*`（含 `*.crc`）、`shared_prefs/*.xml` 与 `files/mmkv/tee`，结合 `scripts/extract/parse_mmkv.py` 与 `scripts/extract/extract_tee_mmkv.py`（不加 `--b64`）解析字段；
    - **TEE 密钥长度判据**：仅当 `mmkv/tee` 解出的单把密钥为 **16 字节** 时才写入 `XPENG_TEE_KEYS_JSON`；若为 **32 字节**（`SecretKeyPool` 仅接受 16 字节 AES-128-GCM 密钥），则先留空走单阶段签名降级路径验证；
    - **离线不可解边界（fail-closed 立刻停）**：若检测到新版 App 无软件双写池（缺 `XP_TOKEN_INSTANCE`）、`tee` 中 token 为 AndroidKeyStore 硬件包络密文、`shared_prefs` 全加密，或 APK 经 VMP 加固导致 `extract_from_package.py` 报 `likely_packed: true` 且候选为空——**立刻停止，不猜值、不反复尝试、不覆盖 `.env`、不发网络请求**，将已得字段写入 `staging/env.android.partial` 并汇报阻塞根因与可选路线（如改走 iOS 未加密备份）。
- **双域路由、私有 CA 与 `XP-Client` 客户端指纹**：
  - 按需配置 `XPENG_WIDGET_BASE_URL='https://apps.xiaopeng.com'`；
  - 若请求 `apps.xiaopeng.com` 遇到私有 PKI 证书校验失败，**严禁关闭 TLS 校验**——从本人合法证书源提取完整私有 CA 链（**Root CA + Intermediate CA**）写入 `~/.config/xpengmate/ca-bundle.pem` 并配置 `XPENG_CA_BUNDLE`；
  - 配置非敏感客户端属性 `XPENG_CLIENT_INFO_JSON`（单引号包裹，**严禁填坐标 `gp`**，`di` 自动沿用 `XPENG_DEVICE_ID`，`t` 自动每请求刷新）：
    - iOS：`"format":"ios"`（18 键字典序 + 尾部 `tz`）；
    - Android：`"format":"android"`（20 键 `di..gp` 原生序，**不带 `tz`**）。
- 仅当必填字段全部齐备时，由脚本原子写入仓库根目录 `.env` 并 `chmod 600 .env`；终端**只打印**平台、各字段存在性布尔值、长度、token 的 `sha256[:12]`、TEE 密钥字节长度与数量、`XPENG_CLIENT_INFO_JSON` 的键名列表。

Step 2（按对应平台做离线脱敏自检，仅 1 次）：
- 仅在必填字段齐备后执行（iOS 用 `--scheme ios --client-type 2`；Android 用 `--scheme android --client-type 1`）：
  set -a; . ./.env; set +a
  # iOS:
  xpengmate --scheme ios --client-type 2 check --redact --json
  xpengmate --scheme ios --client-type 2 dry-run --redact
  # Android:
  xpengmate --scheme android --client-type 1 check --redact --json
  xpengmate --scheme android --client-type 1 dry-run --redact
- 若 `problems` 非空，直接跳到 Step 4 清理并汇报，不跑 Step 3。

Step 3（单次只读网络探针与单次只读采集，各仅 1 次，失败即停不重试）：
- 仅在 Step 2 `problems: []` 时执行：
  set -a; . ./.env; set +a
  xpengmate --scheme <ios|android> --client-type <2|1> --db xpengmate.db doctor --redact --probe-network --json
- 若探针未报鉴权失败（非 401/403/12010101；注意 `energy` 路由返回非鉴权业务码如 300 仍代表签名通过），单次执行：
  xpengmate --scheme <ios|android> --client-type <2|1> --db xpengmate.db collect --no-trips --no-charging
- 任何请求失败立刻停止并跳到 Step 4，严禁重试或改参数再发第二轮。

Step 4（强制清理、红线复核与脱敏汇报）：
- 清理 `/tmp` 或临时目录中所有不再需要的临时脚本与辅助进程（仅保留我授权的 `0600` 备份与 `.env`）。
- 运行 `python3 scripts/redline_scan.py` 与 `git status --short`，确认 0 violations 且 `.env` / `xpengmate.db` 未被 Git 追踪。
- 用简洁表格仅汇报脱敏结果并立刻结束：① 平台、提取完整度（存在性+长度、token `sha256[:12]`、TEE 密钥长度）与 `check --redact` / `doctor` 状态；② 命中的 host、HTTP 状态码、业务 `code` 与响应 JSON 字段名结构；③ `xpengmate.db` 各表行数与对照 App 画面确认的单位量级（或明确阻塞根因）；④ 临时物清理确认。
```

---

## English Prompt Template (Copy-Paste for Your Own Local Agent · iOS & Android)

### Why Secrets Must Stay Strictly Inside Local Scripts (Never in LLM Context)

All reading, decryption, and writing of secrets (`access_token`, `refresh_token`, `app_secret`, `appgroup_key`, MMKV keys, TEE key pools, VIN, UID) **must be performed exclusively by local scripts/tools — never read or echoed into the LLM conversation context**:

1. **Relay / proxy leakage risk**: Third-party LLM API relays or cloud providers may log prompts and tool outputs, exposing your personal vehicle account tokens.
2. **Automatic secret redaction breaks credentials**: Some API relays automatically mask or rewrite JWTs, hex keys, or token-like strings (e.g. replacing them with `***`). If a secret passes through the model context before being written back to `.env`, the credential becomes silently corrupted and unusable.

### Real-World Pitfalls & Anti-Loop Guardrails Built In Below

- **Verify preconditions before heavy work**: Confirm device/backup readiness first; never spin in empty loops when prerequisites are missing.
- **Bounded retries & fail-closed circuit-breaker**: At most **2 distinct hypotheses** per extraction step; on timeout, hardware encryption boundary, or 2 misses, stop immediately and report root cause instead of spawning endless `v2`/`v3`/`watch` retry scripts.
- **Parse captured artifacts before re-capturing**: Always parse and cross-check already-dumped files offline before touching the device again; do not reject one platform's token format (e.g. ~968-char HS256 JWT) solely because another platform's stored copy uses a different envelope (e.g. ~1440-char `XA\x01`-wrapped Base64), and do not assume V2/TEE requests emit an `Authorization: Bearer` header.
- **Back up `.env`, never overwrite with partial credentials, redact filenames/keys/output, and always clean up**: Keep incomplete runs in `staging/env.<platform>.partial`, regex-redact 17-char VINs & 8+ digit UIDs even in filenames/key names, use `check --redact --json` and `dry-run --redact`, keep `XPENG_CA_BUNDLE` complete (Root + Intermediate CA) with TLS verification ON, set `XPENG_CLIENT_INFO_JSON` (`"format":"ios"` with `tz`, or `"format":"android"` 20-key without `tz`, no `gp`), and remove all temporary scripts/helper processes before exiting.

```text
Help me prepare local XPengMate credentials from my own device (or local backup/exported files), automatically adapting to my platform (iOS or Android), write them into `.env` in the repository root matching `.env.template` (`chmod 600`), and run platform-matched redacted offline + single read-only verification.

Strict Rules (stop immediately if any rule would be violated):
1. [ZERO LLM CONTEXT EXPOSURE] Never read, print, or echo any raw `access_token`, `refresh_token`, `app_secret`, `appgroup_key`, MMKV key, TEE key pool, real VIN, real UID, license plate, exact coordinates, or raw memory/buffer text into stdout or the conversation context. Only generate and run local scripts/tools that handle secrets end-to-end on disk (1. third-party LLM relays carry leakage risk; 2. some relays auto-redact secret strings, corrupting credentials if passed through model context). Also regex-redact any 17-char VINs or 8+ digit UIDs embedded in filenames or MMKV/plist key names.
2. [ANTI-LOOP / BOUNDED RETRIES]
   - Verify preconditions (device/backup readiness) before running heavy operations.
   - Allow at most **2 distinct hypotheses** for any extraction/parsing step; on timeout, hardware-keystore boundary, or 2 misses, fail closed immediately and report root cause — never iterate endless variant scripts or polling loops.
   - Always parse already-captured local files offline and cross-check protocol shapes before re-collecting; stop collecting the moment required fields are captured.
3. [OWN DEVICE, READ-ONLY & NO OVERREACH] Strictly my own device, account, and vehicle. Keep `XPENG_CONTROL_ENABLED='0'`, never issue mutating/control commands, never disable TLS verification, never bypass CAPTCHAs/sliders/anti-fraud controls, and never push files to or instrument a running app process without my separate explicit authorization.
4. [BACKUP, PERMISSIONS & GIT HYGIENE] Store temporary raw dumps in a `0700` directory outside this repo (e.g. `~/.config/xpengmate/staging/`). Back up any existing repo `.env` to `~/.config/xpengmate/staging/env.bak` (`chmod 600`) first. Never overwrite a working `.env` with incomplete credentials (write `staging/env.<platform>.partial` instead when blocked). `.env` is gitignored and skipped by `scripts/redline_scan.py` while untracked; never run `git add -f .env`.

Steps (strictly linear, no retry loops):
1. Read `.env.template` for exact variable names and single-quoted shell syntax, verify preconditions, back up existing `.env` if present, then generate and execute a local read-only script in `~/.config/xpengmate/staging/` matching my platform:
   - Static package config & cross-platform awareness: inspect my own `.ipa`/`.apk`/`.dex` with `scripts/extract/extract_from_package.py`. Keep iOS and Android `app_id`/`app_secret` strictly separate, verify `XPENG_APP_NAME` (`XP-Brand`, which enters HMAC signing), and do not reject valid tokens due to cross-platform format differences (iOS plist tokens may be ~1440-char `XA\x01`-wrapped Base64 whereas raw session tokens may be ~968-char HS256 JWTs, and V2/TEE requests may not emit `Authorization: Bearer`).
   - iOS (`XPENG_PLATFORM='ios'`, `--scheme ios --client-type 2`, recommended offline path requiring no jailbreak): prefer unencrypted Finder/iTunes backup (`xpengmate import-backup <backup-dir> --staging ~/.config/xpengmate/staging`) or parse my local App Group `.plist` / `tee_store/` via `scripts/extract/parse_ios_creds.py`.
   - Android (`XPENG_PLATFORM='android'`, `XPENG_AUTH='manual'`, `--scheme android --client-type 1`): discover the actual installed package name dynamically (e.g. `com.xiaopeng.mycarinfo`); inspect `files/mmkv/*`, `shared_prefs/*.xml`, and `files/mmkv/tee` via `scripts/extract/parse_mmkv.py` and `scripts/extract/extract_tee_mmkv.py` (without `--b64`). Populate `XPENG_TEE_KEYS_JSON` only if decoded keys are 16 bytes (leave unset if 32 bytes to test single-pass signing). If offline extraction hits a hard boundary (missing software MMKV token pool, AndroidKeyStore-wrapped token ciphertext, encrypted `shared_prefs`, or VMP-packed APK with 0 candidates), fail closed immediately — write `staging/env.android.partial` without overwriting `.env` and report the boundary cleanly.
   - Dual-host, private CA & `XP-Client`: set `XPENG_WIDGET_BASE_URL='https://apps.xiaopeng.com'`; for private PKI on `apps.xiaopeng.com`, supply a complete Root + Intermediate CA chain in `~/.config/xpengmate/ca-bundle.pem` (`XPENG_CA_BUNDLE`, TLS verification strictly ON); populate non-sensitive `XPENG_CLIENT_INFO_JSON` (no `gp` coordinates; `di` inherits `XPENG_DEVICE_ID`; `t` refreshes per request; `"format":"ios"` with `tz` for iOS, or `"format":"android"` 20-key without `tz` for Android).
   - Only when all required fields are ready, atomically write `.env` (`chmod 600`) and log only field presence booleans, lengths, token `sha256[:12]`, TEE key byte length/count, and `XPENG_CLIENT_INFO_JSON` key names.
2. Run platform-matched redacted offline validation once (only when all required fields are ready):
   set -a; . ./.env; set +a
   # iOS:     xpengmate --scheme ios --client-type 2 check --redact --json && xpengmate --scheme ios --client-type 2 dry-run --redact
   # Android: xpengmate --scheme android --client-type 1 check --redact --json && xpengmate --scheme android --client-type 1 dry-run --redact
   If `problems` is non-empty, jump straight to Step 4.
3. Only if Step 2 reports `problems: []`, run at most ONE read-only probe + ONE read-only collect (stop immediately on failure, no retries):
   set -a; . ./.env; set +a
   xpengmate --scheme <ios|android> --client-type <2|1> --db xpengmate.db doctor --redact --probe-network --json
   # If not an auth error (401/403/12010101), run one read-only collect pass:
   xpengmate --scheme <ios|android> --client-type <2|1> --db xpengmate.db collect --no-trips --no-charging
4. Clean up all temporary helper scripts/processes, run `python3 scripts/redline_scan.py` and `git status --short` to confirm 0 violations and a clean Git staging area, then report a concise sanitized summary table (field completeness, token `sha256[:12]`, matched host/HTTP/business code/JSON keys, DB row counts, verified unit scales or exact blockers, and cleanup confirmation) and stop.
```
