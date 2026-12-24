"""Unit tests for the issue-poller (``orchestrator.run_issue_poller``).

Phase-5 cutover: the poller no longer calls ``investigate()`` in-process —
it only searches for labelled issues and starts (or attaches to) each one's
DevLoopWorkflow via ``orchestrator.temporal.start.start_dev_loop_workflow``.
The `gh` calls and that Temporal start call are mocked here; DevLoopWorkflow
and the Argo CWFTs it submits have their own suites.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest
from temporalio.exceptions import WorkflowAlreadyStartedError

from orchestrator import run_issue_poller
from orchestrator.run_issue_investigator import IssueRef
from orchestrator.run_issue_poller import PollResult, poll, remove_label, search_labeled_issues


def _completed(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["gh"], returncode=0, stdout=stdout, stderr="")


def _ref(repo: str = "mctl-telegram", number: int = 1) -> IssueRef:
    return IssueRef(
        owner="mctlhq",
        repo=repo,
        number=number,
        url=f"https://github.com/mctlhq/{repo}/issues/{number}",
    )


def _run(coro):
    return asyncio.run(coro)


async def _connect_ok(*args, **kwargs):
    """A connect() stub — the returned client is never touched by our
    start_dev_loop_workflow stubs below, so its identity doesn't matter."""
    return SimpleNamespace()


@pytest.fixture(autouse=True)
def _stub_connect(monkeypatch):
    """poll() connects once per cycle before dispatching any issue — stub it
    everywhere by default so tests don't need a live Temporal frontend.
    Tests exercising the connect-failure path override this explicitly."""
    monkeypatch.setattr(run_issue_poller, "connect", _connect_ok)


@pytest.fixture(autouse=True)
def _stub_label_actor(monkeypatch):
    """Every issue's label was added by a maintainer unless a test says
    otherwise; the actor gate has its own tests at the end of this file."""
    monkeypatch.setattr(
        run_issue_poller, "label_actor_verdict",
        lambda ref, label: run_issue_poller.LabelActor("maintainer", True, "write permission"),
    )


async def _start_ok(url: str, client=None, **kwargs):
    """A start_dev_loop_workflow stub returning a fake, successful handle."""
    n = url.rstrip("/").rsplit("/", 1)[-1]
    return SimpleNamespace(id=f"dev-loop-mctlhq-x-{n}", result_run_id="run-1")


def _start_ok_recording(calls: list):
    async def _inner(url: str, client=None, **kwargs):
        calls.append(url)
        return await _start_ok(url)
    return _inner


async def _start_already_started(url: str, client=None, **kwargs):
    raise WorkflowAlreadyStartedError(
        workflow_id="dev-loop-mctlhq-x-1", run_id="run-1", workflow_type="DevLoopWorkflow"
    )


async def _start_boom(url: str, client=None, **kwargs):
    raise RuntimeError("temporal frontend unreachable")


# ---------------------------------------------------------------------------
# search_labeled_issues
# ---------------------------------------------------------------------------
def test_search_labeled_issues_parses_and_filters(monkeypatch):
    """PRs, non-mctlhq issues and duplicates are dropped; issues survive."""
    payload = json.dumps([
        {"url": "https://github.com/mctlhq/mctl-telegram/issues/12"},
        {"url": "https://github.com/mctlhq/mctl-api/pull/9"},          # a PR
        {"url": "https://github.com/someone-else/other/issues/3"},     # non-mctlhq
        {"url": "https://github.com/mctlhq/mctl-telegram/issues/12"},  # duplicate
        {"url": "https://github.com/mctlhq/mctl-api/issues/4"},
    ])
    monkeypatch.setattr(run_issue_poller, "_run", lambda cmd: _completed(payload))
    refs = search_labeled_issues("agents:intake")
    assert [(r.repo, r.number) for r in refs] == [
        ("mctl-telegram", 12),
        ("mctl-api", 4),
    ]


def test_search_labeled_issues_empty(monkeypatch):
    monkeypatch.setattr(run_issue_poller, "_run", lambda cmd: _completed("[]"))
    assert search_labeled_issues("agents:intake") == []


