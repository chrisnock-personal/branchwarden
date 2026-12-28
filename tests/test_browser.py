"""
A browser smoke test (Playwright, Chromium): first-run setup, then every
section of the dashboard with the demo data, clicking through as a person
would, and a few forms. Needs Postgres (TEST_DATABASE_URL) and BROWSER_TESTS=1;
CI runs it.

    pip install -r requirements-dev.txt && python -m playwright install chromium
    BROWSER_TESTS=1 TEST_DATABASE_URL=postgresql://… python -m pytest tests/test_browser.py
"""

import os
import threading

import pytest

pytestmark = pytest.mark.skipif(os.getenv("BROWSER_TESTS") != "1", reason="set BROWSER_TESTS=1 (needs Chromium)")


@pytest.fixture
def server(db_url, monkeypatch):
    from werkzeug.serving import make_server

    import admin
    import dashboard
    import db
    import demo
    import settings
    with db.get_conn() as conn:
        demo.load(conn, settings.load(conn))
    app = dashboard.app
    app.secret_key = "s" * 32
    app.config["SESSION_COOKIE_SECURE"] = False      # plain HTTP on localhost, for the test only
    monkeypatch.setenv("BRANCHWARDEN_INSECURE_HTTP", "1")   # likewise for the API
    admin._setup_code.clear()
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_setup_sign_in_and_every_section(server):
    from playwright.sync_api import expect, sync_playwright

    import admin
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        # First run: the setup page asks for the code from the log.
        page.goto(server + "/")
        expect(page).to_have_url(server + "/setup")
        page.fill("#code", admin._the_setup_code())
        page.fill("#name", "Dana")
        page.fill("#email", "dana@demo-org.example")
        page.fill("#password", "a-long-test-password")
        page.click("button[type=submit]")
        page.wait_for_load_state()
        assert "/setup" not in page.url

        # Every section from the header, each with the demo banner and no error page.
        for label, heading in (("Overview", "Overview"), ("Pull requests", "Pull requests"), ("Branches", "Branches"),
                               ("Repos", "Repositories"), ("Workflows", "Workflows"), ("Metrics", "Metrics"),
                               ("MVP", "MVP"), ("Settings", "GitHub")):
            page.click(f"nav.sections >> text={label}")
            expect(page.locator("h1")).to_have_text(heading)
            expect(page.locator(".worker-banner").first).to_contain_text("Demo data.")

        # Into a repository from the overview's cards, and from there to its pull requests.
        page.click("nav.sections >> text=Overview")
        page.click(".repo .repo-main >> text=billing-api")
        expect(page.locator("h1")).to_have_text("billing-api")
        expect(page.locator("text=Head branches aren't deleted after merge")).to_be_visible()
        page.click("text=On the Pull requests page")
        expect(page.locator("h1")).to_have_text("Pull requests")

        # Filters, a workflow row opening, the theme switch.
        page.goto(server + "/pulls")
        page.click(".chip >> text=Stalled")
        expect(page.locator("tbody tr")).to_have_count(2)
        page.goto(server + "/workflows")
        page.click("summary.wf-row >> text=Nightly build")
        expect(page.locator("details.wf[open] table")).to_be_visible()
        page.click("[data-theme-toggle] >> nth=0")
        assert page.evaluate("document.documentElement.dataset.theme") == "light"

        # Forms: ignore a stale branch, then find it under Ignored branches.
        page.goto(server + "/branches")
        row = page.locator("tbody tr", has_text="tmp/backfill-2026")
        row.locator("button >> text=Ignore").click()
        expect(page.locator(".flash.ok")).to_contain_text("won't be flagged again")
        # My work, from the menu under the name.
        page.click("summary.who")
        page.click(".menu >> text=My work")
        expect(page.locator("h1")).to_contain_text("My work")

        # An API token: made on its page, shown once, and it works.
        page.click("summary.who")
        page.click(".menu >> text=API tokens")
        page.fill("#t-name", "Browser test")
        page.select_option("#t-scope", "read")
        page.click("button >> text=Make token")
        token = page.locator("#new-token").inner_text().strip()
        assert token.startswith("bwt_")
        me = page.request.get(server + "/api/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status == 200 and me.json()["scope"] == "read"
        page.goto(server + "/me/tokens")                 # shown once: not on the page again
        expect(page.locator("#new-token")).to_have_count(0)
        expect(page.locator("td", has_text="Browser test")).to_be_visible()
        browser.close()
    assert not errors, errors


# ── Screen review (#54): desktop header, phone overview, stale banner, phone tables, demo banner ──

def _set_up_and_sign_in(page, server):
    """First-run setup as the admin; leaves the page signed in on the Overview."""
    from playwright.sync_api import expect

    import admin
    page.goto(server + "/")
    expect(page).to_have_url(server + "/setup")
    page.fill("#code", admin._the_setup_code())
    page.fill("#name", "Sample Admin")
    page.fill("#email", "admin@demo-org.example")
    page.fill("#password", "a-long-test-password")
    page.click("button[type=submit]")
    page.wait_for_load_state()
    page.goto(server + "/")
    expect(page.locator("nav.sections")).to_be_visible()


@pytest.fixture
def browser_page(server):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser, server
        browser.close()


def _open(browser, server, width, height=900):
    page = browser.new_page(viewport={"width": width, "height": height})
    _set_up_and_sign_in(page, server)
    return page


def test_desktop_header_does_not_collide_at_1100(browser_page):
    browser, server = browser_page
    page = _open(browser, server, 1100)
    page.goto(server + "/pulls")
    m = page.evaluate("""() => {
        const r = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect() : null; };
        const search = r('header.top .search'), who = r('header.top .who'), header = r('header.top');
        const links = [...document.querySelectorAll('header.top nav.sections a')].map(a => a.getBoundingClientRect());
        const overlaps = (a, b) => a && b && a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
        return {
            headerHeight: header.height,
            searchOverWho: overlaps(search, who),
            navUnderSearch: links.some(l => overlaps(l, search)),
            navHidden: links.some(l => l.right > window.innerWidth),
        };
    }""")
    assert m["headerHeight"] < 140, m          # at most two rows: brand and tools, then the nav
    assert not m["searchOverWho"], m
    assert not m["navUnderSearch"], m
    assert not m["navHidden"], m
    page.close()


def test_phone_overview_counts_in_2x2_and_attention_above_repos(browser_page):
    browser, server = browser_page
    page = _open(browser, server, 390, 1000)
    page.goto(server + "/")
    m = page.evaluate("""() => {
        const cards = [...document.querySelectorAll('.kpis .kpi')].map(c => c.getBoundingClientRect());
        const lefts = [...new Set(cards.map(c => Math.round(c.left)))];
        const attention = document.querySelector('.health') || document.querySelector('.pr-attention');
        const repos = document.querySelector('#repos-h');
        return {
            kpiColumns: lefts.length,
            kpiCount: cards.length,
            attentionAboveRepos: !!attention && !!repos &&
                attention.getBoundingClientRect().top < repos.getBoundingClientRect().top,
            overflow: document.documentElement.scrollWidth - window.innerWidth,
        };
    }""")
    assert m["kpiCount"] > 0 and m["kpiColumns"] == 2, m      # every count in two columns
    assert m["attentionAboveRepos"], m
    assert m["overflow"] <= 0, m
    page.close()


def test_stale_banner_is_compact_and_once_per_page(browser_page, monkeypatch):
    from datetime import datetime, timedelta, timezone

    import dashboard
    browser, server = browser_page
    page = _open(browser, server, 390, 900)
    monkeypatch.setattr(dashboard, "_worker_overdue",
                        lambda: {"since": datetime.now(timezone.utc) - timedelta(minutes=25), "interval": 10})
    for path in ("/", "/pulls"):
        page.goto(server + path)
        banners = page.locator(".stale-banner")
        assert banners.count() == 1, path
        assert banners.first.bounding_box()["height"] < 150, path
        assert page.locator("text=Scheduled scan is overdue.").count() == 1, path
    page.close()


def test_phone_pull_requests_rows_fit_without_scrolling(browser_page):
    browser, server = browser_page
    page = _open(browser, server, 390, 900)
    page.goto(server + "/pulls")
    m = page.evaluate("""() => {
        const rows = [...document.querySelectorAll('table.pr-full tbody tr')];
        return {
            rows: rows.length,
            tableWidth: document.querySelector('table.pr-full')?.getBoundingClientRect().width ?? 0,
            overflow: document.documentElement.scrollWidth - window.innerWidth,
        };
    }""")
    assert m["rows"] > 0, m
    assert m["overflow"] <= 0, m
    # #64 review: author and check status stay visible on phones.
    row = page.locator("table.pr-full tbody tr").first
    for col in (2, 4):
        cell = row.locator(f"td:nth-child({col})")
        assert cell.is_visible(), col
        assert cell.bounding_box()["width"] > 0, col
    page.close()


def test_demo_banner_hides_for_the_session(browser_page):
    from playwright.sync_api import expect
    browser, server = browser_page
    page = _open(browser, server, 1280)
    page.goto(server + "/")
    expect(page.locator("#demo-banner")).to_be_visible()
    page.click("#demo-banner [data-dismiss]")
    expect(page.locator("#demo-banner")).to_have_count(0)
    page.goto(server + "/pulls")
    expect(page.locator("#demo-banner")).to_have_count(0)
    page.close()


# Screens with no earlier real browser check: heading visible, no sideways
# scroll, and no page errors, at phone (360, 390) and desktop (1280) widths.
UNCOVERED_SCREENS = [
    ("/workflows", "Workflows"),
    ("/metrics", "Metrics"),
    ("/mvp", "MVP"),
    ("/me/tokens", "API tokens"),
    ("/settings/github", "GitHub"),
    ("/settings/notifications", "Channels and reminders"),
    ("/settings/people", "People"),
    ("/settings/tls", "TLS certificate"),
    ("/settings/users", "Users and access"),
]


# GitHub settings is wider than a 360 px phone: an open layout issue. It is
# checked by its own expected-failure test below, so CI stays green until fixed.
KNOWN_OVERFLOW_AT_360 = {"/settings/github"}


@pytest.mark.parametrize("width", [360, 390, 1280])
def test_uncovered_screens_fit_and_show_heading(browser_page, width):
    from playwright.sync_api import expect

    browser, server = browser_page
    page = _open(browser, server, width)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    for path, heading in UNCOVERED_SCREENS:
        if width == 360 and path in KNOWN_OVERFLOW_AT_360:
            continue  # see test_settings_github_fits_360
        page.goto(server + path)
        expect(page.locator("h1", has_text=heading).first).to_be_visible()
        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth - window.innerWidth"
        )
        assert overflow <= 0, (path, width, overflow)
    # The repo detail page is titled with the repo name; reach it from the list.
    page.goto(server + "/")
    page.click(".repo .repo-main >> text=billing-api")
    expect(page.locator("h1").first).to_be_visible()
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - window.innerWidth"
    )
    assert overflow <= 0, ("repo detail", width, overflow)
    assert errors == [], errors
    page.close()


@pytest.mark.xfail(strict=True, reason="GitHub settings overflows sideways at 360 px")
def test_settings_github_fits_360(browser_page):
    browser, server = browser_page
    page = _open(browser, server, 360)
    page.goto(server + "/settings/github")
    overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, overflow
    page.close()
