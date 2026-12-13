# 贡献指南

感谢你关注 xpeng-mate。本项目是小鹏车况采集器，所有贡献都必须遵守下面的凭据与脱敏红线。提交前请通读本文件。

> 本项目非官方，与小鹏汽车无关联。只接受针对**自有车辆数据**的工程改进。

## 1. 开发环境

Python 3.9+，推荐使用 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync --group dev
uv run --group dev pytest   # 仅核心：dev 组不含 HA harness，tests/test_ha_integration.py 被跳过
```

`uv sync` 会在项目根目录创建 `.venv/`（已被 `.gitignore` 忽略）。核心库只依赖标准库；AES 相关功能由可选依赖 `cryptography` 提供，见 `pyproject.toml`。

> **注意**：上面的 `uv run --group dev pytest` 只覆盖核心测试。Home Assistant 集成测试在该环境中被跳过，通过不代表集成已验证。正式的两套命令见 §2，两套都必须运行。

## 2. 测试

项目有两套测试环境，**必须分开运行**，不要合并到同一个虚拟环境或同一条命令中：

- **核心测试**：标准库 + `cryptography`，不依赖 Home Assistant。

  ```bash
  make check       # 等价于核心测试 + 仓库卫生门禁 + 红线扫描
  make check-mqtt  # 带 paho-mqtt 的 MQTT 定向测试
  make test-ha     # Home Assistant 真实 harness 集成测试
  ```

  或直接分环境执行：

  ```bash
  uv run --with pytest --with cryptography python -m pytest tests
  ```

- **Home Assistant 集成测试**：依赖 `pytest-homeassistant-custom-component`，该 harness 锁定了自身的 pytest 版本，**不要**额外加 `--with pytest`。

  ```bash
  uv run --with cryptography --with pytest-homeassistant-custom-component python -m pytest tests/test_ha_integration.py --asyncio-mode=auto
  ```

两套都必须在提交前通过。PR 中请注明你分别在哪个环境、哪个命令下运行过。

## 3. 代码风格约定

- **标准库优先。** 能用标准库完成的事情不引入第三方包。
- **不新增运行时依赖，除非有书面论证。** 在 PR 描述中说明：为什么标准库做不到、依赖的维护状态、许可证、是否可选（优先放进 extra）。
- **fail-closed。** 无法从证据确证的协议细节（字段名、签名顺序、字节序、头部大小写等）直接报错，**不猜测**。错误猜测会触发小鹏服务端风控，可能导致账号被锁。
- **显式报错。** 使用项目已有的异常类型（如 `ConfigurationError`、`NotAuthenticatedError`），给出可操作的错误信息，不静默回退。未知配置值直接报错，不要 fallback。
- **不伪造证据。** 实现依据必须是可复现的抓包、真机实测或已记录的逆向结论；在代码注释或文档中标注证据来源与等级。
- **保持现有模式。** 新代码沿用已有模块的结构与命名，不要建立第二套约定。
- 不要为了通过测试而削弱断言、跳过测试或加入吞异常的兜底。

## 4. 红线与脱敏

以下内容**禁止**出现在任何提交（代码、测试 fixture、文档、示例、截图、日志）中：

- 真实 VIN、车牌、手机号、邮箱、坐标；
- token、refresh token、cookie、JWT、MQTT 口令、设备凭据；
- 真实的 App Group 目录内容、plist、TEE 密钥池；
- 内网 IP、个人绝对路径（如 home 目录下的路径）；
- 32 位以上的十六进制串、UUID 形态的设备标识，除非是明确标注的公开常量或文档示例。

测试 fixture 必须使用占位值（如 `TEST-VIN-*`、文档示例 UUID）。应用内嵌的静态常量的政策见 `docs/SANITIZATION.md` 第 4 节。

提交前运行红线扫描：

```bash
python scripts/redline_scan.py
```

退出码 `0` 表示工作树干净；非 `0` 表示存在未被豁免的命中数，必须修复后再提交。扫描器只输出命中的类别与位置，不输出命中文本。**不要**为了通过扫描而修改 `scripts/redline_allow.tsv`，新增豁免必须在 PR 中说明理由并获得维护者同意。

如果你不慎把凭据提交到了本地提交或分支中，请不要只是删除文件——历史仍然保留。请立即按 [SECURITY.md](SECURITY.md) 的方式通知维护者，并轮换相关凭据。

## 5. 提交与 PR 清单

提交信息建议使用 Conventional Commits 风格（`feat:`、`fix:`、`docs:`、`test:`、`refactor:`）。

提交 PR 前请确认：

- [ ] 核心测试命令已在本地通过；
- [ ] Home Assistant 集成测试命令已在本地通过（如改动涉及 `custom_components/` 或 `tests/test_ha_integration.py`，必须运行；否则请注明未涉及）；
- [ ] 红线扫描 `python scripts/redline_scan.py` 退出码为 `0`；
- [ ] 没有提交 `.env`、`*.plist`、凭据 JSON、数据库文件、报表 HTML 或 `artifacts/` 下的内容；
- [ ] 新增或修改的行为有对应测试；
- [ ] 文档（README / `docs/`）与行为保持一致；
- [ ] 如新增依赖，PR 描述中已给出论证；
- [ ] PR 描述使用了 `.github/PULL_REQUEST_TEMPLATE.md`。

## 6. 报告问题

- 普通 bug 与功能需求：使用 Issue 模板。
- 安全问题：**不要**开公开 Issue，请按 [SECURITY.md](SECURITY.md) 通过 GitHub 私密渠道报告。
- 提交 Issue 时，请不要粘贴任何凭据、token 或含凭据的日志。

## 7. 许可

提交贡献即表示你同意你的改动以本项目的 [MIT 许可证](LICENSE) 发布。

## 8. 项目边界政策

贡献必须维持产品边界，越界改动将被拒绝：

- **控车边界**：控车能力仅限操作者对其**本人车辆**的显式动作；不得添加针对第三方车辆/账号的控制路径、静默自动控车，或绕过服务端校验的能力。
- **本地优先**：不得添加云端代采集、账号托管或向作者/第三方传输数据的路径。
- **自有账号**：不得添加针对第三方账号的登录自动化（短信/密码流程）、凭据窃取或共享机制。
- **无规避扩展**：不得添加针对他人系统的访问控制规避能力。
- 边界相关的结构性变更须在 PR 描述中单独论证必要性。
