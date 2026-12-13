# XPengMate 开发与门禁目标。
# 命令与 .github/workflows/ci.yml 逐字同源；改 CI 时同步改这里（或反之）。
# test-ha 注意：harness 锁定 pytest 版本，勿加 --with pytest（同 ci.yml 注释）。

.PHONY: help test test-ha test-hygiene redline check check-mqtt charge

help: ## 列出常用开发与验收目标
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

test: ## 核心离线测试（对齐 ci.yml jobs.core）
	uv run --with pytest --with cryptography python -m pytest tests -q -p no:cacheprovider

test-ha: ## Home Assistant 真实 harness 集成测试（对齐 ci.yml jobs.ha）
	uv run --with cryptography --with pytest-homeassistant-custom-component python -m pytest tests/test_ha_integration.py -q -p no:cacheprovider --asyncio-mode=auto

test-hygiene: ## 仓库卫生、二进制白名单、.gitignore 自洽、死链与 License 一致性门禁
	uv run --with pytest python -m pytest tests/test_repo_hygiene.py -q -p no:cacheprovider

redline: ## 脱敏红线扫描（对齐 ci.yml jobs.redline）
	python3 scripts/redline_scan.py

check: test redline ## 本地默认门禁：核心测试（含卫生门禁）+ 红线扫描

check-mqtt: ## 带 paho-mqtt 扩展的 MQTT 定向测试
	uv run --with pytest --with cryptography --with paho-mqtt python -m pytest tests/test_mqtt_client.py tests/test_mqtt_daemon.py tests/test_mqtt_inbound.py tests/test_mqtt_sub.py tests/test_mqttpub.py -q -p no:cacheprovider

charge:
	@printf '\033[1;36m[XPengMate]\033[0m 电量已补满 100%%（精神层面的）—— 车在楼下充着电，SQLite 在 NAS 里攒着数据，这波稳了。\n'
