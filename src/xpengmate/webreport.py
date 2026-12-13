"""Single-file HTML report.

:func:`render_html` turns a :class:`~xpengmate.storage.Database` into one
self-contained HTML document: inline CSS, inline SVG, no webfonts, no scripts,
no network requests of any kind. The collector routinely runs on an air-gapped
LAN machine, where a CDN-referencing dashboard degrades into unstyled text.

Two rules shape every section:

**Never invent a number.** :mod:`xpengmate.stats` deliberately returns
``None`` where a metric cannot be computed honestly, and labels the rest with
an unconfirmed unit. This module renders ``None`` as an explicit "unavailable"
marker and never as ``0``; a section with nothing behind it says so instead of
drawing a flat, plausible-looking chart. An empty charge-energy column stays
empty rather than becoming a zero-height bar, because "the car moved no energy"
and "no endpoint ever reported energy" are exactly the two things a telemetry
dashboard exists to keep apart.

**Never name a unit.** The server's schema pins field *types* and says nothing
about km-vs-m, seconds-vs-milliseconds or watts. Every unit rendered here is
read off the ``stats`` result object it belongs to (``distance_unit``,
``energy_unit``, ``duration_unit``, ``speed_unit``, ``power_unit``,
``soc_scale``) or :data:`~xpengmate.stats.UNKNOWN_UNIT` when that section
is empty — never a literal written in this module, which could drift away from
the constant it claims to report.

Implementation notes: standard library only, no charting dependency. Charts are
laid out here and emitted as SVG paths, so the file needs no JavaScript to
render. Timestamps are UTC, matching the bucketing in
``stats.efficiency_trend`` — trips carry no timezone, so rendering local time
would slide a trip across a day boundary.

The raw SQL here is the ``vehicle_states`` window query, issued through
:meth:`xpengmate.storage.Database.aggregate`. ``storage`` is deliberately a
thin per-row API with no range queries, and ``stats`` uses the same escape
hatch for the same reason; windowing the highest-volume table in the schema in
Python instead would mean reading every poll ever recorded in order to plot the
last thirty days of them.
"""

from __future__ import annotations

import html
import math
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Sequence, Set, Tuple

from . import stats
from .errors import ConfigurationError
from .export import UNREPRESENTABLE
from .storage import Database
from .vehicle_models import vehicle_model_label

__all__ = ["render_html"]

#: Two epoch scales, named so that no call site hard-codes either one.
#: Which database columns use which is documented on :func:`_sec_to_ms`.
_SEC_PER_DAY = 86_400
_MS_PER_DAY = _SEC_PER_DAY * 1000

#: Fallback unit label. Deliberately not a locally-written literal: the point of
#: the page is that it reports what ``stats`` says, not what this module believes.
_UNCONFIRMED = stats.UNKNOWN_UNIT

#: Chinese gloss for each unit string ``stats`` can emit. A string with no entry
#: is still shown verbatim — an unrecognised label is itself information.
_UNIT_GLOSS = {
    _UNCONFIRMED: "未确认",
    "kwh_if_capacity_supplied": "只有调用方提供电池容量时才有意义",
}

#: Marker for a value the database cannot honestly supply. Not "0", not blank.
_NO_DATA = "暂无数据"
_NA = "—"

#: The two spans a section can be rendered over. Named because every caption,
#: tile label and table hint quotes whichever one actually applied: a section
#: must never imply a window it quietly dropped.
_SCOPE_WINDOW = "窗口内"
_SCOPE_ALL = "全部历史"

#: Rows fetched from ``stats`` before the window filter, then the number the page
#: will actually show. The prefetch is wider because ``stats`` exposes no
#: time-window argument, so older-than-window rows have to be filtered here.
_TRIP_PREFETCH = 2_000
_TRIP_ROWS = 200
_CHARGING_PREFETCH = 400
_CHARGING_ROWS = 200
#: Cap on rows pulled from the high-volume state table before thinning.
_STATE_ROWS = 20_000
#: Cap on points in one drawn polyline; past this the chart admits it thinned.
_CHART_POINTS = 520


# --- formatting ------------------------------------------------------------

