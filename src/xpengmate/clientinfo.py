"""Construction of the ``XP-Client`` header.

This header is a **plaintext device fingerprint**, not an opaque value that
has to be lifted out of a live capture. Recovered source shows it is assembled
from values the client already knows about itself:

    di  device id            ve  app version       br  brand
    mo  model                st  (constant 1)      sv  OS release
    no  network operator     pn  package name      cn  channel
    re  screen               ma  mac address       ro  rom
    me  memory size          cp  cpu abi           cr  root flag
    nt  network type         t   current millis    gp  location

serialised as ``k=v`` pairs joined with ``;``, with any codepoint outside
printable ASCII replaced by ``?``.

Evidence: ``AppUtils.getClientInfo`` (dex14) and ``HttpUtils.getClientInfo``
(dex15), serialised by ``SignUtils.toKeyValueString`` /
``addKeyValueString`` / ``toHumanReadableAscii``.

Consequences for this package:

* Nothing here is a secret. ``di`` is an install-scoped device id, not a key.
* ``t`` and ``gp`` must be regenerated per request; caching the whole header
  would send a stale timestamp and invite a rejection for the wrong reason.
* The two implementations differ: the host-app build additionally sends
  ``rvc``/``pvc``. Both are emitted here because a superset still signs
  correctly — the header value participates in the MAC, and the server checks
  it as an opaque string.

Caveat that matters in practice: ``cr`` is a root-detection flag. A collector
running on a rooted phone will send ``cr=1`` and be treated accordingly by
server-side risk scoring. Set it to the honest value for your environment
rather than copying one out of a capture.
"""

from __future__ import annotations

import json
import os
import platform
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from .constants import CLIENT_INFO_ENV
from .errors import ConfigurationError

# Key order is fixed by the recovered toKeyValueString call — it preserves
# argument order, it does not sort. Changing the order changes the MAC input.
LONG_TERM_KEYS = (
    "di", "ve", "br", "mo", "st", "sv", "no", "pn", "cn", "re", "ma", "ro",
    "me", "cp", "cr", "rvc", "pvc",
)

# The volatile tail, appended after a ';' separator by
# :meth:`ClientInfoBuilder.build`. Same order-is-the-signature rule as
# :data:`LONG_TERM_KEYS`: ``toKeyValueString`` preserves argument order, so
# the tuple is zipped positionally against the values in ``build``.
VOLATILE_KEYS = ("nt", "t", "gp")

# iOS ``-[HttpRequestHeader client]`` emits the 18 core keys sorted
# alphabetically, followed by ``tz`` (and optional non-empty segments such as
# ``ln`` / ``ulc`` / ``rg``) rather than the Android long-term + volatile split.
IOS_CLIENT_KEYS = (
    "br", "cn", "cp", "cr", "di", "gp", "ma", "me", "mo", "no", "nt", "pn",
    "re", "ro", "st", "sv", "t", "ve",
)

_VALID_KEY_FORMATS = frozenset({"default", "android", "ios"})

_WIRE_TO_ATTR = {
    "di": "device_id",
    "ve": "app_version",
    "br": "brand",
    "mo": "model",
    "st": "status_flag",
    "sv": "os_release",
    "no": "network_operator",
    "pn": "package_name",
    "cn": "channel",
    "re": "screen",
    "ma": "mac_address",
    "ro": "rom",
    "me": "memory_size",
    "cp": "cpu_abi",
    "cr": "root",
    "rvc": "rvc",
    "pvc": "pvc",
    "nt": "network_type",
    "gp": "location",
    "tz": "timezone",
}
_ATTR_NAMES = frozenset(_WIRE_TO_ATTR.values())
_META_KEYS = frozenset({"format", "_format", "key_order", "_order"})


def to_key_value_string(pairs) -> str:
    """``('a',1,'b',2)`` -> ``'a=1;b=2'``.

    Mirrors ``SignUtils.toKeyValueString`` (SignUtils.java:164-177): an odd
    number of arguments yields the empty string rather than raising, because
    that is what the native code does.
    """
    pairs = tuple(pairs)
    if len(pairs) % 2 != 0:
        return ""
    return ";".join(
        f"{pairs[i]}={pairs[i + 1]}" for i in range(0, len(pairs), 2)
    )


