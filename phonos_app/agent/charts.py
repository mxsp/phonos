"""Server-side SVG charts for Copilot artifacts (bar, line, scatter, histogram).

Pure Python, no plotting library.  Every piece of text is XML-escaped, the
output carries no scripts or event handlers, and the figure brings its own
background with a light and a dark palette (``prefers-color-scheme``) so it is
readable wherever it is shown — inline in the chat, in the Artifacts panel or
downloaded.
"""

from __future__ import annotations

import math
from html import escape

KINDS = ("bar", "line", "scatter", "histogram")
PALETTE = ("#4f7cff", "#f59e0b", "#10b981", "#ef4444", "#a855f7", "#06b6d4", "#ec4899", "#84cc16")
MAX_SERIES = 8
MAX_POINTS = 5000
MAX_CATEGORIES = 200
MAX_BINS = 100

_STYLE = (
    "<style>"
    "text{font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}"
    ".bg{fill:#ffffff}.fg{fill:#1f2937}.muted{fill:#6b7280}.grid{stroke:#e5e7eb}.axis{stroke:#9ca3af}"
    "@media (prefers-color-scheme: dark){.bg{fill:#111827}.fg{fill:#f3f4f6}.muted{fill:#9ca3af}"
    ".grid{stroke:#374151}.axis{stroke:#6b7280}}"
    "</style>"
)


class ChartError(Exception):
    pass


def _esc(value, limit: int = 120) -> str:
    return escape(" ".join(str(value if value is not None else "").split())[:limit], quote=True)


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(str(value).strip().rstrip("%")) if not isinstance(value, (int, float)) else float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def fmt(value: float) -> str:
    if value == 0:
        return "0"
    magnitude = abs(value)
    if magnitude >= 1e6 or magnitude < 1e-3:
        return f"{value:.2e}"
    if value == int(value):
        return f"{int(value):,}".replace(",", " ") if magnitude >= 1e4 else str(int(value))
    return f"{value:.4g}"


def nice_ticks(lo: float, hi: float, count: int = 5) -> list[float]:
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return [0.0, 1.0]
    if hi < lo:
        lo, hi = hi, lo
    if hi == lo:
        pad = abs(lo) * 0.1 or 1.0
        lo, hi = lo - pad, hi + pad
    raw = (hi - lo) / max(1, count)
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)
    start = math.floor(lo / step) * step
    ticks = []
    value = start
    while value <= hi + step * 1e-9 and len(ticks) < 50:
        ticks.append(round(value, 12))
        value += step
    if ticks[-1] < hi:
        ticks.append(round(ticks[-1] + step, 12))
    return ticks


