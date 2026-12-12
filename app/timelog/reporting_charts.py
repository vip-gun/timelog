"""Geometry of the Reporting charts, drawn as inline SVG by templates/_report_macros.html (no JS, no inline style).

Every chart is drawn at its real pixel size (it only shrinks on narrow screens), so text is the same size everywhere.
Numbers, shares and growth/drop are written inside the charts. Colours are CSS classes `c1`-`c8` (validated for
colour-blind readers in light and dark) and the neutral `c0`.
"""
import math
from typing import Dict, List, Optional, Sequence, Tuple

Series = Tuple[str, str]      # (css class, legend name)
SLOTS = 8
HALF, FULL, WIDE, SIDE = 465, 950, 640, 300        # widths in px, matching the page layout (side menu + content)



def team_colours(teams: Sequence[str]) -> Dict[str, str]:
    """A fixed colour per team, whatever the filters show. Teams beyond the palette are neutral (they keep their label)."""
    return {t: f"c{i + 1}" if i < SLOTS else "c0" for i, t in enumerate(teams)}


def axis(peak: float, intervals: int = 5) -> Tuple[float, float]:
    """(top, step) of a value axis fitted to the data: whole-number steps, about `intervals` of them."""
    if peak <= 0:
        return 1.0, 1.0
    raw = peak / intervals
    mag = 10 ** math.floor(math.log10(raw)) if raw >= 1 else 1
    step = next(s * mag for s in (1, 2, 2.5, 5, 10) if raw <= s * mag and (s * mag) % 1 == 0)
    return float(math.ceil(peak / step - 1e-9) * step), float(step)


def fmt(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}"


def _delta(c) -> Optional[dict]:
    if c is None or c.direction == "none":
        return None
    arrow = {"up": "▲ ", "down": "▼ "}.get(c.direction, "")
    return {"css": c.direction, "text": arrow + c.text}


def hbars(rows: Sequence[tuple], label: str, width: int = HALF, before_label: str = "A Year Earlier") -> dict:
    """rows = [(name, current, year earlier, css, Change)]: one bar per name, a thin neutral one for the year earlier."""
    label_w, tail = 144, 108
    area = width - label_w - tail
    peak = max((max(r[1], r[2]) for r in rows), default=0) or 1
    out = []
    for n, (name, now, before, css, change) in enumerate(rows):
        y = n * 40 + 2
        w, wb = now / peak * area, before / peak * area
        inside = w >= 40
        out.append({
            "name": name, "y": y, "delta": _delta(change),
            "bar": {"w": round(max(w, 2), 1) if now else 0, "css": css, "title": f"{name} · {label}: {fmt(now)}"},
            "value": {"x": round(label_w + (w - 7 if inside else w + (6 if now else 0)), 1), "text": fmt(now),
                      "inside": inside},
            "before": {"w": round(max(wb, 2), 1) if before else 0, "text": f"{before_label}: {fmt(before)}",
                       "x": round(label_w + wb + (5 if before else 0), 1)},
        })
    return {"w": width, "h": len(rows) * 40 + 4, "label_w": label_w, "rows": out}


def columns(labels: List[str], series: List[Series], data: List[Sequence[float]], stacked: bool = False,
            changes: Optional[list] = None, ylabel: str = "", width: int = FULL, height: int = 290) -> dict:
    """data[i] = one value per series for bucket labels[i]. `changes[i]` is written above bucket i."""
    left, bottom, top_pad = 50, 28, 40
    area_w, area_h = width - left - 6, height - bottom - top_pad
    base = top_pad + area_h
    peak = max(((sum(v) if stacked else max(v)) for v in data), default=0)
    top, step = axis(peak)
    slot = area_w / max(len(labels), 1)
    sides = 1 if stacked else len(series)
    bw = min(slot * 0.78 / sides, 76 if stacked else 46)
    bars, xlabels, notes, totals = [], [], [], []
    for i, (label, values) in enumerate(zip(labels, data)):
        x0 = left + i * slot + (slot - bw * sides) / 2
        mid = round(x0 + bw * sides / 2, 1)
        y, highest = base, base
        for j, ((css, name), v) in enumerate(zip(series, values)):
            if v <= 0:
                continue
            h = max(v / top * area_h, 2)
            y = y - h if stacked else base - h
            x = x0 if stacked else x0 + j * bw
            highest = min(highest, y)
            inside = h >= 20 and bw >= 22
            text = fmt(v) if (inside or not stacked) else ""
            bars.append({"x": round(x, 1), "y": round(y, 1), "w": round(bw - (0 if stacked else 2), 1), "h": round(h, 1),
                         "css": css, "title": f"{label} · {name}: {fmt(v)}", "text": text, "inside": inside,
                         "tx": round(x + (bw - (0 if stacked else 2)) / 2, 1), "ty": round(y + 15 if inside else y - 5, 1)})
        if stacked and sum(values):
            totals.append({"x": mid, "y": round(highest - 7, 1), "text": fmt(sum(values))})
        note = _delta(changes[i]) if changes else None
        if note:
            notes.append({**note, "x": mid, "y": round(highest - 19, 1)})
        xlabels.append({"x": mid, "text": label})
    ticks = [{"y": round(base - k * step / top * area_h, 1), "text": fmt(k * step)} for k in range(int(round(top / step)) + 1)]
    return {"w": width, "h": height, "left": left, "right": width - 6, "bars": bars, "xlabels": xlabels, "ticks": ticks,
            "notes": notes, "totals": totals, "ylabel": ylabel, "yt_y": round(top_pad + area_h / 2, 1)}


