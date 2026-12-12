"""House rule: the first letter of every word of a header, title, tab, button or label is capitalised, in the whole app."""
import re

import pytest

from timelog.main import create_app  # noqa: F401  (routes are read from the running app below)

ELEMENT = re.compile(
    r"<(?:h[1-6]|th|label|button|summary|option|legend|caption|dt|"
    r"(?:a|span|div)(?=[^>]*class=\"[^\"]*\b(?:btn|subnav|guide-link|pill|tag|badge|eyebrow|chip|label|admin-link|report-menu)\b))"
    r"[^>]*>([^<{]*)|"
    r"<text class=\"axis (?:name|total|small|title)[^>]*>([^<]+)|<li><span class=\"swatch[^>]*></span>([^<]+)", re.S)
SKIP_ELEMENTS = re.compile(r"<(script|style|pre|code|textarea)\b.*?</\1>", re.S)
DATA = re.compile(r"^\(?[a-z0-9._@-]+\)$|.*[0-9./].*")          # usernames, file names and ids are data, not labels
WORD_OK = {"h", "min", "e.g.", "i.e.", "vs", "etc."}        # units and abbreviations stay as written


NAV = re.compile(r"<nav\b[^>]*>(.*?)</nav>", re.S)


def lowercase_words(html: str) -> set:
    html = SKIP_ELEMENTS.sub("", html)
    bad = set()
    for block in NAV.findall(html):
        for text in re.findall(r">([^<>{]+)(?=<)", block):
            bad |= {f"{w!r} in {' '.join(text.split())[:70]!r}" for w in text.split()
                    if w.lstrip("(")[:1].isalpha() and w.lstrip("(")[0].islower() and w not in WORD_OK and not DATA.match(w)}
    for m in ELEMENT.finditer(html):
        text = next((g for g in m.groups() if g), "")
        for word in text.split():
            word = word.lstrip("(\"'“‘")
            if word[:1].isalpha() and word[0].islower() and word not in WORD_OK and not DATA.match(word):
                bad.add(f"{word!r} in {' '.join(text.split())[:70]!r}")
    return bad


def _paths(app) -> list:
    """Every GET page without a path parameter (read from the OpenAPI description, which resolves nested routers)."""
    out = [path for path, ops in app.openapi()["paths"].items() if "get" in ops and "{" not in path
           and not any(x in path for x in (".csv", ".xlsx", ".png", "/export", "/download", "/healthz", "/logout"))]
    return sorted(out) + ["/oncall/2026/3", "/overtime/2026/3", "/approvals?year=2026&month=3",
                          "/reporting/trends?tab=weekends", "/reporting/trends?tab=vulnerability"]


@pytest.mark.parametrize("who", ["admin", "manager", "alice", "bob"])
def test_every_page_capitalises_headers_and_labels(app, browser, users, who):
    client = browser(who)
    bad, seen = {}, 0
    paths = _paths(app) + [f"/admin/users/{users['alice'].id}/edit", "/admin/docs", "/guide"]
    for path in paths:
        response = client.get(path)
        if response.status_code == 200 and "text/html" in response.headers.get("content-type", ""):
            seen += 1
            found = lowercase_words(response.text)
            if found:
                bad[path] = sorted(found)
    assert not bad, bad
    assert seen >= (20 if who == "admin" else 4), seen       # the crawl really covered the app


def test_login_page_capitalises_labels(browser):
    assert not lowercase_words(browser().get("/login").text)


def test_the_check_catches_a_lowercase_label():
    assert lowercase_words("<h2>Per team</h2><label>Trend by <select></select></label>") == {
        "'team' in 'Per team'", "'by' in 'Trend by'"}


