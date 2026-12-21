"""Built-in lightweight read-only Web Dashboard server (``xpengmate serve``).

Pure-stdlib ``ThreadingHTTPServer`` serving the offline HTML telemetry report
and a read-only JSON status endpoint directly from the SQLite database:

- ``GET /`` (or ``GET /index.html``): live HTML report rendered via
  :func:`xpengmate.webreport.render_html` (supports ``?days=N&vin=...``).
- ``GET /api/status``: read-only JSON summary of vehicles, latest snapshots
  (including tire pressures and coordinates when present), and row counts.
  Zero credentials are loaded or exposed.
- ``GET /healthz``: ``{"ok": true, "version": ..., "db_exists": ...}``.

Binds ``127.0.0.1:8080`` by default so the dashboard stays local unless the
operator explicitly passes ``--host``. Opens a short-lived :class:`Database`
per request to honor SQLite's thread-locality rule under WAL mode.
"""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .models import UNKNOWN_UNIT
from .storage import Database
from .vehicle_models import vehicle_model_label
from .webreport import render_html

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_DAYS",
    "build_status_payload",
    "dispatch_request",
    "build_server",
    "serve_forever",
]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_DAYS = 30
_MAX_DAYS = 3650

_SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_days(raw: Optional[str], default_days: int) -> int:
    if raw is None or raw == "":
        return max(0, min(int(default_days), _MAX_DAYS))
    try:
        val = int(raw)
    except ValueError:
        return max(0, min(int(default_days), _MAX_DAYS))
    if val <= 0:
        return 0
    return min(val, _MAX_DAYS)


def _row_field(row: Any, name: str) -> Any:
    if row is None:
        return None
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def _redact_vin(vin: Any) -> Any:
    if vin is None:
        return None
    if not isinstance(vin, str) or len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def _load_teslamate_summary_fn() -> Any:
    """Lazily load ``build_teslamate_summary`` if available."""
    for mod_name in (".analytics_ext", ".stats", ".analytics"):
        try:
            import importlib
            mod = importlib.import_module(mod_name, package=__package__)
            fn = getattr(mod, "build_teslamate_summary", None)
            if callable(fn):
                return fn
        except ImportError:
            continue
    return None


_SENSITIVE_ANALYTICS_KEYS = frozenset({
    "plate_no",
    "plate",
    "latitude",
    "longitude",
    "lat",
    "lon",
    "lng",
})


