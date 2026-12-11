from sqlalchemy import select

from timelog.models import AuditLog, OnCallDay


def _switch(admin, on, message=""):
    data = {"message": message}
    if on:
        data["enabled"] = "1"
    assert admin.post("/admin/settings/maintenance", data).status_code == 303


def test_maintenance_makes_timelog_read_only_except_for_admins(browser, users, db):
    admin, alice = browser("admin"), browser("alice")
    _switch(admin, True, "Back at 08:00.")

    page = alice.get("/oncall/2026/3")
    assert page.status_code == 200
    assert "Maintenance in progress" in page.text and "Back at 08:00." in page.text
    assert 'value="submit"' not in page.text
    assert 'id="ot-grid"' not in alice.get("/overtime/2026/3").text
    assert "Maintenance in progress" in browser().get("/login").text

    r = alice.post("/oncall/2026/3", {"oc_2026-03-02": "1"}, headers={"referer": "http://testserver/oncall/2026/3"})
    assert r.status_code == 303 and r.headers["location"] == "/oncall/2026/3"
    assert "nothing was saved" in alice.get("/").text
    assert not list(db.scalars(select(OnCallDay)))
    assert alice.post("/preferences/theme", {"theme": "dark"}).status_code == 303
    assert browser("manager")  # signing in still works

    # Only administrators can switch it off.
    alice.post("/admin/settings/maintenance", {})
    assert "Maintenance in progress" in alice.get("/").text
    assert admin.post("/oncall/2026/3", {"oc_2026-03-02": "1"}).status_code == 303
    assert len(list(db.scalars(select(OnCallDay)))) == 1

    _switch(admin, False)
    assert "Maintenance in progress" not in alice.get("/").text
    alice.post("/oncall/2026/3", {"oc_2026-03-03": "1"})
    assert len(list(db.scalars(select(OnCallDay)))) == 2
    assert db.scalar(select(AuditLog).where(AuditLog.action == "maintenance_update"))
