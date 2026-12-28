"""
housekeeping.py
~~~~~~~~~~~~~~~
Keeping the database small, and a daily snapshot for the trend charts.

- Closed and merged PRs are kept for RETAIN_PR_DAYS (365 by default): the
  metrics need them. Their reminders, assignments and threads go with them.
- Sent and failed messages, workflow runs, scans and snoozes that have run out are kept for
  RETAIN_LOG_DAYS (90 by default).
- Webhook events are kept for 14 days (dashboard.py prunes those as they come in).
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timezone
from typing import Optional

import data
import db
import settings

log = logging.getLogger("branchwarden.housekeeping")


# Size caps (GH #57). Environment only, 0 turns a cap off. Past the cap, the
# oldest rows go first; the newest row always stays. Log-type tables get the
# log cap (200 MB), run and message history the saved-outputs cap (2 GB).
LOG_CAP_ENV, LOG_CAP_MB = "BRANCHWARDEN_LOG_CAP_MB", 200
SAVED_CAP_ENV, SAVED_CAP_MB = "BRANCHWARDEN_SAVED_CAP_MB", 2048

# (label, table, time column, row filter, cap env, default MB). Only finished rows count and can be culled:
# open scans (no finished_at) and runs not yet completed are never removed by the size cap.
SIZE_CAPS = [
    ("webhook events", "webhook_log", "received_at", "TRUE", LOG_CAP_ENV, LOG_CAP_MB),
    ("messages", "notifications", "created_at", "status <> 'pending'", SAVED_CAP_ENV, SAVED_CAP_MB),
    ("scans", "scan_log", "started_at", "finished_at IS NOT NULL", SAVED_CAP_ENV, SAVED_CAP_MB),
    ("workflow runs", "workflow_runs", "created_at", "status = 'completed'", SAVED_CAP_ENV, SAVED_CAP_MB),
]


def _cap_mb(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default)).strip() or default))
    except ValueError:
        return float(default)


def cap_table(conn, table: str, time_col: str, where: str, max_bytes: int) -> int:
    """Deletes the oldest rows of a table (rows matching `where`) until their total size, measured per row
    with pg_column_size, is at most max_bytes. The newest matching row is never deleted. Returns the count."""
    if max_bytes <= 0:
        return 0
    return db.execute(conn, f"""
        DELETE FROM {table} WHERE id IN (
          SELECT id FROM (
            SELECT id, total,
                   COALESCE(SUM(bytes) OVER (ORDER BY {time_col}, id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS before
            FROM (
              SELECT r.id, r.{time_col}, pg_column_size(r.*) AS bytes, SUM(pg_column_size(r.*)) OVER () AS total
              FROM {table} r WHERE {where}
            ) sized
          ) ranked
          WHERE total > %s AND before < total - %s
            AND id <> (SELECT id FROM {table} WHERE {where} ORDER BY {time_col} DESC, id DESC LIMIT 1)
        )""", (max_bytes, max_bytes))


def prune(conn, values: dict) -> dict:
    pr_days = max(30, settings.number(values, "RETAIN_PR_DAYS", 365))
    log_days = max(7, settings.number(values, "RETAIN_LOG_DAYS", 90))
    removed = {
        "pull requests": db.execute(conn, """DELETE FROM pull_requests WHERE state <> 'open'
                                              AND COALESCE(merged_at, closed_at, seen_at) < NOW() - %s * INTERVAL '1 day'""",
                                    (pr_days,)),
        "messages": db.execute(conn, """DELETE FROM notifications WHERE status <> 'pending'
                                         AND created_at < NOW() - %s * INTERVAL '1 day'""", (log_days,)),
        "workflow runs": db.execute(conn, "DELETE FROM workflow_runs WHERE created_at < NOW() - %s * INTERVAL '1 day'",
                                    (max(35, log_days),)),
        "scans": db.execute(conn, "DELETE FROM scan_log WHERE started_at < NOW() - %s * INTERVAL '1 day'", (log_days,)),
        "assignments": db.execute(conn, "DELETE FROM assignments WHERE assigned_at < NOW() - %s * INTERVAL '1 day'",
                                  (pr_days,)),
        "snoozes": db.execute(conn, "DELETE FROM snoozes WHERE until < NOW() - INTERVAL '1 day'"),
        "daily counts": db.execute(conn, "DELETE FROM daily WHERE day < CURRENT_DATE - %s", (pr_days,)),
    }
    for label, table, time_col, where, cap_env, cap_default in SIZE_CAPS:
        cap_mb = _cap_mb(cap_env, cap_default)
        if cap_mb:
            removed[f"{label} (size cap)"] = cap_table(conn, table, time_col, where, int(cap_mb * 1024 * 1024))
    removed = {k: v for k, v in removed.items() if v}
    if removed:
        log.info("Housekeeping removed %s", ", ".join(f"{n} {k}" for k, n in removed.items()))
    return removed


def snapshot(conn, values: dict, now: Optional[datetime] = None) -> None:
    """Today's headline counts (rewritten through the day, so the last one stands)."""
    now = now or datetime.now(timezone.utc)
    prs = data.open_prs(conn, now=now)
    branches = data.classified_branches(conn, values, now=now)
    day: date = now.astimezone(_tz(values)).date()
    db.execute(conn, """
        INSERT INTO daily (day, open_prs, needs_review, stale_branches, left_branches) VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (day) DO UPDATE SET open_prs = EXCLUDED.open_prs, needs_review = EXCLUDED.needs_review,
            stale_branches = EXCLUDED.stale_branches, left_branches = EXCLUDED.left_branches""",
               (day, len(prs), sum(1 for p in prs if "review" in p["cats"] and not p["draft"]),
                sum(1 for b in branches if b["status"] == "stale"),
                sum(1 for b in branches if b["status"] in ("left_merged", "left_closed", "pushed_after_merge"))))


def _tz(values: dict):
    import rules
    return rules.work_hours(values).tz
