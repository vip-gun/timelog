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
GRANULARITY = {"month": "Months (last 12)", "quarter": "Quarters (last 8)", "year": "Years"}
MAX_ITEMS_SHOWN = 500
EXPERTS, OFFICERS = ("s-a", "Experts, managers (ServiceNow)"), ("s-c", "Officers (overtime)")
SPLIT = [("s-v", "Vulnerability Management"), ("s-a", "Other")]


def _allowed(db: Session, me: User) -> None:
    if not can_view_team(db, me):
        raise HTTPException(status_code=404, detail="Not found")


def _context(db: Session, me: User, team: str, status: str, year: Optional[int], part: str) -> dict:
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
    return {"facts": facts, "teams": facts.teams, "team": team, "status": status, "year": year, "years": years,
            "part": part, "parts": rep.PARTS, "cur": cur, "prev": prev, "change": rep.change, "today_date": today}


@router.get("/reporting")
def index(me: User = Depends(current_user), db: Session = Depends(get_db)):
    _allowed(db, me)
    return RedirectResponse("/reporting/statistics", status_code=303)


@router.get("/reporting/statistics")
def statistics(request: Request, team: str = "", status: str = "all", year: Optional[int] = None, part: str = "y",
               me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part)
    blocks = rep.statistics(ctx["facts"], ctx["cur"], ctx["prev"])
    series = [("s-a", ctx["cur"].label), ("s-b", ctx["prev"].label)]
    for b in blocks:
        b["team_chart"] = charts.hbars(b["teams"], series) if b["teams"] else None
        b["person_chart"] = charts.hbars(b["people"], series) if b["people"] else None
    return render(request, "reporting_statistics.html", {**ctx, "section": "statistics", "blocks": blocks, "series": series})


@router.get("/reporting/trends")
def trends(request: Request, tab: str = "interventions", gran: str = "month", team: str = "", status: str = "all",
           year: Optional[int] = None, part: str = "y", me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part)
    tab = tab if tab in TABS else "interventions"
    gran = gran if gran in GRANULARITY else "month"
    ctx.update(section="trends", tab=tab, tabs=TABS, gran=gran, granularity=GRANULARITY)
    facts, today = ctx["facts"], ctx["today_date"]
    spans = rep.buckets(gran, ctx["year"], today, facts.first_date)
    ctx.update({"interventions": _interventions, "weekends": _weekends, "vulnerability": _vulnerability}[tab](ctx, spans))
    return render(request, f"reporting_{tab}.html", ctx)


def _with_year_earlier(rows, unit: str) -> dict:
    series = [("s-a", "Period"), ("s-b", "Same period a year earlier")]
    return charts.columns([r["label"] for r in rows], series, [(r["value"], r["year_earlier"] or 0) for r in rows], ylabel=unit)


def _interventions(ctx: dict, spans) -> dict:
    f, first = ctx["facts"], ctx["facts"].first_date
    items = f.interventions
    rows = rep.trend(items, spans, False, first)
    officers = [o for o in f.overtime if o.uid not in f.sn_people]
    hours = rep.trend(officers, spans, True, first)
    mix = charts.columns(
        [r["label"] for r in rows], [EXPERTS, OFFICERS],
        [(sum(rep.totals([i for i in items if i.uid in f.sn_people], p).values()),
          sum(rep.totals([i for i in items if i.uid not in f.sn_people], p).values())) for p, _ in spans],
        stacked=True, ylabel="Interventions")
    return {"rows": rows, "hours": hours, "mix": mix, "mix_series": [EXPERTS, OFFICERS],
            "chart": _with_year_earlier(rows, "Interventions"), "hours_chart": _with_year_earlier(hours, "Hours")}


