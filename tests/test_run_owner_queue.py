"""Tests for orchestrator.run_owner_queue (mctlhq/mctl-agents#907)."""
from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from orchestrator import run_owner_queue as q
from orchestrator.scout.telegram import TelegramError

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def _status(root: Path, service: str, issue: int, *, status: str = "proposed", age_h: int = 24) -> None:
    d = root / service / "proposals" / f"issue-{issue}-x"
    d.mkdir(parents=True)
    stamp = (NOW - timedelta(hours=age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (d / ".status.yaml").write_text(
        f"status: {status}\nupdated_at: '{stamp}'\nsource:\n"
        f"  url: https://github.com/mctlhq/{service}/issues/{issue}\n"
    )


def _pr(number: int, *, state: str | None = "SUCCESS", mergeable: str = "MERGEABLE", decision: str = "") -> dict:
    return {
        "number": number,
        "url": f"https://github.com/mctlhq/mctl-api/pull/{number}",
        "createdAt": "2026-12-18T12:00:00Z",
        "mergeable": mergeable,
        "reviewDecision": decision,
        "repository": {"nameWithOwner": "mctlhq/mctl-api"},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state} if state else None}}]},
    }


class FakeGitHub:
    def __init__(
        self, prs: list[dict], closed: set[int] | None = None,
        archived: set[str] | None = None, gone: set[str] | None = None,
    ) -> None:
        self.prs = prs
        self.closed = closed or set()
        self.archived = archived or set()
        self.gone = gone or set()
        self.queries: list[str] = []

    def __call__(self, query: str, variables: dict[str, str]) -> dict:
        self.queries.append(query)
        if "search(" in query:
            return {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.prs}}
        data = {}
        for part in query.split("query { ", 1)[1].split(": repository(")[1:]:
            index = len(data)
            number = int(part.split("issue(number: ")[1].split(")")[0])
            repo = part.split('name: "')[1].split('"')[0]
            if repo in self.gone:
                data[f"i{index}"] = None
                continue
            data[f"i{index}"] = {
                "isArchived": repo in self.archived,
                "issue": {"state": "CLOSED" if number in self.closed else "OPEN"},
            }
        return data


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (q.CHAT_ENV, q.TOKEN_CREDENTIAL, f"{q.TOKEN_CREDENTIAL}_FILE", "STATE_DIR"):
        monkeypatch.delenv(name, raising=False)


def test_digest_lists_waiting_approvals_and_ready_prs(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1, age_h=24)
    _status(tmp_path, "mctl-api", 2, age_h=150)  # closest to expiry
    _status(tmp_path, "mctl-api", 3, age_h=400)  # loop window passed
    _status(tmp_path, "mctl-api", 4)  # source issue closed
    _status(tmp_path, "mctl-api", 5, status="merged")
    github = FakeGitHub(
        [_pr(10), _pr(11, state="FAILURE"), _pr(12, state=None), _pr(13, mergeable="CONFLICTING"),
         _pr(14, decision="CHANGES_REQUESTED")],
        closed={4},
    )

    assert q.run(dry_run=True, state_root=tmp_path, graphql=github, now=NOW) == 0

    out = capsys.readouterr().out
    assert "Approvals inside the 7d window:</b> 2" in out
    assert out.index("mctl-api#2<") < out.index("mctl-api#1<")
    assert "waiting 6d, expires in ~18h" in out
    assert "Older than the 7d loop window, issue still open: 1" in out
    assert "mctl-api#3<" not in out and "mctl-api#4<" not in out and "mctl-api#5<" not in out
    assert "Green agent PRs to review or merge:</b> 1" in out and "mctl-api#10<" in out
    assert "Green but changes requested: 1" in out
    assert "Not green or not mergeable: 3" in out
    assert "mutation" not in " ".join(github.queries)


def test_unread_lists_are_unknown_not_empty(tmp_path, env, capsys):
    def broken(query: str, variables: dict[str, str]) -> dict:
        raise q.QueueReadError("boom")

    _status(tmp_path, "mctl-api", 1)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=broken, now=NOW) == 1
    out = capsys.readouterr().out
    assert "Approvals:</b> UNKNOWN" in out
    assert "Green agent PRs to review or merge:</b> UNKNOWN" in out


