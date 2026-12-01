"""Quota-exhaustion classification for the Tier 2 implementer (mctl-agents#364).

Mirrors tests/test_run_issue_investigator.py's rate-limit coverage (the
sibling agent that already got this right) and
tests/test_run_implementer_timeout.py's `_fake_client_factory` pattern for
driving `_run_implementer_agent` directly.
"""
from __future__ import annotations

from pathlib import Path

import anyio
import pytest
import yaml

from orchestrator import rate_limit, run_implementer
from orchestrator.rate_limit import RateLimitObservation
from tests.conftest import result_message


# ---------------------------------------------------------------------------
# Fakes — same shape as test_run_implementer_timeout.py's, local so this file
# has no cross-file import dependency.
# ---------------------------------------------------------------------------
class _FakeClient:
    def __init__(self, *, options, message_gen):
        self._message_gen = message_gen

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        async for message in self._message_gen():
            yield message

    async def receive_messages(self):
        async for message in self._message_gen():
            yield message


def _fake_client_factory(message_gen):
    def _factory(*, options):
        return _FakeClient(options=options, message_gen=message_gen)
    return _factory


class RateLimitEvent:
    """Duck-typed stand-in for claude_agent_sdk.RateLimitEvent — the module
    under test never imports the SDK, so its own check is purely on
    `type(message).__name__` and `getattr`, and a plain class with the right
    name and attribute satisfies it exactly like the real one would."""

    def __init__(self, *, status, resets_at=None, rate_limit_type=None, overage_disabled_reason=None):
        self.rate_limit_info = type(
            "RateLimitInfo",
            (),
            {
                "status": status,
                "resets_at": resets_at,
                "rate_limit_type": rate_limit_type,
                "overage_disabled_reason": overage_disabled_reason,
            },
        )()


# ---------------------------------------------------------------------------
# T1/T2 — _run_implementer_agent classification
# ---------------------------------------------------------------------------
def test_agent_raises_on_429_result(tmp_path, monkeypatch) -> None:
    async def messages():
        yield RateLimitEvent(
            status="rejected", resets_at=1789509600,
            rate_limit_type="seven_day", overage_disabled_reason="out_of_credits",
        )
        yield result_message(is_error=True, api_error_status=429)

    monkeypatch.setattr(run_implementer, "ClaudeSDKClient", _fake_client_factory(messages))
    monkeypatch.setattr(run_implementer, "IMPLEMENTER_TIMEOUT_SECONDS", 5)

    with pytest.raises(run_implementer.RateLimitExhaustedError) as exc_info:
        anyio.run(run_implementer._run_implementer_agent, tmp_path, "prompt", tmp_path)

    observation = exc_info.value.observation
    assert observation is not None
    assert observation.rate_limit_type == "seven_day"
    assert observation.overage_disabled_reason == "out_of_credits"
    assert observation.resets_at_epoch == 1789509600
    assert observation.resets_at is not None


def test_agent_does_not_raise_on_clean_result(tmp_path, monkeypatch) -> None:
    async def messages():
        yield result_message(is_error=False)

    monkeypatch.setattr(run_implementer, "ClaudeSDKClient", _fake_client_factory(messages))
    monkeypatch.setattr(run_implementer, "IMPLEMENTER_TIMEOUT_SECONDS", 5)

    anyio.run(run_implementer._run_implementer_agent, tmp_path, "prompt", tmp_path)


def test_agent_does_not_raise_on_500(tmp_path, monkeypatch) -> None:
    """A different api_error_status must still reach the generic failure
    path — mirrors tests/test_run_issue_investigator.py's 500 case."""
    async def messages():
        yield result_message(is_error=True, api_error_status=500)

    monkeypatch.setattr(run_implementer, "ClaudeSDKClient", _fake_client_factory(messages))
    monkeypatch.setattr(run_implementer, "IMPLEMENTER_TIMEOUT_SECONDS", 5)

    anyio.run(run_implementer._run_implementer_agent, tmp_path, "prompt", tmp_path)