# ---------------------------------------------------------------------------
# poll — global guards
# ---------------------------------------------------------------------------
def test_poll_no_issues(monkeypatch):
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [])
    assert _run(poll()).started == 0
    assert _run(poll()).failures == 0


def test_poll_connect_failure_is_a_global_failure(monkeypatch):
    """A cycle with a dispatchable issue where the Temporal frontend itself
    is unreachable must raise SystemExit (non-zero exit, surfaces the
    outage) rather than being absorbed as a per-issue soft failure — a real
    outage would otherwise report "N issue(s) failed, will retry" and still
    exit 0, leaving the CronWorkflow green (Claude P2 on PR #106)."""
    ref = _ref(number=7)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])

    async def _boom_connect():
        raise RuntimeError("temporal frontend unreachable")

    monkeypatch.setattr(run_issue_poller, "connect", _boom_connect)
    with pytest.raises(SystemExit):
        _run(poll())


def test_poll_dry_run_never_connects(monkeypatch):
    """A dry-run preview must not require live Temporal connectivity."""
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [_ref()])
    called: list = []

    async def _tracking_connect():
        called.append(True)
        return SimpleNamespace()

    monkeypatch.setattr(run_issue_poller, "connect", _tracking_connect)
    _run(poll(dry_run=True))
    assert called == []


def test_poll_unknown_service_only_never_connects(monkeypatch):
    """Nothing dispatchable this cycle → connecting to Temporal at all would
    be pointless; must not be attempted."""
    monkeypatch.setattr(
        run_issue_poller, "search_labeled_issues",
        lambda label: [_ref(repo="not-a-service")],
    )
    called: list = []

    async def _tracking_connect():
        called.append(True)
        return SimpleNamespace()

    monkeypatch.setattr(run_issue_poller, "connect", _tracking_connect)
    _run(poll())
    assert called == []


def test_poll_connects_once_per_cycle_not_per_issue(monkeypatch):
    """P3 on PR #106: a cycle with several issues must reuse a single
    connected client rather than reconnecting to the Temporal frontend once
    per issue."""
    refs = [_ref(number=n) for n in range(1, 4)]  # 3 issues
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: list(refs))
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok)
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: None)

    connect_calls: list = []

    async def _counting_connect():
        connect_calls.append(True)
        return SimpleNamespace()

    monkeypatch.setattr(run_issue_poller, "connect", _counting_connect)
    result = _run(poll())
    assert result.started == 3
    assert len(connect_calls) == 1


# ---------------------------------------------------------------------------
# poll — per-issue bookkeeping
# ---------------------------------------------------------------------------
def test_poll_unknown_service_keeps_label(monkeypatch):
    """A label on a non-service repo counts as a failure, label untouched."""
    monkeypatch.setattr(
        run_issue_poller, "search_labeled_issues",
        lambda label: [_ref(repo="not-a-service")],
    )
    removed: list[str] = []
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append(url))
    result = _run(poll())
    assert result.failures == 1
    assert result.started == 0
    assert removed == []


def test_poll_dry_run_neither_starts_nor_relabels(monkeypatch):
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [_ref()])
    started: list = []
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append(url))
    result = _run(poll(dry_run=True))
    assert result.failures == 0
    assert result.started == 0
    assert started == []
    assert removed == []


def test_poll_dry_run_unknown_service_does_not_count_as_failure(monkeypatch):
    """A dry-run is a side-effect-free preview — an unknown-service issue is
    reported but must not inflate the failure count."""
    monkeypatch.setattr(
        run_issue_poller, "search_labeled_issues",
        lambda label: [_ref(repo="not-a-service")],
    )
    assert _run(poll(dry_run=True)).failures == 0


def test_poll_success_removes_label(monkeypatch):
    ref = _ref(number=7)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    started: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append((url, label)))
    result = _run(poll())
    assert result.failures == 0
    assert result.started == 1
    assert started == [ref.url]
    assert removed == [(ref.url, "agents:intake")]


def test_poll_already_started_still_removes_label(monkeypatch):
    """A prior DevLoopWorkflow for this issue already ran to SUCCESSFUL
    completion (ALLOW_DUPLICATE_FAILED_ONLY rejects id-reuse only against a
    succeeded run) — treated as already-handled, not a failure, and the
    label is still dropped."""
    ref = _ref(number=7)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_already_started)
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append(url))
    result = _run(poll())
    assert result.failures == 0
    assert result.started == 0
    assert removed == [ref.url]


