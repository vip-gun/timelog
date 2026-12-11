"""Reporting (managers and administrators): Statistics and Trends. A manager sees the people below them only."""
import csv
import datetime as dt
import io
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from .. import reporting as rep
from .. import reporting_charts as charts
from ..access import can_view_team
from ..db import get_db
from ..models import User
from ..security import current_user
from ..web import render

router = APIRouter()
TABS = {"interventions": "Interventions", "weekends": "Weekends Worked", "vulnerability": "Vulnerability Management"}
VIEWS = {"statistics": "Statistics", **TABS}      # the side menu
TRENDED = ("interventions", "vulnerability")        # views with a choice of trend steps
GRANULARITY = {"month": "Months", "quarter": "Quarters", "year": "Years"}
MAX_ITEMS_SHOWN = 500
NOW, EARLIER = "c1", "c0"
EXPERTS, OFFICERS = ("c2", "Experts, managers (ServiceNow)"), ("c1", "Officers (overtime)")
SPLIT = [("c6", "Vulnerability Management"), ("c0", "Other")]
WHEN = [("c4", "Business hours"), ("c6", "Out of hours")]


def _allowed(db: Session, me: User) -> None:
    if not can_view_team(db, me):
        raise HTTPException(status_code=404, detail="Not found")


def _context(db: Session, me: User, team: str, status: str, year: Optional[int], part: str, gran: str = "month") -> dict:
    _allowed(db, me)
    today = dt.date.today()
    status = status if status in rep.STATUS_SETS else "all"
    part = part if part in dict(rep.PARTS) else "y"
    facts = rep.load(db, me, status, team)
    first = facts.first_date
    years = list(range(max(today.year, first.year if first else today.year),
                       min(today.year, first.year if first else today.year) - 1, -1))
    if today.year - 1 not in years:
        years.append(today.year - 1)
    year = year if year in years else today.year
    cur, prev = rep.periods(year, part, today)
    gran = gran if gran in GRANULARITY else "month"
    colours = charts.team_colours(facts.teams)
    return {"facts": facts, "teams": facts.teams, "colours": colours,
            "team_series": [(colours[t], t) for t in facts.teams if not team or t == team], "team": team, "status": status, "year": year, "years": years,
            "part": part, "parts": rep.PARTS, "gran": gran, "granularity": GRANULARITY, "views": VIEWS,
            "trended": TRENDED, "cur": cur, "prev": prev, "change": rep.change, "today_date": today}


@router.get("/reporting")
def index(me: User = Depends(current_user), db: Session = Depends(get_db)):
    _allowed(db, me)
    return RedirectResponse("/reporting/statistics", status_code=303)


@router.get("/reporting/statistics")
def statistics(request: Request, team: str = "", status: str = "all", year: Optional[int] = None, part: str = "y",
               gran: str = "month", me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part, gran)
    facts, cur, prev = ctx["facts"], ctx["cur"], ctx["prev"]
    blocks = rep.statistics(facts, cur, prev)
    colours = ctx["colours"]
    for b in blocks:
        unit = b["unit"]
        b["team_chart"] = _bars([(n, a, z, colours.get(n, "c0")) for n, a, z in b["teams"]], cur, charts.HALF)
        b["person_chart"] = _bars([(n, a, z, colours.get(t, "c0")) for (n, a, z), t in zip(b["people"], b["person_teams"])], cur)
        b["donut"] = charts.donut([(n, a, colours.get(n, "c0")) for n, a, _z in b["teams"]], unit)
    work = rep.worked(facts)
    weekends = {"title": "Weekends Worked", "unit": "", "total": sum(rep.weekends(work, cur).values()),
                "before": sum(rep.weekends(work, prev).values())}
    tiles = [weekends] + [b for b in blocks if b["column"] == "overtime"]
    return render(request, "reporting_statistics.html", {**ctx, "view": "statistics", "blocks": blocks, "tiles": tiles})


def _bars(rows: list, cur, width: int = charts.FULL) -> dict:
    """rows = [(name, now, year earlier, colour)]."""
    return charts.hbars([(n, a, z, css, rep.change(a, z)) for n, a, z, css in rows], cur.label, width)


@router.get("/reporting/trends")
def trends(request: Request, tab: str = "interventions", gran: str = "month", team: str = "", status: str = "all",
           year: Optional[int] = None, part: str = "y", me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part, gran)
    tab = tab if tab in TABS else "interventions"
    ctx.update(view=tab)
    facts, today = ctx["facts"], ctx["today_date"]
    spans = rep.buckets(ctx["gran"], ctx["year"], today, facts.first_date, ctx["part"])
    ctx.update({"interventions": _interventions, "weekends": _weekends, "vulnerability": _vulnerability}[tab](ctx, spans))
    return render(request, f"reporting_{tab}.html", ctx)


