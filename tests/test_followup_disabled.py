"""Automatic review follow-up is off on this release line, except for
portfolio proposal PRs.

Every test here runs the shipped switch (never the `followup_enabled`
fixture) and drives one way a follow-up model run could start. The
implementer cases use a real local git repository, so "nothing was pushed"
is read from the remote ref rather than from a mock.
"""
from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from orchestrator import pr_adoption, run_implementer, run_shepherd
from orchestrator.ci_checks import CheckBlocker, CIStatus

SERVICE = "mctl-web"
SLUG = "test-slug"
BRANCH = f"feat/agents-{SLUG}"
ADOPTED_BRANCH = "fix/by-hand"
HEAD_SHA = "a" * 40
PR_URL = f"https://github.com/mctlhq/{SERVICE}/pull/42"
MARKER = "review-followup-disabled"

REVIEW_BUNDLE = {"p1": True, "p2": False, "summaries": ["[P1] README.md: fix it"]}
CI_BUNDLE = {
    "summaries": [],
    "work_class": "ci-remediation",
    "head_sha": HEAD_SHA,
    "ci_failures": [{"check": "lint", "conclusion": "FAILURE", "log_excerpt": "boom"}],
}


# ---------------------------------------------------------------------------
# Implementer
# ---------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


class _Remote:
    """A bare origin with a default branch and two PR branches."""

    def __init__(self, tmp_path: Path) -> None:
        self.bare = tmp_path / "origin.git"
        seed = tmp_path / "seed"
        seed.mkdir()
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.bare))
        _git(seed, "init", "-q", "-b", "main")
        (seed / "README.md").write_text("hi\n", encoding="utf-8")
        _git(seed, "add", "README.md")
        _git(seed, "commit", "-qm", "init")
        _git(seed, "remote", "add", "origin", str(self.bare))
        _git(seed, "push", "-q", "origin", "main")
        for branch in (BRANCH, ADOPTED_BRANCH):
            _git(seed, "checkout", "-q", "-b", branch, "main")
            (seed / "change.txt").write_text(f"{branch}\n", encoding="utf-8")
            _git(seed, "add", "change.txt")
            _git(seed, "commit", "-qm", "change")
            _git(seed, "push", "-q", "origin", branch)

    def head(self, branch: str) -> str:
        return _git(self.bare, "rev-parse", f"refs/heads/{branch}")


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    """Everything around a follow-up, with every step that matters recorded."""
    remote = _Remote(tmp_path)
    events: list[str] = []
    clones: list[Path] = []

    def clone(_service, _slug):
        events.append("clone")
        target = tmp_path / f"clone-{len(clones)}"
        clones.append(target)
        _git(tmp_path, "clone", "-q", str(remote.bare), str(target))
        _git(target, "config", "user.email", "t@example.com")
        _git(target, "config", "user.name", "t")
        return target

    async def model(repo_dir, *_args, **_kwargs):
        events.append("model")
        (repo_dir / "follow-up.txt").write_text("done\n", encoding="utf-8")
        _git(repo_dir, "add", "follow-up.txt")
        _git(repo_dir, "commit", "-qm", "follow-up")

    def record(name, value=None):
        def _inner(*_a, **_kw):
            events.append(name)
            return value

        return _inner

    monkeypatch.setattr(run_implementer, "_clone_target", clone)
    monkeypatch.setattr(run_implementer, "_run_implementer_agent", model)
    monkeypatch.setattr(run_implementer, "_stage_implementer_agent", lambda *_a: None)
    monkeypatch.setattr(run_implementer, "refresh_github_token", lambda: None)
    monkeypatch.setattr(run_implementer, "ensure_auth_for_sdk", record("sdk-auth"))
    monkeypatch.setattr(run_implementer, "_setup_run_token", record("run-token"))
    monkeypatch.setattr(run_implementer, "_adopted_pr_is_fork", record("github-read", False))
    monkeypatch.setattr(run_implementer, "_acquire_claim", record("claim"))
    monkeypatch.setenv("MCTL_SERVICE_SKILLS", "off")

    state_dir = tmp_path / "state"
    return type("World", (), {
        "remote": remote, "events": events, "state_dir": state_dir, "tmp": tmp_path,
    })()