class _Frame:
    def __init__(self, width: int, height: int, *, title: str, x_label: str, y_label: str,
                 legend: list[str], rotate_x: bool):
        self.w, self.h = width, height
        self.left, self.right = 72, 24
        self.top = 52 + (22 if len(legend) > 1 else 0)
        self.bottom = 58 + (40 if rotate_x else 0)
        self.parts: list[str] = []
        self.title, self.x_label, self.y_label, self.legend = title, x_label, y_label, legend

    @property
    def plot_w(self) -> float:
        return self.w - self.left - self.right

    @property
    def plot_h(self) -> float:
        return self.h - self.top - self.bottom

    def y_axis(self, ticks: list[float]) -> callable:
        lo, hi = ticks[0], ticks[-1]

        def sy(value: float) -> float:
            return self.top + self.plot_h * (1 - (value - lo) / ((hi - lo) or 1))

        for tick in ticks:
            y = sy(tick)
            self.parts.append(f'<line class="grid" x1="{self.left}" x2="{self.left + self.plot_w:.1f}" '
                              f'y1="{y:.1f}" y2="{y:.1f}" stroke-width="1"/>')
            self.parts.append(f'<text class="muted" x="{self.left - 8}" y="{y + 4:.1f}" font-size="11" '
                              f'text-anchor="end">{_esc(fmt(tick))}</text>')
        return sy

    def x_numeric(self, ticks: list[float]) -> callable:
        lo, hi = ticks[0], ticks[-1]

        def sx(value: float) -> float:
            return self.left + self.plot_w * (value - lo) / ((hi - lo) or 1)

        base = self.top + self.plot_h
        for tick in ticks:
            x = sx(tick)
            self.parts.append(f'<line class="grid" x1="{x:.1f}" x2="{x:.1f}" y1="{self.top}" y2="{base:.1f}" '
                              f'stroke-width="1"/>')
            self.parts.append(f'<text class="muted" x="{x:.1f}" y="{base + 18:.1f}" font-size="11" '
                              f'text-anchor="middle">{_esc(fmt(tick))}</text>')
        return sx

    def finish(self) -> str:
        base = self.top + self.plot_h
        out = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" width="{self.w}" '
            f'height="{self.h}" role="img" aria-label="{_esc(self.title or "Chart")}">',
            f"<title>{_esc(self.title or 'Chart')}</title>",
            _STYLE,
            f'<rect class="bg" x="0" y="0" width="{self.w}" height="{self.h}" rx="8"/>',
        ]
        if self.title:
            out.append(f'<text class="fg" x="{self.w / 2:.1f}" y="28" font-size="16" font-weight="600" '
                       f'text-anchor="middle">{_esc(self.title)}</text>')
        if len(self.legend) > 1:
            x = self.left
            for index, name in enumerate(self.legend):
                color = PALETTE[index % len(PALETTE)]
                label = _esc(name, 40)
                out.append(f'<rect x="{x}" y="44" width="12" height="12" rx="2" fill="{color}"/>')
                out.append(f'<text class="fg" x="{x + 17}" y="54" font-size="12">{label}</text>')
                x += 30 + 7 * min(len(str(name)), 40)
        out.extend(self.parts)
        out.append(f'<line class="axis" x1="{self.left}" x2="{self.left}" y1="{self.top}" y2="{base:.1f}" '
                   f'stroke-width="1.2"/>')
        out.append(f'<line class="axis" x1="{self.left}" x2="{self.left + self.plot_w:.1f}" y1="{base:.1f}" '
                   f'y2="{base:.1f}" stroke-width="1.2"/>')
        if self.x_label:
            out.append(f'<text class="fg" x="{self.left + self.plot_w / 2:.1f}" y="{self.h - 12}" font-size="12" '
                       f'text-anchor="middle">{_esc(self.x_label)}</text>')
        if self.y_label:
            cy = self.top + self.plot_h / 2
            out.append(f'<text class="fg" x="16" y="{cy:.1f}" font-size="12" text-anchor="middle" '
                       f'transform="rotate(-90 16 {cy:.1f})">{_esc(self.y_label)}</text>')
        out.append("</svg>")
        return "\n".join(out)


def _clean_series(series, *, numeric_x: bool) -> list[dict]:
    if not isinstance(series, list) or not series:
        raise ChartError("Pass at least one data series.")
    out = []
    for index, item in enumerate(series[:MAX_SERIES]):
        if not isinstance(item, dict):
            raise ChartError('Each series must be an object {"name", "y": [...]} (and "x" for line/scatter).')
        ys = [_num(v) for v in (item.get("y") or item.get("values") or [])][:MAX_POINTS]
        xs = item.get("x")
        if numeric_x:
            xs = [_num(v) for v in xs][:MAX_POINTS] if isinstance(xs, list) else [float(i) for i in range(len(ys))]
            pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
            if not pairs:
                raise ChartError(f"Series {index + 1} has no numeric points.")
            out.append({"name": str(item.get("name") or f"Series {index + 1}"), "points": pairs})
        else:
            out.append({"name": str(item.get("name") or f"Series {index + 1}"), "y": ys})
    return out


def bar(categories: list, series: list, **opts) -> str:
    cats = [str(c) for c in (categories or [])][:MAX_CATEGORIES]
    if not cats:
        raise ChartError("A bar chart needs categories (x values).")
    clean = _clean_series(series, numeric_x=False)
    values = [v for s in clean for v in s["y"][:len(cats)] if v is not None]
    if not values:
        raise ChartError("The bar chart has no numeric values.")
    rotate = len(cats) > 8 or max(len(c) for c in cats) > 10
    frame = _frame(opts, [s["name"] for s in clean], rotate)
    ticks = nice_ticks(min(0.0, min(values)), max(0.0, max(values)))
    sy = frame.y_axis(ticks)
    zero = sy(0.0)
    slot = frame.plot_w / len(cats)
    group = slot * 0.8
    width = group / len(clean)
    base = frame.top + frame.plot_h
    for ci, cat in enumerate(cats):
        x0 = frame.left + ci * slot + (slot - group) / 2
        for si, item in enumerate(clean):
            value = item["y"][ci] if ci < len(item["y"]) else None
            if value is None:
                continue
            y = sy(value)
            top, height = min(y, zero), abs(zero - y)
            frame.parts.append(
                f'<rect x="{x0 + si * width:.1f}" y="{top:.1f}" width="{max(1.0, width - 1):.1f}" '
                f'height="{max(0.5, height):.1f}" fill="{PALETTE[si % len(PALETTE)]}">'
                f"<title>{_esc(item['name'], 40)} · {_esc(cat, 60)}: {_esc(fmt(value))}</title></rect>")
        cx = frame.left + ci * slot + slot / 2
        label = _esc(cat if len(cat) <= 18 else cat[:17] + "…", 40)
        if rotate:
            frame.parts.append(f'<text class="muted" x="{cx:.1f}" y="{base + 14:.1f}" font-size="11" '
                               f'text-anchor="end" transform="rotate(-40 {cx:.1f} {base + 14:.1f})">{label}</text>')
        else:
            frame.parts.append(f'<text class="muted" x="{cx:.1f}" y="{base + 18:.1f}" font-size="11" '
                               f'text-anchor="middle">{label}</text>')
    return frame.finish()


