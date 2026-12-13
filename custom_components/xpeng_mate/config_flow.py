"""Config flow for XPengMate.

Validates directory structure and local files only (plain-text token XML
for ``offline`` mode, or SQLite collector database for ``sqlite`` mode).
No network probes are performed during configuration.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required("data_dir"): str,
        vol.Optional("scan_interval", default=60): vol.All(
            int, vol.Range(min=30, max=600)
        ),
        vol.Optional("transport", default="offline"): vol.In(["offline", "sqlite"]),
        vol.Optional("db_path", default=""): str,
        vol.Optional("vin", default=""): str,
    }
)


def _validate_data_dir(data_dir: str) -> tuple[bool, str]:
    """Check that data_dir exists and contains expected subdirs.

    Returns (ok, error_code).  error_code is empty on success.
    """
    path = Path(data_dir)
    if not path.is_dir():
        return False, "invalid_data_dir"

    prefs_dir = path / "shared_prefs"
    if not prefs_dir.is_dir():
        return False, "invalid_data_dir"

    # Check for at least one readable XML with a token
    token_keys = {"ACCESS_TOKEN", "REFRESHTOKEN", "UID"}
    found_token = False
    for xml_file in prefs_dir.glob("*.xml"):
        try:
            tree = ET.parse(xml_file)
            root = tree.getroot()
        except (ET.ParseError, OSError):
            continue
        for elem in root:
            if elem.get("name", "") in token_keys and elem.text:
                found_token = True
                break
        if found_token:
            break

    if not found_token:
        return False, "no_tokens"

    return True, ""


def _validate_sqlite_db(data_dir: str, db_path: str) -> tuple[bool, str]:
    """Check that the target SQLite database exists as a regular file."""
    target = Path(db_path) if db_path.strip() else Path(data_dir) / "xpengmate.db"
    if not target.is_file():
        return False, "invalid_db_path"
    return True, ""


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str]:
    """Validate the user input locally without performing network probes."""
    data_dir = data["data_dir"]
    transport = data.get("transport", "offline")

    if transport == "sqlite":
        ok, error_code = await hass.async_add_executor_job(
            _validate_sqlite_db, data_dir, data.get("db_path", "")
        )
    else:
        ok, error_code = await hass.async_add_executor_job(_validate_data_dir, data_dir)

    if not ok:
        raise ValueError(error_code)

    label = Path(data.get("db_path") or data_dir).name
    return {"title": f"XPengMate ({label})"}


class XPengConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for XPengMate."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except ValueError as exc:
                _LOGGER.error("Validation failed: %s", exc)
                errors["base"] = str(exc)
            except Exception:
                _LOGGER.exception("Unexpected exception during validation")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(title=info["title"], data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )
