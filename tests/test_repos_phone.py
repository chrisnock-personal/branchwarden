"""
The Repos table on phones (Playwright, Chromium): below 560 px each repository
is a card with its flags first and the counts in a 2-by-2 grid, with no
sideways scrolling. Desktop keeps the table. Renders the real repos.html and
branchwarden.css with sample data, so no Postgres is needed.

    python -m pytest tests/test_repos_phone.py
"""

import pathlib

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
SAMPLE_ROWS = [
    dict(name="sample-repo-a", full_name="sample-owner/sample-repo-a", private=False, error=None,
         open=4, ci=0, review=2, stale=3, left=0, failing=1,
         flags=[dict(title="Branch protection off", link="#", why="sample", key="protection"),
                dict(title="CODEOWNERS missing", link="#", why="sample", key="codeowners")]),
    dict(name="sample-repo-b", full_name="sample-owner/sample-repo-b", private=False, error=None,
         open=1, ci=0, review=0, stale=0, left=0, failing=0, flags=[]),
    dict(name="sample-repo-c", full_name="sample-owner/sample-repo-c", private=True,
         error="rate limited, retry later", open=0, ci=0, review=0, stale=2, left=0, failing=0,
         flags=[]),
]


def _render_repos() -> str:
    import dashboard
    with dashboard.app.test_request_context("/repos"):
        from flask import render_template
        return render_template("repos.html", rows=SAMPLE_ROWS, flagged={}, flag_names={})


@pytest.fixture(scope="module")
def repos_html():
    return _render_repos()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _page(browser, width: int, html: str):
    page = browser.new_page(viewport={"width": width, "height": 900})
    css = (ROOT / "static" / "branchwarden.css").read_bytes()

    def handle(route):
        url = route.request.url
        if url.endswith(".css"):
            route.fulfill(body=css, content_type="text/css")
        else:
            route.fulfill(body=html, content_type="text/html")

    page.route("**/*", handle)
    page.goto("http://dashboard.test/repos")
    return page


def test_phone_shows_a_card_per_repo_with_flags_first(browser, repos_html):
    page = _page(browser, 390, repos_html)
    assert page.locator("table.repo-table thead").is_hidden()
    rows = page.locator("table.repo-table tbody tr")
    assert rows.count() == 3
    first = rows.nth(0)
    flags = first.locator("td.flags-cell").bounding_box()
    name = first.locator("td.name-cell").bounding_box()
    open_count = first.locator("td.num").nth(0).bounding_box()
    assert name["y"] < flags["y"] < open_count["y"], "name, then flags, then counts"
    # Counts sit two to a row.
    tops = sorted({round(first.locator("td.num").nth(i).bounding_box()["y"]) for i in range(5)})
    assert len(tops) == 3, tops
    assert first.locator("td.num").nth(1).get_attribute("data-label") == "Need review"
    page.close()


def test_phone_has_no_sideways_scroll(browser, repos_html):
    page = _page(browser, 390, repos_html)
    # The table sits in a .scroll wrapper; check the wrapper and the page itself.
    wrapper = page.evaluate("(() => { const e = document.querySelector('.repo-table').closest('.scroll') || document.querySelector('.repo-table').parentElement; return e.scrollWidth - e.clientWidth; })()")
    page_overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert wrapper <= 0, f"table scrolls sideways inside its wrapper by {wrapper}px"
    assert page_overflow <= 0, page_overflow
    page.close()


def test_desktop_keeps_the_table(browser, repos_html):
    page = _page(browser, 1100, repos_html)
    assert page.locator("table.repo-table thead").is_visible()
    header = page.locator("table.repo-table thead th").nth(6).bounding_box()
    assert header is not None
    page.close()
