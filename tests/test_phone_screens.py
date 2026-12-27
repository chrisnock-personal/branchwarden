"""
Four screens on phones (Playwright, Chromium): Settings > Users, Deliveries,
Me and Branches. Below 560 px each table row becomes a card, with no sideways
scrolling; at 1100 px the tables stay as they are. Renders the real templates
and branchwarden.css with sample data, so no Postgres or GitHub is needed.

    python -m pytest tests/test_phone_screens.py
"""

import pathlib
from datetime import datetime

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent

PERSON = dict(id=1, name="Sample Admin", email="admin@example.net", role="admin",
              via_github=False, github_login="sample-admin")
PR_TO_REVIEW = dict(url="#", title="Sample change A", ref="sample-repo-a #41", additions=12, deletions=3,
                    author="sample-member", tone="warn", state_label="Waiting", mine_reviewed=False,
                    asked_ago="2 days")
PR_MINE = dict(url="#", title="Sample change C", ref="sample-repo-a #52", head_ref="sample/feature-c",
               tone="warn", state_label="Open", ci_tone="good", ci_label="Passing",
               mint=None, reviewers_needed=1, next_step="Request a second review", waiting_on="reviewer",
               waiting="2 days", approved=1, required=2, marks=[])
BRANCH = dict(id=1, name="feature/sample-a", full_name="sample-owner/sample-repo-a",
              repo_name="sample-repo-a", url="#", tickets=[], age="3 days", last_committer="sample-member",
              pr_number=41, pr_state="MERGED", pr_merged_by="sample-admin", pr_merged_at=None,
              pr_closed_at=None, pr_title="Sample change A", ahead=0, behind=2, tone="warn",
              status_label="Left after merge")


def _render(name: str, **ctx) -> str:
    import jinja2
    import dashboard

    class Lenient(jinja2.Undefined):
        """Missing sample values render as blank instead of failing the test render."""
        def __getattr__(self, attr):
            if attr.startswith("__"):
                raise AttributeError(attr)
            return self

        def __call__(self, *a, **k):
            return self

        def __iter__(self):
            return iter([])

        def __str__(self):
            return ""

        def __bool__(self):
            return False

    app = dashboard.app
    old_undefined, old_key = app.jinja_env.undefined, app.secret_key
    app.jinja_env.undefined = Lenient
    app.secret_key = "t" * 32
    try:
        from flask import render_template
        with app.test_request_context("/"):
            return render_template(name, **ctx)
    finally:
        app.jinja_env.undefined = old_undefined
        app.secret_key = old_key


SCREENS = {
    "users": dict(
        template="settings_users.html", path="/settings/users", table="table.people",
        ctx=dict(people=[PERSON], roles=["admin", "member", "viewer"], current_user=PERSON,
                 gh=dict(enabled=False, client_id="", secret="",
                         roles={"admin": "", "member": "", "viewer": ""}), form={})),
    "deliveries": dict(
        template="deliveries.html", path="/settings/deliveries", table="table.deliveries-t",
        ctx=dict(hooks=[dict(received_at=datetime(2026, 12, 12, 9, 14, 2), event="pull_request",
                             action="opened", repo="sample-repo-a", status=202)])),
    "me": dict(
        template="me.html", path="/me", table="table.me-review",
        ctx=dict(login="sample-admin", via_github=False, demo_loaded=False,
                 w=dict(to_review=[PR_TO_REVIEW], mine=[PR_MINE], branches=[], snoozed=[],
                        needs_action=1, oldest_review="2 days"))),
    "branches": dict(
        template="branches.html", path="/branches", table="table.branches-t",
        ctx=dict(rows=[BRANCH], tab="nopr", can_act=False)),
}


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _page(browser, width: int, html: str, path: str):
    page = browser.new_page(viewport={"width": width, "height": 900})
    css = (ROOT / "static" / "branchwarden.css").read_bytes()

    def handle(route):
        if route.request.url.endswith(".css"):
            route.fulfill(body=css, content_type="text/css")
        else:
            route.fulfill(body=html, content_type="text/html")

    page.route("**/*", handle)
    page.goto("http://dashboard.test" + path)
    return page


@pytest.mark.parametrize("screen", list(SCREENS))
def test_phone_rows_become_cards_without_sideways_scroll(browser, screen):
    spec = SCREENS[screen]
    html = _render(spec["template"], **spec["ctx"])
    page = _page(browser, 390, html, spec["path"])
    table = page.locator(spec["table"])
    assert table.count() == 1
    assert table.locator("thead").is_hidden()
    assert table.locator("tbody tr").first.evaluate("e => getComputedStyle(e).display") == "grid"
    wrapper = table.evaluate("e => { const w = e.closest('.scroll') || e.parentElement; return w.scrollWidth - w.clientWidth; }")
    page_overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert wrapper <= 0, f"{screen}: table scrolls sideways inside its wrapper by {wrapper}px"
    assert page_overflow <= 0, f"{screen}: page scrolls sideways by {page_overflow}px"
    page.close()


@pytest.mark.parametrize("screen", list(SCREENS))
def test_desktop_keeps_the_table(browser, screen):
    spec = SCREENS[screen]
    html = _render(spec["template"], **spec["ctx"])
    page = _page(browser, 1100, html, spec["path"])
    assert page.locator(spec["table"] + " thead").is_visible()
    assert page.locator(spec["table"] + " tbody tr").first.evaluate("e => getComputedStyle(e).display") == "table-row"
    page.close()


def test_me_mine_puts_the_waiting_time_beside_the_next_step(browser):
    spec = SCREENS["me"]
    html = _render(spec["template"], **spec["ctx"])
    page = _page(browser, 390, html, spec["path"])
    row = page.locator("table.me-mine tbody tr").first
    next_box = row.locator("td").nth(4).bounding_box()
    waiting_box = row.locator("td").nth(5).bounding_box()
    title_box = row.locator("td").nth(0).bounding_box()
    assert title_box["y"] < next_box["y"] and title_box["y"] < waiting_box["y"]
    assert waiting_box["x"] > next_box["x"] or waiting_box["y"] > next_box["y"]
    page.close()
