# Request Signing & `XP-Authorization` Envelope Specification

Clean-room specification of the mobile client's HTTP authentication headers as
implemented in [`src/xpengmate/signing.py`](../../src/xpengmate/signing.py) and
[`src/xpengmate/authz.py`](../../src/xpengmate/authz.py).

> Supply your own `app_id`, `app_secret`, and session credentials via
> `~/.config/xpengmate/credentials.json` (`0600`) or `xpengmate vault`.
> No app secrets or user tokens are stored in this repository.

## 1. Two-Pass HMAC-SHA256 Signing

Every authenticated request computes a canonical string over the HTTP method,
merged parameters, and body digest:

```text
content = METHOD.upper() + "&" + canonical_params + "&" + body_md5
sig     = HMAC-SHA256(app_secret_utf8, content_utf8).hexdigest().lower()
```

Two passes are chained:

1. **Pass 1 (`sign₁`)**: compute `sig` over the request parameters **without**
   `XP-Authorization`, `XP-Signature`, or `XP-Ex-Signature`.
2. **Envelope (`XP-Authorization`)**: wrap `{"xpSign":"<sign₁>"}` together with
   the user's `accessToken` and `refreshToken` into the AES-128-GCM binary
   envelope (§3), then Base64-encode it.
3. **Pass 2 (`sign₂`)**: add `XP-Authorization` to the headers and recompute
   `sig`; place the result in `XP-Signature`.

## 2. Canonical Parameter Rules

| Aspect | Rule | Notes |
|---|---|---|
| Parameter sources | URL query parameters + form/JSON body fields (platform-specific) + `XP-*` headers | Non-`XP-*` headers (e.g. `Authorization`, `User-Agent`) are excluded |
| Case handling | `XP-` / `xp-` header names are upper-cased; non-header query keys preserve original case | Duplicate `xp-appid` / `XP-Appid` collide after upper-casing |
| Sort order | Case-sensitive lexical order over UTF-16 code units (`java_sort_keys`) | Matches both Java `String.compareTo` and Foundation `NSAnchoredSearch` |
| Serialization | `k=v` joined by `&` with no trailing `&` | Empty value still emits `k=` |
| `body_md5` (POST/PUT) | Lowercase hex MD5 of UTF-8 JSON body; absent/invalid JSON falls back to MD5 of `"{}"` on iOS | See `signing.py` |
| `body_md5` (GET/DELETE) | Empty string `""` | Confirmed across both mobile implementations |
| `XP-Nonce` | `<epoch_ms><4-digit counter>` wrapping at `10000` | Monotonic per-client generator |

## 3. `XP-Authorization` Binary Envelope (`authz.py`)

### Plaintext Assembly

```text
sig_b64   = base64_utf8('{"xpSign":"' + sign1 + '"}')
content   = sig_b64 + "&accessToken=" + access_token + "&refreshToken=" + refresh_token
nonce     = 32 lowercase ASCII hex characters (16 random bytes formatted as %02x)
plaintext = nonce_ascii + content_utf8
```

### Encryption Parameters

| Field | Specification |
|---|---|
| Cipher | AES-128-GCM (no AAD) |
| Key | 16-byte key selected from the user's local `secretKeys` pool (`keyIndex = rand % len(pool)`) |
| IV | 12 random ASCII hex bytes per request |
| Output | `ciphertext \|\| tag (16 bytes)` |

### Binary Field Layout (concatenated with no delimiters, then Base64-encoded)

```text
[optional teeId]    if teeId non-empty: [1B teeId_len][teeId UTF-8]
                    if teeId empty:     omitted (first byte is directly magicNumber)
[2B magicNumber]    ASCII tag (2 bytes, e.g. "XA")
[1B version]        uint8 (2)
[1B keyIndex]       uint8 (index into secretKeys pool)
[1B deviceId_len]   uint8 + [deviceId UTF-8]
[1B nonceLength]    uint8 (32)
[8B timestamp]      uint64 big-endian epoch milliseconds
[1B iv_len]         uint8 (12) + [12B IV bytes]
[remaining bytes]   AES-128-GCM ciphertext || 16B authentication tag
```

## 4. Runtime-Only Header: `XP-Ptoken`

- Some risk-controlled endpoints additionally inspect `XP-Ptoken` (a compact
  JWT-shaped token with header `{"type":1,"version":"1.0.0","alg":"HS256"}` and
  an opaque encrypted `sub` payload carrying no plaintext `exp` claim).
- `XP-Ptoken` cannot be synthesized offline because its signing/encryption keys
  are managed by the third-party risk SDK at runtime.
- `xpeng-mate` allows supplying an observed `XP-Ptoken` optionally in the
  credential file/Vault and keeps all control commands fail-closed unless
  explicitly enabled and verified on your own account.
