"""Live cloud telemetry collector (ephemeral TEE key pool + MQTT st=19).

Clean-room implementation using Python stdlib + optional ``xpengmate.crypto``:

1. Ephemeral key pool: ``POST https://apps.xiaopeng.com/biz/v5/secure/teeIndiv4App``
   (outer ``XP-Signature`` only, no ``XP-Authorization``), unwrapped locally with
   :func:`~xpengmate.authz.load_secret_key_pool` (``AES-128-ECB(MD5(deviceId))``).
   The pool is **never cached** across requests because the server only honours
   the most recently issued pool per device.
2. Signed business API calls: two-pass HMAC-SHA256 with ``&``-joined canonical
   ``XP-*`` headers and ``XP-Authorization`` carrying ``tee_id=""`` and
   ``key_index=7``; auto-refreshes once via ``POST /sso/app/v3/token/refresh``
   on token-expired rejections (``12010101``) and persists rotated tokens
   atomically to the operator's ``0600`` ``.env`` file.
3. Read-only live vehicle state: fetches an ephemeral MQTT credential via
   ``POST /biz/v5/mqtt/createMqttAccount/app``, connects over verified TLS to
   ``<broker>:8883`` (standard MQTT 3.1.1 with ``0xC2`` username/password +
   clean-session flags), subscribes to downlink user/push topics, and sends a
   read-only ``service_type=19, cmd_type=2`` status query.

All control commands remain untouched (this module is strictly read-only).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import signal
import socket
import ssl
import struct
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .authz import (
    SecretKeyPool,
    TeeModel,
    encode_envelope,
    load_secret_key_pool,
    unwrap_jwt,
)
from .clientinfo import ClientInfoBuilder, load_client_profile
from .constants import CA_BUNDLE_ENV, WIDGET_BASE, WIDGET_BASE_ENV
from .credentials import Credentials, merge_env
from .crypto import gcm_encrypt
from .errors import (
    BusinessCodeError,
    ConfigurationError,
    NotAuthenticatedError,
    ProtocolError,
    TransportError,
)
from .geofence import gcj02_to_wgs84
from .models import Vehicle, VehicleState, parse_vehicles
from .signing import create_sign_content, sign
from .storage import Database

_LOGGER = logging.getLogger(__name__)

PATH_KEY_POOL = "/biz/v5/secure/teeIndiv4App"
PATH_TOKEN_REFRESH = "/sso/app/v3/token/refresh"
PATH_MY_VEHICLES = "/biz/v5/vehicle/v2/myVehicles"
PATH_CREATE_MQTT = "/biz/v5/mqtt/createMqttAccount/app"

_EXPIRED_RETRY_CODES = frozenset({12010101, 12010103})
_MQTT_CLIENT_SUFFIX = ":2.0:V5.19.0:com.xpengmobile"
_TPMS_INVALID_SENTINEL = 701


def load_env_file(path: Path) -> Dict[str, str]:
    """Parse a simple ``KEY=VALUE`` ``.env`` file without echoing values."""
    if not path.is_file():
        raise ConfigurationError(f"env file not found: {path}")
    out: Dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key] = val
    return out


def atomic_update_env(path: Path, updates: Mapping[str, str]) -> None:
    """Atomically update keys in a ``0600`` ``.env`` file preserving layout."""
    existing_lines = (
        path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    )
    remaining = dict(updates)
    new_lines: List[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                val = remaining.pop(key)
                new_lines.append(f"{key}='{val}'")
                continue
        new_lines.append(line)
    for key, val in remaining.items():
        new_lines.append(f"{key}='{val}'")

    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(new_lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _build_ssl_context(ca_bundle: Optional[Path]) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if ca_bundle is not None:
        if not ca_bundle.is_file():
            raise ConfigurationError(f"CA bundle file not found: {ca_bundle}")
        try:
            ctx.load_verify_locations(cafile=str(ca_bundle))
        except (OSError, ssl.SSLError) as exc:
            raise ConfigurationError(f"invalid CA bundle {ca_bundle}: {exc}") from exc
    return ctx


@dataclass(frozen=True)
class MqttAccount:
    client_id: str
    username: str
    password: str
    server_ssl: str
    expire_time: Optional[int] = None

    @property
    def host(self) -> str:
        raw = self.server_ssl.replace("ssl://", "").replace("tls://", "")
        return raw.split(":", 1)[0]


class LiveCloudClient:
    """Stateless-keypool two-pass client for ``apps.xiaopeng.com``."""

    def __init__(
        self,
        credentials: Credentials,
        *,
        base_url: str = WIDGET_BASE,
        ca_bundle: Optional[Path] = None,
        client_info_json: Optional[str] = None,
        env_path: Optional[Path] = None,
        timeout: float = 15.0,
    ) -> None:
        self.credentials = credentials
        self.base_url = base_url.rstrip("/")
        self.ca_bundle = ca_bundle
        self.env_path = env_path
        self.timeout = timeout
        self._ssl_ctx = _build_ssl_context(ca_bundle)
        profile = load_client_profile(
            device_id=credentials.device_id,
            scheme="android",
            raw_json=client_info_json,
        )
        self._client_info = ClientInfoBuilder(profile)
        self._nonce_seq = 0

    def _next_nonce(self, ts_ms: int) -> str:
        self._nonce_seq = (self._nonce_seq + 1) % 10000
        return f"{ts_ms}{self._nonce_seq:04d}"

    def _base_headers(self, uid_value: str, ts_ms: int) -> Dict[str, str]:
        creds = self.credentials
        headers: Dict[str, str] = {
            "XP-Appid": creds.app_id,
            "XP-Brand": creds.app_name or "xiaopeng",
            "XP-Client-Encoding": "None",
            "XP-Client-Type": "1",
            "XP-Uid": str(uid_value),
            "XP-Client": self._client_info.build(timestamp_ms=ts_ms),
            "XP-Nonce": self._next_nonce(ts_ms),
            "XP-Encryption-Type": "2",
            "XP-Tee-Version": "2",
            "Content-Type": "application/json; charset=utf-8",
        }
        return headers

    def _post_raw(self, path: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Dict[str, Any]]:
        parts = urllib.parse.urlsplit(self.base_url)
        host = parts.hostname
        if not host:
            raise ConfigurationError(f"invalid base_url: {self.base_url!r}")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=self.timeout, context=self._ssl_ctx
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        try:
            conn.putrequest("POST", path, skip_accept_encoding=True)
            for name, val in headers.items():
                conn.putheader(name, val)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(message_body=body)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace").strip()
            if not raw:
                raise ProtocolError(f"{path} returned empty body (HTTP {resp.status})")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ProtocolError(f"{path} returned non-object JSON")
            return resp.status, parsed
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(f"POST {path}: {exc}") from exc
        except ValueError as exc:
            raise ProtocolError(f"POST {path}: invalid JSON: {exc}") from exc
        finally:
            conn.close()

    def fetch_key_pool(self) -> SecretKeyPool:
        """Request a fresh ephemeral 10-key AES-GCM pool (never cached)."""
        creds = self.credentials
        creds.require_signing_material()
        body = b"{}"
        ts_ms = int(time.time() * 1000)
        headers = self._base_headers("0", ts_ms)
        url = f"{self.base_url}{PATH_KEY_POOL}"
        content = create_sign_content("POST", url, headers, body=body, scheme="android")
        headers["XP-Signature"] = sign(creds.app_secret, content)
        _status, resp = self._post_raw(PATH_KEY_POOL, headers, body)
        if resp.get("code") != 200:
            raise BusinessCodeError(
                resp.get("code"),
                str(resp.get("desc") or resp.get("msg") or ""),
                PATH_KEY_POOL,
            )
        data = resp.get("data") or {}
        secrete_key = data.get("secreteKey") if isinstance(data, dict) else None
        if not secrete_key:
            raise ProtocolError("teeIndiv4App response missing data.secreteKey")
        return load_secret_key_pool(secrete_key, creds.device_id)

    def signed_post(
        self,
        path: str,
        body_obj: Optional[Mapping[str, Any]] = None,
        *,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        key_index: int = 7,
    ) -> Tuple[Dict[str, Any], SecretKeyPool]:
        creds = self.credentials
        pool = self.fetch_key_pool()
        body = json.dumps(body_obj or {}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ts_ms = int(time.time() * 1000)
        uid_val = creds.uid or "0"
        headers = self._base_headers(uid_val, ts_ms)
        url = f"{self.base_url}{path}"

        pass1 = create_sign_content("POST", url, headers, body=body, scheme="android")
        xp_sign = sign(creds.app_secret, pass1)
        nonce = str(uuid.uuid4())
        sig_b64 = base64.b64encode(
            json.dumps({"xpSign": xp_sign}, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        plain = f"{nonce}{sig_b64}"
        if access_token:
            plain += f"&accessToken={access_token}"
        if refresh_token:
            plain += f"&refreshToken={refresh_token}"

        iv = os.urandom(12)
        ct = gcm_encrypt(pool[key_index], iv, plain.encode("utf-8"))
        model = TeeModel(
            device_id=creds.device_id,
            magic_number="XA",
            version=2,
            tee_id="",  # Server requires omitted tee_id segment
            key_index=key_index,
            nonce_length=len(nonce),
            timestamp_ms=ts_ms,
            iv=iv,
        )
        headers["XP-Authorization"] = base64.b64encode(encode_envelope(model, ct)).decode("ascii")
        pass2 = create_sign_content("POST", url, headers, body=body, scheme="android")
        headers["XP-Signature"] = sign(creds.app_secret, pass2)

        _status, resp = self._post_raw(path, headers, body)
        return resp, pool

    def refresh_tokens(self) -> Tuple[str, str]:
        """Rotate ``access_token`` / ``refresh_token`` and atomically persist to ``env_path``."""
        creds = self.credentials
        if not creds.refresh_token:
            raise NotAuthenticatedError("refresh_token is missing; cannot refresh session")
        resp, pool = self.signed_post(
            PATH_TOKEN_REFRESH,
            refresh_token=creds.refresh_token,
            key_index=7,
        )
        code = resp.get("code")
        if code != 200:
            msg = str(resp.get("desc") or resp.get("msg") or "")
            if isinstance(code, int) and 12010000 <= code < 12020000:
                raise NotAuthenticatedError(f"token refresh rejected: code={code} msg={msg!r}")
            raise BusinessCodeError(code, msg, PATH_TOKEN_REFRESH)
        data = resp.get("data") or {}
        new_at = unwrap_jwt(data["accessToken"], pool)
        new_rt = unwrap_jwt(data["refreshToken"], pool)
        creds.access_token = new_at
        creds.refresh_token = new_rt
        if self.env_path is not None:
            atomic_update_env(
                self.env_path,
                {
                    "XPENG_ACCESS_TOKEN": new_at,
                    "XPENG_REFRESH_TOKEN": new_rt,
                },
            )
        _LOGGER.info(
            "Refreshed XPeng session tokens (at_len=%d rt_len=%d)",
            len(new_at),
            len(new_rt),
        )
        return new_at, new_rt

    def call_with_refresh(
        self,
        path: str,
        body_obj: Optional[Mapping[str, Any]] = None,
    ) -> Any:
        resp, _pool = self.signed_post(
            path,
            body_obj,
            access_token=self.credentials.access_token,
        )
        code = resp.get("code")
        if code in _EXPIRED_RETRY_CODES and self.credentials.refresh_token:
            self.refresh_tokens()
            resp, _pool = self.signed_post(
                path,
                body_obj,
                access_token=self.credentials.access_token,
            )
            code = resp.get("code")
        if code != 200:
            msg = str(resp.get("desc") or resp.get("msg") or "")
            if isinstance(code, int) and 12010000 <= code < 12020000:
                raise NotAuthenticatedError(f"{path} rejected credentials: code={code} msg={msg!r}")
            raise BusinessCodeError(code, msg, path)
        return resp.get("data")

    def fetch_vehicles(self) -> List[Vehicle]:
        data = self.call_with_refresh(PATH_MY_VEHICLES)
        return parse_vehicles(data)

    def fetch_mqtt_account(self) -> MqttAccount:
        data = self.call_with_refresh(PATH_CREATE_MQTT)
        if not isinstance(data, Mapping):
            raise ProtocolError("createMqttAccount response missing object data")
        return MqttAccount(
            client_id=str(data.get("clientId") or ""),
            username=str(data.get("username") or ""),
            password=str(data.get("password") or ""),
            server_ssl=str(data.get("serverSsl") or "iot-app.xiaopeng.com:8883"),
            expire_time=data.get("expireTime") if isinstance(data.get("expireTime"), int) else None,
        )


# ---------------------------------------------------------------------------
# Pure-stdlib MQTT 3.1.1 TLS read-only status query (service_type=19, cmd_type=2)
# ---------------------------------------------------------------------------

def _mqtt_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        digit = n % 128
        n //= 128
        if n > 0:
            digit |= 0x80
        out.append(digit)
        if n == 0:
            break
    return bytes(out)


def _mqtt_utf8(text: str) -> bytes:
    encoded = text.encode("utf-8")
    return struct.pack(">H", len(encoded)) + encoded


def _mqtt_packet(ptype: int, flags: int, body: bytes) -> bytes:
    return bytes([(ptype << 4) | flags]) + _mqtt_varint(len(body)) + body


def _mqtt_recv_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise TransportError("MQTT connection closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _mqtt_recv_packet(sock: ssl.SSLSocket) -> Tuple[int, int, bytes]:
    header = _mqtt_recv_exact(sock, 1)
    mult = 1
    rem = 0
    while True:
        b = _mqtt_recv_exact(sock, 1)[0]
        rem += (b & 0x7F) * mult
        mult *= 128
        if not (b & 0x80):
            break
    payload = _mqtt_recv_exact(sock, rem) if rem else b""
    return (header[0] >> 4), (header[0] & 0x0F), payload


def query_live_status_mqtt(
    uid: str,
    device_id: str,
    vin: str,
    account: MqttAccount,
    *,
    ca_bundle: Optional[Path] = None,
    port: int = 8883,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Send read-only ``service_type=19 / cmd_type=2`` over TLS MQTT and return ``msg_content``."""
    ctx = _build_ssl_context(ca_bundle)
    raw_sock = socket.create_connection((account.host, port), timeout=timeout)
    sock = ctx.wrap_socket(raw_sock, server_hostname=account.host)
    sock.settimeout(timeout)
    try:
        full_client_id = f"{account.client_id}{_MQTT_CLIENT_SUFFIX}"
        # 0xC2 = username (0x80) | password (0x40) | clean session (0x02)
        vh = _mqtt_utf8("MQTT") + bytes([4, 0xC2, 0, 60])
        pl = _mqtt_utf8(full_client_id) + _mqtt_utf8(account.username) + _mqtt_utf8(account.password)
        sock.sendall(_mqtt_packet(1, 0, vh + pl))

        ptype, _flags, pbody = _mqtt_recv_packet(sock)
        if ptype != 2 or len(pbody) < 2 or pbody[1] != 0:
            rc = pbody[1] if len(pbody) >= 2 else None
            raise TransportError(f"MQTT CONNACK refused (ptype={ptype}, rc={rc})")

        topics = [f"Xmart/Msg/User/{uid}", f"Xp/Msg/Push/{device_id}"]
        sub_body = struct.pack(">H", 1) + b"".join(_mqtt_utf8(t) + b"\x00" for t in topics)
        sock.sendall(_mqtt_packet(8, 2, sub_body))
        stype, _sflags, _sbody = _mqtt_recv_packet(sock)
        if stype != 9:
            raise TransportError(f"MQTT expected SUBACK(9), got {stype}")

        ts_ms = int(time.time() * 1000)
        rnd = (int.from_bytes(os.urandom(1), "big") % 90) + 10
        msg_id = f"10{uid}{ts_ms}{rnd}"
        req_payload = json.dumps(
            {
                "protocol_ver": "2.0",
                "msg_id": msg_id,
                "target_id": vin,
                "service_type": 19,
                "msg_type": 2,
                "msg_content": {"cmd_type": 2},
            },
            separators=(",", ":"),
        ).encode("utf-8")
        pub_topic = f"Xmart/Send/User/{uid}"
        sock.sendall(_mqtt_packet(3, 0, _mqtt_utf8(pub_topic) + req_payload))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportError("timed out waiting for MQTT live vehicle status reply")
            sock.settimeout(remaining)
            try:
                ptype, flags, pbody = _mqtt_recv_packet(sock)
            except socket.timeout as exc:
                raise TransportError("timed out waiting for MQTT live vehicle status reply") from exc
            if ptype != 3 or len(pbody) < 2:
                continue
            tlen = struct.unpack(">H", pbody[:2])[0]
            qos = (flags >> 1) & 0x03
            off = 2 + tlen + (2 if qos > 0 else 0)
            try:
                envelope = json.loads(pbody[off:].decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(envelope, dict):
                continue
            if envelope.get("vin") and envelope.get("vin") != vin:
                continue
            mc = envelope.get("msg_content")
            # Initial confirmation frame has no 'instant'; wait for the full snapshot frame.
            if isinstance(mc, dict) and isinstance(mc.get("instant"), dict):
                return mc
    finally:
        try:
            sock.sendall(_mqtt_packet(14, 0, b""))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _tri_state(val: Any) -> Optional[int]:
    if val is True or val == 1:
        return 1
    if val is False or val == 0:
        return 0
    return None


def _valid_tpms(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num <= 0 or num == _TPMS_INVALID_SENTINEL:
        return None
    return num


def parse_live_mqtt_status(msg_content: Mapping[str, Any]) -> Tuple[VehicleState, Dict[str, Optional[float]]]:
    """Convert an MQTT ``st=19`` ``msg_content`` payload into ``(VehicleState, tires)``."""
    inst = msg_content.get("instant") if isinstance(msg_content.get("instant"), Mapping) else {}
    inter = msg_content.get("interval") if isinstance(msg_content.get("interval"), Mapping) else {}
    chg = inst.get("charge") if isinstance(inst.get("charge"), Mapping) else {}
    odo = inst.get("odometer") if isinstance(inst.get("odometer"), Mapping) else {}
    door = inst.get("door") if isinstance(inst.get("door"), Mapping) else {}
    win = inst.get("window") if isinstance(inst.get("window"), Mapping) else {}
    hvac = inst.get("hvac") if isinstance(inst.get("hvac"), Mapping) else {}
    ext = inst.get("ext") if isinstance(inst.get("ext"), Mapping) else {}
    tpms = inst.get("tpms") if isinstance(inst.get("tpms"), Mapping) else {}
    drv = inter.get("drive") if isinstance(inter.get("drive"), Mapping) else {}

    # Active charging: time_to_complete_charge_min > 0 or charging_state == 1.
    # Note: charging_state == 15 is observed as idle/not charging on live cars.
    ttcc_min = chg.get("time_to_complete_charge_min")
    chg_state = chg.get("charging_state")
    is_charging = (
        (isinstance(ttcc_min, (int, float)) and ttcc_min > 0)
        or chg_state == 1
    )

    lat_raw = drv.get("latitude")
    lon_raw = drv.get("longitude")
    coord_valid = drv.get("coordValid")
    coord_type = drv.get("coordType")
    lat: Optional[float] = None
    lon: Optional[float] = None
    if (
        isinstance(lat_raw, (int, float))
        and isinstance(lon_raw, (int, float))
        and (lat_raw != 0 or lon_raw != 0)
        and coord_valid != 0
    ):
        if coord_type == 2:
            lat, lon = gcj02_to_wgs84(float(lat_raw), float(lon_raw))
            lat = round(lat, 6)
            lon = round(lon, 6)
        else:
            lat = round(float(lat_raw), 6)
            lon = round(float(lon_raw), 6)

    avail = odo.get("avalible_driving_distance")
    avail_clean = round(float(avail), 1) if isinstance(avail, (int, float)) else None
    soc = chg.get("battery_soc")
    soc_clean = float(soc) if isinstance(soc, (int, float)) else None
    mileage = odo.get("total_mileage")
    mileage_clean = float(mileage) if isinstance(mileage, (int, float)) else None

    state = VehicleState(
        total_mileage=mileage_clean,
        available_distance=avail_clean,
        range_type=odo.get("range_type") if isinstance(odo.get("range_type"), int) else None,
        battery_soc=soc_clean,
        battery_keep_warm_status=chg.get("battery_keep_warm_status") if isinstance(chg.get("battery_keep_warm_status"), int) else None,
        fast_charge_port_status=1 if is_charging else 0,
        slow_charge_port_status=0,
        driver_door_lock_st=_tri_state(door.get("driver_door_lock_st")),
        trunk_ajar_st=_tri_state(door.get("trunk_ajar_st")),
        temp_lock_st=_tri_state(door.get("temp_lock_st")),
        front_left_window=win.get("front_left_window_position") if isinstance(win.get("front_left_window_position"), int) else None,
        front_right_window=win.get("front_right_window_position") if isinstance(win.get("front_right_window_position"), int) else None,
        rear_left_window=win.get("rear_left_window_position") if isinstance(win.get("rear_left_window_position"), int) else None,
        rear_right_window=win.get("rear_right_window_position") if isinstance(win.get("rear_right_window_position"), int) else None,
        hvac_on=_tri_state(hvac.get("hvac_on")),
        sentinel_mode_sensitivity=ext.get("sentinel_mode_sensitivity") if isinstance(ext.get("sentinel_mode_sensitivity"), int) else None,
        sentinel_mode_video_enable=ext.get("sentinel_mode_video_enable") if isinstance(ext.get("sentinel_mode_video_enable"), int) else None,
        latitude=lat,
        longitude=lon,
        raw=dict(msg_content),
    )
    tires: Dict[str, Optional[float]] = {
        "tire_fl": _valid_tpms(tpms.get("tpms_pressure_fl")),
        "tire_fr": _valid_tpms(tpms.get("tpms_pressure_fr")),
        "tire_rl": _valid_tpms(tpms.get("tpms_pressure_rl")),
        "tire_rr": _valid_tpms(tpms.get("tpms_pressure_rr")),
    }
    return state, tires


def poll_once_to_db(
    db_path: Path,
    *,
    env_path: Optional[Path] = None,
    timeout: float = 15.0,
    redact: bool = True,
    processor: Optional[Any] = None,
) -> Dict[str, Any]:
    """Poll real-time vehicle state via cloud API + MQTT st=19 and persist to SQLite."""
    environ: Dict[str, str] = dict(os.environ)
    if env_path is not None:
        environ.update(load_env_file(env_path))

    creds = merge_env(Credentials(), environ)
    ca_raw = (environ.get(CA_BUNDLE_ENV) or "").strip()
    ca_bundle = Path(ca_raw) if ca_raw else None
    base_url = (environ.get(WIDGET_BASE_ENV) or WIDGET_BASE).strip() or WIDGET_BASE
    client_info_json = environ.get("XPENG_CLIENT_INFO_JSON")

    client = LiveCloudClient(
        creds,
        base_url=base_url,
        ca_bundle=ca_bundle,
        client_info_json=client_info_json,
        env_path=env_path,
        timeout=timeout,
    )

    vehicles = client.fetch_vehicles()
    target_vin = creds.vin
    if not target_vin and vehicles:
        target_vin = vehicles[0].vin
    if not target_vin:
        raise ConfigurationError("no VIN available from credentials or myVehicles")

    mqtt_account = client.fetch_mqtt_account()
    raw_status = query_live_status_mqtt(
        creds.uid,
        creds.device_id,
        target_vin,
        mqtt_account,
        ca_bundle=ca_bundle,
        timeout=timeout,
    )
    state, tires = parse_live_mqtt_status(raw_status)
    now = time.time()

    session_info: Optional[Dict[str, Any]] = None
    db = Database(db_path)
    try:
        for v in vehicles:
            db.upsert_vehicle(v)
        db.add_state(target_vin, state, observed_at=now)
        if any(v is not None for v in tires.values()):
            db.add_tire_reading(target_vin, tires, observed_at=now)
        if processor is not None:
            session_info = processor.process(db, target_vin, state, raw_status, now)
        db.log_poll("mqtt:service_type=19", True, vin=target_vin, rows=1)
    finally:
        db.close()

    summary: Dict[str, Any] = {
        "ok": True,
        "observed_at": now,
        "vehicles": len(vehicles),
        "vin": f"<redacted:len={len(target_vin)}>" if redact else target_vin,
        "battery_soc": state.battery_soc,
        "available_distance": state.available_distance,
        "total_mileage": state.total_mileage,
        "charging": state.is_charging,
        "driver_door_lock_st": state.driver_door_lock_st,
        "hvac_on": state.hvac_on,
        "tires": tires,
        "has_gps": state.latitude is not None and state.longitude is not None,
    }
    if session_info is not None:
        summary["session"] = {
            "mode": session_info.get("mode"),
            "next_interval_s": session_info.get("next_interval_s"),
            "idle_streak": session_info.get("idle_streak"),
            "drive_state": (session_info.get("drive") or {}).get("status"),
            "charge_state": (session_info.get("charge") or {}).get("status"),
        }
    return summary


def run_live_loop(
    db_path: Path,
    *,
    env_path: Optional[Path] = None,
    interval: float = 300.0,
    timeout: float = 15.0,
    redact: bool = True,
    adaptive: bool = True,
    active_interval: float = 60.0,
    idle_interval: float = 600.0,
    max_idle_interval: float = 900.0,
    geofence_file: Optional[Path] = None,
    tariff_file: Optional[Path] = None,
) -> int:
    """Continuously poll live vehicle status into SQLite with graceful shutdown."""
    from .geofence import FenceSet
    from .live_sessions import LiveSessionProcessor, load_tariffs

    stop = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    fences = FenceSet.load(geofence_file) if geofence_file is not None and geofence_file.is_file() else None
    tariffs = load_tariffs(tariff_file) if tariff_file is not None and tariff_file.is_file() else None
    processor = LiveSessionProcessor(
        fences=fences,
        tariffs=tariffs,
        active_s=active_interval,
        idle_s=idle_interval,
        max_idle_s=max_idle_interval,
    )

    backoff = 30.0
    while not stop:
        try:
            summary = poll_once_to_db(
                db_path,
                env_path=env_path,
                timeout=timeout,
                redact=redact,
                processor=processor,
            )
            backoff = 30.0
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            if adaptive and isinstance(summary.get("session"), dict):
                next_s = summary["session"].get("next_interval_s")
                sleep_for = max(30.0, float(next_s if next_s is not None else interval))
            else:
                sleep_for = max(30.0, float(interval))
        except NotAuthenticatedError as exc:
            print(
                json.dumps({"ok": False, "fatal_auth": True, "error": str(exc)}, ensure_ascii=False),
                flush=True,
            )
            return 2
        except Exception as exc:
            print(
                json.dumps({"ok": False, "retry_in_s": backoff, "error": str(exc)}, ensure_ascii=False),
                flush=True,
            )
            sleep_for = backoff
            backoff = min(backoff * 2.0, 900.0)

        deadline = time.monotonic() + sleep_for
        while not stop and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    return 0