def test_agent_classifies_a_rate_limit_seen_during_the_drain(tmp_path, monkeypatch) -> None:
    """A 429 hit while awaiting a delegated child must not be lost — mirrors
    the loss mctl-agents#366 fixed for orphaned sub-agents."""
    from claude_agent_sdk import TaskStartedMessage

    async def messages():
        yield TaskStartedMessage(
            subtype="task_started", data={}, task_id="t1",
            description="work", uuid="u", session_id="s", task_type="local_agent",
        )
        yield result_message(is_error=False)  # turn 1 ends, child still live
        yield result_message(is_error=True, api_error_status=429)  # hit during drain

    monkeypatch.setattr(run_implementer, "ClaudeSDKClient", _fake_client_factory(messages))
    monkeypatch.setattr(run_implementer, "IMPLEMENTER_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(run_implementer, "IMPLEMENTER_DRAIN_TIMEOUT_SECONDS", 5)

    with pytest.raises(run_implementer.RateLimitExhaustedError):
        anyio.run(run_implementer._run_implementer_agent, tmp_path, "prompt", tmp_path)


# ---------------------------------------------------------------------------
# implement_one() classification — same harness as
# tests/test_run_implementer_idempotency.py's `make_ref`/`read_status`.
# ---------------------------------------------------------------------------
def make_ref(tmp_path: Path, status: str = "accepted") -> run_implementer.ProposalRef:
    proposal = tmp_path / "mctl-agents" / "proposals" / "rate-limited-example"
    proposal.mkdir(parents=True)
    (proposal / ".status.yaml").write_text(
        yaml.safe_dump({"status": status}), encoding="utf-8",
    )
    return run_implementer.ProposalRef(
        service="mctl-agents",
        slug="rate-limited-example",
        proposal_dir=proposal,
        status=status,
        approval_ok=True,
    )


def read_status(ref: run_implementer.ProposalRef) -> dict:
    return yaml.safe_load(ref.status_path.read_text(encoding="utf-8"))


def _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path: Path, *, raiser) -> None:
    """Stub every step before `anyio.run(_run_implementer_agent, ...)` so
    `implement_one` reaches the SDK call and `raiser` decides what happens
    there — the same technique
    test_run_implementer_idempotency.py::test_batch_mode_orphaned_subagent_marks_its_own_triage_code
    uses for `ImplementerOrphanedSubagent`.
    """
    monkeypatch.setattr(run_implementer, "ensure_auth_for_sdk", lambda: None)
    monkeypatch.setattr(
        run_implementer, "_preflight_existing_result",
        lambda _ref: run_implementer.ExistingResult(action="none"),
    )
    monkeypatch.setattr(run_implementer, "_clone_target", lambda *_a: tmp_path / "clone")
    monkeypatch.setattr(run_implementer, "_run", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_implementer, "_stage_implementer_agent", lambda *_a: None)
    monkeypatch.setattr(run_implementer, "_has_new_commits", lambda *_a, **_kw: False)
    monkeypatch.setattr(run_implementer.anyio, "run", raiser)


def _observation(**overrides) -> RateLimitObservation:
    fields = dict(
        account="primary",
        rate_limit_type="seven_day",
        resets_at="2026-09-26T00:00:00Z",
        resets_at_epoch=1789509600,
        overage_disabled_reason="out_of_credits",
        detail="terminal ResultMessage api_error_status=429",
    )
    fields.update(overrides)
    return RateLimitObservation(**fields)


def _raise_rate_limited(observation: RateLimitObservation | None = None):
    def _raiser(*_a, **_kw):
        raise run_implementer.RateLimitExhaustedError(
            "SDK reported api_error_status=429 (rate/usage limit exhausted): 'boom'",
            observation or _observation(),
        )
    return _raiser


def test_rate_limited_run_leaves_status_accepted(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())

    result = run_implementer.implement_one(ref)

    assert result.rate_limited is True
    assert result.counts_toward_limit is False
    status = read_status(ref)
    assert status["status"] == "accepted"
    assert "attempt" not in status
    assert "failure" not in status
    assert status["rate_limited"]["code"] == "rate-limited"
    assert status["rate_limited"]["account"] == "primary"
    assert status["rate_limited"]["rate_limit_type"] == "seven_day"