def _frame(opts: dict, legend: list[str], rotate: bool) -> _Frame:
    width = int(max(320, min(int(opts.get("width") or 760), 1600)))
    height = int(max(220, min(int(opts.get("height") or 440), 1200)))
    return _Frame(width, height, title=str(opts.get("title") or ""), x_label=str(opts.get("x_label") or ""),
                  y_label=str(opts.get("y_label") or ""), legend=legend, rotate_x=rotate)


def xy(series: list, *, kind: str = "line", **opts) -> str:
    clean = _clean_series(series, numeric_x=True)
    xs = [p[0] for s in clean for p in s["points"]]
    ys = [p[1] for s in clean for p in s["points"]]
    frame = _frame(opts, [s["name"] for s in clean], False)
    sy = frame.y_axis(nice_ticks(min(ys), max(ys)))
    sx = frame.x_numeric(nice_ticks(min(xs), max(xs), 6))
    for si, item in enumerate(clean):
        color = PALETTE[si % len(PALETTE)]
        points = sorted(item["points"]) if kind == "line" else item["points"]
        if kind == "line":
            path = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in points)
            frame.parts.append(f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="2" '
                               f'stroke-linejoin="round" stroke-linecap="round"/>')
            if len(points) <= 60:
                for x, y in points:
                    frame.parts.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3" fill="{color}">'
                                       f"<title>{_esc(fmt(x))}, {_esc(fmt(y))}</title></circle>")
        else:
            radius = 3.5 if len(points) <= 500 else 2
            for x, y in points:
                frame.parts.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="{radius}" fill="{color}" '
                                   f'fill-opacity="0.75"><title>{_esc(fmt(x))}, {_esc(fmt(y))}</title></circle>')
    return frame.finish()


def histogram(values: list, *, bins: int | None = None, **opts) -> str:
    data = [v for v in (_num(x) for x in (values or [])[:100_000]) if v is not None]
    if len(data) < 2:
        raise ChartError("A histogram needs at least two numeric values.")
    count = int(bins or min(MAX_BINS, max(5, round(math.sqrt(len(data))))))
    count = max(1, min(count, MAX_BINS))
    lo, hi = min(data), max(data)
    if hi == lo:
        hi = lo + 1
    step = (hi - lo) / count
    counts = [0] * count
    for value in data:
        counts[min(count - 1, int((value - lo) / step))] += 1
    frame = _frame(opts, [], False)
    sy = frame.y_axis(nice_ticks(0, max(counts)))
    sx = frame.x_numeric(nice_ticks(lo, hi, 6))
    for index, n in enumerate(counts):
        if not n:
            continue
        x0, x1 = sx(lo + index * step), sx(lo + (index + 1) * step)
        y = sy(n)
        frame.parts.append(
            f'<rect x="{x0:.1f}" y="{y:.1f}" width="{max(1.0, x1 - x0 - 1):.1f}" '
            f'height="{max(0.5, sy(0) - y):.1f}" fill="{PALETTE[0]}">'
            f"<title>{_esc(fmt(lo + index * step))} – {_esc(fmt(lo + (index + 1) * step))}: {n}</title></rect>")
    return frame.finish()


def render(kind: str, *, categories=None, series=None, values=None, bins=None, **opts) -> str:
    kind = str(kind or "").lower()
    if kind == "bar":
        return bar(categories or [], series or [], **opts)
    if kind in ("line", "scatter"):
        return xy(series or [], kind=kind, **opts)
    if kind == "histogram":
        return histogram(values or [], bins=bins, **opts)
    raise ChartError(f"Unknown chart type '{kind}'. Use one of: {', '.join(KINDS)}.")