def _esc(value: Any) -> str:
    """HTML-escape anything that came out of the database.

    Every database-sourced string — VIN, plate, model name, location, poll
    message — goes through this before it reaches the document. Values produced
    by the formatters below are already restricted to digits, punctuation and a
    fixed vocabulary, and are interpolated without escaping. Nothing is escaped
    twice: a helper that escapes internally returns markup that callers embed
    as-is, and a value handed to a helper that escapes is passed raw.
    """
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _fmt_epoch(value: Any, *, divisor: float, unit: str, pattern: str) -> str:
    """One stored epoch value -> ``pattern``, or a diagnosable marker.

    :func:`export.iso_utc` already answers an epoch no ``datetime`` can hold
    with an ``unrepresentable:`` marker instead of an exception, because a
    seconds/milliseconds mixup in stored data is a fact to be *reported*, not
    a reason to lose the report. The helpers must not call
    ``datetime.fromtimestamp`` bare: one absurd row would raise ``ValueError``
    out of :func:`_trips_table` and take the whole document with it, and
    ``cli.main`` only catches ``XPengMateError``, so the user would get a
    traceback instead of a diagnosis.

    ``divisor``/``unit`` say what scale ``value`` is in and are only used to
    label the marker, mirroring ``export.iso_utc``'s ``unit=`` argument. The
    prefix is :data:`export.UNREPRESENTABLE` rather than a second literal, so
    the CSV and the page cannot drift into spelling the same diagnosis two
    ways. The markers stay inside the fixed vocabulary :func:`_esc` documents
    for formatter output, because :func:`_footer` interpolates ``window_label``
    without escaping: no database content reaches them, not even the offending
    value.
    """
    if value is None:
        return _NA
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "%s:non-numeric" % (UNREPRESENTABLE,)
    except OverflowError:
        # An int too large for a float is out of range by definition; this is
        # the shape ``json`` hands back for an absurdly large integer.
        return "%s:out-of-range" % (UNREPRESENTABLE,)
    try:
        moment = datetime.fromtimestamp(number / divisor, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "%s:out-of-range:%.0f%s" % (UNREPRESENTABLE, number, unit)
    return moment.strftime(pattern)


def _fmt_ms(value: Optional[int], *, span_ms: Optional[int] = None) -> str:
    """Epoch milliseconds as a UTC string; the time part drops on wide ranges."""
    pattern = ("%Y-%m-%d %H:%M" if span_ms is not None
               and span_ms <= 2 * _MS_PER_DAY else "%Y-%m-%d")
    return _fmt_epoch(value, divisor=1000.0, unit="ms", pattern=pattern)


def _fmt_clock(value: Optional[int]) -> str:
    """Epoch milliseconds as a full UTC timestamp, for table cells."""
    return _fmt_epoch(value, divisor=1000.0, unit="ms",
                      pattern="%Y-%m-%d %H:%M:%S")


def _sec_to_ms(value: Optional[float]) -> Optional[int]:
    """Epoch **seconds** → epoch milliseconds. The only such conversion here.

    THE UNIT TRAP. Two different epochs coexist in one schema and mixing them
    up is silent rather than loud:

    * ``vehicle_states.observed_at``, ``charging_sessions.started_at`` and
      ``charging_sessions.ended_at`` are **seconds**. They are written by
      ``storage`` from Python's ``time.time()``, i.e. the collector's own
      clock, and they are stored as ``REAL``.
    * ``trips.start_ts_ms`` / ``trips.end_ts_ms``, ``stats``' ``
      bucket_start_ms`` and every other ``*_ts_ms`` are **milliseconds**,
      because the server's own fields are.

    Getting it backwards shifts a chart's x-axis by 1000× — the series
    collapses onto one pixel or lands in 1970 — and, worse, a window filter
    built on the wrong scale rejects *every* row while still returning a
    plausible empty page. So the conversion lives here and nowhere else.
    """
    if value is None:
        return None
    return int(round(float(value) * 1000))


def _fmt_sec(value: Optional[float], *, pattern: Optional[str] = None) -> str:
    """Epoch **seconds** as a UTC string — the mirror of :func:`_fmt_clock`.

    Kept as its own function so that reading any call site tells you which
    scale that column is in, instead of making the reader recall which table
    a bare ``fromtimestamp`` came from. ``pattern=None`` renders a full
    timestamp; pass a ``strftime`` pattern for the short axis labels.

    The value is formatted straight from its own scale rather than through
    :func:`_sec_to_ms`: that round trip rounds to the nearest millisecond, which
    can carry a ``.9995`` second into the next second and make this page disagree
    with the CSV export, which formats ``observed_at`` directly from seconds.
    """
    return _fmt_epoch(value, divisor=1.0, unit="s",
                      pattern=pattern or "%Y-%m-%d %H:%M:%S")


def _fmt_duration(seconds: Optional[float]) -> str:
    """Collector wall-clock seconds as ``H:MM:SS``.

    Unlike the durations in ``trips``, this one *is* in seconds: it is the
    difference between two ``time.time()`` readings this collector took itself,
    so no server field's unit is in question. Labelled as such on the page.
    """
    if seconds is None:
        return _NA
    total = int(round(float(seconds)))
    sign = "-" if total < 0 else ""
    total = abs(total)
    return f"{sign}{total // 3600}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _fmt_num(value: Optional[float], digits: Optional[int] = None) -> str:
    """Thousands-separated number whose precision follows its magnitude."""
    if value is None:
        return _NA
    number = float(value)
    if digits is None:
        magnitude = abs(number)
        if number == 0 or magnitude >= 1000:
            digits = 0
        elif magnitude >= 100:
            digits = 1
        elif magnitude >= 1:
            digits = 2
        else:
            digits = 4
    return f"{number:,.{digits}f}"


def _fmt_pct(value: Optional[float]) -> str:
    """A ratio as a percentage.

    Percentages survive a unit error that an absolute does not, which is why the
    assisted-share and mode-share cells are the ones worth reading.
    """
    if value is None:
        return _NA
    return f"{float(value) * 100:.1f}%"


def _na(reason: str = "服务端未提供该值") -> str:
    """An unavailable value: a dash carrying its reason, never a zero."""
    return f'<span class="na" title="{_esc(reason)}">{_NA}</span>'


def _unit_tag(unit: str) -> str:
    """Render a ``stats`` unit string verbatim, glossed in Chinese."""
    return (f'<span class="unit" title="stats.py 中的值：{_esc(unit)}">'
            f'{_esc(unit)}<em>{_esc(_UNIT_GLOSS.get(unit, "单位未知"))}</em></span>')


def _empty(message: str = _NO_DATA, hint: str = "") -> str:
    detail = f'<span class="hint">{_esc(hint)}</span>' if hint else ""
    return f'<p class="empty">{_esc(message)}{detail}</p>'


def _thinned(points: Sequence[Tuple[int, Optional[float]]], *,
             cap: int = _CHART_POINTS
             ) -> Tuple[List[Tuple[int, Optional[float]]], int]:
    """Stride-sample a series down to ``cap`` points, keeping the last one.

    ``None`` entries survive the stride so a genuine data gap stays a gap
    instead of being bridged by the thinning. Returns the new series and how
    many points were dropped, so the chart can admit it.
    """
    if len(points) <= cap:
        return list(points), 0
    step = math.ceil(len(points) / cap)
    kept = list(points[::step])
    if kept[-1] != points[-1]:
        kept.append(points[-1])
    return kept, len(points) - len(kept)


# --- charts ----------------------------------------------------------------

_CHART_W, _CHART_H = 780, 210
_PAD_L, _PAD_R, _PAD_T, _PAD_B = 68, 14, 16, 34
_PLOT_W = _CHART_W - _PAD_L - _PAD_R
_PLOT_H = _CHART_H - _PAD_T - _PAD_B
_Y_TICKS = 4


def _axis_digits(span: float) -> int:
    if span >= 100:
        return 0
    if span >= 1:
        return 1
    if span >= 0.01:
        return 3
    return 5


def _pad_domain(low: float, high: float) -> Tuple[float, float]:
    """Widen a data range so the line does not touch the frame."""
    if high - low <= 0:
        pad = abs(high) * 0.05 or 1.0
        return low - pad, high + pad
    pad = (high - low) * 0.08
    return low - pad, high + pad


def _x_ticks(xmin: int, xmax: int, count: int = 4) -> List[int]:
    if xmax <= xmin:
        return [xmin]
    step = (xmax - xmin) / count
    return [int(round(xmin + i * step)) for i in range(count + 1)]


def _open_chart(aria: str) -> str:
    return (f'<svg class="chart" viewBox="0 0 {_CHART_W} {_CHART_H}" '
            f'role="img" aria-label="{_esc(aria)}">')


def _close_chart(y_label: str, caption: str) -> str:
    return ("</svg>"
            f'<figcaption><span class="y-label">{_esc(y_label)}</span>'
            f"{_esc(caption)}</figcaption></figure>")


def _line_chart(points: Sequence[Tuple[int, Optional[float]]], *,
                y_label: str, caption: str, empty_msg: str,
                empty_hint: str = "",
                colour: str = "var(--accent)") -> str:
    """One time series as inline SVG.

    ``points`` is ``(epoch_ms, value)``, with ``value=None`` meaning "the server
    said nothing here". Missing values break the line; they are never bridged
    and never drawn at zero.
    """
    usable = [(x, y) for x, y in points if x is not None and y is not None]
    if len(usable) < 2:
        return _empty(empty_msg, empty_hint)

    xs = [x for x, _ in points if x is not None]
    xmin, xmax = min(xs), max(xs)
    if xmax == xmin:
        xmax = xmin + 1
    ymin, ymax = _pad_domain(min(y for _, y in usable),
                             max(y for _, y in usable))

    def sx(x: int) -> float:
        return _PAD_L + (x - xmin) / (xmax - xmin) * _PLOT_W

    def sy(y: float) -> float:
        return _PAD_T + _PLOT_H - (y - ymin) / (ymax - ymin) * _PLOT_H

    series, dropped = _thinned(points)
    digits = _axis_digits(ymax - ymin)
    span = xmax - xmin

    parts: List[str] = []
    for i in range(_Y_TICKS + 1):
        value = ymin + (ymax - ymin) * i / _Y_TICKS
        y = sy(value)
        parts.append(f'<line class="grid" x1="{_PAD_L}" y1="{y:.1f}" '
                     f'x2="{_PAD_L + _PLOT_W}" y2="{y:.1f}"/>')
        parts.append(f'<text class="axis" x="{_PAD_L - 8}" y="{y + 4:.1f}" '
                     f'text-anchor="end">{_esc(f"{value:,.{digits}f}")}</text>')
    ticks = _x_ticks(xmin, xmax)
    for index, x in enumerate(ticks):
        # The first and last labels are anchored inward: centred on the frame
        # edge they would be cut in half by the viewBox.
        anchor = ("start" if index == 0
                  else "end" if index == len(ticks) - 1 else "middle")
        parts.append(f'<text class="axis" x="{sx(x):.1f}" y="{_CHART_H - 10}" '
                     f'text-anchor="{anchor}">'
                     f'{_esc(_fmt_ms(x, span_ms=span))}</text>')
    parts.append(f'<line class="axis-line" x1="{_PAD_L}" '
                 f'y1="{_PAD_T + _PLOT_H}" x2="{_PAD_L + _PLOT_W}" '
                 f'y2="{_PAD_T + _PLOT_H}"/>')

    runs: List[List[Tuple[int, Optional[float]]]] = []
    current: List[Tuple[int, Optional[float]]] = []
    for point in series:
        if point[1] is None:
            if current:
                runs.append(current)
            current = []
        else:
            current.append(point)
    if current:
        runs.append(current)

    # Individual markers only while they stay legible; a 500-point line with
    # 500 circles is noise. Bars and thin lines keep their <title> tooltips.
    show_dots = sum(len(run) for run in runs) <= 40
    for run in runs:
        if len(run) >= 2:
            path = " ".join(f"{'M' if i == 0 else 'L'}{sx(x):.1f},{sy(y):.1f}"
                            for i, (x, y) in enumerate(run))
            parts.append(f'<path class="series" d="{path}" stroke="{colour}"/>')
        if show_dots or len(run) == 1:
            for x, y in run:
                tip = f"{_fmt_ms(x, span_ms=span)} · {y:,.{digits}f}"
                parts.append(f'<circle class="dot" cx="{sx(x):.1f}" '
                             f'cy="{sy(y):.1f}" r="3" fill="{colour}">'
                             f"<title>{_esc(tip)}</title></circle>")

    note = caption
    if dropped:
        note += f"，已均匀抽稀 {dropped} 个后绘制"
    return (f"<figure>{_open_chart(y_label)}" + "".join(parts)
            + _close_chart(y_label, note))


def _multi_line_chart(
    series_list: Sequence[Tuple[str, str, Sequence[Tuple[int, Optional[float]]]]],
    *,
    y_label: str,
    caption: str,
    empty_msg: str,
    empty_hint: str = "",
) -> str:
    """Multi-series time chart as pure inline SVG with an inline legend.

    Each item in ``series_list`` is ``(label, colour, points)`` where
    ``points`` is ``[(epoch_ms, value_or_None), ...]``. Gaps stay broken.
    """
    usable_xs: List[int] = []
    usable_ys: List[float] = []
    for _label, _colour, pts in series_list:
        for x, y in pts:
            if x is not None and y is not None:
                usable_xs.append(x)
                usable_ys.append(float(y))
    if len(usable_ys) < 2:
        return _empty(empty_msg, empty_hint)

    xmin, xmax = min(usable_xs), max(usable_xs)
    if xmax == xmin:
        xmax = xmin + 1
    ymin, ymax = _pad_domain(min(usable_ys), max(usable_ys))

    def sx(x: int) -> float:
        return _PAD_L + (x - xmin) / (xmax - xmin) * _PLOT_W

    def sy(y: float) -> float:
        return _PAD_T + _PLOT_H - (y - ymin) / (ymax - ymin) * _PLOT_H

    digits = _axis_digits(ymax - ymin)
    span = xmax - xmin
    parts: List[str] = []
    for i in range(_Y_TICKS + 1):
        value = ymin + (ymax - ymin) * i / _Y_TICKS
        y = sy(value)
        parts.append(f'<line class="grid" x1="{_PAD_L}" y1="{y:.1f}" '
                     f'x2="{_PAD_L + _PLOT_W}" y2="{y:.1f}"/>')
        parts.append(f'<text class="axis" x="{_PAD_L - 8}" y="{y + 4:.1f}" '
                     f'text-anchor="end">{_esc(f"{value:,.{digits}f}")}</text>')
    ticks = _x_ticks(xmin, xmax)
    for index, x in enumerate(ticks):
        anchor = ("start" if index == 0
                  else "end" if index == len(ticks) - 1 else "middle")
        parts.append(f'<text class="axis" x="{sx(x):.1f}" y="{_CHART_H - 10}" '
                     f'text-anchor="{anchor}">'
                     f'{_esc(_fmt_ms(x, span_ms=span))}</text>')
    parts.append(f'<line class="axis-line" x1="{_PAD_L}" '
                 f'y1="{_PAD_T + _PLOT_H}" x2="{_PAD_L + _PLOT_W}" '
                 f'y2="{_PAD_T + _PLOT_H}"/>')

    legend_items: List[str] = []
    for label, colour, raw_points in series_list:
        thinned, _ = _thinned(raw_points)
        runs: List[List[Tuple[int, float]]] = []
        current: List[Tuple[int, float]] = []
        for x, y in thinned:
            if x is None or y is None:
                if current:
                    runs.append(current)
                current = []
            else:
                current.append((x, float(y)))
        if current:
            runs.append(current)
        legend_items.append(
            f'<span class="legend-item"><span class="legend-swatch" '
            f'style="background:{colour}"></span>{_esc(label)}</span>'
        )
        show_dots = sum(len(run) for run in runs) <= 24
        for run in runs:
            if len(run) >= 2:
                d = " ".join(f"{'M' if i == 0 else 'L'}{sx(x):.1f},{sy(y):.1f}"
                             for i, (x, y) in enumerate(run))
                parts.append(f'<path class="series" d="{d}" stroke="{colour}"/>')
            if show_dots or len(run) == 1:
                for x, y in run:
                    tip = f"{label} · {_fmt_ms(x, span_ms=span)} · {y:,.{digits}f}"
                    parts.append(
                        f'<circle class="dot" cx="{sx(x):.1f}" cy="{sy(y):.1f}" '
                        f'r="2.8" fill="{colour}"><title>{_esc(tip)}</title></circle>'
                    )

    legend_html = f'<div class="legend">{"".join(legend_items)}</div>'
    return (f"<figure>{legend_html}{_open_chart(y_label)}" + "".join(parts)
            + _close_chart(y_label, caption))


def _track_map_svg(
    trip_id: int,
    points: Sequence[Tuple[float, float]],
    *,
    caption: str,
) -> str:
    """Render a normalized offline SVG polyline route map (zero external tiles)."""
    valid = [(float(x), float(y)) for x, y in points
             if x is not None and y is not None
             and math.isfinite(float(x)) and math.isfinite(float(y))]
    if len(valid) < 2:
        return _empty(_NO_DATA, "轨迹点不足 2 个，无法绘制离线行程轨迹")

    # Stride-thin very dense tracks while keeping first & last coordinates.
    if len(valid) > _CHART_POINTS:
        step = math.ceil(len(valid) / _CHART_POINTS)
        thinned = list(valid[::step])
        if thinned[-1] != valid[-1]:
            thinned.append(valid[-1])
        valid = thinned

    w, h, pad = 780, 240, 24
    xs = [p[0] for p in valid]
    ys = [p[1] for p in valid]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    dx = max(xmax - xmin, 1e-9)
    dy = max(ymax - ymin, 1e-9)
    usable_w = w - 2 * pad
    usable_h = h - 2 * pad
    scale = min(usable_w / dx, usable_h / dy)
    ox = pad + (usable_w - dx * scale) / 2.0
    oy = pad + (usable_h - dy * scale) / 2.0

    def px(x: float) -> float:
        return ox + (x - xmin) * scale

    def py(y: float) -> float:
        return h - (oy + (y - ymin) * scale)

    poly = " ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in valid)
    sx0, sy0 = px(valid[0][0]), py(valid[0][1])
    ex0, ey0 = px(valid[-1][0]), py(valid[-1][1])

    grid_lines = "".join(
        f'<line class="grid" x1="0" y1="{y}" x2="{w}" y2="{y}"/>'
        for y in (60, 120, 180)
    ) + "".join(
        f'<line class="grid" x1="{x}" y1="0" x2="{x}" y2="{h}"/>'
        for x in (195, 390, 585)
    )
    svg = (
        f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="{_esc(f"行程 #{trip_id} 离线轨迹")}">'
        f'<rect x="0" y="0" width="{w}" height="{h}" rx="8" fill="#11151d"/>'
        f"{grid_lines}"
        f'<polyline fill="none" stroke="rgba(76,141,255,0.28)" stroke-width="6" '
        f'stroke-linejoin="round" stroke-linecap="round" points="{poly}"/>'
        f'<polyline fill="none" stroke="var(--accent)" stroke-width="2.5" '
        f'stroke-linejoin="round" stroke-linecap="round" points="{poly}"/>'
        f'<circle cx="{sx0:.1f}" cy="{sy0:.1f}" r="5" fill="var(--green)">'
        f"<title>起点</title></circle>"
        f'<circle cx="{ex0:.1f}" cy="{ey0:.1f}" r="5" fill="var(--amber)">'
        f"<title>终点</title></circle>"
        f'<text class="axis" x="{sx0 + 8:.1f}" y="{sy0 + 4:.1f}">S</text>'
        f'<text class="axis" x="{ex0 + 8:.1f}" y="{ey0 + 4:.1f}">E</text>'
        "</svg>"
    )
    return (
        f"<figure>{svg}"
        f'<figcaption><span class="y-label">最近行程离线轨迹（trip #{trip_id}）</span>'
        f"{_esc(caption)}</figcaption></figure>"
    )


def _bar_chart(items: Sequence[Tuple[str, Optional[float]]], *,
               y_label: str, caption: str, empty_msg: str,
               empty_hint: str = "",
               colour: str = "var(--green)") -> str:
    """One bar per category, zero-based, each with a native hover tooltip."""
    usable = [(label, float(value)) for label, value in items if value is not None]
    if not usable:
        return _empty(empty_msg, empty_hint)

    values = [value for _, value in usable]
    ymin = min(0.0, min(values))
    ymax = max(values)
    if ymax == ymin:
        ymax = ymin + 1.0
    top = ymax + (ymax - ymin) * 0.12
    span = top - ymin

    def sy(value: float) -> float:
        return _PAD_T + _PLOT_H - (value - ymin) / span * _PLOT_H

    digits = _axis_digits(span)
    parts: List[str] = []
    for i in range(_Y_TICKS + 1):
        value = ymin + span * i / _Y_TICKS
        y = sy(value)
        parts.append(f'<line class="grid" x1="{_PAD_L}" y1="{y:.1f}" '
                     f'x2="{_PAD_L + _PLOT_W}" y2="{y:.1f}"/>')
        parts.append(f'<text class="axis" x="{_PAD_L - 8}" y="{y + 4:.1f}" '
                     f'text-anchor="end">{_esc(f"{value:,.{digits}f}")}</text>')
    parts.append(f'<line class="axis-line" x1="{_PAD_L}" y1="{sy(0):.1f}" '
                 f'x2="{_PAD_L + _PLOT_W}" y2="{sy(0):.1f}"/>')

    slot = _PLOT_W / len(usable)
    # Capped so a lone session renders as a bar rather than a full-width slab.
    width = min(90.0, max(2.0, slot * 0.6))
    # A ~34px slot is the point below which an 8-character axis label or a
    # value starts touching its neighbour. Past that, thin the category labels
    # and drop the per-bar value; both stay available in the hover tooltip and
    # in the table underneath.
    show_value = slot >= 34.0
    label_every = max(1, math.ceil(len(usable) * 34.0 / _PLOT_W))
    for index, (label, value) in enumerate(usable):
        centre = _PAD_L + slot * (index + 0.5)
        top_y = sy(max(value, 0.0))
        height = max(1.0, sy(min(value, 0.0)) - top_y)
        parts.append(f'<rect class="bar" x="{centre - width / 2:.1f}" '
                     f'y="{top_y:.1f}" width="{width:.1f}" '
                     f'height="{height:.1f}" fill="{colour}">'
                     f'<title>{_esc(f"{label} · {value:,.{digits}f}")}'
                     f"</title></rect>")
        if index % label_every == 0:
            anchor = ("start" if index == 0
                      else "end" if index == len(usable) - 1 else "middle")
            parts.append(f'<text class="axis" x="{centre:.1f}" '
                         f'y="{_CHART_H - 10}" text-anchor="{anchor}">'
                         f'{_esc(label[:8])}</text>')
        if show_value:
            parts.append(f'<text class="barvalue" x="{centre:.1f}" '
                         f'y="{top_y - 5:.1f}" text-anchor="middle">'
                         f'{_esc(f"{value:,.{digits}f}")}</text>')

    return (f"<figure>{_open_chart(y_label)}" + "".join(parts)
            + _close_chart(y_label, caption))


def _fill_buckets(points: Sequence[Tuple[int, Optional[float]]], *,
                  bucket: str) -> List[Tuple[int, Optional[float]]]:
    """Insert the buckets the server never mentioned, as explicit gaps.

    ``efficiency_trend`` groups by bucket, so a day on which the car did not
    drive produces no row at all. Without this the line would be drawn straight
    across the missing days, implying a value nobody reported.
    """
    step = {"day": _MS_PER_DAY, "week": 7 * _MS_PER_DAY}.get(bucket)
    if step is None or len(points) < 2:
        return list(points)
    ordered = sorted(points, key=lambda item: item[0])
    if (ordered[-1][0] - ordered[0][0]) // step > 400:
        return ordered
    known = dict(ordered)
    filled: List[Tuple[int, Optional[float]]] = []
    cursor = ordered[0][0]
    while cursor <= ordered[-1][0]:
        filled.append((cursor, known.get(cursor)))
        cursor += step
    return filled


# --- page furniture --------------------------------------------------------

def _tile(label: str, value: str, note: str = "") -> str:
    """One summary tile.

    ``value`` is pre-built trusted markup; ``label`` and ``note`` are escaped
    here, so callers hand them over raw.
    """
    detail = f'<div class="t-note">{_esc(note)}</div>' if note else ""
    return (f'<div class="tile"><div class="t-label">{_esc(label)}</div>'
            f'<div class="t-value">{value}</div>{detail}</div>')




def _valued(text: str, unit: str) -> str:
    """A number plus the unit string its ``stats`` object carries."""
    return f'<span class="num">{_esc(text)}</span> {_unit_tag(unit)}'


def _sub(text: str) -> str:
    return f'<span class="sub">{_esc(text)}</span>'


def _table(headers: Sequence[str], rows: Sequence[str], *,
           empty_msg: str = _NO_DATA, empty_hint: str = "") -> str:
    if not rows:
        return _empty(empty_msg, empty_hint)
    head = "".join(f"<th>{_esc(name)}</th>" for name in headers)
    body = "".join(f"<tr>{row}</tr>" for row in rows)
    return (f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead>'
            f"<tbody>{body}</tbody></table></div>")


def _section(title: str, anchor: str, body: str, note: str = "") -> str:
    heading = f'<h3 id="{_esc(anchor)}">{_esc(title)}</h3>'
    if note:
        heading += f'<p class="section-note">{_esc(note)}</p>'
    return f"<section>{heading}{body}</section>"


def _one(values: Set[str]) -> str:
    """The single value of a unit set, or the unknown unit if not unanimous.

    A genuine disagreement between objects is reported as "unconfirmed" rather
    than silently resolved in favour of whichever string sorted first.
    """
    return next(iter(values)) if len(values) == 1 else _UNCONFIRMED


# --- data gathering --------------------------------------------------------

def _select_vehicles(db: Database, vin: Optional[str]) -> List[sqlite3.Row]:
    if vin is None:
        return list(db.vehicles())
    row = db.vin(vin)
    if row is None:
        raise ConfigurationError(
            f"no vehicle {vin!r} in {db.path}; run 'vehicles' to list the VINs "
            f"this database knows")
    return [row]


def _state_series(db: Database, vin: str,
                  start_s: Optional[float]) -> List[sqlite3.Row]:
    """``vehicle_states`` rows inside the window, oldest first.

    ``storage.Database.states()`` is limit-only and newest-first; this needs a
    time bound over the highest-volume table in the schema, so the query is
    issued here for the same reason ``stats`` issues its own.

    The row cap keeps the **newest** samples: the query orders descending,
    limits, and is then reversed for the charts, which need ascending time.
    Ordering ascending before the limit would keep the *oldest* ``_STATE_ROWS``
    rows instead and quietly chart a window that ended weeks ago — the exact
    failure where a populated database produces an empty-looking chart.
    """
    columns = (
        "observed_at, total_mileage, battery_soc, available_distance, "
        "tire_fl, tire_fr, tire_rl, tire_rr"
    )
    if start_s is None:
        rows = db.aggregate(
            f"SELECT {columns} FROM vehicle_states WHERE vin=? "
            f"ORDER BY observed_at DESC LIMIT ?", (vin, _STATE_ROWS))
    else:
        rows = db.aggregate(
            f"SELECT {columns} FROM vehicle_states WHERE vin=? "
            f"AND observed_at>=? ORDER BY observed_at DESC LIMIT ?",
            (vin, start_s, _STATE_ROWS))
    return list(reversed(list(rows)))


def _charging_sample_series(
    db: Database, vin: str, start_s: Optional[float]
) -> List[sqlite3.Row]:
    """``charging_samples`` rows inside the window, oldest first."""
    cols = "COALESCE(ts_ms, CAST(ROUND(observed_at * 1000) AS INTEGER)) AS t_ms, soc, power"
    if start_s is None:
        rows = db.aggregate(
            f"SELECT {cols} FROM charging_samples WHERE vin=? "
            f"ORDER BY observed_at DESC LIMIT ?", (vin, _CHART_POINTS))
    else:
        rows = db.aggregate(
            f"SELECT {cols} FROM charging_samples WHERE vin=? "
            f"AND observed_at>=? ORDER BY observed_at DESC LIMIT ?",
            (vin, start_s, _CHART_POINTS))
    return list(reversed(list(rows)))


def _latest_trip_track(
    db: Database, vin: str
) -> Tuple[Optional[int], List[Tuple[float, float]]]:
    """Return ``(trip_id, [(x, y), ...])`` for the newest trip carrying track points."""
    candidate = db.aggregate(
        "SELECT ttp.trip_id AS trip_id, MAX(COALESCE(t.start_ts_ms, 0)) AS ts "
        "FROM trip_track_points ttp "
        "LEFT JOIN trips t ON t.vin = ttp.vin AND t.trip_id = ttp.trip_id "
        "WHERE ttp.vin=? AND ttp.x IS NOT NULL AND ttp.y IS NOT NULL "
        "GROUP BY ttp.trip_id HAVING COUNT(*) >= 2 "
        "ORDER BY ts DESC, ttp.trip_id DESC LIMIT 1",
        (vin,),
    ).fetchone()
    if candidate is None:
        return None, []
    trip_id = int(candidate["trip_id"])
    rows = list(db.aggregate(
        "SELECT x, y FROM trip_track_points WHERE vin=? AND trip_id=? ORDER BY seq ASC",
        (vin, trip_id),
    ))
    return trip_id, [(r["x"], r["y"]) for r in rows if r["x"] is not None and r["y"] is not None]


def _state_series_points(states: Sequence[sqlite3.Row], column: str
                         ) -> List[Tuple[int, Optional[float]]]:
    """``vehicle_states`` rows as ``(epoch_ms, column)`` pairs, gaps preserved.

    ``observed_at`` is one of the epoch-*seconds* columns; :func:`_sec_to_ms`
    performs the promotion so the charts share one millisecond timeline with
    ``trips.start_ts_ms`` and ``efficiency_trend``'s ``bucket_start_ms``.
    """
    return [(_sec_to_ms(row["observed_at"]) or 0, row[column]) for row in states]


def _session_label(session: stats.ChargingSummary) -> str:
    if session.started_at is None:
        return "?"
    # ``started_at`` is epoch seconds — see the unit trap on :func:`_sec_to_ms`.
    return _fmt_sec(session.started_at, pattern="%m-%d")


# --- tables ----------------------------------------------------------------

def _trips_table(summaries: Sequence[stats.TripSummary], *,
                 truncated: int, scope: str = _SCOPE_WINDOW) -> str:
    headers = ("开始时间 (UTC)", "距离", "时长（原值）", "平均速度", "最高速度",
               "辅助驾驶占比", "驾驶模式占比")
    peak = max((s.distance for s in summaries if s.distance is not None),
               default=None)
    rows: List[str] = []
    for summary in summaries:
        if summary.distance is None:
            distance_cell = _na("该行程的服务端距离字段为空")
        else:
            width = (summary.distance / peak * 100.0) if peak else 0.0
            distance_cell = (f'<span class="bar" style="width:{width:.1f}%">'
                             f"</span>"
                             f'<span class="num">'
                             f'{_esc(_fmt_num(summary.distance))}</span>')

        if summary.duration_ms is None:
            duration_cell = _na("服务端未提供 tripDuration")
        else:
            duration_cell = _valued(_fmt_num(summary.duration_ms, 0),
                                    summary.duration_unit)

        avg_cell = (_valued(_fmt_num(summary.avg_speed), summary.speed_unit)
                    if summary.avg_speed is not None
                    else _na("服务端未提供 avgSpeed"))
        max_cell = (_valued(_fmt_num(summary.max_speed), summary.speed_unit)
                    if summary.max_speed is not None
                    else _na("服务端未提供 maxSpeed"))

        chips = []
        for key, share in summary.mode_share.items():
            if share is None:
                continue
            raw = summary.mode_mileage.get(key)
            chips.append(
                f'<span class="chip" title="raw_json 原值 {_esc(_fmt_num(raw))}">'
                f'{_esc(key)} {_esc(_fmt_pct(share))}</span>')
        modes_cell = ("".join(chips) if chips
                      else _na("raw_json 中没有任何模式里程字段"))

        rows.append(
            f'<td class="t-time">{_esc(_fmt_clock(summary.start_ts_ms))}</td>'
            f'<td class="t-dist">{distance_cell}</td>'
            f"<td>{duration_cell}</td><td>{avg_cell}</td><td>{max_cell}</td>"
            f'<td class="t-share">{_esc(_fmt_pct(summary.assisted_share))}'
            f'{_sub(summary.distance_basis)}</td>'
            f'<td class="t-modes">{modes_cell}</td>')

    hint = ("原始字段保存在 trips.raw_json 中；vendor 未公开这套驾驶模式的定义，"
            "各项占比之和可能小于 100%，也可能互相重叠")
    if truncated:
        hint += f"。{scope}共 {truncated} 趟，此处只展示最近 {len(summaries)} 趟"
    return _table(headers, rows, empty_hint=hint)


def _charging_table(sessions: Sequence[stats.ChargingSummary], *,
                    truncated: int, scope: str = _SCOPE_WINDOW) -> str:
    # Each header names the ``ChargingSummary`` field behind it. The page is a
    # reverse-engineering artefact: a reader checking a number against the
    # dataclass should not have to guess which field produced it.
    headers = ("开始 (UTC) · started_at", "结束 (UTC) · ended_at",
               "起止 SoC · start_soc / end_soc / soc_delta",
               "时长 · duration_seconds", "峰值功率 · peak_power",
               "服务端剩余 · minutes_to_complete",
               "充入电量 · energy_added_kwh", "状态 · closed")
    rows: List[str] = []
    for session in sessions:
        # Both endpoints are epoch seconds; see the unit trap on :func:`_sec_to_ms`.
        started_cell = (f'<span class="num">'
                        f'{_esc(_fmt_sec(session.started_at, pattern="%Y-%m-%d %H:%M"))}</span>'
                        if session.started_at is not None
                        else _na("采集器未记录开始时刻"))
        ended_cell = (f'<span class="num">'
                      f'{_esc(_fmt_sec(session.ended_at, pattern="%Y-%m-%d %H:%M"))}</span>'
                      if session.ended_at is not None
                      else _na("会话未关闭，或结束时刻未被采集到"))

        if session.start_soc is not None and session.end_soc is not None:
            soc_cell = (f'<span class="num">'
                        f'{_esc(_fmt_num(session.start_soc, 0))} → '
                        f'{_esc(_fmt_num(session.end_soc, 0))}</span>'
                        + _sub(f"Δ {_fmt_num(session.soc_delta, 1)}")
                        + f' {_unit_tag(session.soc_scale)}')
        else:
            soc_cell = _na("会话缺少可用的起止 SoC 读数")

        duration_cell = (
            f'<span class="num">'
            f'{_esc(_fmt_duration(session.duration_seconds))}</span>'
            + _sub("采集器本机时钟，单位确定为秒")
            if session.duration_seconds is not None
            else _na("缺少结束时刻，无法计算时长"))

        power_cell = (_valued(_fmt_num(session.peak_power), session.power_unit)
                      if session.peak_power is not None
                      else _na("没有任何充电采样提供功率值"))

        remaining_cell = (
            f'<span class="num">'
            f'{_esc(_fmt_num(session.minutes_to_complete, 0))}</span>'
            + _sub("服务端自报，单位未确认")
            if session.minutes_to_complete is not None
            else _na("服务端未返回剩余时间"))

        reported = (session.energy_added_kwh if session.energy_added_kwh
                    is not None else session.energy_added_reported)
        energy_cell = (_valued(_fmt_num(reported), session.energy_unit)
                       if reported is not None else _na(session.note))
        energy_cell += _sub(session.energy_basis)

        state_cell = ('<span class="chip ok">已结束</span>' if session.closed
                      else '<span class="chip warn">进行中</span>')

        rows.append(f"<td>{started_cell}</td><td>{ended_cell}</td>"
                    f"<td>{soc_cell}</td><td>{duration_cell}</td>"
                    f"<td>{power_cell}</td><td>{remaining_cell}</td>"
                    f"<td>{energy_cell}</td><td>{state_cell}</td>")

    hint = "充电只能在线捕获：只有轮询恰好落在充电窗口内才会留下记录"
    if truncated:
        hint += f"。{scope}共 {truncated} 次，此处只展示最近 {len(sessions)} 次"
    return _table(headers, rows, empty_hint=hint)


# --- per-vehicle page ------------------------------------------------------

def _window_fallback_note(db: Database, vin: str, days: int) -> str:
    """Say, in the page, why it is showing more than the requested window.

    The one thing a report must not do quietly is ignore the window it was
    asked for, so the fallback is announced where nobody can miss it: above
    the tiles, in the same warning style as the unit banner.
    """
    newest = db.latest_state(vin)
    observed = newest["observed_at"] if newest is not None else None
    if observed is None:
        latest_line = "该车没有任何状态快照。"
    else:
        age_days = int(max(0.0, time.time() - float(observed)) // _SEC_PER_DAY)
        latest_line = (f"该车最新的状态快照采于 {_esc(_fmt_sec(observed))} UTC"
                       f"，距今约 {age_days} 天。")
    return (
        '<div class="warn"><h2>⚠ 窗口内无数据 —— 以下展示全部历史</h2><ul>'
        f"<li>最近 {days} 天窗口内没有任何状态、行程或充电记录，"
        "因此图表与表格回退到数据库中的全部历史。</li>"
        f"<li>{latest_line}</li>"
        "<li>这不是渲染失败：数据确实存在，只是不落在请求的窗口内。"
        "想复核这段空窗口，请用相同的 <code>--days</code> 参数重跑。</li>"
        "</ul></div>")


def _parking_section(db: Database, vin: str, *, anchor: str, scope: str,
                     days: int, end_ms: int) -> str:
    """驻车耗电段：逐日柱图 + 总量与逐日均值。

    窗口与页面其余段一致（UTC 日期，首尾包含）。只在至少一天携带
    parkingTotalConsumption 时给出数值；否则显示「不可得」，绝不写成 0。
    """
    lo: Optional[str] = None
    hi: Optional[str] = None
    if scope != _SCOPE_ALL and days > 0:
        last = datetime.fromtimestamp(end_ms / 1000.0, timezone.utc).date()
        hi = last.strftime("%Y-%m-%d")
        lo = (last - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    parking = stats.parking_consumption(db, vin, lo, hi)

    if parking.total is None or parking.per_day is None:
        body = _empty(_NO_DATA,
                      f"{scope}没有任何携带 parkingTotalConsumption 的日报告；"
                      f"已存 {_fmt_num(parking.report_count, 0)} 条日报告")
    else:
        expected = ("" if parking.expected_days is None
                    else f" / 窗口 {_fmt_num(parking.expected_days, 0)} 天")
        unreported = ("" if parking.unreported_days is None
                      else f" · 未出报告 {_fmt_num(parking.unreported_days, 0)} 天")
        body = (
            '<div class="headline">'
            f'<div class="h-value">{_valued(_fmt_num(parking.per_day, 3), parking.energy_unit)}</div>'
            f'<div class="h-meta">逐日均值（只计有值的日子）· '
            f"总量 {_fmt_num(parking.total, 3)} · "
            f"有值 {_fmt_num(parking.days_with_value, 0)} 天{expected} · "
            f"缺值 {_fmt_num(parking.missing_days, 0)} 天{unreported} · "
            f"置信度 {parking.confidence}</div>"
            f'<div class="h-note">{_esc(parking.note)}</div></div>')
        body += _bar_chart(
            parking.daily,
            y_label="parkingTotalConsumption（服务端原值）",
            caption=f"数据源 energy_reports.parking_consumption · {scope}"
                    f"共 {_fmt_num(parking.report_count, 0)} 条日报告 · "
                    f"单位 {parking.energy_unit}",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有携带驻车耗电的日报告",
            colour="var(--amber)")
    return _section(
        "驻车耗电", f"{anchor}-parking", body,
        note="按服务端报告日期归属（UTC 日期键），跨午夜的驻车时段不做拆分。"
             "该值是累计还是逐日增量未经真机确认，总量为逐日求和；"
             "若服务端值实为累计，总量会偏大。单位未经真机校准。")


def _vehicle_section(db: Database, row: sqlite3.Row, index: int, *,
                     days: int, start_ms: Optional[int],
                     start_s: Optional[float], end_ms: int
                     ) -> Tuple[str, str, str]:
    """Render one vehicle. Returns ``(html, distance_unit, energy_unit)``.

    The two unit strings come back so the page banner can quote the very
    constants the sections below are showing, instead of re-querying for them
    or asserting one of its own.
    """
    vin = row["vin"]
    anchor = f"veh-{index}"
    latest = db.latest_state(vin)
    bucket = "day" if days <= 45 else "week"

    def _gather(win_ms: Optional[int], win_s: Optional[float]
                ) -> Tuple[List[sqlite3.Row], List[stats.TripSummary],
                           List[stats.ChargingSummary],
                           List[stats.EfficiencyPoint],
                           Optional[stats.Consumption]]:
        """Everything this vehicle's sections need, over one time window.

        ``win_ms`` and ``win_s`` are the *same* window expressed in the two
        scales the schema mixes: milliseconds for the server's ``*_ts_ms``
        fields, seconds for the collector's own ``observed_at``/``started_at``
        columns (see the unit trap on :func:`_sec_to_ms`). Passing ``None``
        for both means "no lower bound", i.e. the whole recorded history.
        """
        window_states = _state_series(db, vin, win_s)
        window_trips = stats.trip_summary(db, vin, limit=_TRIP_PREFETCH)
        if win_ms is not None:
            window_trips = [t for t in window_trips
                            if t.start_ts_ms is not None
                            and t.start_ts_ms >= win_ms]
        window_sessions = stats.charging_summary(db, vin,
                                                 limit=_CHARGING_PREFETCH)
        if win_s is not None:
            window_sessions = [s for s in window_sessions
                               if s.started_at is not None
                               and s.started_at >= win_s]
        window_efficiency = stats.efficiency_trend(db, vin, bucket=bucket)
        if win_ms is not None:
            window_efficiency = [p for p in window_efficiency
                                 if p.bucket_start_ms >= win_ms]
        return (window_states, window_trips, window_sessions,
                window_efficiency,
                stats.consumption_per_km(db, vin, win_ms, end_ms))

    states, fetched, fetched_sessions, efficiency, consumption = _gather(
        start_ms, start_s)

    # A window that excludes every sample must not read as a broken renderer:
    # left alone it renders eight live-looking tiles above a blank body, which
    # is indistinguishable from "this module draws no charts". So when the
    # window is empty *and* the vehicle demonstrably has history, fall back to
    # all of it and say so at the top of the section. Never silently —
    # ``scope`` feeds every caption, tile label and table hint, so each one
    # reports the span it actually used.
    scope = _SCOPE_WINDOW
    if start_ms is not None and not (states or fetched or fetched_sessions
                                     or efficiency):
        counts = db.stats(vin)
        if any(counts[table] for table in
               ("states", "trips", "charging_sessions", "energy_reports")):
            states, fetched, fetched_sessions, efficiency, consumption = (
                _gather(None, None))
            scope = _SCOPE_ALL

    trip_total = len(fetched)
    trips = fetched[:_TRIP_ROWS]
    session_total = len(fetched_sessions)
    sessions = fetched_sessions[:_CHARGING_ROWS]

    # Units, read off the objects that carry them rather than assumed.
    distance_units = {p.distance_unit for p in efficiency}
    energy_units = {p.energy_unit for p in efficiency}
    duration_units = {t.duration_unit for t in trips}
    speed_units = {t.speed_unit for t in trips}
    power_units = {s.power_unit for s in sessions}
    soc_scales = {s.soc_scale for s in sessions}
    if consumption is not None:
        distance_units.add(consumption.distance_unit)
        energy_units.add(consumption.energy_unit)
    distance_unit = _one(distance_units)
    energy_unit = _one(energy_units)

    model_label = vehicle_model_label(
        row["vehicle_type_code"], row["vehicle_type_name"]
    )
    parts: List[str] = [
        f'<h2 id="{anchor}"><a class="anchor" href="#{anchor}">#</a>'
        f'{_esc(model_label or "未命名车型")}'
        f'<span class="vin">{_esc(vin)}</span></h2>']
    if scope == _SCOPE_ALL:
        parts.append(_window_fallback_note(db, vin, days))

    # -- current state -------------------------------------------------------
    tiles: List[str] = []
    if row["plate_no"]:
        tiles.append(_tile("车牌", _esc(row["plate_no"]), "服务端车辆信息"))
    if latest is None:
        tiles.append(_tile("当前状态", _NO_DATA, "数据库里还没有状态快照"))
    else:
        observed = _sec_to_ms(latest["observed_at"]) or 0
        odometer = latest["total_mileage"]
        tiles.append(_tile(
            "里程表（最新快照）",
            _valued(_fmt_num(odometer), distance_unit)
            if odometer is not None else _na("total_mileage 为空"),
            f"采集于 {_fmt_clock(observed)} UTC"))
        soc = latest["battery_soc"]
        tiles.append(_tile(
            "SoC（最新快照）",
            _valued(_fmt_num(soc, 1), _UNCONFIRMED)
            if soc is not None else _na("battery_soc 为空"),
            "量程未确认：可能是 0–100，也可能是 0–1"))
        remaining = latest["available_distance"]
        tiles.append(_tile(
            "续航（服务端字段）",
            _valued(_fmt_num(remaining), distance_unit)
            if remaining is not None else _na("available_distance 为空"),
            f"range_type={latest['range_type']}"
            if latest["range_type"] is not None else "服务端未提供 range_type"))
        # Status integers are shown raw: the schema pins their type, not what a
        # particular value means, so this module does not translate them.
        raw_flags = " · ".join(
            f"{name}={latest[column]}" for name, column in
            (("charging", "charging"), ("hvac_on", "hvac_on"),
             ("driver_door_lock_st", "driver_door_lock_st"))
            if latest[column] is not None)
        tiles.append(_tile("状态字段（原值）",
                           '<span class="num">'
                           + _esc(raw_flags or _NA) + "</span>",
                           "服务端原样字段，本页不解释其取值含义"))
        tire_keys = (
            ("FL", "tire_fl"),
            ("FR", "tire_fr"),
            ("RL", "tire_rl"),
            ("RR", "tire_rr"),
        )
        latest_keys = set(latest.keys())
        tire_parts = [
            f"{label}={_fmt_num(latest[col], 2)}"
            for label, col in tire_keys
            if col in latest_keys and latest[col] is not None
        ]
        if tire_parts:
            tire_ts = (
                latest["tire_updated_at"]
                if "tire_updated_at" in latest_keys
                else None
            )
            tire_hint = (
                f"更新于 {_fmt_clock(_sec_to_ms(tire_ts))} UTC · 单位未确认（{_UNCONFIRMED}）"
                if tire_ts is not None
                else f"单位未确认（{_UNCONFIRMED}），按原值展示"
            )
            tiles.append(_tile(
                "胎压（最新快照）",
                '<span class="num">' + _esc(" · ".join(tire_parts)) + "</span>",
                tire_hint,
            ))
        else:
            tiles.append(_tile(
                "胎压（最新快照）",
                _na("暂无胎压读数"),
                f"单位未确认（{_UNCONFIRMED}），需 MQTT 订阅或胎压采集",
            ))
    tiles.append(_tile(f"行程数（{scope}）",
                       f'<span class="num">{_esc(_fmt_num(trip_total, 0))}</span>',
                       f"数据库累计 {_fmt_num(db.trip_count(vin), 0)} 趟"))
    tiles.append(_tile(f"充电会话（{scope}）",
                       f'<span class="num">{_esc(_fmt_num(session_total, 0))}</span>',
                       f"未关闭会话：{'有' if db.open_session(vin) else '无'}"))
    tiles.append(_tile(f"状态采样点（{scope}）",
                       f'<span class="num">{_esc(_fmt_num(len(states), 0))}</span>',
                       f"数据库累计 {_fmt_num(db.stats(vin)['states'], 0)} 个"))
    parts.append(f'<div class="tiles">{"".join(tiles)}</div>')

    # -- headline consumption ------------------------------------------------
    if consumption is None:
        consumption_html = _empty(_NO_DATA,
                                  f"{scope}没有任何行程，无法计算每公里能耗")
    elif consumption.energy_per_km is None:
        consumption_html = _empty(
            "有行程，但没有一程带能耗值",
            f"{consumption.energy_trips} 趟行程均未携带 avgEnergyPowerByDistance；"
            f"这与「能耗为 0」不是同一件事")
    else:
        consumption_html = (
            '<div class="headline">'
            f'<div class="h-value">{_valued(_fmt_num(consumption.energy_per_km, 3), energy_unit)}</div>'
            f'<div class="h-meta">按距离加权的 avgEnergyPowerByDistance 均值 · '
            f"未加权均值 {_fmt_num(consumption.energy_per_km_unweighted, 3)} · "
            f"覆盖 {_fmt_num(consumption.trip_count, 0)} 趟 / "
            f"{_fmt_num(consumption.distance)} 距离 · "
            f"置信度 {consumption.confidence}</div>"
            f'<div class="h-note">{_esc(consumption.note)}</div></div>')
    parts.append(_section(f"{scope}能耗", f"{anchor}-energy",
                          consumption_html))

    parts.append(_parking_section(db, vin, anchor=anchor, scope=scope,
                                  days=days, end_ms=end_ms))

    # -- odometer trend ------------------------------------------------------
    parts.append(_section(
        "里程趋势", f"{anchor}-odo",
        _line_chart(
            _state_series_points(states, "total_mileage"),
            y_label="total_mileage",
            caption=f"数据源 vehicle_states.total_mileage · 单位 "
                    f"{distance_unit} · {scope}共 {len(states)} 个状态快照",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有带 total_mileage 的状态快照"
                       "——先运行 collect 或 daemon"),
        note="快照之间用直线连接。车辆静止期间斜率为 0，"
             "那是采样间隔的产物，不代表真实里程变化。"))

    # -- SoC trend -----------------------------------------------------------
    parts.append(_section(
        "SoC 时间序列", f"{anchor}-soc",
        _line_chart(
            _state_series_points(states, "battery_soc"),
            y_label="battery_soc（服务端原值）",
            caption=f"数据源 vehicle_states.battery_soc · "
                    f"{scope}共 {len(states)} 个状态快照 · 纵轴未做归一化，"
                    f"因为量程未经真机确认",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有带 battery_soc 的状态快照"),
        note="纵轴是服务端原样返回的数值，不换算成百分比，"
             "因为 0–100 与 0–1 两种量程都还没有被真机排除。"))

    # -- tire pressure trend -------------------------------------------------
    parts.append(_section(
        "四轮胎压趋势", f"{anchor}-tires",
        _multi_line_chart(
            [
                ("FL 左前", "#4c8dff", _state_series_points(states, "tire_fl")),
                ("FR 右前", "#37c978", _state_series_points(states, "tire_fr")),
                ("RL 左后", "#f0a93b", _state_series_points(states, "tire_rl")),
                ("RR 右后", "#f97316", _state_series_points(states, "tire_rr")),
            ],
            y_label=f"四轮胎压（原值 · {_UNCONFIRMED}）",
            caption=f"数据源 vehicle_states.tire_fl/fr/rl/rr · 单位 {_UNCONFIRMED} · "
                    f"{scope}共 {len(states)} 个状态快照",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有包含胎压读数的状态快照（需 MQTT 订阅或胎压采集）",
        ),
        note="四轮胎压按服务端/MQTT 原值绘制，不假设 bar 或 kPa 单位；"
             "同一辆车四轮之间的横向对比与随时间漂移趋势可直接观察。"))

    # -- efficiency trend ----------------------------------------------------
    bucket_name = "按日" if bucket == "day" else "按周"
    points = _fill_buckets([(p.bucket_start_ms, p.consumption_per_km)
                            for p in efficiency], bucket=bucket)
    chart = _line_chart(
        points,
        y_label="每单位距离能耗（距离加权均值）",
        caption=f"数据源 stats.efficiency_trend · {bucket_name}分桶（UTC）"
                + (f" · {scope}共 {_fmt_num(len(efficiency), 0)} 个分桶"
                   if efficiency else ""),
        empty_msg=_NO_DATA,
        empty_hint=f"{scope}没有行程，或没有一趟携带能耗字段")

    eff_rows: List[str] = []
    for point in efficiency[:_TRIP_ROWS]:
        value = (f'<span class="num">{_esc(_fmt_num(point.consumption_per_km, 3))}</span>'
                 if point.consumption_per_km is not None
                 else _na("该分桶没有携带能耗值的行程"))
        eff_rows.append(
            f"<td>{_esc(point.bucket)}</td>"
            f'<td class="t-dist"><span class="num">'
            f'{_esc(_fmt_num(point.distance))}</span></td>'
            f'<td class="t-count">{_esc(_fmt_num(point.trip_count, 0))}</td>'
            f"<td>{value}</td>"
            f'<td class="t-count">'
            f'{_esc(_fmt_num(point.trips_missing_distance, 0))}</td>'
            f'<td><span class="chip">{_esc(point.confidence)}</span></td>')
    table = _table(
        ("分桶 (UTC)", "距离合计", "行程数", "每单位距离能耗", "缺距离的行程",
         "置信度"),
        eff_rows,
        empty_hint="start_ts_ms 为空的行程不会进入任何分桶")
    parts.append(_section(
        "能耗趋势", f"{anchor}-trend", chart + table,
        note=f"由 stats.efficiency_trend 生成，{bucket_name}分桶。"
             "线上的断点表示该分桶没有数据，而不是数值为 0。"))

    # -- trips ---------------------------------------------------------------
    parts.append(_section(
        "行程列表", f"{anchor}-trips",
        _trips_table(trips, truncated=trip_total - len(trips), scope=scope),
        note=f"{scope}最多展示最近 {_TRIP_ROWS} 趟（UTC）。"
             "时长列按服务端原值显示——它究竟是秒还是毫秒尚未确认，"
             "因此本页不做任何换算。"))

    # -- latest trip track inline SVG ----------------------------------------
    track_trip_id, track_pts = _latest_trip_track(db, vin)
    if track_trip_id is not None and len(track_pts) >= 2:
        track_body = _track_map_svg(
            track_trip_id,
            track_pts,
            caption=f"数据源 trip_track_points · 共 {len(track_pts)} 个轨迹点 · "
                    "纯离线 SVG 等比归一化绘制（零外部地图瓦片请求）",
        )
    else:
        track_body = _empty(
            _NO_DATA,
            "trip_track_points 中暂无可绘制的行程轨迹点（需含至少 2 个坐标点）",
        )
    parts.append(_section(
        "最近行程离线轨迹", f"{anchor}-track",
        track_body,
        note="绿点 S 为起点、琥珀点 E 为终点；按轨迹外包框等比缩放到离线 SVG 画布，不发起任何外部瓦片网络请求。"))

    # -- charging ------------------------------------------------------------
    ordered = list(reversed(sessions))
    charge_samples = _charging_sample_series(
        db, vin, None if scope == _SCOPE_ALL else start_s
    )
    sample_power_pts = [(int(r["t_ms"]), r["power"]) for r in charge_samples if r["t_ms"] is not None]
    sample_soc_pts = [(int(r["t_ms"]), r["soc"]) for r in charge_samples if r["t_ms"] is not None]
    parts.append(_section(
        "充电会话", f"{anchor}-charging",
        _bar_chart(
            [(_session_label(s), s.peak_power) for s in ordered],
            y_label="peak_power",
            caption="数据源 charging_sessions.peak_power（只增不减的最大值）",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有捕获到充电会话；充电只能在线捕获")
        + _bar_chart(
            [(_session_label(s), s.soc_delta) for s in ordered],
            y_label="end_soc − start_soc",
            caption="负值表示该窗口内电芯在放电（对外放电，"
                    "或结束读数早于开始读数）",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有捕获到充电会话",
            colour="var(--accent)")
        + _line_chart(
            sample_power_pts,
            y_label=f"充电功率曲线（原值 · {_UNCONFIRMED}）",
            caption=f"数据源 charging_samples.power · {scope}共 {len(charge_samples)} 个采样点",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有充电功率采样点（charging_samples 为空）",
            colour="var(--green)")
        + _line_chart(
            sample_soc_pts,
            y_label=f"充电 SoC 曲线（原值 · {_UNCONFIRMED}）",
            caption=f"数据源 charging_samples.soc · {scope}共 {len(charge_samples)} 个采样点",
            empty_msg=_NO_DATA,
            empty_hint=f"{scope}没有充电 SoC 采样点（charging_samples 为空）",
            colour="var(--accent)")
        + _charging_table(sessions, truncated=session_total - len(sessions),
                          scope=scope),
        note="充入电量一列在服务端没有对应字段、本模块也不猜测电池容量的前提下"
             "必然为空——这是「不可得」，不是 0。"))

    # -- unit provenance -----------------------------------------------------
    unit_rows = "".join(
        f"<tr><td>{_esc(field)}</td><td>{_unit_tag(unit)}</td>"
        f"<td>{_esc(_UNIT_GLOSS.get(unit, '未知标签'))}</td></tr>"
        for field, unit in (("distance_unit", distance_unit),
                            ("energy_unit", energy_unit),
                            ("duration_unit", _one(duration_units)),
                            ("speed_unit", _one(speed_units)),
                            ("power_unit", _one(power_units)),
                            ("soc_scale", _one(soc_scales))))
    parts.append(
        "<details><summary>本页引用的单位常量（取自 stats.py 的结果对象，"
        "非本模块硬编码）</summary>"
        '<div class="table-wrap"><table><thead><tr><th>字段</th><th>值</th>'
        f"<th>含义</th></tr></thead><tbody>{unit_rows}</tbody></table></div>"
        '<p class="section-note">某一行的集合中若出现多个不同的值，'
        "本页显示 <code>stats.UNKNOWN_UNIT</code>，而不是随便挑一个。</p>"
        "</details>")

    return f'<article class="vehicle">{"".join(parts)}</article>', \
        distance_unit, energy_unit


# --- document --------------------------------------------------------------

_CSS = """
:root{--bg:#0f1116;--panel:#171a21;--panel2:#1d212a;--line:#272c37;
--fg:#e7eaf0;--muted:#98a2b3;--accent:#4c8dff;--green:#37c978;
--amber:#f0a93b;--warn-bg:#3a2b0d;--warn-line:#8a6318;--warn-fg:#f6cf7a;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,
"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
a{color:var(--accent)}
.wrap{max-width:1120px;margin:0 auto;padding:24px 20px 64px}
h1{font-size:22px;margin:0 0 4px}
h2{font-size:18px;margin:40px 0 12px;display:flex;align-items:baseline;
gap:10px;flex-wrap:wrap;border-top:1px solid var(--line);padding-top:18px}
h3{font-size:15px;margin:28px 0 8px}
h2 .vin{font:12px/1 var(--mono);color:var(--muted)}
h2 .anchor{text-decoration:none;opacity:.35}
code{font:12px var(--mono)}
.submeta{color:var(--muted);font-size:12px;margin:0 0 20px}
.warn{background:var(--warn-bg);border:1px solid var(--warn-line);
border-left:4px solid var(--amber);color:var(--warn-fg);
border-radius:8px;padding:14px 16px;margin:0 0 22px}
.warn h2{font-size:15px;margin:0 0 8px;color:var(--warn-fg);border:0;
padding:0}
.warn ul{margin:8px 0 0;padding-left:20px}
.warn code{background:rgba(0,0,0,.3);padding:1px 5px;border-radius:4px}
.nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 8px}
.nav a{background:var(--panel2);border:1px solid var(--line);
border-radius:999px;padding:5px 12px;text-decoration:none;font-size:13px}
.tiles{display:grid;gap:12px;
grid-template-columns:repeat(auto-fill,minmax(196px,1fr));margin:14px 0}
.tile{background:var(--panel);border:1px solid var(--line);
border-radius:10px;padding:12px 14px}
.t-label{color:var(--muted);font-size:12px;margin-bottom:4px}
.t-value{font-size:16px;font-weight:600;word-break:break-word}
.t-note{color:var(--muted);font-size:11px;margin-top:4px}
.num{font:600 15px/1.4 var(--mono)}
.na{color:var(--muted);border-bottom:1px dotted var(--muted)}
.unit{font-size:11px;color:var(--amber);border:1px solid var(--warn-line);
background:rgba(240,169,59,.08);border-radius:5px;padding:1px 6px;
display:inline-block;white-space:nowrap}
.unit em{font-style:normal;opacity:.75;margin-left:4px}
.sub{display:block;color:var(--muted);font-size:11px;margin-top:3px}
figure{margin:10px 0 6px;background:var(--panel);border:1px solid var(--line);
border-radius:10px;padding:12px}
.chart{width:100%;height:auto;display:block}
figcaption{color:var(--muted);font-size:12px;margin-top:8px}
.y-label{display:block;color:var(--fg);font-size:12px;font-weight:600}
.grid{stroke:var(--line);stroke-width:1}
.axis-line{stroke:var(--line);stroke-width:1.5}
.axis{fill:var(--muted);font-size:10px}
.barvalue{fill:var(--muted);font-size:10px}
.series{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.legend{display:flex;gap:14px;flex-wrap:wrap;margin:0 0 8px;font-size:12px;color:var(--muted)}
.legend-item{display:inline-flex;align-items:center;gap:6px}
.legend-swatch{display:inline-block;width:10px;height:10px;border-radius:3px}
.bar,.dot{opacity:.9}
.bar:hover,.dot:hover{opacity:1}
.empty{color:var(--muted);background:var(--panel);border:1px dashed var(--line);
border-radius:10px;padding:14px;margin:8px 0}
.empty .hint{display:block;font-size:12px;opacity:.8;margin-top:4px}
.table-wrap{overflow-x:auto;background:var(--panel);border:1px solid var(--line);
border-radius:10px;margin:8px 0}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);
vertical-align:top;white-space:nowrap}
th{color:var(--muted);font-weight:600;font-size:12px;background:var(--panel2);
position:sticky;top:0}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover{background:rgba(76,141,255,.06)}
.t-time{font:12px var(--mono)}
.t-dist{position:relative;min-width:120px}
.t-count,.t-share{text-align:right}
.t-share{white-space:normal}
.t-modes{white-space:normal;min-width:190px}
.bar{display:inline-block;height:9px;border-radius:2px;
background:linear-gradient(90deg,var(--accent),rgba(76,141,255,.25));
vertical-align:middle;margin-right:8px;max-width:100px;min-width:2px}
.chip{display:inline-block;background:var(--panel2);border:1px solid var(--line);
border-radius:5px;padding:1px 6px;font-size:11px;margin:0 4px 3px 0;
white-space:nowrap}
.chip.ok{color:var(--green);border-color:rgba(55,201,120,.4)}
.chip.warn{color:var(--amber);border-color:var(--warn-line)}
.headline{background:var(--panel);border:1px solid var(--line);
border-radius:10px;padding:14px}
.h-value{font-size:20px;font-weight:600}
.h-meta,.h-note{color:var(--muted);font-size:12px;margin-top:6px}
.section-note{color:var(--muted);font-size:12px;margin:0 0 10px}
details{background:var(--panel);border:1px solid var(--line);
border-radius:10px;padding:10px 14px;margin:12px 0}
summary{cursor:pointer;color:var(--muted);font-size:13px}
footer{margin-top:48px;padding-top:16px;border-top:1px solid var(--line);
color:var(--muted);font-size:12px}
@media (max-width:640px){.wrap{padding:16px 12px 48px}}
"""


def _banner(distance_unit: str, energy_unit: str) -> str:
    return (
        '<div class="warn"><h2>⚠ 单位未经真机校准 —— 绝对值不可信</h2>'
        "<ul>"
        "<li>服务端的 JSON schema 只确定了字段<b>类型</b>，从未给出<b>单位</b>。"
        "两个客户端二进制、已恢复的接口清单和已抓流量里，都找不到 km 与 m、"
        "秒与毫秒、瓦的说明。</li>"
        f"<li>因此本页的距离单位为 <code>{_esc(distance_unit)}</code>，"
        f"能耗单位为 <code>{_esc(energy_unit)}</code>"
        f"（即 <code>stats.UNKNOWN_UNIT = {_esc(_UNCONFIRMED)}</code>，"
        "由 stats.py 的结果对象带出，本页不自行命名）。</li>"
        "<li><b>正确用法</b>：在<b>同一辆车的不同时刻之间</b>比较趋势。"
        "<b>错误用法</b>：把这些数字当成 km / kWh 去对照已知车辆。</li>"
        "<li>比例类指标（辅助驾驶占比、每单位距离能耗）比绝对值更耐受单位错误："
        "同一个错误单位在比值里大致相消，却在累加里不断放大。</li>"
        f"<li><b>{_esc(_NA)}</b> 表示该值不可得，与 <b>0</b> 不是一回事。"
        f"本页不会用 0 填充缺失数据，空区块一律显示「{_esc(_NO_DATA)}」。</li>"
        "</ul></div>")


def _footer(generated: str, window_label: str) -> str:
    return (
        "<footer>"
        "<p>由 <code>xpengmate html</code> 生成，"
        f"生成时间 {generated}，统计窗口 {window_label}，时区 UTC。</p>"
        "<p>完全自包含：样式与图表以内联 CSS / SVG 写入，没有外部字体、"
        "脚本或任何网络请求，可在内网机器上离线打开，也可作为单个附件分发。</p>"
        "<p>电池健康度（SOH、容量衰减、循环次数）在两个客户端二进制里零字段，"
        "服务端也没有对应返回，因此本页不提供该区块——"
        "「不提供」在这里是永久性结论，不是「尚未采集到」。</p>"
        "</footer>")


def render_html(db: Database, vin: Optional[str] = None, *,
                days: int = 30) -> str:
    """Render the whole database, or one vehicle, as a single HTML document.

    ``days`` bounds the window; ``0`` or less means all recorded history.
    ``vin=None`` renders every vehicle, each as its own section.

    Raises :class:`~xpengmate.errors.ConfigurationError` for a VIN the
    database has never seen — that is a bad argument rather than missing data,
    and silently rendering an empty page would hide it.
    """
    days = max(0, int(days))
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * _MS_PER_DAY if days else None
    start_s = start_ms / 1000.0 if start_ms is not None else None
    span = (end_ms - start_ms) if start_ms is not None else None
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    window_label = f"最近 {days} 天" if days else "全部历史"
    if start_ms is not None:
        window_label += (f"（{_fmt_ms(start_ms, span_ms=span)} → "
                         f"{_fmt_ms(end_ms, span_ms=span)}）")

    rows = _select_vehicles(db, vin)

    nav = ""
    if len(rows) > 1:
        nav = ('<nav class="nav">'
               + "".join(f'<a href="#veh-{i}">'
                         f'{_esc(r["vehicle_type_name"] or r["vin"])}</a>'
                         for i, r in enumerate(rows))
               + "</nav>")

    distance_units: Set[str] = set()
    energy_units: Set[str] = set()
    if rows:
        rendered = [_vehicle_section(db, row, index, days=days,
                                     start_ms=start_ms, start_s=start_s,
                                     end_ms=end_ms)
                    for index, row in enumerate(rows)]
        body = "".join(item[0] for item in rendered)
        for _, section_distance, section_energy in rendered:
            distance_units.add(section_distance)
            energy_units.add(section_energy)
    else:
        body = _empty(
            "数据库里还没有车辆记录",
            "先运行 xpengmate collect（需要凭据与网络）；"
            "本命令只读本地数据库，不发出任何请求")

    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="referrer" content="no-referrer">'
        "<title>xpengmate 车辆报告</title>"
        f"<style>{_CSS}</style></head><body><div class=\"wrap\">"
        "<h1>xpengmate 车辆报告</h1>"
        f'<p class="submeta">数据源 {_esc(db.path)} · 生成于 {generated} · '
        f"窗口 {window_label} · 时区 UTC</p>"
        + _banner(_one(distance_units), _one(energy_units))
        + nav + body + _footer(generated, window_label)
        + "</div></body></html>")