def donut(items: Sequence[tuple], unit: str = "", width: int = HALF, centre: str = "", sub: str = "Total") -> dict:
    """items = [(name, value, css)]: shares as a ring with the total in the middle and a legend with values."""
    items = [i for i in items if i[1] > 0]
    total = sum(i[1] for i in items)
    outer, inner = 86, 52
    beside = width >= 440
    cx = 110 if beside else width / 2
    cy = 92
    arcs, legend, angle = [], [], -math.pi / 2

    def point(r, a):
        return f"{cx + r * math.cos(a):.2f} {cy + r * math.sin(a):.2f}"

    for n, (name, value, css) in enumerate(items):
        share = value / total
        sweep = min(share, 0.9999) * 2 * math.pi
        end, big, mid = angle + sweep, int(sweep > math.pi), angle + sweep / 2
        arcs.append({"css": css, "title": f"{name}: {fmt(value)}{unit} ({share:.0%})",
                     "d": f"M {point(outer, angle)} A {outer} {outer} 0 {big} 1 {point(outer, end)} "
                          f"L {point(inner, end)} A {inner} {inner} 0 {big} 0 {point(inner, angle)} Z",
                     "text": f"{share:.0%}" if share >= 0.07 else "",
                     "tx": round(cx + (outer + inner) / 2 * math.cos(mid), 1),
                     "ty": round(cy + (outer + inner) / 2 * math.sin(mid) + 4, 1)})
        legend.append({"css": css, "name": name, "value": f"{fmt(value)}{unit} · {share:.0%}",
                       "x": 220 if beside else 24, "y": (max(cy - len(items) * 11, 4) if beside else 196) + n * 22})
        angle = end
    height = max([188] + [row["y"] + 18 for row in legend])
    return {"w": width, "h": height, "cx": cx, "cy": cy, "arcs": arcs, "legend": legend, "total": centre or f"{fmt(total)}{unit}",
            "sub": sub, "value_x": width - 8}


def heatmap(weekends: Sequence[dict], width: int = WIDE) -> dict:
    """A calendar of weekends, like a contribution graph: one column per weekend, a Saturday and a Sunday square.

    weekends = [{"saturday": date, "sat": [names], "sun": [names], "future": bool}]. A square is stronger the more people
    worked that day (levels 1-4 relative to the busiest day) and carries their number. Long periods wrap into bands of 26."""
    per_band, slot, square, left = 26, 22, 18, 38
    busiest = max((max(len(w["sat"]), len(w["sun"])) for w in weekends), default=0) or 1
    bands, cells = [], []
    for b, start in enumerate(range(0, len(weekends), per_band)):
        top = b * 84
        months, last = [], None
        for n, w in enumerate(weekends[start:start + per_band]):
            x = left + n * slot
            month = w["saturday"].month
            if month != last:
                months.append({"x": x, "y": top + 11, "text": w["saturday"].strftime("%b")})
                last = month
            for row, key, day in ((0, "sat", w["saturday"]), (1, "sun", w["saturday"] + __import__("datetime").timedelta(days=1))):
                names = w[key]
                level = 0 if not names else min(4, max(1, math.ceil(4 * len(names) / busiest)))
                state = "not yet" if w["future"] else f"{len(names)} worked: " + ", ".join(sorted(names)) if names else "nobody"
                cells.append({"x": x, "y": top + 18 + row * (square + 3), "level": level, "future": w["future"],
                              "text": str(len(names)) if names else "", "tx": x + square / 2, "ty": top + 18 + row * (square + 3) + 13,
                              "title": f"{day.strftime('%a %d %b %Y')} · {state}"})
        bands.append({"months": months, "labels": [{"y": top + 18 + 13, "text": "Sat"}, {"y": top + 18 + square + 3 + 13, "text": "Sun"}]})
    height = len(bands) * 84 + 24
    legend = [{"x": width - 190 + n * 24, "level": n} for n in range(5)]
    return {"w": width, "h": height, "bands": bands, "cells": cells, "square": square, "legend": legend,
            "legend_y": height - 18, "busiest": busiest}
