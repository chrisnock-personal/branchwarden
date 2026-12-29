"""
Deliveries (messages and scans), Metrics and API tokens on phones (Playwright,
Chromium). Below 560 px each table row becomes a labelled card, so nothing
scrolls sideways at 360 or 390 px; at 1100 px the tables stay as they are.
Renders the real templates and branchwarden.css with sample data, so no
Postgres or GitHub is needed.

    python -m pytest tests/test_phone_tables.py
"""

import pathlib
import sys
from datetime import datetime

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_phone_screens import _page, _render  # noqa: E402

WIDTHS = [360, 390]
DESKTOP = 1100

MESSAGE = dict(created_at=datetime(2026, 12, 12, 9, 14, 2), channel_kind="teams", channel_name="sample-channel",
               kind="pull_request", heading="Sample change A is waiting for review", subject="sample-repo-a #41",
               status="failed", attempts=3, last_error="HTTP 500 from the sample endpoint")
SCAN = dict(started_at=datetime(2026, 12, 12, 9, 0, 0), finished_at=datetime(2026, 12, 12, 9, 0, 42),
            trigger="schedule", repos=12, skipped=9, prs=4, branches=31, events=7, requests=120,
            api_points=118, rate_remaining=4100, error=None)
TOKEN = dict(id=1, name="Sample laptop CLI with a long name that should wrap on a phone", created_at=datetime(2026, 11, 1),
             created_by=None, prefix="bwt_sample", scope="write", role="member",
             last_used_at=None, expires_at=datetime(2027, 2, 1))
METRIC_SIZE = dict(band="1 to 50 lines", reviewed=10, first="2 h", merged=8, merge="1 day")
METRIC_REPO = dict(name="sample-repo-a", full_name="sample-owner/sample-repo-a", reviewed=6, first="3 h",
                   merged=5, merge="2 days")
METRIC_REVIEWER = dict(login="sample-member", waiting=2, oldest=None)


def _metrics_ctx():
    return dict(
        m=dict(tiles=[], merged_bars=[], first_bars=[], review_bars=[], stale_bars=[],
               by_size=[METRIC_SIZE], repos=[METRIC_REPO], reviewers=[METRIC_REVIEWER],
               assignments=dict(total=2, auto=0)),
        periods=[(30, "30 days")], days=30, repo="", repos=[])


SCREENS = {
    "deliveries": dict(
        template="deliveries.html", path="/settings/deliveries",
        tables=["table:has(th:text('Attempts'))", "table:has(th:text('Points'))"],
        ctx=dict(hooks=[], channels=[], rows=[MESSAGE], scans=[SCAN], status="all",
                 counts={"failed": 1})),
    "metrics": dict(
        template="metrics.html", path="/metrics",
        tables=["table:has(th:text('Lines changed'))", "table:has(th:text('Repository'))",
                "table:has(th:text('Reviewer'))"],
        ctx=_metrics_ctx()),
    "tokens": dict(
        template="tokens.html", path="/tokens", tables=["table:has(th:text('Expires'))"],
        ctx=dict(tokens=[TOKEN], new_token=None, connect=dict(url="http://dashboard.test", fingerprint="", mcp_url=""))),
}


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("screen", list(SCREENS))
def test_tables_become_labelled_cards_without_sideways_scroll(browser, screen, width):
    spec = SCREENS[screen]
    html = _render(spec["template"], **spec["ctx"])
    page = _page(browser, width, html, spec["path"])
    for selector in spec["tables"]:
        table = page.locator(selector).first
        assert table.count() == 1, f"{screen}: missing table {selector}"
        assert table.evaluate("e => getComputedStyle(e).display") == "block", f"{screen}: not a card layout"
        assert table.locator("thead").is_hidden()
        row = table.locator("tbody tr").first
        assert row.evaluate("e => getComputedStyle(e).display") == "block"
        label = row.locator("td").nth(1).evaluate("e => getComputedStyle(e, '::before').content")
        assert label not in ("none", "normal", ""), f"{screen}: cells have no visible column label"
        overflow = table.evaluate(
            "e => { const w = e.closest('.scroll') || e.parentElement; return w.scrollWidth - w.clientWidth; }")
        assert overflow <= 0, f"{screen} at {width}px: table scrolls sideways by {overflow}px"
    page_overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert page_overflow <= 0, f"{screen} at {width}px: page scrolls sideways by {page_overflow}px"
    page.close()


@pytest.mark.parametrize("screen", list(SCREENS))
def test_desktop_keeps_the_tables(browser, screen):
    spec = SCREENS[screen]
    html = _render(spec["template"], **spec["ctx"])
    page = _page(browser, DESKTOP, html, spec["path"])
    for selector in spec["tables"]:
        table = page.locator(selector).first
        assert table.locator("thead").is_visible(), f"{screen}: desktop header hidden in {selector}"
        assert table.locator("tbody tr").first.evaluate("e => getComputedStyle(e).display") == "table-row"
    page.close()