def _year_series() -> list:
    return [(NOW, "Period"), (EARLIER, "Same period a year earlier")]


def _with_year_earlier(rows, unit: str) -> dict:
    return charts.columns([r["label"] for r in rows], _year_series(),
                          [(r["value"], r["year_earlier"] or 0) for r in rows], changes=[r["yoy"] for r in rows], ylabel=unit)


def _count(items, period) -> float:
    return sum(rep.totals(items, period).values())


def _interventions(ctx: dict, spans) -> dict:
    f, first = ctx["facts"], ctx["facts"].first_date
    items = f.interventions
    experts = [i for i in items if i.uid in f.sn_people]
    officers = [i for i in items if i.uid not in f.sn_people]
    rows = rep.trend(items, spans, False, first)
    hours = rep.trend(officers, spans, True, first)
    per_period = [(_count(experts, p), _count(officers, p)) for p, _ in spans]
    mix = charts.columns([r["label"] for r in rows], [EXPERTS, OFFICERS], per_period, stacked=True,
                         ylabel="Interventions", width=charts.WIDE)
    share = charts.donut([(name, sum(v[n] for v in per_period), css) for n, (css, name) in
                          enumerate([("c2", "Experts, managers"), ("c1", "Officers")])], width=charts.SIDE)
    return {"rows": rows, "hours": hours, "mix": mix, "share": share, "mix_series": [EXPERTS, OFFICERS],
            "year_series": _year_series(), "chart": _with_year_earlier(rows, "Interventions"),
            "hours_chart": _with_year_earlier(hours, "Hours")}


def _weekends(ctx: dict, spans) -> dict:
    f, cur, prev, colours = ctx["facts"], ctx["cur"], ctx["prev"], ctx["colours"]
    work = rep.worked(f)
    history = [rep.periods(y, "y", ctx["today_date"])[0] for y in sorted(ctx["years"])[-4:]]
    groups = []
    for title, who, key, name in (("Per Team", "Team", f.team, str),
                                  ("Per Person", "Person", lambda u: u, lambda u: f.people[u].full_name)):
        now, before = rep.weekends(work, cur, key), rep.weekends(work, prev, key)
        on_call = rep.weekends(f.oncall_days, cur, key)
        by_year = [rep.weekends(work, p, key) for p in history]
        keys = set(now) | set(before) | set(on_call).union(*by_year)
        rows = sorted(({"name": name(k), "css": colours.get(k if who == "Team" else f.team(k), "c0"),
                        "now": now.get(k, 0), "before": before.get(k, 0), "on_call": on_call.get(k, 0),
                        "years": [y.get(k, 0) for y in by_year]} for k in keys),
                      key=lambda r: (-r["now"], -r["before"], r["name"].lower()))
        groups.append({"title": title, "who": who, "rows": rows,
                       "chart": _bars([(r["name"], r["now"], r["before"], r["css"]) for r in rows], cur) if rows else None})
    return {"groups": groups, "history": [p.label for p in history], **_monthly_weekends(ctx, work)}