def test_rate_limited_run_is_not_recorded_as_no_commits(tmp_path, monkeypatch) -> None:
    """The regression this issue is about."""
    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())

    run_implementer.implement_one(ref)

    status = read_status(ref)
    assert "failure" not in status
    serialised = yaml.safe_dump(status)
    assert "no-commits" not in serialised
    assert "implementer produced no commits" not in serialised


def test_rate_limited_result_does_not_count_toward_limit(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())

    result = run_implementer.implement_one(ref)

    assert result.counts_toward_limit is False


def test_batch_stops_after_first_rate_limited_ref(monkeypatch) -> None:
    first = run_implementer.ProposalRef(
        service="mctl-agents", slug="first", proposal_dir=Path("/tmp/first"),
        status="accepted", approval_ok=True,
    )
    second = run_implementer.ProposalRef(
        service="mctl-agents", slug="second", proposal_dir=Path("/tmp/second"),
        status="accepted", approval_ok=True,
    )
    calls: list[str] = []

    def fake_implement(ref, dry_run=False):
        calls.append(ref.slug)
        return run_implementer.ImplementResult(
            ref=ref, pr_url=None, error="rate limited: boom",
            rate_limited=True, counts_toward_limit=False,
        )

    monkeypatch.setattr(run_implementer, "implement_one", fake_implement)
    results = run_implementer._implement_refs([first, second], max_proposals=1, dry_run=False)

    assert calls == ["first"]
    assert len(results) == 1
    assert results[0].rate_limited is True


# ---------------------------------------------------------------------------
# Idempotent / self-clearing block
# ---------------------------------------------------------------------------
def test_repeated_observation_is_idempotent(tmp_path, monkeypatch) -> None:
    """`_mark_rate_limited` at the unit level: an identical `prior` block
    preserves `since`; a genuinely new one (different `resets_at`) does not.

    `prior` is passed explicitly here (rather than read from disk inside
    `_mark_rate_limited`) because that is the real contract now: the caller
    -- `implement_one` in production, this test standing in for it -- reads
    `.status.yaml`'s existing `rate_limited` block BEFORE its own
    `in-progress` write clears it, and threads that snapshot through. See
    `test_repeated_observation_through_implement_one_preserves_since` below
    for the same rule exercised through the real `implement_one` call path.
    """
    # `_now_iso()` has one-second resolution, so a bare wall-clock run could
    # produce identical timestamps well within the same second and pass even
    # if `since` were never preserved at all. A fake, strictly increasing
    # clock makes the assertion mean something.
    clock = iter(f"2026-09-19T00:00:{i:02d}Z" for i in range(10))
    monkeypatch.setattr(run_implementer, "_now_iso", lambda: next(clock))

    ref = make_ref(tmp_path)
    observation = _observation()

    # `_mark_rate_limited` now CASes on `.status.yaml`'s `attempt.id` (mirrors
    # `_mark_needs_triage`/`_status_is_still_ours`), so each call below stamps
    # the `attempt` block its own `attempt_id` will match — standing in for
    # the `in-progress` write `implement_one` makes before every SDK call.
    def _stamp(attempt_id: str) -> None:
        run_implementer.update_status_yaml(ref, "in-progress", attempt={"id": attempt_id})

    _stamp("a1")
    first_block = run_implementer._mark_rate_limited(
        ref, observation=observation, attempt_id="a1", message="first", prior=None,
    )
    first_since = first_block["since"]

    # Second call: identical account/type/resets_at must preserve `since`,
    # given the FIRST call's own block as `prior` -- exactly what
    # `implement_one` would have read off disk right before clearing it.
    _stamp("a2")
    second_block = run_implementer._mark_rate_limited(
        ref, observation=observation, attempt_id="a2", message="second", prior=first_block,
    )
    second = read_status(ref)["rate_limited"]
    assert second["since"] == first_since
    assert second["message"] == "second"  # the rest of the block DOES update

    # Third call: a genuinely new observation (different resets_at) must NOT
    # inherit the stale `since`, even though `prior` is passed.
    new_observation = _observation(
        resets_at="2026-10-03T00:00:00Z", resets_at_epoch=1790114400,
    )
    _stamp("a3")
    run_implementer._mark_rate_limited(
        ref, observation=new_observation, attempt_id="a3", message="third", prior=second_block,
    )
    third = read_status(ref)["rate_limited"]
    assert third["resets_at"] == "2026-10-03T00:00:00Z"
    assert third["since"] != first_since


