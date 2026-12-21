# Local Credential Storage & Self-Extraction Pipeline

How the mobile clients persist **your own** logged-in session locally, and how
to import those files safely into `xpeng-mate` (`0600` JSON or encrypted
`xpengmate vault`) without leaking secrets into Git or logs.

## 1. Recommended Path: Unencrypted iOS Local Backup (Zero Jailbreak)

On iOS, the App Group cookie preference file (`group.xiaopeng.cookie.plist`)
is included in standard local Finder / iTunes / `idevicebackup2` backups.

```text
iPhone (logged into official app)
  └─► Unencrypted local backup (Finder / idevicebackup2)
        └─► xpengmate import-backup <backup-dir> --staging ./xpengmate-extracted
              └─► (optional) xpengmate --credentials ./xpengmate-extracted/credentials.json import-vault --profile default
```

### What `group.xiaopeng.cookie.plist` Contains

The plist holds `kXPAppGroupCookiesKey*` entries (both primary and widget
copies), including:

- `kXPAppGroupCookiesKeyAccessToken` / `kXPAppGroupCookiesKeyRefreshToken`
- `kXPAppGroupCookiesKeyUid` / `kXPAppGroupCookiesKeyVin`
- `kXPAppGroupCookiesKeyWidgetTeeSecretKeyString` (JSON list of Base64 16-byte
  AES keys used by `XP-Authorization`)

Values are AES-ECB/PKCS7 encrypted with a NUL-padded static key string.
`xpengmate import-backup` parses `Manifest.db`, locates the App Group plist
automatically, decrypts the entries offline, and writes a `0600` credentials
file. For manual inspection of a standalone plist or dump directory, use
[`scripts/extract/parse_ios_creds.py`](../../scripts/extract/parse_ios_creds.py)
with `--appgroup-key "$XPENG_APPGROUP_KEY"` (redacted by default).

> **Tip**: Delete or encrypt the temporary Finder backup after sealing your
> credentials into `xpengmate vault`.

## 2. Other Local Device Exports (User-Prepared Files + BYO-Agent Prompt)

`xpeng-mate` is strictly a **local file consumer**: this repository does **not** ship automated `adb`/`root` or `ssh`/jailbreak pulling scripts. Prepare files from your own device using whatever method fits your OS and device setup, then pass those local files into the pure-format parsers (`scripts/extract/parse_mmkv.py`, `scripts/extract/extract_tee_mmkv.py`, `scripts/extract/parse_ios_creds.py`) or straight into a `0600` `credentials.json` / `.env` / Vault.

Typical local file formats if you inspect your own device export:

| Layer | Format | Pure-File Inspector in `scripts/extract/` |
|---|---|---|
| Plaintext XML preferences | Standard XML (`shared_prefs`) | Any local XML/text tool |
| Business MMKV stores | Tencent MMKV (`*.crc` + varint KV; optional `--crypt-key <hex>`) | `parse_mmkv.py <local-mmkv-dir>` |
| Security MMKV (`tee`) | Append-only MMKV v3 KV log | `extract_tee_mmkv.py --path <local-tee-file>` |
| Standalone iOS App Group `.plist` | Apple plist (optional `--appgroup-key "$XPENG_APPGROUP_KEY"`) | `parse_ios_creds.py <local-plist>` |

### Copy-Paste Prompt for Your Own AI Agent (Generate Local Script, Zero Plaintext Echo)

If you use your own local AI coding agent (Claude Code, Codex, Antigravity, OpenCode, etc.), paste the prompt below so it **only generates a local extraction/import script** tailored to your environment and loads credentials into `0600` files without printing secrets back into the conversation context:

```text
You are helping me configure my self-hosted XPengMate telemetry collector for my own vehicle and account.

Rules:
1. Do NOT print, echo, or return any raw token, refresh_token, app_secret, appgroup_key, TEE key, VIN, or UID into stdout or the conversation context.
2. Only generate a local Python/shell helper script (outside the Git repository, in a 0700 directory) that reads the local backup or device files I provide and writes a 0600 JSON file matching XPengMate's credentials schema:
   {
     "access_token": "...",
     "refresh_token": "...",
     "uid": "...",
     "vin": "...",
     "device_id": "...",
     "app_id": "...",
     "app_secret": "...",
     "tee_id": "...",
     "tee_keys": {"keys": [{"key": "<base64-16B-key>"}]}
   }
3. Prefer the no-jailbreak unencrypted iOS Finder/iTunes backup path (`xpengmate import-backup <backup-dir> --staging <0700-dir>`) when available; otherwise help me convert the local files I already exported from my own device using `scripts/extract/{extract_from_package,parse_ios_creds,parse_mmkv,extract_tee_mmkv}.py`.
4. After writing `~/.config/xpengmate/credentials.json` (mode 0600) or sealing it with `xpengmate import-vault`, verify offline with:
   `xpengmate --credentials ~/.config/xpengmate/credentials.json check`
   and confirm `python3 scripts/redline_scan.py` reports 0 violations inside the repo.
```

## 3. Supplying App Constants & Credentials to `xpeng-mate`

`xpeng-mate` separates **runtime user credentials** from code:

- Store tokens, `uid`, `vin`, `device_id`, `secret_keys`, and any user-supplied
  `app_id` / `app_secret` in `~/.config/xpengmate/credentials.json` (`chmod 600`)
  or an encrypted Vault (`xpengmate import-vault` / `xpengmate vault-status`).
- Never commit `credentials.json`, `.env`, `*.plist`, `*.mmkv`, or `*.db` files.
- Before any commit or issue report, run `python3 scripts/redline_scan.py` and
  confirm `0 violations`.
