## 变更说明

<!-- 这个 PR 做了什么，为什么要做。关联的 Issue 请写 `Closes #N`。 -->

## 变更类型

- [ ] 缺陷修复（fix）
- [ ] 新功能（feat）
- [ ] 文档（docs）
- [ ] 重构 / 测试 / 工程（refactor / test / chore）
- [ ] 涉及凭据、签名、鉴权或协议细节（请在下方说明证据来源）

## 测试

请在本地实际运行后勾选。未涉及的环境请注明原因。

- [ ] 核心测试已运行：`uv run --with pytest --with cryptography python -m pytest tests`
- [ ] Home Assistant 集成测试已运行（分环境单独跑）：`uv run --with cryptography --with pytest-homeassistant-custom-component python -m pytest tests/test_ha_integration.py --asyncio-mode=auto`
- [ ] 本 PR 未涉及 `custom_components/`，HA 集成测试不适用（如未勾选上一项，请说明）

## 红线与脱敏

- [ ] 红线扫描已运行：`python scripts/redline_scan.py`，退出码为 `0`
- [ ] 本 PR 不包含任何 token、cookie、plist、密钥、真实 VIN、车牌、手机号、邮箱、坐标、内网地址或个人绝对路径
- [ ] 测试 fixture 使用的是占位值
- [ ] 没有提交 `.env`、凭据 JSON、数据库文件、报表 HTML 或 `artifacts/` 下的内容
- [ ] 没有修改 `scripts/redline_allow.tsv`；如确需新增豁免，已在下方说明理由

## 依赖

- [ ] 未新增依赖
- [ ] 新增依赖，理由见下方（标准库为何不足、许可证、是否可选）

## 补充说明

<!-- 设计取舍、需要审阅者特别关注的位置、已知限制。 -->

- [ ] (Optional) 本次提交期间没有因为忘了插充电枪而在地库原地罚站
