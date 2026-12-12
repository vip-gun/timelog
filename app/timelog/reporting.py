"""Reporting > Statistics and Trends: what counts as what.

- **On-call session**: a run of consecutive booked days of one person (usually a rotation week); it belongs to the period
  of its first day. Days are counted too.
- **Overtime session**: one overtime entry; the two halves of an entry split at midnight count once.
- **Duplicates** in the ServiceNow data never add up (see `current_rows`).
- **Intervention**: for Experts, managers and Management accounts, one ServiceNow change (per person) with time outside
  business hours; for everybody else, one overtime session. One person is never counted from both sources.
- **Weekend worked**: a Saturday/Sunday pair with an overtime entry, a ServiceNow change out of hours or an on-call day
  with an intervention. Being on call without being called is not "worked".
- **During business hours**: a ServiceNow change with no time outside business hours (any person). It is only listed for
  Vulnerability Management and is not an intervention; a change the person also logged overtime for is not repeated here.
- **Vulnerability Management**: the title or description names a vulnerability or a CVE; an overtime entry also counts
  when its ServiceNow # is a change identified as such.
"""
import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ooh_report as ooh
from .access import subordinate_ids
from .app_settings import get_setting
from .calendar_utils import holiday_set
from .history_import import _find, user_index
from .models import (
    APPROVED, KIND_ONCALL, KIND_OVERTIME, SETTING_SN_BIZ_END, SETTING_SN_BIZ_START, SUBMITTED, OnCallDay, OohIntervention,
    OvertimeEntry, Sheet, User,
)

STATUS_SETS = {"all": (SUBMITTED, APPROVED), "approved": (APPROVED,)}
NO_TEAM = "No Team"
VULNERABILITY = re.compile(r"vulnerabilit(?:y|ies)|\bcves?(?![a-z])", re.IGNORECASE)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def is_check(text: str) -> bool:
    """True for an entry whose whole description is just "check" or "checks" (routine checks, not interventions)."""
    return re.sub(r"[^a-z]+", " ", (text or "").lower()).strip() in ("check", "checks")


def is_vulnerability(*texts: str) -> bool:
    return any(VULNERABILITY.search(t or "") for t in texts)


def business_hours(db: Session) -> Tuple[int, int]:
    try:
        start, end = int(get_setting(db, SETTING_SN_BIZ_START)), int(get_setting(db, SETTING_SN_BIZ_END))
    except ValueError:
        return 9, 18
    return (start, end) if 0 <= start < end <= 24 else (9, 18)


@dataclass
class Item:
    """One thing that happened to one person on one day."""
    uid: int
    date: dt.date
    number: str = ""
    title: str = ""
    vuln: bool = False
    hours: float = 0.0
    weekend_days: tuple = ()


@dataclass
class Facts:
    people: Dict[int, User] = field(default_factory=dict)
    sn_people: Set[int] = field(default_factory=set)          # their interventions come from ServiceNow
    oncall_days: List[Item] = field(default_factory=list)
    oncall_called: List[Item] = field(default_factory=list)   # on-call days with an intervention
    oncall_sessions: List[Item] = field(default_factory=list)
    overtime: List[Item] = field(default_factory=list)
    changes: List[Item] = field(default_factory=list)         # ServiceNow changes with out-of-hours time
    in_hours: List[Item] = field(default_factory=list)        # ServiceNow changes done entirely in business hours
    teams: List[str] = field(default_factory=list)

    def team(self, uid: int) -> str:
        return self.people[uid].team or NO_TEAM

    @property
    def interventions(self) -> List[Item]:
        return ([c for c in self.changes if c.uid in self.sn_people]
                + [o for o in self.overtime if o.uid not in self.sn_people])

    @property
    def first_date(self) -> Optional[dt.date]:
        return min((i.date for rows in (self.oncall_days, self.overtime, self.changes) for i in rows), default=None)


def _weekend(days) -> tuple:
    return tuple(sorted({d for d in days if d.weekday() >= 5}))


def load(db: Session, viewer: User, status: str = "all", team: str = "") -> Facts:
    """Everything the viewer may report on: everyone for an administrator, else the people below them."""
    stmt = select(User)
    if not viewer.is_admin:
        stmt = stmt.where(User.id.in_(subordinate_ids(db, viewer)))
    users = list(db.scalars(stmt))
    f = Facts(teams=sorted({u.team for u in users if u.team}, key=str.lower))
    f.people = {u.id: u for u in users if not team or u.team == team}
    managers = set(db.scalars(select(User.manager_id).where(User.manager_id.is_not(None)).distinct()))
    f.sn_people = {i for i, u in f.people.items() if u.is_expert or u.is_management or i in managers}
    if not f.people:
        return f
    statuses = STATUS_SETS.get(status, STATUS_SETS["all"])
    _load_oncall(db, f, statuses)
    _load_changes(db, f)
    _load_overtime(db, f, statuses)
    return f


