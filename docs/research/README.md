# Mobile Client Protocol & Storage Research (`docs/research/`)

Sanitized interoperability notes documenting how the XPeng mobile client
structures HTTP/MQTT telemetry requests and stores local user session files,
plus offline workflows for extracting **your own** session artifacts into
`xpeng-mate`.

> **Redline, Zero-Key & Copyright Boundary**
> - **Methods & scripts only — zero keys or secrets**: for every encryption,
>   signing, and string-obfuscation layer in the mobile apps, this repository
>   documents **only the algorithmic structure and offline inspection scripts**.
>   It contains **zero** `appSecret`, `salt.key`, MMKV/App Group decryption keys,
>   private keys, certificates, live tokens, UIDs, VINs, plates, phone numbers,
>   private IPs, or personal paths.
> - **No vendor source or binaries**: only clean-room algorithmic specifications
>   and data-format descriptions are kept here.
> - **No exploit / DRM-bypass / head-unit material**: strictly scoped to
>   read-only inspection of user-owned mobile telemetry/session artifacts.

## Index

| Document | Scope |
|---|---|
| [`extract-from-package.md`](extract-from-package.md) | How to extract static API hosts, endpoints, and config fields from **your own** `.apk` / `.ipa` / `.dex` without bundling vendor secrets in this repo |
| [`signing-and-authz.md`](signing-and-authz.md) | Two-pass HMAC-SHA256 request signing, canonical key ordering, `XP-Authorization` AES-128-GCM binary envelope format |
| [`credential-storage-and-pipeline.md`](credential-storage-and-pipeline.md) | iOS Finder/iTunes backup & App Group plist layout, Android SharedPreferences / MMKV layout, sealing into `xpeng-mate` Vault |
| [`endpoints-and-protocol.md`](endpoints-and-protocol.md) | Production gateway host, HTTP telemetry/command endpoint taxonomy, envelope status codes, `XP-Ptoken` & GCJ-02 notes |

## Companion Offline Extraction Scripts

See [`scripts/extract/README.md`](../../scripts/extract/README.md) for pure-stdlib,
redacted-by-default local file parsers (`extract_from_package.py`, `parse_mmkv.py`,
`extract_tee_mmkv.py`, `parse_ios_creds.py`) that operate strictly on local files
or backups you already own (no device-pulling scripts are bundled; see
[`credential-storage-and-pipeline.md`](credential-storage-and-pipeline.md) for a
copy-paste AI Agent setup prompt).
