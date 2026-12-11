import datetime as dt
import io

import pytest
from openpyxl import Workbook

from timelog import ooh_report as ooh

HEADER = ["Number", "Short description", "Assigned to", "Planned start date", "Planned end date"]


def _xlsx(rows, as_text=True, header=HEADER):
    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for desc, who, s, e in rows:
        ws.append(["T1", desc, who, s if as_text else dt.datetime.fromisoformat(s),
                   e if as_text else dt.datetime.fromisoformat(e)])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _hours(start, end, holidays=frozenset()):
    fmt = dt.datetime.fromisoformat
    return ooh.out_of_hours(fmt(start), fmt(end), set(holidays), 9, 18)


def test_business_day_counts_only_outside_working_hours():
    assert _hours("2026-03-04 07:00", "2026-03-04 10:00") == [(dt.date(2026, 3, 4), 2.0)]
    assert _hours("2026-03-04 17:00", "2026-03-04 20:00") == [(dt.date(2026, 3, 4), 2.0)]
    assert _hours("2026-03-04 11:00", "2026-03-04 12:00") == []


def test_weekends_holidays_and_midnight():
    assert _hours("2026-03-07 10:00", "2026-03-07 12:00") == [(dt.date(2026, 3, 7), 2.0)]
    assert _hours("2026-03-09 10:00", "2026-03-09 13:00", {dt.date(2026, 3, 9)}) == [(dt.date(2026, 3, 9), 3.0)]
    assert _hours("2026-03-06 22:00", "2026-03-07 02:00") == [(dt.date(2026, 3, 6), 2.0), (dt.date(2026, 3, 7), 2.0)]


def test_overlapping_spans_are_merged():
    d = dt.datetime
    spans = [(d(2026, 3, 7, 10), d(2026, 3, 7, 12)), (d(2026, 3, 7, 11), d(2026, 3, 7, 13))]
    assert ooh.merge(spans) == [(d(2026, 3, 7, 10), d(2026, 3, 7, 13))]


def test_header_naming_variants_and_long_description():
    header = ["Change Number", "shortDescription", "assigned_to.name", "PlannedStart", "planned-end-date", "Description"]
    data = ("\t".join(header) + "\nCHG1\tTitle\tBob\t2026-03-07 10:00:00\t2026-03-07 11:00:00\tFixes CVE-2026-1\n").encode()
    item = ooh.parse_file(data, "x.csv").items[0]
    assert (item.number, item.description, item.person, item.details) == ("CHG1", "Title", "Bob", "Fixes CVE-2026-1")
    only = b"Number,Description,Assignee,Start date,End date\nC,Text,Bob,2026-03-07 10:00:00,2026-03-07 11:00:00\n"
    item = ooh.parse_file(only, "x.csv").items[0]
    assert item.description == "Text" and item.details == ""            # one column is never used twice


def test_bad_rows_are_skipped_and_reported():
    p = ooh.parse_file(_xlsx([("ok", "Bob", "2026-03-07 10:00:00", "2026-03-07 12:00:00"),
                              ("rev", "Bob", "2026-03-07 12:00:00", "2026-03-07 10:00:00"),
                              ("none", "", "2026-03-07 10:00:00", "2026-03-07 12:00:00"),
                              ("bad", "Bob", "yesterday", "2026-03-07 12:00:00")]), "x.xlsx")
    assert len(p.items) == 1 and len(p.skipped) == 3


def test_csv_and_errors():
    with pytest.raises(ooh.OohError, match="Missing column"):
        ooh.parse_file(b"a,b\n1,2\n", "x.csv")
    with pytest.raises(ooh.OohError):
        ooh.parse_file(b"", "x.csv")
    with pytest.raises(ooh.OohError):
        ooh.parse_file(b"PK\x03\x04garbage", "x.xlsx")


# ---------------------------------------------------------------- Admin > ServiceNow data
BASE = "/admin/servicenow"
ROWS = [("Fix <b>db</b>", "Bob Test", "2026-03-07 10:00:00", "2026-03-07 12:00:00")]


def _save(b, rows=ROWS, name="March export"):
    return b.post(BASE, data={"name": name}, files={"files": ("export.xlsx", _xlsx(rows), "application/octet-stream")})