def _load_oncall(db: Session, f: Facts, statuses) -> None:
    rows = db.execute(select(OnCallDay, Sheet.user_id).join(Sheet).where(
        Sheet.user_id.in_(f.people), Sheet.kind == KIND_ONCALL, Sheet.status.in_(statuses))
        .order_by(Sheet.user_id, OnCallDay.date))
    previous: Tuple[int, Optional[dt.date]] = (0, None)
    for d, uid in rows:
        item = Item(uid, d.date, d.incident_ref, d.comment, is_vulnerability(d.comment, d.incident_ref),
                    weekend_days=_weekend([d.date]))
        f.oncall_days.append(item)
        if d.intervention and not is_check(d.comment):
            f.oncall_called.append(item)
        if previous != (uid, d.date - dt.timedelta(days=1)):
            f.oncall_sessions.append(item)
        previous = (uid, d.date)


def _load_overtime(db: Session, f: Facts, statuses) -> None:
    rows = db.execute(select(OvertimeEntry, Sheet.user_id).join(Sheet).where(
        Sheet.user_id.in_(f.people), Sheet.kind == KIND_OVERTIME, Sheet.status.in_(statuses))
        .order_by(Sheet.user_id, OvertimeEntry.date, OvertimeEntry.start_minute))
    vulnerable = {c.number.strip().upper() for c in f.changes + f.in_hours if c.vuln and c.number.strip()}
    open_end = None          # (uid, date, ref, description) of an entry running to midnight
    for e, uid in rows:
        if is_check(e.description):
            open_end = None
            continue
        vuln = is_vulnerability(e.description, e.incident_ref) or e.incident_ref.strip().upper() in vulnerable
        key = (uid, e.incident_ref, e.description)
        if e.start_minute == 0 and open_end == (e.date - dt.timedelta(days=1), key):
            first = f.overtime[-1]
            first.hours += float(e.hours)
            first.weekend_days = _weekend(first.weekend_days + (e.date,))
        else:
            f.overtime.append(Item(uid, e.date, e.incident_ref, e.description, vuln, float(e.hours), _weekend([e.date])))
        open_end = (e.date, key) if e.end_minute == 1440 else None
    claimed = {(o.uid, o.number.strip().upper()) for o in f.overtime if o.number.strip()}
    f.in_hours = [c for c in f.in_hours if (c.uid, c.number.upper()) not in claimed]


def row_key(person: str, start: dt.datetime, end: dt.datetime, number: str = "") -> tuple:
    return " ".join(person.lower().split()), start, end, number.strip().upper()


def current_rows(rows: List[OohIntervention], who: Callable[[str], object]) -> List[Tuple[OohIntervention, str]]:
    """[(row, change number)] without the superseded copies that overlapping or repeated exports leave behind.

    - A change number is described by the most recently imported dataset that has it: rows of that number in older
      datasets are ignored, so a rescheduled or reassigned change is not counted at both its old and new place.
    - A row without a number takes the number of an identical row (person, start, end) that has one. `who` names the person behind a spelling ("bob", "Bob Test")."""
    latest: Dict[str, int] = {}
    numbers: Dict[tuple, str] = {}
    for r in rows:
        number = r.number.strip().upper()
        if number:
            latest[number] = max(latest.get(number, 0), r.dataset_id)
            numbers[(who(r.person), r.start, r.end)] = number
    out = []
    for r in rows:
        number = r.number.strip().upper() or numbers.get((who(r.person), r.start, r.end), "")
        # a copy without a number that is older than the latest description of its change is superseded too
        if number and r.dataset_id < latest[number]:
            continue
        out.append((r, number))
    return out


def _load_changes(db: Session, f: Facts) -> None:
    rows = list(db.scalars(select(OohIntervention).order_by(OohIntervention.start, OohIntervention.id)))
    if not rows:
        return
    index, known = user_index(db), {}
    holidays = holiday_set(db, min(r.start for r in rows).date(), max(r.end for r in rows).date())
    start_h, end_h = business_hours(db)
    changes: Dict[tuple, Item] = {}
    inside: Dict[tuple, Item] = {}

    def who(name: str):
        if name not in known:
            user, _reason = _find(index, name)
            known[name] = user.id if user else name
        return known[name]

    for r, number in current_rows(rows, who):
        uid = who(r.person)
        if uid not in f.people or is_check(r.description):
            continue
        outside = ooh.out_of_hours(r.start, r.end, holidays, start_h, end_h)
        # one change = one intervention per person, however many rows or datasets carry it
        key = (uid, number or (r.start, r.end))
        found = changes if outside else inside
        item = found.get(key)
        if item is None:
            item = found[key] = Item(uid, outside[0][0] if outside else r.start.date(), number, r.description)
        item.vuln = item.vuln or is_vulnerability(r.description, r.details)
        item.weekend_days = _weekend(item.weekend_days + tuple(d for d, _h in outside))
    f.changes = list(changes.values())
    f.in_hours = [item for key, item in inside.items() if key not in changes]


