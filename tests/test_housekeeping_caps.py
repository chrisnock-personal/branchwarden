"""Size caps for the history tables (GH #57): oldest first, newest kept, cap 0 = off."""
import os

import pytest

import db
import housekeeping


def _insert_webhooks(conn, n, size):
    for i in range(n):
        db.execute(conn, """INSERT INTO webhook_log (event, action, repo, status, received_at)
                            VALUES ('push', %s, %s, 200, NOW() - (%s || ' minutes')::interval)""",
                   (str(i), "r" * size, str(n - i)))


def _webhook_actions(conn):
    return [r["action"] for r in db.rows(conn, "SELECT action FROM webhook_log ORDER BY received_at, id")]


def test_cap_removes_oldest_first_until_under_the_cap(db_url):
    with db.get_conn() as conn:
        _insert_webhooks(conn, 5, 20_000)
        sizes = db.rows(conn, "SELECT pg_column_size(r.*) AS bytes FROM webhook_log r ORDER BY received_at, id")
        keep_two = sum(r["bytes"] for r in sizes[-2:])
        removed = housekeeping.cap_table(conn, "webhook_log", "received_at", "TRUE", keep_two + 1)
        assert removed == 3
        assert _webhook_actions(conn) == ["3", "4"]


def test_newest_row_survives_even_when_it_alone_is_over_the_cap(db_url):
    with db.get_conn() as conn:
        _insert_webhooks(conn, 3, 20_000)
        housekeeping.cap_table(conn, "webhook_log", "received_at", "TRUE", 1)
        assert _webhook_actions(conn) == ["2"]


def test_cap_zero_removes_nothing(db_url):
    with db.get_conn() as conn:
        _insert_webhooks(conn, 3, 20_000)
        assert housekeeping.cap_table(conn, "webhook_log", "received_at", "TRUE", 0) == 0
        assert len(_webhook_actions(conn)) == 3


def test_pending_messages_are_never_removed_by_the_size_cap(db_url):
    with db.get_conn() as conn:
        ch = db.one(conn, "INSERT INTO channels (kind, name) VALUES ('slack', 'c') RETURNING id")["id"]
        for i, status in enumerate(["sent", "sent", "pending"]):
            db.execute(conn, """INSERT INTO notifications (channel_id, kind, payload, status, created_at)
                                VALUES (%s, 'test', %s::jsonb, %s, NOW() - (%s || ' minutes')::interval)""",
                       (ch, '{"t": "' + "p" * 20_000 + '"}', status, str(3 - i)))
        # Cap of 1 byte: every sent message is over it, the pending one is outside the filter.
        removed = housekeeping.cap_table(conn, "notifications", "created_at", "status <> 'pending'", 1)
        assert removed == 1  # the oldest sent one; the newest sent one stays
        left = db.rows(conn, "SELECT status FROM notifications ORDER BY id")
        assert sorted(r["status"] for r in left) == ["pending", "sent"]


def test_limits_come_from_the_environment(monkeypatch):
    monkeypatch.setenv(housekeeping.LOG_CAP_ENV, "0")
    assert housekeeping._cap_mb(housekeeping.LOG_CAP_ENV, 200) == 0
    monkeypatch.delenv(housekeeping.SAVED_CAP_ENV, raising=False)
    assert housekeeping._cap_mb(housekeeping.SAVED_CAP_ENV, 2048) == 2048
    monkeypatch.setenv(housekeeping.SAVED_CAP_ENV, "not a number")
    assert housekeeping._cap_mb(housekeeping.SAVED_CAP_ENV, 2048) == 2048


def test_size_cap_never_removes_open_scan_or_run(db_url, monkeypatch):
    """Review fix (PR #72): an open scan (no finished_at) or a run that is not completed is never culled,
    even when it is the oldest row and the table is far over its cap."""
    monkeypatch.setenv("BRANCHWARDEN_SAVED_CAP_MB", "0.0001")  # about 100 bytes
    with db.get_conn() as conn:
        db.execute(conn, """INSERT INTO scan_log (started_at, finished_at, trigger)
                            VALUES (NOW() - INTERVAL '3 days', NULL, 'schedule')""")
        for i in range(3):
            db.execute(conn, """INSERT INTO scan_log (started_at, finished_at, trigger)
                                VALUES (NOW() - (%s || ' hours')::interval, NOW(), 'schedule')""", (str(i + 1),))
        housekeeping.prune(conn, {})
        open_left = db.rows(conn, "SELECT id FROM scan_log WHERE finished_at IS NULL")
        assert len(open_left) == 1
        # Finished rows were culled down to the newest one.
        assert db.one(conn, "SELECT COUNT(*) AS n FROM scan_log WHERE finished_at IS NOT NULL")["n"] == 1