def _monthly_weekends(ctx: dict, work: list) -> dict:
    """Weekends worked in each month of the selected period, and how they spread over it."""
    spans = rep.months(ctx["year"], ctx["part"], ctx["today_date"])
    values = [(sum(rep.weekends(work, m).values()), sum(rep.weekends(work, before).values())) for m, before in spans]
    chart = charts.columns([m.label for m, _ in spans], _year_series(), values,
                           changes=[rep.change(a, b) for a, b in values], ylabel="Weekends", width=charts.WIDE)
    quarter = [(m.start.month - 1) // 3 + 1 for m, _ in spans]
    slices = [(rep.MONTHS[m.start.month - 1], now, f"c{q}") for (m, _), (now, _b), q in zip(spans, values, quarter)]
    total = sum(now for now, _b in values)
    quarters = []
    for q in sorted(set(quarter)):
        count = sum(now for (now, _b), of in zip(values, quarter) if of == q)
        quarters.append((f"c{q}", f"Q{q}: {count}" + (f" ({count / total:.0%})" if total else "")))
    return {"month_chart": chart, "pie": charts.pie(slices) if total else None, "quarters": quarters,
            "year_series": _year_series()}


def _groups(f, items_by_series: list, series: list, period) -> list:
    """Per team and per person: one stacked bar each, one segment per list of `items_by_series`."""
    out = []
    for title, who, key in (("Per Team", "Team", lambda i: f.team(i.uid)),
                            ("Per Person", "Person", lambda i: f.people[i.uid].full_name)):
        values = [rep.totals(items, period, key=key) for items in items_by_series]
        names = sorted(set().union(*values), key=lambda k: (-values[0].get(k, 0), -sum(v.get(k, 0) for v in values), k.lower()))
        rows = [(k, *(v.get(k, 0) for v in values)) for k in names]
        out.append({"title": title, "who": who, "chart": charts.stacked_hbars(rows, series) if rows else None, "rows": rows})
    return out


def _vulnerability(ctx: dict, spans) -> dict:
    f, cur, prev = ctx["facts"], ctx["cur"], ctx["prev"]
    items = f.interventions
    vuln = [i for i in items if i.vuln]
    other = [i for i in items if not i.vuln]
    groups = _groups(f, [vuln, other], SPLIT, cur)
    for g in groups:
        before = rep.totals(vuln, prev, key=(lambda i: f.team(i.uid)) if g["who"] == "Team"
                            else (lambda i: f.people[i.uid].full_name))
        g["rows"] = [{"name": k, "vuln": v, "other": o, "before": before.get(k, 0)} for k, v, o in g["rows"]]
    roles = []
    for label, group in (("Experts, managers", True), ("Officers", False)):
        mine = [i for i in items if (i.uid in f.sn_people) is group]
        count = _count([i for i in mine if i.vuln], cur)
        roles.append((label, count, _count(mine, cur) - count))
    rows = rep.trend(vuln, spans, False, f.first_date)
    labels = [r["label"] for r in rows]
    mix = charts.columns(labels, SPLIT, [(r["value"], _count(other, p)) for r, (p, _) in zip(rows, spans)],
                         stacked=True, ylabel="Interventions", width=charts.WIDE)
    total, count, before = _count(items, cur), _count(vuln, cur), _count(vuln, prev)
    listed = _listed(ctx)

    in_hours = [i for i in f.in_hours if i.vuln]
    day_listed = _listed_in_hours(ctx)
    day_count = _count(in_hours, cur)
    day = {"count": day_count, "before": _count(in_hours, prev), "series": WHEN,
           "items": day_listed[:MAX_ITEMS_SHOWN], "item_count": len(day_listed),
           "groups": _groups(f, [in_hours, vuln], WHEN, cur),
           "share": charts.donut([("Business hours", day_count, "c4"), ("Out of hours", count, "c6")], width=charts.SIDE),
           "mix": charts.columns(labels, WHEN, [(_count(in_hours, p), _count(vuln, p)) for p, _ in spans], stacked=True,
                                 ylabel="Vulnerabilities", width=charts.WIDE)}
    return {"groups": groups, "roles": charts.stacked_hbars(roles, SPLIT, width=charts.FULL), "split_series": SPLIT,
            "rows": rows, "mix": mix, "total": total, "count": count, "before": before, "day": day,
            "share": charts.donut([("Vulnerability", count, "c6"), ("Other", total - count, "c0")], width=charts.SIDE),
            "items": listed[:MAX_ITEMS_SHOWN], "item_count": len(listed)}


def _tickets(ctx: dict, items: list, source) -> list:
    f, cur = ctx["facts"], ctx["cur"]
    out = [{"date": i.date, "number": i.number, "person": f.people[i.uid].full_name, "team": f.team(i.uid),
            "source": source(i), "title": i.title} for i in items if i.vuln and cur.has(i.date)]
    return sorted(out, key=lambda r: (r["date"], r["number"], r["person"]), reverse=True)


def _listed(ctx: dict) -> list:
    """The Vulnerability Management interventions of the selected period, for the table and the CSV."""
    f = ctx["facts"]
    return _tickets(ctx, f.interventions, lambda i: "ServiceNow" if i.uid in f.sn_people else "Overtime")


def _listed_in_hours(ctx: dict) -> list:
    """The vulnerability changes of the selected period done in business hours."""
    return _tickets(ctx, ctx["facts"].in_hours, lambda i: "ServiceNow")


def _csv_safe(value: str) -> str:
    """Spreadsheets run cells starting with these characters as formulas."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@router.get("/reporting/vulnerability.csv")
def vulnerability_csv(team: str = "", status: str = "all", year: Optional[int] = None, part: str = "y",
                      me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Date", "Change number", "Person", "Team", "Source", "Title", "When"])
    for when, rows in (("Out of hours", _listed(ctx)), ("Business hours", _listed_in_hours(ctx))):
        for r in rows:
            out.writerow([r["date"].isoformat()] + [_csv_safe(r[k]) for k in ("number", "person", "team", "source", "title")]
                         + [when])
    name = f"vulnerability-{ctx['year']}-{ctx['part']}.csv"
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/team", include_in_schema=False)
def _legacy_statistics():
    return RedirectResponse("/reporting/statistics", status_code=301)


@router.get("/analysis", include_in_schema=False)
@router.get("/ooh", include_in_schema=False)
def _legacy_analysis():
    return RedirectResponse("/reporting/trends", status_code=301)
