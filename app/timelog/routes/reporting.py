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
EXPERTS, OFFICERS = ("c2", "Experts, Managers (ServiceNow)"), ("c1", "Officers (Overtime)")
WHEN = [("c4", "Business Hours"), ("c6", "Out Of Hours")]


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
        b["team_chart"] = _bars([(n, a, z, colours.get(n, "c0")) for n, a, z in b["teams"]], cur, prev, charts.WIDE)
        b["person_chart"] = _bars([(n, a, z, colours.get(t, "c0")) for (n, a, z), t in zip(b["people"], b["person_teams"])], cur, prev, charts.WIDE)
        b["donut"] = charts.donut([(n, a, colours.get(n, "c0")) for n, a, _z in b["teams"]], unit, charts.SIDE)
    work = rep.worked(facts)
    weekends = {"title": "Individual Weekends Worked", "unit": "", "total": sum(rep.weekends(work, cur).values()),
                "before": sum(rep.weekends(work, prev).values())}
    tiles = [weekends] + [b for b in blocks if b["column"] == "overtime"]
    return render(request, "reporting_statistics.html", {**ctx, "view": "statistics", "blocks": blocks, "tiles": tiles})


def _bars(rows: list, cur, prev, width: int = charts.FULL) -> dict:
    """rows = [(name, now, year earlier, colour)]."""
    return charts.hbars([(n, a, z, css, rep.change(a, z)) for n, a, z, css in rows], cur.label, width, prev.label)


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


def _year_series(ctx: dict) -> list:
    """Legend of the year-on-year charts: the selected period and the one a year earlier ("2026 Year To Date", "2025 Year To Date")."""
    return [(NOW, ctx["cur"].label), (EARLIER, ctx["prev"].label)]


def _with_year_earlier(ctx: dict, rows, unit: str) -> dict:
    return charts.columns([r["label"] for r in rows], _year_series(ctx),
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
                          enumerate([("c2", "Experts, Managers"), ("c1", "Officers")])], width=charts.SIDE)
    return {"rows": rows, "hours": hours, "mix": mix, "share": share, "mix_series": [EXPERTS, OFFICERS],
            "year_series": _year_series(ctx), "chart": _with_year_earlier(ctx, rows, "Interventions"),
            "hours_chart": _with_year_earlier(ctx, hours, "Hours")}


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
                       "chart": _bars([(r["name"], r["now"], r["before"], r["css"]) for r in rows], cur, prev) if rows else None})
    return {"groups": groups, "history": [p.label for p in history], **_monthly_weekends(ctx, work), **_weekend_overview(ctx, work)}


def _weekend_overview(ctx: dict, work: list) -> dict:
    """A calendar of the weekends of the selected period and how many of them somebody worked."""
    f, today = ctx["facts"], ctx["today_date"]
    weekends = rep.weekend_map(work, rep.full_period(ctx["year"], ctx["part"]), today)
    names = lambda uids: [f.people[u].full_name for u in uids]
    shown = [{"saturday": w["saturday"], "sat": names(w["sat"]), "sun": names(w["sun"]), "future": w["future"]} for w in weekends]
    worked = sum(1 for w in weekends if w["sat"] or w["sun"])
    coming = sum(1 for w in weekends if w["future"])
    total = len(weekends)
    slices = [("Weekends Worked", worked, "c1"), ("Not Worked", total - worked - coming, "c0"), ("Still To Come", coming, "c9")]
    return {"heatmap": charts.heatmap(shown) if shown else None, "worked": worked, "weekend_total": total,
            "weekend_pie": charts.donut(slices, width=charts.SIDE, centre=f"{worked} / {total}", sub="Weekends")}


def _monthly_weekends(ctx: dict, work: list) -> dict:
    """Weekends worked in each month of the selected period, against the same month a year earlier."""
    spans = rep.months(ctx["year"], ctx["part"], ctx["today_date"])
    values = [(sum(rep.weekends(work, m).values()), sum(rep.weekends(work, before).values())) for m, before in spans]
    chart = charts.columns([m.label for m, _ in spans], _year_series(ctx), values,
                           changes=[rep.change(a, b) for a, b in values], ylabel="Weekends")
    return {"month_chart": chart, "year_series": _year_series(ctx)}