def add_key_value_string(base: str, pairs) -> str:
    """Append ``;``-joined pairs to ``base`` (SignUtils.java:29-36).

    ``pairs`` must be a flat sequence of alternating key/value. Passing a
    pre-joined string is rejected explicitly: a string is itself a valid
    sequence of characters, so the native odd-length check would silently
    accept it and pair up characters instead of raising.
    """
    if isinstance(pairs, (str, bytes)):
        raise TypeError(
            "add_key_value_string expects a flat sequence of key/value "
            "elements, not a pre-joined string; use add_key_value_string("
            f"{base!r}, ('k', 'v', ...)) or concatenate yourself"
        )
    tail = to_key_value_string(pairs)
    if not base:
        return tail
    return f"{base};{tail}"


def to_human_readable_ascii(text: str) -> str:
    """Replace codepoints <=31 or >=127 with ``'?'`` (SignUtils.java:144-162).

    This is a lossy sanitiser, not validation: it always produces a string that
    is safe to place in an HTTP header. Note the comparison is on the *code
    point*, so characters outside the BMP are replaced per-scalar, not per-
    character.
    """
    return "".join("?" if (ord(c) <= 31 or ord(c) >= 127) else c for c in text)


def _flatten(pairs_of_pairs) -> tuple:
    """``(('a',1),('b',2))`` -> ``('a',1,'b',2)``.

    ``to_key_value_string`` takes a flat sequence and returns ``""`` for an odd
    length, so silently handing it zipped pairs would produce an empty header
    rather than an error. Flattening explicitly keeps that failure mode out.
    """
    flat = []
    for key, value in pairs_of_pairs:
        flat.append(key)
        flat.append(value)
    return tuple(flat)


def _parse_bool_flag(value: Any, *, field_name: str = "cr") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("1", "true", "yes"):
            return True
        if norm in ("", "0", "false", "no"):
            return False
    raise ConfigurationError(
        f"{CLIENT_INFO_ENV}: invalid boolean/flag for {field_name!r}: {value!r}"
    )


def _parse_key_order(value: Any) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ConfigurationError(
            f"{CLIENT_INFO_ENV}: key_order must be a non-empty JSON list of key names"
        )
    keys = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigurationError(
                f"{CLIENT_INFO_ENV}: key_order entries must be non-empty strings"
            )
        keys.append(item.strip())
    return tuple(keys)


def redact_client_info(value: str) -> str:
    """Mask device-identifying/location fields (``di``, ``gp``) in ``XP-Client``."""
    if not value:
        return value
    parts = []
    for seg in value.split(";"):
        if "=" not in seg:
            parts.append(seg)
            continue
        key, val = seg.split("=", 1)
        if key == "di" and val:
            parts.append(f"di=<redacted:len={len(val)}>")
        elif key == "gp" and val:
            parts.append(f"gp=<redacted:len={len(val)}>")
        else:
            parts.append(seg)
    return ";".join(parts)