def _weekends(ctx: dict, spans) -> dict:
    f, cur, prev = ctx["facts"], ctx["cur"], ctx["prev"]
    work = rep.worked(f)
    series = [("s-a", cur.label), ("s-b", prev.label)]
    history = [rep.periods(y, "y", ctx["today_date"])[0] for y in sorted(ctx["years"])[-4:]]
    groups = []
    for title, key, name in (("Per Team", f.team, str), ("Per Person", lambda u: u, lambda u: f.people[u].full_name)):
        now, before = rep.weekends(work, cur, key), rep.weekends(work, prev, key)
        on_call = rep.weekends(f.oncall_days, cur, key)
        by_year = [rep.weekends(work, p, key) for p in history]
        keys = set(now) | set(before) | set(on_call).union(*by_year)
        rows = sorted(({"name": name(k), "now": now.get(k, 0), "before": before.get(k, 0), "on_call": on_call.get(k, 0),
                        "years": [y.get(k, 0) for y in by_year]} for k in keys),
                      key=lambda r: (-r["now"], -r["before"], r["name"].lower()))
        groups.append({"title": title, "rows": rows,
                       "chart": charts.hbars([(r["name"], r["now"], r["before"]) for r in rows], series) if rows else None})
    return {"groups": groups, "series": series, "history": [p.label for p in history]}


def _vulnerability(ctx: dict, spans) -> dict:
    f, cur, prev = ctx["facts"], ctx["cur"], ctx["prev"]
    items = f.interventions
    vuln = [i for i in items if i.vuln]
    groups = []
    for title, key in (("Per Team", lambda i: f.team(i.uid)), ("Per Person", lambda i: f.people[i.uid].full_name)):
        mine, all_of = rep.totals(vuln, cur, key=key), rep.totals(items, cur, key=key)
        before = rep.totals(vuln, prev, key=key)
        rows = sorted(({"name": k, "vuln": mine.get(k, 0), "other": all_of.get(k, 0) - mine.get(k, 0),
                        "total": all_of.get(k, 0), "before": before.get(k, 0)} for k in set(all_of) | set(before)),
                      key=lambda r: (-r["vuln"], -r["total"], r["name"].lower()))
        groups.append({"title": title, "rows": rows, "chart": charts.hbars(
            [(r["name"], r["vuln"], r["other"]) for r in rows], SPLIT, stacked=True) if rows else None})
    split = []
    for label, group in (("Experts, managers", True), ("Officers", False)):
        mine = [i for i in items if (i.uid in f.sn_people) is group]
        total = sum(rep.totals(mine, cur).values())
        count = sum(rep.totals([i for i in mine if i.vuln], cur).values())
        split.append({"label": label, "vuln": count, "other": total - count, "total": total})
    rows = rep.trend(vuln, spans, False, f.first_date)
    mix = charts.columns([r["label"] for r in rows], SPLIT,
                         [(r["value"], sum(rep.totals(items, p).values()) - r["value"]) for r, (p, _) in zip(rows, spans)],
                         stacked=True, ylabel="Interventions")
    total, count = sum(rep.totals(items, cur).values()), sum(rep.totals(vuln, cur).values())
    before = sum(rep.totals(vuln, prev).values())
    listed = _listed(ctx)
    return {"groups": groups, "split": split, "split_series": SPLIT, "rows": rows, "mix": mix, "total": total,
            "count": count, "before": before, "items": listed[:MAX_ITEMS_SHOWN], "item_count": len(listed)}


def _listed(ctx: dict) -> list:
    """The Vulnerability Management interventions of the selected period, for the table and the CSV."""
    f, cur = ctx["facts"], ctx["cur"]
    out = [{"date": i.date, "number": i.number, "person": f.people[i.uid].full_name, "team": f.team(i.uid),
            "source": "ServiceNow" if i.uid in f.sn_people else "Overtime", "title": i.title}
           for i in f.interventions if i.vuln and cur.has(i.date)]
    return sorted(out, key=lambda r: (r["date"], r["number"], r["person"]), reverse=True)


def _csv_safe(value: str) -> str:
    """Spreadsheets run cells starting with these characters as formulas."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@router.get("/reporting/vulnerability.csv")
def vulnerability_csv(team: str = "", status: str = "all", year: Optional[int] = None, part: str = "y",
                      me: User = Depends(current_user), db: Session = Depends(get_db)):
    ctx = _context(db, me, team, status, year, part)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Date", "Change number", "Person", "Team", "Source", "Title"])
    for r in _listed(ctx):
        out.writerow([r["date"].isoformat()] + [_csv_safe(r[k]) for k in ("number", "person", "team", "source", "title")])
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