def test_poll_start_error_keeps_label(monkeypatch):
    ref = _ref(number=7)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_boom)
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append(url))
    result = _run(poll())
    assert result.failures == 1
    assert result.started == 0
    assert removed == []


def test_poll_label_removal_failure_counts_as_failure(monkeypatch):
    """A failed `gh issue edit` leaves the label on the issue — count it as
    a failure so a broken label-write permission surfaces instead of
    silently repeating every cycle."""
    ref = _ref(number=7)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok)

    def _boom(url, label):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="label not found")

    monkeypatch.setattr(run_issue_poller, "remove_label", _boom)
    result = _run(poll())
    assert result.failures == 1
    assert result.started == 1


# ---------------------------------------------------------------------------
# poll — --max-issues cap
# ---------------------------------------------------------------------------
def test_poll_max_issues_caps_cycle(monkeypatch):
    """More labelled issues than the cap → only the first --max-issues are
    started; the rest are never touched, so their label survives."""
    refs = [_ref(number=n) for n in range(1, 9)]  # 8 issues
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: list(refs))
    started: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append(url))

    result = _run(poll(max_issues=3))
    assert result.failures == 0
    assert result.started == 3
    assert started == [r.url for r in refs[:3]]
    assert removed == [r.url for r in refs[:3]]


def test_poll_max_issues_zero_disables_cap(monkeypatch):
    """`--max-issues 0` is the operator escape hatch — all issues run."""
    refs = [_ref(number=n) for n in range(1, 9)]  # 8 issues
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: list(refs))
    started: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: None)

    result = _run(poll(max_issues=0))
    assert result.failures == 0
    assert started == [r.url for r in refs]


def test_poll_max_issues_warns_when_capped(monkeypatch, capsys):
    refs = [_ref(number=n) for n in range(1, 6)]  # 5 issues
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: list(refs))
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok)
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: None)

    _run(poll(max_issues=2))
    out = capsys.readouterr().out
    assert "WARN:" in out
    assert "--max-issues=2" in out


def test_poll_under_cap_does_not_warn(monkeypatch, capsys):
    """Issue count below the cap → no cap WARN line."""
    refs = [_ref(number=n) for n in range(1, 4)]  # 3 issues
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: list(refs))
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok)
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: None)

    _run(poll(max_issues=5))
    assert "capping this cycle" not in capsys.readouterr().out


def test_poll_at_cap_does_not_warn(monkeypatch, capsys):
    """Exactly cap issues → no truncation, no warning (guard is strict `>`)."""
    refs = [_ref(number=n) for n in range(1, 4)]  # 3 issues
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: list(refs))
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok)
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: None)

    _run(poll(max_issues=3))  # exactly at cap
    assert "capping this cycle" not in capsys.readouterr().out


def test_poll_cap_excludes_non_service_issues(monkeypatch):
    """Non-service issues cost nothing to dispatch, but must still not
    consume the --max-issues cap and starve a valid service issue out of the
    cycle."""
    non_service = [_ref(repo="not-a-service", number=n) for n in range(1, 6)]  # 5
    valid = _ref(repo="mctl-telegram", number=99)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues",
                        lambda label: [*non_service, valid])
    started: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: None)

    # cap of 3: the 5 non-service issues must not consume it, so the lone
    # service issue still gets dispatched.
    result = _run(poll(max_issues=3))
    assert started == [valid.url]
    assert result.failures == 5  # the 5 non-service issues, label kept
    assert result.started == 1


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def _run_main(monkeypatch, result: PollResult) -> int:
    """Run main() with poll() stubbed to return `result`; return the exit code."""
    import sys
    monkeypatch.setattr(sys, "argv", ["run_issue_poller"])

    async def _fake_poll(**kwargs):
        return result

    monkeypatch.setattr(run_issue_poller, "poll", _fake_poll)
    with pytest.raises(SystemExit) as exc_info:
        run_issue_poller.main()
    return int(exc_info.value.code) if isinstance(exc_info.value.code, int) else 1


def test_main_exits_zero_when_nothing_labelled(monkeypatch):
    assert _run_main(monkeypatch, PollResult(started=0, failures=0)) == 0


