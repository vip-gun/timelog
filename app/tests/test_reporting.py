import datetime as dt
import io
import re
import zipfile
from decimal import Decimal

from openpyxl import Workbook

from timelog import reporting as rep
from timelog import reporting_charts as charts
from timelog.models import OnCallDay, OohDataset, OohIntervention, OvertimeEntry, Sheet
from timelog.ooh_report import parse_file


def _ot(day, start, end, ref="", text=""):
    return OvertimeEntry(date=day, start_minute=start, end_minute=end, hours=Decimal(end - start) / 60,
                         night_hours=Decimal(0), day_type="W", incident_ref=ref, description=text)


def _sheet(user, kind, status="approved", year=2026, month=3):
    return Sheet(user_id=user.id, kind=kind, year=year, month=month, seq=1, status=status)


def _dataset(db, rows):
    ds = OohDataset(name="x")
    ds.interventions = [OohIntervention(number=n, person=p, description=t, details="", start=dt.datetime.fromisoformat(s),
                                        end=dt.datetime.fromisoformat(e)) for n, p, t, s, e in rows]
    db.add(ds)
    db.commit()


def _seed(db, users):
    ot = _sheet(users["alice"], "overtime")
    ot.overtime_entries += [
        _ot(dt.date(2026, 3, 6), 1320, 1440, "CHG1", "patching"),     # Friday night, continued on Saturday:
        _ot(dt.date(2026, 3, 7), 0, 60, "CHG1", "patching"),          # one session
        _ot(dt.date(2026, 3, 10), 1200, 1260, "CHG9", "Fix vulnerabilities"),
    ]
    last_year = _sheet(users["alice"], "overtime", year=2025)
    last_year.overtime_entries.append(_ot(dt.date(2025, 3, 3), 1200, 1260))
    oc = _sheet(users["bob"], "oncall", "submitted")
    oc.oncall_days += [OnCallDay(date=dt.date(2026, 3, d), intervention=False, day_type="W", rate=Decimal(45),
                                 amount=Decimal(45)) for d in (9, 10, 11, 20)]
    draft = _sheet(users["carol"], "overtime", "draft")
    draft.overtime_entries.append(_ot(dt.date(2026, 3, 8), 600, 660))
    db.add_all([ot, last_year, oc, draft])
    db.commit()


MARCH, MARCH_25 = rep.periods(2026, "m3", dt.date(2026, 12, 1))


def _blocks(db, viewer):
    return {b["code"]: b for b in rep.statistics(rep.load(db, viewer), MARCH, MARCH_25)}


def test_sessions_hours_and_year_on_year(db, users):
    _seed(db, users)
    b = _blocks(db, users["manager"])
    assert b["ot"]["total"] == 2 and b["ot"]["before"] == 1
    assert b["ot_hours"]["total"] == 4 and b["ot_hours"]["teams"] == [("Production", 4.0, 1.0)]
    assert b["oncall"]["total"] == 2
    assert [(c["column"], c["title"]) for c in b.values()][0] == ("oncall", "On-call - Total Count")


def test_duplicate_servicenow_rows_never_add_up(db, users):
    row = ("CHG1", "Bob Test", "Patch", "2026-03-07 10:00:00", "2026-03-07 12:00:00")
    _dataset(db, [row, row, ("", "bob", "Patch", "2026-03-07 10:00:00", "2026-03-07 12:00:00")])
    _dataset(db, [row])                                                    # the same export again
    b = _blocks(db, users["manager"])
    assert b["ot"]["total"] == 1
    # rescheduled in a later export: still one intervention
    _dataset(db, [("chg1", "Bob Test", "Patch", "2026-03-14 10:00:00", "2026-03-14 11:00:00")])
    b = _blocks(db, users["manager"])
    assert b["ot"]["total"] == 1


def test_import_reports_duplicates(browser, db, users):
    from test_ooh_report import ROWS, _save
    admin = browser("admin")
    _save(admin, ROWS * 2)
    assert "1 duplicate row(s) in the file ignored" in admin.get("/admin/servicenow").text
    _save(admin, ROWS, "again")
    assert "every row is already stored" in admin.get("/admin/servicenow").text
    assert db.query(OohDataset).count() == 1 and db.query(OohIntervention).count() == 1


def test_one_source_per_person_weekends_and_vulnerability(db, users):
    _seed(db, users)
    _dataset(db, [("CHG9", "Alice Test", "CVE-2026-1 remediation", "2026-03-14 10:00:00", "2026-03-14 11:00:00"),
                  ("CHG2", "Bob Test", "Patch (cve-2026-2)", "2026-03-14 10:00:00", "2026-03-14 11:00:00"),
                  ("CHG3", "Bob Test", "Switch swap", "2026-03-04 10:00:00", "2026-03-04 11:00:00")])    # in hours
    f = rep.load(db, users["manager"])
    items = [i for i in f.interventions if MARCH.has(i.date)]
    assert len(items) == 3                       # Alice (Officer) from overtime only, Bob (Expert) from ServiceNow only
    assert sorted(i.number for i in items if i.vuln) == ["CHG2", "CHG9"]
    assert rep.weekends(rep.worked(f), MARCH) == {users["alice"].id: 2, users["bob"].id: 1}
    assert rep.is_vulnerability("Vulnerability scan") and not rep.is_vulnerability("service restart")


