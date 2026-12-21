# 脱敏政策（SANITIZATION）

本文件定义红线类别、扫描器用法、良性豁免政策与发布前清洗状态。文中不含任何红线取值：类别以描述表示，精确字面量仅存于维护者的私有清单，不入库。

## 1. 红线类别

扫描器按下表检测。形态正则覆盖形态可识别的类别；精确字面量类别仅在传入 `--literals` 私有清单时才被检测，扫描器对其报告类别为 `LIT`。

| 编号 | 类别 | 检测方式 |
| --- | --- | --- |
| R1 | 真实 VIN（特定地区前缀） | 私有字面量清单 |
| R2 | 任意 17 位 VIN 形态（须同时含字母与数字） | 形态正则 |
| R3 | 指定账号 UID | 私有字面量清单 |
| R4 | 车牌（省份简称 + 字母 + 5 位） | 形态正则 |
| R5 | 地理坐标对（小数点后 4 位以上） | 形态正则 |
| R6 | 私网 IPv4 | 形态正则 |
| R7 | 绝对家目录路径（`/Users/…`、`/home/…`、Windows 用户目录） | 形态正则 |
| R8 | 主机名、用户名、旧项目名 | 私有字面量清单 |
| R9 | JWT 形态 token | 形态正则 |
| R10 | 大陆手机号形态（11 位） | 形态正则 |
| R11 | 32 位以上十六进制串（密钥、签名、设备 ID） | 形态正则 |
| R12 | 应用内嵌静态常量（见第 4 节） | 私有字面量清单 |
| R13 | UUID 形态的设备或会话标识 | 形态正则 |
| R14 | 已知固定密钥值 | 私有字面量清单 |
| R15 | 测试用地理坐标夹具 | 私有字面量清单 |

任意 VIN 形态由 R2 覆盖，R1 仅检测特定地区前缀。未提供 `--literals` 时，R1、R3、R8、R12、R14、R15 不在检测范围内；扫描通过不代表这些类别已经检查。

## 2. 扫描器用法

扫描器为 `scripts/redline_scan.py`，仅使用 Python 标准库。

```bash
# 自检：每个形态在合成样本上命中，良性样本保持静默。退出码 0 为通过。
python3 scripts/redline_scan.py --self-test

# 扫描工作树。退出码为未豁免的违规数（上限 125）；0 为通过。
python3 scripts/redline_scan.py

# 精确字面量复核。私有清单每行一个字面量，不入库。
python3 scripts/redline_scan.py --literals "$PRIVATE_LITERALS"
```

| 选项 | 默认值 | 说明 |
| --- | --- | --- |
| `--root DIR` | 仓库根目录 | 被扫描的目录树 |
| `--allow FILE` | `scripts/redline_allow.tsv` | 豁免表；`/dev/null` 表示空表 |
| `--literals FILE` | 无 | 私有精确字面量清单，每行一个，命中类别记为 `LIT` |
| `--self-test` | — | 每个形态须在合成样本上命中，良性样本须静默 |

- **排除范围**：目录 `.git`、`.venv`、`venv`、`__pycache__`、`.pytest_cache`、`.ruff_cache`、`.mypy_cache`、`htmlcov`、`artifacts`、`.eggs` 及 `*.egg-info`，文件 `uv.lock`。在 Git 仓库内执行常规扫描时，未被 Git 追踪（`git ls-files` 不含）的本地私有文件（`.env`、`.env.*`、`credentials*.json`、`creds*.json`、`*.plist`、`*.db` 及 `.dotai/`/`.omp/` 等本地 Agent 目录）会自动跳过，便于操作者在仓库根目录直接保留 `.env` 运行；但模板文件（`.env.template` / `.env.example`）与任何被 `git add` 追踪的文件**绝不跳过**，传入 `--strict` 或在非 Git 目录下（如 `git archive` 历史复扫）亦严格全量扫描。扫描器自身不被扫描，因为其合成样本在运行时拼接。
- **输出**：`allowed` 行表示在豁免额度内的命中；`VIOLATION` 行给出类别、位置与匹配长度；末行为 `raw hits`、`allowed`、`violations` 汇总。匹配文本从不输出。

## 3. 良性豁免目录

豁免表 `scripts/redline_allow.tsv` 是本节政策的执行形式，格式为 `类别<TAB>相对路径<TAB>最大豁免数<TAB>理由`。下表登记的命中均为测试向量或公开常量，不是车主数据。

