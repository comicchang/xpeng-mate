"""Public non-secret constants and environment key resolvers.

Policy: this repository distributes **zero** decryption keys, signing secrets,
salts, or user credentials. Only public hostnames belong here; any key or
secret required to decrypt local app files (such as ``XPENG_APPGROUP_KEY``) or
sign requests (such as ``XPENG_APP_SECRET``) must be extracted locally from the
operator's own IPA/APK via ``scripts/extract/extract_from_package.py`` and
supplied at runtime via CLI flag, environment variable, or local ``0600``
config/Vault.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

from .errors import ConfigurationError

#: Production API origin the public app talks to (public hostname only).
PRODUCTION_BASE = "https://apigw.dm.xiaopeng.com"

#: Secondary public origin for ``/biz/*`` widget & vehicle-inventory endpoints
#: (confirmed separately from ``apigw.dm.xiaopeng.com``).
WIDGET_BASE = "https://apps.xiaopeng.com"

#: Environment variable supplying an optional base URL override for ``/biz/*``
#: endpoints (e.g. ``https://apps.xiaopeng.com``).
WIDGET_BASE_ENV = "XPENG_WIDGET_BASE_URL"

#: Environment variable supplying an optional extra PEM CA bundle path for
#: servers using a private intermediate CA (TLS verification stays enabled).
CA_BUNDLE_ENV = "XPENG_CA_BUNDLE"

#: Environment variable supplying optional JSON object of post-signature
#: gateway headers (merged after HMAC signing; never bundled in repo).
EXTRA_HEADERS_ENV = "XPENG_EXTRA_HEADERS_JSON"

#: Environment variable supplying an optional JSON object of operator-provided
#: ``XP-Client`` device fingerprint fields (and optional ``format`` /
#: ``key_order``). When unset or ``{}``, :class:`~xpengmate.clientinfo.DeviceProfile`
#: keeps its honest host-detected defaults; no real device identity is bundled
#: in this repository.
CLIENT_INFO_ENV = "XPENG_CLIENT_INFO_JSON"

#: Environment variable supplying the iOS App Group plist AES key string.
APPGROUP_KEY_ENV = "XPENG_APPGROUP_KEY"


def resolve_appgroup_key(
    explicit: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Return the user-supplied App Group AES key string, or fail closed.

    Checks ``explicit`` first, then ``XPENG_APPGROUP_KEY`` from ``environ``
    (defaulting to ``os.environ``). Raises :class:`ConfigurationError` when
    unset so no vendor decryption key ever needs to be bundled in source.
    """
    if explicit and explicit.strip():
        return explicit.strip()
    env = os.environ if environ is None else environ
    val = (env.get(APPGROUP_KEY_ENV) or "").strip()
    if val:
        return val
    raise ConfigurationError(
        f"{APPGROUP_KEY_ENV} is required to decrypt an encrypted iOS App Group "
        "plist (no decryption key is bundled in this repository). Extract it "
        "from your own IPA using scripts/extract/extract_from_package.py and "
        f"pass --appgroup-key or set {APPGROUP_KEY_ENV}."
    )