def test_repeated_observation_through_implement_one_preserves_since(tmp_path, monkeypatch) -> None:
    """The production call path (mctl-agents#364 P2): `implement_one`'s own
    `in-progress` write clears `rate_limited` from disk before every SDK
    call, so `_mark_rate_limited` cannot recover the prior block by reading
    disk at the point it runs. `implement_one` must capture that block ahead
    of the clearing write and thread it through, so two consecutive
    rate-limited ticks against the same window still read as one continuing
    outage instead of restarting `since` every time.
    """
    clock = iter(f"2026-09-19T00:00:{i:02d}Z" for i in range(10))
    monkeypatch.setattr(run_implementer, "_now_iso", lambda: next(clock))

    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())

    run_implementer.implement_one(ref)
    first_since = read_status(ref)["rate_limited"]["since"]

    run_implementer.implement_one(ref)
    second = read_status(ref)["rate_limited"]

    assert second["since"] == first_since


def test_mark_rate_limited_declines_when_a_second_executor_now_holds_the_proposal(
    tmp_path,
) -> None:
    """The same compare-and-swap `_mark_needs_triage` performs (mctl-agents#364
    P1 follow-up): between this attempt's own `in-progress` write and the
    terminal 429, a second executor can legitimately have taken the proposal
    and stamped its own `attempt` block. Rolling back to `accepted` and
    dropping THAT block here would erase the second executor's hold and let a
    third implementer start — the exact bug `_status_is_still_ours` exists to
    prevent on every other terminal write."""
    ref = make_ref(tmp_path)
    run_implementer.update_status_yaml(
        ref, "in-progress", attempt={"id": "someone-else"},
    )

    result = run_implementer._mark_rate_limited(
        ref, observation=_observation(), attempt_id="ours", message="rate limited", prior=None,
    )

    assert result is None
    status = read_status(ref)
    assert status["status"] == "in-progress"
    assert status["attempt"]["id"] == "someone-else"
    assert "rate_limited" not in status


def test_rate_limited_block_is_cleared_on_success(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())
    run_implementer.implement_one(ref)
    assert "rate_limited" in read_status(ref)

    monkeypatch.setattr(
        run_implementer, "_preflight_existing_result",
        lambda _ref: run_implementer.ExistingResult(
            action="open", pr_url="https://github.com/mctlhq/mctl-agents/pull/1",
        ),
    )
    result = run_implementer.implement_one(ref)

    assert result.pr_url is not None
    assert "rate_limited" not in read_status(ref)


def test_late_rate_limit_after_commits_keeps_the_work(tmp_path, monkeypatch) -> None:
    """A 429 on a later turn or during the drain, after the agent committed,
    must not roll the proposal back and discard the clone: the run proceeds
    to the push and PR exactly like one that ended normally."""
    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())
    monkeypatch.setattr(run_implementer, "_has_new_commits", lambda *_a, **_kw: True)
    monkeypatch.setattr(run_implementer, "_detect_chart_major_bumps", lambda *_a: [])
    pushed: list[str] = []

    def _push(target, ref_, **_kw):
        pushed.append(ref_.slug)
        return "https://github.com/mctlhq/mctl-agents/pull/1"

    monkeypatch.setattr(run_implementer, "_push_and_open_pr", _push)

    result = run_implementer.implement_one(ref)

    assert pushed == [ref.slug]
    assert result.rate_limited is False
    assert result.pr_url == "https://github.com/mctlhq/mctl-agents/pull/1"
    assert "rate_limited" not in read_status(ref)