def test_vulnerabilities_tackled_in_business_hours(browser, db, users):
    _seed(db, users)
    _dataset(db, [("CHG7", "Bob Test", "CVE fix in the day", "2026-03-04 10:00:00", "2026-03-04 11:00:00"),
                  ("CHG8", "Bob Test", "Switch swap", "2026-03-05 10:00:00", "2026-03-05 11:00:00"),
                  ("CHG9", "Alice Test", "CVE fix", "2026-03-10 10:00:00", "2026-03-10 11:00:00")])   # also her overtime
    f = rep.load(db, users["manager"])
    assert [c.number for c in f.in_hours if c.vuln] == ["CHG7"]
    assert [i.number for i in f.interventions if i.vuln] == ["CHG9"]
    page = browser("manager").get("/reporting/trends?tab=vulnerability&year=2026&part=m3").text
    assert "Distribution Over Working Period" in page and "CHG7" in page and "CHG9" in page and "All Interventions" not in page and "Split Over Time" not in page
    csv = browser("manager").get("/reporting/vulnerability.csv?year=2026&part=m3").text
    assert "CVE fix in the day,Business Hours" in csv


def test_weekend_calendar(db, users):
    _seed(db, users)
    f = rep.load(db, users["manager"])
    weekends = rep.weekend_map(rep.worked(f), rep.full_period(2026, "m3"), dt.date(2026, 12, 12))
    assert [w["saturday"].day for w in weekends] == [7, 14, 21, 28]
    assert weekends[0]["sat"] == {users["alice"].id} and not weekends[0]["sun"] and not weekends[1]["sat"]
    assert not any(w["future"] for w in weekends)
    assert len(rep.weekend_map([], rep.full_period(2026, "y"), dt.date(2026, 3, 1))) == 52
    page = browser_page = None


def test_axis_follows_the_data():
    assert charts.axis(11) == (15.0, 5.0) and charts.axis(3) == (3.0, 1.0) and charts.axis(0) == (1.0, 1.0)
    assert charts.axis(23) == (25.0, 5.0) and charts.axis(130) == (150.0, 50.0)


def test_periods_and_growth():
    cur, prev = rep.periods(2026, "y", dt.date(2026, 3, 15))
    assert cur.end == dt.date(2026, 3, 15) and prev.end == dt.date(2025, 3, 15) and cur.in_progress
    assert (cur.label, prev.label) == ("2026 Year To Date", "2025 Year To Date")
    assert [p.label for p, _ in rep.buckets("month", 2026, dt.date(2026, 3, 15), None)][-2:] == ["Feb 26", "Mar 26"]
    assert len(rep.buckets("quarter", 2026, dt.date(2026, 3, 15), None)) == 8
    assert rep.change(3, 2).direction == "up" and rep.change(1, 2).text == "-50%" and rep.change(1, 0).text == "new"


def test_trend_steps_follow_the_period():
    today = dt.date(2026, 5, 20)
    labels = lambda gran, part: [p.label for p, _ in rep.buckets(gran, 2026, today, dt.date(2025, 1, 1), part)]
    assert labels("month", "q2") == ["Apr 26", "May 26"]
    assert labels("quarter", "q1") == ["Q1 2026"] and labels("year", "q1") == ["Q1 2025", "Q1 2026"]
    assert len(labels("month", "y")) == 12


def test_pages_scope_and_csv(browser, db, users):
    _seed(db, users)
    _dataset(db, [("=CHG2", "Bob Test", "CVE fix", "2026-03-14 10:00:00", "2026-03-14 11:00:00")])
    mgr = browser("manager")
    q = "year=2026&part=m3"
    stats = mgr.get(f"/reporting/statistics?{q}").text
    assert "Alice Test" in stats and "style=" not in stats
    for label in ("Statistics", "Interventions", "Weekends Worked", "Vulnerability Management"):
        assert f">{label}</a>" in stats
    weekends = mgr.get(f"/reporting/trends?tab=weekends&{q}").text
    assert "Weekends Worked Per Month" in weekends and 'name="part"' in weekends and "<path" in weekends
    for tab in ("interventions", "weekends", "vulnerability"):
        for gran in ("month", "quarter", "year"):
            page = mgr.get(f"/reporting/trends?tab={tab}&gran={gran}&{q}")
            assert page.status_code == 200 and "style=" not in page.text
    csv = mgr.get(f"/reporting/vulnerability.csv?{q}")
    assert "CHG9" in csv.text and "'=CHG2" in csv.text and "attachment" in csv.headers["content-disposition"]
    assert browser("alice").get("/reporting/vulnerability.csv").status_code == 404
    assert browser("alice").get("/reporting/trends").status_code == 404
    # a manager sees only the people below them
    assert "Alice Test" not in browser("bob").get("/").text
    assert mgr.get("/team", follow_redirects=False).headers["location"] == "/reporting/statistics"
    assert mgr.get("/analysis", follow_redirects=False).headers["location"] == "/reporting/trends"
    team = mgr.get("/approvals?year=2026&month=3").text
    assert "Team Sheets, March 2026" in team and "Carol Test" in team