def test_main_exits_zero_when_all_started(monkeypatch):
    assert _run_main(monkeypatch, PollResult(started=3, failures=0)) == 0


def test_main_exits_zero_on_partial_failures(monkeypatch):
    """Some issues failed to dispatch — routine soft-failure, exit 0 so the
    cron does not flap on one bad issue."""
    assert _run_main(monkeypatch, PollResult(started=1, failures=2)) == 0


def test_poll_dispatches_mctl_claude_remote(monkeypatch):
    ref = _ref(repo="mctl-claude-remote", number=79)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    started: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append((url, label)))
    result = _run(poll())
    assert result.failures == 0
    assert result.started == 1
    assert started == [ref.url]
    assert removed == [(ref.url, "agents:intake")]


def test_poll_dry_run_treats_mctl_claude_remote_as_known(monkeypatch, capsys):
    ref = _ref(repo="mctl-claude-remote", number=79)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    started: list = []
    removed: list = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_ok_recording(started))
    monkeypatch.setattr(run_issue_poller, "remove_label",
                        lambda url, label: removed.append(url))
    result = _run(poll(dry_run=True))
    out = capsys.readouterr().out
    assert "would start/attach" in out
    assert "not a known service" not in out
    assert result.failures == 0
    assert started == [] and removed == []


# Keep an explicit reference so an accidental removal of a public helper
# trips the import at collection time.
assert callable(remove_label)


@pytest.fixture(autouse=True)
def _stub_dependency_gate(monkeypatch):
    """The dependency gate (#290) calls `gh`; these tests are about dispatch,
    so nothing is blocked here. tests/test_run_issue_poller_dependencies.py
    exercises the gate itself."""
    monkeypatch.setattr(run_issue_poller, "dependency_block_reason", lambda ref: None)


# ---------------------------------------------------------------------------
# label actor gate: only a maintainer's label starts a paid run
# ---------------------------------------------------------------------------

_REAL_VERDICT = run_issue_poller.label_actor_verdict


def _events(*rows: dict) -> str:
    return "\n".join(json.dumps(r) for r in rows)


def _gh_actor(monkeypatch, events: str, permission=None, perm_stderr: str = "", events_error: bool = False):
    calls = []

    def fake(cmd, cwd=None, check=True):
        calls.append(cmd)
        joined = " ".join(cmd)
        if "/events" in joined:
            if events_error:
                raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 502")
            return _completed(events)
        if "/permission" in joined:
            if permission is None:
                return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr=perm_stderr)
            return _completed(permission + "\n")
        raise AssertionError(f"unexpected gh call: {cmd}")

    monkeypatch.setattr(run_issue_poller, "_run", fake)
    return calls


LABEL = "agents:intake"


@pytest.mark.parametrize("permission", ["admin", "maintain", "write"])
def test_label_by_maintainer_is_trusted(monkeypatch, permission) -> None:
    _gh_actor(monkeypatch, _events({"label": LABEL, "login": "mashkovd", "type": "User"}), permission)
    v = _REAL_VERDICT(_ref(), LABEL)
    assert v.trusted is True and v.login == "mashkovd"


@pytest.mark.parametrize("permission", ["read", "triage", "none", ""])
def test_label_without_write_is_refused(monkeypatch, permission) -> None:
    _gh_actor(monkeypatch, _events({"label": LABEL, "login": "stranger", "type": "User"}), permission)
    assert _REAL_VERDICT(_ref(), LABEL).trusted is False


def test_non_collaborator_404_is_refused(monkeypatch) -> None:
    _gh_actor(monkeypatch, _events({"label": LABEL, "login": "stranger", "type": "User"}),
              None, perm_stderr="gh: Not Found (HTTP 404)")
    assert _REAL_VERDICT(_ref(), LABEL).trusted is False


def test_permission_outage_is_unknown(monkeypatch) -> None:
    _gh_actor(monkeypatch, _events({"label": LABEL, "login": "mashkovd", "type": "User"}),
              None, perm_stderr="gh: Bad Gateway (HTTP 502)")
    assert _REAL_VERDICT(_ref(), LABEL).trusted is None