def test_only_administrators_manage_the_data(browser, users):
    assert browser("manager").get(BASE).status_code == 404
    assert _save(browser("manager")).status_code == 404
    assert browser("admin").get(BASE).status_code == 200


def test_upload_requires_csrf(browser, users):
    r = browser("admin").client.post(BASE, data={"csrf_token": "nope"}, files={"files": ("x.xlsx", _xlsx(ROWS))})
    assert r.status_code == 400


def test_import_edit_and_delete(browser, db, users):
    from timelog.models import AuditLog, OohDataset, OohIntervention
    b = browser("admin")
    assert _save(b).status_code == 303
    page = b.get(BASE).text
    assert "March export" in page and "1 row(s)" in page and "style=" not in page
    ds = db.query(OohDataset).one()
    row, dsid = ds.interventions[0], ds.id
    url = f"{BASE}/datasets/{dsid}"
    assert "&lt;b&gt;db" in b.get(url).text
    edit = {"person": "Bob Renamed", "description": "d", "start": "2026-03-07 10:00:00", "end": "2026-03-07 13:00:00",
            "number": "CHG42"}
    b.post(f"{url}/rows/{row.id}", edit)
    b.post(f"{url}/rows/{row.id}", {"person": "Bob", "start": "bad", "end": "x"})      # refused
    b.post(f"{url}/rows", {"person": "New", "start": "2026-03-14 09:00:00", "end": "2026-03-14 10:00:00"})
    db.expire_all()
    assert db.get(OohIntervention, row.id).person == "Bob Renamed" and db.get(OohIntervention, row.id).number == "CHG42"
    new_id = db.query(OohIntervention).filter_by(person="New").one().id
    b.post(f"{url}/rows/{new_id}/delete")
    b.post(f"{url}/rename", {"name": "Renamed"})
    b.post(f"{url}/delete", {"confirm": "no"})
    db.expire_all()
    assert db.get(OohDataset, dsid).name == "Renamed"
    b.post(f"{url}/delete", {"confirm": "DELETE"})
    db.expire_all()
    assert db.get(OohDataset, dsid) is None and not db.query(OohIntervention).count()
    actions = {a.action for a in db.query(AuditLog)}
    assert {"ooh_save", "ooh_rename", "ooh_row_add", "ooh_row_update", "ooh_row_delete", "ooh_delete"} <= actions


def test_headers_are_not_case_sensitive():
    for header in (["NUMBER", "SHORT DESCRIPTION", "ASSIGNED TO", "PLANNED START DATE", "PLANNED END DATE"],
                   ["number", "short_description", "assigned_to", "planned start date", "Planned  End  Date:"],
                   ["Number", "sHoRt DeScRiPtIoN", "assigned To", "planned START date", "PLANNED end date"]):
        p = ooh.parse_file(_xlsx([("a", "Bob Test", "2026-03-07 10:00:00", "2026-03-07 12:00:00")], header=header), "x.xlsx")
        assert len(p.items) == 1 and p.items[0].number == "T1" and p.items[0].person == "Bob Test"
    csv = "﻿SHORT DESCRIPTION;ASSIGNED TO;PLANNED START DATE;PLANNED END DATE;NUMBER\nx;Bob;2026-03-07 10:00:00;2026-03-07 11:00:00;CHG1\n"
    assert ooh.parse_file(csv.encode("utf-8"), "x.csv").items[0].number == "CHG1"


def test_upload_size_limit_is_configurable(monkeypatch):
    from timelog import history_import
    from timelog.config import upload_max_mb
    monkeypatch.delenv("UPLOAD_MAX_MB", raising=False)
    assert upload_max_mb() == 25 and ooh.max_bytes() == 25 * 1024 * 1024 == history_import.max_bytes()
    with pytest.raises(ooh.OohError, match="too large"):
        ooh.parse_file(b"x" * (ooh.max_bytes() + 1), "x.xlsx")
    monkeypatch.setenv("UPLOAD_MAX_MB", "7")
    assert upload_max_mb() == 7 and ooh.max_bytes() == 7 * 1024 * 1024
    monkeypatch.setenv("UPLOAD_MAX_MB", "5000")
    assert upload_max_mb() == 90                              # capped below nginx's 100 MB request limit
    monkeypatch.setenv("UPLOAD_MAX_MB", "oops")
    assert upload_max_mb() == 25
