"""Geometry of the Reporting charts, drawn as inline SVG by templates/_report_macros.html (no JS, no inline style)."""
from typing import List, Sequence, Tuple

Series = Tuple[str, str]      # (css class, legend name)


def nice_max(v: float) -> float:
    """A round number at or above v, for the top of an axis."""
    if v <= 0:
        return 1.0
    mag = 10 ** (len(str(int(v))) - 1) if v >= 1 else 1
    for step in (1, 2, 2.5, 5, 10):
        if v <= step * mag:
            return float(step * mag)
    return float(10 * mag)


def _fmt(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}"


def hbars(rows: Sequence[tuple], series: List[Series], stacked: bool = False, width: int = 560) -> dict:
    """rows = [(name, v1, v2, ...)], one value per series; side by side, or stacked into one bar."""
    label_w, tail, bar = 150, 52, 11
    area = width - label_w - tail
    peak = max(((sum(r[1:]) if stacked else max(r[1:])) for r in rows), default=0)
    top = nice_max(peak)
    row_h = (bar if stacked else bar * len(series)) + 12
    out = []
    for n, (name, *values) in enumerate(rows):
        y, x, bars = n * row_h + 4, float(label_w), []
        for i, ((css, label), v) in enumerate(zip(series, values)):
            w = v / top * area
            if v > 0:
                bars.append({"x": round(x if stacked else label_w, 1), "y": y if stacked else y + i * bar,
                             "w": round(max(w, 1.5), 1), "h": bar, "css": css, "title": f"{name} · {label}: {_fmt(v)}"})
            if stacked:
                x += w
        shown = sum(values) if stacked else values[0]
        end = x if stacked else label_w + values[0] / top * area
        out.append({"name": name, "bars": bars, "label_y": y + (row_h - 12) / 2 + 4, "value": _fmt(shown),
                    "value_x": round(end + 6, 1), "value_y": y + (row_h - 12 if stacked else bar) / 2 + 4})
    return {"w": width, "h": len(rows) * row_h + 8, "label_w": label_w, "rows": out}


def columns(labels: List[str], series: List[Series], data: List[Sequence[float]], stacked: bool = False,
            ylabel: str = "", width: int = 900, height: int = 260) -> dict:
    """data[i] = one value per series for bucket labels[i]."""
    left, bottom, top_pad = 56, 40, 14
    area_w, area_h = width - left - 6, height - bottom - top_pad
    peak = max(((sum(v) if stacked else max(v)) for v in data), default=0)
    top = nice_max(peak)
    slot = area_w / max(len(labels), 1)
    n_side = 1 if stacked else len(series)
    bw = min(slot * 0.7 / n_side, 34)
    bars, xlabels = [], []
    for i, (label, values) in enumerate(zip(labels, data)):
        x0 = left + i * slot + (slot - bw * n_side) / 2
        y = top_pad + area_h
        for j, ((css, name), v) in enumerate(zip(series, values)):
            if v <= 0:
                continue
            h = v / top * area_h
            y = y - h if stacked else top_pad + area_h - h
            bars.append({"x": round(x0 if stacked else x0 + j * bw, 1), "y": round(y, 1), "w": round(bw, 1),
                         "h": round(max(h, 1), 1), "css": css, "title": f"{label} · {name}: {_fmt(v)}"})
        xlabels.append({"x": round(x0 + bw * n_side / 2, 1), "text": label})
    ticks = [{"y": round(top_pad + area_h - p * area_h, 1), "text": f"{top * p:g}"} for p in (0, .5, 1)]
    return {"w": width, "h": height, "left": left, "right": width - 6, "bars": bars, "xlabels": xlabels, "ticks": ticks,
            "ylabel": ylabel, "yt_y": round(top_pad + area_h / 2, 1)}