@dataclass
class DeviceProfile:
    """The device attributes that make up ``XP-Client``.

    Defaults describe the machine the collector runs on, which is the honest
    default: the value is supposed to describe the client making the request.
    Operators who need to match a specific mobile client layout (for example,
    iOS sorted 18 keys + ``tz``) can supply their own profile via
    :func:`load_client_profile` / ``XPENG_CLIENT_INFO_JSON`` without embedding
    any real device identity in the repository.
    """

    device_id: str = ""
    app_version: str = ""
    brand: str = ""
    model: str = ""
    os_release: str = ""
    network_operator: str = ""
    package_name: str = ""
    channel: str = ""
    screen: str = ""
    mac_address: str = ""
    rom: str = ""
    memory_size: str = ""
    cpu_abi: str = ""
    root: bool = False
    rvc: str = ""
    pvc: str = ""

    # Per-request volatile values.
    network_type: str = "WIFI"
    location: str = ""

    # Fields the native code hardcodes rather than deriving.
    status_flag: str = "1"

    # Optional timezone segment (emitted by iOS clients as trailing ``tz``).
    timezone: str = ""

    # Layout selector: ``"default"`` / ``"android"`` (LONG_TERM_KEYS +
    # VOLATILE_KEYS) or ``"ios"`` (IOS_CLIENT_KEYS + trailing ``tz``).
    key_format: str = "default"

    # Optional explicit key sequence overriding ``key_format`` (``t`` still
    # refreshes per request).
    key_order: Optional[Tuple[str, ...]] = None

    extra: dict = field(default_factory=dict)

    @classmethod
    def detect(cls, device_id: str = "", package_name: str = "",
               app_version: str = "", root: Optional[bool] = None) -> "DeviceProfile":
        """Best-effort autodetection of the current host."""
        uname = platform.uname()
        machine = platform.machine()
        return cls(
            device_id=device_id,
            app_version=app_version,
            brand=getattr(uname, "system", "") or platform.system(),
            model=getattr(uname, "machine", "") or machine,
            os_release=platform.release(),
            network_operator="",
            package_name=package_name,
            channel="",
            screen=_detect_screen(),
            mac_address="",
            rom=getattr(uname, "version", "") or "",
            memory_size="",
            cpu_abi=machine,
            root=bool(root) if root is not None else False,
        )

    @classmethod
    def from_mapping(
        cls,
        mapping: Mapping[str, Any],
        *,
        device_id: str = "",
        default_format: str = "default",
    ) -> "DeviceProfile":
        """Build a clean profile from an operator-supplied mapping.

        Accepts either short wire keys (``br``, ``mo``, ``pn``, ``ve``, ``tz``)
        or :class:`DeviceProfile` attribute names (``brand``, ``model``, ...).
        Unspecified fields stay empty rather than falling back to host OS
        detection, so macOS/Linux host strings never leak into an explicit
        mobile profile. ``t`` is ignored if present because timestamps are
        always generated fresh per request.
        """
        if not isinstance(mapping, Mapping):
            raise ConfigurationError(
                f"{CLIENT_INFO_ENV} must be a JSON object of XP-Client fields"
            )

        raw_fmt = mapping.get("format", mapping.get("_format"))
        if raw_fmt is not None and str(raw_fmt).strip():
            key_format = str(raw_fmt).strip().lower()
            if key_format not in _VALID_KEY_FORMATS:
                raise ConfigurationError(
                    f"{CLIENT_INFO_ENV}: unsupported format {raw_fmt!r}; "
                    f"expected one of {sorted(_VALID_KEY_FORMATS)}"
                )
        else:
            has_android_only = any(k in mapping for k in ("rvc", "pvc"))
            has_tz = ("tz" in mapping) or ("timezone" in mapping)
            if not has_android_only and (has_tz or default_format == "ios"):
                key_format = "ios"
            else:
                key_format = "default"

        raw_order = mapping.get("key_order", mapping.get("_order"))
        key_order = _parse_key_order(raw_order) if raw_order is not None else None

        kwargs: Dict[str, Any] = {
            "device_id": device_id,
            "status_flag": "2" if key_format == "ios" else "1",
            "network_type": "Wifi" if key_format == "ios" else "WIFI",
            "key_format": key_format,
            "key_order": key_order,
        }
        extra: Dict[str, str] = {}

        for raw_key, val in mapping.items():
            key = str(raw_key).strip()
            if not key or key in _META_KEYS or key == "t":
                continue
            attr = _WIRE_TO_ATTR.get(key)
            if attr is None and key in _ATTR_NAMES:
                attr = key
            if attr is not None:
                if attr == "root":
                    kwargs["root"] = _parse_bool_flag(val, field_name=key)
                elif attr == "device_id":
                    sval = "" if val is None else str(val)
                    if sval:
                        kwargs["device_id"] = sval
                else:
                    kwargs[attr] = "" if val is None else str(val)
            else:
                extra[key] = "" if val is None else str(val)

        if extra:
            kwargs["extra"] = extra
        return cls(**kwargs)


def load_client_profile(
    *,
    device_id: str = "",
    scheme: str = "default",
    environ: Optional[Mapping[str, str]] = None,
    raw_json: Optional[str] = None,
) -> DeviceProfile:
    """Resolve the active :class:`DeviceProfile` from ``XPENG_CLIENT_INFO_JSON``.

    When unset, empty, or ``{}``, falls back to :meth:`DeviceProfile.detect`
    (the honest host default). Invalid JSON or wrong types fail closed with
    :class:`~xpengmate.errors.ConfigurationError`.
    """
    if raw_json is None:
        env = os.environ if environ is None else environ
        raw_json = env.get(CLIENT_INFO_ENV)
    text = (raw_json or "").strip()
    if not text:
        return DeviceProfile.detect(device_id=device_id)
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ConfigurationError(
            f"{CLIENT_INFO_ENV} is not valid JSON: {exc}"
        ) from None
    if not isinstance(parsed, dict):
        raise ConfigurationError(
            f"{CLIENT_INFO_ENV} must be a JSON object of XP-Client fields"
        )
    if not parsed:
        return DeviceProfile.detect(device_id=device_id)
    default_format = "ios" if str(scheme or "").strip().lower() == "ios" else "default"
    return DeviceProfile.from_mapping(
        parsed, device_id=device_id, default_format=default_format
    )