| 类别 | 路径 | 最大豁免数 | 理由 |
| --- | --- | ---: | --- |
| R11 | `src/xpengmate/signing.py` | 1 | 公开常量：空 JSON 请求体的 MD5（iOS 回退路径） |
| R11 | `tests/test_crypto_signing.py` | 6 | 测试向量：SHA-256 摘要与 NIST AES-GCM 向量 |
| R11 | `tests/test_http_cli.py` | 1 | 测试夹具：占位设备 ID |
| R13 | `tests/test_credentials.py` | 3 | 测试夹具：文档示例 UUID 与哨兵 UUID |
| R11 | `.github/workflows/hacs.yml` | 2 | 固定版本的 GitHub Action 提交 SHA（`hacs/action`、`home-assistant/actions/hassfest`） |

**严格零命中口径：**

- **工作树**：通过条件为违规数为 0。命中只有在类别与路径同时匹配豁免表、且数量不超过最大豁免数时才计为允许；表外的类别或路径、超出额度的命中一律为违规。
- **历史复扫**：使用空豁免表（`--allow /dev/null`），要求零命中。历史中的任何命中均为违规，不沿用工作树的豁免。
- **车主数据不可豁免**：凭据、token、VIN、UID、设备标识、TEE 密钥池等任何形态的命中，均不得列入豁免表。
- **增补豁免**：新增或修改豁免条目须在 PR 中说明理由并获得维护者同意。不得为通过扫描而修改豁免表或扫描器。

## 4. 应用内静态常量与零密钥政策（R12，二类政策）

自 v0.4.0 起，本仓库遵循**零密钥**政策：**不分发**任何解密密钥、签名密钥或盐值（零 `app_secret`、零 `salt.key`、零 App Group/MMKV 解密密钥、零用户令牌）。

- **保留范围**：`src/xpengmate/constants.py` 仅保留公开生产 API 域名（`PRODUCTION_BASE`）与运行时环境变量名（`XPENG_APPGROUP_KEY`），不含任何密钥字面量。
- **用户侧注入**：解密本人设备 App Group plist、MMKV 或计算请求签名所需的全部应用级与用户级参数，均由使用者通过 [`scripts/extract/extract_from_package.py`](../scripts/extract/extract_from_package.py) 从本人合法持有的 IPA / APK / 设备备份中在本地离线提取，并于运行时通过命令行参数、环境变量、本地 `0600` 配置文件或加密 Vault 注入。
- **集中与披露**：公开常量仅允许出现在 `src/xpengmate/constants.py`；政策与来源说明与 [NOTICE](../NOTICE) §1 保持 100% 一致。
- **边界**：车主凭据（token、refresh token、uid、VIN、设备 ID、TEE 密钥池）与厂商密钥材料均按红线处理，禁止入库。

## 5. 新增代码与文档的脱敏策略

- **示例占位**：示例一律使用占位值，如 `<access_token>`、`<vin>`、`TEST-VIN-0001`、`uid 10000000`、测试坐标夹具。测试所需的 VIN 形态值在运行时拼接生成，源码中不出现 VIN 形态字面量。
- **环境模板**：`.env.template`（及兼容保留的 `.env.example`）的所有取值为尖括号占位并以单引号包裹（可被 `sh` 直接 source，亦可被 `docker compose` 读取），敏感键默认注释；复制生成的 `.env` 已在 `.gitignore` 中忽略。
- **忽略规则**：`.gitignore` 排除 `.env`、凭据 JSON（`credentials*.json`、`creds*.json`、`*.credentials.json`）、plist、数据库、HTML 报表与 `artifacts/`。使用自定义 `--out` 路径写出的报表不在排除之列，需操作者自行忽略。
- **真值清单**：精确字面量清单由维护者本地保管，仓库内只保存类别与形态正则。

## 6. 发布前清洗

**发布前清洗已执行。** 工作树与 git 历史均已完成脱敏清洗，**历史敏感项：0**。

清洗方法：使用 `git filter-repo` 或等效工具，按私有字面量清单替换或删除，并清理分支、标签、reflog 与远端引用。

历史复扫方法：对每个提交导出快照并以空豁免表扫描，每个提交均须零违规。

```bash
T="artifacts/tmp-history-scan"   # 位于仓库内且已被 .gitignore 排除
for c in $(git rev-list --all); do
  rm -rf "$T" && mkdir -p "$T" && git archive "$c" | tar -x -C "$T"
  python3 scripts/redline_scan.py --root "$T" --allow /dev/null --literals "$PRIVATE_LITERALS" \
    || echo "FAIL at $c"
done
rm -rf "$T"
```
