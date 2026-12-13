"""Manual credential source: values the operator supplies directly.

Two forms are accepted and both produce the same
:class:`~xpengmate.credentials.Credentials`:

* a JSON file using the normalised field names, or the raw App Group key names
  (see :data:`xpengmate.credentials.KEY_MAP`);
* a mapping passed in code (fixtures, tests, a secrets-manager adapter).

No decryption and no network call is involved. Where the values came from is
the operator's responsibility; this module validates the shape only. It works
on every platform and is the fallback when a device-file source is unavailable.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, Union

from ..credentials import Credentials, from_dict
from ..errors import ConfigurationError


def credentials_from_mapping(data: Mapping, source: str = "manual") -> Credentials:
    """Build credentials from an in-memory mapping."""
    return from_dict(dict(data), source=source)


def load_manual_credentials(path: Union[str, Path]) -> Credentials:
    """Load operator-supplied credentials from a JSON file."""
    p = Path(path)
    if not p.exists():
        raise ConfigurationError(f"credential file not found: {p}")
    text = p.read_text(encoding="utf-8", errors="replace").lstrip()
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ConfigurationError(
            f"{p} is neither JSON nor a plist") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"{p} must contain a JSON object")
    return credentials_from_mapping(data, source=str(p))