def test_keep_commits_past_late_rate_limit_reraises_without_commits(tmp_path, monkeypatch) -> None:
    exc = run_implementer.RateLimitExhaustedError("429", _observation())
    monkeypatch.setattr(run_implementer, "_has_new_commits", lambda *_a, **_kw: False)
    with pytest.raises(run_implementer.RateLimitExhaustedError):
        run_implementer._keep_commits_past_late_rate_limit(exc, tmp_path, base="abc")
    monkeypatch.setattr(run_implementer, "_has_new_commits", lambda *_a, **_kw: True)
    run_implementer._keep_commits_past_late_rate_limit(exc, tmp_path, base="abc")


@pytest.mark.usefixtures("followup_enabled")
def test_review_feedback_late_rate_limit_after_commits_is_not_rate_limited(tmp_path, monkeypatch) -> None:
    """Same rule in review-feedback mode, judged against the pre-SDK SHA."""
    ref = make_ref(tmp_path)
    monkeypatch.setattr(run_implementer, "_clone_target", lambda *_a: tmp_path / "clone")
    monkeypatch.setattr(run_implementer, "_branch_exists_on_origin", lambda *_a: True)
    monkeypatch.setattr(run_implementer, "_checkout_existing_branch", lambda *_a: None)
    monkeypatch.setattr(run_implementer, "_stage_implementer_agent", lambda *_a: None)
    monkeypatch.setattr(run_implementer, "_capture_head_sha", lambda *_a, **_kw: "abc123")
    bases: list[str] = []

    def _commits(_dir, base="origin/HEAD"):
        bases.append(base)
        return True

    monkeypatch.setattr(run_implementer, "_has_new_commits", _commits)
    monkeypatch.setattr(run_implementer.anyio, "run", _raise_rate_limited())

    result = run_implementer.review_feedback_one(ref, {"p1": False, "p2": False, "summaries": []})

    assert result.rate_limited is False
    assert bases and bases[0] == "abc123"