def _proposal(state_dir: Path, status: str) -> Path:
    proposal_dir = state_dir / SERVICE / "proposals" / SLUG
    proposal_dir.mkdir(parents=True)
    (proposal_dir / ".status.yaml").write_text(
        yaml.safe_dump({"status": status, "pr": PR_URL}), encoding="utf-8"
    )
    (proposal_dir / "tasks.md").write_text("- [ ] task\n", encoding="utf-8")
    return proposal_dir


def _adoption_record(state_dir: Path) -> Path:
    record_dir = state_dir / SERVICE / "adopted-prs" / "pr-42"
    record_dir.mkdir(parents=True)
    (record_dir / ".prref.yaml").write_text(
        yaml.safe_dump({"status": "implemented", "pr": PR_URL, "head_branch": ADOPTED_BRANCH}),
        encoding="utf-8",
    )
    return record_dir


def _cli(monkeypatch, world, bundle: dict, *extra: str) -> int:
    bundle_path = world.tmp / "feedback.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "run_implementer.py", "--service", SERVICE, "--state-dir", str(world.state_dir),
        "--review-feedback", str(bundle_path), *extra,
    ])
    try:
        run_implementer.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


@pytest.mark.parametrize("status", ["implemented", "review-fixing"])
@pytest.mark.parametrize("bundle", [REVIEW_BUNDLE, CI_BUNDLE], ids=["review", "ci-fix"])
def test_cli_follow_up_does_not_run(world, monkeypatch, capsys, status, bundle) -> None:
    _proposal(world.state_dir, status)
    before = world.remote.head(BRANCH)

    code = _cli(monkeypatch, world, bundle, "--slug", SLUG)

    assert world.remote.head(BRANCH) == before  # nothing pushed
    assert world.events == []
    assert code == run_implementer.EXIT_POLICY_REFUSED == 53
    assert MARKER in capsys.readouterr().err


def test_cli_adopted_follow_up_does_not_run(world, monkeypatch, capsys) -> None:
    _adoption_record(world.state_dir)
    before = world.remote.head(ADOPTED_BRANCH)

    code = _cli(monkeypatch, world, REVIEW_BUNDLE, "--adopted-pr", PR_URL)

    assert world.remote.head(ADOPTED_BRANCH) == before
    assert world.events == []
    assert code == 53
    assert MARKER in capsys.readouterr().err


def test_cli_dry_run_follow_up_is_refused_too(world, monkeypatch) -> None:
    _proposal(world.state_dir, "implemented")

    assert _cli(monkeypatch, world, REVIEW_BUNDLE, "--slug", SLUG, "--dry-run") == 53
    assert world.events == []


@pytest.mark.parametrize("branch", [None, ADOPTED_BRANCH], ids=["proposal", "adopted"])
def test_library_follow_up_does_not_run(world, branch) -> None:
    """The second gate: a caller that never goes through `main()`."""
    proposal_dir = _proposal(world.state_dir, "implemented")
    ref = run_implementer.ProposalRef(
        service=SERVICE, slug=SLUG, proposal_dir=proposal_dir, status="implemented",
    )
    pushed = branch or BRANCH
    before = world.remote.head(pushed)

    result = run_implementer.review_feedback_one(ref, REVIEW_BUNDLE, branch=branch)

    assert world.remote.head(pushed) == before
    assert world.events == []
    assert result.pr_url is None
    assert result.error is not None
    assert run_implementer._review_feedback_exit_code(result.error) == 53


def test_the_switch_reads_nothing() -> None:
    """No environment, file or configuration input: the module imports nothing,
    the allowlist is a literal and the function is one expression over it."""
    from orchestrator import followup_policy

    tree = ast.parse(Path(followup_policy.__file__).read_text(encoding="utf-8"))
    imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert [n.module for n in imports if isinstance(n, ast.ImportFrom)] == ["__future__"]
    assert all(isinstance(n, ast.ImportFrom) for n in imports)
    function = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "followup_enabled"
    )
    statements = [n for n in function.body if not isinstance(n, ast.Expr)]
    assert len(statements) == 1
    assert isinstance(statements[0], ast.Return)
    names = {n.id for n in ast.walk(statements[0]) if isinstance(n, ast.Name)}
    assert names == {"service", "FOLLOWUP_SERVICES", "adopted"}
    assert not [n for n in ast.walk(statements[0]) if isinstance(n, (ast.Call, ast.Attribute))]
    allowlist = next(
        n for n in tree.body
        if isinstance(n, ast.Assign) and n.targets[0].id == "FOLLOWUP_SERVICES"  # type: ignore[attr-defined]
    )
    assert ast.unparse(allowlist.value) == "frozenset({'portfolio'})"
    assert followup_policy.FOLLOWUP_SERVICES == frozenset({"portfolio"})


