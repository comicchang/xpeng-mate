"""Android device-file credential source: interface and skeleton only.

STATUS: UNVERIFIED. The on-device storage layout of the Android client's
credentials has not been recovered and checked against a rooted device, so this
module does not decrypt or parse any Android-native store. It fixes the contract
the iOS source already satisfies (a path in, a
:class:`~xpengmate.credentials.Credentials` out) so that dispatch and the CLI
address both platforms the same way.

:meth:`AndroidDeviceFileSource.provide` raises :class:`NotImplementedError`
until the store layout is verified. The message says so and points at the
manual source, which works on any platform.
"""

from __future__ import annotations

from pathlib import Path
from typing import Union

from ..credentials import Credentials
from ..errors import ConfigurationError


class AndroidDeviceFileSource:
    """Placeholder for root-extracted Android credentials (unverified)."""

    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path)

    def provide(self) -> Credentials:
        if not self.path.exists():
            raise ConfigurationError(f"credential file not found: {self.path}")
        raise NotImplementedError(
            "Android device-file extraction is UNVERIFIED: the on-device "
            "credential store layout has not been recovered on a rooted device, "
            "so nothing is decrypted or parsed. Use XPENG_AUTH=manual with a "
            "JSON credentials file instead.")