def _redact_analytics(
    obj: Any,
    raw_vin: str,
    masked_vin: Any,
    raw_plate: Optional[str] = None,
) -> Any:
    """Recursively strip VIN, plate numbers and coordinates from analytics data."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for key, value in obj.items():
            kl = key.lower()
            if kl in _SENSITIVE_ANALYTICS_KEYS:
                cleaned[key] = None
            elif kl == "vin" and isinstance(value, str):
                cleaned[key] = masked_vin if value == raw_vin else _redact_vin(value)
            else:
                cleaned[key] = _redact_analytics(value, raw_vin, masked_vin, raw_plate)
        return cleaned
    if isinstance(obj, list):
        return [_redact_analytics(item, raw_vin, masked_vin, raw_plate) for item in obj]
    if isinstance(obj, str):
        text = obj
        if raw_vin and raw_vin in text:
            text = text.replace(raw_vin, str(masked_vin))
        if raw_plate and raw_plate in text:
            text = text.replace(raw_plate, "***")
        return text
    return obj


def build_status_payload(db_path: Path, *, redact: bool = False) -> Dict[str, Any]:
    """Build the read-only ``/api/status`` JSON payload from ``db_path``."""
    exists = db_path.exists()
    payload: Dict[str, Any] = {
        "ok": True,
        "version": __version__,
        "generated_at": _utc_now_iso(),
        "db_exists": exists,
        "unit_status": UNKNOWN_UNIT,
        "vehicles": [],
    }
    if redact:
        payload["redacted"] = True
    if not exists:
        return payload

    summary_fn = _load_teslamate_summary_fn()
    db = Database(db_path, read_only=True)
    try:
        vehicles_out: List[Dict[str, Any]] = []
        for v in db.vehicles():
            vin = v["vin"]
            raw_plate = _row_field(v, "plate_no")
            masked_vin = _redact_vin(vin)
            code = _row_field(v, "vehicle_type_code")
            name = _row_field(v, "vehicle_type_name")
            latest = db.latest_state(vin)
            state_out: Optional[Dict[str, Any]] = None
            if latest is not None:
                lat = None if redact else _row_field(latest, "latitude")
                lon = None if redact else _row_field(latest, "longitude")
                state_out = {
                    "observed_at": _row_field(latest, "observed_at"),
                    "battery_soc": _row_field(latest, "battery_soc"),
                    "available_distance": _row_field(latest, "available_distance"),
                    "total_mileage": _row_field(latest, "total_mileage"),
                    "charging": _row_field(latest, "charging"),
                    "driver_door_lock_st": _row_field(latest, "driver_door_lock_st"),
                    "hvac_on": _row_field(latest, "hvac_on"),
                    "latitude": lat,
                    "longitude": lon,
                    "tires": {
                        "fl": _row_field(latest, "tire_fl"),
                        "fr": _row_field(latest, "tire_fr"),
                        "rl": _row_field(latest, "tire_rl"),
                        "rr": _row_field(latest, "tire_rr"),
                        "updated_at": _row_field(latest, "tire_updated_at"),
                        "unit": UNKNOWN_UNIT,
                    },
                }
            entry: Dict[str, Any] = {
                "vin": masked_vin if redact else vin,
                "plate_no": None if redact else raw_plate,
                "vehicle_type_code": code,
                "vehicle_type_name": name,
                "model_label": vehicle_model_label(code, name),
                "counts": db.stats(vin),
                "latest_state": state_out,
            }
            if summary_fn is not None:
                try:
                    analytics = summary_fn(db, vin=vin)
                except Exception:
                    analytics = None
                if analytics:
                    entry["analytics"] = (
                        _redact_analytics(
                            analytics,
                            vin,
                            masked_vin,
                            raw_plate if isinstance(raw_plate, str) else None,
                        )
                        if redact
                        else analytics
                    )
            vehicles_out.append(entry)
        payload["vehicles"] = vehicles_out
    finally:
        db.close()
    return payload


def _empty_db_html(db_path: Path) -> str:
    safe_path = html.escape(str(db_path), quote=True)
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>XPengMate Dashboard</title>"
        "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;"
        "background:#0f172a;color:#e2e8f0;margin:0;padding:48px 24px}"
        ".card{max-width:640px;margin:0 auto;background:#1e293b;border:1px solid #334155;"
        "border-radius:12px;padding:28px}code{background:#0f172a;padding:2px 6px;"
        "border-radius:4px;color:#38bdf8}</style></head><body><div class='card'>"
        "<h1>XPengMate Dashboard</h1>"
        f"<p>数据库文件尚未创建：<code>{safe_path}</code></p>"
        "<p>请先运行 <code>xpengmate collect</code> 或 <code>xpengmate daemon</code> "
        "采集遥测数据，刷新此页面即可查看离线图表。</p>"
        "</div></body></html>"
    )


def dispatch_request(
    db_path: Path,
    target: str,
    *,
    default_days: int = DEFAULT_DAYS,
    redact: bool = False,
) -> Tuple[int, str, bytes]:
    """Pure request router for testing and HTTP handling.

    Returns ``(status_code, content_type, body_bytes)``.
    """
    parsed = urlsplit(target)
    route = parsed.path or "/"
    query = parse_qs(parsed.query, keep_blank_values=False)

    if route == "/healthz":
        body = json.dumps(
            {
                "ok": True,
                "version": __version__,
                "db_exists": db_path.exists(),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route == "/api/status":
        body = json.dumps(
            build_status_payload(db_path, redact=redact),
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route in ("/", "/index.html"):
        if not db_path.exists():
            return 200, "text/html; charset=utf-8", _empty_db_html(db_path).encode("utf-8")
        days = _parse_days((query.get("days") or [None])[0], default_days)
        vin = (query.get("vin") or [None])[0] or None
        db = Database(db_path, read_only=True)
        try:
            doc = render_html(db, vin=vin, days=days)
        finally:
            db.close()
        return 200, "text/html; charset=utf-8", doc.encode("utf-8")

    body = json.dumps({"error": "not_found", "path": route}, ensure_ascii=False).encode("utf-8")
    return 404, "application/json; charset=utf-8", body


def build_server(
    db_path: Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    default_days: int = DEFAULT_DAYS,
    redact: bool = False,
) -> ThreadingHTTPServer:
    """Create a configured read-only ``ThreadingHTTPServer`` (not yet serving)."""
    resolved = Path(db_path)

    class _DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            try:
                status, content_type, body = dispatch_request(
                    resolved,
                    self.path,
                    default_days=default_days,
                    redact=redact,
                )
            except Exception as exc:  # pragma: no cover - defensive 500 path
                status = 500
                content_type = "application/json; charset=utf-8"
                body = json.dumps(
                    {"error": "internal_error", "detail": type(exc).__name__}
                ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for hk, hv in _SECURITY_HEADERS:
                self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), _DashboardHandler)


def serve_forever(
    db_path: Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    default_days: int = DEFAULT_DAYS,
    redact: bool = False,
) -> None:
    """Start the dashboard server and block until interrupted."""
    server = build_server(
        db_path,
        host=host,
        port=port,
        default_days=default_days,
        redact=redact,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
