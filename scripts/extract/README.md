# Self-Extraction Scripts (`scripts/extract/`)

Pure-stdlib, offline-first utilities for inspecting and extracting **your own**
session artifacts from devices or backups you own.

> **Sanitization & Redline Policy**
> - Zero hardcoded secrets, app signing keys, decryption keys, real tokens, UIDs, VINs, or personal paths.
> - Default output is **redacted** (prefix + length + `sha256[:16]`). Pass `--full` / `--b64` only when piping into a local `0600` file or `xpengmate import` / `vault`.
> - Zero network I/O beyond explicit `--run` `adb`/`ssh` commands against your own local device.
> - Never commit extracted dumps, JSON files, or backups into Git (`.gitignore` excludes `*.plist`, `*.mmkv`, `*.db`, `*.env`, `credentials.*`).

## Tools

| Script | Purpose | Dependencies |
|---|---|---|
| [`extract_from_package.py`](extract_from_package.py) | Read-only static inspector for your own `.apk` / `.ipa` / `.dex` (extracts API hosts, REST paths, App Group/MMKV names, candidate config fields, `0600` `.env`/JSON template emission; detects FairPlay/packer stubs honestly) | Python 3.8+ stdlib |
| [`parse_mmkv.py`](parse_mmkv.py) | Parse Tencent MMKV files (varint KV stream + `.crc` integrity check + optional user-supplied `--crypt-key <hex>` AES-128/256-CFB decryption) | Python 3.8+ stdlib |
| [`extract_tee_mmkv.py`](extract_tee_mmkv.py) | Inspect MMKV `tee` container layout, append-log key generations, entropy & SHA-256 fingerprints, optional `0600` JSON export | Python 3.8+ stdlib |
| [`parse_ios_creds.py`](parse_ios_creds.py) | Inspect iOS App Group `.plist` (with optional `--appgroup-key` AES-ECB decryption), `tee_store` binary structure triage, and keychain dump filtering | Python 3.8+ stdlib |
| [`device_pull_manifest.py`](device_pull_manifest.py) | Generate read-only `adb` / `ssh` pull commands for your own Android/iOS device (`--dry-run` by default; writes SHA-256 manifest on `--run`) | Python 3.8+ stdlib |

## Quick Examples

```bash
# 1. Inspect an unencrypted iOS Finder/iTunes backup directly (recommended, zero jailbreak)
xpengmate import-backup /path/to/backup-udid --out ~/.config/xpengmate/credentials.json

# 2. Preview read-only device pull commands (dry-run only)
python3 scripts/extract/device_pull_manifest.py --platform android --dry-run
python3 scripts/extract/device_pull_manifest.py --platform ios --dry-run

# 3. Parse an Android MMKV file (redacted by default; pass your own key hex if encrypted)
python3 scripts/extract/parse_mmkv.py /path/to/mmkv_dir --json
python3 scripts/extract/parse_mmkv.py /path/to/encrypted_mmkv --crypt-key <HEX_KEY>

# 4. Inspect an Android MMKV tee container
python3 scripts/extract/extract_tee_mmkv.py --path /path/to/mmkv/tee --show-all

# 5. Inspect an iOS App Group plist or dump directory (supply key via flag or env)
python3 scripts/extract/parse_ios_creds.py /path/to/group.xiaopeng.cookie.plist \
  --appgroup-key "$XPENG_APPGROUP_KEY"
```

See [`docs/research/`](../../docs/research/README.md) for the protocol specification,
storage layout, and self-extraction methodology.