def test_missing_source_issue_does_not_void_the_list(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)
    _status(tmp_path, "mctl-api", 2)

    def github(query: str, variables: dict[str, str]) -> dict:
        if "search(" in query:
            return FakeGitHub([])(query, variables)
        return {
            "i0": {"isArchived": False, "issue": {"state": "OPEN"}},
            "i1": {"isArchived": False, "issue": None},
        }

    assert q.run(dry_run=True, state_root=tmp_path, graphql=github, now=NOW) == 1
    out = capsys.readouterr().out
    assert "INCOMPLETE, at least 1" in out and "Source issue or repository not visible on GitHub: 1" in out


@pytest.mark.parametrize(
    ("stdout", "code", "ok"),
    [
        ('{"data": {"a": null}, "errors": [{"type": "NOT_FOUND", "path": ["i0"]}]}', 1, True),
        ('{"data": {"a": null}, "errors": [{"type": "NOT_FOUND", "path": ["search", "nodes"]}]}', 1, False),
        ('{"data": {"a": null}, "errors": [{"type": "RATE_LIMITED"}]}', 1, False),
        ('{"data": {}}', 1, False),
        ('{"message": "Bad credentials"}', 1, False),
        ("", 1, False),
    ],
)
def test_gh_graphql_accepts_only_not_found_errors(monkeypatch, stdout, code, ok):
    monkeypatch.setattr(q, "run_capturing", lambda cmd, **kw: subprocess.CompletedProcess(cmd, code, stdout, ""))
    if ok:
        assert q.gh_graphql("query {}", {}) == {"a": None}
    else:
        with pytest.raises(q.QueueReadError):
            q.gh_graphql("query {}", {})


