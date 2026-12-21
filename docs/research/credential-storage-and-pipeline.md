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

### Copy-Paste Prompt for Your Own AI Agent (Generate Local Script, Zero Plaintext Exposure)

If you use your own local AI coding agent (Claude Code, Codex, Antigravity, OpenCode, etc.), see the full bilingual template in [`docs/AGENT-SETUP-PROMPT.md`](../AGENT-SETUP-PROMPT.md) or paste the prompt below.

> **Why secrets must stay strictly inside local scripts/tools (never read into LLM context)**:
> 1. Third-party API relays or cloud LLM providers may log context, creating credential leakage risk.
> 2. Some API relays automatically redact/mask JWTs and long hex keys (`***`), which silently corrupts credentials if they pass through model context before being written to `.env` or JSON.

```text
You are helping me configure my self-hosted XPengMate telemetry collector for my own vehicle and account.

Rules:
1. Keep all secrets (access_token, refresh_token, app_secret, appgroup_key, MMKV keys, TEE keys, VIN, UID) strictly inside local scripts/tools — do NOT read raw secret files into model context and do NOT print or echo secrets to stdout (prevents both API relay leakage and relay auto-redaction corrupting keys).
2. Only generate a local Python/shell helper script (in a 0700 staging dir outside the repo) that reads the local backup or device files I provide and writes a 0600 `.env` (following `.env.template`, gitignored and skipped by `redline_scan.py` while untracked) or `~/.config/xpengmate/credentials.json` matching XPengMate's credentials schema:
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
3. Adapt to my platform:
   - iOS (`XPENG_PLATFORM='ios'`, `--scheme ios --client-type 2`): prefer unencrypted Finder/iTunes backup (`xpengmate import-backup <backup-dir> --staging <0700-dir>`) or parse local App Group `.plist` via `scripts/extract/parse_ios_creds.py`.
   - Android (`XPENG_PLATFORM='android'`, `XPENG_AUTH='manual'`, `--scheme android --client-type 1`): parse my locally exported `shared_prefs/*.xml`, `files/mmkv/*`, and `files/mmkv/tee` via `scripts/extract/{parse_mmkv,extract_tee_mmkv}.py`.
   - Static package parameters (both platforms): inspect my own `.ipa`/`.apk` via `scripts/extract/extract_from_package.py`.
4. After writing `.env` (mode 0600) or sealing via `xpengmate import-vault`, verify offline with:
   `set -a; . ./.env; set +a && xpengmate --scheme <ios|android> --client-type <2|1> check --json`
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
