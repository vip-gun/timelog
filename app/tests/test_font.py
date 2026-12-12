from timelog.models import AuditLog


def test_font_defaults_to_system_and_admin_can_choose(browser, db, users):
    admin = browser("admin")
    assert 'data-font="system"' in admin.get("/").text
    page = admin.get("/admin/settings").text
    assert "<h2>Font</h2>" in page and 'value="inter"' in page and "Source Sans 3" in page
    r = admin.post("/admin/settings/font", {"font": "inter"})
    assert r.status_code == 303
    assert 'data-font="inter"' in admin.get("/").text
    assert 'data-font="inter"' in browser().get("/login").text          # everybody, also before sign-in
    assert db.query(AuditLog).filter_by(action="font_update").count() == 1


def test_unknown_font_is_refused_and_non_admin_cannot_set(browser, db, users):
    admin = browser("admin")
    admin.post("/admin/settings/font", {"font": "comic-sans"})
    assert 'data-font="system"' in admin.get("/").text
    assert browser("alice").post("/admin/settings/font", {"font": "inter"}).status_code in (303, 403, 404)
    assert 'data-font="system"' in admin.get("/").text


def test_font_files_are_served(browser, users):
    for name in ("inter-var", "source-sans-3-var", "open-sans-var"):
        r = browser().get(f"/static/fonts/{name}.woff2")
        assert r.status_code == 200 and r.content[:4] == b"wOF2"
