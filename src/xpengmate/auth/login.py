"""Three-step SMS + slider interactive login state machine.

MIT-licensed structural reference: ``dale0525/XPeng`` (``packages/protocol/src/session.ts``,
see ``NOTICE`` §2).

Protocol flow (all steps bound to one ``XP-Xid`` session cookie):
1. ``start_with_slider(validate, mobile)``:
   - Probe ``POST /verification/app/v5/sms/code`` (without ticket) to obtain ``XP-Xid``.
   - Verify slider ticket on ``POST /verification/app/v3/drag/validate`` (``sceneType="SMS"``).
   - Trigger SMS code dispatch on ``POST /verification/app/v5/sms/code`` with ``Xp-Xid``.
2. ``submit_code(code)``:
   - Verify 4-digit SMS code on ``POST /verification/app/v3/sms/validate``.
3. ``finish_with_slider(validate)``:
   - Probe ``POST /sso/app/v5/smsLogin`` once: either succeeds directly (``200``)
     or opens the second slider window (``12040101``).
   - Verify login slider ticket on ``POST /verification/app/v3/drag/validate`` (``sceneType="LGN"``).
   - Exchange token on ``/sso/app/v3/smsLogin`` or ``/sso/app/v5/smsLogin``.

Calling bare ``LoginFlow().login()`` (no transport / non-interactive CLI path)
remains fail-closed with ``NotImplementedError`` so CLI invocations without a
slider/SMS interactive driver never guess or trigger fraud controls.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from ..credentials import Credentials
from ..errors import BusinessCodeError, ProtocolError

CODE_OK = 200
CODE_NEED_SLIDER = 12040101
CODE_SLIDER_FAILED = 12040106
CODE_SMS_INVALID = 12001402
CODE_TOKEN_EXPIRED = 12010101

PATH_SMS_CODE = "/verification/app/v5/sms/code"
PATH_DRAG_VALIDATE = "/verification/app/v3/drag/validate"
PATH_SMS_VALIDATE = "/verification/app/v3/sms/validate"
PATH_SMS_LOGIN_V3 = "/sso/app/v3/smsLogin"
PATH_SMS_LOGIN_V5 = "/sso/app/v5/smsLogin"

SCENE_SEND_CODE = "SMS"
SCENE_LOGIN = "LGN"

# Transport callable signature:
#   post(path: str, body: Mapping[str, Any], *, extra_headers: Mapping[str, str] | None = None)
#   -> Mapping[str, Any] with keys {"json": dict, "set_cookie": Sequence[str]} (or raw envelope dict)
LoginTransport = Callable[..., Mapping[str, Any]]
PayloadUnwrapper = Callable[[Any], Any]


@dataclass(frozen=True)
class LoginStep:
    """Progress descriptor returned after each interactive login step."""

    need: str  # "slider-send-code" | "sms-code" | "slider-login" | "done"
    xid: Optional[str] = None
    message: str = ""


def extract_xid(set_cookie: Sequence[str]) -> Optional[str]:
    """Extract the ``XP-Xid`` (or ``*xid``) session cookie value from Set-Cookie headers."""
    for line in set_cookie:
        head = line.split(";", 1)[0]
        if "=" not in head:
            continue
        name, value = head.split("=", 1)
        if name.strip().lower().endswith("xid") and value.strip():
            return value.strip()
    return None


class LoginFlow:
    """Stateful three-step SMS + slider login coordinator."""

    def __init__(
        self,
        transport: Optional[LoginTransport] = None,
        *,
        device_id: str = "",
        captcha_id: str = "",
        sms_type: int = 1,
        device_model: str = "Python",
        device_brand: str = "XPengMate",
        data_unwrapper: Optional[PayloadUnwrapper] = None,
        token_unwrapper: Optional[Callable[[str], str]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._transport = transport
        self._device_id = device_id
        self._captcha_id = captcha_id
        self._sms_type = sms_type
        self._device_model = device_model
        self._device_brand = device_brand
        self._unwrap_data = data_unwrapper or (lambda x: x)
        self._unwrap_token = token_unwrapper or (lambda s: s)
        self._clock = clock or time.time
        self._xid: Optional[str] = None
        self._mobile: Optional[str] = None

    @property
    def xid(self) -> Optional[str]:
        return self._xid

    def login(self) -> Credentials:
        """Non-interactive entry point: intentionally unimplemented without UI driver."""
        raise NotImplementedError(
            "Interactive CLI login requires slider + SMS steps. "
            "Use LoginFlow(transport).start_with_slider()/submit_code()/finish_with_slider(), "
            "or use XPENG_AUTH=device_file / XPENG_AUTH=manual / XPENG_AUTH=vault."
        )

    def _call(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        xid: Optional[str] = None,
    ) -> tuple[Mapping[str, Any], Sequence[str]]:
        if self._transport is None:
            raise NotImplementedError("LoginFlow requires a transport callable")
        headers = {"Xp-Xid": xid} if xid else {}
        raw = self._transport(path, body, extra_headers=headers)
        if not isinstance(raw, Mapping):
            raise ProtocolError(f"{path} returned non-mapping response")
        if "json" in raw and isinstance(raw["json"], Mapping):
            return raw["json"], tuple(raw.get("set_cookie") or ())
        return raw, tuple(raw.get("set_cookie") or ())

    def start_with_slider(self, validate: str, mobile: str) -> LoginStep:
        """Step 1: establish ``XP-Xid``, verify SMS slider ticket, dispatch SMS."""
        self._mobile = mobile
        sms_body = {"mobile": mobile, "smsType": self._sms_type}

        # 1a. Probe sms/code without ticket to capture XP-Xid cookie
        _, cookies = self._call(PATH_SMS_CODE, sms_body)
        self._xid = extract_xid(cookies)
        if not self._xid:
            raise ProtocolError("sms/code probe did not issue an XP-Xid cookie")

        # 1b. Submit SMS slider ticket on drag/validate
        drag_body = {
            "sceneType": SCENE_SEND_CODE,
            "mobile": mobile,
            "captchaId": self._captcha_id,
            "validate": validate,
        }
        drag_json, _ = self._call(PATH_DRAG_VALIDATE, drag_body, xid=self._xid)
        if drag_json.get("code") != CODE_OK:
            raise BusinessCodeError(
                drag_json.get("code"),
                str(drag_json.get("desc") or drag_json.get("msg") or ""),
                PATH_DRAG_VALIDATE,
            )
        if not (drag_json.get("data") or {}).get("valid"):
            raise ProtocolError("SMS slider ticket rejected (invalid or already consumed)")

        # 1c. Dispatch SMS code within the same XP-Xid session
        sent_json, sent_cookies = self._call(PATH_SMS_CODE, sms_body, xid=self._xid)
        if sent_json.get("code") != CODE_OK:
            raise BusinessCodeError(
                sent_json.get("code"),
                str(sent_json.get("desc") or sent_json.get("msg") or ""),
                PATH_SMS_CODE,
            )
        self._xid = extract_xid(sent_cookies) or self._xid
        return LoginStep(need="sms-code", xid=self._xid, message="SMS code sent")

    def submit_code(self, code: str) -> LoginStep:
        """Step 2: validate the SMS verification code."""
        if not self._xid or not self._mobile:
            raise ProtocolError("submit_code called before start_with_slider")
        body = {"mobile": self._mobile, "smsType": self._sms_type, "code": code}
        resp_json, _ = self._call(PATH_SMS_VALIDATE, body, xid=self._xid)
        if resp_json.get("code") != CODE_OK:
            raise BusinessCodeError(
                resp_json.get("code"),
                str(resp_json.get("desc") or resp_json.get("msg") or ""),
                PATH_SMS_VALIDATE,
            )
        return LoginStep(
            need="slider-login",
            xid=self._xid,
            message="SMS code verified; second slider ticket required",
        )

    def finish_with_slider(self, validate: str) -> Credentials:
        """Step 3: probe ``smsLogin``, validate login slider if requested, exchange tokens."""
        if not self._xid or not self._mobile:
            raise ProtocolError("finish_with_slider called before start_with_slider")
        login_body = {
            "ext": "",
            "deviceUserName": None,
            "mobile": self._mobile,
            "deviceModel": self._device_model,
            "deviceBrand": self._device_brand,
        }
        probe, _ = self._call(PATH_SMS_LOGIN_V5, login_body, xid=self._xid)
        if probe.get("code") == CODE_OK:
            return self._extract_credentials(probe)
        if probe.get("code") != CODE_NEED_SLIDER:
            raise BusinessCodeError(
                probe.get("code"),
                str(probe.get("desc") or probe.get("msg") or ""),
                PATH_SMS_LOGIN_V5,
            )

        drag_body = {
            "sceneType": SCENE_LOGIN,
            "mobile": self._mobile,
            "captchaId": self._captcha_id,
            "validate": validate,
        }
        drag_json, _ = self._call(PATH_DRAG_VALIDATE, drag_body, xid=self._xid)
        if drag_json.get("code") != CODE_OK or not (drag_json.get("data") or {}).get("valid"):
            raise ProtocolError("login slider ticket rejected")

        for path in (PATH_SMS_LOGIN_V3, PATH_SMS_LOGIN_V5):
            resp, _ = self._call(path, login_body, xid=self._xid)
            if resp.get("code") == CODE_OK:
                return self._extract_credentials(resp)
        raise ProtocolError("login slider passed but smsLogin v3/v5 token exchange failed")

    def _extract_credentials(self, resp: Mapping[str, Any]) -> Credentials:
        data = resp.get("data") or {}
        inner = self._unwrap_data(data["sData"]) if isinstance(data, Mapping) and "sData" in data else data
        if not isinstance(inner, Mapping) or not inner.get("accessToken"):
            raise ProtocolError("smsLogin returned 200 without accessToken")
        now_s = float(self._clock())
        expires_in = inner.get("expiresIn")
        return Credentials(
            access_token=self._unwrap_token(str(inner["accessToken"])),
            refresh_token=self._unwrap_token(str(inner.get("refreshToken") or "")),
            uid=str(inner.get("uid") or ""),
            device_id=self._device_id,
            expires_at=(now_s + float(expires_in)) if expires_in is not None else None,
        )