def unmatched_names(db: Session) -> List[str]:
    """"Assigned to" values of the stored ServiceNow data that match no single user."""
    index = user_index(db)
    names = db.scalars(select(OohIntervention.person).distinct())
    return sorted((n for n in names if _find(index, n)[0] is None), key=str.lower)


# ---------------------------------------------------------------- periods
@dataclass(frozen=True)
class Period:
    start: dt.date
    end: dt.date            # inclusive
    label: str
    in_progress: bool = False
    base: str = ""          # label without "... To Date"

    def has(self, d: dt.date) -> bool:
        return self.start <= d <= self.end


def _year_earlier(d: dt.date) -> dt.date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:                                   # 29 February
        return d.replace(year=d.year - 1, day=28)


def _span(year: int, first_month: int, months: int, label: str) -> Period:
    start = dt.date(year, first_month, 1)
    last = first_month - 1 + months
    end = dt.date(year + last // 12, last % 12 + 1, 1) - dt.timedelta(days=1)
    return Period(start, end, label)


PARTS = ([("y", "Whole Year")] + [(f"q{q}", f"Q{q}") for q in range(1, 5)]
         + [(f"m{m}", MONTHS[m - 1]) for m in range(1, 13)])


def periods(year: int, part: str, today: dt.date) -> Tuple[Period, Period]:
    """(selected period, same period one year earlier). A running period stops today, and so does its comparison."""
    if part.startswith("q") and part in dict(PARTS):
        q = int(part[1:])
        cur = _span(year, 3 * q - 2, 3, f"Q{q} {year}")
        prev = _span(year - 1, 3 * q - 2, 3, f"Q{q} {year - 1}")
    elif part.startswith("m") and part in dict(PARTS):
        m = int(part[1:])
        cur = _span(year, m, 1, f"{MONTHS[m - 1]} {year}")
        prev = _span(year - 1, m, 1, f"{MONTHS[m - 1]} {year - 1}")
    else:
        cur, prev = _span(year, 1, 12, str(year)), _span(year - 1, 1, 12, str(year - 1))
    if cur.start <= today < cur.end:
        span = {"q": "Quarter", "m": "Month"}.get(part[:1], "Year") + " To Date"
        cur = Period(cur.start, today, f"{cur.label} {span}", True, cur.label)
        prev = Period(prev.start, _year_earlier(today), f"{prev.label} {span}", False, prev.label)
    return cur, prev


def _bucket(year: int, part: str, today: dt.date) -> Tuple[Period, Period]:
    cur, prev = periods(year, part, today)
    short = cur.base or cur.label
    if part.startswith("m"):
        short = f"{short[:3]} {short[-2:]}"
    return Period(cur.start, cur.end, short, cur.in_progress), prev


def months(year: int, part: str, today: dt.date) -> List[Tuple[Period, Period]]:
    """The months of the selected period that have started, each with the same month a year earlier."""
    cur, _prev = periods(year, part, today)
    return [_bucket(year, f"m{m}", today) for m in range(cur.start.month, cur.end.month + 1)
            if dt.date(year, m, 1) <= today]


def buckets(gran: str, year: int, today: dt.date, first: Optional[dt.date], part: str = "y") -> List[Tuple[Period, Period]]:
    """Trend buckets, each with its year-earlier twin.

    Whole year: the last 12 months or 8 quarters ending with `year`, or the years themselves. A selected quarter or month
    limits the trend to it: its months, the period itself, or (by year) the same period of each year."""
    last_month = today.month if year >= today.year else 12
    years = list(range(min(max(first.year if first else year, year - 4), year), year + 1))
    if gran == "year":
        return [_bucket(y, part, today) for y in years]
    if part != "y":
        return months(year, part, today) if gran == "month" else [_bucket(year, part, today)]
    if gran == "quarter":
        q = year * 4 + (last_month - 1) // 3
        return [_bucket(i // 4, f"q{i % 4 + 1}", today) for i in range(q - 7, q + 1)]
    m = year * 12 + last_month - 1
    return [_bucket(i // 12, f"m{i % 12 + 1}", today) for i in range(m - 11, m + 1)]


# ---------------------------------------------------------------- figures
@dataclass
class Change:
    """Growth or drop against a reference. More out-of-hours work is "up" (shown red), less is "down" (green)."""
    direction: str          # "up" | "down" | "same" | "none"
    text: str


def change(current: float, previous: float) -> Change:
    if not current and not previous:
        return Change("none", "–")
    if not previous:
        return Change("up", "new")
    if abs(current - previous) < 1e-9:
        return Change("same", "0%")
    pct = (current - previous) / previous * 100
    return Change("up" if pct > 0 else "down", f"{pct:+.0f}%")


METRICS = (   # code, title, unit, column of the page, source, counted in hours
    ("oncall", "On-call - Total Count", "", "oncall", lambda f: f.oncall_sessions, False),
    ("ot", "Overtime - Total Interventions", "", "overtime", lambda f: f.interventions, False),
    ("ot_hours", "Overtime - Total Hours Spent", "h", "overtime", lambda f: f.overtime, True),
)


def totals(items: List[Item], period: Period, by_hours: bool = False, key=lambda i: i.uid) -> Dict:
    out: Dict = defaultdict(float)
    for i in items:
        if period.has(i.date):
            out[key(i)] += i.hours if by_hours else 1
    return out


def statistics(f: Facts, cur: Period, prev: Period) -> List[dict]:
    """One block per metric: grand total, per team and per person, each as (name, current, year earlier).
    `person_teams` names the team of each row of `people`."""
    out = []
    for code, title, unit, column, source, by_hours in METRICS:
        items = source(f)
        now, before = totals(items, cur, by_hours), totals(items, prev, by_hours)
        people = [(f.people[u].full_name, f.team(u), now.get(u, 0), before.get(u, 0)) for u in set(now) | set(before)]
        people.sort(key=lambda r: (-r[2], -r[3], r[0].lower()))
        teams: Dict[str, list] = defaultdict(lambda: [0, 0])
        for _name, t, a, b in people:
            teams[t][0] += a
            teams[t][1] += b
        out.append({"code": code, "title": title, "unit": unit, "column": column,
                    "person_teams": [t for _n, t, _a, _b in people], "total": sum(now.values()), "before": sum(before.values()),
                    "people": [(n, a, b) for n, _t, a, b in people],
                    "teams": sorted(((t, a, b) for t, (a, b) in teams.items()), key=lambda r: (-r[1], -r[2], r[0].lower()))})
    return out


def trend(items: List[Item], spans: List[Tuple[Period, Period]], by_hours: bool, first: Optional[dt.date]) -> List[dict]:
    """Value per bucket, its change against the previous bucket and against the same period a year earlier."""
    def value(p: Period) -> float:
        return sum(totals(items, p, by_hours).values())

    rows, last = [], None
    for cur, prev in spans:
        now = value(cur)
        before = value(prev) if first and prev.end >= first else None
        row = {"label": cur.label, "value": now, "year_earlier": before, "in_progress": cur.in_progress,
               "step": None, "yoy": None}
        # a running bucket is not comparable with a complete one
        if last is not None and not cur.in_progress:
            row["step"] = change(now, last)
        if before is not None:
            row["yoy"] = change(now, before)
        rows.append(row)
        last = now
    return rows


def full_period(year: int, part: str) -> Period:
    """The selected period in full, not cut at today."""
    if part.startswith("q") and part in dict(PARTS):
        return _span(year, 3 * int(part[1:]) - 2, 3, "")
    if part.startswith("m") and part in dict(PARTS):
        return _span(year, int(part[1:]), 1, "")
    return _span(year, 1, 12, "")


def weekend_map(items: List[Item], period: Period, today: dt.date) -> List[dict]:
    """One entry per weekend (named by its Saturday) of the period: who worked on the Saturday and on the Sunday."""
    people: Dict[dt.date, set] = defaultdict(set)
    for i in items:
        for d in i.weekend_days:
            people[d].add(i.uid)
    first = period.start + dt.timedelta(days=(5 - period.start.weekday()) % 7)
    out, day = [], first
    while day <= period.end:
        out.append({"saturday": day, "sat": people.get(day, set()), "sun": people.get(day + dt.timedelta(days=1), set()),
                    "future": day > today})
        day += dt.timedelta(days=7)
    return out


def weekends(items: List[Item], period: Period, key=lambda uid: uid) -> Dict:
    """{key: number of (person, weekend) pairs}. A weekend is named by its Saturday."""
    seen: Dict = defaultdict(set)
    for i in items:
        for d in i.weekend_days:
            saturday = d - dt.timedelta(days=d.weekday() - 5)
            if period.has(d):
                seen[key(i.uid)].add((i.uid, saturday))
    return {k: len(v) for k, v in seen.items()}


def worked(f: Facts) -> List[Item]:
    return f.overtime + f.changes + f.oncall_called
