"""Typed implementer refusals on the initial implement path (mctl-agents#414).

Prompt rule 5 tells the implementer to STOP without committing when a
proposal cannot be implemented in this run. Until #414 that compliance was
recorded as `needs-triage / no-commits` -- the same record a crashed run
leaves -- and the agent's reasoning survived only in an archived step log.
Seen again on 2026-11-28: mctl-telegram#1446 (an implementation HOLD with no
owner GO) and #1476 (a research-only spike whose tasks forbid touching
`main`) were both declined correctly and both read as `no-commits`.

These tests pin the typed marker, its durable record, the source-issue
comment, the bounded-refusal completion and the batch accounting.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from orchestrator import implementation_completion as ic
from orchestrator import run_implementer as ri
from orchestrator.source_issue import SourceIssueVerdict

OPEN = SourceIssueVerdict(known=True, failure=None, issue_ref="mctlhq/mctl-telegram#1446")
ISSUE_URL = "https://github.com/mctlhq/mctl-telegram/issues/1446"


# ---------------------------------------------------------------------------
# T1: the marker contract
# ---------------------------------------------------------------------------
def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "target"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "init")
    return root


def _write_marker(repo: Path, payload: Any) -> None:
    (repo / ri.REFUSAL_MARKER_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def test_a_marker_without_kind_is_a_no_op(repo: Path) -> None:
    _write_marker(repo, {"refused": True, "reason": "already on main"})
    marker = ri._read_refusal_marker(repo)
    assert marker is not None
    assert (marker.kind, marker.recommendation) == ("no-op", "")


@pytest.mark.parametrize("kind", sorted(ri.REFUSAL_KINDS))
def test_each_valid_kind_round_trips(repo: Path, kind: str) -> None:
    _write_marker(repo, {"refused": True, "kind": kind, "reason": "r", "recommendation": "split it"})
    marker = ri._read_refusal_marker(repo)
    assert marker is not None
    assert (marker.kind, marker.recommendation) == (kind, "split it")


@pytest.mark.parametrize("kind", ["bogus", 1, None, "", "Scope", ["scope"]])
def test_an_unknown_kind_rejects_the_whole_marker(repo: Path, kind: Any) -> None:
    _write_marker(repo, {"refused": True, "kind": kind, "reason": "r"})
    assert ri._read_refusal_marker(repo) is None


def test_a_long_recommendation_is_normalised_and_capped(repo: Path) -> None:
    text = "step\n  " * 2000
    _write_marker(repo, {"refused": True, "kind": "scope", "reason": "r", "recommendation": text})
    marker = ri._read_refusal_marker(repo)
    assert marker is not None
    assert len(marker.recommendation) == ri.MAX_REFUSAL_RECOMMENDATION_CHARS
    assert "\n" not in marker.recommendation


@pytest.mark.parametrize("rec", [42, None, {"a": 1}, ["x"]])
def test_a_non_string_recommendation_is_dropped_not_fatal(repo: Path, rec: Any) -> None:
    _write_marker(repo, {"refused": True, "kind": "blocked", "reason": "r", "recommendation": rec})
    marker = ri._read_refusal_marker(repo)
    assert marker is not None
    assert (marker.kind, marker.recommendation) == ("blocked", "")


# ---------------------------------------------------------------------------
# T2: the review-fix path keeps #360's semantics
# ---------------------------------------------------------------------------
def _stub_review(monkeypatch: Any, repo: Path) -> None:
    monkeypatch.setattr(ri, "_clone_target", lambda *_a, **_kw: repo)
    monkeypatch.setattr(ri, "_branch_exists_on_origin", lambda *_a: True)
    monkeypatch.setattr(ri, "_checkout_existing_branch", lambda *_a: None)
    monkeypatch.setattr(ri, "_stage_implementer_agent", lambda *_a: None)
    monkeypatch.setattr(ri, "_capture_head_sha", lambda *_a, **_kw: "a" * 40)
    monkeypatch.setattr(ri, "_has_new_commits", lambda *_a, **_kw: False)
    monkeypatch.setattr(ri.anyio, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_push_followup", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_acquire_claim", lambda *_a, **_kw: None)


def _review_ref(repo: Path) -> ri.ProposalRef:
    return ri.ProposalRef(service="mctl-web", slug="test-slug", proposal_dir=repo, status="implemented")


@pytest.mark.usefixtures("followup_enabled")
@pytest.mark.parametrize("kind", ["scope", "cross-repo", "blocked"])
def test_a_typed_marker_on_a_review_follow_up_is_no_refusal(monkeypatch: Any, repo: Path, kind: str) -> None:
    _stub_review(monkeypatch, repo)
    _write_marker(repo, {"refused": True, "kind": kind, "reason": "blocked on context"})
    result = ri.review_feedback_one(_review_ref(repo), {"summaries": []})
    assert result.error == "implementer produced no follow-up commits"
    assert ri._review_feedback_exit_code(result.error) == ri.EXIT_NO_FOLLOWUP_COMMITS


@pytest.mark.usefixtures("followup_enabled")
def test_a_no_op_marker_on_a_review_follow_up_is_unchanged(monkeypatch: Any, repo: Path) -> None:
    _stub_review(monkeypatch, repo)
    _write_marker(repo, {"refused": True, "kind": "no-op", "reason": "already addressed"})
    result = ri.review_feedback_one(_review_ref(repo), {"summaries": []})
    assert ri._review_feedback_exit_code(result.error) == ri.EXIT_DELIBERATE_NO_OP
    _write_marker(repo, {"refused": True, "reason": "logs", "insufficient_evidence": True})
    result = ri.review_feedback_one(_review_ref(repo), {"summaries": []})
    assert ri._review_feedback_exit_code(result.error) == ri.EXIT_CI_EVIDENCE_INSUFFICIENT


# ---------------------------------------------------------------------------
# T3-T9: the initial implement path
# ---------------------------------------------------------------------------
def _make_ref(tmp_path: Path) -> ri.ProposalRef:
    d = tmp_path / "mctl-telegram" / "proposals" / "issue-1446-x"
    d.mkdir(parents=True)
    (d / ".status.yaml").write_text(
        yaml.safe_dump({
            "status": "accepted",
            "source": {
                "type": "github_issue",
                "repo": "mctlhq/mctl-telegram",
                "issue": 1446,
                "url": ISSUE_URL,
            },
        }),
        encoding="utf-8",
    )
    return ri.ProposalRef(
        service="mctl-telegram", slug="issue-1446-x", proposal_dir=d, status="accepted", approval_ok=True,
    )


class _Gh:
    """Records `gh issue comment` calls; answers the comment listing."""

    def __init__(self, existing: list[dict[str, Any]] | None = None, listing_fails: bool = False) -> None:
        self.comments: list[str] = []
        self.existing = existing or []
        self.listing_fails = listing_fails

    def run(self, cmd: list[str], *_a: Any, **_kw: Any) -> None:
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.comments.append(cmd[cmd.index("--body") + 1])

    def json(self, cmd: list[str], *_a: Any, **_kw: Any) -> Any:
        if self.listing_fails:
            raise ri.GitHubPreflightError("boom")
        return {"comments": self.existing}


def _reach_the_sdk(
    monkeypatch: Any,
    tmp_path: Path,
    *,
    marker: ri.RefusalMarker | None,
    commits: bool = False,
    gh: _Gh | None = None,
    exhausted: bool = False,
) -> _Gh:
    gh = gh or _Gh()
    monkeypatch.setattr(ri, "_preflight_existing_result", lambda _ref: ri.ExistingResult(action="none"))
    monkeypatch.setattr(ri, "read_source_issue", lambda *_a, **_kw: OPEN)
    monkeypatch.setattr(ri, "ensure_auth_for_sdk", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_acquire_claim", lambda *_a, **_kw: None)
    clone = tmp_path / "clone"
    clone.mkdir(exist_ok=True)
    monkeypatch.setattr(ri, "_clone_target", lambda *_a, **_kw: clone)
    monkeypatch.setattr(ri, "_run", gh.run)
    monkeypatch.setattr(ri, "_github_json", gh.json)
    monkeypatch.setattr(ri, "_stage_implementer_agent", lambda *_a, **_kw: None)
    monkeypatch.setattr(ri, "_build_prompt", lambda *_a, **_kw: "prompt")
    monkeypatch.setattr(ri, "_has_new_commits", lambda *_a, **_kw: commits)
    monkeypatch.setattr(ri, "_read_refusal_marker", lambda *_a, **_kw: marker)

    def on_run(func: Any, *_a: Any, **_kw: Any) -> None:
        if exhausted:
            func.keywords["budget_ledger"].record_denied_exhausted("go test ./...")

    monkeypatch.setattr(ri.anyio, "run", on_run)
    return gh


def _read(ref: ri.ProposalRef) -> dict:
    return yaml.safe_load(ref.status_path.read_text(encoding="utf-8"))


HOLD = ri.RefusalMarker(
    reason="tasks.md: implementation is on HOLD until an owner GO on #1446",
    kind="blocked",
    recommendation="Give the GO on the issue, then re-accept the proposal.",
)


def test_t3_a_typed_refusal_is_recorded_with_its_reasoning(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD)
    result = ri.implement_one(ref, dry_run=False)
    status = _read(ref)
    assert status["status"] == "needs-triage"
    assert status["failure"]["code"] == "refused-blocked"
    assert status["failure"]["message"] == HOLD.reason
    assert status["refusal"]["kind"] == "blocked"
    assert status["refusal"]["reason"] == HOLD.reason
    assert status["refusal"]["recommendation"] == HOLD.recommendation
    assert status["refusal"]["attempt_id"] == status["attempt"]["id"]
    assert status["refusal"]["recorded_at"]
    assert result.implement_refusal == "blocked"
    assert result.error is not None and result.error.startswith(ri.IMPLEMENT_REFUSED_ERROR_PREFIX)
    assert len(gh.comments) == 1


def test_t4_no_marker_still_records_no_commits(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=None)
    result = ri.implement_one(ref, dry_run=False)
    assert _read(ref)["failure"]["code"] == "no-commits"
    assert "refusal" not in _read(ref)
    assert result.implement_refusal is None
    assert gh.comments == []


def test_t5_an_exhausted_ledger_outranks_the_marker(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD, exhausted=True)
    result = ri.implement_one(ref, dry_run=False)
    assert _read(ref)["status"] == "accepted"
    assert result.implement_refusal is None
    assert result.error is not None
    assert result.error.startswith(ri.VERIFICATION_BUDGET_EXHAUSTED_ERROR_PREFIX)


@pytest.mark.parametrize(
    "marker",
    [
        ri.RefusalMarker(reason="r", kind="scope", verification_budget_exhausted=True),
        ri.RefusalMarker(reason="r", kind="scope", insufficient_evidence=True),
    ],
)
def test_review_path_flags_are_not_an_implement_refusal(
    monkeypatch: Any, tmp_path: Path, marker: ri.RefusalMarker
) -> None:
    ref = _make_ref(tmp_path)
    _reach_the_sdk(monkeypatch, tmp_path, marker=marker)
    ri.implement_one(ref, dry_run=False)
    assert _read(ref)["failure"]["code"] == "no-commits"


def test_t6_a_commit_beside_a_marker_ignores_the_marker(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD, commits=True)
    # Past step 6 the run pushes; stop it at the first post-commit step so the
    # test needs no push stubs. Reaching it proves the marker did not divert.
    reached: list[bool] = []

    def stop(*_a: Any, **_kw: Any) -> list:
        reached.append(True)
        raise RuntimeError("past the commit check")

    monkeypatch.setattr(ri, "_detect_chart_major_bumps", stop)
    result = ri.implement_one(ref, dry_run=False)
    assert reached == [True]
    assert result.implement_refusal is None
    assert "refusal" not in _read(ref)


def test_t7_a_tracked_marker_is_not_a_refusal(repo: Path) -> None:
    _write_marker(repo, {"refused": True, "kind": "scope", "reason": "r"})
    _git(repo, "add", ri.REFUSAL_MARKER_FILENAME)
    assert ri._read_refusal_marker(repo) is None


def test_t8_a_lost_compare_and_swap_writes_and_comments_nothing(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD)
    monkeypatch.setattr(ri, "_status_is_still_ours", lambda *_a, **_kw: False)
    result = ri.implement_one(ref, dry_run=False)
    assert "refusal" not in _read(ref)
    assert gh.comments == []
    assert result.error is not None and "not recorded" in result.error
    # Nothing durable records the decline, so it must count as a failure.
    assert result.implement_refusal is None
    assert ri._batch_outcome([result]).failed == 1


def test_a_re_accepted_run_clears_the_previous_refusal_block(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD)
    ri.implement_one(ref, dry_run=False)
    assert "refusal" in _read(ref)
    # An operator re-accepts it; the next run declines nothing and commits nothing.
    status = _read(ref)
    status["status"] = "accepted"
    ref.status_path.write_text(yaml.safe_dump(status), encoding="utf-8")
    monkeypatch.setattr(ri, "_read_refusal_marker", lambda *_a, **_kw: None)
    again = ri.ProposalRef(
        service=ref.service, slug=ref.slug, proposal_dir=ref.proposal_dir, status="accepted", approval_ok=True,
    )
    ri.implement_one(again, dry_run=False)
    after = _read(ref)
    assert after["failure"]["code"] == "no-commits"
    assert after.get("refusal") is None


def test_the_comment_accepts_a_numeric_string_issue(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    status = _read(ref)
    status["source"]["issue"] = "1446"
    del status["source"]["url"]
    ref.status_path.write_text(yaml.safe_dump(status), encoding="utf-8")
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD)
    ri.implement_one(ref, dry_run=False)
    assert len(gh.comments) == 1


def test_t9_the_comment_is_idempotent_per_attempt(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD)
    ri.implement_one(ref, dry_run=False)
    attempt_id = _read(ref)["attempt"]["id"]
    body = gh.comments[0]
    assert ri.REFUSAL_COMMENT_MARKER.format(attempt_id=attempt_id) in body
    assert "refused-blocked" in body and HOLD.recommendation in body
    # Same attempt again: the marker is already on the issue.
    again = _Gh(existing=[{"body": body}])
    monkeypatch.setattr(ri, "_run", again.run)
    monkeypatch.setattr(ri, "_github_json", again.json)
    assert ri._comment_refusal_on_source_issue(ref, HOLD, attempt_id=attempt_id) is False
    assert again.comments == []


def test_t9_mentions_in_model_prose_do_not_notify(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    marker = ri.RefusalMarker(reason="ask @someone", kind="scope", recommendation="ping @org/team")
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=marker)
    ri.implement_one(ref, dry_run=False)
    assert "@someone" not in gh.comments[0]
    assert "@org/team" not in gh.comments[0]


@pytest.mark.parametrize("failure", ["listing", "post", "policy", "closed", "unreadable"])
def test_t9_comment_failures_never_change_the_outcome(
    monkeypatch: Any, tmp_path: Path, failure: str
) -> None:
    ref = _make_ref(tmp_path)
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=HOLD, gh=_Gh(listing_fails=failure == "listing"))
    if failure == "post":
        def boom(cmd: list[str], *_a: Any, **_kw: Any) -> None:
            if cmd[:3] == ["gh", "issue", "comment"]:
                raise subprocess.CalledProcessError(1, cmd)
        monkeypatch.setattr(ri, "_run", boom)
    if failure == "policy":
        def refuse(_decision: Any) -> None:
            raise ri.policy_checkpoint.PolicyRefused("no")
        monkeypatch.setattr(ri.policy_checkpoint, "require", refuse)
    if failure in ("closed", "unreadable"):
        # The admission gate reads the issue first; only the comment's own
        # read sees it closed or unreadable.
        calls: list[str] = []

        def verdict(*_a: Any, stage: str = "", **_kw: Any) -> SourceIssueVerdict:
            calls.append(stage)
            if stage != "refusal-comment":
                return OPEN
            if failure == "closed":
                return SourceIssueVerdict(known=True, failure={"code": "source-resolved"}, issue_ref="x")
            return SourceIssueVerdict(known=False, failure=None, issue_ref="x")

        monkeypatch.setattr(ri, "read_source_issue", verdict)
    result = ri.implement_one(ref, dry_run=False)
    assert _read(ref)["failure"]["code"] == "refused-blocked"
    assert result.implement_refusal == "blocked"
    assert gh.comments == []


def test_t9_a_no_op_refusal_posts_no_comment(monkeypatch: Any, tmp_path: Path) -> None:
    ref = _make_ref(tmp_path)
    gh = _reach_the_sdk(monkeypatch, tmp_path, marker=ri.RefusalMarker(reason="already on main"))
    result = ri.implement_one(ref, dry_run=False)
    assert _read(ref)["failure"]["code"] == "refused-no-op"
    assert result.implement_refusal == "no-op"
    assert gh.comments == []


# ---------------------------------------------------------------------------
# T10: completion and batch accounting
# ---------------------------------------------------------------------------
def _bare_ref(tmp_path: Path) -> ri.ProposalRef:
    return ri.ProposalRef(service="s", slug="x", proposal_dir=tmp_path, status="accepted")


def test_t10_a_refusal_is_a_bounded_refusal(tmp_path: Path) -> None:
    assert ic.STOP_REASON_OUTCOMES["implement_refused"] == ic.OUTCOME_BOUNDED_REFUSAL
    ref = _bare_ref(tmp_path)
    scope = ri.ImplementResult(ref=ref, pr_url=None, error="implementer declined: x", implement_refusal="scope")
    no_op = ri.ImplementResult(ref=ref, pr_url=None, error="implementer declined: x", implement_refusal="no-op")
    assert ri._classify_result(scope, remaining=False)[:2] == ("bounded_refusal", "implement_refused")
    assert ri._classify_result(no_op, remaining=False)[:2] == ("bounded_refusal", "deliberate_no_op")


def test_t10_a_refusal_alone_does_not_turn_the_batch_red(tmp_path: Path) -> None:
    ref = _bare_ref(tmp_path)
    refused = ri.ImplementResult(ref=ref, pr_url=None, error="implementer declined: x", implement_refusal="blocked")
    outcome = ri._batch_outcome([refused])
    assert (outcome.failed, outcome.refused) == (0, 1)
    crashed = ri.ImplementResult(ref=ref, pr_url=None, error="implementer produced no commits")
    assert ri._batch_outcome([refused, crashed]).failed == 1
    assert refused.counts_toward_limit is True


# ---------------------------------------------------------------------------
# T11: the prompt
# ---------------------------------------------------------------------------
def test_t11_the_initial_prompt_documents_the_typed_marker(tmp_path: Path) -> None:
    ref = _bare_ref(tmp_path)
    prompt = ri._build_prompt(ref)
    assert ri.REFUSAL_MARKER_FILENAME in prompt
    for kind in sorted(ri.REFUSAL_KINDS):
        assert f"`{kind}`" in prompt, kind
    assert '"recommendation"' in prompt
    assert "Never write it next to a" in prompt