@pytest.mark.parametrize(
    ("service", "adopted", "expected"),
    [
        ("portfolio", False, True),
        ("portfolio", True, False),
        (SERVICE, False, False),
        ("mctl-agents", False, False),
        ("Portfolio", False, False),
        ("", False, False),
        (None, False, False),
    ],
)
def test_only_a_portfolio_proposal_pr_gets_a_follow_up(service, adopted, expected) -> None:
    from orchestrator import followup_policy

    assert followup_policy.followup_enabled(service, adopted=adopted) is expected
    assert followup_policy.followup_enabled() is False


# ---------------------------------------------------------------------------
# Shepherd
# ---------------------------------------------------------------------------
def _pr(**overrides) -> run_shepherd.PRSnapshot:
    fields = {
        "number": 42, "repo": f"mctlhq/{SERVICE}", "state": "OPEN", "merged": False,
        "closed_unmerged": False, "merge_commit": None, "close_comment_or_default": "",
        "head_sha": HEAD_SHA, "head_pushed_at": "2026-04-29T10:00:00Z",
        "merge_state_status": "CLEAN", "checks_green": True, "is_draft": False,
        "review_decision": "", "changed_paths": run_shepherd.ChangedPaths.complete(("a.py",)),
    }
    fields.update(overrides)
    return run_shepherd.PRSnapshot(**fields)


def _finding() -> run_shepherd.CodexFinding:
    return run_shepherd.CodexFinding(
        body="![P1 Badge] fix it", path="a.py", line=1, commit_id=HEAD_SHA,
        created_at="2026-04-29T11:00:00Z", severity="P1",
    )


def _check() -> CheckBlocker:
    return CheckBlocker(
        name="lint", workflow="PR validation", job="lint", step="ruff", conclusion="FAILURE",
        url="https://github.com/mctlhq/mctl-web/actions/runs/999", run_id="999",
        head_sha=HEAD_SHA, excerpt="boom", kind="actionable", required=True,
    )


BLOCKERS = {
    "review": ([_finding()], ()),
    "ci-fix": ([], (_check(),)),
    "mixed": ([_finding()], (_check(),)),
}


@pytest.fixture
def shepherd(monkeypatch):
    """GitHub answers a PR with blockers; every costly or mutating step of a
    follow-up is recorded. `set_blockers` picks what blocks."""
    calls: list[str] = []
    state = {"findings": [_finding()], "checks": ()}

    def record(name, value=None):
        def _inner(*_a, **_kw):
            calls.append(name)
            return value

        return _inner

    async def summariser(_findings):
        calls.append("summariser")
        return {"p1": True, "p2": False, "summaries": ["fix"]}

    class _Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fork(cmd, **_kw):
        calls.append("fork")
        return _Done()

    monkeypatch.setattr(run_shepherd, "_fetch_pr_snapshot", lambda *_a: _pr())
    monkeypatch.setattr(
        run_shepherd, "read_codex_review",
        lambda _pr_: run_shepherd.CodexReview(
            has_responded=True, findings=state["findings"], head_verdict="APPROVED",
        ),
    )
    monkeypatch.setattr(
        run_shepherd, "read_copilot_review",
        lambda _pr_: run_shepherd.CopilotReview(has_responded=False, findings_count=0),
    )
    monkeypatch.setattr(
        run_shepherd, "read_required_checks",
        lambda _pr_: CIStatus(known=True, head_sha=HEAD_SHA, pending=False, blockers=state["checks"]),
    )
    monkeypatch.setattr(
        run_shepherd, "fetch_failure_logs",
        lambda _repo, checks: calls.append("ci-logs") or checks,
    )
    monkeypatch.setattr(run_shepherd, "_format_bundle_via_sdk", summariser)
    monkeypatch.setattr(run_shepherd.subprocess, "run", fork)
    monkeypatch.setattr(run_shepherd, "read_agy_advisory", record("advisory"))
    monkeypatch.setattr(run_shepherd, "trigger_review", record("review-request"))
    monkeypatch.setattr(run_shepherd, "post_refusal_replies", record("reply"))
    monkeypatch.setattr(run_shepherd, "merge_pr", record("merge", (True, "c" * 40)))
    monkeypatch.setattr(run_shepherd, "refresh_github_token", lambda: None)

    def set_blockers(kind: str) -> None:
        findings, checks = BLOCKERS[kind]
        state["findings"], state["checks"] = list(findings), checks

    return type("Shepherd", (), {"calls": calls, "set_blockers": staticmethod(set_blockers)})()