def test_missing_state_dir_is_unknown(env, capsys):
    assert q.run(dry_run=True, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Approvals:</b> UNKNOWN" in capsys.readouterr().out


@pytest.mark.parametrize("content", ["- not a mapping\n", "status: [\n", ""])
def test_unparsable_status_file_makes_the_list_incomplete(tmp_path, env, capsys, content):
    d = tmp_path / "mctl-api" / "proposals" / "bad"
    d.mkdir(parents=True)
    (d / ".status.yaml").write_text(content)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    out = capsys.readouterr().out
    assert "INCOMPLETE, at least 0" in out and "Status files not readable: 1" in out


def test_unlistable_proposals_directory_is_unknown(tmp_path, env, capsys, monkeypatch):
    _status(tmp_path, "mctl-api", 1)
    real = q.os.listdir
    calls = []

    def listdir(fd):
        calls.append(fd)
        if len(calls) == 2:  # the first listing is the state root, the second proposals/
            raise PermissionError(13, "denied")
        return real(fd)

    monkeypatch.setattr(q.os, "listdir", listdir)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Approvals:</b> UNKNOWN" in capsys.readouterr().out


def test_send_needs_both_settings(tmp_path, env):
    sent: list = []
    assert q.run(state_root=tmp_path, graphql=FakeGitHub([]), now=NOW, send=lambda *a: sent.append(a)) == 1
    assert not sent


def test_send_once_and_report_failure(tmp_path, env, monkeypatch):
    monkeypatch.setenv(q.CHAT_ENV, "42")
    monkeypatch.setenv(q.TOKEN_CREDENTIAL, "t")
    sent: list = []
    assert q.run(state_root=tmp_path, graphql=FakeGitHub([]), now=NOW, send=lambda *a: sent.append(a)) == 0
    assert len(sent) == 1 and sent[0][1] == "42"

    def refuse(*args):
        raise TelegramError("sendMessage failed")

    assert q.run(state_root=tmp_path, graphql=FakeGitHub([]), now=NOW, send=refuse) == 1


def test_long_queue_fits_one_telegram_message():
    items = [q.Approval("https://github.com/mctlhq/" + "r" * 100 + f"/issues/{n}", "r" * 100, NOW)
             for n in range(100)]
    prs = q.PullRequests([q.ReadyPR(i.url, i.label, NOW) for i in items])
    text = q.render(q.Approvals(items), prs, NOW)
    assert len(text) <= q.TELEGRAM_LIMIT
    assert "… and " in text and text.count("<a ") == text.count("</a>")


def test_pull_requests_are_paged_and_bounded():
    def pages(query: str, variables: dict[str, str]) -> dict:
        second = variables.get("cursor") == "c1"
        return {"search": {
            "pageInfo": {"hasNextPage": not second, "endCursor": "c1"},
            "nodes": [_pr(2 if second else 1)],
        }}

    assert [p.label for p in q.read_pull_requests(pages).ready] == ["mctl-api#1", "mctl-api#2"]

    def endless(query: str, variables: dict[str, str]) -> dict:
        return {"search": {"pageInfo": {"hasNextPage": True, "endCursor": "c"}, "nodes": []}}

    capped = q.read_pull_requests(endless)
    assert not capped.complete


def test_unknown_mergeability_is_not_reported_as_not_green():
    prs = q.read_pull_requests(FakeGitHub([_pr(1, mergeable="UNKNOWN")]))
    assert (prs.mergeability_pending, prs.not_green, prs.ready) == (1, 0, [])
    assert "mergeability not computed yet: 1" in q.render(q.Approvals(), prs, NOW)


def test_issue_states_are_read_in_batches(tmp_path):
    for n in range(1, 61):
        _status(tmp_path, "mctl-api", n)
    github = FakeGitHub([], closed={55})
    kept = q.keep_open_issues(q.read_proposed(tmp_path), github)
    assert len(github.queries) == 2
    assert len(kept.open_items) == 59
    assert not any(i.label == "mctl-api#55" for i in kept.open_items)


def test_unexpected_issue_shape_is_unknown_not_a_crash(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)

    def odd(query: str, variables: dict[str, str]) -> dict:
        if "search(" in query:
            return FakeGitHub([])(query, variables)
        return {"i0": {"issue": {"title": "no state"}}}

    assert q.run(dry_run=True, state_root=tmp_path, graphql=odd, now=NOW) == 1
    assert "Approvals:</b> UNKNOWN" in capsys.readouterr().out


def test_undated_proposal_makes_the_list_incomplete(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)
    status = tmp_path / "mctl-api" / "proposals" / "issue-1-x" / ".status.yaml"
    status.write_text(status.read_text().replace("updated_at:", "other:"))
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "INCOMPLETE, at least 0" in capsys.readouterr().out


def test_pull_request_awaiting_review_says_so():
    prs = q.read_pull_requests(FakeGitHub([_pr(1, decision="REVIEW_REQUIRED"), _pr(2, decision="APPROVED")]))
    text = q.render(q.Approvals(), prs, NOW)
    assert "#1</a> open 24h, review required" in text
    assert "#2</a> open 24h\n" in text + "\n"


_END_OF_TIME = (
    "status: proposed\nupdated_at: '9999-12-31T00:00:00Z'\n"
    "source:\n  url: https://github.com/mctlhq/mctl-api/issues/1\n"
)


_BAD_STATUSES = [
    "status: [proposed]\n",
    "status: 7\n",
    "status: '   '\n",
    "status: 'proposed '\n",
    "status: Proposed\n",
    _END_OF_TIME,
]


@pytest.mark.parametrize("body", _BAD_STATUSES)
def test_malformed_status_makes_the_list_incomplete(tmp_path, env, capsys, body):
    d = tmp_path / "mctl-api" / "proposals" / "bad"
    d.mkdir(parents=True)
    (d / ".status.yaml").write_text(body)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "INCOMPLETE" in capsys.readouterr().out


def test_dangling_status_symlink_is_unreadable_but_a_missing_one_is_not(tmp_path, env, capsys):
    broken = tmp_path / "mctl-api" / "proposals" / "broken"
    empty = tmp_path / "mctl-api" / "proposals" / "empty"
    broken.mkdir(parents=True)
    empty.mkdir(parents=True)
    (broken / ".status.yaml").symlink_to(tmp_path / "nowhere")
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_dangling_proposals_symlink_is_unknown(tmp_path, env, capsys):
    service = tmp_path / "mctl-api"
    service.mkdir()
    (service / "proposals").symlink_to(tmp_path / "nowhere")
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Approvals:</b> UNKNOWN" in capsys.readouterr().out


def test_status_lookup_denied_is_unreadable_not_absent(tmp_path, env, capsys, monkeypatch):
    _status(tmp_path, "mctl-api", 1)
    real = q.os.lstat

    def lstat(path, **kwargs):
        if str(path).endswith(".status.yaml"):
            raise PermissionError(13, "denied")
        return real(path, **kwargs)

    monkeypatch.setattr(q.os, "lstat", lstat)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_issue_number_with_leading_zero_is_unreadable(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)
    status = tmp_path / "mctl-api" / "proposals" / "issue-1-x" / ".status.yaml"
    status.write_text(status.read_text().replace("/issues/1", "/issues/01"))
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_dangling_service_symlink_is_unknown(tmp_path, env, capsys):
    (tmp_path / "mctl-api").symlink_to(tmp_path / "nowhere")
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Approvals:</b> UNKNOWN" in capsys.readouterr().out


def test_dangling_proposal_directory_symlink_is_unreadable(tmp_path, env, capsys):
    proposals = tmp_path / "mctl-api" / "proposals"
    proposals.mkdir(parents=True)
    (proposals / "slug").symlink_to(tmp_path / "nowhere")
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_issue_number_beyond_graphql_int_is_unreadable(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)
    status = tmp_path / "mctl-api" / "proposals" / "issue-1-x" / ".status.yaml"
    status.write_text(status.read_text().replace("/issues/1", "/issues/2147483648"))
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_unexpected_graphql_shapes_are_unknown(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)

    def odd(query: str, variables: dict[str, str]) -> dict:
        if "search(" in query:
            return {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": {}}}
        return {"i0": {"issue": {"state": None}}}

    assert q.run(dry_run=True, state_root=tmp_path, graphql=odd, now=NOW) == 1
    out = capsys.readouterr().out
    assert "Approvals:</b> UNKNOWN" in out and "Green agent PRs to review or merge:</b> UNKNOWN" in out


def test_symlink_through_a_regular_file_is_unreadable(tmp_path, env, capsys):
    proposals = tmp_path / "mctl-api" / "proposals"
    proposals.mkdir(parents=True)
    (tmp_path / "file").write_text("x")
    (proposals / "slug").symlink_to(tmp_path / "file" / "child")
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_proposal_symlink_to_a_regular_file_is_unreadable(tmp_path, env, capsys):
    proposals = tmp_path / "mctl-api" / "proposals"
    proposals.mkdir(parents=True)
    (tmp_path / "file").write_text("x")
    (proposals / "slug").symlink_to(tmp_path / "file")
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([]), now=NOW) == 1
    assert "Status files not readable: 1" in capsys.readouterr().out


def test_a_plain_file_among_proposals_is_not_a_proposal(tmp_path):
    proposals = tmp_path / "mctl-api" / "proposals"
    proposals.mkdir(parents=True)
    (proposals / "README").write_text("x")
    assert q.read_proposed(tmp_path).unreadable == 0


def test_page_state_that_is_not_a_boolean_is_a_failed_read():
    def page(query: str, variables: dict[str, str]) -> dict:
        return {"search": {"pageInfo": {"hasNextPage": None, "endCursor": None}, "nodes": [_pr(1)]}}

    with pytest.raises(q.QueueReadError):
        q.read_pull_requests(page)


def test_a_pull_request_without_a_commit_list_is_a_failed_read():
    broken = _pr(1)
    broken["commits"]["nodes"] = None
    with pytest.raises(q.QueueReadError):
        q.read_pull_requests(FakeGitHub([broken]))


def test_walk_is_anchored_to_the_directories_it_listed(tmp_path, monkeypatch):
    _status(tmp_path, "mctl-api", 1)
    proposals = tmp_path / "mctl-api" / "proposals"
    real = q.os.listdir
    calls = []

    def swap_after_listing(fd):
        names = real(fd)
        calls.append(names)
        if len(calls) == 2:  # proposals/ was just listed
            proposals.rename(tmp_path / "moved")
            proposals.mkdir()  # an empty directory takes the old path
        return names

    monkeypatch.setattr(q.os, "listdir", swap_after_listing)
    assert len(q.read_proposed(tmp_path).open_items) == 1


def test_proposal_that_vanishes_after_listing_is_unreadable_not_silent(tmp_path, monkeypatch):
    _status(tmp_path, "mctl-api", 1)
    slug = next((tmp_path / "mctl-api" / "proposals").iterdir())
    real = q.os.listdir
    calls = []

    def remove_after_listing(fd):
        names = real(fd)
        calls.append(names)
        if len(calls) == 2:
            for child in slug.iterdir():
                child.unlink()
            slug.rmdir()
        return names

    monkeypatch.setattr(q.os, "listdir", remove_after_listing)
    result = q.read_proposed(tmp_path)
    assert result.unreadable == 1 and result.open_items == []


def test_a_later_page_failure_keeps_the_earlier_pages_as_incomplete(tmp_path, env, capsys):
    def pages(query: str, variables: dict[str, str]) -> dict:
        if variables.get("cursor") == "c1":
            raise q.QueueReadError("timeout")
        return {"search": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [_pr(1)]}}

    prs = q.read_pull_requests(pages)
    assert [p.label for p in prs.ready] == ["mctl-api#1"] and not prs.complete
    assert "INCOMPLETE, at least 1" in q.render(q.Approvals(), prs, NOW)


