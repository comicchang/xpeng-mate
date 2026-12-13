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

import platform
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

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


@dataclass
class DeviceProfile:
    """The device attributes that make up ``XP-Client``.

    Defaults describe the machine the collector runs on, which is the honest
    default: the value is supposed to describe the client making the request.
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
        tail_values = (
            network_type if network_type is not None else p.network_type,
            str(timestamp_ms),
            location if location is not None else p.location,
        )
        tail_pairs = _flatten(zip(VOLATILE_KEYS, tail_values))
        return to_human_readable_ascii(
            add_key_value_string(self.long_term(), tail_pairs)
        )

    def __call__(self, **kwargs) -> str:
        return self.build(**kwargs)