def _ref(tmp_path: Path, status: str = "implemented", **kwargs) -> run_shepherd.ProposalRef:
    proposal_dir = _proposal(tmp_path, status)
    return run_shepherd.ProposalRef(
        service=SERVICE, slug=SLUG, proposal_dir=proposal_dir, status=status, pr_url=PR_URL, **kwargs,
    )


def _alerts(out: str) -> list[str]:
    return [line for line in out.splitlines() if MARKER in line and line.startswith("alert: ")]


@pytest.mark.parametrize("mode", [run_shepherd.FULL, run_shepherd.FIX_ONLY])
@pytest.mark.parametrize("status", ["implemented", "review-fixing"])
@pytest.mark.parametrize("kind", sorted(BLOCKERS))
def test_shepherd_holds_before_any_spend(shepherd, tmp_path, capsys, mode, status, kind) -> None:
    shepherd.set_blockers(kind)
    ref = _ref(tmp_path, status, mode=mode)

    result = run_shepherd.process_one(ref, state_dir=tmp_path)

    assert shepherd.calls == []
    assert (result.decision, result.error) == ("wait", None)
    findings, checks = BLOCKERS[kind]
    assert _alerts(capsys.readouterr().out) == [
        f"alert: {MARKER} service={SERVICE} slug={SLUG} pr=mctlhq/{SERVICE}#42 head={HEAD_SHA} "
        f"review_findings={len(findings)} failing_checks={len(checks)}"
    ]
    recorded = yaml.safe_load(ref.status_path.read_text(encoding="utf-8"))
    assert recorded["status"] == status
    assert not {"review_attempts", "harness_failures", "refusals", "notes"} & set(recorded)


def test_repeated_ticks_do_not_churn(shepherd, tmp_path, capsys) -> None:
    """More ticks than any counter allows: nothing is charged, nothing flips,
    nothing merges, and the record stops changing after the first tick."""
    shepherd.set_blockers("mixed")
    ref = _ref(tmp_path)
    run_shepherd.process_one(ref, state_dir=tmp_path)
    settled = ref.status_path.read_bytes()

    for _ in range(run_shepherd.MAX_REVIEW_ATTEMPTS + run_shepherd.MAX_HARNESS_FAILURES + 2):
        result = run_shepherd.process_one(ref, state_dir=tmp_path)
        assert result.decision == "wait"

    assert ref.status_path.read_bytes() == settled
    assert (ref.review_attempts, ref.harness_failures, ref.refusals) == (0, 0, 0)
    assert shepherd.calls == []
    assert len(_alerts(capsys.readouterr().out)) == 1 + run_shepherd.MAX_REVIEW_ATTEMPTS + (
        run_shepherd.MAX_HARNESS_FAILURES + 2
    )


def test_a_spent_attempt_budget_still_goes_to_a_human(shepherd, tmp_path) -> None:
    """Unchanged behaviour: a proposal that already used every attempt is
    still handed over as review-stuck, with no model run."""
    ref = _ref(tmp_path, review_attempts=run_shepherd.MAX_REVIEW_ATTEMPTS)

    result = run_shepherd.process_one(ref, state_dir=tmp_path)

    assert result.decision == "review-stuck"
    assert shepherd.calls == []


def test_reconcile_leaves_a_held_proposal_alone(shepherd, tmp_path, monkeypatch) -> None:
    ref = _ref(tmp_path)
    run_shepherd.process_one(ref, state_dir=tmp_path)
    monkeypatch.setattr(run_shepherd, "find_pr_for_proposal", lambda *_a, **_kw: _pr())

    run_shepherd.reconcile_one(ref, state_dir=tmp_path)
    settled = ref.status_path.read_bytes()
    second = run_shepherd.reconcile_one(ref, state_dir=tmp_path)
    held = run_shepherd.process_one(ref, state_dir=tmp_path)

    assert second.decision == "wait"
    assert held.decision == "wait"
    assert ref.status_path.read_bytes() == settled
    assert shepherd.calls == []


