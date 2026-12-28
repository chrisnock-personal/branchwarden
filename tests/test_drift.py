"""Open issues a merged PR already mentions (#53): sample timelines, no network."""

import drift
from github import GitHubError

REPO = "Owner/Repo"
REPO_URL = "https://api.github.com/repos/owner/repo"


def xref(number, *, merged=True, body="Refs the work", repo_url=REPO_URL, kind="pr"):
    issue = {"number": number, "html_url": f"https://github.com/owner/repo/pull/{number}",
             "title": f"PR {number}", "body": body, "repository_url": repo_url}
    if kind == "pr":
        issue["pull_request"] = {"merged_at": "2026-12-20T10:00:00Z" if merged else None}
    return {"event": "cross-referenced", "source": {"issue": issue}}


def test_a_merged_pr_that_mentions_the_issue_is_found():
    found = drift.mentions_from_timeline([xref(9)], REPO, 3)
    assert [m.pr_number for m in found] == [9]
    assert found[0].closing is False


def test_a_closing_word_is_marked():
    found = drift.mentions_from_timeline([xref(9, body="Closes #3 and more")], REPO, 3)
    assert found[0].closing is True


def test_a_closing_word_for_another_issue_does_not_count():
    found = drift.mentions_from_timeline([xref(9, body="Closes #30")], REPO, 3)
    assert found[0].closing is False


def test_an_unmerged_pr_is_skipped():
    assert drift.mentions_from_timeline([xref(9, merged=False)], REPO, 3) == []


def test_another_repository_is_skipped():
    other = xref(9, repo_url="https://api.github.com/repos/someone/else")
    assert drift.mentions_from_timeline([other], REPO, 3) == []


def test_an_issue_mention_that_is_not_a_pr_is_skipped():
    assert drift.mentions_from_timeline([xref(9, kind="issue")], REPO, 3) == []


def test_other_timeline_events_are_ignored_and_a_pr_is_listed_once():
    events = [{"event": "labeled"}, xref(9), xref(9)]
    assert [m.pr_number for m in drift.mentions_from_timeline(events, REPO, 3)] == [9]


def test_ignore_list_reads_refs_and_skips_comments():
    keys = drift.ignored_keys(["# checked by hand", "Owner/Repo#3", "", "  owner/repo#4  "])
    assert keys == {"owner/repo#3", "owner/repo#4"}


class FakeClient:
    """Serves `paged` from a dict; a path that is not listed raises like a missing permission."""

    def __init__(self, pages, error_status=None):
        self.pages = pages
        self.error_status = error_status
        self.calls = []

    def paged(self, path, limit=1000, key="installations"):
        self.calls.append(path)
        if self.error_status:
            raise GitHubError("Resource not accessible by integration", self.error_status)
        for prefix, value in self.pages.items():
            if path.startswith(prefix):
                return value
        return []


ISSUES = [
    {"number": 3, "title": "Old bug", "html_url": "https://github.com/owner/repo/issues/3"},
    {"number": 4, "title": "Already ignored", "html_url": "https://github.com/owner/repo/issues/4"},
    {"number": 5, "title": "A pull request", "html_url": "x", "pull_request": {}},
]


def test_scan_lists_issues_with_links_and_never_closes_anything():
    client = FakeClient({
        "/repos/Owner/Repo/issues?state=open": ISSUES,
        "/repos/Owner/Repo/issues/3/timeline": [xref(9, body="Closes #3")],
        "/repos/Owner/Repo/issues/4/timeline": [xref(10)],
    })
    result = drift.scan(client, REPO, ignored={"owner/repo#4"})
    assert result["checked"] is True
    assert [r.number for r in result["rows"]] == [3]
    assert not any(call.startswith(("PATCH", "POST")) for call in client.calls)
    assert all("/issues/4/timeline" not in call for call in client.calls)   # ignored: not read
    assert all("/issues/5/" not in call for call in client.calls)           # PR: not read as issue


def test_scan_without_the_issues_permission_says_not_checked():
    result = drift.scan(FakeClient({}, error_status=403), REPO)
    assert result == {"checked": False, "reason": "not checked: the app needs Issues: read "
                                                  "for this repository", "rows": []}


def test_other_errors_still_raise():
    import pytest
    with pytest.raises(GitHubError):
        drift.scan(FakeClient({}, error_status=500), REPO)


def test_lines_are_plain_links_and_say_nothing_was_closed():
    result = {"checked": True, "reason": "", "rows": [
        drift.Row(3, "Old bug", "https://github.com/owner/repo/issues/3",
                  [drift.Mention(9, "https://github.com/owner/repo/pull/9", "PR 9", True)])]}
    text = "\n".join(drift.lines(REPO, result))
    assert "1 open issue(s) a merged pull request mentions" in text
    assert "- #3 Old bug https://github.com/owner/repo/issues/3; PR #9 (closing word)" in text
    assert "close them by hand" in text


def test_lines_for_unchecked_and_empty_results():
    assert drift.lines(REPO, {"checked": False, "reason": "not checked: x", "rows": []}) == [
        "Owner/Repo: not checked: x"]
    assert drift.lines(REPO, {"checked": True, "reason": "", "rows": []}) == [
        "Owner/Repo: no open issue has a merged pull request mentioning it"]