def test_a_later_issue_batch_failure_keeps_the_earlier_batches_as_incomplete(tmp_path):
    for n in range(1, 61):
        _status(tmp_path, "mctl-api", n)
    ok = FakeGitHub([])
    calls = []

    def flaky(query: str, variables: dict[str, str]) -> dict:
        calls.append(query)
        if len(calls) == 2:
            raise q.QueueReadError("timeout")
        return ok(query, variables)

    result = q.keep_open_issues(q.read_proposed(tmp_path), flaky)
    assert len(result.open_items) == 50 and result.unchecked == 10 and not result.complete
    assert "Source issue state not fetched: 10" in q.render(result, q.PullRequests(), NOW)


@pytest.mark.parametrize("rollup", [{}, "", [], {"state": None}, "SUCCESS"])
def test_a_malformed_check_rollup_is_a_failed_read(rollup):
    broken = _pr(1)
    broken["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = rollup
    with pytest.raises(q.QueueReadError):
        q.read_pull_requests(FakeGitHub([broken]))


def test_archived_repository_is_skipped_not_incomplete(tmp_path, env, capsys):
    _status(tmp_path, "mctl-api", 1)
    _status(tmp_path, "mctl-old", 2)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([], archived={"mctl-old"}), now=NOW) == 0
    out = capsys.readouterr().out
    assert "inside the 7d window:</b> 1" in out and "INCOMPLETE" not in out
    assert "Skipped, repository archived: 1" in out