def test_shepherd_holds_a_healed_in_progress_proposal(shepherd, tmp_path) -> None:
    ref = _ref(tmp_path, "in-progress")

    result = run_shepherd.process_one(ref, state_dir=tmp_path)

    assert result.decision == "wait"
    assert ref.status == "implemented"
    assert shepherd.calls == []


def test_shepherd_holds_an_adopted_pr(shepherd, tmp_path) -> None:
    record_dir = _adoption_record(tmp_path)
    ref = pr_adoption.PRRef(
        service=SERVICE, slug="pr-42", proposal_dir=record_dir, status="implemented",
        pr_url=PR_URL, repo=f"mctlhq/{SERVICE}", number=42, head_branch=ADOPTED_BRANCH,
    )

    result = run_shepherd.process_one(ref, state_dir=tmp_path)

    assert result.decision == "wait"
    assert shepherd.calls == []


@pytest.mark.parametrize("kind", sorted(BLOCKERS))
def test_apply_followup_refuses_before_any_spend(shepherd, kind) -> None:
    findings, checks = BLOCKERS[kind]

    with pytest.raises(RuntimeError, match="follow-up is disabled"):
        run_shepherd.apply_followup(SERVICE, SLUG, run_shepherd.Blockers(list(findings), list(checks)))

    assert shepherd.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--service", SERVICE, "--slug", SLUG],
        ["--service", SERVICE, "--fix-only"],
    ],
    ids=["scheduled-sweep", "targeted-tick", "fix-only"],
)
def test_shepherd_run_succeeds_without_a_follow_up(shepherd, tmp_path, monkeypatch, capsys, argv) -> None:
    """The in-loop tick and the cron both read the process exit code: a held
    proposal is a clean run, so nothing retries or fails on it."""
    from orchestrator import auth

    ref = _ref(tmp_path)
    monkeypatch.setattr(auth, "ensure_auth_for_sdk", lambda: None)
    monkeypatch.setattr(run_shepherd, "_filter_dev_loop_owned", lambda refs: refs)
    monkeypatch.setattr(pr_adoption, "adoption_enabled", lambda: False)
    monkeypatch.setattr(
        "sys.argv", ["run_shepherd.py", "--state-dir", str(tmp_path), "--budget", "100", *argv]
    )

    run_shepherd.main()  # returns: no SystemExit

    out = capsys.readouterr().out
    assert shepherd.calls == []
    assert len(_alerts(out)) == 1
    assert f"{SERVICE}/{SLUG}: wait" in out
    assert yaml.safe_load(ref.status_path.read_text(encoding="utf-8"))["status"] == "implemented"


# ---------------------------------------------------------------------------
# The one allowed service
# ---------------------------------------------------------------------------
ALLOWED = "portfolio"


def _allowed_ref(tmp_path: Path, **kwargs) -> run_shepherd.ProposalRef:
    return run_shepherd.ProposalRef(
        service=ALLOWED, slug=SLUG, proposal_dir=_proposal(tmp_path, "implemented"),
        status="implemented", pr_url=f"https://github.com/mctlhq/{ALLOWED}/pull/42", **kwargs,
    )


@pytest.mark.parametrize("kind", sorted(BLOCKERS))
def test_shepherd_follows_up_on_a_portfolio_proposal(shepherd, tmp_path, monkeypatch, capsys, kind) -> None:
    """The shipped switch, no fixture: the shepherd gets past the hold and
    hands the blockers to `apply_followup` for the allowed service."""
    shepherd.set_blockers(kind)
    seen: list[tuple] = []

    def followup(service, slug, blockers, **kwargs):
        seen.append((service, slug, kwargs.get("adopted_pr")))
        return {"returncode": 0, "followup_pushed": True}

    monkeypatch.setattr(run_shepherd, "apply_followup", followup)
    monkeypatch.setattr(run_shepherd, "_fetch_pr_snapshot", lambda *_a: _pr(repo=f"mctlhq/{ALLOWED}"))

    run_shepherd.process_one(_allowed_ref(tmp_path), state_dir=tmp_path)

    assert seen == [(ALLOWED, SLUG, None)]
    assert _alerts(capsys.readouterr().out) == []


