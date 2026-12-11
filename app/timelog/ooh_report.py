"""ServiceNow change export: reading the file and finding the time worked outside business hours.

Header names are matched ignoring case and every space, underscore, hyphen, dot or colon ("Short description",
"SHORT_DESCRIPTION", "shortDescription"). Dates are ``YYYY-MM-DD hh:mm:ss`` text or real Excel datetimes.

Counting rules (same day types as CLAUDE.md §1.1, holiday wins over weekend):
- business day (W): only the hours **outside** ``biz_start``-``biz_end`` count;
- Saturday, Sunday, legal holiday: every hour counts.
"""
import csv
import datetime as dt
import io
import re
import zipfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .config import upload_max_mb
from .models import HOLIDAY, SATURDAY, SUNDAY, WEEKDAY

MAX_ROWS = 50000
REQUIRED = {   # key -> accepted header names; the first one is the name shown in messages
    "description": ("Short description", "Title", "Summary", "Change title", "Description"),
    "person": ("Assigned to", "Assignee", "Assigned to name", "Assigned user"),
    "start": ("Planned start date", "Planned start", "Planned start date time", "Planned start time", "Start date", "Start"),
    "end": ("Planned end date", "Planned end", "Planned end date time", "Planned end time", "End date", "End"),
}
OPTIONAL = {
    "number": ("Number", "Change request number", "Change request", "Change number", "Change", "Change ID", "Ticket number"),
    "details": ("Description", "Long description", "Details", "Change description"),
}
MAX_DETAILS = 4000


class OohError(Exception):
    pass


def max_bytes() -> int:
    """Largest accepted file (`UPLOAD_MAX_MB`, default 25 MB)."""
    return upload_max_mb() * 1024 * 1024


@dataclass
class Intervention:
    row: int
    person: str
    description: str
    start: dt.datetime
    end: dt.datetime
    number: str = ""          # ServiceNow change request number (optional column "Number")
    details: str = ""         # long description (optional column "Description")


@dataclass
class Skipped:
    row: int
    reason: str


@dataclass
class Parsed:
    items: List[Intervention] = field(default_factory=list)
    skipped: List[Skipped] = field(default_factory=list)
    rows: int = 0


# ---------------------------------------------------------------- reading
def _norm(h) -> str:
    return re.sub(r"[^0-9a-z]+", "", str(h or "").lower())


def _map_header(header: List) -> Dict[str, int]:
    names: Dict[str, int] = {}
    for i, h in enumerate(header):
        names.setdefault(_norm(h), i)
    out: Dict[str, int] = {}
    for key, aliases in {**REQUIRED, **OPTIONAL}.items():
        for alias in aliases:
            i = names.get(_norm(alias))
            if i is not None and i not in out.values():   # one column serves one purpose
                out[key] = i
                break
    missing = [REQUIRED[k][0] for k in REQUIRED if k not in out]
    if missing:
        found = ", ".join(str(h).strip()[:40] for h in header[:12] if str(h or "").strip())
        raise OohError("Missing column(s): " + ", ".join(missing) + ". Expected Short description, Assigned to, "
                       "Planned start date, Planned end date in the first row. Found: " + (found or "nothing") + ".")
    return out


def _as_datetime(v) -> Optional[dt.datetime]:
    if isinstance(v, dt.datetime):
        return v.replace(microsecond=0, tzinfo=None)
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    s = str(v or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _rows_from_file(data: bytes, filename: str) -> List[List]:
    if len(data) > max_bytes():
        raise OohError(f"File too large (max {max_bytes() // (1024 * 1024)} MB).")
    if not data:
        raise OohError("The file is empty.")
    if data[:2] == b"PK":                       # .xlsx is a zip container
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
            raise OohError("The file is not a readable .xlsx workbook.") from exc
        try:
            ws = wb.worksheets[0]
            ws.reset_dimensions()               # some exports declare a wrong sheet size (e.g. only A1): read every cell
            rows = []
            for r in ws.iter_rows(values_only=True):
                rows.append(list(r))
                if len(rows) > MAX_ROWS + 1:
                    raise OohError(f"Too many rows (max {MAX_ROWS}).")
            return rows
        finally:
            wb.close()
    if filename.lower().endswith(".xls"):
        raise OohError("Old .xls files are not supported: save the export as .xlsx or .csv.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if len(rows) > MAX_ROWS + 1:
        raise OohError(f"Too many rows (max {MAX_ROWS}).")
    return rows


def parse_file(data: bytes, filename: str = "") -> Parsed:
    rows = _rows_from_file(data, filename)
    header_at = next((i for i, r in enumerate(rows) if any(_norm(c) for c in r)), None)
    if header_at is None:
        raise OohError("The file has no data.")
    cols = _map_header(rows[header_at])
    parsed = Parsed()
    for n, r in enumerate(rows[header_at + 1:], start=header_at + 2):
        if not any(str(c or "").strip() for c in r):
            continue
        parsed.rows += 1

        def cell(key):
            i = cols.get(key)
            return r[i] if i is not None and i < len(r) else None

        person = str(cell("person") or "").strip()
        start, end = _as_datetime(cell("start")), _as_datetime(cell("end"))
        if not person:
            parsed.skipped.append(Skipped(n, "No assignee"))
        elif start is None or end is None:
            parsed.skipped.append(Skipped(n, "Start or end date missing or not YYYY-MM-DD hh:mm:ss"))
        elif end <= start:
            parsed.skipped.append(Skipped(n, "End is not after start"))
        else:
            parsed.items.append(Intervention(n, person, str(cell("description") or "").strip()[:200], start, end,
                                             str(cell("number") or "").strip()[:64],
                                             str(cell("details") or "").strip()[:MAX_DETAILS]))
    if not parsed.items and not parsed.skipped:
        raise OohError("The file has a header but no interventions.")
    return parsed


# ---------------------------------------------------------------- calculation
def _classify(date: dt.date, holidays: Set[dt.date]) -> str:
    if date in holidays:
        return HOLIDAY
    return {5: SATURDAY, 6: SUNDAY}.get(date.weekday(), WEEKDAY)


def _split_day(start: dt.datetime, end: dt.datetime, holidays: Set[dt.date],
               biz_start: int, biz_end: int):
    """Yield (date, type, counted_hours) for each calendar day touched by [start, end)."""
    day = start.date()
    while dt.datetime.combine(day, dt.time()) < end:
        d0 = dt.datetime.combine(day, dt.time())
        d1 = d0 + dt.timedelta(days=1)
        s, e = max(start, d0), min(end, d1)
        t = _classify(day, holidays)
        secs = (e - s).total_seconds()
        if t == WEEKDAY:
            b0, b1 = d0 + dt.timedelta(hours=biz_start), d0 + dt.timedelta(hours=biz_end)
            inside = max(0.0, (min(e, b1) - max(s, b0)).total_seconds())
            secs -= inside
        yield day, t, secs / 3600
        day += dt.timedelta(days=1)


def merge(spans: List[Tuple[dt.datetime, dt.datetime]]) -> List[Tuple[dt.datetime, dt.datetime]]:
    """Merge overlapping/touching spans, so the same hour is never counted twice."""
    out: List[list] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def out_of_hours(start: dt.datetime, end: dt.datetime, holidays: Set[dt.date], biz_start: int,
                 biz_end: int) -> List[Tuple[dt.date, float]]:
    """[(date, hours)] of [start, end) that fall outside business hours."""
    return [(day, h) for day, _type, h in _split_day(start, end, holidays, biz_start, biz_end) if h > 0]