def _detect_screen() -> str:
    """Screen geometry as ``WIDTHxHEIGHT``; empty string when unknown.

    On macOS the terminal size is not the display size, so this stays empty
    rather than reporting a wrong number — an honest empty field is better
    than a confident wrong one in a value the server may sanity-check.
    """
    try:
        size = platform.get_terminal_size()
        return f"{size.columns}x{size.lines}"
    except Exception:
        return ""


class ClientInfoBuilder:
    """Builds the ``XP-Client`` header value for each request."""

    def __init__(self, profile: Optional[DeviceProfile] = None,
                 clock: Optional[Callable[[], int]] = None):
        self.profile = profile or DeviceProfile.detect()
        # Injectable so a caller with a pinned clock (tests, replay) gets a
        # reproducible XP-Client instead of one that drifts with wall time.
        self._clock = clock or (lambda: int(time.time() * 1000))

    def _field_values(
        self,
        *,
        timestamp_ms: int,
        network_type: Optional[str] = None,
        location: Optional[str] = None,
    ) -> Dict[str, str]:
        p = self.profile
        values: Dict[str, str] = {
            "di": p.device_id,
            "ve": p.app_version,
            "br": p.brand,
            "mo": p.model,
            "st": p.status_flag,
            "sv": p.os_release,
            "no": p.network_operator,
            "pn": p.package_name,
            "cn": p.channel,
            "re": p.screen,
            "ma": p.mac_address,
            "ro": p.rom,
            "me": p.memory_size,
            "cp": p.cpu_abi,
            "cr": "1" if p.root else "0",
            "rvc": p.rvc,
            "pvc": p.pvc,
            "nt": network_type if network_type is not None else p.network_type,
            "t": str(timestamp_ms),
            "gp": location if location is not None else p.location,
            "tz": p.timezone,
        }
        for k, v in p.extra.items():
            if k not in values:
                values[k] = str(v)
        return values

    def long_term(self) -> str:
        """The cached half of the fingerprint.

        Everything here is stable for the life of the install, so callers may
        compute it once. Note that even when the caller *could* cache it, the
        native implementation caches it in a static field — we simply do not
        depend on that.
        """
        p = self.profile
        values = (
            p.device_id, p.app_version, p.brand, p.model, p.status_flag,
            p.os_release, p.network_operator, p.package_name, p.channel,
            p.screen, p.mac_address, p.rom, p.memory_size, p.cpu_abi,
            "1" if p.root else "0", p.rvc, p.pvc,
        )
        return to_key_value_string(_flatten(zip(LONG_TERM_KEYS, values)))

    def build(self, timestamp_ms: Optional[int] = None,
              network_type: Optional[str] = None,
              location: Optional[str] = None) -> str:
        """Full ``XP-Client`` value.

        ``timestamp_ms`` defaults to now. Pass it explicitly in tests so the
        output is reproducible.
        """
        p = self.profile
        if timestamp_ms is None:
            timestamp_ms = self._clock()
        if p.key_order is not None:
            fmap = self._field_values(
                timestamp_ms=timestamp_ms,
                network_type=network_type,
                location=location,
            )
            pairs = [(k, fmap.get(k, "")) for k in p.key_order]
            return to_human_readable_ascii(to_key_value_string(_flatten(pairs)))
        if p.key_format == "ios":
            fmap = self._field_values(
                timestamp_ms=timestamp_ms,
                network_type=network_type,
                location=location,
            )
            pairs = [(k, fmap.get(k, "")) for k in IOS_CLIENT_KEYS]
            if p.timezone:
                pairs.append(("tz", p.timezone))
            for k, v in p.extra.items():
                if k not in IOS_CLIENT_KEYS and k != "tz" and str(v) != "":
                    pairs.append((k, str(v)))
            return to_human_readable_ascii(to_key_value_string(_flatten(pairs)))
        tail_values = (
            network_type if network_type is not None else p.network_type,
            str(timestamp_ms),
            location if location is not None else p.location,
        )
        tail_pairs = _flatten(zip(VOLATILE_KEYS, tail_values))
        combined = add_key_value_string(self.long_term(), tail_pairs)
        extras = []
        if p.timezone:
            extras.append(("tz", p.timezone))
        for k, v in p.extra.items():
            if k not in LONG_TERM_KEYS and k not in VOLATILE_KEYS and k != "tz" and str(v) != "":
                extras.append((k, str(v)))
        if extras:
            combined = add_key_value_string(combined, _flatten(extras))
        return to_human_readable_ascii(combined)

    def __call__(self, **kwargs) -> str:
        return self.build(**kwargs)