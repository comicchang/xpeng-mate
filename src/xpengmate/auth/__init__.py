"""Credential sources and the dispatch that chooses between them.

Shipping sources (implemented):

* :mod:`xpengmate.auth.ios` - device-file extraction, iOS App Group plist.
* :mod:`xpengmate.auth.manual` - operator-supplied JSON.
* :mod:`xpengmate.vault` - encrypted Vault profile, selected by ``XPENG_AUTH=vault``.

Placeholders (raise :class:`NotImplementedError` by design):

* :mod:`xpengmate.auth.android` - device-file extraction on Android root.
  Interface only; the on-device store layout is unverified.
* :mod:`xpengmate.auth.login` - interactive login.
* :mod:`xpengmate.auth.refresh` - token refresh; the request contract is not
  recovered.

Selection, read from the environment (or ``.env``):

* ``XPENG_PLATFORM``: ``ios`` (default) or ``android``.
* ``XPENG_AUTH``: ``device_file``, ``manual``, ``login`` or ``vault``. ``vault`` reads the Vault profile named by ``XPENG_VAULT_PROFILE`` and takes no file. Unset means the
  file's content decides: a plist goes to the device-file source, anything
  else to the manual source.

An unknown value raises :class:`~xpengmate.errors.ConfigurationError` rather
than falling back, so a typo cannot quietly choose a different source.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional, Tuple, Union

from ..credentials import Credentials
from ..errors import ConfigurationError
from ..vault import load_vault_credentials
from .android import AndroidDeviceFileSource
from .ios import load_appgroup_credentials
from .login import LoginFlow
from .manual import load_manual_credentials
from .refresh import TokenRefresher

#: Accepted values of ``XPENG_PLATFORM``.
PLATFORMS = ("ios", "android")

#: Accepted values of ``XPENG_AUTH``.
AUTH_MODES = ("device_file", "manual", "login", "vault")

ENV_PLATFORM = "XPENG_PLATFORM"
ENV_AUTH = "XPENG_AUTH"


def select_choice(environ: Optional[Mapping[str, str]] = None
                  ) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(platform, auth)`` from the environment; ``None`` where unset."""
    env = os.environ if environ is None else environ
    platform = (env.get(ENV_PLATFORM) or "").strip().lower() or None
    auth = (env.get(ENV_AUTH) or "").strip().lower() or None
    if platform is not None and platform not in PLATFORMS:
        raise ConfigurationError(
            f"{ENV_PLATFORM} must be one of {', '.join(PLATFORMS)}, "
            f"not {platform!r}")
    if auth is not None and auth not in AUTH_MODES:
        raise ConfigurationError(
            f"{ENV_AUTH} must be one of {', '.join(AUTH_MODES)}, not {auth!r}")
    return platform, auth


def _is_plist_like(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="replace").lstrip()
    return text.startswith(("<?xml", "bplist")) or path.suffix == ".plist"


def load_credentials(
    path: Optional[Union[str, Path]] = None,
    environ: Optional[Mapping[str, str]] = None,
    *,
    appgroup_key: Optional[str] = None,
) -> Credentials:
    """Load credentials via the selected source.

    ``XPENG_AUTH=vault`` reads the Vault profile named by the environment and
    takes no file, so ``path`` must be omitted. Every other source needs the file
    the operator named.
    """
    platform, auth = select_choice(environ)
    if auth == "vault":
        if path:
            raise ConfigurationError(
                "XPENG_AUTH=vault reads credentials from the Vault; do not "
                "also name a credentials file")
        return load_vault_credentials(environ)
    if auth == "login":
        return LoginFlow().login()
    if not path:
        raise ConfigurationError("no credentials file given")
    p = Path(path)
    if not p.exists():
        raise ConfigurationError(f"credential file not found: {p}")

    if auth == "device_file" or (auth is None and _is_plist_like(p)):
        if (platform or "ios") == "android":
            return AndroidDeviceFileSource(p).provide()
        return load_appgroup_credentials(
            p, appgroup_key=appgroup_key, environ=environ
        )
    return load_manual_credentials(p)


__all__ = [
    "AUTH_MODES",
    "AndroidDeviceFileSource",
    "ENV_AUTH",
    "ENV_PLATFORM",
    "LoginFlow",
    "PLATFORMS",
    "TokenRefresher",
    "load_credentials",
    "load_manual_credentials",
    "load_appgroup_credentials",
    "select_choice",
]