def test_events_outage_is_unknown(monkeypatch) -> None:
    _gh_actor(monkeypatch, "", events_error=True)
    assert _REAL_VERDICT(_ref(), LABEL).trusted is None


def test_newest_labeled_event_decides(monkeypatch) -> None:
    # A maintainer labelled it once; a stranger's form re-applied it later.
    calls = _gh_actor(monkeypatch, _events(
        {"label": LABEL, "login": "mashkovd", "type": "User"},
        {"label": "spike:scout", "login": "stranger", "type": "User"},
        {"label": LABEL, "login": "stranger", "type": "User"},
    ), "read")
    v = _REAL_VERDICT(_ref(), LABEL)
    assert v.trusted is False and v.login == "stranger"
    assert any("collaborators/stranger/permission" in " ".join(c) for c in calls)


def test_no_labeled_event_is_unknown(monkeypatch) -> None:
    _gh_actor(monkeypatch, _events({"label": "bug", "login": "x", "type": "User"}))
    assert _REAL_VERDICT(_ref(), LABEL).trusted is None


def test_trusted_bot_skips_permission_lookup(monkeypatch) -> None:
    calls = _gh_actor(monkeypatch, _events({"label": LABEL, "login": "github-actions[bot]", "type": "Bot"}))
    assert _REAL_VERDICT(_ref(), LABEL).trusted is True
    assert not any("/permission" in " ".join(c) for c in calls)


def test_untrusted_bot_is_refused(monkeypatch) -> None:
    _gh_actor(monkeypatch, _events({"label": LABEL, "login": "other-app[bot]", "type": "Bot"}))
    assert _REAL_VERDICT(_ref(), LABEL).trusted is False


def test_trusted_bots_env_overrides_default(monkeypatch) -> None:
    monkeypatch.setenv(run_issue_poller.INTAKE_TRUSTED_BOTS_ENV, "")
    _gh_actor(monkeypatch, _events({"label": LABEL, "login": "github-actions[bot]", "type": "Bot"}))
    assert _REAL_VERDICT(_ref(), LABEL).trusted is False


def test_poll_refuses_and_unlabels_untrusted_issue(monkeypatch, capsys) -> None:
    good, bad = _ref(number=1), _ref(number=2)
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [good, bad])
    monkeypatch.setattr(run_issue_poller, "dependency_block_reason", lambda r: None)
    monkeypatch.setattr(
        run_issue_poller, "label_actor_verdict",
        lambda r, label: run_issue_poller.LabelActor(
            "mashkovd" if r.number == 1 else "stranger", r.number == 1, "x"),
    )
    starts, removed = [], []

    async def start(url, client=None, **kwargs):
        starts.append((url, kwargs.get("label_actor")))
        return SimpleNamespace(id="wf", result_run_id="r")

    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", start)
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: removed.append(url))
    result = _run(poll(max_issues=1))
    # The refused issue neither starts nor consumes the cap of one.
    assert starts == [(good.url, "mashkovd")]
    assert sorted(removed) == sorted([good.url, bad.url])
    assert result.started == 1 and result.failures == 0
    assert "REFUSED:" in capsys.readouterr().out


def test_poll_keeps_label_when_actor_unknown(monkeypatch) -> None:
    ref = _ref()
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    monkeypatch.setattr(run_issue_poller, "dependency_block_reason", lambda r: None)
    monkeypatch.setattr(run_issue_poller, "label_actor_verdict",
                        lambda r, label: run_issue_poller.LabelActor("", None, "outage"))
    removed = []
    monkeypatch.setattr(run_issue_poller, "start_dev_loop_workflow", _start_boom)
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: removed.append(url))
    result = _run(poll())
    assert removed == [] and result.started == 0 and result.failures == 1


def test_dry_run_refusal_keeps_label(monkeypatch) -> None:
    ref = _ref()
    monkeypatch.setattr(run_issue_poller, "search_labeled_issues", lambda label: [ref])
    monkeypatch.setattr(run_issue_poller, "label_actor_verdict",
                        lambda r, label: run_issue_poller.LabelActor("stranger", False, "read"))
    removed = []
    monkeypatch.setattr(run_issue_poller, "remove_label", lambda url, label: removed.append(url))
    _run(poll(dry_run=True))
    assert removed == []