# ---------------------------------------------------------------------------
# review-feedback mode
# ---------------------------------------------------------------------------
@pytest.mark.usefixtures("followup_enabled")
def test_review_feedback_rate_limit_exit_code(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setattr(run_implementer, "_clone_target", lambda *_a: tmp_path / "clone")
    monkeypatch.setattr(run_implementer, "_branch_exists_on_origin", lambda *_a: True)
    monkeypatch.setattr(run_implementer, "_checkout_existing_branch", lambda *_a: None)
    monkeypatch.setattr(run_implementer, "_stage_implementer_agent", lambda *_a: None)
    monkeypatch.setattr(run_implementer, "_capture_head_sha", lambda *_a, **_kw: "abc123")
    monkeypatch.setattr(run_implementer, "_has_new_commits", lambda *_a, **_kw: False)
    monkeypatch.setattr(run_implementer.anyio, "run", _raise_rate_limited())

    result = run_implementer.review_feedback_one(ref, {"p1": False, "p2": False, "summaries": []})

    assert result.rate_limited is True
    assert result.counts_toward_limit is False
    assert result.error.startswith("rate limited:")
    assert run_implementer._review_feedback_exit_code(result.error) == run_implementer.EXIT_RATE_LIMITED
    # The shepherd owns status in this mode — nothing written.
    status = read_status(ref)
    assert status["status"] == "accepted"


# ---------------------------------------------------------------------------
# Batch summary / exit code
# ---------------------------------------------------------------------------
def test_exit_rate_limited_is_52_and_collides_with_no_other_sentinel() -> None:
    """50 and 51 were taken by EXIT_CI_EVIDENCE_INSUFFICIENT (#423) and
    EXIT_VERIFICATION_BUDGET_EXHAUSTED (#430) while this change was in flight;
    a collision would make the shepherd classify a quota-exhausted run as a
    harness failure (bounded by MAX_HARNESS_FAILURES) instead of transient."""
    codes = {
        name: value
        for name, value in vars(run_implementer).items()
        if name.startswith("EXIT_") and isinstance(value, int)
    }
    assert run_implementer.EXIT_RATE_LIMITED == 52
    others = {n: v for n, v in codes.items() if n != "EXIT_RATE_LIMITED"}
    assert run_implementer.EXIT_RATE_LIMITED not in others.values(), others


def test_batch_outcome_counts_rate_limited_separately() -> None:
    rate_limited = run_implementer.ImplementResult(
        ref=make_ref_stub("rl"), pr_url=None, error="rate limited: boom",
        rate_limited=True, counts_toward_limit=False,
    )
    outcome = run_implementer._batch_outcome([rate_limited])
    assert outcome == run_implementer.BatchOutcome(
        succeeded=0, failed=0, skipped=0, blocked=0, rate_limited=1,
    )


def make_ref_stub(slug: str) -> run_implementer.ProposalRef:
    return run_implementer.ProposalRef(
        service="mctl-agents", slug=slug, proposal_dir=Path("/tmp") / slug, status="accepted",
    )


def test_main_exits_rate_limited_when_no_success(monkeypatch, tmp_path, capsys) -> None:
    ref = make_ref_stub("rl")
    result = run_implementer.ImplementResult(
        ref=ref, pr_url=None, error="rate limited: boom",
        rate_limited=True, counts_toward_limit=False,
        rate_limit_observation=_observation(),
    )
    monkeypatch.setattr(run_implementer, "find_accepted_proposals", lambda *_a, **_kw: [ref])
    monkeypatch.setattr(run_implementer, "_implement_refs", lambda *_a, **_kw: [result])
    monkeypatch.setattr("sys.argv", ["run_implementer.py", "--state-dir", str(tmp_path)])

    with pytest.raises(SystemExit) as exc_info:
        run_implementer.main()

    assert exc_info.value.code == run_implementer.EXIT_RATE_LIMITED
    err = capsys.readouterr().err
    assert "error: rate-limited: account=primary type=seven_day" in err
    assert "proposal=mctl-agents/rl" in err


def test_main_exits_zero_when_rate_limited_batch_also_succeeded(monkeypatch, tmp_path) -> None:
    rl_ref = make_ref_stub("rl")
    ok_ref = make_ref_stub("ok")
    rl_result = run_implementer.ImplementResult(
        ref=rl_ref, pr_url=None, error="rate limited: boom",
        rate_limited=True, counts_toward_limit=False,
    )
    ok_result = run_implementer.ImplementResult(
        ref=ok_ref, pr_url="https://github.com/mctlhq/mctl-agents/pull/1",
    )
    monkeypatch.setattr(run_implementer, "find_accepted_proposals", lambda *_a, **_kw: [ok_ref, rl_ref])
    monkeypatch.setattr(run_implementer, "_implement_refs", lambda *_a, **_kw: [ok_result, rl_result])
    monkeypatch.setattr("sys.argv", ["run_implementer.py", "--state-dir", str(tmp_path)])

    run_implementer.main()  # must not raise SystemExit


# ---------------------------------------------------------------------------
# No credential material leaks
# ---------------------------------------------------------------------------
def test_no_credential_material_is_recorded(tmp_path, monkeypatch, capsys) -> None:
    sentinel = "sk-ant-oat01-SENTINELDONOTLEAK"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", sentinel)
    ref = make_ref(tmp_path)
    _rig_implement_one_up_to_the_sdk_call(monkeypatch, tmp_path, raiser=_raise_rate_limited())

    run_implementer.implement_one(ref)

    file_text = ref.status_path.read_text(encoding="utf-8")
    assert sentinel not in file_text
    captured = capsys.readouterr()
    assert sentinel not in captured.out
    assert sentinel not in captured.err


# ---------------------------------------------------------------------------
# T11 — optional skip guard
# ---------------------------------------------------------------------------
def test_skip_while_window_open(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00Z",
            "resets_at_epoch": 4070908800,
            "overage_disabled_reason": None,
            "since": "2026-09-19T00:00:00Z",
            "observed_at": "2026-09-19T00:00:00Z",
            "attempt_id": "x",
            "message": "m",
        },
    )
    monkeypatch.delenv("CLAUDE_OAUTH_ACCOUNT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_SECONDARY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY_SECONDARY", raising=False)
    assert rate_limit.account_label() == "unknown"  # no auth configured in test env
    # account_label() answers "unknown" without any auth configured, so this
    # guard must fail OPEN here — matching account is required to skip.
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_skip_while_window_open_fires_on_matching_account(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "primary")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00Z",
        },
    )
    reason = run_implementer._skip_while_rate_limited(ref)
    assert reason is not None
    assert "primary" in reason
    # No status write happened.
    assert read_status(ref)["rate_limited"]["resets_at"] == "2099-01-01T00:00:00Z"


