"""Domain models for XPeng integration — pure stdlib, no network."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TokenStore:
    """Holds OAuth2 credentials parsed from plain-text SharedPreferences XML.

    Only plain-text XML values are populated.  EncryptedSharedPreferences,
    MMKV, and TEE/Keystore data are NOT loaded — those formats require
    device-specific decryption that is not available here.
    """

    access_token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    uid: str = ""
    ptoken: str = field(default="", repr=False)
    device_id: str = ""
    expires_at: float = 0.0


@dataclass
class VehicleStatus:
    """Aggregated vehicle state returned by status polling.

    ``None`` means the value was not reported (unknown).  It is deliberately
    distinct from ``False``, which means the vehicle reported "off".
    """

    battery_level: int | None = None
    range_km: int | None = None
    charge_status: str | None = None  # idle / charging / complete / error
    is_charging: bool | None = None  # None = not reported (unknown)
    is_plugged_in: bool | None = None  # None = not reported (unknown)
    is_locked: bool | None = None
    is_climate_on: bool | None = None  # None = not reported (unknown)
    climate_temp: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    gcj02_latitude: float | None = None
    gcj02_longitude: float | None = None
    # Tire pressure (FL/FR/RL/RR) — unverified: unit and verb semantics are
    # unknown, so values are carried raw with no conversion or unit claim.
    # None = not reported (unknown), distinct from a reported 0.
    tire_fl: float | None = None
    tire_fr: float | None = None
    tire_rl: float | None = None
    tire_rr: float | None = None
    # Extended telemetry — None means not reported (unknown), never fabricated.
    total_mileage: float | None = None
    cabin_temp: float | None = None
    charge_power_kw: float | None = None
    charge_voltage: float | None = None
    charge_current: float | None = None
    charge_minutes_remaining: int | None = None
    trunk_open: bool | None = None
    doors_open: bool | None = None
    windows_open: bool | None = None
    sentry_mode: bool | None = None
    last_update: float | None = None
    raw: dict = field(default_factory=dict)


class XPengAPIError(Exception):
    """Raised on non-200 API envelope."""

    def __init__(self, code: int, msg: str) -> None:
        self.code = code
        self.msg = msg
        super().__init__(f"XPeng API error {code}: {msg}")
