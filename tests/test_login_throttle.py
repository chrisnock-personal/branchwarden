"""The sign-in throttle's memory use (GH #49).

The old throttle keyed its map by the raw form email: an anonymous POST with a
multi-megabyte email kept the whole string in a single-worker process until
restart, and pruned keys were never deleted. These tests pin the fixes: keys
hold an address and a SHA-256, never the raw email; empty and stale entries
are dropped; the map has a hard cap; and non-webhook routes refuse oversized
bodies before parsing them. None of these need a database: the body cap runs
before the auth guard (it is an app-level hook; the guard is a blueprint
hook), so a 413 never reaches db.get_conn().
"""

import time

import pytest

import admin
import dashboard


@pytest.fixture(autouse=True)
def clean_failures():
    admin._failures.clear()
    yield
    admin._failures.clear()


def test_failure_key_never_keeps_the_raw_email():
    big = "x" * (5 * 1024 * 1024)            # the reviewer's probe: a 5 MB email
    key = admin._failure_key("203.0.113.7", big)
    assert "x" * 100 not in key and len(key) < 100
    # Case folding matches the old email.lower() key, so the count is shared.
    assert admin._failure_key("203.0.113.7", "A@Example.COM") == admin._failure_key("203.0.113.7", "a@example.com")


def test_throttle_still_blocks_after_failure_limit():
    key = admin._failure_key("203.0.113.7", "a@example.com")
    for _ in range(admin.FAILURE_LIMIT):
        assert not admin._throttled(key)
        admin._failures[key].append(time.monotonic())
    assert admin._throttled(key)


def test_reading_a_fresh_key_leaves_no_entry_behind():
    key = admin._failure_key("203.0.113.8", "a@example.com")
    assert not admin._throttled(key)
    assert key not in admin._failures            # empty deque is deleted, not kept


def test_cap_sweep_drops_stale_entries_and_keeps_live_ones(monkeypatch):
    monkeypatch.setattr(admin, "MAX_TRACKED_FAILURES", 1)
    now = time.monotonic()
    stale = admin._failure_key("203.0.113.9", "stale@example.com")
    live = admin._failure_key("203.0.113.9", "live@example.com")
    admin._failures[stale].append(now - admin.FAILURE_WINDOW - 60)
    admin._failures[live].append(now)

    assert not admin._throttled(live)            # above the cap: sweeps first

    assert stale not in admin._failures
    assert live in admin._failures and len(admin._failures[live]) == 1


def test_non_webhook_body_cap_runs_before_the_guard():
    client = dashboard.app.test_client()
    r = client.post("/login", data={"email": "x" * (1024 * 1024 + 64), "password": "x"})
    assert r.status_code == 413                  # refused without touching the database


def test_body_cap_leaves_normal_forms_and_the_webhook_alone():
    with dashboard.app.test_request_context("/login", method="POST", content_length=200):
        assert dashboard._cap_non_webhook_bodies() is None
    with dashboard.app.test_request_context("/github/webhook", method="POST",
                                            content_length=25 * 1024 * 1024):
        assert dashboard._cap_non_webhook_bodies() is None