def test_skip_while_window_open_fails_open_on_mismatched_account(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "secondary")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00Z",
        },
    )
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_skip_while_window_open_fails_open_on_unknown_recorded_account(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "unknown")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "unknown",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00Z",
        },
    )
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_skip_while_window_open_fails_open_on_absent_block(tmp_path) -> None:
    ref = make_ref(tmp_path)
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_skip_while_window_open_fails_open_on_unparsable_timestamp(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "primary")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "not-a-timestamp",
        },
    )
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_skip_while_window_open_fails_open_on_timezone_naive_timestamp(tmp_path, monkeypatch) -> None:
    """A `resets_at` with no offset parses fine under `datetime.fromisoformat`
    but is not valid RFC 3339, and comparing it against the timezone-aware
    `datetime.now(UTC)` used to raise `TypeError` instead of returning `None`
    -- breaking the documented "fails open in every ambiguous case" promise
    and aborting the whole batch (mctl-agents#364 P2)."""
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "primary")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00",
        },
    )
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_skip_while_window_open_fails_open_once_window_has_passed(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "primary")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2020-01-01T00:00:00Z",
        },
    )
    assert run_implementer._skip_while_rate_limited(ref) is None


def test_implement_one_skips_before_clone_when_window_is_open(tmp_path, monkeypatch) -> None:
    ref = make_ref(tmp_path)
    monkeypatch.setenv("CLAUDE_OAUTH_ACCOUNT", "primary")
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00Z",
        },
    )
    monkeypatch.setattr(
        run_implementer, "_preflight_existing_result",
        lambda _ref: run_implementer.ExistingResult(action="none"),
    )
    monkeypatch.setattr(
        run_implementer, "_clone_target",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not clone")),
    )

    result = run_implementer.implement_one(ref)

    assert result.skipped_reason is not None
    assert result.counts_toward_limit is False
    assert read_status(ref)["status"] == "accepted"
    # A skip inside an open window is still rate-limited: the batch stops
    # and main() exits EXIT_RATE_LIMITED so the fallback account runs.
    assert result.rate_limited is True
    assert result.rate_limit_observation is not None
    assert result.error.startswith("rate limited: account primary window open")
    assert result.rate_limit_observation.account == "primary"
    assert result.rate_limit_observation.resets_at == "2099-01-01T00:00:00Z"
    assert run_implementer._batch_outcome([result]).rate_limited == 1


def test_skip_needs_an_explicit_account_label(tmp_path, monkeypatch) -> None:
    """A derived label must not withhold work: with CLAUDE_OAUTH_ACCOUNT
    unset, the fallback account (injected through the same token variable)
    would read as the primary and be skipped on its window."""
    import types

    import orchestrator.auth as auth

    ref = make_ref(tmp_path)
    run_implementer.update_status_yaml(
        ref, "accepted",
        rate_limited={
            "code": "rate-limited",
            "account": "primary",
            "rate_limit_type": "seven_day",
            "resets_at": "2099-01-01T00:00:00Z",
        },
    )
    monkeypatch.delenv("CLAUDE_OAUTH_ACCOUNT", raising=False)
    monkeypatch.setattr(
        auth, "detect_auth", lambda: types.SimpleNamespace(env_var="CLAUDE_CODE_OAUTH_TOKEN"),
    )

    assert run_implementer._skip_while_rate_limited(ref) is None