def _vulnerability(ctx: dict, spans) -> dict:
    """Only what mentions a vulnerability: overtime and ServiceNow changes out of hours, and changes done in business hours."""
    f, cur, prev, colours = ctx["facts"], ctx["cur"], ctx["prev"], ctx["colours"]
    out = [i for i in f.interventions if i.vuln]
    inside = [i for i in f.in_hours if i.vuln]
    everything = out + inside
    rows = rep.trend(everything, spans, False, f.first_date)
    labels = [r["label"] for r in rows]
    mix = charts.columns(labels, WHEN, [(_count(inside, p), _count(out, p)) for p, _ in spans], stacked=True,
                         ylabel="Vulnerabilities", width=charts.WIDE)
    count_out, count_in = _count(out, cur), _count(inside, cur)

    def ranked(key) -> list:
        now, before = rep.totals(everything, cur, key=key), rep.totals(everything, prev, key=key)
        return sorted(((k, now.get(k, 0), before.get(k, 0)) for k in set(now) | set(before)),
                      key=lambda r: (-r[1], -r[2], r[0].lower()))

    teams = ranked(lambda i: f.team(i.uid))
    people = ranked(lambda i: f.people[i.uid].full_name)
    team_of = {u.full_name: f.team(u.id) for u in f.people.values()}
    listed = _listed(ctx)
    return {"rows": rows, "chart": _with_year_earlier(ctx, rows, "Vulnerabilities"), "year_series": _year_series(ctx),
            "mix": mix, "when": WHEN, "count": count_in + count_out, "before": _count(everything, prev),
            "count_out": count_out, "count_in": count_in,
            "share": charts.donut([("Business Hours", count_in, "c4"), ("Out Of Hours", count_out, "c6")], width=charts.SIDE),
            "teams": teams, "people": people,
            "team_chart": _bars([(n, a, z, colours.get(n, "c0")) for n, a, z in teams], cur, prev, charts.WIDE) if teams else None,
            "person_chart": _bars([(n, a, z, colours.get(team_of.get(n, ""), "c0")) for n, a, z in people], cur, prev,
                                  charts.WIDE) if people else None,
            "team_share": charts.donut([(n, a, colours.get(n, "c0")) for n, a, _z in teams], width=charts.SIDE),
            "items": listed[:MAX_ITEMS_SHOWN], "item_count": len(listed)}


def _tickets(ctx: dict, items: list, source, when: str) -> list:
    f, cur = ctx["facts"], ctx["cur"]
    return [{"date": i.date, "number": i.number, "person": f.people[i.uid].full_name, "team": f.team(i.uid),
             "source": source(i), "title": i.title, "when": when} for i in items if i.vuln and cur.has(i.date)]


def _listed(ctx: dict) -> list:
    """The vulnerability-related changes and overtime of the selected period, for the table and the CSV."""
    f = ctx["facts"]
    rows = (_tickets(ctx, f.interventions, lambda i: "ServiceNow" if i.uid in f.sn_people else "Overtime", "Out Of Hours")
            + _tickets(ctx, f.in_hours, lambda i: "ServiceNow", "Business Hours"))
    return sorted(rows, key=lambda r: (r["date"], r["number"], r["person"]), reverse=True)


def _csv_safe(value: str) -> str:
    """Spreadsheets run cells starting with these characters as formulas."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@router.get("/reporting/vulnerability.csv")
def vulnerability_csv(team: str = "", status: str = "all", year: Optional[int] = None, part: str = "y",
                      me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Date", "Change Number", "Person", "Team", "Source", "Title", "When"])
    for r in _listed(ctx):
        out.writerow([r["date"].isoformat()] + [_csv_safe(r[k]) for k in ("number", "person", "team", "source", "title")]
                     + [r["when"]])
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
