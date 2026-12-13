# Extracting Static Configuration from Your Own APK / IPA

> **Zero-Key / Method-Only Policy**
> `xpeng-mate` **never distributes** vendor production secrets or decryption
> keys (`appSecret`, `salt.key`, App Group / MMKV encryption keys, TEE key
> pools, or user tokens). For every encryption, signing, and string-encoding
> layer inside the mobile apps, this repository provides **only the algorithm
> specification and pure-format inspection scripts** so you can extract
> configuration from **your own** local `.apk` / `.ipa` / device backup.

## 1. Encryption, Signing & Encoding Layers — Method & Tool Map

| Layer | Format / Algorithm | Script / Module | Key Source (Not Bundled) |
|---|---|---|---|
| **Package static signals** (hosts, REST paths, `app_id`, candidate config labels) | Standard ZIP, `Info.plist`, RN JS bundles, uncompressed Dalvik `classes*.dex` string pool | [`scripts/extract/extract_from_package.py`](../../scripts/extract/extract_from_package.py) | User's own `.apk` / `.ipa` / `.dex` |
| **Hex-char-array string encoding** (e.g. `BBKeyMap` pattern) | ASCII/UTF-16 hex-digit array → UTF-8 text | `extract_from_package.py --decode-hex-array` | User supplies the array read from their own package |
| **iOS App Group `.plist` encryption** | AES-128/256-ECB + PKCS#7, NUL-padded static key string | [`scripts/extract/parse_ios_creds.py`](../../scripts/extract/parse_ios_creds.py) (`--appgroup-key` / `XPENG_APPGROUP_KEY`) | User supplies key at runtime |
| **Android MMKV encryption** | Tencent MMKV `.crc` random IV (`version >= 3`) + AES-128/256-CFB-128 | [`scripts/extract/parse_mmkv.py`](../../scripts/extract/parse_mmkv.py) (`--crypt-key <hex>`) | User supplies instance key hex at runtime |
| **Android MMKV `tee` container** | Append-only MMKV v3 KV log (last-write-wins) | [`scripts/extract/extract_tee_mmkv.py`](../../scripts/extract/extract_tee_mmkv.py) (`--path`) | User's own local dump (fingerprints only by default) |
| **HTTP request signing & `XP-Authorization`** | Two-pass HMAC-SHA256 + AES-128-GCM binary envelope | [`docs/research/signing-and-authz.md`](signing-and-authz.md) / `src/xpengmate/{signing,authz}.py` | User's own `app_secret`, session tokens & TEE key pool in `0600` JSON or Vault |

## 2. What `extract_from_package.py` Does (and Does Not Do)

| Capability | Behavior |
|---|---|
| Standard archive & metadata reading | Reads `Info.plist`, unencrypted `.plist`/`.json`/JS bundles, and standard Dalvik `classes*.dex` string pools (pure stdlib, read-only, offline) |
| Configuration signal discovery | Extracts API gateway origins (`https://*.xiaopeng.com`), REST path families (`/sp-vowner-mapp/...`, `/sso/app/...`), App Group names, MMKV instance names, and candidate `app_id` / `app_secret` neighbors (redacted by default) |
| Hex-char-table decoding | `--decode-hex-array` converts user-supplied hex-digit string arrays into UTF-8 text (zero hardcoded vendor offsets or literals) |
| Local `0600` config generation | `--emit-env` / `--emit-json` writes a `0600` local template pre-filled with discovered static parameters and clear `<placeholders>` for your personal tokens |
| DRM / Packer boundary | **Never circumvents FairPlay DRM or unpacks commercial shells.** If an IPA Mach-O binary has `LC_ENCRYPTION_INFO(_64)` `cryptid != 0`, or an APK carries packer stub indicators, the script reports this explicitly and skips encrypted binary sections |

## Usage Examples

```bash
# 1. Inspect your own local IPA (read-only, redacted by default)
python3 scripts/extract/extract_from_package.py /path/to/app.ipa --json

# 2. Inspect your own local APK or uncompressed DEX file
python3 scripts/extract/extract_from_package.py /path/to/app.apk --json
python3 scripts/extract/extract_from_package.py /path/to/classes.dex --json

# 3. Generate a local 0600 .env or credentials.json skeleton (never commit it)
python3 scripts/extract/extract_from_package.py /path/to/app.apk \
  --full \
  --emit-env ~/.config/xpengmate/.env \
  --emit-json ~/.config/xpengmate/credentials.json

# 4. One-shot IPA + unencrypted iOS Finder backup -> complete 0600 .env & credentials.json
python3 scripts/extract/extract_from_package.py /path/to/app.ipa \
  --full \
  --backup /path/to/ios-backup-dir \
  --appgroup-key "$XPENG_APPGROUP_KEY" \
  --emit-env ~/.config/xpengmate/.env \
  --emit-json ~/.config/xpengmate/credentials.json

# 5. Decode a hex-encoded character array you read from your own config/plist
python3 scripts/extract/extract_from_package.py \
  --decode-hex-array '["36","31","36","32"]' --full
```

## Combining Package Metadata with Your User Session

1. Extract static package fields (`XPENG_BASE_URL`, `XPENG_APP_ID`,
   `XPENG_APP_SECRET`) from your own package into `~/.config/xpengmate/.env`
   (`chmod 600`).
2. Extract your personal session (`access_token`, `refresh_token`, `uid`, `vin`,
   `device_id`, TEE key pool) from your own unencrypted iOS Finder backup:
   ```bash
   xpengmate import-backup /path/to/ios-backup-dir --staging ./xpengmate-extracted
   ```
3. Seal everything into an encrypted Vault and verify offline without touching
   the network:
   ```bash
   xpengmate --credentials ~/.config/xpengmate/credentials.json check
   xpengmate --credentials ~/.config/xpengmate/credentials.json dry-run
   ```
