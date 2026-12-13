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
        └─► xpengmate import-backup <backup-dir> --out ~/.config/xpengmate/credentials.json
              └─► (optional) xpengmate vault seal --in ~/.config/xpengmate/credentials.json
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

## 2. Alternative Path: Android Local App Storage (Rooted Device You Own)

On Android (`com.xiaopeng.mycarinfo`), local state is split across three
storage layers under `/data/data/com.xiaopeng.mycarinfo/`:

| Layer | Path | Format | Notes |
|---|---|---|---|
| SharedPreferences | `shared_prefs/*.xml` | Plaintext XML | Non-secret preferences & metadata |
| Business MMKV stores | `files/mmkv/*` + `*.crc` | Tencent MMKV (protobuf varint KV) | Some instances are plaintext; encrypted instances use AES-128-CFB with an instance crypt key |
| Security MMKV (`tee`) | `files/mmkv/tee` | Append-only MMKV v3 | Holds local key pool (`XmartV1LocalKey0..9`), `tee_id`, and AndroidKeyStore-wrapped blobs (hardware KeyStore RSA keys cannot be exported offline) |

### Read-Only Extraction Workflow

1. Preview the exact read-only `adb` pull commands (dry-run by default):
   ```bash
   python3 scripts/extract/device_pull_manifest.py --platform android --dry-run
   ```
2. Run locally into a `0700` directory outside the Git repository, then inspect
   MMKV files with redacted output:
   ```bash
   python3 scripts/extract/parse_mmkv.py /path/to/mmkv_dir
   # For an encrypted MMKV instance, pass the key hex you obtained from your own app build:
   python3 scripts/extract/parse_mmkv.py /path/to/mmkv_instance --crypt-key "$MY_MMKV_KEY_HEX"
   ```
3. Inspect the `tee` container's key-pool generations and SHA-256 fingerprints:
   ```bash
   python3 scripts/extract/extract_tee_mmkv.py --path /path/to/mmkv/tee --show-all
   ```

## 3. Supplying App Constants & Credentials to `xpeng-mate`

`xpeng-mate` separates **runtime user credentials** from code:

- Store tokens, `uid`, `vin`, `device_id`, `secret_keys`, and any user-supplied
  `app_id` / `app_secret` in `~/.config/xpengmate/credentials.json` (`chmod 600`)
  or an encrypted Vault (`xpengmate vault init` / `xpengmate vault seal`).
- Never commit `credentials.json`, `.env`, `*.plist`, `*.mmkv`, or `*.db` files.
- Before any commit or issue report, run `python3 scripts/redline_scan.py` and
  confirm `0 violations`.
