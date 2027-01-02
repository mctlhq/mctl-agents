"""The scope completion gate as shipped (mctlhq/mctl-agents#1153).

The implementer tests drive a real attempt against a real git clone with a
bare origin; only the model run, GitHub, the claim and the source-issue read
are stubbed. The shepherd tests drive `process_one`.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from orchestrator import implementation_completion as ic
from orchestrator import policy_checkpoint as pc
from orchestrator import run_implementer as ri
from orchestrator import run_shepherd, scope_coverage, scope_gate, spike_issue
from orchestrator.proposal_state import proposal_content_digest
from tests.test_definition_merge_gate import (
    HEAD_SHA,
    _stub_gh_merge,
    _tick,
    make_pr,
    make_ref,
    read_status,
)

FIXTURE_1572 = Path(__file__).parent / "fixtures" / "proposal_tasks" / "telegram-1572-tasks.md"
PR_URL = "https://github.com/mctlhq/mctl-telegram/pull/1576"

SMALL_TASKS = "- [ ] 1. Change the code\n- [ ] T1. Test the change\n"
SMALL_CHANGES = {"code.py": "X = 1\n", "test_code.py": "def test_the_change():\n    pass\n"}
SMALL_LEDGER = [
    {"id": "1", "status": "done", "files": ["code.py"]},
    {"id": "T1", "status": "done", "files": ["test_code.py"], "tests": ["test_the_change"]},
]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _clone(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "t")
    return clone


def _commit(clone: Path, changes: dict[str, str]) -> None:
    for name, text in changes.items():
        path = clone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "work")


def _write_ledger(clone: Path, items: list[dict[str, Any]]) -> None:
    (clone / scope_gate.LEDGER_FILENAME).write_text(
        json.dumps({"ledger_version": 1, "items": items}), encoding="utf-8"
    )


def _proposal(tmp_path: Path, tasks: str) -> ri.ProposalRef:
    d = tmp_path / "state" / "mctl-telegram" / "proposals" / "issue-1572-x"
    d.mkdir(parents=True)
    (d / "requirements.md").write_text("r\n", encoding="utf-8")
    (d / "tasks.md").write_text(tasks, encoding="utf-8")
    (d / ".status.yaml").write_text(
        yaml.safe_dump({
            "status": "accepted",
            "source": {"type": "github_issue", "repo": "mctlhq/mctl-telegram", "issue": 1572},
        }),
        encoding="utf-8",
    )
    return ri.ProposalRef(
        service="mctl-telegram", slug="issue-1572-x", proposal_dir=d, status="accepted", approval_ok=True
    )


def _run_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tasks: str,
    changes: dict[str, str],
    ledger: list[dict[str, Any]] | None,
) -> tuple[ri.ProposalRef, ri.ImplementResult, dict[str, str]]:
    """One real `_implement_one`; returns the PR title and body it created."""
    clone = _clone(tmp_path)
    ref = _proposal(tmp_path, tasks)
    pr: dict[str, str] = {}

    def _model(_fn: Any, target: Path, *_a: Any, **_kw: Any) -> None:
        _commit(target, changes)
        if ledger is not None:
            _write_ledger(target, ledger)

    def _open_pr(the_ref: ri.ProposalRef, branch: str, typecheck: Any = None) -> str:
        pr["title"], pr["body"] = ri._pr_title_and_body(the_ref, typecheck)
        # The clone is removed when the attempt ends: observe it now.
        pr["head"] = _git(clone, "rev-parse", "HEAD")
        pr["files"] = _git(clone, "ls-files")
        return PR_URL

    monkeypatch.setenv("WORKFLOW_NAME", "mctl-agents-implement-abc12")
    monkeypatch.setattr(ri, "_preflight_existing_result", lambda _ref: ri.ExistingResult(action="none"))
    monkeypatch.setattr(
        ri, "read_source_issue", lambda *_a, **_kw: ri.SourceIssueVerdict(known=True, failure=None)
    )
    monkeypatch.setattr(ri, "ensure_auth_for_sdk", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_acquire_claim", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_clone_target", lambda *_a, **_kw: clone)
    monkeypatch.setattr(ri, "_run_pre_push_typecheck", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_require_push_policy", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_open_pr_for_branch", _open_pr)
    monkeypatch.setattr(ri.anyio, "run", _model)
    monkeypatch.setattr(
        spike_issue,
        "classify_issue",
        lambda *_a, **_kw: spike_issue.SpikeClassification(spike_issue.NOT_SPIKE, ""),
    )
    result = ri._implement_one(ref, dry_run=False)
    return ref, result, pr


def _status(ref: ri.ProposalRef) -> dict[str, Any]:
    return yaml.safe_load(ref.status_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# The implementer
# ---------------------------------------------------------------------------
def test_1572_replay_one_task_of_twelve_gets_refs_and_incomplete(tmp_path: Path, monkeypatch) -> None:
    ref, result, pr = _run_attempt(
        tmp_path,
        monkeypatch,
        tasks=FIXTURE_1572.read_text(encoding="utf-8"),
        changes={"internal/pa/webhook_test.go": "func TestParallel(t *testing.T) {}\n"},
        ledger=[{"id": "2", "status": "done", "files": ["internal/pa/webhook_test.go"]}],
    )

    rest = ["1", "3", "4", "5", "6", "T1", "T2", "T3", "T4", "T5", "T6"]
    assert result.error is None and result.pr_url == PR_URL
    assert "Refs mctlhq/mctl-telegram#1572" in pr["body"]
    assert scope_coverage.closing_references(pr["title"] + pr["body"]) == ()
    assert "Not verified: " + ", ".join(rest) in pr["body"]
    status = _status(ref)
    assert status["status"] == "implemented"
    assert status["scope"]["coverage"] == "partial"
    assert status["scope"]["continuation"]["items"] == rest
    assert status["scope"]["head_sha"] == pr["head"]
    assert result.completion is not None
    assert result.completion.outcome == ic.OUTCOME_INCOMPLETE
    assert [w.item_id for w in result.completion.remaining_work] == rest
    assert status["completion"]["authoritative"]["outcome"] == ic.OUTCOME_INCOMPLETE


def test_a_fully_covered_attempt_closes_the_issue(tmp_path: Path, monkeypatch) -> None:
    ref, result, pr = _run_attempt(
        tmp_path, monkeypatch, tasks=SMALL_TASKS, changes=SMALL_CHANGES, ledger=SMALL_LEDGER
    )

    assert "Closes mctlhq/mctl-telegram#1572" in pr["body"]
    assert _status(ref)["scope"]["coverage"] == "complete"
    assert "continuation" not in _status(ref)["scope"]
    assert result.completion is not None and result.completion.outcome == ic.OUTCOME_COMPLETE
    assert scope_gate.LEDGER_FILENAME not in pr["files"]


def test_no_ledger_is_never_complete(tmp_path: Path, monkeypatch) -> None:
    ref, result, pr = _run_attempt(
        tmp_path, monkeypatch, tasks=SMALL_TASKS, changes=SMALL_CHANGES, ledger=None
    )

    assert "Refs mctlhq/mctl-telegram#1572" in pr["body"]
    assert _status(ref)["scope"]["coverage"] != "complete"
    assert result.completion is not None and result.completion.outcome == ic.OUTCOME_INCOMPLETE


def test_switched_off_keeps_the_previous_body_and_records_no_scope(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("IMPLEMENTER_SCOPE_GATE", " OFF ")
    ref, _result, pr = _run_attempt(
        tmp_path, monkeypatch, tasks=SMALL_TASKS, changes=SMALL_CHANGES, ledger=None
    )

    assert "Closes mctlhq/mctl-telegram#1572" in pr["body"]
    assert "Scope coverage" not in pr["body"]
    assert "scope" not in _status(ref)


def test_a_recovered_pr_without_a_verdict_uses_refs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(spike_issue, "classify_issue", lambda *_a, **_kw: pytest.fail("not consulted"))
    _title, body = ri._pr_title_and_body(_proposal(tmp_path, SMALL_TASKS))

    assert "Refs mctlhq/mctl-telegram#1572" in body
    assert "Not evaluated" in body
    assert scope_coverage.closing_references(body) == ()


def test_the_initial_prompt_asks_for_the_ledger(tmp_path: Path, monkeypatch) -> None:
    ref = _proposal(tmp_path, SMALL_TASKS)
    assert scope_gate.LEDGER_FILENAME in ri._build_prompt(ref)
    monkeypatch.setenv("IMPLEMENTER_SCOPE_GATE", "off")
    assert scope_gate.LEDGER_FILENAME not in ri._build_prompt(ref)


# ---------------------------------------------------------------------------
# Evaluation guards: whatever cannot be observed is never `complete`
# ---------------------------------------------------------------------------
def _evaluate(tmp_path: Path, **override: Any) -> scope_gate.ScopeResult:
    clone = _clone(tmp_path)
    ref = _proposal(tmp_path, SMALL_TASKS)
    base = _git(clone, "rev-parse", "HEAD")
    digest = proposal_content_digest(ref.proposal_dir)
    tasks = scope_gate.snapshot_tasks(ref.proposal_dir, digest)
    _commit(clone, SMALL_CHANGES)
    _write_ledger(clone, SMALL_LEDGER)
    if before := override.pop("before", None):
        before(clone, ref)
    kwargs: dict[str, Any] = {"tasks_bytes": tasks, "proposal_digest": digest, "base_sha": base}
    kwargs.update(override)
    return scope_gate.evaluate_scope(clone, ref.proposal_dir, **kwargs)


def test_the_guard_baseline_is_complete(tmp_path: Path) -> None:
    assert _evaluate(tmp_path).state == "complete"


def _rewrite_tasks(_clone_dir: Path, ref: ri.ProposalRef) -> None:
    (ref.proposal_dir / "tasks.md").write_text("- [ ] 1. Change the code\n", encoding="utf-8")


def _commit_ledger(clone: Path, _ref: ri.ProposalRef) -> None:
    _git(clone, "add", "-f", scope_gate.LEDGER_FILENAME)
    _git(clone, "commit", "-q", "-m", "ledger")


def _symlink_ledger(clone: Path, _ref: ri.ProposalRef) -> None:
    ledger = clone / scope_gate.LEDGER_FILENAME
    ledger.rename(clone / "elsewhere.json")
    ledger.symlink_to(clone / "elsewhere.json")


@pytest.mark.parametrize("override", [
    {"tasks_bytes": None},
    {"base_sha": None},
    {"base_sha": "0" * 40},
    {"before": _rewrite_tasks},
    {"before": _commit_ledger},
    {"before": _symlink_ledger},
], ids=["no-snapshot", "no-base", "bad-base", "tasks-rewritten", "ledger-committed", "ledger-symlink"])
def test_an_unobservable_or_tampered_scope_is_not_complete(tmp_path: Path, override) -> None:
    assert _evaluate(tmp_path, **override).state != "complete"


def test_a_snapshot_needs_the_approved_digest(tmp_path: Path) -> None:
    ref = _proposal(tmp_path, SMALL_TASKS)
    digest = proposal_content_digest(ref.proposal_dir)
    assert scope_gate.snapshot_tasks(ref.proposal_dir, digest, "") == SMALL_TASKS.encode()
    assert scope_gate.snapshot_tasks(ref.proposal_dir, digest, "sha256:" + "0" * 64) is None
    assert scope_gate.snapshot_tasks(ref.proposal_dir, None) is None


def test_an_adopted_pr_keeps_only_a_matching_block(tmp_path: Path) -> None:
    ref = _proposal(tmp_path, SMALL_TASKS)
    block = {"coverage": "complete", "head_sha": "a" * 40,
             "proposal_digest": proposal_content_digest(ref.proposal_dir)}
    assert scope_gate.adopted_block(block, ref.proposal_dir, "a" * 40) == block
    moved = scope_gate.adopted_block(block, ref.proposal_dir, "b" * 40)
    assert moved == {"coverage": "unknown", "reason": "not_evaluated", "head_sha": "b" * 40}


# ---------------------------------------------------------------------------
# The shepherd
# ---------------------------------------------------------------------------
@pytest.fixture
def _shepherd_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(pc.MERGE_APPROVAL_ENV, raising=False)
    monkeypatch.delenv(pc.APPROVALS_ENV, raising=False)
    monkeypatch.setattr(run_shepherd, "SHEPHERD_MERGE_APPROVAL_SERVICES", frozenset())


def _set_scope(ref: run_shepherd.ProposalRef, **override: Any) -> None:
    status = read_status(ref)
    status["scope"] = {
        "coverage": "complete",
        "head_sha": HEAD_SHA,
        "proposal_digest": proposal_content_digest(ref.proposal_dir),
        **override,
    }
    ref.status_path.write_text(yaml.safe_dump(status), encoding="utf-8")


@pytest.mark.usefixtures("_shepherd_defaults")
@pytest.mark.parametrize("scope,reason", [
    (None, "scope-not-evaluated"),
    ({"coverage": "partial"}, "scope-partial"),
    ({"coverage": "unverified"}, "scope-unverified"),
    ({"coverage": "unknown"}, "scope-unknown"),
    ({"coverage": "yes"}, "scope-invalid"),
    ({"head_sha": "0" * 40}, "scope-stale-head"),
    ({"proposal_digest": "sha256:" + "0" * 64}, "scope-proposal-changed"),
])
def test_the_shepherd_does_not_merge_without_a_complete_verdict(
    tmp_path: Path, monkeypatch, capsys, scope, reason
) -> None:
    calls = _stub_gh_merge(monkeypatch)
    ref = make_ref(tmp_path)
    if scope is not None:
        _set_scope(ref, **scope)

    result = _tick(ref, make_pr())

    assert result.decision == "defer-merge" and reason in (result.notes or "")
    assert calls == []
    status = read_status(ref)
    assert status["status"] == "implemented"
    assert (status["merge_scope_hold"], status["merge_scope_hold_head"]) == (reason, HEAD_SHA)
    assert capsys.readouterr().out.count(run_shepherd.MERGE_HELD_SCOPE) == 1

    # The same head and reason are signalled once.
    assert _tick(ref, make_pr()).decision == "defer-merge"
    assert run_shepherd.MERGE_HELD_SCOPE not in capsys.readouterr().out


@pytest.mark.usefixtures("_shepherd_defaults")
def test_the_shepherd_merges_a_complete_verdict_for_this_head(tmp_path: Path, monkeypatch) -> None:
    calls = _stub_gh_merge(monkeypatch)
    ref = make_ref(tmp_path)
    assert _tick(ref, make_pr()).decision == "defer-merge"
    _set_scope(ref)

    assert _tick(ref, make_pr()).decision == "merge"
    assert len(calls) == 1
    status = read_status(ref)
    assert status["status"] == "merged"
    assert "merge_scope_hold" not in status and "merge_scope_hold_head" not in status


@pytest.mark.usefixtures("_shepherd_defaults")
def test_an_adopted_pr_has_no_proposal_to_be_incomplete_against(tmp_path: Path) -> None:
    ref = make_ref(tmp_path)
    ref.is_adopted = True
    with patch.object(run_shepherd, "merge_pr", return_value=(False, None)) as merge:
        assert _tick(ref, make_pr()).decision == "wait"
    merge.assert_called_once()


# ---------------------------------------------------------------------------
# Primary / fallback authority
# ---------------------------------------------------------------------------
def test_a_fallback_that_pushed_a_partial_head_speaks_for_the_run(tmp_path: Path) -> None:
    ref = _proposal(tmp_path, SMALL_TASKS)
    obs = ri._AttemptObservations(
        phase="implement", branch="b", attempt_id="a1", proposal_digest="sha256:" + "d" * 64,
        head_sha="a" * 40, commits_present=True, chart_guard_passed=True, pushed=True,
        remaining=(("1", "not_done: declared"),),
    )
    fallback = ri.completion_from_result(ref, ri.ImplementResult(ref=ref, pr_url=PR_URL), obs)
    fallback = ic.seal(
        subject=fallback.subject,
        attempt=ic.AttemptBinding(
            **{**fallback.attempt.__dict__, "step": ic.STEP_FALLBACK}
        ),
        source=fallback.source,
        proposal=fallback.proposal,
        outcome=fallback.outcome,
        stop_reason=fallback.stop_reason,
        verification=fallback.verification,
        remaining_work=fallback.remaining_work,
    )
    primary = ic.CompletionSummary(**{
        **ic.summarize(fallback).__dict__,
        "step": ic.STEP_PRIMARY, "outcome": ic.OUTCOME_HARNESS_FAILURE,
        "stop_reason": "unexpected_error", "head_sha": None,
    })

    assert ic.select_authoritative(primary, fallback).authoritative.step == ic.STEP_FALLBACK
    pushed = ic.CompletionSummary(**{**primary.__dict__, "head_sha": "b" * 40})
    assert ic.select_authoritative(pushed, fallback).authoritative.step == ic.STEP_PRIMARY