def test_repository_not_visible_to_the_token_is_incomplete_not_skipped(tmp_path, env, capsys):
    # null can mean deleted or just invisible: either way proposals may be lost
    _status(tmp_path, "mctl-api", 1)
    _status(tmp_path, "mctl-openclaw", 3)
    assert q.run(dry_run=True, state_root=tmp_path, graphql=FakeGitHub([], gone={"mctl-openclaw"}), now=NOW) == 1
    out = capsys.readouterr().out
    assert "INCOMPLETE" in out and "repository not visible on GitHub: 1" in out


def test_only_invisible_repositories_is_a_failed_read(tmp_path):
    _status(tmp_path, "mctl-openclaw", 3)
    with pytest.raises(q.QueueReadError):
        q.keep_open_issues(q.read_proposed(tmp_path), FakeGitHub([], gone={"mctl-openclaw"}))


def test_archive_flag_that_is_not_a_boolean_is_a_failed_read(tmp_path):
    _status(tmp_path, "mctl-api", 1)

    def odd(query: str, variables: dict[str, str]) -> dict:
        return {"i0": {"isArchived": None, "issue": {"state": "OPEN"}}}

    with pytest.raises(q.QueueReadError):
        q.keep_open_issues(q.read_proposed(tmp_path), odd)


def test_duplicate_yaml_key_is_unreadable_not_the_last_value(tmp_path):
    path = tmp_path / "mctl-api" / "proposals" / "dup"
    path.mkdir(parents=True)
    (path / ".status.yaml").write_text("status: proposed\nstatus: merged\n")
    result = q.read_proposed(tmp_path)
    assert result.unreadable == 1 and result.open_items == []


def test_status_fifo_is_unreadable_and_does_not_block(tmp_path):
    path = tmp_path / "mctl-api" / "proposals" / "fifo"
    path.mkdir(parents=True)
    os.mkfifo(path / ".status.yaml")
    result = q.read_proposed(tmp_path)  # would hang here without O_NONBLOCK
    assert result.unreadable == 1 and result.open_items == []