def test_shepherd_still_holds_an_adopted_portfolio_pr(shepherd, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(run_shepherd, "_fetch_pr_snapshot", lambda *_a: _pr(repo=f"mctlhq/{ALLOWED}"))
    ref = _allowed_ref(tmp_path, is_adopted=True)

    result = run_shepherd.process_one(ref, state_dir=tmp_path)

    assert shepherd.calls == []
    assert result.decision == "wait"
    assert len(_alerts(capsys.readouterr().out)) == 1


def test_apply_followup_refuses_an_adopted_portfolio_pr(shepherd) -> None:
    findings, checks = BLOCKERS["review"]
    with pytest.raises(RuntimeError, match="follow-up is disabled"):
        run_shepherd.apply_followup(
            ALLOWED, "pr-42", run_shepherd.Blockers(list(findings), list(checks)),
            adopted_pr=f"https://github.com/mctlhq/{ALLOWED}/pull/42",
        )
    assert shepherd.calls == []


def test_cli_refuses_an_adopted_portfolio_follow_up(world, monkeypatch, capsys) -> None:
    bundle_path = world.tmp / "feedback.json"
    bundle_path.write_text(json.dumps(REVIEW_BUNDLE), encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "run_implementer.py", "--service", ALLOWED, "--state-dir", str(world.state_dir),
        "--review-feedback", str(bundle_path),
        "--adopted-pr", f"https://github.com/mctlhq/{ALLOWED}/pull/42",
    ])

    with pytest.raises(SystemExit) as exit_info:
        run_implementer.main()

    assert exit_info.value.code == 53
    assert world.events == []
    assert MARKER in capsys.readouterr().err


def test_library_refuses_an_adopted_portfolio_follow_up(world) -> None:
    ref = run_implementer.ProposalRef(
        service=ALLOWED, slug="pr-42", proposal_dir=_adoption_record(world.state_dir), status="implemented",
    )

    result = run_implementer.review_feedback_one(ref, REVIEW_BUNDLE, branch=ADOPTED_BRANCH)

    assert world.events == []
    assert result.pr_url is None
    assert run_implementer._review_feedback_exit_code(result.error) == 53


@pytest.mark.parametrize("kind", sorted(BLOCKERS))
def test_apply_followup_runs_for_a_portfolio_proposal(shepherd, kind) -> None:
    """The shipped switch at the `apply_followup` gate: a proposal slug of the
    allowed service gets its bundle built."""
    findings, checks = BLOCKERS[kind]

    bundle = run_shepherd.apply_followup(
        ALLOWED, SLUG, run_shepherd.Blockers(list(findings), list(checks)), skip_subprocess=True,
    )

    assert isinstance(bundle, dict)
    assert ("summariser" in shepherd.calls) is bool(findings)
    assert ("ci-logs" in shepherd.calls) is bool(checks)
    assert "fork" not in shepherd.calls


def test_library_follow_up_runs_for_a_portfolio_proposal(world) -> None:
    """The shipped switch at the implementer's library gate: a proposal ref of
    the allowed service is not refused and reaches the clone."""
    proposal_dir = world.state_dir / ALLOWED / "proposals" / SLUG
    proposal_dir.mkdir(parents=True)
    (proposal_dir / ".status.yaml").write_text(
        yaml.safe_dump({"status": "implemented", "pr": f"https://github.com/mctlhq/{ALLOWED}/pull/42"}),
        encoding="utf-8",
    )
    (proposal_dir / "tasks.md").write_text("- [ ] task\n", encoding="utf-8")
    ref = run_implementer.ProposalRef(
        service=ALLOWED, slug=SLUG, proposal_dir=proposal_dir, status="implemented",
    )

    result = run_implementer.review_feedback_one(ref, REVIEW_BUNDLE)

    assert "clone" in world.events
    assert not (result.error or "").startswith(run_implementer.POLICY_REFUSED_ERROR_PREFIX)


def test_cli_follow_up_is_not_refused_for_a_portfolio_proposal(world, monkeypatch, capsys) -> None:
    """The shipped switch at the CLI gate: the run gets past the policy check
    (whatever happens after it is not this test's subject)."""
    world.state_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = world.tmp / "feedback.json"
    bundle_path.write_text(json.dumps(REVIEW_BUNDLE), encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "run_implementer.py", "--service", ALLOWED, "--state-dir", str(world.state_dir),
        "--review-feedback", str(bundle_path), "--slug", SLUG, "--dry-run",
    ])

    try:
        run_implementer.main()
        code: object = 0
    except SystemExit as exc:
        code = exc.code

    assert code != 53
    assert MARKER not in capsys.readouterr().err
