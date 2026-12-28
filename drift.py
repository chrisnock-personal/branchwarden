"""Open issues that a merged pull request already mentions (#53).

Read-only: it lists issues with links for a person to close, and never closes or
changes anything. A mention is not proof the work is done, so a list of ignored
items (`owner/repo#N`) can hide items that were checked by hand.

Needs the GitHub App's Issues: read permission. Without it the scan reports
"not checked" instead of an empty list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from github import Client, GitHubError

# "Closes #12", "fixed: #12", "Resolves #12": GitHub closes the issue on merge.
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#(\d+)\b", re.IGNORECASE)
NO_ACCESS = (401, 403, 404)


@dataclass(frozen=True)
class Mention:
    pr_number: int
    pr_url: str
    pr_title: str
    closing: bool          # the PR used a closing word for this issue


@dataclass
class Row:
    number: int
    title: str
    url: str
    mentions: list[Mention] = field(default_factory=list)


def _repo_of(repository_url: Optional[str]) -> str:
    """'https://api.github.com/repos/o/r' -> 'o/r' (lower case)."""
    if not repository_url or "/repos/" not in repository_url:
        return ""
    return repository_url.split("/repos/", 1)[1].strip("/").lower()


def mentions_from_timeline(events: Iterable[dict], full_name: str, number: int) -> list[Mention]:
    """Merged pull requests of the same repository that the issue's timeline cross-references."""
    found: dict[int, Mention] = {}
    for ev in events:
        if ev.get("event") != "cross-referenced":
            continue
        src = (ev.get("source") or {}).get("issue") or {}
        if "pull_request" not in src or not src.get("number"):
            continue
        if _repo_of(src.get("repository_url")) != full_name.lower():
            continue                       # another repository: not this repo's merged work
        pr = src["pull_request"] or {}
        if not pr.get("merged_at"):
            continue                       # only merged work counts
        body = src.get("body") or ""
        closing = any(int(n) == number for n in CLOSING.findall(body))
        found[src["number"]] = Mention(
            pr_number=src["number"],
            pr_url=src.get("html_url") or "",
            pr_title=src.get("title") or "",
            closing=closing,
        )
    return sorted(found.values(), key=lambda m: m.pr_number)


def ignored_keys(lines: Iterable[str]) -> set[str]:
    """Read the ignore list: one `owner/repo#N` per line; lines starting with '#' are comments."""
    keys = set()
    for raw in lines:
        item = raw.strip()
        if item and not item.startswith("#"):
            keys.add(item.lower())
    return keys


def scan(client: Client, full_name: str, ignored: set[str] = frozenset()) -> dict:
    """Return {'checked': bool, 'reason': str, 'rows': [Row]} for one repository.

    Reads open issues (pull requests are skipped), then each issue's timeline.
    A permission or access error stops the scan and says so; nothing is changed.
    """
    key = full_name.lower()
    rows: list[Row] = []
    try:
        issues = client.paged(f"/repos/{full_name}/issues?state=open", limit=2000)
        for issue in issues:
            if "pull_request" in issue:
                continue
            ref = f"{key}#{issue['number']}"
            if ref in ignored:
                continue
            events = client.paged(f"/repos/{full_name}/issues/{issue['number']}/timeline", limit=2000)
            mentions = mentions_from_timeline(events, full_name, issue["number"])
            if mentions:
                rows.append(Row(issue["number"], issue.get("title") or "", issue.get("html_url") or "",
                                mentions))
    except GitHubError as exc:
        if exc.status in NO_ACCESS:
            return {"checked": False, "reason": "not checked: the app needs Issues: read "
                                                "for this repository", "rows": []}
        raise
    return {"checked": True, "reason": "", "rows": rows}


def lines(full_name: str, result: dict) -> list[str]:
    """Plain text for a digest: one line per issue, links only, nothing closed."""
    if not result["checked"]:
        return [f"{full_name}: {result['reason']}"]
    if not result["rows"]:
        return [f"{full_name}: no open issue has a merged pull request mentioning it"]
    out = [f"{full_name}: {len(result['rows'])} open issue(s) a merged pull request mentions "
           "(close them by hand if the work is done)"]
    for row in result["rows"]:
        prs = ", ".join(
            f"PR #{m.pr_number}{' (closing word)' if m.closing else ''} {m.pr_url}"
            for m in row.mentions)
        out.append(f"- #{row.number} {row.title} {row.url}; {prs}")
    return out