def test_workbook_declaring_a_wrong_size_is_read_in_full():
    """Some exports state that the sheet is only A1 although it holds a whole table."""
    wb = Workbook()
    wb.active.append(["Number", "State", "Short description", "Type", "Planned start date", "Planned end date",
                      "Assigned to"])
    wb.active.append(["CHG001", "Closed", "Fix", "Normal", "2026-12-10 18:00:00", "2026-12-10 19:00:00",
                      "Alice Example"])
    saved, patched = io.BytesIO(), io.BytesIO()
    wb.save(saved)
    with zipfile.ZipFile(saved) as source, zipfile.ZipFile(patched, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content = re.sub(rb'<dimension ref="[^"]+"\s*/>', b'<dimension ref="A1"/>', content)
            target.writestr(name, content)

    parsed = parse_file(patched.getvalue(), "change_request.xlsx")

    assert [(i.number, i.person) for i in parsed.items] == [("CHG001", "Alice Example")]


def test_reporting_headers_and_labels_start_with_a_capital(browser, db, users):
    """House rule: the first letter of every word of a header, title or label is capitalised."""
    _seed(db, users)
    _dataset(db, [("CHG7", "Bob Test", "CVE fix in the day", "2026-03-04 10:00:00", "2026-03-04 11:00:00")])
    mgr = browser("manager")
    urls = ["/reporting/statistics"] + [f"/reporting/trends?tab={t}&gran={g}" for t in ("interventions", "weekends", "vulnerability")
                                       for g in ("month", "year")]
    pattern = re.compile(r"<(h1|h2|h3|th|label|summary|option|a class=\"active\"|span class=\"(?:label|tag)\")[^>]*>([^<]+)|"
                         r"<text class=\"axis (?:name|total|small|title)[^>]*>([^<]+)|<li><span class=\"swatch[^>]*></span>([^<]+)")
    bad = set()
    for url in urls:
        page = mgr.get(f"{url}{'&' if '?' in url else '?'}year=2026&part=m3").text
        for m in pattern.finditer(page):
            text = next(g for g in m.groups()[1:] if g)
            for word in text.split():
                word = word.lstrip("(\"'")
                if word[:1].isalpha() and word[0].islower():
                    bad.add(f"{word!r} in {text.strip()!r}")
    assert not bad, sorted(bad)


def test_clean_oncall_weekend_is_not_a_weekend_worked():
    sat, sun = dt.date(2026, 3, 7), dt.date(2026, 3, 8)
    f = rep.Facts()
    quiet = rep.Item(1, sat, weekend_days=(sat,))
    called = rep.Item(2, sun, weekend_days=(sun,))
    f.oncall_days += [quiet, rep.Item(1, sun, weekend_days=(sun,)), called]
    f.oncall_called.append(called)                      # only person 2 had an intervention
    period = rep.Period(dt.date(2026, 1, 1), dt.date(2026, 12, 31), "2026")
    assert rep.weekends(rep.worked(f), period) == {2: 1}
    assert rep.weekends(f.oncall_days, period) == {1: 1, 2: 1}     # the on-call list alone would have counted person 1


def test_is_check_matches_only_a_bare_check_label():
    for text in ("check", "Checks", " CHECKS. ", "check-"):
        assert rep.is_check(text)
    for text in ("", "Health checks after the incident", "checkout", "recheck", "Check the batch job"):
        assert not rep.is_check(text)


def test_entries_labelled_check_are_left_out_of_reporting(db, users):
    ot = _sheet(users["alice"], "overtime")
    ot.overtime_entries += [_ot(dt.date(2026, 3, 7), 600, 660, "", "Checks"), _ot(dt.date(2026, 3, 10), 1200, 1260, "", "patching")]
    oc = _sheet(users["bob"], "oncall")
    oc.oncall_days += [OnCallDay(date=dt.date(2026, 3, 14), intervention=True, comment="check", day_type="Sat", rate=Decimal(70), amount=Decimal(140)),
                       OnCallDay(date=dt.date(2026, 3, 15), intervention=True, comment="restart", day_type="Sun", rate=Decimal(70), amount=Decimal(140))]
    db.add_all([ot, oc])
    db.commit()
    f = rep.load(db, users["manager"])
    assert [i.title for i in f.overtime] == ["patching"]                    # the Saturday "Checks" entry is not counted
    assert [i.title for i in f.oncall_called] == ["restart"]
    assert len(f.oncall_days) == 2                                          # the bookings themselves stay


def test_year_comparison_is_labelled_with_the_periods(browser, db, users):
    _seed(db, users)
    for url in ("/reporting/statistics?year=2026&part=q1", "/reporting/trends?tab=interventions&year=2026&part=q1",
                "/reporting/trends?tab=weekends&year=2026&part=q1"):
        page = browser("manager").get(url).text
        assert "Q1 2025" in page and "Q1 2026" in page
        assert "Same Period A Year Earlier" not in page and "A Year Earlier" not in page

