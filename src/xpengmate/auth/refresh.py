"""Token refresh protocol and session lifecycle decisions.

MIT-licensed structural reference: ``dale0525/XPeng`` (``packages/protocol/src/session.ts``,
see ``NOTICE`` §2), combined with our static analysis of ``/sso/app/v3/token/refresh``.

Key behaviours:
- ``decide_refresh_failure`` distinguishes explicit server-side credential
  rejections on the refresh endpoint (``1201xxxx`` or ``NotAuthenticatedError``
  → ``"relogin"``) from transient network/gateway/5xx faults (→ ``"keep-active"``),
  so a momentary Wi-Fi/cellular switch never wipes a valid 90-day refresh token.
- ``cold_start_action`` inspects access/refresh token expiry timestamps and
  JWT shape to choose ``"active"`` / ``"refresh"`` / ``"relogin"``.
- ``TokenRefresher`` executes ``POST /sso/app/v3/token/refresh`` when injected
  with a transport callable, rotating ``access_token`` and ``refresh_token``
  while preserving all other credential fields.  Calling ``TokenRefresher().refresh()``
  without a configured transport stays fail-closed (``NotImplementedError``).
"""

from __future__ import annotations

import dataclasses
import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from ..credentials import Credentials
from ..errors import (
    BusinessCodeError,
    MissingCredentialsError,
    NotAuthenticatedError,
    ProtocolError,
)

CODE_OK = 200
CODE_TOKEN_EXPIRED = 12010101
PATH_TOKEN_REFRESH = "/sso/app/v3/token/refresh"

# Callable signature:
#   transport(path: str, body: Mapping[str, Any], *, creds: Credentials, inner_extra: str) -> Mapping[str, Any]
RefreshTransport = Callable[..., Mapping[str, Any]]
TokenUnwrapper = Callable[[str], str]


@dataclass(frozen=True)
class SessionLifecycle:
    """Minimal session metadata used for cold-start expiry evaluation."""

    access_token: str
    refresh_token: str
    issued_at_ms: Optional[float] = None
    expires_at_ms: Optional[float] = None
    refresh_expires_at_ms: Optional[float] = None


def decide_refresh_failure(error: BaseException) -> str:
    """Return ``"relogin"`` or ``"keep-active"`` after a refresh failure.

    Only explicit auth/token rejections on ``/sso/app/v3/token/refresh``
    (business code in ``12010000..12019999`` or ``NotAuthenticatedError``)
    invalidate the session.  Timeouts, socket drops, key-pool hiccups, or
    transient gateway errors return ``"keep-active"``.
    """
    if isinstance(error, NotAuthenticatedError):
        return "relogin"
    if isinstance(error, BusinessCodeError):
        if error.endpoint and error.endpoint != PATH_TOKEN_REFRESH:
            return "keep-active"
        try:
            code = int(str(error.code).strip())
        except (TypeError, ValueError):
            return "keep-active"
        if 12010000 <= code < 12020000 or code in (401, 403, 40101, 40301):
            return "relogin"
    return "keep-active"


def cold_start_action(
    session: SessionLifecycle,
    *,
    now_ms: Optional[float] = None,
) -> str:
    """Decide what to do with a persisted session at cold start.

    Returns one of ``"active"``, ``"refresh"``, or ``"relogin"``.
    """
    now = float(now_ms) if now_ms is not None else time.time() * 1000.0
    rt = session.refresh_token
    if not isinstance(rt, str) or not rt.startswith("eyJ"):
        return "relogin"
    if (
        session.expires_at_ms is None
        or session.refresh_expires_at_ms is None
        or not math.isfinite(session.expires_at_ms)
        or not math.isfinite(session.refresh_expires_at_ms)
    ):
        return "relogin"
    if session.refresh_expires_at_ms <= now:
        return "relogin"
    return "refresh" if session.expires_at_ms <= now else "active"


class TokenRefresher:
    """Rotate ``access_token`` / ``refresh_token`` via ``/sso/app/v3/token/refresh``.

    Pass a ``transport`` callable (and optional ``token_unwrapper`` if the
    server wraps tokens in a TEE envelope) for live or test execution.  With
    ``transport=None``, :meth:`refresh` fails closed with ``NotImplementedError``
    so callers without a configured transport cannot silently guess.
    """

    def __init__(
        self,
        transport: Optional[RefreshTransport] = None,
        *,
        token_unwrapper: Optional[TokenUnwrapper] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._transport = transport
        self._unwrap = token_unwrapper or (lambda value: value)
        self._clock = clock or time.time

    def refresh(self, creds: Credentials) -> Credentials:
        """Exchange ``creds.refresh_token`` for a fresh token pair."""
        if self._transport is None:
            raise NotImplementedError(
                "Token refresh requires an injected refresh transport. "
                "Re-extract credentials from your device, supply a new access "
                "token manually, or pass a transport callable to TokenRefresher."
            )
        if not creds.refresh_token or not creds.refresh_token.strip():
            raise MissingCredentialsError(
                "cannot refresh tokens: refresh_token is missing"
            )

        inner_extra = "&refreshToken=" + creds.refresh_token.strip()
        payload = self._transport(
            PATH_TOKEN_REFRESH,
            {},
            creds=creds,
            inner_extra=inner_extra,
        )
        if not isinstance(payload, Mapping):
            raise ProtocolError(
                f"{PATH_TOKEN_REFRESH} returned non-mapping payload"
            )
        # Accept either full envelope {"code": 200, "data": {...}} or unwrapped data dict.
        if "code" in payload:
            code = payload.get("code")
            if code not in (0, CODE_OK, "0", str(CODE_OK)):
                msg = str(payload.get("desc") or payload.get("msg") or "")
                raise BusinessCodeError(code, msg, PATH_TOKEN_REFRESH)
            data = payload.get("data")
        else:
            data = payload

        if not isinstance(data, Mapping):
            raise ProtocolError(
                f"{PATH_TOKEN_REFRESH} returned success with no data object"
            )

        raw_at = data.get("accessToken") or data.get("access_token")
        raw_rt = data.get("refreshToken") or data.get("refresh_token")
        if not raw_at or not raw_rt:
            raise ProtocolError(
                f"{PATH_TOKEN_REFRESH} response missing accessToken or refreshToken"
            )

        new_at = self._unwrap(str(raw_at))
        new_rt = self._unwrap(str(raw_rt))
        now_s = float(self._clock())
        expires_in = data.get("expiresIn") or data.get("expires_in")
        expires_at = (
            now_s + float(expires_in)
            if expires_in is not None
            else creds.expires_at
        )

        updated = dataclasses.replace(
            creds,
            access_token=new_at,
            refresh_token=new_rt,
            expires_at=expires_at,
        )
        return updated
