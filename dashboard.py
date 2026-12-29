#!/usr/bin/env python3
"""
dashboard.py
~~~~~~~~~~~~
Branchwarden's web dashboard: the overview, pull requests (with reviewer
assignment), branches and deliveries for everyone who signs in; the settings
pages (admin.py) for admins; and the endpoint GitHub's webhooks post to.

Roles: viewers read; members can also request reviewers, ignore branches and
ask for a rescan; admins change settings and manage people.

Usage:
    python dashboard.py     # serves on 0.0.0.0:$DASHBOARD_PORT (default 8080)
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode, urlparse

from dotenv import load_dotenv
from flask import Flask, Response, abort, flash, g, redirect, render_template, request, url_for
from psycopg2.extras import Json
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

import access  # noqa: E402
import apitokens  # noqa: E402
import actions  # noqa: E402
import analysis  # noqa: E402
import data  # noqa: E402
import db  # noqa: E402
import metrics  # noqa: E402
import mvp  # noqa: E402
import notify  # noqa: E402
import prom  # noqa: E402
import repohealth  # noqa: E402
import repos as repos_mod  # noqa: E402
import rules  # noqa: E402
from version import VERSION  # noqa: E402
import settings  # noqa: E402
import tls  # noqa: E402
import workflows  # noqa: E402
from admin import bp as admin_bp  # noqa: E402
from api import bp as api_bp, error as api_error, failures_exceeded as api_failures_exceeded  # noqa: E402
from github import Connections, GitHubError, verify_signature  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s  %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("branchwarden.dashboard")

app = Flask(__name__)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure cookies always, unless someone explicitly runs plain HTTP for a test.
    SESSION_COOKIE_SECURE=os.getenv("BRANCHWARDEN_INSECURE_HTTP", "").lower() not in ("1", "true", "yes"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,     # GitHub webhook payloads are at most 25 MB
)
if os.getenv("BRANCHWARDEN_BEHIND_PROXY", "").lower() in ("1", "true", "yes"):
    # Only behind a proxy: take the client address, scheme and host from its
    # X-Forwarded-* headers. Without one, those headers would come from anyone.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' "
       "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self' data:; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")


@app.before_request
def _cap_non_webhook_bodies():
    # GH #49: MAX_CONTENT_LENGTH (25 MB) exists for GitHub webhook payloads.
    # Every other route takes small forms or JSON, so refuse an oversized
    # declared body before it is parsed. Chunked bodies without a
    # Content-Length still fall back to MAX_CONTENT_LENGTH.
    if request.endpoint not in ("github_webhook", "static") \
            and (request.content_length or 0) > 1024 * 1024:
        return "Request body too large", 413


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.is_secure:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


app.register_blueprint(admin_bp)
app.register_blueprint(api_bp)

ORG_CACHE_SECONDS = 3600
WEBHOOK_EVENTS = {"pull_request", "pull_request_review", "pull_request_review_comment", "check_suite",
                  "check_run", "status", "push", "create", "delete", "repository", "workflow_run"}


def can_act() -> bool:
    return bool(g.get("user")) and access.allowed(g.user["role"], "act")


def _reviews_waiting() -> Optional[int]:
    """How many open PRs ask this person for a review, for the badge on their menu."""
    login = (g.get("user") or {}).get("github_login")
    if not login:
        return None
    try:
        with db.get_conn() as conn:
            return db.one(conn, """SELECT COUNT(*) AS n FROM pull_requests p JOIN repos r ON r.id = p.repo_id
                                    WHERE p.state = 'open' AND NOT p.draft AND r.included
                                      AND p.requested @> %s AND COALESCE(p.author, '') <> %s""",
                          (Json([{"user": login}]), login))["n"]
    except Exception:  # never let the badge break a page
        return None


def _demo_loaded() -> bool:
    try:
        with db.get_conn() as conn:
            row = db.one(conn, "SELECT value FROM settings WHERE key = 'DEMO_MODE'")
        return bool(row) and row["value"].lower() == "true"
    except Exception:  # never let the banner break a page
        return False


def _worker_overdue() -> Optional[dict]:
    try:
        with db.get_conn() as conn:
            return data.worker_overdue(conn)
    except Exception:  # never let the banner break a page
        return None


@app.context_processor
def _globals():
    signed_in = bool(g.get("user"))
    return {"can_act": can_act(), "now": datetime.now(timezone.utc), "version": VERSION,
            "reviews_waiting": _reviews_waiting() if signed_in else None,
            "worker_overdue": _worker_overdue() if signed_in else None,
            "demo_loaded": _demo_loaded() if signed_in else False}


@app.template_filter("ago")
def _ago(when):
    return analysis.ago(when)


@app.template_filter("when")
def _when(value):
    return value.strftime("%d %b %H:%M") if value else "—"


def _link(**changes) -> str:
    args = {k: v for k, v in request.args.items()}
    for k, v in changes.items():
        if v in (None, ""):
            args.pop(k, None)
        else:
            args[k] = v
    return request.path + ("?" + urlencode(args) if args else "")


app.jinja_env.globals["link"] = _link


def _repo_link(full_name: str) -> str:
    owner, _, name = (full_name or "").partition("/")
    return url_for("repo_page", owner=owner, name=name) if owner and name else "#"


app.jinja_env.globals["repo_link"] = _repo_link


ERRORS = {400: ("Something was wrong with that request", None), 403: ("Not allowed",
          "Your role can't do that. Ask an admin."), 404: ("Not found", "That page or item doesn't exist (any more)."),
          405: ("Not allowed", "That page can't be used like that.")}


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(405)
def _error(exc):
    title, message = ERRORS.get(exc.code, ("Something went wrong", None))
    if request.path.startswith("/api/"):
        return api_error(exc.code, None, "No such endpoint." if exc.code == 404 else (message or title))
    if request.path.startswith("/github/"):
        return {"error": title}, exc.code
    return render_template("error.html", code=exc.code, title=title,
                           message=message or getattr(exc, "description", "")), exc.code


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ─── Overview ───────────────────────────────────────────────────────────────

def _watching(conn) -> dict:
    targets = db.rows(conn, "SELECT login, kind, enabled, repo_count FROM targets ORDER BY login")
    last = db.one(conn, """SELECT * FROM scan_log WHERE finished_at IS NOT NULL
                            ORDER BY id DESC LIMIT 1""")
    values = settings.load(conn)
    return {"targets": [t for t in targets if t["enabled"]], "last": last,
            "repo_count": db.one(conn, "SELECT COUNT(*) AS n FROM repos WHERE included")["n"],
            "interval": settings.number(values, "SCAN_INTERVAL_MINUTES", 10)}


@app.get("/")
def index():
    now = datetime.now(timezone.utc)
    with db.get_conn() as conn:
        values = settings.load(conn)
        prs = data.open_prs(conn, now=now)
        branches = data.classified_branches(conn, values, now=now)
        watching = _watching(conn)
        channels = notify.channel_health(conn)
        bars = db.rows(conn, """SELECT * FROM (SELECT * FROM scan_log WHERE finished_at IS NOT NULL
                                                ORDER BY id DESC LIMIT 24) x ORDER BY id""")
        hooks_today = db.one(conn, """SELECT COUNT(*) AS n FROM webhook_log
                                       WHERE received_at > NOW() - INTERVAL '24 hours'""")["n"]
        conns_label = []
        if values.get("GITHUB_APP_ID") and values.get("GITHUB_APP_PRIVATE_KEY") \
                and settings.flag(values, "GITHUB_APP_ENABLED"):
            conns_label.append("GitHub App")
        if values.get("GITHUB_TOKEN") and settings.flag(values, "GITHUB_TOKEN_ENABLED"):
            conns_label.append("token")
        repos = db.rows(conn, "SELECT id, name, full_name FROM repos WHERE included ORDER BY name")

    day = timedelta(hours=24)
    awaiting = [p for p in prs if "review" in p["cats"] and not p["draft"]]
    changes = [p for p in prs if p["state_key"] == "changes"]
    approved = [p for p in prs if p["state_key"] == "approved"]
    stale = [b for b in branches if b["status"] == "stale"]
    left = [b for b in branches if b["status"] in ("left_merged", "left_closed", "pushed_after_merge")]
    kpis = [
        {"label": "Open pull requests", "value": len(prs), "tone": "",
         "note": f"in {len({p['repo_id'] for p in prs})} repos · {_plural(sum(1 for p in prs if p['draft']), 'draft')}"},
        {"label": "Needs review", "value": len(awaiting), "tone": "tone-warn" if awaiting else "",
         "note": f"{sum(1 for p in awaiting if p['waiting_seconds'] > day.total_seconds())} waiting over 24 h"},
        {"label": "Changes requested", "value": len(changes), "tone": "",
         "note": f"oldest {max(changes, key=lambda p: p['waiting_seconds'])['waiting']}" if changes else "none"},
        {"label": "Approved, not merged", "value": len(approved), "tone": "tone-warn" if approved else "",
         "note": f"{sum(1 for p in approved if p['waiting_seconds'] > 2 * day.total_seconds())} over 2 days"},
        {"label": "Stale branches, no PR", "value": len(stale), "tone": "tone-warn" if stale else "",
         "note": f"idle over {settings.number(values, 'STALE_DAYS', 30)} days"},
        {"label": "Left after a PR", "value": len(left), "tone": "", "note": "PR merged or closed"},
    ]

    cards = []
    for r in repos:
        mine = [p for p in prs if p["repo_id"] == r["id"]]
        rs = [b for b in stale if b["repo_id"] == r["id"]]
        rl = [b for b in left if b["repo_id"] == r["id"]]
        n_await = sum(1 for p in mine if "review" in p["cats"] and not p["draft"])
        n_changes = sum(1 for p in mine if p["state_key"] == "changes")
        n_ci = sum(1 for p in mine if "ci" in p["cats"])
        n_appr = sum(1 for p in mine if p["state_key"] == "approved")
        if not mine:
            status, tone = "No open PRs", "tone-muted"
        elif n_ci:
            status, tone = f"{len(mine)} open · {n_ci} CI failing", "tone-bad"
        elif n_await:
            status, tone = f"{len(mine)} open · {n_await} need{'s' if n_await == 1 else ''} review", "tone-warn"
        elif n_changes:
            status, tone = f"{len(mine)} open · {n_changes} changes requested", "tone-warn"
        elif n_appr:
            status, tone = f"{len(mine)} open · {n_appr} approved, unmerged", "tone-info"
        else:
            status, tone = f"{len(mine)} open · all in hand", "tone-good"
        cards.append({"id": r["id"], "name": r["name"], "full_name": r["full_name"], "status": status,
                      "tone": tone, "open": len(mine), "left_only": bool(rl) and not rs,
                      "meta": f"{len(rs)} stale branch{'es' if len(rs) != 1 else ''} · {len(rl)} left after a PR"})
    cards.sort(key=lambda c: (-c["open"], c["name"]))

    attention = sorted([p for p in prs if not p["draft"]], key=lambda p: -p["waiting_seconds"])[:6]
    for p in attention:
        p["marks"] = data.reviewer_marks(p)
    peak = max([b["prs"] for b in bars] + [1])
    for b in bars:
        b["height"] = max(4, int(100 * b["prs"] / peak))
    return render_template("index.html", kpis=kpis, cards=cards[:8], repo_total=len(cards), attention=attention,
                           pr_total=len(prs), channels=channels, bars=bars, watching=watching,
                           hooks_today=hooks_today, conns_label=" + ".join(conns_label) or "none set up")


# ─── Pull requests ──────────────────────────────────────────────────────────

SORTS = (("waiting", "Longest waiting first"), ("newest", "Newest first"), ("updated", "Recently updated"))


def _org_cache(conn, login: str, kind: str, values: dict, refresh: bool = False) -> dict:
    """Members and teams of an organisation, cached for an hour."""
    row = db.one(conn, "SELECT * FROM org_cache WHERE login = %s", (login,))
    if row and settings.flag(values, "DEMO_MODE"):
        return row                              # the demo's people: there's no GitHub to ask
    if row and not refresh and (datetime.now(timezone.utc) - row["fetched_at"]).total_seconds() < ORG_CACHE_SECONDS:
        return row
    client = Connections(values).client_for(login)
    members, teams = [], []
    if kind == "org":
        members = client.org_members(login)
        try:
            teams = client.org_teams(login)
        except GitHubError as exc:
            log.info("Can't list teams of %s: %s", login, exc)
    db.execute(conn, """INSERT INTO org_cache (login, members, teams, fetched_at) VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (login) DO UPDATE SET members = EXCLUDED.members, teams = EXCLUDED.teams,
                                                          fetched_at = NOW()""",
               (login, Json(members), Json(teams)))
    return {"members": members, "teams": teams}


def candidates(conn, pr: dict, values: dict) -> dict:
    """Who could review: suggestions (code owners, recent reviewers here) and everyone else."""
    author = (pr.get("author") or "").lower()
    current_users = set(pr["requested_users"])
    current_teams = set(pr["requested_teams"])
    load = {}
    for row in db.rows(conn, """SELECT x->>'user' AS login, COUNT(*) AS n
                                  FROM pull_requests p, jsonb_array_elements(p.requested) x
                                 WHERE p.state = 'open' AND x ? 'user' GROUP BY 1"""):
        load[row["login"]] = row["n"]
    recent = db.rows(conn, """SELECT r->>'login' AS login, COUNT(*) AS n
                                FROM pull_requests p, jsonb_array_elements(p.reviews) r
                               WHERE p.repo_id = %s AND p.created_at > NOW() - INTERVAL '120 days'
                               GROUP BY 1 ORDER BY 2 DESC LIMIT 5""", (pr["repo_id"],))
    people = {p["login"]: p for p in db.rows(conn, "SELECT * FROM people")}

    error = None
    members: list[str] = []
    teams: list[dict] = []
    try:
        if pr["target_kind"] == "org":
            cached = _org_cache(conn, pr["target_login"], "org", values)
            members, teams = cached["members"], cached["teams"]
        else:
            members = Connections(values).client_for(pr["target_login"], pr["target_via"]).collaborators(
                pr["full_name"])
    except GitHubError as exc:
        error = f"Couldn't list everyone who could review ({exc}). Suggestions come from this repo's history."

    def person(login: str, why: str) -> dict:
        p = people.get(login) or {}
        n = load.get(login, 0)
        return {"value": f"u:{login}", "login": login, "name": p.get("name") or login, "why": why,
                "team": False, "checked": login in current_users,
                "load": f"{n} open review{'s' if n != 1 else ''}"}

    def team(slug: str, name: str, why: str) -> dict:
        return {"value": f"t:{slug}", "login": slug, "name": f"@{slug}", "why": why or name, "team": True,
                "checked": slug in current_teams, "load": "team"}

    team_names = {t["slug"]: t["name"] for t in teams}
    suggested: list[dict] = []
    seen: set = set()
    owners = analysis.owners_for(pr.get("files") or [], pr.get("codeowners") or "")
    for o in owners:
        if o == author or o in seen:
            continue
        seen.add(o)
        suggested.append(team(o, team_names.get(o, o), "Code owner of files in this PR") if "/" in o
                         else person(o, "Code owner of files in this PR"))
    for r in recent:
        if r["login"] in seen or r["login"] == author:
            continue
        seen.add(r["login"])
        suggested.append(person(r["login"], f"Reviewed {r['n']} PR{'s' if r['n'] != 1 else ''} here recently"))
    for login in sorted(current_users | current_teams):
        if login not in seen:
            seen.add(login)
            suggested.append(team(login, team_names.get(login, login), "Requested now") if "/" in login
                             else person(login, "Requested now"))
    others = [team(t["slug"], t["name"], f"Team · {t['name']}") for t in teams if t["slug"] not in seen]
    others += [person(m, "Member") for m in members if m not in seen and m != author]
    return {"suggested": suggested[:8], "others": others, "error": error}


@app.get("/pulls")
def pulls():
    now = datetime.now(timezone.utc)
    f = request.args.get("state", "all")
    repo = request.args.get("repo", "")
    sort = request.args.get("sort", "waiting")
    q = request.args.get("q", "").strip().lower()
    assign = request.args.get("assign", type=int)
    with db.get_conn() as conn:
        values = settings.load(conn)
        prs = data.open_prs(conn, now=now)
        repos = sorted({(p["full_name"], p["repo_name"]) for p in prs}, key=lambda r: r[1])
        last_hook = db.one(conn, "SELECT MAX(received_at) AS at FROM webhook_log WHERE status = 202")["at"]
        last_scan = db.one(conn, "SELECT MAX(finished_at) AS at FROM scan_log")["at"]
        snoozed = {r["pr_id"]: r for r in db.rows(conn, "SELECT * FROM snoozes WHERE until > NOW()")}
        assign_rule = rules.load(conn)["assign"]
        sel = None
        picker = None
        if assign:
            found = [p for p in prs if p["id"] == assign]
            if found:
                sel = found[0]
                if can_act():
                    picker = candidates(conn, sel, values)
    shown = prs
    if repo:
        shown = [p for p in shown if p["full_name"] == repo]
    if q:
        shown = [p for p in shown if q in p["title"].lower() or q in p["full_name"] or q in (p["author"] or "")
                 or q in (p["head_ref"] or "").lower() or str(p["number"]) == q.lstrip("#")]
    prefs = data.pr_prefs(values=values)
    chips = [{"key": k, "label": label,
              "count": len(shown) if k == "all" else sum(1 for p in shown if k in p["cats"])}
             for k, label in analysis.FILTERS if k != "noticket" or prefs.ticket_url]
    if f != "all":
        shown = [p for p in shown if f in p["cats"]]
    key = {"newest": lambda p: p["created_at"], "updated": lambda p: p["updated_at"] or p["created_at"]}.get(sort)
    shown = sorted(shown, key=key, reverse=True) if key else sorted(shown, key=lambda p: -p["waiting_seconds"])
    for p in shown:
        p["marks"] = data.reviewer_marks(p)
        p["snooze"] = snoozed.get(p["id"])
    if sel:
        sel["marks"] = data.reviewer_marks(sel)
        sel["snooze"] = snoozed.get(sel["id"])
    return render_template("pulls.html", prs=shown, total=len(prs), chips=chips, state=f, repo=repo,
                           repos=repos, sort=sort, sorts=SORTS, q=q, sel=sel, picker=picker,
                           repo_count=len({p["repo_id"] for p in prs}), last_hook=last_hook, last_scan=last_scan,
                           assign_rule=assign_rule)


@app.post("/pulls/<int:pr_id>/reviewers")
def assign_reviewers(pr_id: int):
    if not can_act():
        abort(403)
    chosen = set(request.form.getlist("who"))
    shown = set(request.form.getlist("shown"))
    with db.get_conn() as conn:
        r = actions.reviewers(conn, settings.load(conn), pr_id, add=chosen, remove=shown - chosen,
                              actor=g.user["name"], tell=bool(request.form.get("tell")))
    if r.status == 404:
        abort(404)
    flash(r.message, r.tone)
    if not r.ok or r.tone == "info":
        return redirect(url_for("pulls", assign=pr_id))
    return redirect(url_for("pulls", **{k: v for k, v in request.args.items() if k != "assign"}))


SNOOZE_DAYS = actions.SNOOZE_DAYS


@app.post("/pulls/<int:pr_id>/snooze")
def snooze(pr_id: int):
    if not can_act():
        abort(403)
    with db.get_conn() as conn:
        r = actions.snooze(conn, pr_id, request.form.get("days", type=int), g.user["name"])
    if r.status == 404:
        abort(404)
    flash(r.message, r.tone)
    return redirect(url_for("pulls", **{k: v for k, v in request.args.items()}) + "#snooze")


# ─── Metrics ────────────────────────────────────────────────────────────────

@app.get("/metrics")
def metrics_page():
    days = request.args.get("days", type=int)
    days = days if days in dict(metrics.PERIODS) else 30
    repo = request.args.get("repo", "")
    with db.get_conn() as conn:
        m = metrics.compute(conn, days, repo)
        repos = db.rows(conn, "SELECT full_name, name FROM repos WHERE included ORDER BY name")
    return render_template("metrics.html", m=m, periods=metrics.PERIODS, days=days, repo=repo, repos=repos)


# ─── Repositories ───────────────────────────────────────────────────────────

@app.get("/repos")
def repos_page():
    with db.get_conn() as conn:
        values = settings.load(conn)
        rows = repos_mod.overview(conn, values)
    flagged = {k: sum(1 for r in rows if any(f["key"] == k for f in r["flags"])) for k in repohealth.FLAGS}
    return render_template("repos.html", rows=rows, flagged=flagged, flag_names=repohealth.FLAGS)


@app.get("/repos/<owner>/<name>")
def repo_page(owner: str, name: str):
    days = request.args.get("days", type=int)
    days = days if days in dict(metrics.PERIODS) else 90
    with db.get_conn() as conn:
        values = settings.load(conn)
        d = repos_mod.detail(conn, values, f"{owner}/{name}", days)
    if not d:
        abort(404)
    return render_template("repo.html", d=d, r=d["repo"], days=days, periods=metrics.PERIODS,
                           outcomes=workflows.OUTCOMES)


# ─── Workflows ──────────────────────────────────────────────────────────────

WF_SHOW = (("all", "All"), ("problems", "Needs attention"), ("scheduled", "Scheduled"))


@app.get("/workflows")
def workflows_page():
    days = request.args.get("days", type=int)
    days = days if days in dict(workflows.PERIODS) else 14
    repo = request.args.get("repo", "")
    show = request.args.get("show", "all")
    show = show if show in dict(WF_SHOW) else "all"
    with db.get_conn() as conn:
        values = settings.load(conn)
        w = workflows.load(conn, values, days, repo)
        repos = db.rows(conn, """SELECT DISTINCT r.full_name, r.name FROM repos r JOIN workflows w ON w.repo_id = r.id
                                  WHERE r.included ORDER BY r.name""")
        rule_on = {k: v["enabled"] for k, v in rules.load(conn).items() if k.startswith("wf_")}
    if show != "all":
        keep = (lambda r: r["problems"]) if show == "problems" else (lambda r: r["crons"])
        for grp in w["groups"]:
            grp["rows"] = [r for r in grp["rows"] if keep(r)]
        w["groups"] = [grp for grp in w["groups"] if grp["rows"]]
    tz = rules.work_hours(values).tz
    return render_template("workflows.html", w=w, periods=workflows.PERIODS, days=days, repo=repo, repos=repos,
                           show=show, shows=WF_SHOW, outcomes=workflows.OUTCOMES, rule_on=rule_on,
                           local=lambda t: t.astimezone(tz) if t else None)


# ─── My work ────────────────────────────────────────────────────────────────

@app.get("/me")
def my_work():
    login = (g.user.get("github_login") or "").lower()
    work = morning = None
    if login:
        with db.get_conn() as conn:
            work = data.my_work(conn, login, settings.load(conn))
            morning = actions.morning_status(conn, login)
    return render_template("me.html", login=login, w=work, via_github=g.user.get("via_github"), morning=morning)


@app.post("/me/morning")
def my_morning():
    with db.get_conn() as conn:
        action = request.form.get("action", "")
        login = g.user.get("github_login") or ""
        # Save what's on the form either way, so "Send me one now" tries a URL just pasted.
        r = actions.set_morning(conn, login, {"on": True, "off": False}.get(action), g.user["name"],
                                to=request.form.get("to") or None, teams_url=request.form.get("teams_url"),
                                remove_teams=bool(request.form.get("remove_teams")), user_id=g.user["id"])
        if action == "test" and r.ok:
            r = actions.morning_now(conn, settings.load(conn), login, user_id=g.user["id"])
    flash(r.message, r.tone)
    return redirect(url_for("my_work") + "#morning")


@app.post("/me/login")
def my_login():
    with db.get_conn() as conn:
        r = actions.set_my_login(conn, g.user, request.form.get("login", ""))
    flash(r.message, r.tone)
    return redirect(url_for("my_work"))


# ─── API tokens ─────────────────────────────────────────────────────────────

def connect_info(values: dict) -> dict:
    """What the CLI and an MCP client need to reach this Branchwarden: its address, and while
    its certificate is self-signed, the fingerprint to pin (otherwise the system trusts it).
    `MCP_PUBLIC_URL` is the published address of the optional HTTP service; the dashboard
    can't see that service, so it's an option to show, not a claim that it's running."""
    url = (settings.get(values, "PUBLIC_URL") or request.url_root).rstrip("/")
    mcp_url = os.getenv("MCP_PUBLIC_URL", "").strip().rstrip("/")
    parsed = urlparse(mcp_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        mcp_url = ""          # an unset or malformed address mustn't render a command
    fingerprint = None
    if tls.enabled():
        try:
            info = tls.describe()
            fingerprint = info["fingerprint"] if info["self_signed"] else None
        except (OSError, ValueError):
            fingerprint = None
    return {"url": url, "fingerprint": fingerprint, "mcp_url": mcp_url}


@app.get("/me/tokens")
def my_tokens(new_token: Optional[dict] = None):
    with db.get_conn() as conn:
        tokens = apitokens.mine(conn, g.user["id"])
        connect = connect_info(settings.load(conn))
    return render_template("tokens.html", tokens=tokens, new_token=new_token, connect=connect)


@app.post("/me/tokens")
def token_create():
    days = request.form.get("expires_days", type=int)
    with db.get_conn() as conn:
        row, token = apitokens.create(conn, request.form.get("name", ""), request.form.get("scope", "write"),
                                      g.user["name"], user_id=g.user["id"], expires_days=days)
    if not row:
        flash(token, "bad")
        return redirect(url_for("my_tokens"))
    return my_tokens(new_token={"name": row["name"], "token": token})


@app.post("/me/tokens/<int:token_id>/revoke")
def token_revoke(token_id: int):
    with db.get_conn() as conn:
        done = apitokens.revoke(conn, token_id, g.user["name"], user_id=g.user["id"])
    flash("Token revoked: it stops working straight away." if done else "No such token of yours.", "ok" if done else "bad")
    return redirect(url_for("my_tokens"))


# ─── MVP ────────────────────────────────────────────────────────────────────

@app.get("/mvp")
def mvp_page():
    period = "prev" if request.args.get("period") == "prev" else "this"
    with db.get_conn() as conn:
        result = mvp.compute(conn, period)
        names = {p["login"]: p["name"] for p in db.rows(conn, "SELECT login, name FROM people WHERE name <> ''")}
        app_on = db.one(conn, "SELECT COUNT(*) AS n FROM webhook_log WHERE event = 'delete' AND status = 202 "
                              "AND received_at > NOW() - INTERVAL '30 days'")["n"] > 0
        repo_count = db.one(conn, "SELECT COUNT(*) AS n FROM repos WHERE included")["n"]
        post = rules.load(conn)["mvp"]
    return render_template("mvp.html", r=result, period=period, names=names, app_on=app_on,
                           repo_count=repo_count, post=post)


# ─── Branches ───────────────────────────────────────────────────────────────

@app.get("/branches")
def branches():
    now = datetime.now(timezone.utc)
    tab = "left" if request.args.get("tab") == "left" else "nopr"
    q = request.args.get("q", "").strip().lower()
    repo = request.args.get("repo", "")
    with db.get_conn() as conn:
        values = settings.load(conn)
        default_days = settings.number(values, "STALE_DAYS", 30)
        days = request.args.get("days", type=int) or default_days
        view = {**values, "STALE_DAYS": str(days)}
        found = data.classified_branches(conn, view, now=now)
        total = db.one(conn, "SELECT COUNT(*) AS n FROM branches b JOIN repos r ON r.id = b.repo_id WHERE r.included")["n"]
        ignored = db.rows(conn, """SELECT i.*, r.full_name, r.name AS repo_name FROM ignored_branches i
                                     JOIN repos r ON r.id = i.repo_id ORDER BY r.name, i.name""")
        digest = rules.load(conn)["digest"]
        chan_names = {c["id"]: c["name"] for c in db.rows(conn, "SELECT id, name FROM channels")}
        digest_to = [c["name"] for c in notify.channels_for(conn, str(digest["params"].get("target", "all")))]
    repos = sorted({(b["full_name"], b["repo_name"]) for b in found}, key=lambda r: r[1])
    if repo:
        found = [b for b in found if b["full_name"] == repo]
    if q:
        found = [b for b in found if q in b["name"].lower() or q in b["full_name"] or q in (b["last_committer"] or "").lower()]
    nopr = [b for b in found if b["status"] in ("stale", "active")]
    left = [b for b in found if b["status"] in ("left_merged", "left_closed", "pushed_after_merge")]
    stale = [b for b in nopr if b["status"] == "stale"]
    nopr.sort(key=lambda b: (b["status"] != "stale", -(b["age_days"] or 0)))
    left.sort(key=lambda b: b["pr_merged_at"] or b["pr_closed_at"] or now)
    return render_template("branches.html", tab=tab, rows=nopr if tab == "nopr" else left, nopr=nopr, left=left,
                           stale=stale, days=days, default_days=default_days, total=total, q=q, repo=repo,
                           repos=repos, ignored=ignored, never=settings.split_list(settings.get(values, "NEVER_FLAG")),
                           left_merged=sum(1 for b in left if b["status"] != "left_closed"),
                           left_closed=sum(1 for b in left if b["status"] == "left_closed"),
                           digest=digest, digest_to=digest_to,
                           digest_target=rules.target_label(str(digest["params"].get("target", "all")), chan_names))


def _back_or(fallback: str) -> str:
    """Where to go after a form post. Only a path on this site is accepted; anything else goes to the fallback page."""
    back = request.form.get("back") or ""
    if back.startswith("/") and not back.startswith("//") and "\\" not in back and back.isprintable():
        return back
    return url_for(fallback)


@app.post("/branches/<int:branch_id>/ignore")
def ignore_branch(branch_id: int):
    if not can_act():
        abort(403)
    with db.get_conn() as conn:
        r = actions.ignore_branch(conn, branch_id, g.user["name"])
    if r.status == 404:
        abort(404)
    flash(r.message, r.tone)
    return redirect(_back_or("branches"))


@app.post("/branches/ignored/<int:repo_id>/<path:name>/remove")
def unignore_branch(repo_id: int, name: str):
    if not can_act():
        abort(403)
    with db.get_conn() as conn:
        r = actions.unignore_branch(conn, repo_id, name, g.user["name"])
    flash(r.message, r.tone if r.ok else "info")
    return redirect(url_for("branches", show="ignored") + "#ignored")


# ─── Deliveries and scans ───────────────────────────────────────────────────

@app.get("/deliveries")
def deliveries():
    """Old address: Deliveries now lives under Settings."""
    return redirect(url_for("admin.deliveries", **request.args))


@app.post("/scan")
def scan_now():
    if not can_act():
        abort(403)
    with db.get_conn() as conn:
        r = actions.scan(conn, g.user["name"])
    flash(r.message, r.tone)
    return redirect(_back_or("index"))


# ─── GitHub webhooks ────────────────────────────────────────────────────────

@app.post("/github/webhook")
def github_webhook():
    body = request.get_data()
    event = request.headers.get("X-GitHub-Event", "")
    with db.get_conn() as conn:
        secret = settings.load(conn).get("GITHUB_WEBHOOK_SECRET", "")
        if not verify_signature(secret, body, request.headers.get("X-Hub-Signature-256", "")):
            db.execute(conn, "INSERT INTO webhook_log (event, status) VALUES (%s, 401)", (event or "?",))
            return {"error": "bad or missing signature"}, 401
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return {"error": "not JSON"}, 400
        repo = ((payload.get("repository") or {}).get("full_name") or "").lower()
        action = payload.get("action")
        status = 204
        if event == "ping":
            status = 200
        elif event in WEBHOOK_EVENTS and repo:
            if event == "delete" and payload.get("ref_type") == "branch" and payload.get("ref"):
                db.record_deletion(conn, repo, payload["ref"], (payload.get("sender") or {}).get("login"))
            db.request_scan(conn, repo, f"webhook {event}{'.' + action if action else ''}")
            status = 202
        db.execute(conn, "INSERT INTO webhook_log (event, action, repo, status) VALUES (%s, %s, %s, %s)",
                   (event or "?", action, repo or None, status))
        db.execute(conn, "DELETE FROM webhook_log WHERE received_at < NOW() - INTERVAL '14 days'")
    return ({"ok": True}, status) if status != 204 else ("", 204)


@app.get("/metrics/prometheus")
def prometheus():
    """For Prometheus: an API token with read access (a read-only service token, usually)."""
    insecure_ok = os.getenv("BRANCHWARDEN_INSECURE_HTTP", "").lower() in ("1", "true", "yes")
    plain = lambda text, status: Response(text + "\n", status, mimetype="text/plain")  # noqa: E731
    if not request.is_secure and not insecure_ok:
        return plain("Use HTTPS.", 403)
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if api_failures_exceeded(request.remote_addr):
        return plain("Too many bad tokens from this address: wait a minute.", 429)
    with db.get_conn() as conn:
        who = apitokens.authenticate(conn, token) if token else None
    if token and not who:
        api_failures_exceeded(request.remote_addr, add=True)
    if not who or not access.allowed(who["role"], "read", who["scope"]):
        resp = plain("Send an API token: Authorization: Bearer bwt_… (a read-only service token, "
                     "from Settings › Users and access).", 401)
        resp.headers["WWW-Authenticate"] = 'Bearer realm="branchwarden"'
        return resp
    resp = Response(prom.cached(), mimetype="text/plain")
    resp.headers["Content-Type"] = "text/plain; version=0.0.4; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/healthz")
def healthz():
    try:
        with db.get_conn() as conn:
            db.one(conn, "SELECT 1 AS x")
    except Exception:
        return {"ok": False, "version": VERSION}, 503
    return {"ok": True, "version": VERSION}


def configure_app() -> None:
    problem = settings.secret_key_problem()
    if problem:
        raise SystemExit(problem)
    app.secret_key = settings.session_key()
    for _ in range(30):
        try:
            db.init_schema()
            break
        except Exception as exc:  # the database may still be starting
            log.info("Waiting for the database (%s)", type(exc).__name__)
            time.sleep(2)
    settings.bootstrap()
    with db.get_conn() as conn:
        rules.seed(conn)
        settings.reseal(conn)


if __name__ == "__main__":
    configure_app()
    app.run(host="0.0.0.0", port=int(os.getenv("DASHBOARD_PORT", "8080")))
