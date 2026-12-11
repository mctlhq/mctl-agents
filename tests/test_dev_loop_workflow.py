"""DevLoopWorkflow orchestration tests: run the real workflow definition
against temporalio's time-skipping test environment, with fake activity
implementations standing in for the real HTTP-calling ones (those are
covered directly, against mocked HTTP, in test_temporal_activities.py).

Needs network access once, to fetch Temporal's bundled time-skipping test
server binary (cached under ~/.cache after the first run).
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import json as _json
import logging
import math
import re
import uuid
import warnings
from collections.abc import Awaitable, Callable
from datetime import UTC as _UTC
from datetime import datetime as _datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from temporalio import activity
from temporalio import workflow as temporal_workflow
from temporalio.api.workflowservice.v1 import GetSystemInfoRequest
from temporalio.client import (
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowUpdateFailedError,
    WorkflowUpdateStage,
)
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner

import orchestrator.human_input as hi
from orchestrator import action_approvals, tracing
from orchestrator import policy_checkpoint as pc
from orchestrator.context_snapshot import ExecutionCorrelation as _ExecutionCorrelation
from orchestrator.lifecycle.contract import Owner, answer_from
from orchestrator.temporal.activities.action_approval import ApprovalPoll, GatedActionInput, GatedActionResult
from orchestrator.temporal.activities.argo import SubmitAndWaitInput, WorkflowResult
from orchestrator.temporal.activities.canonical_execution import (
    ENSURE_EXECUTION_TIMEOUT,
    WORST_CASE_SECONDS,
    EnsuredExecution,
    EnsureExecutionInput,
)
from orchestrator.temporal.activities.decide_notify import DecideNotifyInput, DecideNotifyResult
from orchestrator.temporal.activities.delegated_approval import (
    ApprovalRequestInput,
    ApprovalRequestResult,
    DelegatedApproveInput,
    DelegatedApproveResult,
    GrantFreshnessInput,
    GrantFreshnessResult,
)
from orchestrator.temporal.activities.deploy_state import DeployStatus, DeployTarget, ReleaseInfo
from orchestrator.temporal.activities.execution_requests import AdvanceInput
from orchestrator.temporal.activities.identity import MintedContext, MintRequest
from orchestrator.temporal.activities.incidents import Incident, IncidentQueryResult
from orchestrator.temporal.activities.issue_state import IssueState, ReconcileRecordInput, ReconcileRecordResult
from orchestrator.temporal.activities.lifecycle import _PATHS, OwnershipRequest, OwnershipResult
from orchestrator.temporal.activities.pr_state import NoPrProof, PRState
from orchestrator.temporal.activities.registry import ResolvedRelease
from orchestrator.temporal.activities.state import ExecutionRecord
from orchestrator.temporal.constants import (
    EXECUTION_TASK_QUEUE,
    IMPLEMENTATION_TASK_QUEUE,
    argo_admission_width,
    implementation_max_concurrent_activities,
)
from orchestrator.temporal.issue_ref import is_run_engine_ref, loop_id_of_engine_ref
from orchestrator.temporal.workflows import dev_loop
from orchestrator.temporal.workflows.action_approval import ActionApprovalWaitWorkflow, ApprovalWaitResult
from orchestrator.temporal.workflows.dev_loop import (
    APPROVAL_POLL_INTERVAL,
    FAST_ACTIVITY_TIMEOUT,
    GRANT_FRESHNESS_INTERVAL,
    INCIDENT_WATCH_WINDOW,
    LIFECYCLE_HEARTBEAT_EVERY_POLLS,
    LIFECYCLE_REFUSAL_BACKOFF_POLLS,
    LIFECYCLE_REFUSAL_GIVE_UP,
    LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT,
    LIFECYCLE_UNKNOWN_WRITE_LIMIT,
    LOOP_TERMINAL_PROPOSAL_STATUSES,
    MAX_GRANT_SUPERSEDES,
    MERGE_GATE_OFF_CODES,
    MERGE_GATE_OFF_REPROBE_POLLS,
    MERGE_GATE_SETTLED_OUTCOMES,
    MERGE_WATCH_MAX_HOPS,
    PROPOSAL_TERMINAL_CONFIRM_POLLS,
    REFRESH_APPROVAL_UPDATE,
    REFRESH_MAX_PER_RUN,
    REFRESH_MIN_SPACING,
    REFRESH_SUPERSEDE_RESERVE,
    SHEPHERD_TICK_EVERY_POLLS,
    SHEPHERD_TICKS_MAX,
    AbandonState,
    DevLoopWorkflow,
    IssueRef,
    MergeWatchResume,
    RefreshOutcome,
    RefreshRequest,
    ResumeRejection,
    _loop_terminal_status,
)
from orchestrator.work_context.contract import ActorRef, ExecutionRef, SurfaceRef
from tests.temporal_harness import Worker  # polls the execution queue too — see #251

# The watch loop skips poll 1 (it runs at t=0, before the first sleep), so the
# first tick boundary is not SHEPHERD_TICK_EVERY_POLLS whenever that is 1.
FIRST_SHEPHERD_TICK_POLL = max(2, SHEPHERD_TICK_EVERY_POLLS)


def test_legacy_cadence_is_the_pre_marker_numbers_verbatim() -> None:
    """An execution replaying without `fast-shepherd-cadence` must see its own
    history's numbers, so these are literals on purpose: deriving them from the
    current cadence would make the branch agree with whatever changed it."""
    legacy = dev_loop.LEGACY_CADENCE
    assert legacy.poll_interval == timedelta(minutes=30)
    assert legacy.shepherd_tick_every_polls == 8
    assert legacy.shepherd_ticks_max == 12
    assert legacy.heartbeat_every_polls == 4
    assert legacy.unknown_write_limit == 6
    assert legacy.refusal_backoff_polls == 20
    assert legacy.pr_lookup_grace_polls == 4


def test_halving_the_poll_interval_did_not_halve_the_other_bounds() -> None:
    """The poll counts are wall-clock intents written in polls (~2 h heartbeat,
    ~3 h unknown-write window, the 10 h liveness bound, ~2 h of PR-link grace).
    A change to MERGE_POLL_INTERVAL that does not move them silently rescales
    all four — which is the whole reason `_Cadence` carries them together."""
    fast, legacy = dev_loop.CADENCE, dev_loop.LEGACY_CADENCE
    for field in (
        "heartbeat_every_polls",
        "unknown_write_limit",
        "refusal_backoff_polls",
        "pr_lookup_grace_polls",
    ):
        assert (
            getattr(fast, field) * fast.poll_interval
            == getattr(legacy, field) * legacy.poll_interval
        ), field


def test_terminal_confirm_polls_stay_below_the_grace_give_up() -> None:
    """mctl-agents#516: the terminal-status exit must fire before the
    pr_lookup_grace_polls give-up under BOTH cadences, or it is dead code
    and the no-PR tests would only fail by timing out."""
    for cadence in (dev_loop.CADENCE, dev_loop.LEGACY_CADENCE):
        assert PROPOSAL_TERMINAL_CONFIRM_POLLS < cadence.pr_lookup_grace_polls, cadence


def test_the_shepherd_tick_got_faster_without_shrinking_its_window() -> None:
    """The point of the change (#213 follow-up): a finished review is picked
    up in minutes rather than hours, and the active window stays long enough
    for the shepherd's own MAX_REVIEW_ATTEMPTS cap to be the thing that stops
    a stuck PR."""
    fast, legacy = dev_loop.CADENCE, dev_loop.LEGACY_CADENCE
    tick = fast.shepherd_tick_every_polls * fast.poll_interval
    assert tick == timedelta(minutes=15)
    assert tick < legacy.shepherd_tick_every_polls * legacy.poll_interval
    assert fast.shepherd_ticks_max * tick >= timedelta(hours=24)

def test_loop_terminal_status_strips_and_case_folds() -> None:
    """mctl-agents#516, T11: pure and importable with no workflow context.
    Whitespace and mixed case are the normalisation `ProposalCandidate.
    ignorable` already applies; None, empty and unknown statuses answer "";
    `merged` is explicitly NOT terminal for the loop; every member of the
    set is recognized regardless of how it is spelled."""
    assert _loop_terminal_status(None) == ""
    assert _loop_terminal_status("") == ""
    assert _loop_terminal_status("   ") == ""
    assert _loop_terminal_status("accepted") == ""
    assert _loop_terminal_status("implemented") == ""
    assert _loop_terminal_status("merged") == ""
    assert _loop_terminal_status("  Merged  ") == ""
    for status in LOOP_TERMINAL_PROPOSAL_STATUSES:
        assert _loop_terminal_status(status) == status
        assert _loop_terminal_status(f"  {status.upper()}  ") == status


_SENTINEL_TARGET = DeployTarget(team="admins", app="mctl-telegram")
_DEFAULT_RELEASE = ReleaseInfo(tag="9.9.9", published_at="2026-08-30T00:00:00Z")

MERGED_PR = PRState(
    found=True,
    pr_url="https://github.com/mctlhq/mctl-telegram/pull/77",
    repo="mctlhq/mctl-telegram",
    number=77,
    state="MERGED",
    merged=True,
    merge_commit="cafe1234",
)


def test_the_first_poll_never_ticks() -> None:
    """agy P2 round 1: poll 1 runs at t=0, before the loop's first sleep.

    With SHEPHERD_TICK_EVERY_POLLS == 1 a bare `%` would tick seconds after
    the PR opened, ahead of the review it is meant to collect. The guard is
    a no-op for the legacy cadence, whose first boundary is poll 8 anyway.
    """
    assert FIRST_SHEPHERD_TICK_POLL > 1
    assert FIRST_SHEPHERD_TICK_POLL % SHEPHERD_TICK_EVERY_POLLS == 0
    legacy = dev_loop.LEGACY_CADENCE
    assert max(2, legacy.shepherd_tick_every_polls) == legacy.shepherd_tick_every_polls


@activity.defn(name="find_proposal_slug")
async def _fake_find_proposal_slug(service: str, issue_number: str) -> str | None:
    """Deterministic fake mirroring the real activity's contract: the slug
    for issue N always starts with issue-<N>-."""
    return f"issue-{issue_number}-fake-title"


@activity.defn(name="find_human_input_request")
async def _fake_find_human_input_request_none(service: str, slug: str) -> str | None:
    """No pending clarification — the default every standalone (non-
    `_fake_activities`) test in this file wants, so the durable-clarification
    branch (mctlhq/mctl-agents#333) is a same-behaviour no-op for them."""
    return None


@activity.defn(name="get_issue_state")
async def _fake_get_issue_state_open(repo: str, issue_number: int) -> IssueState:
    """The stale-issue gate's default fake for tests that build their own
    activity list by hand (mctl-agents#410): open, so the gate never fires
    and every existing test's command sequence is unaffected."""
    return IssueState(state="open")


pytestmark = pytest.mark.anyio

TASK_QUEUE = "test-mctl-dev-loop"


@pytest.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.fixture
async def local_env():
    """A dev server, for tests that count history events or depend on server
    behaviour: the time-skipping server writes extra events per rejected
    Update and does not implement visibility listing. CLI 1.7.0 bundles server
    1.31.0, which production runs."""
    async with await WorkflowEnvironment.start_local(dev_server_download_version="v1.7.0") as env:
        yield env


def _canonical_activities(
    *,
    calls: list[str] | None = None,
    ensure_calls: list[EnsureExecutionInput] | None = None,
    ensure_timeouts: list[timedelta | None] | None = None,
    ensure_result: EnsuredExecution | None = None,
    ensure_raises: bool = False,
    approval_requests: list[ApprovalRequestInput] | None = None,
    approval_result: ApprovalRequestResult | None = None,
    approval_hook: Any = None,
    digest_state: dict | None = None,
    comment_log: list[tuple] | None = None,
    delegated_log: list[DelegatedApproveInput] | None = None,
    # A list answers the flips in order, repeating its last entry (#702 T5/T6).
    delegated_result: DelegatedApproveResult | list[DelegatedApproveResult] | None = None,
    advance_log: list[AdvanceInput] | None = None,
    seen_queues: dict[str, list[str]] | None = None,
    notify_log: list[DecideNotifyInput] | None = None,
    notify_raises: bool = False,
) -> list:
    """Fakes for the activities a canonical DevLoop (#636) adds: its own
    WorkItem/`we_`, the grant request, the delegated approve flip, and the
    `we_`'s advance. Tests that build their own activity list append these."""

    @activity.defn(name="ensure_issue_execution")
    async def fake_ensure_issue_execution(inp: EnsureExecutionInput) -> EnsuredExecution:
        if ensure_calls is not None:
            ensure_calls.append(inp)
        if ensure_timeouts is not None:
            ensure_timeouts.append(activity.info().start_to_close_timeout)
        if ensure_raises:
            raise ApplicationError("work items unavailable", non_retryable=True)
        return ensure_result or EnsuredExecution(
            ok=True, work_item_id=inp.work_item_id or "wi_test", execution_id="we_test_own", sequence=1,
        )

    @activity.defn(name="request_devloop_approval")
    async def fake_request_devloop_approval(inp: ApprovalRequestInput) -> ApprovalRequestResult:
        if approval_requests is not None:
            approval_requests.append(inp)
        if approval_hook is not None and (hooked := await approval_hook(inp)) is not None:
            return hooked
        # Like mctl-api, a new attempt is a new idempotency key and so a new
        # `aar_`; asking again for the same attempt finds the same one.
        ref = "aar_test" if inp.attempt == 0 else f"aar_test_a{inp.attempt}"
        if approval_result is None and digest_state is not None:
            # #701: the grant is bound to the digest current when it is asked.
            return ApprovalRequestResult(
                ok=True, approval_ref=ref, state="pending",
                content_digest=digest_state["current"], content_commit="c-" + digest_state["current"],
            )
        return approval_result or ApprovalRequestResult(ok=True, approval_ref=ref, state="pending")

    @activity.defn(name="check_grant_freshness")
    async def fake_check_grant_freshness(inp: GrantFreshnessInput) -> GrantFreshnessResult:
        if digest_state is None:
            return GrantFreshnessResult(fresh=True, current_digest=inp.bound_digest, current_commit="c")
        if digest_state.get("unreadable"):
            raise ApplicationError("unreadable", type="DelegatedApprovalUnavailable")
        cur = digest_state["current"]
        return GrantFreshnessResult(fresh=cur == inp.bound_digest, current_digest=cur, current_commit="c-" + cur)

    @activity.defn(name="post_issue_comment")
    async def fake_post_issue_comment(repo: str, number: int, body: str) -> bool:
        if comment_log is not None:
            comment_log.append((repo, number, body))
        return True

    @activity.defn(name="submit_delegated_approve")
    async def fake_submit_delegated_approve(inp: DelegatedApproveInput) -> DelegatedApproveResult:
        if calls is not None:
            calls.append("delegated-approve")
        if delegated_log is not None:
            delegated_log.append(inp)
        if seen_queues is not None:
            seen_queues.setdefault("delegated-approve", []).append(activity.info().task_queue)
        if digest_state is not None and "after_flip" in digest_state:
            # #702 T5: the proposal is rewritten while the flip runs, so the
            # post-failure freshness check sees a new digest.
            digest_state["current"] = digest_state.pop("after_flip")
        if isinstance(delegated_result, list):
            return delegated_result.pop(0) if len(delegated_result) > 1 else delegated_result[0]
        return delegated_result or DelegatedApproveResult(
            result=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded"),
        )

    @activity.defn(name="advance_dispatched_execution")
    async def fake_advance_dispatched_execution(inp: AdvanceInput) -> str:
        if advance_log is not None:
            advance_log.append(inp)
        return "execution-existing we_test_own"

    @activity.defn(name="notify_devloop_decision")
    async def fake_notify_devloop_decision(inp: DecideNotifyInput) -> DecideNotifyResult:
        if notify_log is not None:
            notify_log.append(inp)
        if notify_raises:
            raise ApplicationError("telegram down", type="DecideNotifyUnavailable", non_retryable=True)
        return DecideNotifyResult("sent")

    return [
        fake_notify_devloop_decision,
        fake_ensure_issue_execution,
        fake_request_devloop_approval,
        fake_submit_delegated_approve,
        fake_advance_dispatched_execution,
        fake_check_grant_freshness,
        fake_post_issue_comment,
    ]


def _fake_activities(
    *,
    released: bool,
    investigate_phase: str = "Succeeded",
    # The phase of a human-input continuation's investigate, when it differs.
    continuation_phase: str | None = None,
    # mctlhq/mctl-agents#542: `read_proposal_status` is only ever scheduled
    # for a DISPATCHED execution (`dispatched is not None`), so this default
    # is inert for every pre-existing, non-dispatched test in this module.
    # "proposed" is the answer an ORDINARY investigate leaves behind, so a
    # dispatch test that does not override this proceeds exactly as before
    # #542 — past the new branch, into the human-input/approval path.
    proposal_status: str | None = "proposed",
    # mctl-agents#410: defaults to "open" so every pre-existing test in this
    # module (none of which cares about the stale-issue gate) reaches
    # find_proposal_slug/approve exactly as before.
    issue_state: str = "open",
    issue_state_raises: bool = False,
    pr_states: list[PRState] | None = None,
    pr_state_raises_after: int | None = None,
    pr_state_error_type: str | None = None,
    pr_state_raises_at: set[int] | None = None,
    shepherd_fails: bool = False,
    deploy_target: DeployTarget | None = _SENTINEL_TARGET,
    release: ReleaseInfo | None = _DEFAULT_RELEASE,
    deploy_statuses: list[DeployStatus] | None = None,
    # mctl-agents#809: calls the security landed-revision hook received.
    security_landed_log: list[tuple[str, ...]] | None = None,
    release_lookup_bug: bool = False,
    deploy_status_bug: bool = False,
    unpinned: set[str] | None = None,
    resolve_unavailable: set[str] | None = None,
    incidents: list[Incident] | None = None,
    incident_reads_fail: bool = False,
    incident_query: dict[str, str] | None = None,
    ownership_unavailable: bool = False,
    ownership_unavailable_op: str | None = None,
    ownership_owner: tuple[str, str] | None = None,
    ownership_owner_after: int | None = None,
    ownership_lost_after: int | None = None,
    ownership_self_unhealthy_after: int | None = None,
    ownership_progress_fails: bool = False,
    ownership_refuses_progress_once: bool = False,
    ownership_refuses_progress_always: bool = False,
    ownership_progress_unowned: bool = False,
    ownership_unowned_op: str | None = None,
    ownership_unknown_state: str | None = None,
    ownership_unknown_state_op: str = "acquire",
    ownership_body_less: str | None = None,
    ownership_terminal_fails: bool = False,
    ownership_terminal_fails_once: bool = False,
    ownership_raises: bool = False,
    # Durable clarification (mctlhq/mctl-agents#333, ADR 013). None (the
    # default) means "no pending request" — every existing test exercises
    # exactly today's behaviour without knowing this activity exists at all.
    # A list lets a test change the answer across repeated calls (e.g. "a
    # request the first time, none after the model stops asking").
    human_input_requests: list[str | None] | None = None,
    investigate_params_log: list[dict] | None = None,
    implement_params_log: list[dict] | None = None,
    shepherd_params_log: list[dict] | None = None,
    approve_params_log: list[dict] | None = None,
    # mctlhq/mctl-agents#519: what the gated merge activity answers, call by
    # call (the last answer repeats), and a log of the inputs it was called
    # with. None keeps the default `merge_gate_disabled`.
    gate_results: list[GatedActionResult] | None = None,
    gate_calls: list[GatedActionInput] | None = None,
    mint_raises: bool = False,
    mint_requests: list[MintRequest] | None = None,
    # mctlhq/mctl-agents#473: the end-to-end test runs the REAL investigator
    # inside the fake investigate CWFT (`investigate_hook(params)`, awaited
    # before the fake returns) and serves `find_human_input_request` from
    # what that run published (`human_input_reader()`), instead of a canned
    # `human_input_requests` sequence. Both None for every other test.
    investigate_hook: Callable[[dict], Awaitable[None]] | None = None,
    human_input_reader: Callable[[], str | None] | None = None,
    # #636: the canonical path's three activities. `ensure_*` is the
    # issue's own WorkItem/`we_`; `approval_requests` logs the grant request;
    # `delegated_log` logs the delegated flip's input.
    ensure_calls: list[EnsureExecutionInput] | None = None,
    ensure_timeouts: list[timedelta | None] | None = None,
    ensure_result: EnsuredExecution | None = None,
    ensure_raises: bool = False,
    approval_requests: list[ApprovalRequestInput] | None = None,
    approval_result: ApprovalRequestResult | None = None,
    approval_hook: Any = None,
    digest_state: dict | None = None,
    comment_log: list[tuple] | None = None,
    delegated_log: list[DelegatedApproveInput] | None = None,
    # A list answers the flips in order, repeating its last entry (#702 T5/T6).
    delegated_result: DelegatedApproveResult | list[DelegatedApproveResult] | None = None,
    advance_log: list[AdvanceInput] | None = None,
    notify_log: list[DecideNotifyInput] | None = None,
    notify_raises: bool = False,
):
    """Fakes with the same names/signatures as the real activities, so
    Worker(..., activities=[...]) can register them under the exact
    activity names DevLoopWorkflow's workflow.execute_activity references
    (temporalio matches by function reference at test-registration time,
    not by name, when passed as callables like this)."""

    resolved = {
        "issue-investigator": ResolvedRelease(
            agent="issue-investigator", environment="production", version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
        ),
        "implementer": ResolvedRelease(
            agent="implementer", environment="production", version="2.0.0", image_ref="ghcr.io/x@sha256:bbb"
        ),
        "shepherd": ResolvedRelease(
            agent="shepherd", environment="production", version="3.0.0", image_ref="ghcr.io/x@sha256:ccc"
        ),
    }

    @activity.defn(name="resolve_agent_release")
    async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
        if agent in (resolve_unavailable or set()):
            # A registry read that fails outright, as opposed to one that
            # answers "no release" — the two must not share a code path.
            raise ApplicationError(
                "registry unreachable", type="RegistryUnavailable", non_retryable=True
            )
        if agent in (unpinned or set()):
            return None
        return resolved.get(agent) if released else None

    @activity.defn(name="get_issue_state")
    async def fake_get_issue_state(repo: str, issue_number: int) -> IssueState:
        if issue_state_raises:
            raise ApplicationError("github unreachable", non_retryable=True)
        return IssueState(
            state=issue_state,
            state_reason="completed" if issue_state == "closed" else None,
            closed_at="2026-09-06T00:00:00Z" if issue_state == "closed" else None,
        )

    calls: list[str] = []
    ownership_ops: list[OwnershipRequest] = []
    _refused_once: list[bool] = []
    _terminal_failed: list[bool] = []
    investigate_ran = anyio.Event()

    @activity.defn(name="submit_and_wait")
    async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
        calls.append(input.operation)
        if input.operation == "mctl-agents-investigate":
            assert input.params.get("issue_url")
            if investigate_params_log is not None:
                investigate_params_log.append(dict(input.params))
            if investigate_hook is not None:
                await investigate_hook(dict(input.params))
            investigate_ran.set()
            phase = investigate_phase
            if continuation_phase is not None and "human_input_responses" in input.params:
                phase = continuation_phase
            return WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase=phase)
        if input.operation == "mctl-agents-shepherd":
            # In-loop tick (#213) must be scoped to exactly this proposal.
            assert input.params.get("service")
            assert input.params.get("slug", "").startswith("issue-")
            # ...and must run the RELEASED shepherd, not the CWFT's baked-in
            # default, so a promotion/rollback reaches in-loop ticks too
            # (Codex P2 on PR #230).
            if released:
                assert input.params.get("agent_image") == "ghcr.io/x@sha256:ccc"
                assert input.params.get("agent_version") == "shepherd@3.0.0"
            if shepherd_params_log is not None:
                shepherd_params_log.append(dict(input.params))
            if shepherd_fails:
                from temporalio.exceptions import ApplicationError

                raise ApplicationError("tick exploded", non_retryable=True)
            return WorkflowResult(workflow_name="mctl-agents-shepherd-fake", phase="Succeeded")
        if input.operation == "mctl-agents-implement" and implement_params_log is not None:
            implement_params_log.append(dict(input.params))
        if input.operation == "mctl-agents-approve" and approve_params_log is not None:
            approve_params_log.append(dict(input.params))
        return WorkflowResult(workflow_name="mctl-agents-implement-fake", phase="Succeeded")

    @activity.defn(name="record_execution")
    async def fake_record_execution(record: ExecutionRecord) -> None:
        return None

    # Stages 6.2/6.3 (#215). Defaults describe the happy path: the repo
    # deploys an app, a release appears, and it goes Healthy at once.
    @activity.defn(name="resolve_deploy_target")
    async def fake_resolve_deploy_target(repo: str) -> DeployTarget | None:
        return deploy_target

    @activity.defn(name="get_release_after")
    async def fake_get_release_after(repo: str, after: str) -> ReleaseInfo | None:
        if release_lookup_bug:
            from temporalio.exceptions import ApplicationError

            # NOT a ProposalListingError: an unexpected defect, which must
            # not be retried for the whole lookup deadline.
            raise ApplicationError("boom", type="TypeError", non_retryable=True)
        return release

    deploy_sequence = deploy_statuses if deploy_statuses is not None else [
        DeployStatus(found=True, image_tag="9.9.9", health="Healthy", sync_status="Synced")
    ]
    deploy_index = {"i": 0}

    @activity.defn(name="list_service_incidents")
    async def fake_list_service_incidents(service: str, since: str) -> IncidentQueryResult:
        if incident_query is not None:
            incident_query.setdefault("since", since)
        if incident_reads_fail:
            from temporalio.exceptions import ApplicationError

            raise ApplicationError("incident store down", non_retryable=True)
        return IncidentQueryResult(incidents=list(incidents or []))

    _human_input_index = {"i": 0}
    _human_input_sequence = human_input_requests if human_input_requests is not None else [None]

    @activity.defn(name="find_human_input_request")
    async def fake_find_human_input_request(service: str, slug: str) -> str | None:
        if human_input_reader is not None:
            return human_input_reader()
        i = min(_human_input_index["i"], len(_human_input_sequence) - 1)
        _human_input_index["i"] += 1
        return _human_input_sequence[i]

    @activity.defn(name="get_deploy_status")
    async def fake_get_deploy_status(team: str, app: str) -> DeployStatus:
        if deploy_status_bug:
            from temporalio.exceptions import ApplicationError

            raise ApplicationError("boom", type="KeyError", non_retryable=True)
        i = min(deploy_index["i"], len(deploy_sequence) - 1)
        deploy_index["i"] += 1
        return deploy_sequence[i]

    # Merge-detection polls this after implement; the sequence is consumed
    # one state per poll, then the last entry repeats (a real PR's state is
    # sticky once terminal). Default: merged on the first poll.
    sequence = pr_states if pr_states is not None else [MERGED_PR]
    poll_index = {"i": 0}

    @activity.defn(name="get_pr_state")
    async def fake_get_pr_state(service: str, slug: str) -> PRState:
        # `raises_after` is sticky (outage); `raises_at` fails those polls
        # only, then recovers — a transient hiccup, and it does NOT consume
        # an entry from `sequence`.
        if pr_state_raises_at is not None and poll_index["i"] in pr_state_raises_at:
            from temporalio.exceptions import ApplicationError

            pr_state_raises_at.discard(poll_index["i"])
            raise ApplicationError(
                "github unreachable", type=pr_state_error_type, non_retryable=True
            )
        if pr_state_raises_after is not None and poll_index["i"] >= pr_state_raises_after:
            from temporalio.exceptions import ApplicationError

            raise ApplicationError(
                "github unreachable", type=pr_state_error_type, non_retryable=True
            )
        i = min(poll_index["i"], len(sequence) - 1)
        poll_index["i"] += 1
        return sequence[i]

    @activity.defn(name="lifecycle_ownership")
    async def fake_lifecycle_ownership(req: OwnershipRequest) -> OwnershipResult:
        ownership_ops.append(req)
        if ownership_raises:
            # The activity itself failing — an old worker with no
            # lifecycle_ownership registered, or retries exhausted. _ownership
            # returns None here, and nothing may dereference it.
            raise ApplicationError("activity not registered", non_retryable=True)
        if ownership_lost_after is not None and len(ownership_ops) > ownership_lost_after:
            return OwnershipResult(
                verdict="owned-by-other",
                owner_type="pr-steward",
                owner_id="steward",
                epoch=77,
                state="active",
                healthy=True,
                accepted=True,
            )
        if (
            ownership_self_unhealthy_after is not None
            and len(ownership_ops) > ownership_self_unhealthy_after
        ):
            # OUR OWN record, read back unhealthy. `verdict_for` answers
            # OWNED_BY_OTHER for an active record whose owner IS the caller
            # whenever `healthy` is False, so the verdict names this very
            # workflow. Reachable after a ~10h gap — a pod restart, or an
            # /acquire outage — and after a 48h quiet PR if `healthy` also
            # excludes `stuck`. No fake produced it, and the arms reading
            # OWNED_BY_OTHER could not tell it from a competitor.
            return OwnershipResult(
                verdict="owned-by-other",
                owner_type=req.owner_type,
                owner_id=req.owner_id,
                epoch=1,
                state="active",
                healthy=False,
                # `stuck`, not `dead`: ADR-010 §4 gives them different
                # consequences and the wire type carries both, so a fixture
                # that set neither would exercise the arm without exercising
                # the distinction it now logs.
                stuck=True,
                accepted=True,
            )
        if ownership_refuses_progress_always and req.op == "progress":
            # One refusal per EPISODE: the head moves, the progress write is
            # refused, the backoff expires, the acquire succeeds again. Three
            # of those in one watch is the shape that distinguishes "one
            # competitor held it throughout" from "three separate episodes".
            return OwnershipResult(
                verdict="owned-by-other",
                owner_type="pr-steward",
                owner_id="steward",
                epoch=77,
                state="active",
                healthy=True,
                accepted=True,
            )
        if ownership_refuses_progress_once and req.op == "progress" and not _refused_once:
            # ONE competitor refusal, on the progress write, and then the store
            # behaves normally again — the shape ADR-010 §5 makes ordinary: the
            # named owner is force-released at its liveness bound and the row
            # becomes claimable while this watch is still running.
            #
            # Every existing refusal fixture refuses forever (`ownership_owner`,
            # `ownership_lost_after`), so no test could tell "stopped asking
            # because somebody owns it" from "stopped asking, full stop".
            _refused_once.append(True)
            return OwnershipResult(
                verdict="owned-by-other",
                owner_type="pr-steward",
                owner_id="steward",
                epoch=77,
                state="active",
                healthy=True,
                accepted=True,
            )
        if ownership_terminal_fails_once and req.op == "terminal" and not _terminal_failed:
            # Exactly one failure: the in-loop write on the MERGED poll.
            # The cleanup in the finally then retries and lands, which is
            # the sequence that exposes a sticky abandonment flag.
            _terminal_failed.append(True)
            return OwnershipResult(verdict="unknown", reason="store down")
        if ownership_terminal_fails and req.op == "terminal":
            return OwnershipResult(verdict="unknown", reason="store down")
        if ownership_unavailable_op is not None and req.op == ownership_unavailable_op:
            # Scoped to ONE op, and only AFTER that op has succeeded once, so
            # the claim lands and then the heartbeat stops working. That is the
            # shape the heartbeat block had no cover for: `ownership_unavailable`
            # fails the claiming acquire too, so the loop never reaches the
            # heartbeat at all.
            done = [o for o in ownership_ops[:-1] if o.op == ownership_unavailable_op]
            if done:
                return OwnershipResult(verdict="unknown", reason="store down")
        if ownership_body_less is not None and req.op == ownership_body_less:
            # A body-less 2xx: mctl-api took the write and returned no record.
            #
            # Built by running the REAL classification over the REAL route for
            # this op, not hand-written. The hand-written version returned
            # `wrote-no-record` for whatever op it was handed, and that is a
            # verdict `answer_from` reserves for /release and /terminal —
            # RELINQUISHING_PATH_SUFFIXES is closed on those two precisely
            # because /progress and /acquire leave the entity HELD. So the fake
            # produced a shape the transport cannot, the arms reading it were
            # unreachable, and the tests pinning them were false guards. Going
            # through answer_from means the fake cannot drift from the contract
            # again without the contract's own tests catching it.
            answer = answer_from(
                204, {}, Owner(type=req.owner_type, id=req.owner_id),
                path=_PATHS[req.op], body_empty=True,
            )
            return OwnershipResult(
                verdict=answer.verdict, reason=answer.reason, accepted=answer.accepted
            )
        if ownership_unowned_op is not None and req.op == ownership_unowned_op:
            # A released record answered to any op, not just progress. The
            # heartbeat's UNOWNED arm has to sit ABOVE the accepted arm,
            # because a released record arrives in a 2xx with accepted True —
            # and the only `unowned` fixture was gated on progress, so no test
            # had ever produced an unowned ACQUIRE.
            #
            # Only AFTER the op has succeeded once, like ownership_unavailable_op
            # and for the same reason: answering it to the CLAIMING acquire
            # means no claim ever lands, the heartbeat block is never reached,
            # and every later op carries epoch 0 — which makes an assertion
            # about the claim being dropped trivially true.
            if [o for o in ownership_ops[:-1] if o.op == ownership_unowned_op]:
                return OwnershipResult(
                    verdict="unowned", state="released", reason="no record", accepted=True
                )
        if ownership_unknown_state is not None and req.op == ownership_unknown_state_op:
            # A 2xx carrying a holding state this image does not know. This
            # container lags mctl-api by a release, so `verdict_for` answers
            # UNKNOWN against its two CLOSED sets rather than guessing — and
            # the row may be held by somebody else in that state.
            #
            # An EMPTY state is the body-less 2xx: accepted, verdict UNKNOWN,
            # no record at all. It is the other side of the `result.state`
            # conjunct, and the shape the claim must SURVIVE.
            #
            # After the CLAIM — not after this op has succeeded once, because
            # for a progress op the claiming acquire is a different op and has
            # already landed. Keyed on the acquire either way.
            if [o for o in ownership_ops[:-1] if o.op == "acquire"]:
                return OwnershipResult(
                    verdict="unknown", state=ownership_unknown_state, accepted=True
                )
        if ownership_progress_unowned and req.op == "progress":
            # The reconciler already released the row underneath this loop, so
            # the progress write lands on nothing. Neither owned-by-me nor
            # owned-by-other: the verdict the progress branch used to match
            # against no branch at all.
            return OwnershipResult(verdict="unowned", reason="no record", accepted=True)
        if ownership_progress_fails and req.op == "progress":
            # The claim holds; only the progress write fails. This is the shape
            # the retry guard exists for, and the shape an earlier version of
            # its test never produced.
            return OwnershipResult(verdict="unknown", reason="store down")
        if ownership_unavailable:
            # The store is down. The activity's own contract is to report
            # `unknown` rather than raise, and the loop must survive it.
            return OwnershipResult(verdict="unknown", reason="store down")
        if ownership_owner is not None and (
            ownership_owner_after is None or len(ownership_ops) > ownership_owner_after
        ):
            return OwnershipResult(
                verdict="owned-by-other",
                owner_type=ownership_owner[0],
                owner_id=ownership_owner[1],
                epoch=9,
                state="active",
                healthy=True,
                accepted=True,
            )
        return OwnershipResult(
            verdict="owned-by-me",
            owner_type=req.owner_type,
            owner_id=req.owner_id,
            epoch=1,
            state="active",
            healthy=True,
            accepted=True,
        )

    # mctlhq/mctl-agents#519: `gate_enabled = workflow.patched("gated-merge")`
    # is True for every FRESH execution (there is no history yet to disagree
    # with), so every existing test that drives a real merge watch now reaches
    # the merge gate's identity mint and its gated-activity poll, whether or
    # not it cares about governance at all. These two fakes mirror the real
    # default (unconfigured) behaviour cheaply: a locally-minted identity, and
    # `merge_gate_disabled` — the same code the real activity's own first
    # check answers when MCTL_POLICY_MERGE_APPROVAL/SHEPHERD_MERGE_APPROVAL_
    # SERVICES are unset, which they are in every test in this module.
    @activity.defn(name="mint_execution_context")
    async def fake_mint_execution_context(req: MintRequest) -> MintedContext:
        if mint_requests is not None:
            mint_requests.append(req)
        if mint_raises:
            raise ApplicationError("mctl-api hung", non_retryable=True)
        return MintedContext(
            context_id="ex-test-merge-gate", trace_id=req.trace_id or "0" * 32,
            content_hash="sha256:" + "0" * 64, stored=False,
        )

    @activity.defn(name="merge_pull_request_gated")
    async def fake_merge_pull_request_gated(inp: GatedActionInput) -> GatedActionResult:
        if gate_calls is not None:
            gate_calls.append(inp)
        if gate_results:
            return gate_results.pop(0) if len(gate_results) > 1 else gate_results[0]
        return GatedActionResult(code="merge_gate_disabled")

    @activity.defn(name="security_record_landed")
    async def fake_security_record_landed(
        workflow_id: str, target_repo: str, pr_url: str, merge_commit: str
    ) -> list[dict[str, str]]:
        if security_landed_log is not None:
            security_landed_log.append((workflow_id, target_repo, pr_url, merge_commit))
        return [{"occurrence_id": "soc_1", "attempt_id": "sra_1", "outcome": "bound"}]

    @activity.defn(name="read_proposal_status")
    async def fake_read_proposal_status(service: str, slug: str) -> str | None:
        return proposal_status

    @activity.defn(name="record_merge_watch_reconcile")
    async def fake_record_merge_watch_reconcile(inp: ReconcileRecordInput) -> ReconcileRecordResult:
        return ReconcileRecordResult("recorded", "https://example.invalid/c/1")

    @activity.defn(name="confirm_no_pr")
    async def fake_confirm_no_pr(service: str, slug: str) -> NoPrProof:
        return NoPrProof(False, "fake")

    activities = [
        *_canonical_activities(
            calls=calls,
            ensure_calls=ensure_calls,
            ensure_timeouts=ensure_timeouts,
            ensure_result=ensure_result,
            ensure_raises=ensure_raises,
            approval_requests=approval_requests,
            approval_result=approval_result,
            approval_hook=approval_hook,
            digest_state=digest_state,
            comment_log=comment_log,
            delegated_log=delegated_log,
            delegated_result=delegated_result,
            advance_log=advance_log,
            notify_log=notify_log,
            notify_raises=notify_raises,
        ),
        fake_resolve_agent_release,
        fake_submit_and_wait,
        fake_record_execution,
        _fake_find_proposal_slug,
        fake_read_proposal_status,
        fake_find_human_input_request,
        fake_get_issue_state,
        fake_get_pr_state,
        fake_resolve_deploy_target,
        fake_get_release_after,
        fake_get_deploy_status,
        fake_security_record_landed,
        fake_list_service_incidents,
        fake_lifecycle_ownership,
        fake_mint_execution_context,
        fake_merge_pull_request_gated,
        fake_record_merge_watch_reconcile,
        fake_confirm_no_pr,
    ]
    return activities, calls, investigate_ran, ownership_ops


def _bare_loop() -> DevLoopWorkflow:
    """A `DevLoopWorkflow` constructed outside Temporal, for direct unit
    tests of its methods. `__init__` takes the run's start input since
    #461 option A (`@workflow.init`); an intake loop's is a bare issue."""
    return DevLoopWorkflow(IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"))


class TestDevLoopWorkflow:
    async def test_investigate_then_wait_then_implement_after_approval(self, env):
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )

            # Investigate must run before any approval is signalled.
            with anyio.fail_after(10):
                await investigate_ran.wait()

            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.investigate.phase == "Succeeded"
        assert result.implement is not None
        assert result.implement.phase == "Succeeded"
        assert result.approve is not None
        assert result.approve.phase == "Succeeded"
        assert calls == ["mctl-agents-investigate", "delegated-approve", "mctl-agents-implement"]

    async def test_closed_issue_skips_approve_and_implement(self, env):
        """mctl-agents#410: an issue closed while this loop sat at the
        approval wait must stop the loop right there -- no approve CWFT, no
        implement CWFT, and a result that carries no PR/implement outcome."""
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, issue_state="closed",
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/510"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.investigate.phase == "Succeeded"
        assert result.implement is None
        assert result.approve is None
        # Neither approve nor implement were ever submitted to Argo.
        assert calls == ["mctl-agents-investigate"]

    async def test_get_issue_state_failure_fails_open(self, env):
        """A GitHub blip on the stale-issue check must never wedge the loop
        -- the implementer's own admission gate is the authoritative check,
        so this side proceeds exactly as if the issue were open."""
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, issue_state_raises=True,
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/511"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None
        assert result.implement.phase == "Succeeded"
        assert result.approve is not None
        assert result.approve.phase == "Succeeded"
        assert calls == ["mctl-agents-investigate", "delegated-approve", "mctl-agents-implement"]

    # --- mctl-agents#420: the approval park is bounded and observant -------

    async def test_abandon_signal_ends_a_parked_loop(self, env):
        """An `abandon` signal delivered while parked at approval must end
        the execution gracefully (not fail, not hang) with the reason
        recorded, and must submit neither the approve nor the implement
        CWFT."""
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/420"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            # Query abandon_state while parked before abandon signal
            state_before = await handle.query(DevLoopWorkflow.abandon_state)
            assert state_before == AbandonState(abandoned=False, reason="")

            # Exercise dict payload {"reason": ...} (mctl-agents#420, mirroring cli.py abandon)
            await handle.signal(DevLoopWorkflow.abandon, {"reason": "operator cleanup"})

            # Query abandon_state immediately after signal while still running
            state_after = await handle.query(DevLoopWorkflow.abandon_state)
            assert state_after == AbandonState(abandoned=True, reason="operator cleanup")

            result = await handle.result()

        assert result.implement is None
        assert result.approve is None
        assert result.ended == "abandoned: operator cleanup"
        assert calls == ["mctl-agents-investigate"]

    async def test_parked_loop_ends_when_the_source_issue_closes(self, env):
        """The direct regression for dev-loop-mctlhq-portfolio-98
        (mctl-agents#420): a loop that never receives `approve` must not
        wait forever once GitHub reports the source issue closed. The
        time-skipping environment fast-forwards the poll interval."""
        state_calls = {"i": 0}

        @activity.defn(name="get_issue_state")
        async def fake_get_issue_state_then_closed(repo: str, issue_number: int) -> IssueState:
            state_calls["i"] += 1
            if state_calls["i"] == 1:
                return IssueState(state="open")
            return IssueState(state="closed", state_reason="completed")

        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        activities = [
            a for a in activities if getattr(a, "__name__", "") != "fake_get_issue_state"
        ]
        activities.append(fake_get_issue_state_then_closed)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/421"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            # Never signal approve -- the loop must end on its own.
            result = await handle.result()

        assert result.implement is None
        assert result.ended == "source issue closed while parked (completed)"
        assert calls == ["mctl-agents-investigate"]
        assert state_calls["i"] >= 2

    async def test_parked_loop_expires_at_the_approval_deadline(self, env):
        """No signal, an issue that stays open: the park must still end,
        bounded by APPROVAL_WAIT_DEADLINE, rather than wait forever."""
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, issue_state="open",
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/422"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            result = await handle.result()

        assert result.implement is None
        assert result.ended == "approval wait expired"
        assert calls == ["mctl-agents-investigate"]

    async def test_issue_state_failure_while_parked_keeps_waiting(self, env):
        """A GitHub blip on the PARKED poll must not end the loop early --
        matching the fail-open rule the stale-issue-admission gate applies
        after the wait resolves. An approve signal must still reach
        implement."""
        poll_count = {"i": 0}

        @activity.defn(name="get_issue_state")
        async def fake_get_issue_state_fail_first_then_open(repo: str, issue_number: int) -> IssueState:
            poll_count["i"] += 1
            if poll_count["i"] == 1:
                # Signal approve right from the first parked poll before raising,
                # ensuring the parked fail-open branch executes first and the subsequent
                # wait_condition loop observes the approval.
                info = activity.info()
                handle = env.client.get_workflow_handle(info.workflow_id)
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
                raise ApplicationError("github unreachable", non_retryable=True)
            return IssueState(state="open")

        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        activities = [
            a for a in activities if getattr(a, "__name__", "") != "fake_get_issue_state"
        ]
        activities.append(fake_get_issue_state_fail_first_then_open)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/423"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            result = await handle.result()

        assert result.implement is not None
        assert result.implement.phase == "Succeeded"
        assert result.approve is not None
        assert result.approve.phase == "Succeeded"
        assert calls == ["mctl-agents-investigate", "delegated-approve", "mctl-agents-implement"]
        assert poll_count["i"] >= 2

    async def test_approve_signal_landing_during_final_poll_proceeds_to_implement(self, env):
        """mctl-agents#420: an approve signal landing while the final poll's
        get_issue_state activity is in flight must not be discarded just because
        the deadline was reached. The workflow must proceed to implement."""
        poll_count = {"i": 0}

        @activity.defn(name="get_issue_state")
        async def fake_get_issue_state_signal_on_final(repo: str, issue_number: int) -> IssueState:
            poll_count["i"] += 1
            # The canonical park is bounded by the grant's own lifetime.
            if poll_count["i"] == int(dev_loop.CANONICAL_APPROVAL_WAIT / dev_loop.APPROVAL_POLL_INTERVAL):
                info = activity.info()
                handle = env.client.get_workflow_handle(info.workflow_id)
                await handle.signal(DevLoopWorkflow.approve, {"approver": "reviewer", "approval_ref": "aar_test"})
            return IssueState(state="open")

        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        activities = [
            a for a in activities if getattr(a, "__name__", "") != "fake_get_issue_state"
        ]
        activities.append(fake_get_issue_state_signal_on_final)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/424"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            result = await handle.result()

        assert result.implement is not None
        assert result.implement.phase == "Succeeded"
        assert result.approve is not None
        assert result.approve.phase == "Succeeded"
        assert result.ended == ""
        assert "mctl-agents-implement" in calls

    async def test_parked_closed_issue_not_resurrected_by_late_approve(self, env):
        """mctl-agents#420: if a poll confirms the source issue was closed,
        a concurrent approve signal landing during that activity must NOT
        resurrect the closed issue or proceed to implement."""
        @activity.defn(name="get_issue_state")
        async def fake_get_issue_state_closed_and_signal_approve(repo: str, issue_number: int) -> IssueState:
            info = activity.info()
            handle = env.client.get_workflow_handle(info.workflow_id)
            # Concurrently signal approve while returning closed state
            await handle.signal(DevLoopWorkflow.approve, {"approver": "late_approver", "approval_ref": "aar_test"})
            return IssueState(state="closed", state_reason="completed")

        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        activities = [
            a for a in activities if getattr(a, "__name__", "") != "fake_get_issue_state"
        ]
        activities.append(fake_get_issue_state_closed_and_signal_approve)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/428"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            result = await handle.result()

        assert result.implement is None
        assert result.approve is None
        assert result.ended == "source issue closed while parked (completed)"
        assert "mctl-agents-implement" not in calls

    async def test_implement_step_is_scoped_to_issues_own_repo(self, env):
        """The implement CWFT must only be allowed to touch proposals under
        this issue's own repo (the `service` param) — otherwise approve()
        could implement an unrelated already-accepted proposal in a
        different repo (see the module docstring's known-simplification
        note)."""
        seen_params: dict[str, dict[str, str]] = {}
        investigate_ran = anyio.Event()

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            # Every agent resolves: since A4 an unpinned agent is fatal,
            # so a test about something else must not trip that gate.
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        @activity.defn(name="submit_and_wait")
        async def capturing_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            seen_params[input.operation] = input.params
            if input.operation == "mctl-agents-investigate":
                investigate_ran.set()
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        delegated: list[DelegatedApproveInput] = []
        activities = [
            *_canonical_activities(delegated_log=delegated),
            fake_resolve_agent_release,
            capturing_submit_and_wait,
            fake_record_execution,
            _fake_find_proposal_slug,
            _fake_find_human_input_request_none,
            _fake_get_issue_state_open,
        ]

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/42"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        assert seen_params["mctl-agents-implement"]["service"] == "mctl-telegram"
        assert seen_params["mctl-agents-implement"]["slug"] == "issue-42-fake-title"
        # The atomic approve flip is scoped to exactly the same proposal.
        assert "mctl-agents-approve" not in seen_params
        assert [(d.service, d.slug) for d in delegated] == [("mctl-telegram", "issue-42-fake-title")]

    async def test_failed_investigate_never_implements(self, env):
        """A Failed investigate short-circuits before implement.

        Unrelated to the A4 gate (every agent resolves here) — it guards
        the `if not investigate_result.succeeded: return` branch. Restored
        after review caught it being dropped as collateral of the A4
        rewrite rather than deliberately (claude P2 on #241).
        """
        activities, calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, investigate_phase="Failed"
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/2"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            result = await handle.result()

        assert result.investigate.phase == "Failed"
        assert result.implement is None
        assert calls == ["mctl-agents-investigate"]

    async def test_a_release_without_an_image_is_fatal(self, env):
        """A version row exists but yields no pullable image.

        Before A4 this fell through to the CWFT default and was merely
        recorded as "no pinned version". Now it fails: a half-resolved
        release is exactly as unpinned as a missing one, and the audit
        trail claiming a version that never ran the work was the reason
        this case was singled out in the first place.
        """

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            # version resolved, but no image_ref — e.g. the /versions
            # response had no matching entry to build one from.
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.2.3", image_ref=""
            )

        @activity.defn(name="submit_and_wait")
        async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            raise AssertionError("no CWFT may run without a pinned image")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        activities = [
            *_canonical_activities(),
            fake_resolve_agent_release,
            fake_submit_and_wait,
            fake_record_execution,
            _fake_find_proposal_slug,
            _fake_find_human_input_request_none,
            _fake_get_issue_state_open,
        ]

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/4"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()

        assert "issue-investigator" in str(caught.value.cause)

    async def test_unregistered_agent_fails_the_loop(self, env):
        """A4 (#220 follow-up): the CWFT-default fallback is retired.

        Until the registry was authoritative, an agent nothing had ever
        promoted fell through to whatever image the ClusterWorkflowTemplate
        had baked in. The release pipeline now publishes and promotes every
        manifest, so a missing row is a real misconfiguration — and
        silently running an unknown image is the one outcome that makes
        pinning pointless.
        """

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            return None

        @activity.defn(name="submit_and_wait")
        async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            raise AssertionError("no CWFT may run without a pinned image")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        activities = [
            *_canonical_activities(),
            fake_resolve_agent_release,
            fake_submit_and_wait,
            fake_record_execution,
            _fake_find_proposal_slug,
            _fake_find_human_input_request_none,
            _fake_get_issue_state_open,
        ]

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/3"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()

        assert "issue-investigator" in str(caught.value.cause)

    async def _run_with_gate(self, env, *, unpinned: str, issue: int):
        """Drive a loop where exactly ``unpinned`` has no released image.

        Every other agent resolves, so the gate is the only thing that can
        fail the workflow — and the call site under test is the one that
        reaches ``unpinned`` first.
        """

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            if agent == unpinned:
                return None
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        calls: list[str] = []
        investigate_ran = anyio.Event()

        @activity.defn(name="submit_and_wait")
        async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            calls.append(input.operation)
            if input.operation == "mctl-agents-investigate":
                investigate_ran.set()
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        activities = [
            *_canonical_activities(calls=calls),
            fake_resolve_agent_release,
            fake_submit_and_wait,
            fake_record_execution,
            _fake_find_proposal_slug,
            _fake_find_human_input_request_none,
            _fake_get_issue_state_open,
        ]
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue}"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()
        return calls, caught

    async def test_the_implementer_gate_fires_after_the_approval_is_durable(self, env):
        """The operationally sharpest call site (claude P2 on #241).

        By the time the implementer is resolved, mctl-agents-approve has
        already flipped this proposal to `accepted` as a gitops commit —
        so this gate fails AFTER a durable side effect, leaving an
        accepted proposal that never implements. That is the intended
        trade-off (fail loud beats running an unknown image), and the
        recovery path is real: the start policy is
        ALLOW_DUPLICATE_FAILED_ONLY, so re-adding the intake label after
        publishing the release restarts the issue, and the approve CWFT is
        a no-op on an already-accepted proposal. Asserted here so the
        ordering is not silently reversed later.
        """
        calls, caught = await self._run_with_gate(env, unpinned="implementer", issue=5)

        assert "implementer" in str(caught.value.cause)
        # The flip ran and the implement did not: the exact window this
        # trade-off accepts.
        assert calls == ["mctl-agents-investigate", "delegated-approve"]

    async def test_an_unpinned_shepherd_declines_the_claim_instead_of_failing(self, env):
        """The shepherd gate is fail-open-to-sweeper, not fatal (#241).

        Two failure modes had to be excluded at once. Raising here would
        fail a workflow whose investigate, approve and implement all
        succeeded, throwing away merge detection and deploy observation
        over a tick that is an optimisation (claude P2). Leaving it to
        _shepherd_tick would swallow it — that task logs its exceptions
        rather than raising — so the loop would answer
        shepherd_in_loop=True while the sweeper stood down and nothing
        shepherded the PR for 14 days (codex P1). Declining the claim
        does neither: the watch runs to completion, no unpinned image
        runs, and the cron sweeper owns the proposal.
        """
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            unpinned={"shepherd"},
            pr_states=[open_pr, open_pr, MERGED_PR],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/6"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()
            owned = await handle.query(DevLoopWorkflow.shepherd_in_loop)

        # The loop finished its real work rather than dying on the tick.
        assert result.implement is not None and result.pr is not None
        # Nothing unpinned ran...
        assert "mctl-agents-shepherd" not in calls
        # ...and the sweeper is told the proposal is unowned, which is the
        # only thing standing between it and a PR nobody shepherds.
        assert owned is False

    async def test_a_registry_outage_at_the_gate_declines_rather_than_raises(self, env):
        """The gate reads the registry — the read itself must stay fail-open.

        Companion to the test above, and the case that fix missed: there
        the registry answers "no release", here it does not answer at
        all. An unguarded await would let the ActivityError out of
        _shepherd_is_pinned and fail a loop whose implement had already
        succeeded — reintroducing, through the read, exactly the breach
        the decline was written to close (agy P2 on #241).
        """
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            resolve_unavailable={"shepherd"},
            pr_states=[open_pr, open_pr, MERGED_PR],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/7"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()
            owned = await handle.query(DevLoopWorkflow.shepherd_in_loop)

        assert result.implement is not None and result.pr is not None
        assert "mctl-agents-shepherd" not in calls
        assert owned is False

    async def test_investigate_in_flight_is_true_only_while_investigate_runs(self, env):
        """The `@MCTL investigate` gate (#799) asks every running loop
        whether it is awaiting `mctl-agents-investigate`. The query must
        answer True while that CWFT is pending and False once it returned,
        or a loop parked at approval would block every new investigate.
        """
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(released=True)
        inner = next(
            fn for fn in activities
            if getattr(fn, "__temporal_activity_definition").name == "submit_and_wait"
        )
        entered = anyio.Event()
        release = anyio.Event()

        @activity.defn(name="submit_and_wait")
        async def gated_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            if input.operation == "mctl-agents-investigate":
                entered.set()
                await release.wait()
            return await inner(input)

        activities = [gated_submit_and_wait if fn is inner else fn for fn in activities]
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/799"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await entered.wait()
            during = await handle.query(DevLoopWorkflow.investigate_in_flight)
            release.set()
            with anyio.fail_after(10):
                # A query has no event to await; poll the workflow's answer.
                while await handle.query(DevLoopWorkflow.investigate_in_flight):  # noqa: ASYNC110
                    await asyncio.sleep(0.05)
            after = await handle.query(DevLoopWorkflow.investigate_in_flight)
            await handle.terminate("test done")

        assert during is True
        assert after is False

    def test_issue_ref_without_requested_by_deserializes(self):
        """Histories recorded before #799 carry no `requested_by`; the
        defaulted field must let them decode, as replays depend on it."""
        from temporalio.converter import DataConverter

        converter = DataConverter.default.payload_converter
        payloads = converter.to_payloads([{"issue_url": "https://github.com/mctlhq/mctl-telegram/issues/1"}])
        (ref,) = converter.from_payloads(payloads, [IssueRef])
        assert ref == IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1")
        assert ref.requested_by is None

    async def test_persistent_record_execution_failure_does_not_fail_workflow(self, env):
        """record_execution is an audit-trail write, not the real work — a
        persistent failure there (e.g. mctl-api's executions endpoint down)
        must not fail the whole workflow or wedge wait_condition, since the
        underlying CWFT run it's trying to record already succeeded."""

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            # Every agent resolves: since A4 an unpinned agent is fatal,
            # so a test about something else must not trip that gate.
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        @activity.defn(name="submit_and_wait")
        async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def always_failing_record_execution(record: ExecutionRecord) -> None:
            raise ValueError("mctl-api executions endpoint unreachable")

        activities = [
            *_canonical_activities(),
            fake_resolve_agent_release,
            fake_submit_and_wait,
            always_failing_record_execution,
            _fake_find_proposal_slug,
            _fake_find_human_input_request_none,
            _fake_get_issue_state_open,
        ]

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/4"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.investigate.phase == "Succeeded"
        assert result.implement is not None
        assert result.implement.phase == "Succeeded"

    async def test_missing_proposal_slug_fails_instead_of_unscoped_implement(self, env):
        """When no issue-<N>-* proposal dir exists after approval, the
        workflow must fail loudly rather than fall back to an unscoped
        implement run — unscoped, it could implement a different accepted
        proposal in the repo (the same-repo race of mctl-agents#203)."""
        implement_calls: list[str] = []
        investigate_ran = anyio.Event()

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            # Every agent resolves: since A4 an unpinned agent is fatal,
            # so a test about something else must not trip that gate.
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        @activity.defn(name="submit_and_wait")
        async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            if input.operation == "mctl-agents-investigate":
                investigate_ran.set()
            else:
                implement_calls.append(input.operation)
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        @activity.defn(name="find_proposal_slug")
        async def missing_find_proposal_slug(service: str, issue_number: str) -> str | None:
            return None

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[
                *_canonical_activities(),
                fake_resolve_agent_release,
                fake_submit_and_wait,
                fake_record_execution,
                missing_find_proposal_slug,
                _fake_get_issue_state_open,
            ],
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/7"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()

        assert "refusing to request an approval for it" in str(excinfo.value.cause)

    async def test_a_restarted_loop_attaches_a_new_execution_of_its_own(self, env):
        """P1 on #651: a failed loop is restarted under the same workflow id
        (ALLOW_DUPLICATE_FAILED_ONLY). Its first run's `we_` has ended, and
        mctl-api never re-opens an ended execution, so a run keyed only by
        the loop id could never start again. Each run asks for its own."""
        ensure_calls: list[EnsureExecutionInput] = []
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, ensure_calls=ensure_calls
        )
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            for n in (1, 2):
                handle = await env.client.start_workflow(
                    DevLoopWorkflow.run,
                    IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/12"),
                    id=wf_id,
                    task_queue=TASK_QUEUE,
                )
                with anyio.fail_after(10):
                    while len(ensure_calls) < n:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                        await anyio.sleep(0.05)
                await handle.signal(DevLoopWorkflow.abandon, {"reason": "restart"})
                await handle.result()

        refs = [c.engine_ref for c in ensure_calls]
        assert len(refs) == 2 and refs[0] != refs[1]
        assert all(is_run_engine_ref(r) and loop_id_of_engine_ref(r) == wf_id for r in refs)

    async def test_the_start_gives_the_execution_activity_room_for_a_heal(self, env):
        """Limitation 8 on #651: a dead-run heal adds HTTP round trips to
        `ensure_issue_execution`, so the shared 30s FAST timeout could fail
        the start against a slow store. The activity is scheduled with its
        own timeout, which covers the worst case."""
        timeouts: list[timedelta | None] = []
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, ensure_timeouts=timeouts
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/12"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                while not timeouts:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            await handle.signal(DevLoopWorkflow.abandon, {"reason": "done"})
            await handle.result()

        assert timeouts == [ENSURE_EXECUTION_TIMEOUT]
        assert ENSURE_EXECUTION_TIMEOUT > FAST_ACTIVITY_TIMEOUT
        assert ENSURE_EXECUTION_TIMEOUT.total_seconds() >= WORST_CASE_SECONDS

    @pytest.mark.parametrize("ref", ["", "aar_x\r\nX-Evil: 1", "not-a-grant"])
    async def test_a_malformed_requested_ref_ends_the_loop_before_any_flip(self, env, ref):
        """claude P3 on #651: the ref mctl-api answers the request with is a
        header value at the flip, like a signalled one, so it gets the same
        shape check; a malformed one is a refusal, never exercised."""
        delegated: list[DelegatedApproveInput] = []
        activities, calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            delegated_log=delegated,
            approval_result=ApprovalRequestResult(ok=True, approval_ref=ref, state="approved"),
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await env.client.execute_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/13"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )

        assert result.ended.startswith("approval request refused")
        assert delegated == [] and "mctl-agents-implement" not in calls

    def test_the_canonical_park_is_as_long_as_the_grant_it_waits_for(self):
        """P3 on #651: the park is a literal (replay-stable), the grant's TTL
        cap is mctl-api's. A grant that expires before the park, or a park
        that ends while its grant is still decidable, are both wrong."""
        assert dev_loop.CANONICAL_APPROVAL_WAIT.total_seconds() == action_approvals.MAX_TTL_S

    async def test_the_signalled_approval_ref_is_the_one_exercised_and_no_approver_travels(self, env):
        """#636, mutation pins 4 and 6: the flip exercises exactly the `aar_`
        this loop requested and the signal carried, and no human identity
        reaches the delegated operation: the legacy `approver` the same signal
        also carries is dropped on the floor. A signal carrying any other
        `aar_` (a stale grant of an earlier attempt, say) releases nothing."""
        delegated: list[DelegatedApproveInput] = []
        requests: list[ApprovalRequestInput] = []
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, delegated_log=delegated, approval_requests=requests
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/8"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_a_stale_one"})
            with anyio.fail_after(10):
                while not requests:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            await anyio.sleep(0.5)
            assert delegated == []
            await handle.signal(DevLoopWorkflow.approve, {"approver": "mashkovd", "approval_ref": "aar_test"})
            await handle.result()

        assert [d.approval_ref for d in delegated] == ["aar_test"]
        assert not [f for f in dataclasses.fields(DelegatedApproveInput) if "approver" in f.name]
        assert "mctl-agents-approve" not in calls
        # The grant was asked for this loop's own `we_` and the flip's target.
        assert [(r.execution_id, r.service, r.slug) for r in requests] == [
            ("we_test_own", "mctl-telegram", "issue-8-fake-title")
        ]
        assert [d.execution_id for d in delegated] == ["we_test_own"]

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            {"approver": "mashkovd"},
            {"approval_ref": "not-a-grant"},
            # claude P3 on #651: the ref becomes an HTTP header value.
            {"approval_ref": "aar_x\r\nX-Evil: 1"},
            {"approval_ref": "aar_"},
            {"approval_ref": "aar_" + "a" * 200},
        ],
    )
    async def test_a_signal_without_a_grant_never_approves_a_canonical_loop(self, env, payload):
        """#636: a bare signal, an `approver` string and a malformed ref are
        none of them authority. The loop keeps waiting for the grant, so an
        abandon is what ends it, with no flip and no implement."""
        delegated: list[DelegatedApproveInput] = []
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True, delegated_log=delegated)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/9"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            if payload is None:
                await handle.signal(DevLoopWorkflow.approve)
            else:
                await handle.signal(DevLoopWorkflow.approve, payload)
            await env.sleep(timedelta(days=1))
            await handle.signal(DevLoopWorkflow.abandon, "no grant")
            result = await handle.result()

        assert delegated == []
        assert result.approve is None and result.implement is None
        assert result.ended.startswith("abandoned")
        assert "mctl-agents-approve" not in calls and "mctl-agents-implement" not in calls

    async def test_a_grant_found_already_approved_is_adopted_without_a_signal(self, env):
        """claude P2 on #651: signals are per run, so a run that re-finds the
        grant a human approved for an earlier run must act on it, not park
        until it expires. Only `approved` is adopted."""
        delegated: list[DelegatedApproveInput] = []
        activities, calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            delegated_log=delegated,
            approval_result=ApprovalRequestResult(ok=True, approval_ref="aar_decided_earlier", state="approved"),
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/8"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                result = await handle.result()

        assert [d.approval_ref for d in delegated] == ["aar_decided_earlier"]
        assert result.implement is not None and "mctl-agents-approve" not in calls

    async def test_a_pending_grant_found_again_still_waits_for_the_decision(self, env):
        delegated: list[DelegatedApproveInput] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True, delegated_log=delegated)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/8"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await env.sleep(timedelta(days=1))
            await handle.signal(DevLoopWorkflow.abandon, "nobody decided")
            result = await handle.result()

        assert delegated == [] and result.ended.startswith("abandoned")

    async def test_an_end_that_did_not_land_is_retried_on_exit_with_its_own_phase(self, env):
        """agy P2 on #651: the flip's end of the own `we_` (Succeeded) did not
        land; the exit retry must land Succeeded, never Failed."""
        attempts: list[str] = []
        landed: list[str] = []

        @activity.defn(name="advance_dispatched_execution")
        async def flaky_advance(inp: AdvanceInput) -> str:
            attempts.append(inp.phase)
            if len(attempts) <= 10:  # the whole first activity's retry policy
                raise ApplicationError("mctl-api down")
            landed.append(inp.phase)
            return "execution-existing we_test_own"

        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        activities = [
            a for a in activities if getattr(a, "__temporal_activity_definition").name != "advance_dispatched_execution"
        ]
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[*activities, flaky_advance],
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/8"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await env.sleep(timedelta(days=30))
            await handle.result()

        assert set(attempts) == {"Succeeded"} and landed == ["Succeeded"]

    async def test_failed_approve_flip_never_implements(self, env):
        """If the approve CWFT fails (missing proposal dir, unexpected
        status, push failure), the loop must stop there: running implement
        anyway would be a silent no-op against a proposal that never became
        accepted."""
        calls: list[str] = []
        resolved_agents: list[str] = []
        advances: list[AdvanceInput] = []
        investigate_ran = anyio.Event()

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            resolved_agents.append(agent)
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        @activity.defn(name="submit_and_wait")
        async def failing_approve_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            calls.append(input.operation)
            if input.operation == "mctl-agents-investigate":
                investigate_ran.set()
                return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")
            if input.operation == "mctl-agents-approve":
                return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Failed")
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[
                *_canonical_activities(
                    calls=calls,
                    delegated_result=DelegatedApproveResult(
                        result=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Failed"),
                    ),
                    advance_log=advances,
                ),
                fake_resolve_agent_release,
                failing_approve_submit_and_wait,
                fake_record_execution,
                _fake_find_proposal_slug,
                _fake_find_human_input_request_none,
                _fake_get_issue_state_open,
            ],
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/10"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.approve is not None
        assert result.approve.phase == "Failed"
        assert result.implement is None
        assert result.outcome == "approval_failed"
        assert result.ended.startswith("approval failed")
        # #702 T1: the `we_` advances once, Failed (pre-#702 it read Succeeded).
        assert [a.phase for a in advances] == ["Failed"]
        assert calls == ["mctl-agents-investigate", "delegated-approve"]
        # The implementer registry lookup must be skipped entirely on a
        # failed flip — the resolve happens only after approval is durable
        # (codex P1 on PR #212).
        assert resolved_agents == ["issue-investigator"]

    async def test_merge_detection_reports_merged_pr(self, env):
        """Stage 6.1 (#214): after implement succeeds, the loop polls
        get_pr_state and returns the terminal PR state in the result."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/77"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.pr is not None
        assert result.pr.state == "MERGED"
        assert result.pr.merged is True
        assert result.pr.merge_commit == "cafe1234"

    async def test_merged_pr_binds_the_landed_revision_and_nothing_else(self, env):
        """mctl-agents#809: a merged PR calls the security hook once with the
        merge commit; the result carries its answer. The hook is the only
        security call the loop makes, so a merge records no verification."""
        landed_log: list[tuple[str, ...]] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[MERGED_PR], security_landed_log=landed_log
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            wid = f"dev-loop-test-{uuid.uuid4()}"
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/78"),
                id=wid,
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert landed_log == [(wid, "mctl-telegram", MERGED_PR.pr_url, "cafe1234")]
        assert result.security == [{"occurrence_id": "soc_1", "attempt_id": "sra_1", "outcome": "bound"}]

    async def test_unmerged_pr_does_not_call_the_security_hook(self, env):
        landed_log: list[tuple[str, ...]] = []
        closed = PRState(
            found=True, pr_url="https://github.com/mctlhq/mctl-telegram/pull/9", repo="mctlhq/mctl-telegram",
            number=9, state="CLOSED",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[closed], security_landed_log=landed_log
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/79"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert landed_log == []
        assert result.security is None

    async def test_merged_pr_ends_the_watch_within_one_poll(self, env):
        """Regression guard (mctl-agents#420) for behaviour that already
        works: once get_pr_state reports MERGED, _watch_pr returns on that
        very read rather than polling further."""
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/424"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None
        assert result.pr.state == "MERGED"
        assert result.pr.merged is True

    async def test_closed_pr_without_merge_ends_the_watch(self, env):
        """A CLOSED-but-not-merged PR is also terminal for the watch --
        paired with the MERGED case above so both halves of "reached a
        terminal pull-request state" are covered."""
        closed_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="CLOSED",
            merged=False,
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[closed_pr]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/425"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None
        assert result.pr.state == "CLOSED"
        assert result.pr.merged is False
        # Nothing merged, so nothing to deploy or watch for incidents.
        assert result.deploy is None
        assert result.incidents is None

    async def test_abandon_signal_cuts_short_a_merge_watch_and_releases_ownership(self, env):
        """mctl-agents#420: `abandon` must also work on the OTHER unbounded
        wait -- a merge watch on a PR that stays open. The execution must
        complete (not fail, not need Temporal `terminate`), and the
        lifecycle-ownership row must still be released via _watch_pr's
        `finally` -- the reason `abandon` is a signal and not `terminate`."""
        open_pr = PRState(
            found=True,
            pr_url="https://github.com/mctlhq/mctl-telegram/pull/426",
            repo="mctlhq/mctl-telegram",
            number=426,
            state="OPEN",
            head_sha="deadbeef",
        )
        base_activities, _calls, investigate_ran, ownership_ops = _fake_activities(
            released=True,
        )
        first_poll = anyio.Event()

        @activity.defn(name="get_pr_state")
        async def fake_get_pr_state_sticky_open(service: str, slug: str) -> PRState:
            first_poll.set()
            return open_pr

        activities = [
            a for a in base_activities if getattr(a, "__name__", "") != "fake_get_pr_state"
        ]
        activities.append(fake_get_pr_state_sticky_open)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/426"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            # Wait for at least one PR poll (so ownership is claimed) before
            # abandoning, or the watch could exit before ever acquiring the
            # row it is supposed to release.
            with anyio.fail_after(10):
                await first_poll.wait()
            await handle.signal(DevLoopWorkflow.abandon, "operator cleanup")
            state_after = await handle.query(DevLoopWorkflow.abandon_state)
            assert state_after == AbandonState(abandoned=True, reason="operator cleanup")
            result = await handle.result()

        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.ended.startswith("abandoned:")
        assert "operator cleanup" in result.ended
        assert result.pr is not None
        assert result.pr.state == "OPEN"
        assert any(op.op == "release" for op in ownership_ops)

    async def test_abandon_signal_before_pr_watch_terminates_cleanly(self, env):
        """mctl-agents#420: an abandon signal delivered before _watch_pr begins
        (while implement is running) must end the execution gracefully
        without UnboundLocalError, without calling _watch_pr, and without leaking ownership."""
        base_activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
        )
        old_submit = next(a for a in base_activities if getattr(a, "__name__", "") == "fake_submit_and_wait")

        @activity.defn(name="submit_and_wait")
        async def fake_submit_and_wait_abandon_on_implement(
            input: SubmitAndWaitInput,
        ) -> WorkflowResult:
            if input.operation == "mctl-agents-implement":
                info = activity.info()
                handle = env.client.get_workflow_handle(info.workflow_id)
                await handle.signal(DevLoopWorkflow.abandon, "cleanup during implement")
            return await old_submit(input)

        activities = [a for a in base_activities if getattr(a, "__name__", "") != "fake_submit_and_wait"] + [
            fake_submit_and_wait_abandon_on_implement
        ]

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/427"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.ended == "abandoned: cleanup during implement"
        assert result.pr is None

    async def _run_ownership_loop_with_logs(
        self, env, *, pr_states, issue: int, caplog, **kwargs
    ):
        """Like _run_ownership_loop_with_claim, but also returns the workflow
        log lines.

        The abandonment METRIC is a log line — `lifecycle_claim_abandoned_total`
        is built from its prefix by a Promtail metrics stage — so asserting on
        the query alone leaves the production counter untested. That is exactly
        how a counter came to advance per failed attempt rather than per
        abandoned entity.
        """
        import logging

        with caplog.at_level(logging.WARNING, logger="temporalio.workflow"):
            claim, ops = await self._run_ownership_loop_with_claim(
                env, pr_states=pr_states, issue=issue, **kwargs
            )
        lines = [r.getMessage() for r in caplog.records]
        return claim, ops, lines

    async def _run_ownership_loop_with_claim(
        self, env, *, pr_states, issue: int, **kwargs
    ):
        """Like _run_ownership_loop, but also returns the terminal value of the
        `lifecycle_claim` query.

        Queried AFTER the workflow completes, deliberately: the guard under
        test runs in _watch_pr's `finally`, and its whole difficulty is that
        nothing reads the field afterwards. Temporal answering queries against
        completed executions is what turns that into an assertion.
        """
        activities, _calls, investigate_ran, ownership_ops = _fake_activities(
            released=True, pr_states=pr_states, **kwargs
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue}"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(30):
                await handle.result()
            claim = await handle.query(DevLoopWorkflow.lifecycle_claim)
        return claim, ownership_ops

    async def _run_ownership_loop(self, env, *, pr_states, issue: int, **kwargs):
        activities, _calls, investigate_ran, ownership_ops = _fake_activities(
            released=True, pr_states=pr_states, **kwargs
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue}"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            # Bounded on purpose. A workflow-code AttributeError is not a
            # FailureError: the workflow TASK fails and, because replay is
            # deterministic, keeps failing the same way forever. Without a
            # deadline the test for that would hang rather than fail, which is
            # the least useful way to report the most severe failure mode here.
            with anyio.fail_after(30):
                result = await handle.result()
        return result, ownership_ops

    async def test_ownership_claimed_on_first_resolved_pr_and_terminal_on_merge(self, env):
        """The loop records itself as the owner of the PR it is watching, and
        records a terminal state when the PR reaches one.

        It cannot claim any earlier than the first resolved poll: until then
        this execution knows a service and a slug, and the entity ownership
        attaches to is the pull request.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        result, ops = await self._run_ownership_loop(
            env, pr_states=[open_pr, open_pr, MERGED_PR], issue=901
        )
        assert result.pr is not None and result.pr.state == "MERGED"

        assert ops, "the loop recorded no ownership at all"
        first = ops[0]
        assert first.op == "acquire"
        assert first.kind == "pull-request"
        assert first.entity_id == f"{MERGED_PR.repo}#{MERGED_PR.number}"
        assert first.phase == "review-remediation"
        assert first.owner_type == "devloop-workflow"
        assert first.owner_id.startswith("dev-loop-test-")

        assert ops[-1].op == "terminal", [o.op for o in ops]
        # A merged PR is finished, not handed back: nothing should pick it up.
        assert "release" not in [o.op for o in ops]

    async def test_ownership_released_when_the_watch_ends_without_a_terminal_pr(self, env):
        """The watch gave up without the PR reaching MERGED or CLOSED, so the
        work REMAINS and somebody must be able to take it.

        Release, not terminal: terminal would mean finished, and a reconciler
        would leave it alone forever — which is the zero-owner gap #239
        describes, arrived at from the other direction.

        And release, not `handoff-start`: `handoff-start` writes a HOLDING
        `handing-off` state that only `/handoff/complete` resolves, and no
        caller of it exists in this repository yet (#353). Asserting the
        handoff here is what made this test red on `ddcdb0e` — the workflow
        had already been reverted to `release` and the test had not. The
        assertion follows the code, not the intended end state.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        # Resolves once, then the link stops resolving until the grace polls
        # run out.
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] + [PRState(found=False)] * 6,
            issue=902,
        )
        assert ops[0].op == "acquire"
        assert ops[-1].op == "release", [o.op for o in ops]
        assert "terminal" not in [o.op for o in ops]
        # And it carries the head this watch last saw. `_payload` sends
        # `version` unconditionally, so omitting it made the LAST write of the
        # watch the only one carrying an empty one — and the version is what
        # the row records about the entity it is letting go of.
        assert ops[-1].version == "a" * 40, (
            f"the final release carried no version: {ops[-1].version!r}"
        )

    async def test_ownership_store_outage_does_not_fail_the_loop(self, env):
        """Ownership is a coordination signal, not the work.

        A loop that died because it could not reach the ownership store would
        trade a bookkeeping outage for a delivery outage — after investigate,
        approve and implement had all succeeded. It holds no claim instead, and
        the cron sweeper keeps the PR exactly as it did before.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        result, ops = await self._run_ownership_loop(
            env, pr_states=[open_pr, open_pr, MERGED_PR], issue=903,
            ownership_unavailable=True,
        )
        assert result.pr is not None and result.pr.state == "MERGED"
        # It kept trying to acquire and never recorded a claim, so it never
        # reached terminal either — there was nothing to terminalise.
        assert all(o.op == "acquire" for o in ops), [o.op for o in ops]

    async def test_loop_holds_no_claim_when_somebody_else_owns_the_pr(self, env):
        """Another actor owns it. Nothing to escalate here — the reconciler
        resolves conflicts — so this loop simply does not record itself."""
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        result, ops = await self._run_ownership_loop(
            env, pr_states=[open_pr, open_pr, MERGED_PR], issue=904,
            ownership_owner=("pr-steward", "steward"),
        )
        assert result.pr is not None and result.pr.state == "MERGED"
        assert all(o.op == "acquire" for o in ops), [o.op for o in ops]

    async def test_a_refused_claim_is_asked_about_once_not_every_poll(self, env):
        """A refusal throttles the acquire, and nothing pinned that it exists.

        The sibling test above asserts only `all(op == "acquire")`, which is as
        true of one acquire as of six hundred — so deleting the early return
        left it green through three review rounds. "Somebody else owns this" is
        an ANSWER, not a failure to answer: re-asking for the remaining
        fortnight is ~670 activities to re-learn one fact, and the reconciler
        is what resolves a conflict, not this loop.

        Twelve polls is inside LIFECYCLE_REFUSAL_BACKOFF_POLLS, so this pins
        the throttle only. That the throttle EXPIRES is the sibling test below,
        and the two are separate because a backoff that never expires passes
        this one perfectly.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * 12 + [MERGED_PR],
            issue=915,
            ownership_owner=("pr-steward", "steward"),
        )
        acquires = [o for o in ops if o.op == "acquire"]
        assert len(acquires) == 1, (
            f"a refused claim was re-asked {len(acquires)} times over 12 polls"
        )

    async def test_a_refusal_on_progress_does_not_silence_the_heartbeat(self, env):
        """The load-bearing one. A single OWNED_BY_OTHER on a /progress write
        used to end EVERY later ownership call for the rest of the watch.

        `_lose_claim` is reachable from the progress branch, and it set a
        PERMANENT refusal. So a claimed loop that lost one progress write
        stopped acquiring, stopped progressing, and — the part that matters —
        stopped sending the liveness heartbeat, for up to fourteen days. The
        row it had been refreshing then went stale, and the reconciler read a
        live, polling workflow as a dead owner.

        The refusal is legitimate when it happens. It is not legitimate
        forever: ADR-010 §5 force-releases the named owner at its liveness
        bound, after which the entity is claimable again — and the loop beside
        it has to be able to find that out.
        """
        head_a = "a" * 40
        head_b = "b" * 40
        open_a = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha=head_a,
        )
        # The head moves once, which is what makes the loop attempt a
        # /progress write at all; everything after stays on the new head.
        open_b = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha=head_b,
        )
        polls = LIFECYCLE_REFUSAL_BACKOFF_POLLS + 8
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_a] + [open_b] * polls + [MERGED_PR],
            issue=917,
            ownership_refuses_progress_once=True,
        )

        refused_at = next(
            (i for i, o in enumerate(ops) if o.op == "progress"), None
        )
        assert refused_at is not None, [o.op for o in ops]
        after = ops[refused_at + 1:]
        assert after, (
            "one refused /progress ended every ownership call for the rest of "
            "the watch — including the liveness heartbeat"
        )
        # Specifically the heartbeat: the acquire is the liveness write once
        # the head stops moving, so its absence is what makes a live owner
        # read as dead.
        assert any(o.op == "acquire" for o in after), (
            f"the loop never acquired again after one refusal: {[o.op for o in after]}"
        )

    async def test_a_refusal_expires_and_the_entity_can_be_reclaimed(self, env):
        """The other half: the re-test must actually re-claim.

        A backoff that expires into an acquire this loop then discards would
        satisfy the test above and still leave the entity unowned. Here the
        store answers the re-test normally, so a loop that asks again ends the
        watch holding the claim — and records a terminal state on the merge,
        which only an owner does.
        """
        head_a = "a" * 40
        head_b = "b" * 40
        open_a = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha=head_a,
        )
        open_b = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha=head_b,
        )
        polls = LIFECYCLE_REFUSAL_BACKOFF_POLLS + 8
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_a] + [open_b] * polls + [MERGED_PR],
            issue=918,
            ownership_refuses_progress_once=True,
        )
        assert ops[-1].op == "terminal", (
            f"the loop did not own the PR when it merged: {[o.op for o in ops]}"
        )

    async def test_a_refusal_is_throttled_for_the_whole_backoff(self, env):
        """The expiry must not turn the throttle back into per-poll asking.

        `ownership_owner` refuses EVERY op from the first call, so the claiming
        acquire never lands and this drives the UNCLAIMED path throughout: one
        refusal, a full backoff of silence, one re-test, and so on.
        LIFECYCLE_REFUSAL_BACKOFF_POLLS is the liveness bound precisely so a
        re-test costs one activity per bound rather than one per thirty
        minutes.

        (An earlier version also passed `ownership_refuses_progress_once`,
        which was dead: with every acquire refused the loop never holds a
        claim, so it never reaches the progress branch at all.)
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        polls = LIFECYCLE_REFUSAL_BACKOFF_POLLS + 8
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * polls + [MERGED_PR],
            issue=919,
            ownership_owner=("pr-steward", "steward"),
        )
        acquires = [o for o in ops if o.op == "acquire"]
        # One claim attempt per backoff window at most, not one per poll.
        assert len(acquires) <= polls // LIFECYCLE_REFUSAL_BACKOFF_POLLS + 2, (
            f"the refusal stopped throttling: {len(acquires)} acquires over {polls} polls"
        )

    async def test_the_give_up_branch_actually_fires(self, env):
        """The positive case: one unchanging owner eventually ends the asking.

        Every other test here pins a direction the counter must NOT trip in —
        reset on recovery, reset on identity change, no accumulation across
        episodes. None of them drives it to the limit, so the branch that makes
        the refusal permanent again had no cover at all, and deleting it would
        have left the suite green.

        LIFECYCLE_REFUSAL_GIVE_UP counts refusals INCLUDING the first, so the
        loop asks GIVE_UP times in total and then stops: the initial claim
        attempt plus GIVE_UP-1 re-tests, each one backoff apart.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        # Enough polls for one more re-test than the limit allows, so an
        # off-by-one in the branch shows up as an extra acquire rather than as
        # a test that simply ran out of polls.
        polls = LIFECYCLE_REFUSAL_BACKOFF_POLLS * (LIFECYCLE_REFUSAL_GIVE_UP + 1) + 4
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * polls + [MERGED_PR],
            issue=923,
            # The same owner, every time: the continuous hold the permanent
            # give-up is meant to describe.
            ownership_owner=("pr-steward", "steward"),
        )
        acquires = [o for o in ops if o.op == "acquire"]
        assert len(acquires) == LIFECYCLE_REFUSAL_GIVE_UP, (
            f"the give-up branch did not fire: {len(acquires)} acquires over "
            f"{polls} polls, expected exactly {LIFECYCLE_REFUSAL_GIVE_UP}"
        )

    def test_a_successful_reacquire_ends_the_refusal_streak(self) -> None:
        """LIFECYCLE_REFUSAL_GIVE_UP counts ONE continuous hold, not a lifetime
        tally.

        The streak state survived a successful re-acquire, so a fixed-identity
        actor — a steward, a sweeper — refusing this loop once per episode
        across three SEPARATE episodes, each interrupted by a genuine recovery,
        tripped the permanent give-up that is meant to describe a single
        unbroken hold. Holding the entity ourselves is proof the run ended.

        Driven directly rather than through the workflow: three full backoff
        windows is 60+ polls of fixture, and the defect is arithmetic on these
        four fields, which is what this asserts.
        """
        w = _bare_loop()
        steward = OwnershipResult(
            verdict="owned-by-other", owner_type="pr-steward", owner_id="steward",
            epoch=77, state="active", healthy=True, accepted=True,
        )

        w._refuse_claim(steward)
        assert w._refusals_observed == 1
        # Same owner, no recovery in between: this is the continuous hold the
        # give-up exists for, so it accumulates.
        w._refuse_claim(steward)
        assert w._refusals_observed == 2

        # A genuine recovery: the backoff expired, the owner had been
        # force-released, and this loop took the entity.
        w._forget_refusal()
        assert w._refusals_observed == 0
        assert w._claim_refused is False
        assert w._claim_refused_until_poll == 0

        # The SAME owner refuses again in a later episode. The streak restarts:
        # two plus one is not three when a recovery sits between them.
        w._refuse_claim(steward)
        assert w._refusals_observed == 1, (
            "the streak survived a recovery — separate episodes accumulate into "
            "the permanent give-up"
        )

    def test_a_different_owner_restarts_the_refusal_streak(self) -> None:
        """Three refusals from three different owners is a busy entity, not a
        settled one. Only one actor holding it across the whole window is the
        case the permanent give-up describes."""
        w = _bare_loop()

        def refusal(owner_id: str) -> OwnershipResult:
            return OwnershipResult(
                verdict="owned-by-other", owner_type="shepherd", owner_id=owner_id,
                epoch=1, state="active", healthy=True, accepted=True,
            )

        w._refuse_claim(refusal("cron-a"))
        w._refuse_claim(refusal("cron-a"))
        assert w._refusals_observed == 2
        w._refuse_claim(refusal("cron-b"))
        assert w._refusals_observed == 1

    async def test_recovery_between_episodes_does_not_accumulate_toward_give_up(
        self, env
    ):
        """The reset must happen AT THE CALL SITE, not merely be available.

        The streak-arithmetic tests above drive `_forget_refusal` directly, so
        they stay green with the call removed — a guard that can only pass by
        not running. This one goes through the workflow: a fixed-identity
        actor refuses one progress write per episode, and each backoff expires
        into a genuine re-acquire.

        LIFECYCLE_REFUSAL_GIVE_UP episodes of that is a loop that recovered
        every single time, which is the opposite of the one continuous hold
        the permanent give-up describes. Without the reset the counter reaches
        the limit, the refusal becomes permanent, and the loop is not the owner
        when the PR merges.
        """
        heads = ["a", "b", "c", "d"]
        def at(i: int) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=heads[i] * 40,
            )

        # One episode per head move, each a full backoff window long.
        window = LIFECYCLE_REFUSAL_BACKOFF_POLLS + 4
        states: list[PRState] = []
        for i in range(LIFECYCLE_REFUSAL_GIVE_UP + 1):
            states += [at(i)] * window
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*states, MERGED_PR],
            issue=920,
            ownership_refuses_progress_always=True,
        )
        assert ops[-1].op == "terminal", (
            "separate recovered episodes accumulated into the permanent "
            f"give-up: {[o.op for o in ops][-8:]}"
        )

    async def test_a_landed_terminal_releases_the_claim(self, env):
        """The happy half of the guard: the write landed, so the loop lets go.

        Asserted through the query rather than through the ops list, because
        the ops list shows that a terminal was ATTEMPTED — which is equally
        true when the loop keeps a claim it should have dropped.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        claim, ops = await self._run_ownership_loop_with_claim(
            env, pr_states=[open_pr, open_pr, MERGED_PR], issue=921
        )
        assert ops[-1].op == "terminal"
        assert claim.entity_id == "", f"the claim was kept on a landed write: {claim}"
        # The epoch goes with the claim. It is a fencing generation for a row
        # this loop no longer holds, and the query exposes it, so a stale
        # nonzero epoch beside an empty entity_id is two fields disagreeing.
        assert claim.epoch == 0, f"a stale epoch survived the release: {claim}"
        assert claim.last_op == "terminal"
        assert claim.last_op_landed is True
        assert claim.abandoned is False

    async def test_a_failed_terminal_keeps_the_claim_and_says_so(self, env):
        """The half that had no reader at all.

        A terminal write that does not land must NOT clear the claim: clearing
        it records that this loop let go of a row the store still shows as
        active — the zero-owner state, produced by the cleanup meant to prevent
        it. The code did the right thing and carried a comment admitting no
        test could turn it red, because the workflow returns on the next line
        and the field is never read again.

        Deleting the `landed` guard in `_finish_claim` turns this red.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        claim, ops = await self._run_ownership_loop_with_claim(
            env,
            pr_states=[open_pr, open_pr, MERGED_PR],
            issue=922,
            ownership_terminal_fails=True,
        )
        assert ops[-1].op == "terminal"
        assert claim.entity_id == f"{MERGED_PR.repo}#{MERGED_PR.number}", (
            f"the claim was dropped on a write that did not land: {claim}"
        )
        assert claim.last_op == "terminal"
        assert claim.last_op_landed is False
        assert claim.abandoned is True

    async def test_a_retry_that_lands_clears_the_abandonment(self, env):
        """abandoned reflects the LAST write, not "ever failed".

        The in-loop terminal fires on a MERGED poll and can fail; the cleanup
        in the finally then issues its own relinquishing write, which may land.
        A sticky flag would report abandoned=True beside entity_id="" and
        last_op_landed=True — three fields disagreeing about one fact, in the
        query introduced to make that fact checkable.

        The fixture fails the terminal ONCE: the in-loop write is refused, the
        watch ends on a merged PR, and the finally's retry succeeds.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        claim, ops = await self._run_ownership_loop_with_claim(
            env,
            pr_states=[open_pr, open_pr, MERGED_PR],
            issue=924,
            ownership_terminal_fails_once=True,
        )
        assert [o.op for o in ops].count("terminal") >= 2, (
            f"the retry never happened: {[o.op for o in ops]}"
        )
        assert claim.last_op_landed is True
        assert claim.entity_id == ""
        assert claim.abandoned is False, (
            f"a landed retry still reports the claim abandoned: {claim}"
        )

    async def test_a_retry_that_lands_emits_no_abandonment_metric(self, env, caplog):
        """The counter counts ABANDONED ENTITIES, not failed attempts.

        The in-loop terminal fires on a MERGED poll and can fail; the cleanup
        in the finally retries the same write and may land. Emitting the
        stable-prefixed line per failed call would record an abandonment for an
        entity that was then released — a false positive in the soak, on the
        one signal the rollout's alerting is built from — and two lines for an
        entity genuinely abandoned.

        The query already reports this correctly; nothing asserted on the log,
        which is why the metric could disagree with it.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        claim, ops, lines = await self._run_ownership_loop_with_logs(
            env,
            pr_states=[open_pr, open_pr, MERGED_PR],
            issue=925,
            caplog=caplog,
            ownership_terminal_fails_once=True,
        )
        assert [o.op for o in ops].count("terminal") >= 2, [o.op for o in ops]
        assert claim.abandoned is False
        emitted = [ln for ln in lines if "LIFECYCLE-CLAIM-ABANDONED" in ln]
        assert emitted == [], (
            f"the metric fired for a claim the retry released: {emitted}"
        )

    async def test_a_genuinely_abandoned_claim_is_counted_exactly_once(
        self, env, caplog
    ):
        """And the other direction: it must still fire, once, when the claim
        really is abandoned.

        Both writes fail — the in-loop terminal and the cleanup's retry — so
        the store still shows the row active with nobody claiming it. One line,
        not two: an entity counted twice is as wrong as one counted zero times,
        and the retry is what makes two the easy mistake.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        claim, _ops, lines = await self._run_ownership_loop_with_logs(
            env,
            pr_states=[open_pr, open_pr, MERGED_PR],
            issue=926,
            caplog=caplog,
            ownership_terminal_fails=True,
        )
        assert claim.abandoned is True
        emitted = [ln for ln in lines if "LIFECYCLE-CLAIM-ABANDONED" in ln]
        assert len(emitted) == 1, (
            f"expected exactly one abandonment line, got {len(emitted)}: {emitted}"
        )
        # The entity has to be in it, or the counter says something was
        # abandoned without saying what.
        assert f"{MERGED_PR.repo}#{MERGED_PR.number}" in emitted[0], emitted[0]

    async def test_an_unanswering_store_is_retried_on_the_heartbeat_not_every_poll(
        self, env
    ):
        """The unclaimed back-off is a DECAY, and both halves of that need cover.

        Every ownership test drives at most four tracked polls against a limit
        of six, so neither half was reachable: reverting the decay to the
        previous permanent give-up stayed green, and deleting the gate stayed
        green too. Twelve polls separates all three behaviours.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * (2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT) + [MERGED_PR],
            issue=916,
            ownership_unavailable=True,
        )
        acquires = [o for o in ops if o.op == "acquire"]
        # Throttled: fewer than one per poll.
        assert len(acquires) < 2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT, (
            f"the gate never engaged: {len(acquires)} acquires"
        )
        # But NOT a permanent give-up: asking resumes on heartbeat boundaries
        # after the limit, which is the whole difference from the behaviour
        # this replaced.
        assert len(acquires) > LIFECYCLE_UNKNOWN_WRITE_LIMIT, (
            f"the loop gave up permanently at the limit: {len(acquires)} acquires"
        )

    async def test_a_failing_progress_write_is_throttled_too(self, env):
        """The commit that made the progress branch fall through claimed it
        bounded the retries. It did not.

        `LIFECYCLE_UNKNOWN_WRITE_LIMIT` was read and written only inside the
        unclaimed branch, so a claimed loop whose /progress 500s from poll two
        onward paid one activity per poll for the rest of the watch — the exact
        history cost the constant exists to refuse, arriving by the path that
        falling through created.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40)] + [_pr("b" * 40)] * (2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT) + [MERGED_PR],
            issue=917,
            ownership_progress_fails=True,
        )
        progress = [o for o in ops if o.op == "progress"]
        assert progress, f"the progress path was never reached: {[o.op for o in ops]}"
        assert len(progress) < 2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT, (
            f"the progress write was never throttled: {len(progress)}"
        )
        # And the heartbeat still runs while progress is throttled — the
        # liveness fix this back-off sits on top of must survive it.
        first = [o.op for o in ops].index("progress")
        assert "acquire" in [o.op for o in ops][first:], [o.op for o in ops]

    async def test_a_body_less_2xx_on_progress_is_a_landed_write(self, env):
        """A body-less 2xx on /progress is a write that LANDED, and the branch
        had no arm for it, so a 204 landed on `_unknown_progress += 1`.

        This test was a false guard for two rounds. The arm it covers read
        `verdict == WROTE_NO_RECORD`, and `answer_from` never answers that for
        /progress: RELINQUISHING_PATH_SUFFIXES is closed on ("/release",
        "/terminal") because /progress leaves the record active and owned by
        the caller. The arm was unreachable and the defect below was still
        live — the test passed only because the fake hand-built that verdict
        for whatever op it was handed. The fake now runs the real
        classification over the real route, which is what makes the shape here
        the one the transport can actually produce: `accepted` True with
        verdict UNKNOWN. Both halves of the predicate are load-bearing and each
        is killed by its own mutation.

        The write succeeded server-side while `_owned_head_sha` never advanced,
        so the identical evidence was re-sent for the rest of the watch. That
        refreshes `last_progress_at` forever for a head that stopped moving, so
        the stuck bound can NEVER fire — the one property the liveness/progress
        split exists to provide. Throttling to the heartbeat cadence does not
        save it: a refresh every two hours clears a stuck bound as well as one
        every thirty seconds. It also counted a successful write as an
        unanswered one, the opposite of what the gate is for.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40)] + [_pr("b" * 40)] * (2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT) + [MERGED_PR],
            issue=918,
            ownership_body_less="progress",
        )
        progress = [o for o in ops if o.op == "progress"]
        assert len(progress) == 1, (
            "a landed progress write was re-sent for a head that never moved "
            f"again: {[(o.op, o.version[:8]) for o in ops]}"
        )
        # And the shape the fake produced is the one the transport produces —
        # not the verdict the arm used to read. If RELINQUISHING_PATH_SUFFIXES
        # ever grows /progress this assertion fails and the arm above has to be
        # re-derived rather than silently going dead again.
        landed = answer_from(
            204, {}, Owner(type="devloop-workflow", id="w"),
            path=_PATHS["progress"], body_empty=True,
        )
        assert landed.accepted is True and landed.verdict == "unknown", landed

    async def test_a_body_less_2xx_on_acquire_is_not_a_claim(self, env):
        """A body-less acquire is not a claim.

        Nothing is known about who owns the entity, and it must count toward
        the back-off rather than silently taking no branch at all — which is
        what this pins, and which no fake produced before.

        It still does not pin the choice of predicate — the else arm increments
        the same counter, so the two remain behaviourally identical and no
        assertion here can separate them. What changed is that the predicate is
        now a REACHABLE one: the arm read `verdict == WROTE_NO_RECORD`, which
        `answer_from` reserves for /release and /terminal, so it was dead code
        that this test could not have detected. The reachability is asserted
        directly below, against the real route.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * (2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT) + [MERGED_PR],
            issue=919,
            ownership_body_less="acquire",
        )
        # No claim was recorded, so nothing but acquires was ever attempted...
        assert all(o.op == "acquire" for o in ops), [o.op for o in ops]
        # ...and it counted toward the back-off rather than being ignored.
        assert len(ops) < 2 * LIFECYCLE_UNKNOWN_WRITE_LIMIT, (
            f"a body-less acquire was never counted: {len(ops)}"
        )
        assert len(ops) > LIFECYCLE_UNKNOWN_WRITE_LIMIT, len(ops)
        # The arm's predicate is reachable for this route, which is the thing
        # the previous version of this test could not see.
        landed = answer_from(
            204, {}, Owner(type="devloop-workflow", id="w"),
            path=_PATHS["acquire"], body_empty=True,
        )
        assert landed.accepted is True and landed.verdict == "unknown", landed

    async def test_a_failing_heartbeat_is_reported_and_eventually_drops_the_claim(self, env):
        """The heartbeat was the one ownership write whose failure was neither
        logged, nor counted, nor tested.

        The claim path has four arms and a counter and the progress path now has
        four arms and a counter; this block had two, and UNKNOWN, UNOWNED,
        WROTE_NO_RECORD and a `None` result all fell off the end in silence.
        It is where silence costs most: once the head stops moving the heartbeat
        is the ONLY liveness write a claimed loop makes, so an /acquire that
        503s stops refreshing `last_seen_at` with no signal at all, and the
        reconciler force-releases the row at the 10h bound while the workflow is
        alive and polling.

        No existing fixture could reach it — `ownership_unavailable` fails the
        claim so the loop never gets here, `ownership_progress_fails` leaves
        acquire healthy, and `ownership_lost_after` covers only the
        OWNED_BY_OTHER arm. Deleting the whole block left the suite green.

        What the loop does after the limit is give up the CLAIM, not the
        heartbeat: skipping the write whose absence is the problem cannot help,
        and after this many failures what is wrong is the belief. The row will
        be taken at the bound whatever this loop thinks.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        # The claim lands on poll 1 (head "a"), the head moves once so progress
        # succeeds, and from then on only the heartbeat is attempted — and only
        # the heartbeat fails.
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=(
                [_pr("a" * 40), _pr("b" * 40)]
                + [_pr("b" * 40)]
                * (LIFECYCLE_HEARTBEAT_EVERY_POLLS * (LIFECYCLE_UNKNOWN_WRITE_LIMIT + 4))
                + [MERGED_PR]
            ),
            issue=920,
            ownership_unavailable_op="acquire",
        )
        kinds = [o.op for o in ops]
        # The claim was dropped, so the loop went back to the unclaimed path and
        # tried to acquire again — which is only reachable through the give-up.
        first_progress = kinds.index("progress")
        later_acquires = [k for k in kinds[first_progress:] if k == "acquire"]
        assert len(later_acquires) > LIFECYCLE_UNKNOWN_WRITE_LIMIT, (
            f"the heartbeat never gave up a claim it could not refresh: {kinds}"
        )
        # And it never terminalised a PR whose ownership it had given up.
        assert "terminal" not in kinds[first_progress:], kinds

    async def test_an_unhealthy_record_naming_this_loop_is_not_a_lost_claim(self, env):
        """`OWNED_BY_OTHER` can name US, and treating that as a competitor set
        the one permanent flag on the path.

        `verdict_for` returns OWNED_BY_OTHER for an `active` record whose owner
        IS the caller whenever `healthy` is False:

            if asking is not None and own.owner == asking and own.healthy:
                return OWNED_BY_ME
            return OWNED_BY_OTHER

        and both `_lose_claim` callers sit on the CLAIMED path, which is exactly
        where the owner named back is us. The log then read "lost … to
        devloop-workflow/<this workflow_id>", and `_claim_refused = True` ended
        every ownership call for the remaining watch INCLUDING the heartbeat —
        the write whose absence made the row unhealthy. One unhealthy read of
        our own row permanently stopped the write that would have restored it.

        The case does not depend on how mctl-api defines `healthy`: after a
        ~10h gap the row is dead and the first call that reaches the store
        returns our own record unhealthy.

        What must happen instead is the give-up the heartbeat already
        implements — drop the claim, do NOT refuse it — so the loop returns to
        the unclaimed path and keeps trying under its own gate.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=(
                [_pr("a" * 40)]
                + [_pr("b" * 40)]
                * (LIFECYCLE_HEARTBEAT_EVERY_POLLS * (LIFECYCLE_UNKNOWN_WRITE_LIMIT + 4))
                + [MERGED_PR]
            ),
            issue=921,
            ownership_self_unhealthy_after=1,
        )
        kinds = [o.op for o in ops]
        # Nobody else ever claimed this PR, so the loop must not have stood
        # down permanently. With _claim_refused set, everything after the first
        # unhealthy read is a single terminal at the end.
        assert len(kinds) > LIFECYCLE_UNKNOWN_WRITE_LIMIT + 2, (
            f"an unhealthy record naming this loop was read as a lost claim: {kinds}"
        )
        # And it never adopted a competitor's epoch, because there is none: the
        # record is ours, so the writes keep going out under the claim's epoch
        # or under none at all — never under somebody else's.
        assert all(o.epoch in (0, 1) for o in ops), [(o.op, o.epoch) for o in ops]

    async def test_the_heartbeat_gives_up_inside_the_liveness_bound(self, env):
        """The give-up threshold counts HEARTBEATS, not polls.

        `_unknown_heartbeats` advances inside the
        `% LIFECYCLE_HEARTBEAT_EVERY_POLLS` block, so reusing
        LIFECYCLE_UNKNOWN_WRITE_LIMIT (six, sized for once-per-poll counters)
        made it six heartbeats — 24 polls, about twelve hours, past the 10h
        liveness bound the correction exists to arrive before. The reconciler
        force-releases at the bound and the loop went on believing it owned the
        row for another two hours.

        Pinned as a count of heartbeats rather than as a constant comparison,
        so raising the constant back to six fails here rather than silently
        restoring the twelve-hour window.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40), _pr("b" * 40)] + [_pr("b" * 40)] * 40 + [MERGED_PR],
            issue=922,
            ownership_unavailable_op="acquire",
        )
        kinds = [o.op for o in ops]
        first_progress = kinds.index("progress")
        # Heartbeats and re-claims are both `acquire`, so the op name cannot
        # separate them — the EPOCH can. A heartbeat goes out under the claim's
        # epoch; the give-up clears it, so every acquire after it carries 0.
        under_claim = 0
        for op in ops[first_progress + 1:]:
            if op.epoch == 0:
                break
            under_claim += 1
        assert under_claim == LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT, (
            "the heartbeat gave up after the wrong number of failures: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )
        # And the threshold has to be inside the bound it exists to beat:
        # 10h, derived in ADR-010 as 2 x the reconciler cadence.
        held_without_liveness = (
            LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT
            * LIFECYCLE_HEARTBEAT_EVERY_POLLS
            * dev_loop.MERGE_POLL_INTERVAL
        )
        assert held_without_liveness < timedelta(hours=10), held_without_liveness

    async def test_a_heartbeat_the_store_accepted_is_not_a_missed_heartbeat(self, env):
        """The heartbeat was the only one of the three write paths with no
        `accepted` arm, so a liveness write mctl-api TOOK was counted as one
        that did not land.

        Three shapes reach it, all with `accepted` True: a body-less 2xx on
        /ownership/acquire (the exact pair the claim and progress arms were
        rewritten to read — the heartbeat IS an acquire and got neither), our
        own record read back unhealthy, and a 2xx carrying a state this image
        does not recognise. In all three `last_seen_at` was refreshed and the
        warning said the opposite.

        Three of them then dropped a claim the loop still held, after which it
        writes no progress, writes no terminal when the PR merges, and the
        finally releases nothing — the zero-owner state this epic exists to
        remove.

        Pinned on the EPOCH, which is what the give-up clears: the sibling test
        uses the same instrument in the other direction.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        # ownership_body_less is op-scoped, so the claiming acquire answers
        # body-less too and no claim lands. Drive it through the record-naming-
        # us shape instead, which is the one that reaches a CLAIMED loop.
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40)] + [_pr("b" * 40)] * 40 + [MERGED_PR],
            issue=923,
            ownership_self_unhealthy_after=1,
        )
        after_claim = [o for o in ops[1:] if o.op != "terminal"]
        assert after_claim, [o.op for o in ops]
        assert all(o.epoch != 0 for o in after_claim), (
            "a heartbeat the store accepted dropped a claim the loop held: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )

    async def test_a_landed_progress_write_is_also_this_polls_heartbeat(self, env):
        """`_unknown_heartbeats` is read as a count of CONSECUTIVE missed
        heartbeats, and a landed progress write did not reset it.

        Both landed progress arms `return`, which skips the heartbeat block on
        that poll, so the counter neither advanced nor decayed across a write
        that refreshed `last_seen_at` server-side — which the line above it
        says it does, and ADR-010 §3 agrees (`last_seen_at` is refreshed by ANY
        tick).

        The failure is the actively-working loop this PR is built for:
        /ownership/acquire answering 503 while /ownership/progress stays
        healthy — the mirror of the case the give-up was added for. Every
        progress write lands, the heartbeat fails on every fourth poll, and the
        claim is dropped on the premise that liveness stopped, which its own
        landed writes disprove. The give-up then clears `_owned_head_sha`, so
        the progress writes stop too: the one path that was working is silenced
        and only then does the row genuinely go stale.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        # The head must REPEAT on the heartbeat polls and move on the others.
        # A head that moves on every poll makes the progress branch return
        # before the heartbeat block is ever reached, so the counter never
        # advances and the test passes with or without the fix — which is
        # exactly how the first version of this test was a false guard.
        heads = []
        for i in range(1, 25):
            if i % LIFECYCLE_HEARTBEAT_EVERY_POLLS == 0 and heads:
                heads.append(heads[-1])
            else:
                heads.append(_pr(chr(ord("a") + i) * 40))
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*heads, MERGED_PR],
            issue=924,
            ownership_unavailable_op="acquire",
        )
        progress = [o for o in ops if o.op == "progress"]
        assert len(progress) > LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT + 2, (
            f"the progress path stopped: {[(o.op, o.epoch) for o in ops]}"
        )
        # Every op AFTER the claim, not just the progress writes: the give-up
        # clears the epoch, so an op carrying 0 is the claim having been
        # dropped. Asserting only on the progress ops cannot see it, because
        # the twelve that landed BEFORE the give-up already satisfy the count
        # above — which is how the first version of this assertion passed under
        # its own mutation.
        assert all(o.epoch != 0 for o in ops[1:]), (
            "a claim was dropped although its own progress writes were landing: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )

    async def test_the_unclaimed_path_also_refuses_to_lose_to_itself(self, env):
        """The second call site of the guard, and the one the give-up lands on.

        After the heartbeat give-up the loop returns to the UNCLAIMED path —
        deliberately, since the give-up does not set `_claim_refused` — while
        the store is still returning our own active row with `healthy` False,
        which is why it gave up. Without the guard there, that answer sets
        `_claim_refused = True` and the loop stops making ownership calls of
        any kind for the remaining thirteen days, having refused a claim nobody
        else ever held.

        Every other test passes `ownership_self_unhealthy_after=1`, so `ops[0]`
        — the claiming acquire — is always a normal answer and this site is
        never exercised. `0` makes the very first call self-naming.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * 20 + [MERGED_PR],
            issue=925,
            ownership_self_unhealthy_after=0,
        )
        # _claim_refused would stop every ownership call after the first.
        assert len([o for o in ops if o.op == "acquire"]) > 1, (
            "a record naming this loop refused its own claim permanently: "
            f"{[o.op for o in ops]}"
        )

    async def test_a_competitor_without_an_id_does_not_read_as_our_own_record(self, env):
        """`_lost_to_someone_else` cannot carry the owner question alone.

        `Ownership.from_payload` requires `phase`, `owner.type`, `state` and
        `healthy` — but NOT `owner.id`. So a 2xx carrying
        `owner: {"type": "pr-steward"}` with `state: "active"` parses, answers
        OWNED_BY_OTHER, and is declined as a loss by the `bool(result.owner_id)`
        guard, which exists for the `lost … to /` case and is right to be
        there. Without an owner-TYPE conjunct such a record landed on the arm
        whose comment says "our OWN record read back unhealthy", which keeps
        the claim and advances the head — against a row a real competitor
        holds.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        heads = [_pr(f"{i:040d}") for i in range(1, 25)]
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*heads, MERGED_PR],
            issue=935,
            ownership_owner=("pr-steward", ""),
            ownership_owner_after=1,
        )
        # The HEARTBEAT must not read it as our own refresh either. That arm
        # had the same hole one branch over, where it is worse: `accepted` is
        # True, so the loop reset `_unknown_heartbeats` on a COMPETITOR's
        # record and kept the claim alive indefinitely against a row it does
        # not hold — the give-up could never fire. Observable as the claim
        # eventually being dropped, which only happens if the heartbeat counts
        # these answers.
        assert any(o.epoch == 0 for o in ops[1:]), (
            "a competitor with no id was read as our own heartbeat, so the "
            f"claim was never given up: {[(o.op, o.epoch) for o in ops]}"
        )

        progress = [o for o in ops if o.op == "progress"]
        # The head must NOT have been advanced on every poll as though the
        # record were ours: an unowned-by-us answer falls through, so the
        # back-off gate closes and the writes are throttled.
        ceiling = (
            LIFECYCLE_UNKNOWN_WRITE_LIMIT
            + len(heads) // LIFECYCLE_HEARTBEAT_EVERY_POLLS
            + 2
        )
        assert len(progress) <= ceiling, (
            "a competitor with no id was treated as our own record: "
            f"{len(progress)} progress writes of {len(heads)} polls"
        )

    async def test_a_refusal_naming_nobody_does_not_refuse_the_claim(self, env):
        """`_lose_claim` compared ids, and a 409 whose body is not a record
        answers OWNED_BY_OTHER with `owner_id=""`.

        `"" != workflow_id`, so that reached `_lose_claim`, logged `lost … to
        /`, and set the one PERMANENT flag on the path naming nobody — from a
        refused write that may well have been refused because of this loop's
        own stale belief. `answer_from` produces exactly this shape from its
        `record_of(payload) is None` branch on a 409.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[open_pr] * 20 + [MERGED_PR],
            issue=926,
            ownership_owner=("", ""),
        )
        assert len([o for o in ops if o.op == "acquire"]) > 1, (
            "a refusal naming nobody refused the claim permanently: "
            f"{[o.op for o in ops]}"
        )

    async def test_a_state_this_image_cannot_read_still_drops_the_claim(self, env):
        """The one `accepted` shape that must COUNT rather than reset.

        mctl-api adds a holding state and hands the row to another actor in it.
        `verdict_for` classifies against two CLOSED sets and answers UNKNOWN
        rather than guessing, because this container lags mctl-api by a
        release; `accepted` is True because a record came back. An arm that
        zeroed the counter on every such heartbeat made the give-up
        UNFIREABLE — the loop would hold its claim indefinitely, and invisibly,
        against a row somebody else owns.

        Liveness is not the question here: the write landed. What is wrong
        after this many of them is the BELIEF, and uncertainty resolves toward
        dropping the claim — the same direction `verdict_for` itself takes.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40)] + [_pr("b" * 40)] * 40 + [MERGED_PR],
            issue=927,
            ownership_unknown_state="quiescing",
        )
        # The claim was dropped, which is only reachable through the give-up:
        # every op after it carries epoch 0.
        assert any(o.epoch == 0 for o in ops[1:]), (
            "a heartbeat in an unreadable state never dropped the claim: "
            f"{[(o.op, o.epoch, o.version[:2]) for o in ops]}"
        )

    async def test_our_own_unhealthy_record_is_still_a_landed_progress_write(self, env):
        """The progress branch matched none of its guards on the shape the
        heartbeat has enumerated since the accepted arm was added.

        `verdict_for` answers OWNED_BY_OTHER for an active row whose owner IS
        the caller whenever `healthy` is False; `_lost_to_someone_else`
        declines to call that a loss; and `accepted` is True because a 2xx
        carried a record. The heartbeat logs it, resets and keeps the claim.
        The progress branch fell to `_unknown_progress += 1`, so it counted a
        write mctl-api TOOK, never advanced the head — re-sending the identical
        evidence for the rest of the watch, every send landing, so
        last_progress_at was refreshed forever for a head that stopped moving
        and the stuck bound could never fire — and said nothing.

        The fixture already produced this: `ownership_self_unhealthy_after` is
        not op-scoped, so the sibling tests ran the defect on every poll while
        asserting only on `epoch`, which the heartbeat keeps alive. This
        asserts on the throttle instead, which is what the counter drives.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        # A head that moves on every poll, so every poll SHOULD produce a
        # progress write. Under the defect `_unknown_progress` reaches
        # LIFECYCLE_UNKNOWN_WRITE_LIMIT and `_backed_off` throttles the path to
        # the heartbeat cadence, so most of them never happen.
        heads = [_pr(chr(ord("a") + i) * 40) for i in range(1, 25)]
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*heads, MERGED_PR],
            issue=933,
            ownership_self_unhealthy_after=1,
        )
        progress = [o for o in ops if o.op == "progress"]
        # Nearly every poll, not merely more than the limit: `_backed_off`
        # still lets one through on each heartbeat boundary, so the throttled
        # count is ~LIMIT + polls/HEARTBEAT_EVERY — which a threshold just
        # above the limit does not separate from the healthy one. That is how
        # the first version of this assertion survived its own mutation.
        assert len(progress) >= len(heads) - 2, (
            "landed progress writes were counted as failures and throttled: "
            f"{len(progress)} of {len(heads)} polls — {[o.op for o in ops]}"
        )
        # And the head really advanced each time, rather than the same
        # evidence being re-sent.
        versions = [o.version for o in progress]
        assert len(set(versions)) == len(versions), (
            f"the same head was re-sent: {[v[:2] for v in versions]}"
        )

    async def test_an_unreadable_state_on_progress_backs_off_without_dropping_the_claim(self, env):
        """A progress write that comes back in a state this image cannot read
        must not advance the head, must back off, and must NOT decide on its
        own that the claim is gone.

        `verdict_for` classifies against two CLOSED sets and answers UNKNOWN
        rather than guessing, because this container lags mctl-api by a
        release. The head therefore must not advance — the row may be held by
        somebody else in that state, so the evidence has to be re-sent rather
        than treated as recorded — and `_unknown_progress` has to count it, or
        the re-send happens once per poll forever.

        What it must NOT do is drive the give-up. An earlier version
        incremented `_unknown_heartbeats` here and returned, which inverted the
        constant: that counter is documented as three HEARTBEATS, about six
        hours and inside the 10h liveness bound, and this arm runs once per
        POLL — so the limit was reached in three polls, about ninety minutes,
        and the claim was dropped four times sooner than the bound it precedes.
        (Found by agy, not by this suite.)

        This test therefore pins the fall-through, not the arm: the arm is now
        a log line, and deleting it leaves this green. What it cannot be
        deleted from is the body-less arm below, which must keep requiring an
        empty state or an unreadable record advances the head after all.

        Falling through keeps the arithmetic honest, and it also gives the
        right answer here: /acquire still says the row is ours, so the claim
        stands. The case where the row really has moved is covered by
        test_a_state_this_image_cannot_read_still_drops_the_claim, where the
        heartbeat's own acquire answers the same way and counts at the
        heartbeat cadence.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        # A head that moves on every poll, so every poll would issue a progress
        # write if nothing throttled it.
        heads = [_pr(f"{i:040d}") for i in range(1, 41)]
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*heads, MERGED_PR],
            issue=931,
            ownership_unknown_state="quiescing",
            ownership_unknown_state_op="progress",
        )
        progress = [o for o in ops if o.op == "progress"]
        assert progress, [o.op for o in ops]
        # Throttled by the SHARED fall-through at the end of the block, not by
        # anything this arm does: `_backed_off` closes the gate once
        # `_unknown_progress` passes the limit.
        ceiling = (
            LIFECYCLE_UNKNOWN_WRITE_LIMIT
            + len(heads) // LIFECYCLE_HEARTBEAT_EVERY_POLLS
            + 2
        )
        assert len(progress) <= ceiling, (
            "an unreadable state on progress was re-sent every poll: "
            f"{len(progress)} of {len(heads)} polls, ceiling {ceiling}"
        )
        # The head never advanced, so the evidence really is being re-sent
        # rather than treated as recorded: every progress write carries the
        # head of its own poll, and none of them is repeated.
        assert len({o.version for o in progress}) == len(progress), (
            f"the same head was re-sent: {[o.version[-3:] for o in progress]}"
        )
        # And the claim stands, because /acquire still says the row is ours.
        assert all(o.epoch != 0 for o in ops[1:]), (
            "the progress arm dropped a claim /acquire was still confirming: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )

    async def test_a_body_less_progress_write_still_keeps_the_claim(self, env):
        """The other side of the same conjunct, on the progress path.

        An EMPTY state is the body-less 2xx: accepted, no record, nothing
        suggesting the row moved. The head must advance and the claim must
        stand — otherwise a store answering 204 to every progress write, which
        is legal, drops a healthy claim.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        heads = []
        for i in range(1, 30):
            if i % LIFECYCLE_HEARTBEAT_EVERY_POLLS == 0 and heads:
                heads.append(heads[-1])
            else:
                heads.append(_pr(chr(ord("a") + i) * 40))
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*heads, MERGED_PR],
            issue=932,
            ownership_unknown_state="",
            ownership_unknown_state_op="progress",
        )
        assert all(o.epoch != 0 for o in ops[1:]), (
            "a body-less progress write dropped a claim nothing said had moved: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )

    async def test_a_body_less_heartbeat_keeps_the_claim(self, env):
        """The other side of the `result.state` conjunct.

        A body-less 2xx on the heartbeat is accepted with verdict UNKNOWN and
        NO record, so nothing suggests the row moved: `last_seen_at` was
        refreshed and the claim must stand. Only a record whose STATE this
        image cannot classify is a reason to stop believing, because only that
        one says somebody may hold the row in a state we cannot read.

        Without the conjunct both collapse into "count it", and a store
        answering 204 to every heartbeat — legal, and what a body-less 2xx IS —
        drops a healthy claim every six hours.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40)] + [_pr("b" * 40)] * 40 + [MERGED_PR],
            issue=930,
            ownership_unknown_state="",
        )
        assert all(o.epoch != 0 for o in ops[1:]), (
            "a body-less heartbeat dropped a claim nothing said had moved: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )

    async def test_an_unowned_heartbeat_drops_the_claim_rather_than_keeping_it(self, env):
        """The UNOWNED arm's POSITION is load-bearing and nothing tested it.

        It must sit above the `accepted` arm, because a released record arrives
        in a 2xx with `accepted=True`. Below it, an UNOWNED heartbeat resets the
        counter and returns, so the loop keeps a claim on a row the store says
        is free — forever, with no re-acquire, and a `finally` writing against a
        claim it does not hold.

        The only `unowned` fixture was gated on `req.op == "progress"`, so no
        test had ever produced an unowned ACQUIRE, which is what a heartbeat is.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40)] + [_pr("b" * 40)] * 20 + [MERGED_PR],
            issue=928,
            ownership_unowned_op="acquire",
        )
        # The claiming acquire is normal; from the first heartbeat on the row
        # reads as released, and the claim must not survive it.
        assert any(o.epoch == 0 for o in ops[1:]), (
            "an unowned heartbeat kept a claim on a row the store says is free: "
            f"{[(o.op, o.epoch) for o in ops]}"
        )

    async def test_a_body_less_progress_write_is_also_this_polls_heartbeat(self, env):
        """The second landed-progress arm, which had the same fix and no test.

        `ownership_unavailable_op` is checked before `ownership_body_less` in
        the fake, so the two compose: every acquire after the claim fails while
        every progress write lands with a body-less 2xx. Without the reset the
        heartbeat counter climbs across writes that refreshed `last_seen_at`
        and the claim is dropped — the behaviour this commit exists to remove,
        reached through the arm that had no cover.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        heads = []
        for i in range(1, 25):
            if i % LIFECYCLE_HEARTBEAT_EVERY_POLLS == 0 and heads:
                heads.append(heads[-1])
            else:
                heads.append(_pr(chr(ord("a") + i) * 40))
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*heads, MERGED_PR],
            issue=929,
            ownership_unavailable_op="acquire",
            ownership_body_less="progress",
        )
        progress = [o for o in ops if o.op == "progress"]
        assert len(progress) > LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT + 2, (
            f"the progress path stopped: {[(o.op, o.epoch) for o in ops]}"
        )
        assert all(o.epoch != 0 for o in ops[1:]), (
            "a claim was dropped although its own body-less progress writes "
            f"were landing: {[(o.op, o.epoch) for o in ops]}"
        )

    async def test_progress_is_recorded_only_when_the_head_moves(self, env):
        """A poll that observed nothing new must not write progress.

        The whole reason liveness and progress are separate fields is that an
        owner must not be able to prove usefulness by continuing to breathe.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40), _pr("a" * 40), _pr("b" * 40), MERGED_PR],
            issue=905,
        )
        progress = [o for o in ops if o.op == "progress"]
        assert len(progress) == 1, [o.op for o in ops]
        assert progress[0].version == "b" * 40
        assert "bbbbbbbb" in progress[0].evidence

    async def test_a_failed_progress_write_is_retried_not_dropped(self, env):
        """`is not None` is not "the write succeeded".

        The activity never raises — that is its contract — so a 503 comes back
        as a real result carrying an `unknown` verdict. Advancing the recorded
        head on that drops the progress signal permanently: the next poll sees
        head == recorded and never retries.

        An earlier version of this test never reached the progress path at all
        (its own comment said so), so relaxing the guard to
        `result.verdict != OWNED_BY_OTHER` kept it green — the fix it is named
        for had no regression guard. The claim now succeeds and only `progress`
        fails, which is the shape that actually exercises it.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=(
                [_pr("a" * 40)]
                + [_pr("b" * 40)] * LIFECYCLE_HEARTBEAT_EVERY_POLLS
                + [MERGED_PR]
            ),
            issue=910,
            ownership_progress_fails=True,
        )
        progress = [o for o in ops if o.op == "progress"]
        assert progress, f"the progress path was never reached: {[o.op for o in ops]}"
        # The head moved once and every later poll sees the same head. If the
        # failed write had been treated as success, _owned_head_sha would have
        # advanced and there would be exactly one attempt; the retry is what
        # makes more than one.
        assert len(progress) > 1, (
            f"a failed progress write was not retried: {[(o.op, o.version[:8]) for o in ops]}"
        )
        assert all(o.version == "b" * 40 for o in progress)

    async def test_a_failing_progress_write_does_not_silence_the_heartbeat(self, env):
        """The `return` at the end of the progress branch used to be
        unconditional, and that made the heartbeat unreachable.

        A failed progress write correctly does NOT advance the recorded head,
        so `head != _owned_head_sha` stays true on every later poll and control
        returns from the progress branch every time. The heartbeat `acquire`
        below it therefore never ran again for the rest of the watch: a
        `/progress` answering 412 — the record moved, which is exactly what the
        fencing epoch is for — while `acquire` would still have succeeded
        stopped refreshing `last_seen_at` entirely. The 10h liveness bound then
        expires and the reconciler declares this owner dead and force-releases
        the row, while the workflow is alive, polling and shepherding the PR.

        The retry the sibling test pins is still correct and still happens; the
        claim is that it must not be the ONLY thing that happens.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=(
                [_pr("a" * 40)]
                + [_pr("b" * 40)] * LIFECYCLE_HEARTBEAT_EVERY_POLLS
                + [MERGED_PR]
            ),
            issue=913,
            ownership_progress_fails=True,
        )
        kinds = [o.op for o in ops]
        first_progress = kinds.index("progress")
        later = kinds[first_progress:]
        assert "acquire" in later, (
            f"the heartbeat never ran again after a failing progress write: {kinds}"
        )
        # And the retry the sibling test pins is unaffected.
        assert kinds.count("progress") > 1, kinds

    async def test_progress_against_a_released_row_re_acquires(self, env):
        """UNOWNED is the mirror of the case above.

        A progress write against a row the reconciler already released matched
        neither branch, so the claim was never dropped — and, because of the
        same unconditional return, never re-acquired either. The loop went on
        believing it owned an entity the store says is free, for the rest of
        the watch. Falling through to the heartbeat re-establishes it.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=(
                [_pr("a" * 40)]
                + [_pr("b" * 40)] * LIFECYCLE_HEARTBEAT_EVERY_POLLS
                + [MERGED_PR]
            ),
            issue=914,
            ownership_progress_unowned=True,
        )
        kinds = [o.op for o in ops]
        first_progress = kinds.index("progress")
        assert "acquire" in kinds[first_progress:], (
            f"a released row was never re-acquired: {kinds}"
        )

    async def test_a_released_row_re_acquires_even_while_the_head_keeps_moving(self, env):
        """The dangerous half of the case above, which had no test — and whose
        absence let an arm intercept UNOWNED silently.

        `test_progress_against_a_released_row_re_acquires` lets the head stop
        moving after poll 2, so the `acquire` its assertion finds is the
        routine heartbeat rather than a recovery: any behaviour that keeps
        heart-beating satisfies it. With the head moving on EVERY poll the
        progress branch is entered every poll, so an arm that answers UNOWNED
        and returns starves the heartbeat entirely.

        That is the §5 recovery this epic is built on: the pod stalls past the
        liveness bound, the reconciler force-releases the row, the pod resumes
        pushing fixes. The loop must REACH the heartbeat at all: its acquire
        is what re-establishes the claim, and under the defect no acquire
        happens after the first progress for the rest of the watch.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[*[_pr(chr(ord("a") + i) * 40) for i in range(1, 13)], MERGED_PR],
            issue=934,
            ownership_unowned_op="progress",
        )
        kinds = [o.op for o in ops]
        first_progress = kinds.index("progress")
        after = ops[first_progress:]
        assert any(o.op == "acquire" for o in after), (
            "the heartbeat was starved by the progress branch, so a released "
            f"row was never re-acquired: {[(o.op, o.epoch) for o in ops]}"
        )

    async def test_an_activity_failure_does_not_wedge_the_loop(self, env):
        """`_ownership` returns None when the activity fails outright.

        Dereferencing it would raise AttributeError inside workflow code, which
        is not a FailureError: the workflow task fails, and because replay is
        deterministic it fails the same way forever — wedged until somebody
        terminates it. The likeliest trigger is this change's own rollout, when
        a control worker on the previous image has no `lifecycle_ownership`
        registered.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        result, ops = await self._run_ownership_loop(
            env, pr_states=[open_pr, open_pr, MERGED_PR], issue=912,
            ownership_raises=True,
        )
        # The loop completed normally and still reported the merge.
        assert result.pr is not None and result.pr.state == "MERGED"
        # It tried, held no claim, and never terminalised anything it did not own.
        assert ops and all(o.op == "acquire" for o in ops), [o.op for o in ops]

    async def test_a_failed_terminal_leaves_the_claim_for_the_reconciler(self, env):
        """Clearing the claim on a terminal that did not land would leave the
        row active with nobody believing they own it — the zero-owner state,
        produced by the cleanup written to prevent it.

        The loop keeps the claim instead, and the reconciler's liveness bound
        is what resolves it once this execution stops being seen.
        """
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env, pr_states=[open_pr, MERGED_PR], issue=911,
            ownership_terminal_fails=True,
        )
        terminals = [o for o in ops if o.op == "terminal"]
        assert terminals, [o.op for o in ops]
        # The claim was NOT dropped, so the finally tries again on the way out
        # rather than silently forgetting the entity.
        assert len(terminals) > 1, (
            f"a failed terminal dropped the claim: {[o.op for o in ops]}"
        )
        # And it retries TERMINAL, not release. The PR merged; marking a
        # finished entity as "somebody must take this" is the one state this
        # contract reserves for work that remains.
        assert not any(o.op == "release" for o in ops), (
            f"a merged PR was released: {[o.op for o in ops]}"
        )

    async def test_losing_the_claim_is_noticed_and_the_epoch_is_not_adopted(self, env):
        """A worker pod that stalls past its liveness bound loses the PR.

        The loop must notice, and must NOT adopt the winner's fencing
        generation: carrying it would make every later call assert an epoch it
        never held, which the server rejects and which reads in the events as
        this workflow acting on somebody else's claim.
        """
        def _pr(sha: str) -> PRState:
            return PRState(
                found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
                number=MERGED_PR.number, state="OPEN", head_sha=sha,
            )

        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=[_pr("a" * 40), _pr("b" * 40), _pr("c" * 40), MERGED_PR],
            issue=907,
            ownership_lost_after=1,
        )
        # The first call claims; everything after is refused. No call may ever
        # carry the winner's epoch of 77.
        assert ops[0].op == "acquire"
        assert all(o.epoch != 77 for o in ops), [(o.op, o.epoch) for o in ops]
        # And once refused, the loop stops re-asking every poll.
        assert len(ops) <= 3, [o.op for o in ops]

    async def test_the_heartbeat_notices_a_lost_claim_too(self, env):
        """The heartbeat path, not the progress path.

        With an unchanged head the loop reaches the every-4th-poll re-acquire
        instead of `progress`, and an earlier version discarded that verdict and
        kept only the epoch — so this loop could never notice it had lost the PR
        through the one call it makes most often, and adopted the winner's
        fencing generation while failing to notice.
        """
        same = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env,
            pr_states=(
                [same] * (LIFECYCLE_HEARTBEAT_EVERY_POLLS + 1) + [MERGED_PR]
            ),
            issue=909,
            ownership_lost_after=1,
        )
        heartbeats = [o for o in ops if o.op == "acquire"][1:]
        assert heartbeats, f"the heartbeat path was never reached: {[o.op for o in ops]}"
        assert all(o.epoch != 77 for o in ops), [(o.op, o.epoch) for o in ops]

    async def test_ownership_rows_record_why_this_actor_owns_them(self, env):
        """ADR-010 §12: the row must answer "why does this actor own it"
        without reconstructing a CWFT env var in another repository."""
        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo,
            number=MERGED_PR.number, state="OPEN", head_sha="a" * 40,
        )
        _result, ops = await self._run_ownership_loop(
            env, pr_states=[open_pr, MERGED_PR], issue=908
        )
        assert ops[0].proposal_ref, "no proposal correlation recorded"
        assert ops[0].policy_ref, "no policy reason recorded"
        assert "mctl-telegram" in ops[0].proposal_ref

    async def test_merge_detection_gives_up_when_pr_link_never_appears(self, env):
        """A proposal whose .status.yaml never gains a pr: link stops the
        watch after the grace polls (result.pr is None), instead of polling
        for the full 14-day deadline."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[PRState(found=False)]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/78"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.pr is None

    async def test_merge_detection_deadline_returns_last_open_state(self, env):
        """A PR still open when MERGE_WATCH_DEADLINE expires is returned
        as-is (state OPEN) — the workflow is bounded, not eternal. The
        time-skipping environment fast-forwards the 14 days of sleeps."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/79"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None
        assert result.pr.state == "OPEN"
        assert result.pr.merged is False

    async def test_merge_detection_survives_read_failures_until_deadline(self, env):
        """A get_pr_state that fails even its Temporal retries must not
        abort the watch (agy P2): the loop rides the outage out to the
        deadline and ends with the last observed state — and it must never
        fail a loop whose implement already succeeded."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr],
            pr_state_raises_after=1,
            # The type get_pr_state wraps all expected read failures in —
            # the loop treats exactly this (and activity timeouts) as
            # transient and rides it out.
            pr_state_error_type="ProposalListingError",
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/80"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()

        # #1055: the deadline decision's final reads fail too, so the end is
        # not established and fails closed with the claim retained.
        cause = excinfo.value.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == "MergeWatchReconcileUnrecorded"
        ops = [o.op for o in _ownership_ops]
        assert ops[-1] not in ("release", "terminal")

    async def test_merge_detection_preserves_unresolvable_recorded_pr(self, env):
        """A recorded PR link that 404s (deleted repo, lost token access)
        ends the watch after the grace polls with the reference preserved
        in the result — not the misleading 'no PR link' None."""
        vanished = PRState(
            found=False,
            pr_url="https://github.com/mctlhq/mctl-telegram/pull/81",
            repo="mctlhq/mctl-telegram",
            number=81,
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[vanished]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/81"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None
        assert result.pr.found is False
        assert (result.pr.repo, result.pr.number) == ("mctlhq/mctl-telegram", 81)

    async def test_merge_detection_ends_when_status_file_vanishes_after_found(self, env):
        """A status file deleted AFTER the PR was once resolved must end
        the watch after the grace polls with the last found state — not
        leave a zombie loop polling a missing file to the deadline
        (agy P3)."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, PRState(found=False)]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/82"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None
        assert result.pr.found is True
        assert result.pr.state == "OPEN"

    async def test_merge_detection_stops_on_unexpected_activity_bug(self, env):
        """An unexpected (non-ProposalListingError) failure is a bug in the
        activity, not weather — the watch ends immediately with the last
        observed state instead of masking the defect for 14 days, and the
        workflow itself still succeeds."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr],
            pr_state_raises_after=1,
            pr_state_error_type="AttributeError",
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/83"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.pr is not None
        assert result.pr.state == "OPEN"

    async def test_merge_detection_keeps_resolved_state_over_later_404(self, env):
        """A recorded PR that 404s AFTER a successful resolve must not
        downgrade the result: the watch ends with the confirmed OPEN state,
        not the poorer found=False reference."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        vanished_with_ref = PRState(
            found=False,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, vanished_with_ref]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/84"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None
        assert result.pr.found is True
        assert result.pr.state == "OPEN"

    async def test_shepherd_tick_runs_while_pr_stays_open(self, env):
        """Stage 6.1 review loop (#213): while the PR is open, every
        SHEPHERD_TICK_EVERY_POLLS-th poll submits a slug-scoped shepherd
        tick; the merged poll after it ends the watch.

        Poll 1 is excluded on purpose — it runs at t=0, before the loop's
        first sleep — so the first boundary is FIRST_SHEPHERD_TICK_POLL.
        Exactly one tick, so the assertion pins the cadence rather than
        restating whatever number it currently has.
        """
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] * FIRST_SHEPHERD_TICK_POLL + [MERGED_PR],
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/85"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None and result.pr.state == "MERGED"
        assert calls == [
            "mctl-agents-investigate",
            "delegated-approve",
            "mctl-agents-implement",
            "mctl-agents-shepherd",
        ]

    async def test_shepherd_in_loop_query_answers_true_during_the_watch(self, env):
        """The sweeper asks the workflow, not its status (Codex P1 on #230).

        While the merge watch runs under the shepherd-in-loop patch, the
        query must already answer True — the cron has to stand down from
        the moment the watch starts, not from the first tick a poll later.
        """
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        seen: list[bool] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/87"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            # Before the watch exists the workflow is not shepherding.
            seen.append(await handle.query(DevLoopWorkflow.shepherd_in_loop))
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()
            seen.append(await handle.query(DevLoopWorkflow.shepherd_in_loop))

        assert seen[0] is False
        assert seen[1] is True

    async def _run_to_completion(self, env, activities, investigate_ran, issue: int):
        handle = await env.client.start_workflow(
            DevLoopWorkflow.run,
            IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue}"),
            id=f"dev-loop-test-{uuid.uuid4()}",
            task_queue=TASK_QUEUE,
        )
        with anyio.fail_after(10):
            await investigate_ran.wait()
        await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
        return await handle.result()

    async def test_deploy_observed_healthy_on_the_released_tag(self, env):
        """Stage 6.2/6.3 happy path (#215): merged → release → Healthy."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 90)

        assert result.deploy is not None
        assert result.deploy.outcome == "healthy"
        assert result.deploy.release_tag == "9.9.9"
        assert result.deploy.image_tag == "9.9.9"
        assert (result.deploy.team, result.deploy.app) == ("admins", "mctl-telegram")

    async def test_deploy_waits_for_the_tag_to_catch_up(self, env):
        """Synced/Healthy on the PREVIOUS tag is not this release landing.

        The app is Healthy throughout — on the old image. Reporting that as
        verified would call every rollout successful the instant it was
        asked, before the new tag ever reached the cluster.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            deploy_statuses=[
                DeployStatus(found=True, image_tag="9.9.8", health="Healthy", sync_status="Synced"),
                DeployStatus(found=True, image_tag="9.9.9", health="Progressing", sync_status="Synced"),
                DeployStatus(found=True, image_tag="9.9.9", health="Healthy", sync_status="Synced"),
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 91)

        assert result.deploy is not None and result.deploy.outcome == "healthy"
        assert result.deploy.image_tag == "9.9.9"

    async def test_deploy_unverified_when_it_never_goes_healthy(self, env):
        """The deadline passing is an observation, not a workflow failure."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            deploy_statuses=[
                DeployStatus(found=True, image_tag="9.9.9", health="Degraded", sync_status="Synced")
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 92)

        assert result.deploy is not None
        assert result.deploy.outcome == "unverified"
        assert result.deploy.health == "Degraded"
        # The rest of the loop still reports success — implement landed and
        # the PR merged; an unverified rollout must not retro-fail either.
        assert result.pr is not None and result.pr.state == "MERGED"
        assert result.implement is not None and result.implement.succeeded

    async def test_no_release_for_a_docs_only_merge(self, env):
        """release-please cutting nothing is normal, not a fault."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True, release=None)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 93)

        assert result.deploy is not None and result.deploy.outcome == "no-release"

    async def test_a_bug_in_the_release_lookup_is_not_retried_for_the_deadline(self, env):
        """Same rule _watch_pr already follows: mask transport, not defects.

        An unexpected exception type is a bug in the activity; retrying it
        for the whole 20-minute lookup window would hide it behind a
        plausible-looking no-release.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, release_lookup_bug=True
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 101)

        assert result.deploy is not None
        # Not "no-release": that would read as a normal outcome and hide
        # the defect (agy P2).
        assert result.deploy.outcome == "unverified"
        assert "non-transient" in (result.deploy.detail or "")

    async def test_a_bug_in_the_status_read_ends_the_verify_immediately(self, env):
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, deploy_status_bug=True
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 102)

        assert result.deploy is not None and result.deploy.outcome == "unverified"
        assert "non-transient" in (result.deploy.detail or "")

    async def test_no_target_when_the_repo_deploys_no_app(self, env):
        """A repo whose release only bumps cluster templates has nothing to verify."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True, deploy_target=None)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 94)

        assert result.deploy is not None and result.deploy.outcome == "no-target"

    async def test_deploy_verifies_on_sync_health_when_no_image_tag_is_reported(self, env):
        """Platform apps (mctl-api itself) resolve no service record.

        mctl-api reports argocd health/sync but no imageTag for those, so
        waiting for a tag match would time out every such loop.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            deploy_statuses=[
                # Stale: ArgoCD last synced BEFORE this release existed.
                DeployStatus(
                    found=True,
                    image_tag=None,
                    health="Healthy",
                    sync_status="Synced",
                    updated_at="2026-08-29T00:00:00Z",
                ),
                DeployStatus(
                    found=True,
                    image_tag=None,
                    health="Healthy",
                    sync_status="Synced",
                    updated_at="2026-08-30T00:01:00Z",
                ),
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 95)

        assert result.deploy is not None and result.deploy.outcome == "healthy"
        assert result.deploy.image_tag is None

    async def test_tagless_app_already_healthy_on_the_old_revision_is_not_verified(self, env):
        """The freshness gate, stated as its own case (claude P3).

        A platform app reports no image tag, so Healthy/Synced alone is
        satisfied by the state it was in BEFORE this release synced. With
        ArgoCD's updatedAt permanently older than the release, the rollout
        must never be reported as verified.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            deploy_statuses=[
                DeployStatus(
                    found=True,
                    image_tag=None,
                    health="Healthy",
                    sync_status="Synced",
                    updated_at="2026-08-29T00:00:00Z",
                )
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 103)

        assert result.deploy is not None and result.deploy.outcome == "unverified"

    async def test_fractional_seconds_do_not_read_as_older(self, env):
        """agy P2: ArgoCD emits fractional seconds, GitHub does not.

        "…:00.500Z" sorts BEFORE "…:00Z" as a string, because "." < "Z",
        so a lexicographic compare would call a sync that happened half a
        second AFTER the release older than it — and never verify.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            release=ReleaseInfo(tag="9.9.9", published_at="2026-08-30T00:00:00Z"),
            deploy_statuses=[
                DeployStatus(
                    found=True,
                    image_tag=None,
                    health="Healthy",
                    sync_status="Synced",
                    updated_at="2026-08-30T00:00:00.500Z",
                )
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 104)

        assert result.deploy is not None and result.deploy.outcome == "healthy"

    async def test_a_timestamp_without_an_offset_does_not_wedge_the_workflow(self, env):
        """agy P1: naive vs aware datetimes raise TypeError.

        Inside the workflow loop that is not a wrong answer, it is a
        workflow task Temporal retries forever on identical input. An
        offset-less timestamp must simply be read as UTC.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            release=ReleaseInfo(tag="9.9.9", published_at="2026-08-30T00:00:00Z"),
            deploy_statuses=[
                DeployStatus(
                    found=True,
                    image_tag=None,
                    health="Healthy",
                    sync_status="Synced",
                    updated_at="2026-08-30T00:00:01",  # no offset at all
                )
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 106)

        assert result.deploy is not None and result.deploy.outcome == "healthy"

    async def test_a_new_argocd_application_is_waited_for(self, env):
        """A release can introduce the app; ArgoCD registers it a bit later."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            deploy_statuses=[
                DeployStatus(found=False),
                DeployStatus(found=False),
                DeployStatus(found=True, image_tag="9.9.9", health="Healthy", sync_status="Synced"),
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 105)

        assert result.deploy is not None and result.deploy.outcome == "healthy"

    async def test_unknown_argocd_application_gives_up_after_the_grace(self, env):
        """Past the grace polls, a name resolving to nothing is a wrong name."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, deploy_statuses=[DeployStatus(found=False)]
        )  # repeated for every poll — the grace runs out and the watch gives up
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 96)

        assert result.deploy is not None and result.deploy.outcome == "unverified"
        assert "no ArgoCD application" in (result.deploy.detail or "")

    async def test_incident_watch_reports_a_clean_window(self, env):
        """Stage 6.4 (#216): a healthy rollout with no incidents."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 97)

        assert result.incidents is not None
        assert result.incidents.watched is True
        assert result.incidents.service == "mctl-telegram"
        assert result.incidents.incidents == []

    async def test_incident_window_opens_before_the_deploy_observation(self, env):
        """agy P2: a bad rollout breaks things WHILE the deploy is watched.

        _observe_deploy can block for over an hour. A window opened after
        it would start past the incidents that rollout caused — exactly
        the ones this stage exists to surface. The queried `since` must
        therefore predate the deploy stage, not follow it.
        """
        query: dict[str, str] = {}
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            incident_query=query,
            deploy_statuses=[
                DeployStatus(found=True, image_tag="9.9.8", health="Progressing", sync_status="Synced"),
                DeployStatus(found=True, image_tag="9.9.9", health="Healthy", sync_status="Synced"),
            ],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 107)

        assert result.incidents is not None
        assert result.incidents.since == query["since"]
        # The real assertion: the reported window spans MORE than
        # INCIDENT_WATCH_WINDOW, which is only possible if `since` was
        # taken before the deploy stage consumed its poll intervals.
        # Comparing since to itself would hold no matter when it was
        # captured — the earlier version of this test did exactly that
        # and would not have caught a revert (claude P2).
        flat_window = int(INCIDENT_WATCH_WINDOW.total_seconds() // 60)
        assert result.incidents.window_minutes > flat_window

    async def test_incident_watch_deduplicates_across_polls(self, env):
        """An incident firing for the whole window is one finding, not six.

        The fake returns the same incident on every poll — reporting it
        once per poll would make a single alert look like a storm.
        """
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            incidents=[Incident(id="alert-1", title="pods crashlooping", severity="critical")],
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 98)

        assert result.incidents is not None
        assert [i.id for i in result.incidents.incidents] == ["alert-1"]
        # An incident is evidence for a human, never a workflow failure:
        # implement, merge and rollout all already succeeded.
        assert result.deploy is not None and result.deploy.outcome == "healthy"

    async def test_incident_read_failure_does_not_end_the_watch(self, env):
        """A failing incident store must not discard the stage's result."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, incident_reads_fail=True
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 99)

        assert result.incidents is not None
        assert result.incidents.watched is True
        assert "incident read failed" in (result.incidents.detail or "")

    async def test_no_incident_watch_when_nothing_was_released(self, env):
        """no-release means nothing shipped — the window would be someone else's news."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True, release=None)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            result = await self._run_to_completion(env, activities, investigate_ran, 100)

        assert result.deploy is not None and result.deploy.outcome == "no-release"
        assert result.incidents is None

    async def test_failed_shepherd_tick_does_not_end_the_watch(self, env):
        """A failing shepherd tick is logged, not fatal — the watch keeps
        polling and still reports the merge."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] * 8 + [MERGED_PR],
            shepherd_fails=True,
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/86"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.pr is not None and result.pr.state == "MERGED"
        assert "mctl-agents-shepherd" in calls

    async def test_transient_poll_failure_delays_the_tick_instead_of_dropping_it(
        self, env
    ):
        """A failed read must not consume a tick boundary (#230 P3).

        `poll_index` counts successful reads only. Polls 1-7 see an open
        PR, poll 8 — what would have been the boundary — fails
        transiently, and the poll after it recovers and becomes the 8th
        successful read, so the tick still fires. Counting every attempt
        instead would spend the boundary on the failure and defer the
        tick by a full 8 polls (~4 h).
        """
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] * 8 + [MERGED_PR],
            pr_state_raises_at={7},
            pr_state_error_type="ProposalListingError",
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/87"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None and result.pr.state == "MERGED"
        assert "mctl-agents-shepherd" in calls

    async def test_shepherd_ticks_stop_at_the_cap(self, env):
        """SHEPHERD_TICKS_MAX must actually stop ticking (#230 P3).

        The shepherd flips review-stuck after MAX_REVIEW_ATTEMPTS
        address-review attempts, so a wedged PR must not keep ticking for
        the full 14-day watch. Drive the watch one boundary past the cap
        and assert that last boundary produces nothing.
        """
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        # +1 because poll 1 never ticks, so N ticks need N boundaries
        # starting at FIRST_SHEPHERD_TICK_POLL, not at poll
        # SHEPHERD_TICK_EVERY_POLLS.
        polls = SHEPHERD_TICK_EVERY_POLLS * (SHEPHERD_TICKS_MAX + 1) + 1
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr] * polls + [MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/88"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None and result.pr.state == "MERGED"
        assert calls.count("mctl-agents-shepherd") == SHEPHERD_TICKS_MAX


class TestProposalTerminalEnd:
    """mctlhq/mctl-agents#516: DevLoopWorkflow ends its merge watch when the
    proposal's own `.status.yaml` `status:` reaches a loop-terminal value
    (`LOOP_TERMINAL_PROPOSAL_STATUSES`) AND the same poll found no pull
    request AND no OPEN pull request was resolved earlier in this watch.
    While a linked pull request stays OPEN, these statuses are a human-wait
    state (reconcile's own repair resolves them) and must NOT end the watch."""

    async def test_review_stuck_on_an_open_pr_keeps_watching_and_ticking(self, env):
        """T2: a review-stuck proposal on a still-OPEN PR must not end the
        watch, and its in-loop shepherd ticks must keep running -- reconcile
        is the actor that repairs it, and it needs the tick to run."""
        open_pr_review_stuck = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            proposal_status="review-stuck",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr_review_stuck] * FIRST_SHEPHERD_TICK_POLL + [MERGED_PR],
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/5160"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        # The watch kept going through the reconcile repair (status flips
        # back to implemented, the shepherd merges) and reached the ordinary
        # MERGED path -- not the new terminal-status exit.
        assert result.pr is not None and result.pr.state == "MERGED"
        assert result.ended == ""
        assert "mctl-agents-shepherd" in calls

    async def test_needs_triage_merge_conflict_on_an_open_pr_keeps_watching(self, env):
        """T2b: the mctl-agents#511 shape -- needs-triage/merge-conflict on
        a still-OPEN PR. Same guarantee as the review-stuck case above: no
        early end, ticks continue, and the loop completes via the ordinary
        MERGED path once reconcile repairs it."""
        open_pr_needs_triage = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            proposal_status="needs-triage",
        )
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr_needs_triage] * FIRST_SHEPHERD_TICK_POLL + [MERGED_PR],
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/5161"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.pr is not None and result.pr.state == "MERGED"
        assert result.ended == ""
        assert "mctl-agents-shepherd" in calls

    async def test_terminal_status_with_no_pr_ends_the_watch_after_the_confirm_polls(self, env):
        """T2c/T3: a terminal-set status with NO pull request ends the watch
        after PROPOSAL_TERMINAL_CONFIRM_POLLS consecutive polls -- not after
        cadence.pr_lookup_grace_polls, and never on one possibly-stale read.
        `DevLoopResult.ended` names the status, and `DevLoopResult.pr`
        carries the last observed (found=False) PRState. No shepherd tick or
        ownership row is ever touched: no PR was ever found to tick on or
        to own (T4/T7)."""
        base_activities, _calls, investigate_ran, ownership_ops = _fake_activities(released=True)
        poll_count = {"n": 0}
        # A PR link IS recorded (repo/number set) but has never resolved --
        # the "vanished/unresolvable" shape `PRState`'s own docstring
        # describes -- so `last` gets preserved (mirrors
        # test_merge_detection_preserves_unresolvable_recorded_pr) and this
        # test can assert `DevLoopResult.pr` carries it, proposal_status and
        # all.
        vanished_terminal = PRState(
            found=False,
            pr_url="https://github.com/mctlhq/mctl-telegram/pull/516",
            repo="mctlhq/mctl-telegram",
            number=516,
            proposal_status="needs-triage",
        )

        @activity.defn(name="get_pr_state")
        async def fake_get_pr_state_terminal_no_pr(service: str, slug: str) -> PRState:
            poll_count["n"] += 1
            return vanished_terminal

        activities = [
            a for a in base_activities if getattr(a, "__name__", "") != "fake_get_pr_state"
        ]
        activities.append(fake_get_pr_state_terminal_no_pr)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/5162"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(10):
                result = await handle.result()

        assert poll_count["n"] == PROPOSAL_TERMINAL_CONFIRM_POLLS, (
            f"watch polled get_pr_state {poll_count['n']} times; a terminal "
            f"status with no PR must end after exactly {PROPOSAL_TERMINAL_CONFIRM_POLLS} "
            "consecutive polls"
        )
        assert result.ended == "proposal needs-triage"
        assert result.pr is not None
        assert result.pr.found is False
        assert result.pr.proposal_status == "needs-triage"
        assert not ownership_ops, "no PR was ever resolved, so no row could exist to relinquish"

    async def test_a_single_stale_terminal_read_does_not_end_the_watch(self, env):
        """A lone terminal-status read (a stale `.status.yaml` on gitops
        `main`) followed by a live status resets the confirmation count: the
        watch ends only once PROPOSAL_TERMINAL_CONFIRM_POLLS consecutive polls
        agree, here on polls 3 and 4, never on poll 1."""
        assert PROPOSAL_TERMINAL_CONFIRM_POLLS == 2  # the sequence below is built for 2
        base_activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        statuses = ["needs-triage", "accepted", "needs-triage", "needs-triage"]
        poll_count = {"n": 0}

        @activity.defn(name="get_pr_state")
        async def fake_get_pr_state_stale_then_confirmed(service: str, slug: str) -> PRState:
            status = statuses[min(poll_count["n"], len(statuses) - 1)]
            poll_count["n"] += 1
            return PRState(found=False, proposal_status=status)

        activities = [
            a for a in base_activities if getattr(a, "__name__", "") != "fake_get_pr_state"
        ]
        activities.append(fake_get_pr_state_stale_then_confirmed)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/5164"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(10):
                result = await handle.result()

        assert poll_count["n"] == 4, (
            f"watch polled get_pr_state {poll_count['n']} times; the stale read on "
            "poll 1 must be reset by the live status on poll 2, so the end comes "
            "on poll 4"
        )
        assert result.ended == "proposal needs-triage"

    async def test_saw_open_pr_guards_a_later_transient_404_with_a_terminal_status(self, env):
        """T2d: once an OPEN PR has resolved, a LATER poll that returns
        found=False with a terminal status must NOT end the watch on the
        spot -- it rides the existing pr_lookup_grace_polls rule exactly as
        an ordinary transient 404 would, so a momentary read blip on a
        recoverable PR never gets treated as "no PR ever existed"."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="a" * 40,
        )
        vanished_terminal = PRState(found=False, proposal_status="needs-triage")
        activities, _calls, investigate_ran, ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] + [vanished_terminal] * 8,
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/5163"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        # Ended via the pre-existing grace-polls give-up, not the new exit --
        # `last` is the OPEN PR resolved on the first poll (a subsequent
        # found=False with no `number` never overwrites an already-resolved
        # `last`, same rule test_merge_detection_keeps_resolved_state_over_
        # later_404 pins).
        assert result.ended == ""
        assert result.pr is not None
        assert result.pr.found is True
        assert result.pr.state == "OPEN"
        # The row WAS claimed (the OPEN poll resolved it) and is released,
        # not left dangling -- same invariant the pre-existing
        # test_ownership_released_when_the_watch_ends_without_a_terminal_pr
        # pins for an ordinary (non-terminal-status) give-up.
        assert ownership_ops and ownership_ops[-1].op == "release"

    async def test_merged_proposal_status_with_no_pr_is_not_the_new_exit(self, env):
        """`merged` is deliberately excluded from LOOP_TERMINAL_PROPOSAL_
        STATUSES: it must not be read as this new terminal-status exit even
        when the PR link is unresolvable -- it falls through to the
        ordinary grace-polls give-up, exactly as before this change."""
        vanished_merged = PRState(found=False, proposal_status="merged")
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[vanished_merged],
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/5164"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        # No `pr:` link ever appeared (no `number` recorded), so this rides
        # the ordinary give-up to `result.pr is None` -- the same outcome
        # test_merge_detection_gives_up_when_pr_link_never_appears pins for
        # an unrelated found=False shape; what matters here is `ended == ""`.
        assert result.ended == ""
        assert result.pr is None

    async def test_unreadable_or_unknown_status_with_no_pr_keeps_polling(self, env):
        """T6: fail-open. A status this activity could not read (None) and a
        status outside the loop-terminal set are both treated as "keep
        watching" -- missing or unrecognized evidence is never terminal."""
        for issue, status in ((5165, None), (5166, "accepted"), (5167, "implemented")):
            vanished = PRState(found=False, proposal_status=status)
            activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
                released=True, pr_states=[vanished],
            )
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[DevLoopWorkflow],
                activities=activities,
            ):
                handle = await env.client.start_workflow(
                    DevLoopWorkflow.run,
                    IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue}"),
                    id=f"dev-loop-test-{uuid.uuid4()}",
                    task_queue=TASK_QUEUE,
                )
                with anyio.fail_after(10):
                    await investigate_ran.wait()
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
                result = await handle.result()

            assert result.ended == "", (status, result.ended)
            assert result.pr is None, (status, result.pr)

    async def test_a_resumed_run_carrying_proposal_terminal_end_false_keeps_polling(
        self, env
    ) -> None:
        """T8: an execution whose history predates PROPOSAL_TERMINAL_PATCH
        resumes with `proposal_terminal_end=False` carried -- the field's
        default for an old serialized MergeWatchResume that never had it --
        so the new exit must stay off for the rest of that watch's life
        (migration by attrition, the same rule every other marker here
        follows). Counting polls directly is what tells this apart from a
        vacuous pass: if the guard were broken, the watch would end after
        exactly ONE poll instead of riding the grace-polls rule."""
        poll_count = {"n": 0}

        @activity.defn(name="get_pr_state")
        async def fake_get_pr_state_terminal_no_pr(service: str, slug: str) -> PRState:
            poll_count["n"] += 1
            return PRState(found=False, proposal_status="needs-triage")

        base_activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(released=True)
        activities = [
            a for a in base_activities if getattr(a, "__name__", "") != "fake_get_pr_state"
        ]
        activities.append(fake_get_pr_state_terminal_no_pr)

        resume = MergeWatchResume(
            service="mctl-telegram",
            slug="issue-518-x",
            deadline="2027-01-01T00:00:00Z",
            proposal_terminal_end=False,
            saw_open_pr=False,
            investigate=WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase="Succeeded"),
            implement=WorkflowResult(workflow_name="mctl-agents-implement-fake", phase="Succeeded"),
            approve=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded"),
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/518", resume=resume
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                result = await handle.result()

        assert poll_count["n"] >= dev_loop.CADENCE.pr_lookup_grace_polls, (
            f"only polled {poll_count['n']} times; a carried "
            "proposal_terminal_end=False must not end the watch on the "
            "first poll"
        )
        assert result.ended == ""


class TestLaunchCorrelation:
    """mctlhq/mctl-agents#505, owner decision 4 on mctlhq/.github#50.

    The implement and shepherd submits must carry this loop's own
    `temporal_workflow_id`/`temporal_run_id`, and `work_item_id` when the
    loop has one -- while the investigate and approve submits stay exactly
    as they were. See `DevLoopWorkflow._launch_correlation`.
    """

    async def test_implement_submit_carries_this_loops_temporal_ids(self, env):
        """T1: the implement submit's params equal the handle's own workflow
        id and run id -- asserted on the recorded activity input, not a log
        line."""
        params_log: list[dict] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, implement_params_log=params_log
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/505"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        assert len(params_log) == 1
        assert params_log[0]["temporal_workflow_id"] == handle.id
        assert params_log[0]["temporal_run_id"] == handle.first_execution_run_id

    async def test_shepherd_tick_carries_the_same_temporal_ids_as_implement(self, env):
        """T2: the in-loop shepherd tick's submit carries the same two
        values as the implement submit in the same execution."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        implement_log: list[dict] = []
        shepherd_log: list[dict] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] * FIRST_SHEPHERD_TICK_POLL + [MERGED_PR],
            implement_params_log=implement_log,
            shepherd_params_log=shepherd_log,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/506"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        assert len(implement_log) == 1
        assert len(shepherd_log) == 1
        for params in (implement_log[0], shepherd_log[0]):
            assert params["temporal_workflow_id"] == handle.id
            assert params["temporal_run_id"] == handle.first_execution_run_id

    async def test_dispatched_loop_puts_work_item_id_on_both_submits(self, env):
        """T3 (dispatched half): a loop that starts with a work item id puts
        `work_item_id` on both the implement submit and the shepherd tick."""
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        implement_log: list[dict] = []
        shepherd_log: list[dict] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] * FIRST_SHEPHERD_TICK_POLL + [MERGED_PR],
            implement_params_log=implement_log,
            shepherd_params_log=shepherd_log,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/507",
                    work_item_id="wi-505",
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        assert implement_log[0]["work_item_id"] == "wi-505"
        assert shepherd_log[0]["work_item_id"] == "wi-505"

    async def test_dispatched_resume_onto_terminal_proposal_ends_before_implement_and_approval(
        self, env
    ):
        """Codex P2 follow-up (#545 review on #542): the context-only
        early-end branch (`CONTEXT_ONLY_RESUME_ENDED_REASON`) had no
        coverage -- every existing dispatch test's `read_proposal_status`
        fake defaults to "proposed", which the branch's own
        `_OVERWRITABLE_PROPOSAL_STATUSES` check reads as "keep going", so
        nothing ever reached it. A dispatched loop whose proposal is
        already "accepted" must end right there: no approve/implement CWFT
        submitted, and no approval wait entered (an unresolved wait would
        hang `handle.result()` below past the `fail_after` deadline instead
        of returning)."""
        activities, calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, proposal_status="accepted",
        )

        @activity.defn(name="bind_dispatched_execution")
        async def fake_bind_dispatched_execution(input):
            from orchestrator.temporal.activities.execution_requests import (
                BOUND,
                BoundExecution,
            )

            return BoundExecution(BOUND, execution_id="we_ctx_test", sequence=1)

        activities = [*activities, fake_bind_dispatched_execution]

        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/548",
                    work_item_id="wi-548",
                    execution_request_id="xr-548",
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                result = await handle.result()

        assert result.implement is None
        assert result.ended == dev_loop.CONTEXT_ONLY_RESUME_ENDED_REASON
        # Neither approve nor implement were ever submitted to Argo.
        assert calls == ["mctl-agents-investigate"]

    async def test_undispatched_loop_omits_work_item_id_entirely(self, env):
        """T3 (undispatched half): an issue-url-only loop, where
        `self._work_item_id` is `""`, omits the key entirely rather than
        sending an empty string."""
        params_log: list[dict] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, implement_params_log=params_log
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/508"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        # A canonical loop (#636) always has its own WorkItem, so the
        # implementer is told which one (the same id the grant is bound to).
        assert params_log[0]["work_item_id"] == "wi_test"

    async def test_neither_submit_carries_an_execution_id(self, env):
        """T4: pins the deliberate omission argued in design.md -- an
        implementer or shepherd invocation is not the investigator's `we_`,
        and reusing it would misattribute spend across three invocations."""
        implement_log: list[dict] = []
        shepherd_log: list[dict] = []
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True,
            pr_states=[open_pr] * FIRST_SHEPHERD_TICK_POLL + [MERGED_PR],
            implement_params_log=implement_log,
            shepherd_params_log=shepherd_log,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/509",
                    work_item_id="wi-509",
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        assert "execution_id" not in implement_log[0]
        assert "execution_id" not in shepherd_log[0]

    async def test_the_flip_runs_no_approve_cwft_and_carries_no_identity(self, env):
        """T5 (approve half), #636: the flip is the delegated operation, so no
        `mctl-agents-approve` is submitted to Argo by the workflow at all, and
        the activity input is exactly the loop's `we_`, the signalled grant
        and the proposal's service and slug -- no approver, login, e-mail or
        principal."""
        approve_log: list[dict] = []
        delegated: list[DelegatedApproveInput] = []
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, approve_params_log=approve_log, delegated_log=delegated
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/510"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

        assert approve_log == [], "the legacy approve CWFT must not run on the canonical path"
        assert len(delegated) == 1
        assert {f.name for f in dataclasses.fields(delegated[0])} == {
            "execution_id", "approval_ref", "service", "slug",
        }


class TestWorkContextResume:
    """mctlhq/mctl-agents#267, ADR 011 — T9/T10/T11 in the proposal's
    tasks.md."""

    async def test_resume_from_a_second_surface_correlates_to_one_work_item(self, env):
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            before = await handle.query(DevLoopWorkflow.work_context)
            assert before.work_item_id == "wi-1"
            assert len(before.executions) == 1
            seed_execution_id = before.executions[0].execution_id

            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1",
                    "execution_id": "e2",
                    "surface": "telegram",
                    "actor_kind": "human",
                    "actor_id": "carol",
                },
            )

            after = await handle.query(DevLoopWorkflow.work_context)
            assert after.work_item_id == "wi-1"
            assert len(after.executions) == 2
            assert after.executions[0].execution_id == seed_execution_id
            assert after.executions[1].execution_id == "e2"
            assert after.execution_id == "e2"
            assert after.execution_sequence == 2
            assert after.canonical_execution_id not in ("", "e2")
            assert after.canonical_open is True

            # carol's transition asked for a fresh grant (a new attempt).
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
            result = await handle.result()
            closed = await handle.query(DevLoopWorkflow.work_context)
            assert closed.canonical_open is False

        assert result.implement is not None
        assert result.implement.phase == "Succeeded"

    async def test_duplicate_resume_is_idempotent(self, env):
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            payload = {
                "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                "actor_kind": "human", "actor_id": "carol",
            }
            await handle.signal(DevLoopWorkflow.resume, payload)
            once = await handle.query(DevLoopWorkflow.work_context)
            assert len(once.executions) == 2

            # The exact same payload again — the deterministic execution_id
            # means a duplicated signal delivery lands here by construction.
            await handle.signal(DevLoopWorkflow.resume, payload)
            twice = await handle.query(DevLoopWorkflow.work_context)
            assert len(twice.executions) == 2
            assert twice.resume_rejections == ()

            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

    async def test_a_differing_execution_id_is_rejected_while_one_resume_is_pending(self, env):
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            # Accepted: a surface/actor-changing resume, which leaves a
            # resume pending fresh approval.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "carol",
                },
            )
            # A second, DIFFERENT execution racing in while the first is
            # still pending fresh approval must be rejected, never forking
            # the work item into two divergent executions.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e3", "surface": "web",
                    "actor_kind": "human", "actor_id": "dave",
                },
            )
            state = await handle.query(DevLoopWorkflow.work_context)
            assert len(state.executions) == 2  # e3 never joined
            assert any(
                r.execution_id == "e3" and r.reason == "resume-already-pending" for r in state.resume_rejections
            )

            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

    async def test_a_mismatched_work_item_id_is_rejected(self, env):
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            await handle.signal(
                DevLoopWorkflow.resume, {"work_item_id": "wi-999", "execution_id": "e2"},
            )
            state = await handle.query(DevLoopWorkflow.work_context)
            assert len(state.executions) == 1  # never joined
            assert any(
                r.execution_id == "e2" and r.reason == "work-item-mismatch" for r in state.resume_rejections
            )

            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()

    async def test_a_transition_while_parked_asks_for_a_fresh_grant(self, env):
        """claude P2 on #651: a transition that lands while the loop is
        already parked on its grant must not strand it. The park wakes, asks
        for the new attempt's grant, and a decision on that one releases it."""
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        activities, calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, approval_requests=requests, delegated_log=delegated
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/268", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                while not requests:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "bob",
                },
            )
            with anyio.fail_after(10):
                while len(requests) < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            # The grant asked before the transition releases nothing now.
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.query(DevLoopWorkflow.work_context)
            assert delegated == []
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
            result = await handle.result()

        assert [r.attempt for r in requests] == [0, 1]
        assert [d.approval_ref for d in delegated] == ["aar_test_a1"]
        assert result.implement is not None and calls.count("mctl-agents-implement") == 1

    async def test_a_transition_during_the_grant_request_never_adopts_the_old_attempt(self, env):
        """claude P2 on #651: the transition lands while the grant request is
        in flight. Its answer is the ended attempt's, so it is not adopted:
        a decision on it releases nothing, and the loop asks again."""
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        handles: list[Any] = []

        async def transition_once(inp: ApprovalRequestInput) -> ApprovalRequestResult | None:
            if inp.attempt != 0:
                return None
            # The handle is appended once `start_workflow` returns; never
            # race it (claude P3 on #651).
            with anyio.fail_after(10):
                while not handles:  # noqa: ASYNC110 — polling a local list; no event to await
                    await anyio.sleep(0.01)
            await handles[0].signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "bob",
                },
            )
            # alice had already approved attempt 0's grant: adopting that
            # answer now would hand bob her decision.
            return ApprovalRequestResult(ok=True, approval_ref="aar_test", state="approved")

        activities, calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, approval_requests=requests, approval_hook=transition_once, delegated_log=delegated
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/268", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            handles.append(handle)
            with anyio.fail_after(10):
                while len(requests) < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.query(DevLoopWorkflow.work_context)
            await anyio.sleep(0.5)
            assert delegated == []
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
            result = await handle.result()

        assert [r.attempt for r in requests] == [0, 1]
        assert [d.approval_ref for d in delegated] == ["aar_test_a1"]
        assert result.implement is not None and calls.count("mctl-agents-implement") == 1

    async def test_a_transition_while_parked_does_not_extend_the_park(self, env):
        """claude P3 on #651: the park is bounded from its start (#420). A
        transition on day 4 asks for a fresh grant, but must not restart the
        wait: the loop still ends when the original wait runs out."""
        requests: list[ApprovalRequestInput] = []
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, approval_requests=requests
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/268", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                while not requests:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            await env.sleep(timedelta(days=4))
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "bob",
                },
            )
            with anyio.fail_after(10):
                while len(requests) < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await anyio.sleep(0.05)
            await env.sleep(timedelta(days=3, hours=1))
            # Not `result()`: the time-skipping server would skip to any later deadline.
            assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
            result = await handle.result()

        assert result.ended == "approval wait expired" and result.implement is None

    async def test_a_surface_transition_clears_approval_until_a_fresh_approve(self, env):
        activities, calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            await handle.signal(DevLoopWorkflow.approve, {"approver": "alice", "approval_ref": "aar_test"})

            # A resume from a different surface/actor must re-arm the wait —
            # approval granted by alice on the original surface must not be
            # silently inherited by bob on telegram.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "bob",
                },
            )
            # A query forces a round trip through the workflow's event loop,
            # so by the time it returns, the resume signal above has
            # definitely been applied — proving the assertion below is not
            # a race rather than proving the transition happened.
            state = await handle.query(DevLoopWorkflow.work_context)
            assert state.executions[-1].surface_transition is True
            assert "mctl-agents-implement" not in calls  # approval cleared, not inherited

            # alice's grant does not carry over either: bob decides the
            # fresh one the transition asked for.
            await handle.signal(DevLoopWorkflow.approve, {"approver": "bob", "approval_ref": "aar_test"})
            await handle.query(DevLoopWorkflow.work_context)
            assert "mctl-agents-implement" not in calls
            await handle.signal(DevLoopWorkflow.approve, {"approver": "bob", "approval_ref": "aar_test_a1"})
            result = await handle.result()

        assert calls.count("mctl-agents-implement") == 1
        assert result.implement is not None
        assert result.implement.phase == "Succeeded"

    async def test_a_same_surface_resume_does_not_clear_approval(self, env):
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            # First resume establishes github/alice as the current surface
            # and actor, and leaves a resume pending fresh approval.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "github",
                    "actor_kind": "human", "actor_id": "alice",
                },
            )
            await handle.signal(DevLoopWorkflow.approve, {"approver": "alice", "approval_ref": "aar_test_a1"})

            # A second resume from the SAME surface and actor must not
            # re-litigate a decision nobody changed.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e3", "surface": "github",
                    "actor_kind": "human", "actor_id": "alice",
                },
            )

            # No second approve is sent; completion proves approval was
            # never cleared by the same-surface resume.
            with anyio.fail_after(10):
                result = await handle.result()

        assert result.implement is not None
        assert result.implement.phase == "Succeeded"

    @pytest.mark.parametrize("again_while_parked", [False, True])
    async def test_prod_shaped_start_resume_transition_fires_and_flip_waits(self, env, again_while_parked):
        """The two production-shaped guarantees, on a loop started WITHOUT a
        work_item_id (exactly what orchestrator/temporal/start.py submits):

        1. the first surface/actor-declaring resume counts as a transition
           even though no execution was seeded — the gate must not be inert
           on real starts;
        2. a resume landing in the slug-lookup gap (after alice's approval
           was consumed by the first gate) re-arms approval BEFORE the
           approve CWFT, so the durable flip is attributed to the actor who
           re-approved, never to "unknown".

        `again_while_parked` (claude P2 on #651): a second transition that
        lands while the loop is parked at that pre-flip gate wakes it, and
        it asks for that attempt's grant in turn.
        """
        seen_params: dict[str, dict[str, str]] = {}
        investigate_ran = anyio.Event()
        slug_lookup_entered = anyio.Event()
        slug_release = anyio.Event()

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        @activity.defn(name="submit_and_wait")
        async def capturing_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            seen_params[input.operation] = input.params
            if input.operation == "mctl-agents-investigate":
                investigate_ran.set()
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        slug_lookups: list[str] = []

        @activity.defn(name="find_proposal_slug")
        async def gated_find_proposal_slug(service: str, issue_number: str) -> str | None:
            # #636: the lookups before the grant name its target; the gap
            # under test is the first one after it, right before the flip.
            if requests and not slug_lookups:
                slug_lookups.append(issue_number)
                slug_lookup_entered.set()
                await slug_release.wait()
            return f"issue-{issue_number}-fake-title"

        delegated: list[DelegatedApproveInput] = []
        requests: list[ApprovalRequestInput] = []
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[
                *_canonical_activities(
                    delegated_log=delegated,
                    approval_requests=requests,
                    # The loop's own canonical WorkItem (#636) is the one the
                    # resume names; a production start carries none of its own.
                    ensure_result=EnsuredExecution(
                        ok=True, work_item_id="wi-1", execution_id="we_own", sequence=1
                    ),
                ),
                fake_resolve_agent_release,
                capturing_submit_and_wait,
                fake_record_execution,
                gated_find_proposal_slug,
                _fake_get_issue_state_open,
                _fake_find_human_input_request_none,
            ],
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/88"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            await handle.signal(DevLoopWorkflow.approve, {"approver": "alice", "approval_ref": "aar_test"})
            # The first gate consumes alice's approval and the loop enters
            # the slug lookup, where it now blocks.
            with anyio.fail_after(10):
                await slug_lookup_entered.wait()

            # bob picks the work item up from telegram mid-gap.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "bob",
                },
            )
            state = await handle.query(DevLoopWorkflow.work_context)
            # The only execution was the loop's own, with no recorded surface or
            # actor, and the transition still fired.
            assert state.executions[-1].surface_transition is True

            slug_release.set()
            # The loop reaches the pre-flip gate with approval cleared: no
            # approve CWFT, no implement. The query round-trips the event
            # loop so these are ordered assertions, not races.
            state = await handle.query(DevLoopWorkflow.work_context)
            assert delegated == []
            assert "mctl-agents-implement" not in seen_params

            decided = "aar_test_a1"
            if again_while_parked:
                with anyio.fail_after(10):
                    while len(requests) < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                        await anyio.sleep(0.05)
                # A stale decision (alice's spent grant) releases nothing, but
                # closes bob's pending window, so carol's resume is accepted.
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
                await handle.signal(
                    DevLoopWorkflow.resume,
                    {
                        "work_item_id": "wi-1", "execution_id": "e3", "surface": "github",
                        "actor_kind": "human", "actor_id": "carol",
                    },
                )
                with anyio.fail_after(10):
                    while len(requests) < 3:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                        await anyio.sleep(0.05)
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
                await handle.query(DevLoopWorkflow.work_context)
                assert delegated == []
                decided = "aar_test_a2"
            # The fresh grant the (last) transition asked for is decided.
            await handle.signal(DevLoopWorkflow.approve, {"approver": "bob", "approval_ref": decided})
            with anyio.fail_after(10):
                result = await handle.result()

        assert [d.approval_ref for d in delegated] == [decided]
        # claude P2 on #651: the resume recorded `e2` after the grant was
        # requested, but the grant, the run token and the flip all name the
        # loop's own `we_`, the one the grant is bound to.
        assert [d.execution_id for d in delegated] == ["we_own"]
        # agy P2 on #651: the transition cleared the grant, so a fresh one was
        # asked for (a new attempt: a new key), on the same `we_`.
        assert [(r.execution_id, r.attempt) for r in requests] == [
            ("we_own", n) for n in range(3 if again_while_parked else 2)
        ]
        assert result.implement is not None
        assert result.implement.phase == "Succeeded"

    async def test_abandon_releases_the_reapproval_park(self, env):
        """claude P2 round 2: the re-approval gates must not re-open #420's
        escape-hatch-free park — an `abandon` while parked on re-approval
        ends the loop gracefully (no Temporal terminate, no leaked
        lifecycle row)."""
        seen_params: dict[str, dict[str, str]] = {}
        investigate_ran = anyio.Event()
        slug_lookup_entered = anyio.Event()
        slug_release = anyio.Event()

        @activity.defn(name="resolve_agent_release")
        async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
            return ResolvedRelease(
                agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
            )

        @activity.defn(name="submit_and_wait")
        async def capturing_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
            seen_params[input.operation] = input.params
            if input.operation == "mctl-agents-investigate":
                investigate_ran.set()
            return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

        @activity.defn(name="record_execution")
        async def fake_record_execution(record: ExecutionRecord) -> None:
            return None

        @activity.defn(name="find_proposal_slug")
        async def gated_find_proposal_slug(service: str, issue_number: str) -> str | None:
            slug_lookup_entered.set()
            await slug_release.wait()
            return f"issue-{issue_number}-fake-title"

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[
                *_canonical_activities(),
                fake_resolve_agent_release,
                capturing_submit_and_wait,
                fake_record_execution,
                gated_find_proposal_slug,
                _fake_get_issue_state_open,
                _fake_find_human_input_request_none,
            ],
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/88"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approver": "alice", "approval_ref": "aar_test"})
            with anyio.fail_after(10):
                await slug_lookup_entered.wait()
            # A surface transition parks the loop on re-approval…
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                    "actor_kind": "human", "actor_id": "bob",
                },
            )
            slug_release.set()
            # …and bob never re-approves; an operator abandons instead.
            await handle.signal(DevLoopWorkflow.abandon, {"reason": "wrong actor"})
            with anyio.fail_after(10):
                result = await handle.result()

        assert result.ended.startswith("abandoned:")
        assert "mctl-agents-approve" not in seen_params
        assert "mctl-agents-implement" not in seen_params

    async def test_resume_without_surface_or_actor_is_rejected_not_inherited(self, env):
        """A resume that omits surface/actor_kind fails CLOSED: it is
        rejected and recorded, records no execution, and cannot inherit the
        standing approval. The same bad payload re-delivered does not grow
        the rejection list (dedupe on (execution_id, reason))."""
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/267", work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()

            bad = {"work_item_id": "wi-1", "execution_id": "e2"}
            await handle.signal(DevLoopWorkflow.resume, bad)
            state = await handle.query(DevLoopWorkflow.work_context)
            assert len(state.executions) == 1  # nothing recorded
            assert [r.reason for r in state.resume_rejections] == ["surface-or-actor-missing"]

            # Re-delivery of the identical rejected payload: still one entry.
            await handle.signal(DevLoopWorkflow.resume, bad)
            state = await handle.query(DevLoopWorkflow.work_context)
            assert [r.reason for r in state.resume_rejections] == ["surface-or-actor-missing"]

            # Out-of-vocabulary kinds are rejected too — the signal path
            # enforces the same closed vocabularies as the CLI.
            await handle.signal(
                DevLoopWorkflow.resume,
                {
                    "work_item_id": "wi-1", "execution_id": "e3",
                    "surface": "carrier-pigeon", "actor_kind": "alien",
                },
            )
            state = await handle.query(DevLoopWorkflow.work_context)
            assert len(state.executions) == 1
            assert [r.reason for r in state.resume_rejections] == [
                "surface-or-actor-missing",
                "surface-or-actor-unrecognised",
            ]

            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(10):
                result = await handle.result()

        assert result.implement is not None
        assert result.implement.phase == "Succeeded"


SERVICE = "mctl-telegram"
SLUG = "issue-88-fake-title"


@pytest.fixture
def tick_logger(monkeypatch: pytest.MonkeyPatch) -> logging.Logger:
    """A plain logger standing in for `workflow.logger` (#231).

    temporalio's workflow logger is an adapter that asks the workflow
    runtime whether it is replaying; called outside a workflow event loop
    it raises _NotInWorkflowEventLoopError, so the tick helpers below —
    which log on every branch they take — cannot be exercised directly
    without this swap. Replacing the module attribute also makes the log
    lines assertable via caplog, which is how these tests observe that a
    finished tick's exception was actually retrieved.
    """
    logger = logging.getLogger("dev-loop-tick-unit")
    monkeypatch.setattr(dev_loop.workflow, "logger", logger)
    return logger


class TestTickSettling:
    """Direct unit tests for the in-loop tick helpers (#231).

    Deliberately not run through the Temporal harness. The branch that
    matters here — a shepherd tick STILL IN FLIGHT when the watch ends —
    is unreachable under the time-skipping test server: an outstanding
    activity stops it advancing timers, so a workflow-level test can never
    get a poll to land past a running tick, and `_settle_tick` is always
    reached with `tick_task.done()` already true. That is precisely how a
    P1 (`except Exception` does not catch `asyncio.CancelledError`, which
    is a BaseException) shipped through a green suite: the cancel-and-await
    path never executed in CI. These call the methods on a bare
    DevLoopWorkflow instance so that path executes for real.
    """

    async def test_settle_tick_cancels_an_in_flight_tick_without_raising(
        self, tick_logger: logging.Logger
    ) -> None:
        """The P1 regression.

        `_settle_tick` cancels the task and awaits it; `await` on a task
        that has been cancelled re-raises CancelledError in the awaiter.
        Since it inherits from BaseException, an `except Exception` there
        does not catch it — it escapes `_settle_tick`, escapes `_watch_pr`'s
        `finally`, and (because an exception raised in a `finally` replaces
        the pending return) discards the MERGED state the watch was about
        to return and fails a workflow whose implement and merge both
        succeeded.
        """
        workflow_obj = _bare_loop()
        running = asyncio.Event()

        async def never_finishes() -> None:
            running.set()
            await asyncio.sleep(3600)

        tick_task = asyncio.create_task(never_finishes())
        # Await the task's own signal rather than sleeping: `_settle_tick`
        # must be entered with the tick genuinely in flight, which is the
        # whole point of the test. A task that had not started yet would
        # take the same code path but prove less.
        with anyio.fail_after(5):
            await running.wait()
        assert not tick_task.done()

        await workflow_obj._settle_tick(tick_task, SERVICE, SLUG)

        assert tick_task.cancelled()

    async def test_settle_tick_survives_an_already_cancelled_tick(
        self, tick_logger: logging.Logger
    ) -> None:
        """A task cancelled from elsewhere is `done()`, so `_settle_tick`
        takes the drain branch — and `Task.exception()` on a cancelled task
        raises CancelledError rather than returning it. `_drain_tick`'s
        `cancelled()` guard is the only thing standing between that and the
        same workflow failure the test above covers.
        """
        workflow_obj = _bare_loop()

        async def never_finishes() -> None:
            await asyncio.sleep(3600)

        tick_task = asyncio.create_task(never_finishes())
        await asyncio.sleep(0)
        tick_task.cancel()
        with anyio.fail_after(5):
            with pytest.raises(asyncio.CancelledError):
                await tick_task
        assert tick_task.cancelled()

        await workflow_obj._settle_tick(tick_task, SERVICE, SLUG)

    async def test_settle_tick_retrieves_a_finished_ticks_exception(
        self, tick_logger: logging.Logger, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A tick that finished by raising must have its exception read.

        `_shepherd_tick` catches its own failures, so this should normally
        find nothing — but if one ever escapes, the task holds it, the
        watch loop drops the reference on the next boundary, and the only
        trace is asyncio's "exception was never retrieved" warning at GC
        time. The error log is the observable proof that `_drain_tick` ran.
        """
        workflow_obj = _bare_loop()

        async def raises_immediately() -> None:
            raise RuntimeError("tick blew up")

        tick_task = asyncio.create_task(raises_immediately())
        # asyncio.wait, specifically: it reports the task as done without
        # reading its exception, so the retrieval under test below is still
        # genuinely the first one. Awaiting the task itself would raise it
        # here and destroy the thing being measured.
        with anyio.fail_after(5):
            await asyncio.wait({tick_task})

        with caplog.at_level(logging.ERROR, logger=tick_logger.name):
            await workflow_obj._settle_tick(tick_task, SERVICE, SLUG)

        assert "unretrieved" in caplog.text
        assert "RuntimeError" in caplog.text
        assert SLUG in caplog.text
        # Reading it here is what makes the assertion above meaningful: had
        # _drain_tick not called .exception(), this would be the first read.
        assert isinstance(tick_task.exception(), RuntimeError)

    async def test_settle_tick_accepts_a_watch_that_never_ticked(
        self, tick_logger: logging.Logger
    ) -> None:
        """Most watches end without a tick ever starting (the first
        boundary is ~4 h in). `finally` still calls `_settle_tick`, with
        None."""
        await _bare_loop()._settle_tick(None, SERVICE, SLUG)

    async def test_shepherd_tick_swallows_an_unexpected_error(
        self,
        tick_logger: logging.Logger,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`_shepherd_tick` runs as a task, so anything escaping it is
        stored on that task instead of raised — and the next poll overwrites
        the reference. It caught only ActivityError, which left every other
        failure (a KeyError in the params, a bug in _record) silent. It must
        log and return instead, at the one point that still has the
        service/slug context.
        """

        async def resolve_explodes(agent: str) -> None:
            raise RuntimeError("registry client is broken")

        monkeypatch.setattr(dev_loop, "_resolve", resolve_explodes)

        with caplog.at_level(logging.ERROR, logger=tick_logger.name):
            await _bare_loop()._shepherd_tick(SERVICE, SLUG)

        assert "unexpected RuntimeError" in caplog.text
        assert SERVICE in caplog.text and SLUG in caplog.text


# ---------------------------------------------------------------------------
# Durable clarification: the WAITING_FOR_INPUT branch itself (#333, ADR 013).
# Everything above only ever proved the branch is a no-op when no request
# exists; these run it for real — happy continuation, timeout, rejection of
# an invalid answer, the stale-expired read, the workflow-owned round bound
# and the malformed-document guard.
# ---------------------------------------------------------------------------
def _hi_execution(workflow_id: str = "dev-loop-mctlhq-mctl-telegram-1") -> _ExecutionCorrelation:
    return _ExecutionCorrelation(
        agent="issue-investigator",
        environment="shadow",
        temporal_workflow_id=workflow_id,
        target_repository_sha="a" * 40,
        definition_version="1.0.0",
        definition_content_hash="sha256:" + "1" * 64,
        profile_version="1.2.0",
        profile_content_hash="sha256:" + "2" * 64,
        release_revision=1,
    )


def _sealed_request(
    question: str = "Use library A or library B?",
    *,
    created: _datetime | None = None,
    ttl_seconds: int = 3600,
    round: int = 1,
    workflow_id: str = "dev-loop-mctlhq-mctl-telegram-1",
    actor_refs: tuple[str, ...] = ("github:alice",),
    audience: str = "work_item_owner",
) -> hi.HumanInputRequest:
    created_dt = created or _datetime.now(_UTC)
    return hi.seal_request(
        work_item_id="mctl-telegram-1",
        execution=_hi_execution(workflow_id),
        question=question,
        reason="the issue is ambiguous",
        response=hi.ResponseSpec(type="free_text"),
        requested_from=hi.RequestedFrom(audience=audience, actor_refs=actor_refs),
        created_at=created_dt.isoformat(),
        expires_at=(created_dt + timedelta(seconds=ttl_seconds)).isoformat(),
        round=round,
    )


def _request_json(request: hi.HumanInputRequest) -> str:
    return _json.dumps(request.to_dict())


def _response_payload(request: hi.HumanInputRequest, value: str = "library A") -> dict:
    return {
        "api_version": hi.API_VERSION,
        "kind": hi.RESPONSE_KIND,
        "request_id": request.request_id,
        "request_hash": request.request_hash,
        "respondent": {"actor_type": "github", "actor_id": "alice"},
        "surface": "telegram",
        "value": value,
        "received_at": _datetime.now(_UTC).isoformat(),
    }


async def _wait_for_pending_request(handle, request_id: str) -> None:
    """Poll the human_input_state query until THIS request is the one being
    waited on — answers signalled before their request is pending would be
    consumed and rejected against the wrong request."""
    with anyio.fail_after(15):
        while True:
            state = await handle.query(DevLoopWorkflow.human_input_state)
            if state.state == "WAITING_FOR_INPUT" and state.request_id == request_id:
                return
            await asyncio.sleep(0.05)


class TestDevLoopHumanInput:
    async def test_answered_request_resubmits_investigate_and_records_outcome(self, env):
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        advances: list[AdvanceInput] = []
        activities, calls, investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(request), None],
            advance_log=advances,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await _wait_for_pending_request(handle, request.request_id)
            await handle.signal(DevLoopWorkflow.human_input_response, _response_payload(request))
            # The continuation investigate must finish before approval below.
            with anyio.fail_after(15):
                while calls.count("mctl-agents-investigate") < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await asyncio.sleep(0.05)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert calls.count("mctl-agents-investigate") == 2
        assert result.human_input is not None
        assert result.human_input.outcome == "answered"
        assert result.human_input.request_id == request.request_id
        assert result.human_input.value == "library A"
        assert result.human_input.resume_count == 1
        assert result.implement is not None and result.implement.phase == "Succeeded"
        # The own `we_` ends with the continuation's phase at the flip (#636).
        assert [a.phase for a in advances] == ["Succeeded"]

    async def test_a_failed_continuation_ends_the_canonical_execution_failed(self, env):
        """agy P2 on #651: the loop's own `we_` is still open through the
        human-input round (#636), so a continuation that fails must end it
        Failed, not with the first investigate's Succeeded."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        advances: list[AdvanceInput] = []
        activities, calls, investigate_ran, _ = _fake_activities(
            released=True,
            continuation_phase="Failed",
            human_input_requests=[_request_json(request), None],
            advance_log=advances,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await _wait_for_pending_request(handle, request.request_id)
            await handle.signal(DevLoopWorkflow.human_input_response, _response_payload(request))
            result = await handle.result()

        assert calls.count("mctl-agents-investigate") == 2
        assert result.ended == "investigate ended Failed" and result.implement is None
        assert [a.phase for a in advances] == ["Failed"]

    async def test_unanswered_request_times_out_and_ends_the_loop(self, env):
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(ttl_seconds=120, workflow_id=wf_id)
        activities, calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(request)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            result = await handle.result()

        assert result.human_input is not None
        assert result.human_input.outcome == "timed_out"
        assert result.implement is None
        assert calls == ["mctl-agents-investigate"]

    async def test_invalid_answer_is_rejected_and_a_valid_one_still_resumes(self, env):
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        activities, calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(request), None]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            await _wait_for_pending_request(handle, request.request_id)
            bad = _response_payload(request)
            bad["request_hash"] = "sha256:" + "0" * 64
            await handle.signal(DevLoopWorkflow.human_input_response, bad)
            # The rejected answer must NOT resume the loop; the state stays
            # WAITING_FOR_INPUT for the same request — and the projection
            # must reflect the rejection WHILE the wait is open, the only
            # window rejected_count exists for (claude P2 on #450).
            with anyio.fail_after(10):
                while True:
                    state = await handle.query(DevLoopWorkflow.human_input_state)
                    if state.rejected_count == 1:
                        break
                    await asyncio.sleep(0.05)
            assert state.state == "WAITING_FOR_INPUT"
            await handle.signal(DevLoopWorkflow.human_input_response, _response_payload(request))
            with anyio.fail_after(15):
                while calls.count("mctl-agents-investigate") < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await asyncio.sleep(0.05)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is not None
        assert result.human_input.outcome == "answered"

    async def test_stale_expired_request_is_skipped_not_timed_out(self, env):
        """A leftover request.json already past expires_at when READ must not
        end this execution as timed_out — that would poison every later
        execution of the same issue (the reviewer's P2). It is skipped, and
        the loop proceeds exactly as if no request existed."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        stale = _sealed_request(
            created=_datetime.now(_UTC) - timedelta(hours=2), ttl_seconds=3600, workflow_id=wf_id
        )
        activities, calls, investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(stale)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is None
        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert calls.count("mctl-agents-investigate") == 1

    async def test_abandon_signal_releases_the_waiting_for_input_park(self, env):
        """mctl-agents#420's escape hatch must work inside WAITING_FOR_INPUT
        too (agy P2 on #450): an operator `abandon` unblocks the park
        immediately — no answer, no timeout wait — and the result records
        the abandonment, never a successful full pipeline."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        activities, calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(request)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            await _wait_for_pending_request(handle, request.request_id)
            await handle.signal(DevLoopWorkflow.abandon, "operator gave up waiting")
            with anyio.fail_after(15):
                result = await handle.result()
            # Queries are served on closed workflows too: a surface polling
            # the projection must not keep prompting for an answer nobody
            # is waiting on any more.
            state = await handle.query(DevLoopWorkflow.human_input_state)
            assert state.state != "WAITING_FOR_INPUT"

        assert result.ended == "abandoned: operator gave up waiting"
        assert result.human_input is not None
        assert result.human_input.outcome == "abandoned"
        assert result.implement is None
        assert calls.count("mctl-agents-investigate") == 1

    async def test_far_future_expiry_is_clamped_to_the_ttl_horizon(self, env):
        """`validate()`'s TTL cap is relative (expires - created); a
        model-hallucinated far-future year seals cleanly and would park the
        loop for years (claude P1 on #450). The effective wait must be
        bounded against the workflow clock at MAX_REQUEST_TTL_SECONDS."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        far_future = _sealed_request(
            created=_datetime.now(_UTC) + timedelta(days=3650),
            ttl_seconds=86400,
            workflow_id=wf_id,
        )
        activities, _calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(far_future)]
        )
        started_at = await env.get_current_time()
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            result = await handle.result()
            state = await handle.query(DevLoopWorkflow.human_input_state)

        assert result.human_input is not None
        assert result.human_input.outcome == "timed_out"
        # The deadline the wait actually used is the clamped one — bounded
        # from the workflow clock, a decade short of the document's.
        effective = _datetime.fromisoformat(state.effective_deadline)
        assert effective - started_at <= timedelta(seconds=hi.MAX_REQUEST_TTL_SECONDS) + timedelta(hours=1)
        assert _datetime.fromisoformat(far_future.expires_at) - effective > timedelta(days=3000)

    async def test_expired_request_with_exhausted_round_is_retired_not_fatal(self, env):
        """The stale-expiry retirement must run BEFORE the round guards: an
        expired leftover whose round is past MAX would otherwise raise
        non-retryable clarification_rounds_exhausted on every later
        execution of the issue, forever (claude P2 on #450)."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        stale_exhausted = _sealed_request(
            created=_datetime.now(_UTC) - timedelta(hours=2),
            ttl_seconds=3600,
            round=hi.MAX_CLARIFICATION_ROUNDS + 1,
            workflow_id=wf_id,
        )
        activities, _calls, investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(stale_exhausted)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is None
        assert result.implement is not None and result.implement.phase == "Succeeded"

    async def test_request_sealed_by_another_execution_is_skipped(self, env):
        """An unexpired leftover request.json sealed by a DIFFERENT dev-loop
        execution must not park this one (claude P2 on #450): the workflow
        retires it by correlation instead of waiting out its TTL on an
        already-answered question."""
        foreign = _sealed_request(
            ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60,
            workflow_id="dev-loop-some-earlier-execution",
        )
        activities, calls, investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(foreign)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is None
        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert calls.count("mctl-agents-investigate") == 1

    async def test_same_workflow_id_leftover_from_a_prior_run_is_retired(self, env):
        """The realistic leftover (claude P2 on #450): `workflow_id_for` is
        deterministic per issue, so execution B of the same issue reads a
        document whose workflow id MATCHES and whose run id is unstamped.
        The `created_at`-vs-start-time discriminator is what retires it."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        leftover = _sealed_request(
            created=_datetime.now(_UTC) - timedelta(days=2),
            ttl_seconds=5 * 86400,  # unexpired: ~3 days of TTL left
            workflow_id=wf_id,  # SAME id — a re-run of the same issue
        )
        activities, calls, investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(leftover)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is None
        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert calls.count("mctl-agents-investigate") == 1

    async def test_rejected_answers_are_pruned_and_do_not_lock_out_the_valid_one(self, env):
        """A full queue of typos must not block the one correct answer
        (claude + agy P2 on #450): rejected payloads are pruned as they are
        rejected, so the cap counts only genuinely pending entries."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        activities, calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(request), None]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            await _wait_for_pending_request(handle, request.request_id)
            limit = dev_loop.HUMAN_INPUT_RESPONSE_QUEUE_LIMIT
            bad = _response_payload(request)
            bad["request_hash"] = "sha256:" + "0" * 64
            for _ in range(limit):
                await handle.signal(DevLoopWorkflow.human_input_response, bad)
            with anyio.fail_after(15):
                while True:
                    state = await handle.query(DevLoopWorkflow.human_input_state)
                    if state.rejected_count == limit:
                        break
                    await asyncio.sleep(0.05)
            assert state.state == "WAITING_FOR_INPUT"
            await handle.signal(DevLoopWorkflow.human_input_response, _response_payload(request))
            with anyio.fail_after(15):
                while calls.count("mctl-agents-investigate") < 2:  # noqa: ASYNC110 — polling a fake's call list; no event to await
                    await asyncio.sleep(0.05)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is not None
        assert result.human_input.outcome == "answered"

    async def test_continuations_accumulate_every_accepted_answer(self, env):
        """Round N's continuation must carry rounds 1..N as a
        `human_input_responses` array — a run that only saw the latest
        answer re-asks earlier questions and the resolved-hash skip then
        leaves them unanswered (claude P2 on #450)."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        first = _sealed_request("Question one?", ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        second = _sealed_request("Question two?", ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60, workflow_id=wf_id)
        params_log: list[dict] = []
        activities, _calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(first), _request_json(second), None],
            investigate_params_log=params_log,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            for request in (first, second):
                await _wait_for_pending_request(handle, request.request_id)
                await handle.signal(DevLoopWorkflow.human_input_response, _response_payload(request))
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.human_input is not None and result.human_input.resume_count == 2
        continuations = [p for p in params_log if "human_input_responses" in p]
        assert len(continuations) == 2
        first_round = _json.loads(continuations[0]["human_input_responses"])
        second_round = _json.loads(continuations[1]["human_input_responses"])
        assert [a["request_id"] for a in first_round] == [first.request_id]
        assert [a["request_id"] for a in second_round] == [first.request_id, second.request_id]

    async def _owner_principal_params(self, env, first_refs: tuple[str, ...]) -> list[dict]:
        """Two answered rounds; round 1 names `first_refs`, round 2 (sealed
        by a continuation) names the login only. Returns the continuations'
        params."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        ttl = hi.MAX_REQUEST_TTL_SECONDS - 60
        first = _sealed_request("Question one?", ttl_seconds=ttl, workflow_id=wf_id, actor_refs=first_refs)
        second = _sealed_request("Question two?", ttl_seconds=ttl, workflow_id=wf_id, round=2)
        params_log: list[dict] = []
        activities, _calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(first), _request_json(second), None],
            investigate_params_log=params_log,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            for request in (first, second):
                await _wait_for_pending_request(handle, request.request_id)
                await handle.signal(DevLoopWorkflow.human_input_response, _response_payload(request))
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await handle.result()
        assert "work_item_owner_principal_id" not in params_log[0]
        continuations = [p for p in params_log if "human_input_responses" in p]
        assert len(continuations) == 2
        return continuations

    async def test_continuations_carry_the_owner_principal_round_one_named(self, env):
        """mctl-agents#684: a continuation runs without the work item, so the
        owner principal round 1 named reaches it as its own param, on every
        later round too."""
        prn = "prn_01JZED00000000000000000000"
        continuations = await self._owner_principal_params(env, ("github:alice", f"principal:{prn}"))
        assert [p.get("work_item_owner_principal_id") for p in continuations] == [prn, prn]

    async def test_a_loop_whose_requests_name_no_principal_carries_none(self, env):
        continuations = await self._owner_principal_params(env, ("github:alice",))
        assert all("work_item_owner_principal_id" not in p for p in continuations)

    async def test_workflow_owned_resume_count_bounds_agent_written_rounds(self, env):
        """Every request claims round=1 (the producer bug the reviewer's P2
        names). The workflow's own resume counter must still stop the loop
        after MAX_CLARIFICATION_ROUNDS accepted answers."""
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        requests = [
            _sealed_request(
                f"Question number {i}?",
                ttl_seconds=hi.MAX_REQUEST_TTL_SECONDS - 60,
                workflow_id=wf_id,
            )
            for i in range(hi.MAX_CLARIFICATION_ROUNDS + 1)
        ]
        activities, _calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_request_json(r) for r in requests]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            for request in requests[: hi.MAX_CLARIFICATION_ROUNDS]:
                await _wait_for_pending_request(handle, request.request_id)
                await handle.signal(
                    DevLoopWorkflow.human_input_response, _response_payload(request)
                )
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()

        cause = excinfo.value.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == "clarification_rounds_exhausted"

    async def test_malformed_request_document_fails_loud_not_wedged(self, env):
        wf_id = f"dev-loop-test-{uuid.uuid4()}"
        request = _sealed_request(workflow_id=wf_id)
        document = request.to_dict()
        document["question"] = "A tampered question?"  # carried hashes no longer match
        activities, _calls, _investigate_ran, _ = _fake_activities(
            released=True,
            human_input_requests=[_json.dumps(document)]
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1"),
                id=wf_id,
                task_queue=TASK_QUEUE,
            )
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()

        cause = excinfo.value.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == "human_input_malformed"


# ---------------------------------------------------------------------------
# Admission (#395, #396): the implement submit goes to its own queue, waits
# there when capacity is taken, requeues when nothing ran, and fails the
# loop honestly when something did.
# ---------------------------------------------------------------------------
def _admission_activities(implement_results, *, seen_queues=None, running=None):
    """Fakes for the admission tests.

    `implement_results` is a list of WorkflowResult (or exceptions) the
    implement submit returns in order; `seen_queues` records which task
    queue each operation ran on; `running` is an optional gate the
    implement fake blocks on so concurrency can be observed.
    """
    seen_queues = seen_queues if seen_queues is not None else {}
    implement_calls: list[str] = []
    records: list[ExecutionRecord] = []
    investigate_ran = anyio.Event()

    @activity.defn(name="resolve_agent_release")
    async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
        return ResolvedRelease(
            agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
        )

    @activity.defn(name="submit_and_wait")
    async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
        seen_queues.setdefault(input.operation, []).append(activity.info().task_queue)
        if input.operation == "mctl-agents-investigate":
            investigate_ran.set()
            return WorkflowResult(workflow_name="investigate-fake", phase="Succeeded")
        if input.operation == "mctl-agents-implement":
            implement_calls.append(activity.info().workflow_id)
            if running is not None:
                await running.enter()
                try:
                    pass
                finally:
                    await running.leave()
            outcome = implement_results[min(len(implement_calls), len(implement_results)) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

    @activity.defn(name="record_execution")
    async def fake_record_execution(record: ExecutionRecord) -> None:
        records.append(record)

    activities = [
        *_canonical_activities(seen_queues=seen_queues),
        fake_resolve_agent_release,
        fake_submit_and_wait,
        fake_record_execution,
        _fake_find_proposal_slug,
        _fake_find_human_input_request_none,
    ]
    return activities, implement_calls, records, investigate_ran


class _Gate:
    """Counts implement fakes inside the critical section and holds them there."""

    def __init__(self) -> None:
        self.inside = 0
        self.peak = 0
        self.entered_total = 0
        self.release = anyio.Event()
        self.changed = anyio.Event()

    async def enter(self) -> None:
        self.inside += 1
        self.entered_total += 1
        self.peak = max(self.peak, self.inside)
        self.changed.set()
        await self.release.wait()

    async def leave(self) -> None:
        self.inside -= 1


def _implement_result(phase="Succeeded", *, ran=True, implementer_phase=None, finalization=None):
    return WorkflowResult(
        workflow_name="mctl-agents-implement-fake",
        phase=phase,
        implementer_ran=ran,
        implementer_phase=implementer_phase or ("Succeeded" if phase == "Succeeded" else "Failed"),
        finalization_phase=finalization,
    )


async def _start_and_approve(env, issue_number: int):
    handle = await env.client.start_workflow(
        DevLoopWorkflow.run,
        IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue_number}"),
        id=f"dev-loop-admission-{issue_number}-{uuid.uuid4()}",
        task_queue=TASK_QUEUE,
    )
    return handle


class _FakeArgoMutex:
    """Models the real `mctl-agents-proposal-claims` mutex (#418): `width`
    slots, and a submit that finds no free slot is killed by its
    `activeDeadlineSeconds` while still queued on the lock — the
    2026-09-19 shape — rather than waiting for one. `max_concurrent` is
    the highest number of submits this fake ever saw INSIDE the section at
    once, which is what the admission binding (N <= mutex width) exists to
    keep at or below `width`.
    """

    def __init__(self, width: int) -> None:
        self.width = width
        self.current = 0
        self.max_concurrent = 0
        self.killed = 0

    async def run(self) -> WorkflowResult:
        if self.current >= self.width:
            self.killed += 1
            return WorkflowResult(
                workflow_name="mctl-agents-implement-fake",
                phase="Failed",
                implementer_ran=False,
                pre_start_reason="lock_wait",
            )
        self.current += 1
        self.max_concurrent = max(self.max_concurrent, self.current)
        try:
            # A real submission holds the lock for tens of minutes; a
            # cooperative yield here is enough to let a SECOND admitted
            # activity actually overlap in this event loop if admission
            # were not bounding concurrency — which is exactly the
            # condition this fake exists to catch.
            await anyio.sleep(0.05)
            return WorkflowResult(
                workflow_name="mctl-agents-implement-fake",
                phase="Succeeded",
                implementer_ran=True,
                implementer_phase="Succeeded",
            )
        finally:
            self.current -= 1


def _admission_activities_with_fake_mutex(mutex: _FakeArgoMutex, *, seen_queues=None):
    """Like `_admission_activities`, but the implement fake is backed by a
    `_FakeArgoMutex` instead of a fixed result list — for T4's burst replay."""
    seen_queues = seen_queues if seen_queues is not None else {}
    implement_calls: list[str] = []
    records: list[ExecutionRecord] = []

    @activity.defn(name="resolve_agent_release")
    async def fake_resolve_agent_release(agent: str, environment: str) -> ResolvedRelease | None:
        return ResolvedRelease(
            agent=agent, environment=environment, version="1.0.0", image_ref="ghcr.io/x@sha256:aaa"
        )

    @activity.defn(name="submit_and_wait")
    async def fake_submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
        seen_queues.setdefault(input.operation, []).append(activity.info().task_queue)
        if input.operation == "mctl-agents-investigate":
            return WorkflowResult(workflow_name="investigate-fake", phase="Succeeded")
        if input.operation == "mctl-agents-implement":
            implement_calls.append(activity.info().workflow_id)
            return await mutex.run()
        return WorkflowResult(workflow_name=f"{input.operation}-fake", phase="Succeeded")

    @activity.defn(name="record_execution")
    async def fake_record_execution(record: ExecutionRecord) -> None:
        records.append(record)

    activities = [
        *_canonical_activities(),
        fake_resolve_agent_release,
        fake_submit_and_wait,
        fake_record_execution,
        _fake_find_proposal_slug,
        _fake_find_human_input_request_none,
    ]
    return activities, implement_calls, records


class TestImplementationAdmission:
    async def test_only_the_implement_submit_routes_to_the_admission_queue(self, env):
        """Investigate and approve stay on exec; implement alone goes to the
        admission queue. Read off `activity.info().task_queue` — the one
        place routing is visible from inside a test worker."""
        seen: dict[str, list[str]] = {}
        activities, _calls, _records, investigate_ran = _admission_activities(
            [_implement_result()], seen_queues=seen
        )
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await _start_and_approve(env, 1)
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()

        assert result.implement is not None and result.implement.succeeded
        assert seen["mctl-agents-implement"] == [IMPLEMENTATION_TASK_QUEUE]
        assert seen["mctl-agents-investigate"] == [EXECUTION_TASK_QUEUE]
        assert seen["delegated-approve"] == [EXECUTION_TASK_QUEUE]

    async def test_a_burst_of_approvals_is_admitted_n_at_a_time(self, env):
        """The 2026-09-19 incident as a regression test (#395 DoD).

        Nine loops approved at once: exactly N implement submits start (N
        is whatever `implementation_max_concurrent_activities()` — the
        production default, bound to the Argo mutex width by #418 — is
        configured to be), the rest stay Scheduled in Temporal — no submit
        fake runs for them, which in production is "no Argo workflow
        exists" — and as the gate opens the rest drain with no
        intervention. The wait costs no execution budget: nothing here
        times out.
        """
        n = implementation_max_concurrent_activities()
        gate = _Gate()
        seen: dict[str, list[str]] = {}
        activities, calls, _records, _ = _admission_activities(
            [_implement_result()], seen_queues=seen, running=gate
        )
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handles = [await _start_and_approve(env, 100 + i) for i in range(9)]
            for handle in handles:
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})

            # Wait until the pool is full, then hold there long enough for a
            # fourth to start if admission were not working.
            with anyio.fail_after(60):
                while gate.inside < n:
                    gate.changed = anyio.Event()
                    await gate.changed.wait()
            await asyncio.sleep(3)
            assert gate.inside == n
            assert gate.entered_total == n, "a queued loop submitted while the pool was full"
            assert len(calls) == n

            gate.release.set()
            results = [await handle.result() for handle in handles]

        assert all(r.implement is not None and r.implement.succeeded for r in results)
        assert gate.peak == n
        assert len(calls) == 9
        assert seen["mctl-agents-implement"] == [IMPLEMENTATION_TASK_QUEUE] * 9

    async def test_a_burst_replays_the_2026_09_19_shape_and_kills_no_run(self, env):
        """T4 (#418): the 00:12-00:31Z burst, replayed against a fake Argo
        that enforces the REAL mutex width and kills any implement submit
        it finds still queued on the lock — the deadline-vs-lock-wait shape
        the incident was made of, not just an admission-pool count.

        With N bound to `argo_admission_width()` (the production default
        after #418), admission alone keeps concurrency at or below the
        mutex width, so the fake never has to kill anything: the surplus
        queues as `Scheduled` in Temporal instead of reaching Argo at all.
        That is the acceptance criterion this proposal exists for — "no run
        is killed before it has executed" — asserted against a fake that
        can actually kill one if the binding ever regresses.
        """
        n = implementation_max_concurrent_activities()
        mutex_width = argo_admission_width()
        assert mutex_width is not None and n <= mutex_width, (
            "N must not exceed the Argo mutex width — #418's binding is what this test relies on"
        )

        mutex = _FakeArgoMutex(width=mutex_width)
        seen: dict[str, list[str]] = {}
        activities, calls, _records = _admission_activities_with_fake_mutex(mutex, seen_queues=seen)
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handles = [await _start_and_approve(env, 300 + i) for i in range(6)]
            for handle in handles:
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            results = [await handle.result() for handle in handles]
            states = [await handle.query(DevLoopWorkflow.implement_execution) for handle in handles]

        assert all(r.implement is not None and r.implement.succeeded for r in results)
        assert all(state.outcome == "success" for state in states)
        assert len(calls) == 6, "no run should have needed a pre-start requeue"
        assert mutex.killed == 0, "admission let more submits reach the fake mutex than it could hold"
        assert mutex.max_concurrent <= mutex_width
        assert seen["mctl-agents-implement"] == [IMPLEMENTATION_TASK_QUEUE] * 6

    async def test_a_pre_start_failure_is_requeued_without_an_attempt(self, env):
        """An implementer that never ran is resubmitted, and the loop then
        completes on the second submit. Two execution records, because
        both Argo workflows existed; one attempt, because only one ran."""
        activities, calls, records, investigate_ran = _admission_activities(
            [_implement_result("Failed", ran=False), _implement_result()]
        )
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await _start_and_approve(env, 2)
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()
            state = await handle.query(DevLoopWorkflow.implement_execution)

        assert result.implement is not None and result.implement.succeeded
        assert len(calls) == 2
        assert [r.phase for r in records if r.agent == "implementer"] == ["Failed", "Succeeded"]
        # #418: the durable record distinguishes the queued-and-killed
        # attempt from the one that ran, and a success carries no reason.
        assert [r.outcome for r in records if r.agent == "implementer"] == ["pre_start", "success"]
        assert [r.pre_start_reason for r in records if r.agent == "implementer"] == ["unknown", ""]
        assert state.stage == "implementer"
        assert state.prestart_requeues == 1
        assert state.outcome == "success"
        assert state.pre_start_reason is None

    async def test_pre_start_requeues_are_bounded(self, env):
        activities, calls, _records, investigate_ran = _admission_activities(
            [_implement_result("Failed", ran=False)]
        )
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await _start_and_approve(env, 3)
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()

        assert len(calls) == 1 + dev_loop.MAX_PRESTART_REQUEUES
        cause = excinfo.value.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == "ImplementationNotStarted"
        # #418: an unreadable node graph (the fake's default) must render
        # as "unknown" in the error, never as "unscheduled".
        assert "unknown" in cause.message

    @pytest.mark.parametrize(
        ("result", "error_type"),
        [
            (_implement_result("Failed", ran=True), "ImplementationFailed"),
            (
                _implement_result("Failed", ran=True, implementer_phase="Succeeded", finalization="Failed"),
                "ImplementationFinalizationFailed",
            ),
            # No node graph: unknown is treated as a run, never requeued.
            (WorkflowResult(workflow_name="legacy", phase="Failed"), "ImplementationFailed"),
        ],
        ids=["execution", "finalization", "unknown"],
    )
    async def test_an_implementer_that_ran_and_failed_fails_the_loop(self, env, result, error_type):
        """Completed-with-Failed-inside is what hid six lost proposals. The
        loop's terminal status now says what happened, typed by layer."""
        activities, calls, records, investigate_ran = _admission_activities([result])
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await _start_and_approve(env, 4)
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with pytest.raises(WorkflowFailureError) as excinfo:
                await handle.result()
            state = await handle.query(DevLoopWorkflow.implement_execution)

        assert len(calls) == 1, "an implementer that ran must never be resubmitted"
        cause = excinfo.value.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == error_type
        # The execution record was still written before the loop failed.
        assert [r.phase for r in records if r.agent == "implementer"] == ["Failed"]
        assert state.outcome in ("execution", "finalization")


# ---------------------------------------------------------------------------
# mctl-agents#404 v2: bound the merge watch's history with continue_as_new.
# ---------------------------------------------------------------------------
class _FakeContinueAsNewInfo:
    """Stands in for `workflow.info()` inside `_merge_watch_hop_suggested`'s
    unit tests -- only the two methods that function reads."""

    def __init__(self, *, suggested: bool, history_length: int) -> None:
        self._suggested = suggested
        self._history_length = history_length

    def is_continue_as_new_suggested(self) -> bool:
        return self._suggested

    def get_current_history_length(self) -> int:
        return self._history_length


class TestMergeWatchHopPredicate:
    """T8: direct unit tests on a bare `_bare_loop()` with a
    monkeypatched `dev_loop.workflow`, the `TestTickSettling` pattern --
    exercising `_merge_watch_hop_suggested`'s safety rails without a real
    Temporal worker."""

    def test_no_hop_before_one_completed_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            dev_loop.workflow, "info", lambda: _FakeContinueAsNewInfo(suggested=True, history_length=999_999)
        )
        wf = _bare_loop()
        assert wf._merge_watch_hop_suggested(polls_this_run=0, tick_task=None, hops=0) is False

    async def test_no_hop_with_an_in_flight_tick(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            dev_loop.workflow, "info", lambda: _FakeContinueAsNewInfo(suggested=True, history_length=999_999)
        )
        wf = _bare_loop()

        async def never_finishes() -> None:
            await asyncio.sleep(3600)

        tick_task = asyncio.create_task(never_finishes())
        try:
            await asyncio.sleep(0)  # let it actually start
            assert not tick_task.done()
            assert wf._merge_watch_hop_suggested(polls_this_run=5, tick_task=tick_task, hops=0) is False
        finally:
            tick_task.cancel()
            try:
                await tick_task
            except asyncio.CancelledError:
                pass

    def test_no_hop_past_max_hops(
        self, monkeypatch: pytest.MonkeyPatch, tick_logger: logging.Logger, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            dev_loop.workflow, "info", lambda: _FakeContinueAsNewInfo(suggested=True, history_length=999_999)
        )
        wf = _bare_loop()
        with caplog.at_level(logging.ERROR, logger=tick_logger.name):
            hopped = wf._merge_watch_hop_suggested(
                polls_this_run=5, tick_task=None, hops=MERGE_WATCH_MAX_HOPS
            )
        assert hopped is False
        assert "already hopped" in caplog.text

    def test_no_hop_while_abandoned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            dev_loop.workflow, "info", lambda: _FakeContinueAsNewInfo(suggested=True, history_length=999_999)
        )
        wf = _bare_loop()
        wf._abandoned = True
        assert wf._merge_watch_hop_suggested(polls_this_run=5, tick_task=None, hops=0) is False

    def test_hop_when_only_the_server_suggestion_is_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`is_continue_as_new_suggested` is a METHOD, not a property --
        this pins that the predicate calls it rather than reading a bound
        method object (always truthy)."""
        monkeypatch.setattr(
            dev_loop.workflow, "info", lambda: _FakeContinueAsNewInfo(suggested=True, history_length=0)
        )
        wf = _bare_loop()
        assert wf._merge_watch_hop_suggested(polls_this_run=5, tick_task=None, hops=0) is True

    def test_hop_when_only_the_local_history_floor_is_crossed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            dev_loop.workflow,
            "info",
            lambda: _FakeContinueAsNewInfo(
                suggested=False, history_length=dev_loop.MERGE_WATCH_HISTORY_FLOOR
            ),
        )
        wf = _bare_loop()
        assert wf._merge_watch_hop_suggested(polls_this_run=5, tick_task=None, hops=0) is True

    def test_no_hop_below_both_signals(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            dev_loop.workflow,
            "info",
            lambda: _FakeContinueAsNewInfo(
                suggested=False, history_length=dev_loop.MERGE_WATCH_HISTORY_FLOOR - 1
            ),
        )
        wf = _bare_loop()
        assert wf._merge_watch_hop_suggested(polls_this_run=5, tick_task=None, hops=0) is False


class TestMergeWatchAbandonGuard:
    """T5a, plus the round-2 P2 fix (claude + agy against commit 0e4bcf1):
    a carried abandon must not erase the PR state a PREVIOUS run already
    observed, AND must not skip `_watch_pr`'s `finally` -- the block that
    releases the lifecycle-ownership claim a hop kept held. The
    resume-carrying case now falls through into the `while`/`try`/`finally`
    machinery (its own `not self._abandoned` loop condition is what ends it
    immediately), so it needs a real Temporal worker to supply
    `workflow.now()`/`workflow.patched()`/the ownership activity -- see
    `test_carried_abandon_releases_the_ownership_claim` below. Only the
    resume=None case is still reachable with no workflow context at all
    (that call shape is dead in production; see `_watch_pr`'s docstring),
    so `test_unpatched_non_resume_abandon_guard_still_returns_none` keeps
    driving it directly on a bare instance."""

    pytestmark = pytest.mark.anyio

    async def test_carried_abandon_releases_the_ownership_claim(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A resumed run (`issue.resume is not None`) whose carried
        `abandoned` is already True on entry must still run `_watch_pr`'s
        `finally`: `self._owned_entity_id`/`track_ownership` are rehydrated
        by `_resume_merge_watch` before `_watch_pr` is ever called, exactly
        as they would be for a resume that is NOT already abandoned, so the
        relinquishing write must land here too. Asserted the same way
        `test_no_ownership_churn_across_a_hop` asserts the absence of one:
        by inspecting the captured `ownership_ops`."""
        activities, _calls, _investigate_ran, ownership_ops = _fake_activities(released=True)
        carried_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        resume = MergeWatchResume(
            service="mctl-telegram",
            slug="issue-1-x",
            deadline="2026-01-01T00:00:00Z",
            last_pr=carried_pr,
            track_ownership=True,
            owned_entity_id=f"{MERGED_PR.repo}#{MERGED_PR.number}",
            owner_epoch=1,
            abandoned=True,
            abandon_reason="operator cleanup",
            investigate=WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase="Succeeded"),
            implement=WorkflowResult(workflow_name="mctl-agents-implement-fake", phase="Succeeded"),
            approve=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded"),
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/963", resume=resume
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                result = await handle.result()

        # The guard took the resume path (task 5a): the carried PR state
        # survives, it is not erased to None.
        assert result.pr == carried_pr
        assert result.ended == "abandoned: operator cleanup"
        # The fix under test: the ownership claim was released, not
        # orphaned. A hop skips this write on purpose (`hopping=True`); an
        # abandon -- carried or not -- must not.
        release_ops = [
            op for op in ownership_ops if op.op in ("release", "terminal")
        ]
        assert len(release_ops) == 1, f"expected exactly one relinquishing write, got {ownership_ops}"
        assert release_ops[0].op == "release"
        assert release_ops[0].entity_id == f"{MERGED_PR.repo}#{MERGED_PR.number}"
        assert release_ops[0].epoch == 1

    async def test_unpatched_non_resume_abandon_guard_still_returns_none(self) -> None:
        """The pre-existing (non-resume) path is unchanged: nothing was
        carried, so there is nothing to preserve and the guard still
        answers None exactly as it did before this change."""
        wf = _bare_loop()
        wf._abandoned = True
        outcome = await wf._watch_pr("mctl-telegram", "issue-1-x")
        assert outcome.last is None
        assert outcome.resume is None


def _continued_resume_inputs(history: Any) -> list[dict[str, Any]]:
    """The `IssueRef.resume` payloads of every ContinuedAsNew event in a history."""
    from temporalio.converter import DataConverter

    converter = DataConverter.default.payload_converter
    out: list[dict[str, Any]] = []
    for event in history.events:
        if not event.HasField("workflow_execution_continued_as_new_event_attributes"):
            continue
        for payload in event.workflow_execution_continued_as_new_event_attributes.input.payloads:
            out.append(converter.from_payload(payload)["resume"])
    return out


class TestMergeWatchTerminalReconcileCarry:
    """#1021 M2b-1b T2: `terminal_reconcile` crosses a hop verbatim, and the
    absolute deadline is never recomputed."""

    pytestmark = pytest.mark.anyio

    async def test_hop_carries_the_flag_and_the_absolute_deadline(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, MERGED_PR]
        )
        deadline = "2099-01-01T00:00:00Z"
        resume = MergeWatchResume(
            service="mctl-telegram",
            slug="issue-1-x",
            deadline=deadline,
            terminal_reconcile=True,
            investigate=WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase="Succeeded"),
            implement=WorkflowResult(workflow_name="mctl-agents-implement-fake", phase="Succeeded"),
            approve=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded"),
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1037", resume=resume),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await handle.result()
            first = env.client.get_workflow_handle(handle.id, run_id=handle.result_run_id)
            carried = _continued_resume_inputs(await first.fetch_history())

        assert carried, "the forced floor must have produced a hop"
        assert carried[0]["terminal_reconcile"] is True
        assert carried[0]["deadline"] == deadline

    async def test_fresh_watch_carries_what_patched_returned(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1038"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(30):
                await handle.result()
            first = env.client.get_workflow_handle(handle.id, run_id=handle.first_execution_run_id)
            carried = _continued_resume_inputs(await first.fetch_history())

        assert carried and carried[0]["terminal_reconcile"] is True

    def test_a_record_without_the_key_decodes_false(self) -> None:
        assert MergeWatchResume(service="s", slug="x", deadline="2099-01-01T00:00:00Z").terminal_reconcile is False


class TestCanonicalExecutionAcrossAHop:
    """agents ch. 9: a canonical loop's own `we_` that is still open at a
    merge-watch hop (its end at the approve flip did not land) is carried to
    the next run and ended there. Before, the hop dropped `canonical_open`,
    the pending phase and the engine ref, `run`'s exit never sees a
    continue-as-new, and the `we_` stayed non-terminal for good."""

    pytestmark = pytest.mark.anyio

    async def _run_hopping_loop_whose_flip_end_did_not_land(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[list[AdvanceInput], list[AdvanceInput], list[Any]]:
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        attempts: list[AdvanceInput] = []
        landed: list[AdvanceInput] = []

        @activity.defn(name="advance_dispatched_execution")
        async def flaky_advance(inp: AdvanceInput) -> str:
            attempts.append(inp)
            if len(attempts) <= 10:  # the flip end's whole retry policy
                raise ApplicationError("mctl-api down")
            landed.append(inp)
            return "execution-existing we_test_own"

        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo, number=MERGED_PR.number,
            state="OPEN", head_sha="deadbeef",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, MERGED_PR]
        )
        activities = [
            a for a in activities if getattr(a, "__temporal_activity_definition").name != "advance_dispatched_execution"
        ]
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[*activities, flaky_advance],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1069"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(60):
                await handle.result()
            histories = []
            run_id: str | None = handle.first_execution_run_id
            while run_id:
                run = env.client.get_workflow_handle(handle.id, run_id=run_id)
                history = await run.fetch_history()
                histories.append(history)
                run_id = None
                for event in history.events:
                    if event.HasField("workflow_execution_continued_as_new_event_attributes"):
                        run_id = event.workflow_execution_continued_as_new_event_attributes.new_execution_run_id
        return attempts, landed, histories

    async def test_the_open_we_is_carried_and_ended_by_the_next_run(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts, landed, histories = await self._run_hopping_loop_whose_flip_end_did_not_land(env, monkeypatch)

        assert len(histories) >= 2, "the forced floor must have produced a hop"
        carried = _continued_resume_inputs(histories[0])
        own_ref = attempts[0].engine_ref
        assert own_ref.endswith(f"#run_{histories[0].run_id}")
        assert carried[0]["canonical_open"] is True
        assert carried[0]["canonical_pending_phase"] == "Succeeded"
        assert carried[0]["own_engine_ref"] == own_ref
        assert carried[0]["canonical_execution"]
        # Ended exactly once, by the continued run, with the investigator's
        # phase and under the FIRST run's engine ref (never re-derived).
        assert [(a.phase, a.engine_ref) for a in landed] == [("Succeeded", own_ref)]
        assert {a.phase for a in attempts} == {"Succeeded"}
        # Nothing left open to carry on the next hop.
        for later in carried[1:]:
            assert later["canonical_open"] is False

    async def test_the_hop_chain_replays_under_the_same_code(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from temporalio.worker import Replayer

        _attempts, _landed, histories = await self._run_hopping_loop_whose_flip_end_did_not_land(env, monkeypatch)
        assert len(histories) >= 2
        replayer = Replayer(workflows=[DevLoopWorkflow], workflow_runner=UnsandboxedWorkflowRunner())
        for history in histories:
            await replayer.replay_workflow(history)

    async def test_a_carried_open_we_is_ended_before_the_watch_runs(self, env) -> None:
        """Ended at the start of the continued run, not when its watch ends
        (days later): the `we_` blocks its work item until it ends."""
        advances: list[AdvanceInput] = []
        advanced = anyio.Event()

        @activity.defn(name="advance_dispatched_execution")
        async def recording_advance(inp: AdvanceInput) -> str:
            advances.append(inp)
            advanced.set()
            return "execution-existing we_carried"

        open_pr = PRState(
            found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo, number=MERGED_PR.number,
            state="OPEN", head_sha="deadbeef",
        )
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(released=True, pr_states=[open_pr])
        activities = [
            a for a in activities if getattr(a, "__temporal_activity_definition").name != "advance_dispatched_execution"
        ]
        resume = MergeWatchResume(
            service="mctl-telegram",
            slug="issue-1-x",
            deadline="2099-01-01T00:00:00Z",
            work_item_id="wi_carried",
            canonical_open=True,
            canonical_execution="we_carried",
            canonical_pending_phase="Succeeded",
            canonical_end_phase="Succeeded",
            own_engine_ref="dev-loop-earlier#run_earlier",
            investigate=WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase="Succeeded"),
            implement=WorkflowResult(workflow_name="mctl-agents-implement-fake", phase="Succeeded"),
            approve=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded"),
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=[*activities, recording_advance],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1069", resume=resume),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(15):
                await advanced.wait()
            # The watch is still running: the end did not wait for it.
            assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
            context = await handle.query(DevLoopWorkflow.work_context)
            await handle.signal(DevLoopWorkflow.abandon, "test done")
            with anyio.fail_after(30):
                await handle.result()

        assert [(a.phase, a.engine_ref, a.work_item_id) for a in advances] == [
            ("Succeeded", "dev-loop-earlier#run_earlier", "wi_carried")
        ]
        assert context.canonical_open is False
        assert context.canonical_execution_id == "we_carried"

    async def test_a_record_without_the_fields_schedules_no_advance(self, env) -> None:
        """Every hop recorded before these fields existed: decodes closed,
        and the continued run advances nothing, as it did then."""
        from temporalio.converter import DataConverter

        converter = DataConverter.default.payload_converter
        legacy = converter.to_payload(
            {"service": "mctl-telegram", "slug": "issue-1-x", "deadline": "2099-01-01T00:00:00Z"}
        )
        decoded = converter.from_payload(legacy, MergeWatchResume)
        assert (decoded.canonical_open, decoded.own_engine_ref, decoded.canonical_pending_phase) == (False, "", "")

        advances: list[AdvanceInput] = []
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[MERGED_PR], advance_log=advances
        )
        resume = dataclasses.replace(
            decoded,
            investigate=WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase="Succeeded"),
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1069", resume=resume),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await handle.result()
        assert advances == []


class TestMergeWatchFoundHelpers:
    """#1021 M2b-1b T3/T4: the extracted found-branch helpers and the
    per-run record."""

    pytestmark = pytest.mark.anyio

    def _watch(self, *, track_ownership: bool = True) -> Any:
        return dev_loop._MergeWatchRun(
            last=None,
            polls_without_pr=3,
            terminal_status_polls=2,
            saw_open_pr=False,
            track_ownership=track_ownership,
            poll_index=0,
            terminal_reconcile=False,
        )

    async def test_apply_found_state_for_an_open_pr(self) -> None:
        wf = _bare_loop()
        tracked: list[PRState] = []

        async def fake_track(state: PRState) -> None:
            tracked.append(state)

        wf._track_ownership = fake_track  # type: ignore[method-assign]
        watch = self._watch()
        state = PRState(found=True, repo="o/r", number=5, state="OPEN", head_sha="abc")
        before = wf._poll_index_for_heartbeat
        await wf._apply_found_state(state, watch)
        assert watch.last is state and wf._last_pr is state
        assert watch.polls_without_pr == 0 and watch.terminal_status_polls == 0
        assert watch.saw_open_pr is True
        assert wf._poll_index_for_heartbeat == before + 1
        assert tracked == [state]

    async def test_apply_found_state_for_a_merged_pr_does_not_set_saw_open_pr(self) -> None:
        wf = _bare_loop()

        async def fake_track(state: PRState) -> None:
            return None

        wf._track_ownership = fake_track  # type: ignore[method-assign]
        watch = self._watch()
        await wf._apply_found_state(PRState(found=True, repo="o/r", number=5, state="MERGED"), watch)
        assert watch.saw_open_pr is False

    async def test_terminal_claim_writes_once_only_when_owned(self) -> None:
        wf = _bare_loop()
        writes: list[str] = []
        finished: list[str] = []

        async def fake_ownership(op: str, **_kw: Any) -> Any:
            writes.append(op)
            return None

        wf._ownership = fake_ownership  # type: ignore[method-assign]
        wf._finish_claim = lambda op, *_a: finished.append(op)  # type: ignore[method-assign]
        state = PRState(found=True, repo="o/r", number=5, state="MERGED", head_sha="abc")

        wf._owned_entity_id = ""
        await wf._terminal_claim(state, self._watch())
        wf._owned_entity_id = "o/r#5"
        await wf._terminal_claim(state, self._watch(track_ownership=False))
        assert writes == [] and finished == []

        await wf._terminal_claim(state, self._watch())
        assert writes == ["terminal"] and finished == ["terminal"]

    def test_merge_watch_run_shape(self) -> None:
        params = dev_loop._MergeWatchRun.__dataclass_params__  # type: ignore[attr-defined]
        assert params.frozen is False
        assert [f.name for f in dataclasses.fields(dev_loop._MergeWatchRun)] == [
            "last",
            "polls_without_pr",
            "terminal_status_polls",
            "saw_open_pr",
            "track_ownership",
            "poll_index",
            "terminal_reconcile",
            "tick_task",
            "gate_task",
        ]
        assert "_MergeWatchRun" not in {f.name for f in dataclasses.fields(MergeWatchResume)}


class TestMergeWatchContinueAsNew:
    """T2/T3/T5/T7: end-to-end merge-watch hops through a real Temporal
    worker. `MERGE_WATCH_HISTORY_FLOOR` is forced low so a hop is
    deterministic without actually growing a history to 4096 events; the
    worker runs unsandboxed so that monkeypatch is visible to the workflow
    code (the sandbox otherwise re-executes dev_loop.py in an isolated
    module copy the test process cannot reach -- confirmed empirically,
    not assumed)."""

    def test_issue_ref_decodes_as_a_single_argument(self) -> None:
        """T2: `run`'s decoded argument list stays [IssueRef] on every
        start -- external or continued -- because `resume` is a defaulted
        FIELD on IssueRef, not a second parameter on `run`. This is the
        exact claim the superseded slug's implementation (PR #437) got
        wrong."""
        from temporalio.workflow._definition import _Definition

        defn = _Definition.from_class(DevLoopWorkflow)
        assert defn is not None
        assert defn.arg_types == [IssueRef]

        ref = IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/1")
        assert ref.resume is None

    async def test_forced_hop_still_reaches_merged_with_full_results(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """T3: a watch forced to hop repeatedly still ends on MERGED, and
        the final DevLoopResult carries the investigate/implement/approve
        results produced by the very first run."""
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/960"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(30):
                result = await handle.result()

        assert result.pr is not None and result.pr.state == "MERGED"
        assert result.investigate is not None and result.investigate.phase == "Succeeded"
        assert result.implement is not None and result.implement.phase == "Succeeded"
        assert result.approve is not None and result.approve.phase == "Succeeded"
        assert result.ended == ""

    async def test_work_context_survives_a_merge_watch_hop(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """mctlhq/mctl-agents#267: the work-context binding must cross the
        continue_as_new boundary. Both hop sites fold it into
        MergeWatchResume (`_carry_work_context`) and `_resume_merge_watch`
        rehydrates it, so after forced hops the `work_context` query on the
        FINAL run of the chain still answers the binding the first run
        seeded — instead of resetting to empty, which would also make the
        `work-item-mismatch` guard vacuous and forget
        `_seen_execution_ids`."""
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        activities, _calls, investigate_ran, _ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/964",
                    work_item_id="wi-hop-1",
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approver": "alice", "approval_ref": "aar_test"})
            with anyio.fail_after(30):
                result = await handle.result()

            state = await handle.query(DevLoopWorkflow.work_context)

        assert result.pr is not None and result.pr.state == "MERGED"
        # The seeded execution #1 survived the hops the low floor forced.
        assert state.work_item_id == "wi-hop-1"
        assert [e.sequence for e in state.executions] == [1]
        assert state.executions[0].execution_id

    async def test_carried_work_context_is_rehydrated_on_a_resumed_run(self, env) -> None:
        """The rehydration half in isolation: a resume record carrying a
        full work-context binding (two executions, a rejection, a telegram
        baseline) must answer verbatim from the continued run's
        `work_context` query — the fields `_resume_merge_watch` assigns,
        not `__init__`'s empty defaults."""
        activities, _calls, _investigate_ran, _ownership_ops = _fake_activities(released=True)
        carried_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        resume = MergeWatchResume(
            service="mctl-telegram",
            slug="issue-1-x",
            deadline="2026-01-01T00:00:00Z",
            last_pr=carried_pr,
            abandoned=True,
            abandon_reason="operator cleanup",
            investigate=WorkflowResult(workflow_name="mctl-agents-investigate-fake", phase="Succeeded"),
            implement=WorkflowResult(workflow_name="mctl-agents-implement-fake", phase="Succeeded"),
            approve=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded"),
            work_item_id="wi-9",
            executions=(
                ExecutionRef(
                    execution_id="e1",
                    sequence=1,
                    surface=SurfaceRef(kind="github"),
                    actor=ActorRef(kind="agent"),
                ),
                ExecutionRef(
                    execution_id="e2",
                    sequence=2,
                    surface=SurfaceRef(kind="telegram"),
                    actor=ActorRef(kind="human", actor_id="bob"),
                    surface_transition=True,
                ),
            ),
            seen_execution_ids=("e1", "e2"),
            current_surface=SurfaceRef(kind="telegram"),
            current_actor=ActorRef(kind="human", actor_id="bob"),
            resume_rejections=(
                ResumeRejection(execution_id="e9", work_item_id="wi-other", reason="work-item-mismatch"),
            ),
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(
                    issue_url="https://github.com/mctlhq/mctl-telegram/issues/965",
                    work_item_id="wi-9",
                    resume=resume,
                ),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await handle.result()

            state = await handle.query(DevLoopWorkflow.work_context)

        assert state.work_item_id == "wi-9"
        assert [e.execution_id for e in state.executions] == ["e1", "e2"]
        assert state.executions[1].surface_transition is True
        assert state.last_surface == SurfaceRef(kind="telegram")
        assert state.last_actor == ActorRef(kind="human", actor_id="bob")
        assert [r.reason for r in state.resume_rejections] == ["work-item-mismatch"]

    async def test_deadline_is_carried_not_recomputed_across_hops(
        self, env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """T3 follow-up (codex P2): the ADR addendum calls "the deadline is
        an INPUT, not a recomputation" the first load-bearing property of
        this change, but nothing pinned it -- every other test here would
        pass unchanged if `_watch_pr` recomputed
        `workflow.now() + MERGE_WATCH_DEADLINE` on every resume instead of
        carrying `resume.deadline`, which is exactly the regression that
        turns a bounded 14-day watch into an unbounded one.

        Forces both the history floor (a hop after every single poll) and
        the deadline itself down to a few poll intervals, then feeds a PR
        that never resolves to a terminal state and counts how many times
        `get_pr_state` is actually called. A 40-minute deadline at the
        15-minute fast-cadence poll interval allows at most 3 polls (t=0,
        15, 30) before the watch ends at t=45 -- a per-hop recomputation
        instead keeps the deadline 40 minutes ahead of "now" on every one
        of the up to MERGE_WATCH_MAX_HOPS=16 hops this low floor forces,
        which blows a generous bound wide open long before the watch would
        ever end on its own."""
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_DEADLINE", timedelta(minutes=40))
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        base_activities, _calls, investigate_ran, _ownership_ops = _fake_activities(released=True)
        poll_count = {"n": 0}

        @activity.defn(name="get_pr_state")
        async def fake_get_pr_state_counting_open(service: str, slug: str) -> PRState:
            poll_count["n"] += 1
            return open_pr

        activities = [a for a in base_activities if getattr(a, "__name__", "") != "fake_get_pr_state"]
        activities.append(fake_get_pr_state_counting_open)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/962"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(30):
                result = await handle.result()

        assert result.pr is not None and result.pr.state == "OPEN"
        assert result.ended == ""
        assert poll_count["n"] <= 5

    async def test_abandon_beats_a_pending_hop(self, env, monkeypatch: pytest.MonkeyPatch) -> None:
        """T5: an `abandon` signal must win a race with the hop predicate.
        The history floor is forced low enough that a hop would otherwise
        be certain on the very next poll boundary -- and it must never
        fire once the watch is abandoned."""
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        base_activities, _calls, investigate_ran, ownership_ops = _fake_activities(released=True)
        first_poll = anyio.Event()

        @activity.defn(name="get_pr_state")
        async def fake_get_pr_state_sticky_open(service: str, slug: str) -> PRState:
            first_poll.set()
            return open_pr

        activities = [a for a in base_activities if getattr(a, "__name__", "") != "fake_get_pr_state"]
        activities.append(fake_get_pr_state_sticky_open)

        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/961"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(10):
                await first_poll.wait()
            await handle.signal(DevLoopWorkflow.abandon, "operator cleanup during a pending hop")
            with anyio.fail_after(30):
                result = await handle.result()

        assert result.ended.startswith("abandoned:")
        assert "operator cleanup during a pending hop" in result.ended
        assert result.pr is not None and result.pr.state == "OPEN"
        # The abandon path RELEASES the ownership row -- a hop never would
        # have (see TestMergeWatchOwnershipAcrossHops below). Seeing a
        # release here is evidence the hop the low floor made imminent
        # never actually fired.
        assert any(op.op == "release" for op in ownership_ops)

    async def test_no_ownership_churn_across_a_hop(self, env, monkeypatch: pytest.MonkeyPatch) -> None:
        """T7: hopping must never release or terminal the lifecycle claim
        -- only the watch's genuine end (here, the PR merging) may. The
        epoch carried after the hop(s) must equal the one acquired before
        them."""
        monkeypatch.setattr(dev_loop, "MERGE_WATCH_HISTORY_FLOOR", 1)
        open_pr = PRState(
            found=True,
            pr_url=MERGED_PR.pr_url,
            repo=MERGED_PR.repo,
            number=MERGED_PR.number,
            state="OPEN",
            head_sha="deadbeef",
        )
        activities, _calls, investigate_ran, ownership_ops = _fake_activities(
            released=True, pr_states=[open_pr, open_pr, open_pr, MERGED_PR]
        )
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[DevLoopWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url="https://github.com/mctlhq/mctl-telegram/issues/962"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(30):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(30):
                result = await handle.result()
            claim = await handle.query(DevLoopWorkflow.lifecycle_claim)

        assert result.pr is not None and result.pr.state == "MERGED"
        assert ownership_ops, "the loop recorded no ownership at all"
        relinquishing = [op for op in ownership_ops if op.op in ("release", "terminal")]
        # Exactly the ONE terminal write the MERGED poll itself issues --
        # zero from every hop along the way (a hop must skip this write
        # entirely, never issue a spurious "release").
        assert len(relinquishing) == 1
        assert relinquishing[0].op == "terminal"
        acquires = [op for op in ownership_ops if op.op == "acquire"]
        # Exactly ONE acquire for the whole watch. `_track_ownership` only
        # re-acquires when `_owned_entity_id` is empty; a hop that failed to
        # carry the claim (owned_entity_id/owner_epoch reset to __init__'s
        # empty defaults instead of the resume record's values) would show
        # up here as a SECOND acquire after the hop, believing the claim had
        # been lost.
        assert len(acquires) == 1, f"expected exactly one acquire, got {ownership_ops}"
        # The fake's "owned-by-me" response always answers epoch=1, so the
        # terminal write -- issued by whichever run of the watch actually
        # sees MERGED, possibly several hops after the claiming acquire --
        # must carry that SAME epoch, not the __init__ default of 0 a lost
        # carry-over would produce.
        assert relinquishing[0].epoch == 1
        assert claim.entity_id == "", "a terminal MERGED write clears the claim"
        assert claim.last_op == "terminal"
        assert claim.last_op_landed is True
        assert claim.epoch == 0, "_finish_claim zeroes the epoch once the claim is released"


class TestWorkContextGapMerge:
    """#408 round 4: `_rehydrate_work_context` on a bare instance — the gap
    window between a hop decision and the continued run's rehydration,
    where `resume` signals run against __init__'s empty state."""

    def _carried(self) -> MergeWatchResume:
        return MergeWatchResume(
            work_item_id="wi-1",
            executions=(
                ExecutionRef(execution_id="e1", sequence=1, surface=SurfaceRef(kind="github")),
            ),
            seen_execution_ids=("e1",),
            current_surface=SurfaceRef(kind="github"),
            current_actor=ActorRef(kind="human", actor_id="alice"),
        )

    def test_foreign_gap_resume_is_rejected_not_grafted(self) -> None:
        """claude P2 on b82be1d: a gap resume naming a DIFFERENT work item
        was accepted against the empty binding (the mismatch guard was
        vacuous); rehydration must reject it with the guard's own reason
        instead of grafting the foreign execution onto the carried item."""
        wf = _bare_loop()
        wf.resume(
            {
                "work_item_id": "wi-999", "execution_id": "e7", "surface": "telegram",
                "actor_kind": "human", "actor_id": "mallory",
            }
        )
        assert wf._work_item_id == "wi-999"  # the gap acceptance under test
        wf._rehydrate_work_context(self._carried())
        assert wf._work_item_id == "wi-1"
        assert [e.execution_id for e in wf._executions] == ["e1"]
        assert "e7" not in wf._seen_execution_ids
        assert [(r.execution_id, r.work_item_id, r.reason) for r in wf._resume_rejections] == [
            ("e7", "wi-999", "work-item-mismatch")
        ]
        # The rejected resume's pending window is not left open.
        assert wf._resume_pending is False
        # The foreign surface/actor never became the baseline.
        assert wf._current_surface == SurfaceRef(kind="github")

    def test_same_item_gap_resume_is_reapplied_against_the_carried_baseline(self) -> None:
        wf = _bare_loop()
        wf.resume(
            {
                "work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                "actor_kind": "human", "actor_id": "bob",
            }
        )
        wf._rehydrate_work_context(self._carried())
        assert [(e.execution_id, e.sequence) for e in wf._executions] == [("e1", 1), ("e2", 2)]
        assert wf._executions[1].surface_transition is True
        assert wf._current_surface == SurfaceRef(kind="telegram")
        # An accepted transitioning gap resume re-opens the pending window.
        assert wf._resume_pending is True

    def test_carry_work_context_round_trips_through_rehydration(self) -> None:
        wf = _bare_loop()
        wf._work_item_id = "wi-1"
        wf._executions = [ExecutionRef(execution_id="e1", sequence=1)]
        wf._seen_execution_ids = {"e1"}
        wf._current_surface = SurfaceRef(kind="cli")
        wf._current_actor = ActorRef(kind="human", actor_id="alice")
        wf._resume_rejections = [
            ResumeRejection(execution_id="e9", work_item_id="wi-1", reason="resume-already-pending")
        ]
        wf._resume_pending = True
        carried = wf._carry_work_context(MergeWatchResume())
        fresh = _bare_loop()
        fresh._rehydrate_work_context(carried)
        assert fresh._work_item_id == "wi-1"
        assert fresh._executions == list(wf._executions)
        assert fresh._seen_execution_ids == {"e1"}
        assert fresh._current_surface == SurfaceRef(kind="cli")
        assert fresh._current_actor == ActorRef(kind="human", actor_id="alice")
        assert fresh._resume_rejections == list(wf._resume_rejections)
        assert fresh._resume_pending is True

    def test_gap_resume_is_rejected_while_a_carried_resume_is_pending(self) -> None:
        """#408 round 5 (claude P2): the carried record can say one accepted
        resume is still awaiting fresh approval (`resume_pending=True`, and
        only `approve` closes that window) — a gap resume must be rejected
        `resume-already-pending` against that restored value, exactly as the
        identical signal a second earlier or later would have been."""
        wf = _bare_loop()
        wf.resume(
            {
                "work_item_id": "wi-1", "execution_id": "e3", "surface": "web",
                "actor_kind": "human", "actor_id": "mallory",
            }
        )
        carried = dataclasses.replace(self._carried(), resume_pending=True)
        wf._rehydrate_work_context(carried)
        assert [e.execution_id for e in wf._executions] == ["e1"]
        assert "e3" not in wf._seen_execution_ids
        assert [(r.execution_id, r.reason) for r in wf._resume_rejections] == [
            ("e3", "resume-already-pending")
        ]
        # The window itself survives the hop.
        assert wf._resume_pending is True
        assert wf._current_surface == SurfaceRef(kind="github")


# ─── The merge gate in the watch loop (mctlhq/mctl-agents#519) ─────────────


def _open_pr(head_sha: str) -> PRState:
    return PRState(
        found=True, pr_url=MERGED_PR.pr_url, repo=MERGED_PR.repo, number=MERGED_PR.number,
        state="OPEN", head_sha=head_sha,
    )


class TestMergeGateInTheWatch:
    """Workflow-level: the gated merge activity as the watch loop drives it."""

    async def _run(
        self, env, *, pr_states, gate_results, issue: int, caplog=None, mint_raises=False, mint_requests=None,
    ):
        gate_calls: list[GatedActionInput] = []
        activities, _calls, investigate_ran, _ops = _fake_activities(
            released=True, pr_states=pr_states, gate_results=gate_results, gate_calls=gate_calls,
            mint_raises=mint_raises, mint_requests=mint_requests,
        )

        @activity.defn(name="read_action_approval")
        async def fake_read_action_approval(approval_id: str) -> ApprovalPoll:
            # Nobody ever decides: the wait stays pending until cancelled.
            return ApprovalPoll(approval_id=approval_id, state="pending", expires_at="2099-01-01T00:00:00+00:00")

        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow, ActionApprovalWaitWorkflow],
            activities=[*activities, fake_read_action_approval],
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run,
                IssueRef(issue_url=f"https://github.com/mctlhq/mctl-telegram/issues/{issue}"),
                id=f"dev-loop-test-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            result = await handle.result()
        return result, gate_calls

    async def test_a_gate_found_off_is_not_asked_again_on_every_poll(self, env):
        """Claude P2: with the gate off, the activity used to run on every
        poll of a 14-day watch just to answer `merge_gate_disabled` again.
        It is now latched off for MERGE_GATE_OFF_REPROBE_POLLS polls."""
        polls = MERGE_GATE_OFF_REPROBE_POLLS + 2
        result, gate_calls = await self._run(
            env, pr_states=[_open_pr("a" * 40)] * polls + [MERGED_PR],
            gate_results=[GatedActionResult(code="merge_gate_disabled")], issue=5191,
        )
        assert result.pr is not None and result.pr.state == "MERGED"
        # Poll 1 asks, polls 2..8 are latched off, poll 9 re-probes.
        assert len(gate_calls) == 2

    async def test_a_denied_head_is_not_asked_again_until_the_head_moves(self, env):
        """Claude P2: a denial used to be re-attempted on every later poll
        (same intent, same spent receipt). The head it was decided about is
        latched; a NEW head is a new intent and is asked about once."""
        denied = GatedActionResult(code=pc.CODE_APPROVAL_DENIED, approval_ref="aar_1")
        result, gate_calls = await self._run(
            env,
            pr_states=[_open_pr("a" * 40)] * 4 + [_open_pr("b" * 40)] * 3 + [MERGED_PR],
            gate_results=[denied], issue=5192,
        )
        assert result.pr is not None and result.pr.state == "MERGED"
        assert [c.payload["head_sha"] for c in gate_calls] == ["a" * 40, "b" * 40]

    async def test_the_merge_gate_context_carries_the_runs_otel_trace_id(self, env):
        """mctlhq/mctl-agent#97: the execution context the merge gate mints
        used to carry a random trace id, a second id scheme next to the
        execution trace's. It now carries the run's OTel trace id, so a
        policy checkpoint and the trace join on one value."""
        mint_requests: list[MintRequest] = []
        await self._run(
            env, pr_states=[_open_pr("a" * 40), MERGED_PR],
            gate_results=[GatedActionResult(code="merge_gate_disabled")], issue=5195,
            mint_requests=mint_requests,
        )
        assert len(mint_requests) == 1
        req = mint_requests[0]
        assert req.temporal_workflow_id and req.temporal_run_id
        trace_id, _root = tracing.workflow_trace_ids(req.temporal_workflow_id, req.temporal_run_id)
        assert req.trace_id == f"{trace_id:032x}"

    async def test_a_failing_identity_mint_never_fails_the_watch(self, env):
        """Claude P2 on c079004: the mint is awaited inline on every fresh
        watch, gated or not; an ActivityError from it used to fail a DevLoop
        whose implement had already succeeded. It now skips the gate."""
        result, gate_calls = await self._run(
            env, pr_states=[_open_pr("a" * 40)] * 3 + [MERGED_PR],
            gate_results=[GatedActionResult(code="merge_gate_disabled")], issue=5195, mint_raises=True,
        )
        assert result.pr is not None and result.pr.state == "MERGED"
        assert gate_calls == []

    async def test_a_head_move_cancels_the_wait_and_asks_about_the_new_head(self, env):
        """agy P2: an attempt waiting on a human for head A used to block the
        gate until that receipt expired, even after the PR moved to head B.
        The watch now cancels it and asks about B on the poll that sees B."""
        pending = GatedActionResult(code=pc.CODE_APPROVAL_PENDING, approval_ref="aar_a")
        denied = GatedActionResult(code=pc.CODE_APPROVAL_DENIED, approval_ref="aar_b")
        result, gate_calls = await self._run(
            env,
            pr_states=[_open_pr("a" * 40)] * 2 + [_open_pr("b" * 40)] * 2 + [MERGED_PR],
            gate_results=[pending, denied], issue=5194,
        )
        assert result.pr is not None and result.pr.state == "MERGED"
        assert [c.payload["head_sha"] for c in gate_calls] == ["a" * 40, "b" * 40]

    async def test_a_gated_merge_logs_merge_approved_when_the_watch_ends(self, env, caplog):
        """Claude/agy P2: the successful gated merge's MERGE_APPROVED line must
        survive the watch ending on the MERGED poll that follows it."""
        ran = GatedActionResult(
            code=pc.CODE_APPROVED, approval_ref="aar_ok", ran=True, result={"merge_commit": "c" * 40},
            approver="alice", decided_at="2026-09-27T00:00:00Z",
        )
        with caplog.at_level(logging.INFO, logger="temporalio.workflow"):
            result, gate_calls = await self._run(
                env, pr_states=[_open_pr("a" * 40), _open_pr("a" * 40), MERGED_PR],
                gate_results=[ran], issue=5193,
            )
        assert result.pr is not None and result.pr.state == "MERGED"
        # `ran` latches its head: no pointless second attempt on the merged PR.
        assert len(gate_calls) == 1
        lines = [r.getMessage() for r in caplog.records]
        assert any(line.startswith("MERGE_APPROVED ") and "approver=alice" in line for line in lines), lines


def _gate_result(outcome: str, code: str = "") -> ApprovalWaitResult:
    return ApprovalWaitResult(outcome=outcome, code=code)


class TestMergeGateSettling:
    """Direct unit tests for the merge-gate helpers, for the same reason
    TestTickSettling exists: the in-flight and the finished-at-exit branches
    are not reliably reachable through the time-skipping harness."""

    def test_the_off_codes_mirror_the_activity(self) -> None:
        from orchestrator.temporal.activities import pr_merge

        assert frozenset({pr_merge.CODE_MERGE_GATE_DISABLED, pr_merge.CODE_MERGE_FORBIDDEN}) == MERGE_GATE_OFF_CODES

    @pytest.mark.parametrize("code", sorted(MERGE_GATE_OFF_CODES))
    def test_an_off_answer_latches_the_gate_off_for_the_reprobe_window(self, code: str) -> None:
        wf = _bare_loop()
        wf._record_gate_result(_gate_result("blocked", code), poll_index=10)
        assert not wf._gate_may_start(head_sha="a", poll_index=10 + MERGE_GATE_OFF_REPROBE_POLLS - 1)
        assert wf._gate_may_start(head_sha="a", poll_index=10 + MERGE_GATE_OFF_REPROBE_POLLS)

    @pytest.mark.parametrize("outcome", [*sorted(MERGE_GATE_SETTLED_OUTCOMES), "ran"])
    def test_a_settled_outcome_latches_its_head(self, outcome: str) -> None:
        wf = _bare_loop()
        wf._gate_head = "a"
        wf._record_gate_result(_gate_result(outcome), poll_index=3)
        assert not wf._gate_may_start(head_sha="a", poll_index=4)
        assert wf._gate_may_start(head_sha="b", poll_index=4)

    @pytest.mark.parametrize(
        "result",
        [
            None,
            _gate_result("mismatch"),
            _gate_result("refused"),
            _gate_result("undecided"),
            _gate_result("blocked", "merge_precondition_unmet"),
        ],
        ids=["failure", "mismatch", "refused", "undecided", "precondition-unmet"],
    )
    def test_other_outcomes_are_asked_again_next_poll(self, result) -> None:
        wf = _bare_loop()
        wf._gate_head = "a"
        wf._record_gate_result(result, poll_index=3)
        assert wf._gate_may_start(head_sha="a", poll_index=4)

    async def test_settle_gate_logs_a_finished_merge_on_any_exit(
        self, tick_logger: logging.Logger, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The hop/abandon/deadline/#516 exits reach only `_settle_gate`,
        which used to drain a finished attempt and drop MERGE_APPROVED."""
        wf = _bare_loop()

        async def merged() -> ApprovalWaitResult:
            return ApprovalWaitResult(outcome="ran", approval_id="aar_ok", approver="alice", decided_at="t")

        gate_task = asyncio.create_task(merged())
        await gate_task
        with caplog.at_level(logging.INFO, logger=tick_logger.name):
            await wf._settle_gate(gate_task, SERVICE, SLUG, repo="mctlhq/mctl-telegram", number=77)
        assert any(
            r.getMessage().startswith("MERGE_APPROVED pr=mctlhq/mctl-telegram#77 approval_ref=aar_ok approver=alice")
            for r in caplog.records
        )

    async def test_settle_gate_records_a_finished_denial(self, tick_logger: logging.Logger) -> None:
        """...and records it, so a hop that finishes the attempt carries the
        settled head into the continued run."""
        wf = _bare_loop()
        wf._gate_head = "a"

        async def denied() -> ApprovalWaitResult:
            return _gate_result("denied")

        gate_task = asyncio.create_task(denied())
        await gate_task
        await wf._settle_gate(gate_task, SERVICE, SLUG, repo="r", number=1, poll_index=2)
        assert wf._gate_settled_head == "a"

    async def test_settle_gate_cancels_an_in_flight_wait_without_raising(self, tick_logger: logging.Logger) -> None:
        """The head-move and watch-end path: an attempt still waiting on a
        human is cancelled, and CancelledError does not escape."""
        wf = _bare_loop()
        running = asyncio.Event()

        async def waits_on_a_human() -> ApprovalWaitResult:
            running.set()
            await asyncio.sleep(3600)
            return _gate_result("ran")

        gate_task = asyncio.create_task(waits_on_a_human())
        with anyio.fail_after(5):
            await running.wait()
        await wf._settle_gate(gate_task, SERVICE, SLUG, repo="r", number=1)
        assert gate_task.cancelled()


class TestOwnerPrincipalOf:
    """`_owner_principal_of` reads exactly the shape `_owner_actor_refs`
    seals, and names nobody for anything else (mctl-agents#684)."""

    PRN = "prn_01JZED00000000000000000000"

    def test_the_sealed_owner_principal_is_read(self):
        request = _sealed_request(actor_refs=("github:alice", f"principal:{self.PRN}"))
        assert dev_loop._owner_principal_of(request) == self.PRN

    @pytest.mark.parametrize(
        ("audience", "refs"),
        [
            ("work_item_owner", ("github:alice",)),
            ("repo_operators", ("github:alice", "principal:prn_01JZED00000000000000000000")),
            (
                "work_item_owner",
                ("principal:prn_01JZED00000000000000000000", "principal:prn_01JQTHER000000000000000000"),
            ),
            ("work_item_owner", ("github:alice", "principal:prn_01jzed00000000000000000000")),
            ("work_item_owner", ("github:alice", "principal:01JZED00000000000000000000")),
            ("work_item_owner", ("github:alice", "principal:")),
        ],
    )
    def test_anything_else_names_no_principal(self, audience, refs):
        assert dev_loop._owner_principal_of(_sealed_request(actor_refs=refs, audience=audience)) == ""


class TestGrantFreshness:
    """mctlhq/mctl-agents#701 (mctlhq/.github#182): a rewritten proposal
    supersedes the pending grant; a stale grant is never spent."""

    URL = "https://github.com/mctlhq/mctl-telegram/issues/42"

    async def _wait_for(self, predicate):
        with anyio.fail_after(20):
            while not predicate():  # noqa: ASYNC110 - polling a test fake
                await anyio.sleep(0.05)

    async def _start(self, env, **kwargs):
        activities, _calls, investigate_ran, _ops = _fake_activities(released=True, **kwargs)
        worker = Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities)
        return worker, investigate_ran

    async def test_t2_happy_path_asks_once_and_flips_once(self, env):
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        comments: list[tuple] = []
        digest = {"current": "sha256:v1"}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest, comment_log=comments
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(30):
                await handle.result()
        assert len(requests) == 1
        assert [d.approval_ref for d in delegated] == ["aar_test"]
        assert comments == []

    async def test_t1_t3_rewrite_before_the_decision_supersedes_the_grant(self, env):
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        comments: list[tuple] = []
        digest = {"current": "sha256:v1"}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest, comment_log=comments
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            digest["current"] = "sha256:v2"  # the reinvestigate rewrite
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await self._wait_for(lambda: len(requests) == 2)
            assert delegated == [], "the stale grant must never be spent"
            assert requests[1].attempt == requests[0].attempt + 1
            assert (await handle.describe()).status.name == "RUNNING"
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
            with anyio.fail_after(30):
                await handle.result()
        assert [d.approval_ref for d in delegated] == ["aar_test_a1"]
        assert len(comments) == 1
        body = comments[0][2]
        assert "aar_test" in body and "sha256:v1" in body and "sha256:v2" in body and "aar_test_a1" in body

    async def test_t4_a_rewrite_while_parked_supersedes_within_one_tick(self, env):
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        digest = {"current": "sha256:v1"}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            digest["current"] = "sha256:v2"
            await env.sleep(GRANT_FRESHNESS_INTERVAL + timedelta(minutes=1))
            await self._wait_for(lambda: len(requests) == 2)
            # A late decision on the superseded grant is ignored.
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await env.sleep(timedelta(minutes=1))
            assert delegated == []
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
            with anyio.fail_after(30):
                await handle.result()
        assert [d.approval_ref for d in delegated] == ["aar_test_a1"]

    async def test_t5_an_unreadable_digest_is_never_a_match(self, env):
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        digest = {"current": "sha256:v1", "unreadable": True}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await env.sleep(timedelta(hours=1))
            assert delegated == []
            assert (await handle.describe()).status.name == "RUNNING"
            digest["unreadable"] = False
            with anyio.fail_after(60):
                await handle.result()
        assert [d.approval_ref for d in delegated] == ["aar_test"]

    async def test_t6_too_many_supersedes_end_the_loop(self, env):
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        digest = {"current": "sha256:v0"}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            for i in range(MAX_GRANT_SUPERSEDES + 1):
                await self._wait_for(lambda n=i + 1: len(requests) == n)
                digest["current"] = f"sha256:v{i + 1}"
                ref = "aar_test" if i == 0 else f"aar_test_a{i}"
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": ref})
            with anyio.fail_after(60):
                result = await handle.result()
        assert result.ended == "approval refused: approval superseded too many times"
        assert result.outcome == "approval_refused"
        assert delegated == []

    async def test_a_non_stale_refusal_ends_typed_approval_refused(self, env):
        # #702: a refused flip that is not a stale-grant signal ends the loop
        # Failed with a typed outcome and never reaches the implementer.
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        worker, investigate_ran = await self._start(
            env,
            approval_requests=requests,
            delegated_log=delegated,
            delegated_result=DelegatedApproveResult(refusal="HTTP 403 forbidden", code="forbidden"),
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            with anyio.fail_after(60):
                result = await handle.result()
        assert result.outcome == "approval_refused"
        assert result.ended.startswith("approval refused")
        assert result.implement is None
        assert len(delegated) == 1

    @staticmethod
    def _ref_for(req: ApprovalRequestInput) -> str:
        return "aar_test" if req.attempt == 0 else f"aar_test_a{req.attempt}"

    async def test_a_resume_that_clears_the_grant_while_unreadable_re_parks(self, env):
        # Owner review P2 on 59c9208: a resume landing during the
        # unreadable-digest wait clears the grant; a missing grant must re-park,
        # not count as "fresh" and end the loop on a refused flip.
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        digest = {"current": "sha256:v1", "unreadable": True}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL, work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await env.sleep(timedelta(minutes=5))  # parked on the unreadable digest
            await handle.signal(
                DevLoopWorkflow.resume,
                {"work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
                 "actor_kind": "human", "actor_id": "carol"},
            )
            digest["unreadable"] = False
            await env.sleep(GRANT_FRESHNESS_INTERVAL + timedelta(minutes=1))
            await self._wait_for(lambda: len(requests) >= 2)
            assert delegated == []
            assert (await handle.describe()).status.name == "RUNNING"
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": self._ref_for(requests[-1])})
            with anyio.fail_after(60):
                result = await handle.result()
        assert [d.approval_ref for d in delegated] == [self._ref_for(requests[-1])]
        assert result.ended is None or "refused" not in result.ended

    async def test_702_t5_a_failed_flip_on_a_rewritten_proposal_is_reasked_on_the_same_execution(self, env):
        # #702 T5: the first flip ends Failed and the proposal was rewritten
        # meanwhile, so the grant is stale rather than the loop failed: the
        # loop supersedes it, asks a fresh decision on the same `we_`, and the
        # second flip under that decision proceeds to the implementer.
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        comments: list[tuple] = []
        advances: list[AdvanceInput] = []
        digest = {"current": "sha256:v1", "after_flip": "sha256:v2"}
        worker, investigate_ran = await self._start(
            env,
            approval_requests=requests,
            delegated_log=delegated,
            digest_state=digest,
            comment_log=comments,
            advance_log=advances,
            delegated_result=[
                DelegatedApproveResult(result=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Failed")),
                DelegatedApproveResult(
                    result=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded")
                ),
            ],
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await self._wait_for(lambda: len(requests) == 2)
            assert (await handle.describe()).status.name == "RUNNING"
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
            with anyio.fail_after(60):
                result = await handle.result()
        assert [d.approval_ref for d in delegated] == ["aar_test", "aar_test_a1"]
        assert requests[-1].execution_id == requests[0].execution_id == "we_test_own"
        assert requests[-1].attempt == requests[0].attempt + 1
        assert result.outcome == ""
        assert result.implement is not None
        assert [a.phase for a in advances] == ["Succeeded"]
        assert len(comments) == 1
        assert "sha256:v1" in comments[0][2] and "sha256:v2" in comments[0][2]

    async def test_702_t6_repeated_stale_flip_failures_end_typed_approval_refused(self, env):
        # #702 T6: every flip fails on a freshly rewritten proposal, so each
        # one supersedes the grant; past MAX_GRANT_SUPERSEDES the loop ends
        # Failed as `approval_refused` without reaching the implementer.
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        advances: list[AdvanceInput] = []
        digest = {"current": "sha256:v0"}
        worker, investigate_ran = await self._start(
            env,
            approval_requests=requests,
            delegated_log=delegated,
            digest_state=digest,
            advance_log=advances,
            delegated_result=[
                DelegatedApproveResult(result=WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Failed"))
            ],
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            for i in range(MAX_GRANT_SUPERSEDES + 1):
                await self._wait_for(lambda n=i + 1: len(requests) == n)
                digest["after_flip"] = f"sha256:v{i + 1}"
                ref = "aar_test" if i == 0 else f"aar_test_a{i}"
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": ref})
            with anyio.fail_after(60):
                result = await handle.result()
        assert result.outcome == "approval_refused"
        assert result.ended == "approval refused: approval superseded too many times"
        assert result.implement is None
        assert len(delegated) == MAX_GRANT_SUPERSEDES + 1
        assert [a.phase for a in advances] == ["Failed"]

    async def test_the_re_approval_park_ticks_and_catches_a_second_rewrite(self, env):
        # Owner review P2 on 59c9208: after a decision-time supersede the
        # re-approval park must re-check the digest at a bounded interval, so
        # a second rewrite is superseded without waiting for a decision.
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        digest = {"current": "sha256:v1"}
        worker, investigate_ran = await self._start(
            env, approval_requests=requests, delegated_log=delegated, digest_state=digest
        )
        async with worker:
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            await self._wait_for(lambda: len(requests) == 1)
            digest["current"] = "sha256:v2"
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
            await self._wait_for(lambda: len(requests) == 2)  # decision-time supersede
            digest["current"] = "sha256:v3"  # a second rewrite while re-parked
            await env.sleep(GRANT_FRESHNESS_INTERVAL + timedelta(minutes=1))
            await self._wait_for(lambda: len(requests) == 3)
            assert delegated == []
            await handle.signal(DevLoopWorkflow.approve, {"approval_ref": self._ref_for(requests[2])})
            with anyio.fail_after(60):
                await handle.result()
        assert [d.approval_ref for d in delegated] == [self._ref_for(requests[2])]


class TestDecideNotify:
    """mctlhq/mctl-api#964: a pending grant is announced once through the
    decide-link notification, which carries exactly that grant's binding and
    decides nothing."""

    URL = "https://github.com/mctlhq/mctl-telegram/issues/43"
    CTX = "sha256:" + "c" * 64
    CONTENT = "sha256:" + "d" * 64

    async def _wait_for(self, predicate):
        with anyio.fail_after(20):
            while not predicate():  # noqa: ASYNC110 - polling a test fake
                await anyio.sleep(0.05)

    async def _run(self, env, *, approve_with: list[str], before_approve=None, **kwargs):
        activities, _calls, investigate_ran, _ops = _fake_activities(released=True, **kwargs)
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(10):
                await investigate_ran.wait()
            if before_approve is not None:
                await before_approve(handle)
            for ref in approve_with:
                await handle.signal(DevLoopWorkflow.approve, {"approval_ref": ref})
            with anyio.fail_after(30):
                await handle.result()
        return handle

    async def test_a_pending_grant_is_announced_once_with_its_binding(self, env):
        notes: list[DecideNotifyInput] = []
        delegated: list[DelegatedApproveInput] = []
        pending = ApprovalRequestResult(
            ok=True, approval_ref="aar_test", state="pending",
            content_digest=self.CONTENT, content_commit="c1", context_digest=self.CTX,
        )

        async def wait_notified(_handle):
            await self._wait_for(lambda: len(notes) == 1)

        handle = await self._run(
            env, approve_with=["aar_test"], before_approve=wait_notified,
            notify_log=notes, delegated_log=delegated, approval_result=pending,
        )
        assert notes == [DecideNotifyInput(
            workflow_id=handle.id, approval_ref="aar_test", context_digest=self.CTX,
            content_digest=self.CONTENT, target="mctl-telegram/issue-43-fake-title", issue_url=self.URL,
        )]
        assert [d.approval_ref for d in delegated] == ["aar_test"]

    async def test_a_superseded_grant_is_announced_anew(self, env):
        notes: list[DecideNotifyInput] = []
        requests: list[ApprovalRequestInput] = []
        digest = {"current": "sha256:v1"}

        async def rewrite(handle):
            await self._wait_for(lambda: len(notes) == 1)
            digest["current"] = "sha256:v2"
            await env.sleep(GRANT_FRESHNESS_INTERVAL + timedelta(minutes=1))
            await self._wait_for(lambda: len(notes) == 2)

        await self._run(
            env, approve_with=["aar_test_a1"], before_approve=rewrite,
            notify_log=notes, approval_requests=requests, digest_state=digest,
        )
        assert [n.approval_ref for n in notes] == ["aar_test", "aar_test_a1"]
        assert [n.content_digest for n in notes] == ["sha256:v1", "sha256:v2"]

    async def test_a_grant_found_approved_is_not_announced(self, env):
        notes: list[DecideNotifyInput] = []
        await self._run(
            env, approve_with=[], notify_log=notes,
            approval_result=ApprovalRequestResult(ok=True, approval_ref="aar_decided", state="approved"),
        )
        assert notes == []

    async def test_a_grant_in_any_other_state_is_not_announced(self, env):
        notes: list[DecideNotifyInput] = []
        requests: list[ApprovalRequestInput] = []

        async def answered(_handle):
            # Approve only once the answer is in, so the branch is reached.
            await self._wait_for(lambda: len(requests) == 1)
            await env.sleep(timedelta(minutes=5))

        await self._run(
            env, approve_with=["aar_odd"], before_approve=answered, notify_log=notes, approval_requests=requests,
            approval_result=ApprovalRequestResult(
                ok=True, approval_ref="aar_odd", state="unexpected",
                content_digest=self.CONTENT, content_commit="c1", context_digest=self.CTX,
            ),
        )
        assert notes == []

    async def test_a_failed_notification_decides_nothing_and_blocks_nothing(self, env):
        notes: list[DecideNotifyInput] = []
        delegated: list[DelegatedApproveInput] = []

        async def wait_attempt(handle):
            await self._wait_for(lambda: len(notes) == 1)
            await env.sleep(timedelta(minutes=5))
            assert delegated == [], "a failed notification must not approve"
            assert (await handle.describe()).status.name == "RUNNING"

        await self._run(
            env, approve_with=["aar_test"], before_approve=wait_attempt,
            notify_log=notes, notify_raises=True, delegated_log=delegated,
        )
        assert len(notes) == 1
        assert [d.approval_ref for d in delegated] == ["aar_test"]


class _HeldCall:
    """Counts the calls of a fake activity and, once armed, holds the next
    one until `release` is set."""

    def __init__(self) -> None:
        self.calls = 0
        self.armed = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def arm(self) -> None:
        self.armed = True
        self.entered.clear()
        self.release.clear()

    async def passing(self) -> None:
        self.calls += 1
        if self.armed:
            self.armed = False
            self.entered.set()
            await self.release.wait()

    async def wait_entered(self) -> None:
        with anyio.fail_after(20):
            await self.entered.wait()


def _gated_check(digest: dict) -> tuple[_HeldCall, Any]:
    """A `check_grant_freshness` fake behind a gate. It answers for the digest
    current when it was CALLED."""
    gate = _HeldCall()

    @activity.defn(name="check_grant_freshness")
    async def check(inp: GrantFreshnessInput) -> GrantFreshnessResult:
        cur = digest["current"]
        await gate.passing()
        return GrantFreshnessResult(fresh=cur == inp.bound_digest, current_digest=cur, current_commit="c-" + cur)

    return gate, check


def _gated_slug(proposal: dict | None = None) -> tuple[_HeldCall, Any]:
    """A `find_proposal_slug` fake behind a gate; it finds nothing while
    `proposal["missing"]` is set."""
    gate = _HeldCall()

    @activity.defn(name="find_proposal_slug")
    async def find(service: str, issue_number: str) -> str | None:
        await gate.passing()
        if proposal and proposal.get("missing"):
            return None
        return f"issue-{issue_number}-fake-title"

    return gate, find


def _replacing(activities: list, *replacements: Any) -> list:
    names = {getattr(r, "__temporal_activity_definition").name for r in replacements}
    kept = [a for a in activities if getattr(a, "__temporal_activity_definition").name not in names]
    return [*kept, *replacements]


@dataclasses.dataclass
class _ParkedRefresh:
    """A canonical loop parked on its first grant, and the logs its fakes keep."""

    handle: Any
    requests: list
    delegated: list
    comments: list
    notes: list
    digest: dict
    calls: list


_REFRESH_RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "dev-loop-refresh-approval.md"
_REFRESH_RUNBOOK_TEXT = _REFRESH_RUNBOOK.read_text(encoding="utf-8")


class TestRefreshApproval:
    """mctlhq/mctl-agents#1154: `refresh_approval.v1` makes a parked canonical
    loop run its grant-freshness check now. The refresh decides nothing."""

    URL = "https://github.com/mctlhq/mctl-telegram/issues/44"

    @pytest.fixture(autouse=True)
    def every_resolved_refresh_is_logged(self, caplog):
        """Observability: whatever path resolved a refresh a test was
        answered by, the loop logged its `GRANT_REFRESH` line."""
        caplog.set_level(logging.INFO, logger="temporalio.workflow")
        self._answered: list[RefreshOutcome] = []
        yield
        lines = [r.getMessage() for r in caplog.get_records("call")]
        for o in self._answered:
            expected = (
                f"GRANT_REFRESH requested_by=operator refresh_id={o.refresh_id} "
                f"outcome={o.outcome} outcome_reason={o.reason}"
            )
            assert any(line.startswith(expected) for line in lines), expected

    def _logged(self, caplog, prefix: str) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]

    @pytest.fixture(autouse=True)
    def no_unfinished_update_handler(self):
        """No run in these tests may complete with a refresh still waiting."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            yield
        unfinished = [
            w for w in caught if issubclass(w.category, temporal_workflow.UnfinishedUpdateHandlersWarning)
        ]
        assert not unfinished, [str(w.message) for w in unfinished]

    async def _wait_for(self, predicate):
        with anyio.fail_after(20):
            while not predicate():  # noqa: ASYNC110 - polling a test fake
                await anyio.sleep(0.05)

    async def _wait_idle(self, handle, name: str = "request_devloop_approval", count: int = 1) -> None:
        """Wait until the loop has adopted every activity answer and sleeps on
        a timer, after at least `count` calls of `name`. A fake's log is
        written before the workflow sees the answer, so it cannot say this."""
        with anyio.fail_after(20):
            while True:
                events = (await handle.fetch_history()).events
                scheduled = {
                    e.event_id: e.activity_task_scheduled_event_attributes.activity_type.name
                    for e in events
                    if e.HasField("activity_task_scheduled_event_attributes")
                }
                closed: dict[int, int] = {}
                for e in events:
                    for attrs in (
                        "activity_task_completed_event_attributes",
                        "activity_task_failed_event_attributes",
                        "activity_task_timed_out_event_attributes",
                    ):
                        if e.HasField(attrs):
                            closed[getattr(e, attrs).scheduled_event_id] = e.event_id
                timers = [e.event_id for e in events if e.HasField("timer_started_event_attributes")]
                if (
                    sum(1 for n in scheduled.values() if n == name) >= count
                    and set(scheduled) == set(closed)
                    and timers
                    and timers[-1] > max(closed.values(), default=0)
                ):
                    return
                await anyio.sleep(0.05)

    @contextlib.asynccontextmanager
    async def _parked(self, env, digest=None, *, replace=(), worker_kwargs=None, **kwargs):
        """A canonical loop parked on its first grant, with every log the
        tests read. `digest` is the proposal's current digest, mutable."""
        requests: list[ApprovalRequestInput] = []
        delegated: list[DelegatedApproveInput] = []
        comments: list[tuple] = []
        notes: list[DecideNotifyInput] = []
        digest = digest if digest is not None else {"current": "sha256:v1"}
        activities, calls, investigate_ran, _ops = _fake_activities(
            released=True, approval_requests=requests, delegated_log=delegated, digest_state=digest,
            comment_log=comments, notify_log=notes, **kwargs,
        )
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow],
            activities=_replacing(activities, *replace), **(worker_kwargs or {}),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL, work_item_id="wi-1"),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(20):
                await investigate_ran.wait()
            await self._wait_idle(handle)
            yield _ParkedRefresh(handle, requests, delegated, comments, notes, digest, calls)

    async def _refresh(self, handle, rid: str | None = None) -> RefreshOutcome:
        with anyio.fail_after(30):
            outcome = await handle.execute_update(
                REFRESH_APPROVAL_UPDATE,
                RefreshRequest(requested_by="operator", reason="proposal amended"),
                id=rid or f"refresh-{uuid.uuid4()}",
                result_type=RefreshOutcome,
            )
        self._answered.append(outcome)
        return outcome

    async def _accepted(self, handle, rid: str):
        """Send a refresh and return its handle once the loop has accepted it."""
        with anyio.fail_after(30):
            return await handle.start_update(
                REFRESH_APPROVAL_UPDATE,
                RefreshRequest(requested_by="operator", reason="proposal amended"),
                id=rid,
                result_type=RefreshOutcome,
                wait_for_stage=WorkflowUpdateStage.ACCEPTED,
            )

    async def _answer(self, update) -> RefreshOutcome:
        with anyio.fail_after(30):
            outcome = await update.result()
        self._answered.append(outcome)
        return outcome

    async def _refused(self, handle, rid: str | None = None, *args: Any) -> str:
        with anyio.fail_after(30), pytest.raises(WorkflowUpdateFailedError) as caught:
            await handle.execute_update(
                REFRESH_APPROVAL_UPDATE,
                args=list(args) or [RefreshRequest(requested_by="operator", reason="x")],
                id=rid or f"refresh-{uuid.uuid4()}",
            )
        cause = caught.value.cause
        assert isinstance(cause, ApplicationError) and cause.type == "RefreshNotApplicable", cause
        return str(cause.details[0])

    async def _unreadable_refresh(self, env, handle, rid: str) -> RefreshOutcome:
        """A refresh over a digest that fails the read: skip time through the
        activity's retries and require that they happened."""
        update = await self._accepted(handle, rid)
        await env.sleep(timedelta(minutes=1))
        outcome = await self._answer(update)
        events = (await handle.fetch_history()).events
        attempts = [
            e.activity_task_started_event_attributes.attempt
            for e in events if e.HasField("activity_task_started_event_attributes")
        ]
        assert max(attempts) > 1, attempts
        return outcome

    async def _result(self, handle, seconds: int = 30):
        with anyio.fail_after(seconds):
            return await handle.result()

    async def _abandon(self, handle):
        await handle.signal(DevLoopWorkflow.abandon, {"reason": "done"})
        return await self._result(handle)

    async def _approve(self, handle, ref: str = "aar_test") -> None:
        await handle.signal(DevLoopWorkflow.approve, {"approval_ref": ref})

    async def _resume(self, handle) -> None:
        await handle.signal(
            DevLoopWorkflow.resume,
            {"work_item_id": "wi-1", "execution_id": "e2", "surface": "telegram",
             "actor_kind": "human", "actor_id": "carol"},
        )

    async def _assert_nothing_decided(self, parked) -> None:
        """T8b: after a refresh nothing was approved, flipped or implemented,
        and the loop still waits for its decision."""
        assert parked.delegated == []
        assert parked.calls == ["mctl-agents-investigate"]
        assert (await parked.handle.describe()).status == WorkflowExecutionStatus.RUNNING

    @contextlib.asynccontextmanager
    async def _tick_held(self, env, parked, gate, interval=GRANT_FRESHNESS_INTERVAL):
        """Run the hourly check and hold it open in the gate."""
        gate.arm()
        # Time cannot pass the open check, so do not wait on the sleep here.
        skipping = asyncio.ensure_future(env.sleep(interval + timedelta(seconds=30)))
        try:
            await gate.wait_entered()
            yield
        finally:
            gate.release.set()
            with anyio.fail_after(30):
                await skipping

    # -- refusals ---------------------------------------------------------

    @pytest.mark.parametrize("off", ["grant-freshness", "canonical-approval"])
    async def test_t2_a_loop_without_the_patch_refuses(self, env, monkeypatch, off):
        """A canonical loop with `grant-freshness` off, and a legacy
        non-canonical one. Guard: the canonical and freshness check."""
        real = temporal_workflow.patched
        monkeypatch.setattr(
            temporal_workflow, "patched", lambda patch_id: False if patch_id == off else real(patch_id)
        )
        activities, _c, investigate_ran, _o = _fake_activities(released=True)
        async with Worker(
            env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(20):
                await investigate_ran.wait()
            await self._wait_idle(handle, "submit_and_wait")
            assert await self._refused(handle) == "freshness_not_enabled"
            await self._abandon(handle)

    async def test_t3_an_approved_grant_is_refused_and_flips_once(self, env):
        """Approve, then refresh while the park is still open (its hourly check
        is in flight). Guard: the `_is_approved()` check of the validator."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            async with self._tick_held(env, parked, gate):
                await self._approve(parked.handle)
                assert await self._refused(parked.handle) == "already_decided"
            await self._result(parked.handle)
        assert [d.approval_ref for d in parked.delegated] == ["aar_test"]

    async def test_an_abandoned_loop_is_refused(self, env):
        """Guard: the `_abandoned` check of the validator."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            async with self._tick_held(env, parked, gate):
                await parked.handle.signal(DevLoopWorkflow.abandon, {"reason": "operator"})
                assert await self._refused(parked.handle) == "abandoned"
            await self._result(parked.handle)

    async def test_t1_an_unreadable_digest_wait_is_not_a_park(self, env):
        """`_ensure_fresh_grant` waits on an unreadable digest: refused
        `not_parked`. Guard: the `_refresh_park` check."""
        digest = {"current": "sha256:v1", "unreadable": True}
        async with self._parked(env, digest) as parked:
            await self._approve(parked.handle)
            await env.sleep(timedelta(minutes=5))
            assert await self._refused(parked.handle) == "not_parked"
            digest["unreadable"] = False
            await self._result(parked.handle, 60)

    async def test_t11_the_post_flip_park_refuses_with_not_parked(self, env):
        """After the flip the grant is spent: a resume that clears the decision
        parks the loop for a new execution, and there is nothing to refresh."""
        gate = _HeldCall()

        @activity.defn(name="submit_delegated_approve")
        async def slow_flip(inp: DelegatedApproveInput) -> DelegatedApproveResult:
            await gate.passing()
            flipped = WorkflowResult(workflow_name="mctl-agents-approve-fake", phase="Succeeded")
            return DelegatedApproveResult(result=flipped)

        async with self._parked(env, replace=[slow_flip]) as parked:
            gate.arm()
            await self._approve(parked.handle)
            await gate.wait_entered()
            await self._resume(parked.handle)
            gate.release.set()
            await self._wait_idle(parked.handle, "submit_delegated_approve")
            assert await self._refused(parked.handle) == "not_parked"
            await self._abandon(parked.handle)

    async def test_t7_a_loop_with_no_bound_digest_is_refused(self, env):
        """Guard: the bound-digest precheck. Without a digest the supersede
        helper would answer `fresh`, which must never read as `unchanged`."""
        activities, _c, investigate_ran, _o = _fake_activities(released=True)
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(20):
                await investigate_ran.wait()
            await self._wait_idle(handle)
            assert await self._refused(handle) == "no_bound_grant"
            await self._approve(handle)
            await self._result(handle)

    # -- outcomes ---------------------------------------------------------

    async def test_t5_an_unchanged_digest_is_answered_and_nothing_else_happens(self, env):
        async with self._parked(env) as parked:
            announced = len(parked.notes)  # the initial decide link
            outcome = await self._refresh(parked.handle)
            assert outcome.outcome == "unchanged" and outcome.reason == ""
            assert outcome.bound_digest == outcome.current_digest == "sha256:v1"
            assert len(parked.requests) == 1
            assert parked.comments == [] and len(parked.notes) == announced
            await self._assert_nothing_decided(parked)
            await self._approve(parked.handle)
            await self._result(parked.handle)
        assert [d.approval_ref for d in parked.delegated] == ["aar_test"]

    async def test_t6_a_changed_digest_supersedes_within_minutes(self, env):
        async with self._parked(env) as parked:
            parked.digest["current"] = "sha256:v2"
            await env.sleep(timedelta(minutes=2))
            outcome = await self._refresh(parked.handle)
            assert outcome.outcome == "superseded"
            assert (outcome.old_ref, outcome.new_ref) == ("aar_test", "aar_test_a1")
            assert outcome.bound_digest == "sha256:v1" and outcome.current_digest == "sha256:v2"
            assert len(parked.requests) == 2 and len(parked.comments) == 1 and len(parked.notes) == 2
            await self._assert_nothing_decided(parked)
            # A late decision on the superseded grant is ignored.
            await self._approve(parked.handle)
            await env.sleep(timedelta(minutes=1))
            assert parked.delegated == []
            await self._approve(parked.handle, "aar_test_a1")
            await self._result(parked.handle)
        assert [d.approval_ref for d in parked.delegated] == ["aar_test_a1"]

    async def test_t7_an_unreadable_digest_is_unknown_and_never_unchanged(self, env):
        digest = {"current": "sha256:v1"}
        async with self._parked(env, digest) as parked:
            digest["unreadable"] = True
            outcome = await self._unreadable_refresh(env, parked.handle, "refresh-unreadable")
            assert outcome.outcome == "unknown"
            assert len(parked.requests) == 1
            await self._assert_nothing_decided(parked)
            digest["unreadable"] = False
            await self._approve(parked.handle)
            await self._result(parked.handle)

    def test_t8b_the_refresh_code_never_writes_a_decision(self):
        """The refresh methods assign none of the three decision fields."""
        names = {
            "refresh_approval", "_validate_refresh", "_resolve_refresh", "_settle_held_refresh",
            "_end_refresh_park", "_run_pending_refresh",
        }
        tree = ast.parse(Path(dev_loop.__file__).read_text(encoding="utf-8"))
        found = {
            n.name: n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
        }
        assert set(found) == names
        for name, node in found.items():
            written = {
                a.attr for a in ast.walk(node)
                if isinstance(a, ast.Attribute) and isinstance(a.ctx, ast.Store)
            }
            assert not written & {"_approved", "_approval_ref", "_approver"}, name

    # -- bounds -----------------------------------------------------------

    async def test_t4_flooding_is_bounded(self, env):
        """Guards: `rate_limited`, `budget_exhausted` and the repeated update
        id."""
        async with self._parked(env) as parked:
            first = await self._refresh(parked.handle, "refresh-one")
            assert first.outcome == "unchanged"
            assert await self._refused(parked.handle) == "rate_limited"
            # The same update id returns the identical result, not a refusal.
            assert await self._refresh(parked.handle, "refresh-one") == first
            for i in range(REFRESH_MAX_PER_RUN - 1):
                await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=1))
                assert (await self._refresh(parked.handle, f"refresh-n{i}")).outcome == "unchanged"
            await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=1))
            assert await self._refused(parked.handle) == "budget_exhausted"
            # The hourly tick still supersedes once the budget is spent.
            parked.digest["current"] = "sha256:v2"
            await env.sleep(GRANT_FRESHNESS_INTERVAL + timedelta(minutes=1))
            await self._wait_for(lambda: len(parked.requests) == 2)
            state = await parked.handle.query(DevLoopWorkflow.approval_refresh_state)
            assert len(state) == 8 and state[-1].refresh_id == f"refresh-n{REFRESH_MAX_PER_RUN - 2}"
            await self._abandon(parked.handle)

    async def test_t4_a_second_update_while_one_is_pending_is_in_flight(self, env):
        """Guard: `_refresh_pending`. The first refresh's check is held open,
        so the second finds it pending."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            gate.arm()
            first = await self._accepted(parked.handle, "refresh-slow")
            await gate.wait_entered()
            assert await self._refused(parked.handle) == "in_flight"
            gate.release.set()
            assert (await self._answer(first)).outcome == "unchanged"
            await self._abandon(parked.handle)

    async def test_t8_the_supersede_budget_keeps_a_reserve_for_the_tick(self, env):
        """Guard: the `supersede_budget` check."""
        limit = MAX_GRANT_SUPERSEDES - REFRESH_SUPERSEDE_RESERVE
        digest = {"current": "sha256:v0"}
        async with self._parked(env, digest) as parked:
            for i in range(limit):
                digest["current"] = f"sha256:v{i + 1}"
                await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=1))
                outcome = await self._refresh(parked.handle, f"refresh-s{i}")
                assert outcome.outcome == "superseded"
                assert len(parked.requests) == i + 2
            await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=1))
            assert await self._refused(parked.handle) == "supersede_budget"
            await self._assert_nothing_decided(parked)
            # The reserve is the hourly tick's: it still supersedes.
            digest["current"] = "sha256:vtick"
            await env.sleep(GRANT_FRESHNESS_INTERVAL + timedelta(minutes=1))
            await self._wait_for(lambda: len(parked.requests) == limit + 2)
            await self._assert_nothing_decided(parked)
            await self._abandon(parked.handle)
        # T8b: nothing in the whole run decided, flipped or implemented.
        assert parked.delegated == [] and parked.calls == ["mctl-agents-investigate"]

    async def test_t17_the_env_switch_refuses_everything_but_true(self, env, monkeypatch):
        """Under the sandboxed runner the switch is read once at import."""
        for value, accepted in (("true", True), ("false", False), ("1", False), ("", False), (None, True)):
            if value is None:
                monkeypatch.delenv("DEVLOOP_REFRESH_ENABLED")
            else:
                monkeypatch.setenv("DEVLOOP_REFRESH_ENABLED", value)
            async with self._parked(env) as parked:
                if accepted:
                    assert (await self._refresh(parked.handle)).outcome == "unchanged"
                else:
                    assert await self._refused(parked.handle) == "disabled"
                await self._abandon(parked.handle)

    # -- a decision, an abandon or a park exit while a refresh is pending --

    async def test_t13_an_approve_wins_and_a_later_amendment_is_still_caught(self, env):
        """The approve lands before the park processes the accepted refresh:
        the refresh answers `already_decided` without reading, and the pre-flip
        check still supersedes for the amendment that followed. Guard: the
        decided precheck of the helper."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            async with self._tick_held(env, parked, gate):
                update = await self._accepted(parked.handle, "refresh-race")
                await self._approve(parked.handle)
                digest["current"] = "sha256:v2"  # after the tick's read
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("not_applicable", "already_decided")
            await self._wait_for(lambda: len(parked.requests) == 2)
            await self._wait_idle(parked.handle, count=2)
            assert parked.delegated == []
            await self._approve(parked.handle, "aar_test_a1")
            await self._result(parked.handle)
        assert [d.approval_ref for d in parked.delegated] == ["aar_test_a1"]
        assert gate.calls == 3  # the tick and two pre-flip checks, none for the refresh

    async def test_t12_an_abandon_before_the_refresh_is_processed_reads_nothing(self, env):
        """Guard: the abandoned precheck of the helper."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            async with self._tick_held(env, parked, gate):
                update = await self._accepted(parked.handle, "refresh-gone")
                await parked.handle.signal(DevLoopWorkflow.abandon, {"reason": "operator"})
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("not_applicable", "abandoned")
            await self._result(parked.handle)
        assert gate.calls == 1

    async def test_t12_an_abandon_while_the_refresh_reads_answers_it(self, env):
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            gate.arm()
            update = await self._accepted(parked.handle, "refresh-abandon")
            await gate.wait_entered()
            await parked.handle.signal(DevLoopWorkflow.abandon, {"reason": "operator"})
            gate.release.set()
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("not_applicable", "abandoned")
            result = await self._result(parked.handle)
        assert result.ended and "abandoned" in result.ended

    async def test_t12_a_park_that_ends_answers_the_waiting_refresh(self, env):
        """The hourly issue read finds the issue closed while a refresh waits:
        the park ends and answers it. Guard: `_end_refresh_park`."""
        gate = _HeldCall()

        @activity.defn(name="get_issue_state")
        async def closed_issue(repo: str, issue_number: int) -> IssueState:
            await gate.passing()
            return IssueState(state="closed", state_reason="completed", closed_at="2026-09-06T00:00:00Z")

        async with self._parked(env, replace=[closed_issue]) as parked:
            async with self._tick_held(env, parked, gate, interval=APPROVAL_POLL_INTERVAL):
                update = await self._accepted(parked.handle, "refresh-closed-issue")
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("not_applicable", "park_ended")
            result = await self._result(parked.handle)
        assert result.ended and result.ended.startswith("source issue closed")

    async def test_t12_a_loop_that_fails_in_the_park_answers_the_waiting_refresh(self, env):
        """The re-request of a refresh-driven supersede finds no proposal, so
        the run fails. Guard: `_end_refresh_park` on the failure path."""
        proposal: dict = {}
        _gate, find = _gated_slug(proposal)
        async with self._parked(env, replace=[find]) as parked:
            proposal["missing"] = True
            parked.digest["current"] = "sha256:v2"
            outcome = await self._refresh(parked.handle)
            assert (outcome.outcome, outcome.reason) == ("not_applicable", "park_ended")
            with pytest.raises(WorkflowFailureError):
                await self._result(parked.handle)

    @contextlib.asynccontextmanager
    async def _short_park(self, local_env, monkeypatch, gate_check, **kwargs):
        """A park with a deadline of seconds, on a real-time server: time must
        pass while an activity is held open."""
        monkeypatch.setattr(dev_loop, "CANONICAL_APPROVAL_WAIT", timedelta(seconds=5))
        monkeypatch.setattr(dev_loop, "GRANT_FRESHNESS_INTERVAL", timedelta(seconds=3))
        digest, check = gate_check
        async with self._parked(
            local_env, digest, replace=[check], worker_kwargs={"workflow_runner": UnsandboxedWorkflowRunner()},
            **kwargs,
        ) as parked:
            yield parked

    async def test_t12_the_deadline_passing_while_the_refresh_reads_answers_it(self, local_env, monkeypatch):
        """In the re-approval park a supersede that returns after the deadline
        asks no new grant: the park expires and answers `park_ended`."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._short_park(local_env, monkeypatch, (digest, check)) as parked:
            digest["current"] = "sha256:v2"
            await self._approve(parked.handle)
            await self._wait_idle(parked.handle, count=2)
            digest["current"] = "sha256:v3"
            gate.arm()
            update = await self._accepted(parked.handle, "refresh-late")
            await gate.wait_entered()
            await anyio.sleep(6)
            gate.release.set()
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("not_applicable", "park_ended")
            result = await self._result(parked.handle)
        assert result.ended == "approval refused: re-approval wait expired"
        assert len(parked.requests) == 2

    async def test_t19_a_tick_a_refresh_delays_past_the_deadline_keeps_its_next_interval(
        self, local_env, monkeypatch
    ):
        """The tick at 3 s is before the 5 s deadline, so a park without a
        refresh runs one more interval. A refresh whose read ends after the
        deadline delays that tick; the park still runs the interval after it.
        Guard: `late_tick`."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._short_park(local_env, monkeypatch, (digest, check)) as parked:
            gate.arm()
            update = await self._accepted(parked.handle, "refresh-straddle")
            await gate.wait_entered()
            await anyio.sleep(6)
            gate.release.set()
            assert (await self._answer(update)).outcome == "unchanged"
            result = await self._result(parked.handle)
        assert result.ended == "approval wait expired"
        assert gate.calls == 3  # the refresh, the delayed tick, the next tick

    # -- observability ----------------------------------------------------

    async def test_a_resolved_refresh_is_logged_once_without_control_characters(self, env, caplog):
        """requirements.md Observability. A repeated update id resolves
        nothing again, and no caller string can start a log line."""
        controls = "".join(map(chr, [*range(0x20), 0x7F, *range(0x80, 0xA0), 0x2028, 0x2029]))
        request = RefreshRequest(requested_by=f"op{controls}erator", reason=f"why{controls}not")
        rid = "refresh-\x1b\x85\u2028id"
        async with self._parked(env) as parked:
            for _ in range(2):
                with anyio.fail_after(30):
                    await parked.handle.execute_update(
                        REFRESH_APPROVAL_UPDATE, request, id=rid, result_type=RefreshOutcome
                    )
            await self._abandon(parked.handle)
        resolved = self._logged(caplog, "GRANT_REFRESH requested_by=")
        accepted = self._logged(caplog, "GRANT_REFRESH_ACCEPTED ")
        assert len(resolved) == 1 and len(accepted) == 1, (resolved, accepted)
        assert resolved[0].startswith(
            "GRANT_REFRESH requested_by=operator refresh_id=refresh-id outcome=unchanged outcome_reason="
        )
        assert "reason=whynot" in accepted[0] and "refresh_id=refresh-id " in accepted[0]
        for line in (*resolved, *accepted):
            assert not set(line) & set(controls), repr(line)

    # -- a transition or a delayed tick around a refresh ------------------

    async def test_a_transition_during_the_refresh_read_keeps_the_park_end(self, env):
        """A resume lands while the refresh reads the digest, within one
        interval of the deadline: the park ends when it would have without the
        refresh."""
        took = {}
        for refresh in (False, True):
            digest = {"current": "sha256:v1"}
            gate, check = _gated_check(digest)
            async with self._parked(env, digest, replace=[check]) as parked:
                await env.sleep(timedelta(hours=167, minutes=25))
                if refresh:
                    gate.arm()
                    update = await self._accepted(parked.handle, "refresh-near-end")
                    await gate.wait_entered()
                    await self._resume(parked.handle)
                    gate.release.set()
                    assert (await self._answer(update)).reason == "grant_replaced"
                else:
                    await self._resume(parked.handle)
                result = await self._result(parked.handle, 120)
                desc = await parked.handle.describe()
                assert len(parked.requests) == 2
            assert result.ended == "approval wait expired"
            assert desc.close_time is not None and desc.start_time is not None
            took[refresh] = desc.close_time - desc.start_time
        assert abs((took[True] - took[False]).total_seconds()) < 30, took

    @pytest.mark.parametrize("held_open", ["read", "re-request"])
    async def test_a_transition_a_refresh_delays_past_the_deadline_keeps_its_interval(
        self, local_env, monkeypatch, held_open
    ):
        """The resume lands before the deadline and is handled after it,
        because the refresh's read or its re-request was in flight: one more
        interval follows, as without a refresh."""
        digest = {"current": "sha256:v1"}
        read, check = _gated_check(digest)
        asking = _HeldCall()

        async def hold(_inp):
            await asking.passing()
            return None

        async with self._short_park(local_env, monkeypatch, (digest, check), approval_hook=hold) as parked:
            gate = read if held_open == "read" else asking
            if held_open == "re-request":
                digest["current"] = "sha256:v2"
            gate.arm()
            update = await self._accepted(parked.handle, "refresh-delays")
            await gate.wait_entered()
            await self._resume(parked.handle)
            await anyio.sleep(6)
            gate.release.set()
            assert (await self._answer(update)).outcome == "superseded"
            result = await self._result(parked.handle)
        assert result.ended == "approval wait expired"
        assert read.calls == 2  # the refresh, the owed interval's tick

    @pytest.mark.parametrize("resumed", [False, True])
    async def test_a_delayed_tick_that_supersedes_still_gets_its_interval(self, local_env, monkeypatch, resumed):
        """The tick due before the deadline runs after it and supersedes: the
        fresh grant gets the interval it would have had. A resume inside that
        interval ends the park, as one after the deadline does without a
        refresh."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._short_park(local_env, monkeypatch, (digest, check)) as parked:
            gate.arm()
            update = await self._accepted(parked.handle, "refresh-then-rewrite")
            await gate.wait_entered()
            digest["current"] = "sha256:v2"  # after the refresh's read
            await anyio.sleep(6)
            gate.release.set()
            assert (await self._answer(update)).outcome == "unchanged"
            if resumed:
                await self._wait_idle(parked.handle, count=2)
                await self._resume(parked.handle)
            result = await self._result(parked.handle)
        assert result.ended == "approval wait expired"
        assert len(parked.requests) == (3 if resumed else 2)
        # The refresh, the delayed tick and, unless the resume ended the park,
        # the tick of the interval that followed.
        assert gate.calls == (2 if resumed else 3)

    @pytest.mark.parametrize("held_open", ["read", "hourly check"])
    async def test_a_transition_around_a_re_approval_refresh_restarts_the_tick(self, env, held_open):
        """The resume asks a new grant, and the next hourly check is an hour
        after that, not at the old tick time."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            await self._enter_reapproval_park(parked)
            if held_open == "read":
                await env.sleep(timedelta(minutes=40))
                gate.arm()
                update = await self._accepted(parked.handle, "refresh-restart")
                await gate.wait_entered()
                await self._resume(parked.handle)
                gate.release.set()
            else:
                async with self._tick_held(env, parked, gate):
                    update = await self._accepted(parked.handle, "refresh-restart")
                    await self._resume(parked.handle)
            assert (await self._answer(update)).reason == "grant_replaced"
            await self._wait_idle(parked.handle, count=3)
            read = gate.calls
            await env.sleep(timedelta(minutes=30))
            assert gate.calls == read
            await env.sleep(timedelta(minutes=35))
            assert gate.calls == read + 1
            await self._abandon(parked.handle)

    async def test_a_transition_already_answered_does_not_restart_a_later_tick(self, env):
        """In the re-approval park a resume lands during a refresh's re-request
        and the next request answers it: a later refresh keeps the tick."""
        digest = {"current": "sha256:v1"}
        read, check = _gated_check(digest)
        asking = _HeldCall()

        async def hold(_inp):
            await asking.passing()
            return None

        async with self._parked(env, digest, replace=[check], approval_hook=hold) as parked:
            await self._enter_reapproval_park(parked)
            digest["current"] = "sha256:v3"
            asking.arm()
            update = await self._accepted(parked.handle, "refresh-then-resume")
            await asking.wait_entered()
            await self._resume(parked.handle)
            asking.release.set()
            assert (await self._answer(update)).outcome == "superseded"
            await self._wait_idle(parked.handle, count=4)
            await env.sleep(timedelta(minutes=30))
            calls = read.calls
            assert (await self._refresh(parked.handle, "refresh-later")).outcome == "unchanged"
            await env.sleep(timedelta(minutes=35))
            assert read.calls == calls + 2  # that refresh, and the hourly check on time
            await self._abandon(parked.handle)

    @pytest.mark.parametrize("fails", [False, True])
    async def test_the_re_approval_park_answers_a_pending_refresh_on_every_exit(self, monkeypatch, fails):
        """The park's own contract. `run` answers a leftover refresh too, in the
        same workflow task, so no history can tell the two apart."""
        loop = DevLoopWorkflow(IssueRef(issue_url=self.URL))
        loop._grant_freshness = True
        pending = dev_loop._PendingRefresh(refresh_id="r", requested_by="operator", old_ref="aar", attempt=0)

        async def leaving(*_a, **_kw):
            assert loop._refresh_park
            loop._refresh_pending = pending
            if fails:
                raise RuntimeError("park failed")

        monkeypatch.setattr(loop, "_await_canonical_reapproval_loop", leaving)
        # Outside a workflow the replay-aware logger has no run to ask.
        monkeypatch.setattr(temporal_workflow, "logger", logging.getLogger("temporalio.workflow"))
        with pytest.raises(RuntimeError) if fails else contextlib.nullcontext():
            await loop._await_canonical_reapproval(IssueRef(issue_url=self.URL), "repo", None)
        assert not loop._refresh_park and loop._refresh_pending is None
        assert pending.result is not None
        assert (pending.result.outcome, pending.result.reason) == ("not_applicable", "park_ended")

    # -- cadence and deadline ---------------------------------------------

    async def _enter_reapproval_park(self, parked) -> None:
        """A decision on a stale grant: the loop parks again, before the flip."""
        parked.digest["current"] = "sha256:v2"
        await self._approve(parked.handle)
        await self._wait_idle(parked.handle, count=2)

    @pytest.mark.parametrize("park", ["main", "re-approval"])
    async def test_t15_refreshes_never_move_the_hourly_check(self, env, park):
        """Guard: the absolute `next_tick_at`. Refreshes every few minutes,
        then a rewrite: the hourly check still supersedes at about the hour,
        not an hour after the last refresh."""
        async with self._parked(env) as parked:
            if park == "re-approval":
                await self._enter_reapproval_park(parked)
            asked = len(parked.requests)
            for i in range(7):
                await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=30))
                assert (await self._refresh(parked.handle, f"refresh-c{i}")).outcome == "unchanged"
            assert len(parked.requests) == asked
            parked.digest["current"] = "sha256:vtick"
            spent = 7 * (REFRESH_MIN_SPACING + timedelta(seconds=30))
            await env.sleep(GRANT_FRESHNESS_INTERVAL - spent + timedelta(minutes=2))
            await self._wait_for(lambda: len(parked.requests) == asked + 1)
            await self._abandon(parked.handle)

    async def test_t15_refreshes_never_postpone_the_issue_read(self, env):
        """A closed issue still ends the main park at its six-hour read while
        refreshes arrive more often than the tick."""

        @activity.defn(name="get_issue_state")
        async def closed_issue(repo: str, issue_number: int) -> IssueState:
            return IssueState(state="closed", state_reason="completed", closed_at="2026-09-06T00:00:00Z")

        async with self._parked(env, replace=[closed_issue]) as parked:
            started = await env.get_current_time()
            for i in range(21):  # seven hours, one refresh each twenty minutes
                await env.sleep(timedelta(minutes=20 if i else 10))
                if (await parked.handle.describe()).status != WorkflowExecutionStatus.RUNNING:
                    break
                await self._refresh(parked.handle, f"refresh-i{i}")
            result = await self._result(parked.handle)
            closed = (await parked.handle.describe()).close_time
        assert result.ended and result.ended.startswith("source issue closed")
        assert closed is not None and closed - started < APPROVAL_POLL_INTERVAL + timedelta(minutes=30)

    async def _park_waiting(self, handle) -> float:
        """Seconds the run spent waiting on park timers, plus the time each
        refresh-only wake spent working before it resumed its timer. Unlike
        the run's duration, this does not drift with activity latency."""
        events = (await handle.fetch_history()).events
        started: dict[str, float] = {}
        total, woke_at = 0.0, None
        for e in events:
            at = e.event_time.seconds + e.event_time.nanos / 1e9
            if e.HasField("timer_started_event_attributes"):
                started[e.timer_started_event_attributes.timer_id] = at
                if woke_at is not None:
                    total, woke_at = total + at - woke_at, None
            elif e.HasField("timer_fired_event_attributes"):
                total += at - started.pop(e.timer_fired_event_attributes.timer_id)
            elif e.HasField("timer_canceled_event_attributes"):
                total += at - started.pop(e.timer_canceled_event_attributes.timer_id)
                woke_at = at
            elif e.HasField("workflow_execution_signaled_event_attributes"):
                woke_at = None
        return total

    async def _latest_timer_start(self, handle) -> float:
        events = (await handle.fetch_history()).events
        return [
            e.event_time.seconds + e.event_time.nanos / 1e9
            for e in events if e.HasField("timer_started_event_attributes")
        ][-1]

    async def _seconds_until_end(self, handle, origin: float) -> float:
        last = (await handle.fetch_history()).events[-1].event_time
        return last.seconds + last.nanos / 1e9 - origin

    @pytest.mark.parametrize("park, late", [
        ("main", "unchanged"), ("main", "superseded"), ("re-approval", "unchanged"), ("re-approval", "superseded"),
    ])
    async def test_t19_refreshes_do_not_move_the_deadline(self, env, park, late):
        """A loop that receives refreshes, the last one close to the deadline,
        expires when one that receives none does, within the existing 1 s
        floor: at the first hourly tick at or past the deadline in the main
        park, at the deadline in the re-approval park. In the main park the last hourly timer ends a few minutes after
        the deadline, so its late refresh is sent in that window; its end
        drifts with every tick's activity latency, so its timer waits are
        compared. The re-approval park ends at an absolute deadline set when
        its first timer starts, so there the end is compared: its timer waits
        shrink with that latency."""
        wait = dev_loop.CANONICAL_APPROVAL_WAIT
        near = wait + timedelta(minutes=1) if park == "main" else wait - timedelta(minutes=1)
        if park == "main":
            reason = "approval wait expired"
            end = GRANT_FRESHNESS_INTERVAL * math.ceil(wait / GRANT_FRESHNESS_INTERVAL)
        else:
            reason, end = "approval refused: re-approval wait expired", wait
        waited, durations = {}, {}
        for refresh in (False, True):
            async with self._parked(env) as parked:
                if park == "re-approval":
                    await self._enter_reapproval_park(parked)
                    origin = await self._latest_timer_start(parked.handle)
                entered = await env.get_current_time()
                if refresh:
                    await self._refresh(parked.handle, "refresh-d1")
                    await env.sleep(near - timedelta(minutes=30))
                    await self._refresh(parked.handle, "refresh-d2")
                    await env.sleep(entered + near - await env.get_current_time())
                    if late == "superseded":
                        parked.digest["current"] = "sha256:vlate"
                    assert (await self._refresh(parked.handle, "refresh-d3")).outcome == late
                result = await self._result(parked.handle, 120)
                if park == "main":
                    waited[refresh] = await self._park_waiting(parked.handle)
                else:
                    waited[refresh] = await self._seconds_until_end(parked.handle, origin)
                desc = await parked.handle.describe()
            assert result.ended == reason
            assert desc.close_time is not None and desc.start_time is not None
            durations[refresh] = desc.close_time - desc.start_time
        assert all(abs(seconds - end.total_seconds()) <= 1.0 for seconds in waited.values()), (waited, end)
        assert abs(waited[True] - waited[False]) <= 1.0, waited
        assert abs((durations[True] - durations[False]).total_seconds()) < 30, durations

    # -- a replaced grant -------------------------------------------------

    async def test_t16_a_refresh_accepted_during_the_hourly_check_reports_the_replacement(self, env):
        """Guard: the attempt comparison. The tick supersedes while the
        refresh waits, so the refresh reports `grant_replaced` and no second
        grant is asked."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            digest["current"] = "sha256:v2"
            async with self._tick_held(env, parked, gate):
                update = await self._accepted(parked.handle, "refresh-tick")
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("superseded", "grant_replaced")
            assert (outcome.old_ref, outcome.new_ref) == ("aar_test", "aar_test_a1")
            assert len(parked.requests) == 2 and len(parked.comments) == 1
            # A full interval from the new grant: no tick follows at once.
            await env.sleep(timedelta(minutes=1))
            assert gate.calls == 1
            await self._abandon(parked.handle)

    @pytest.mark.parametrize("held_open", ["hourly check", "refresh read"])
    async def test_t16_a_transition_replaces_the_grant(self, env, held_open):
        """A resume lands while the refresh waits behind the tick, or while its
        own read is in flight: `grant_replaced`, one new request, no second
        read."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            if held_open == "hourly check":
                async with self._tick_held(env, parked, gate):
                    update = await self._accepted(parked.handle, "refresh-transition")
                    await self._resume(parked.handle)
            else:
                gate.arm()
                update = await self._accepted(parked.handle, "refresh-transition")
                await gate.wait_entered()
                await self._resume(parked.handle)
                gate.release.set()
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("superseded", "grant_replaced")
            assert (outcome.old_ref, outcome.new_ref) == ("aar_test", "aar_test_a1")
            assert len(parked.requests) == 2 and gate.calls == 1
            await self._abandon(parked.handle)

    async def test_t16_the_re_approval_park_answers_a_replaced_grant_at_once(self, env):
        """There the new grant is asked before the refresh is processed, so no
        later request would answer a `held` refresh."""
        digest = {"current": "sha256:v1"}
        gate, check = _gated_check(digest)
        async with self._parked(env, digest, replace=[check]) as parked:
            await self._enter_reapproval_park(parked)
            digest["current"] = "sha256:v3"
            async with self._tick_held(env, parked, gate):
                update = await self._accepted(parked.handle, "refresh-late-replacement")
            outcome = await self._answer(update)
            assert (outcome.outcome, outcome.reason) == ("superseded", "grant_replaced")
            assert (outcome.old_ref, outcome.new_ref) == ("aar_test_a1", "aar_test_a2")
            assert (await parked.handle.describe()).status == WorkflowExecutionStatus.RUNNING
            assert len(parked.requests) == 3
            await self._abandon(parked.handle)

    async def test_t16_a_held_refresh_is_not_processed_twice(self, env):
        """A resume lands while the re-request of a refresh-driven supersede is
        in flight: that answer is not adopted, the refresh stays held for the
        next request and the digest is not read again."""
        digest = {"current": "sha256:v1"}
        read, check = _gated_check(digest)
        gate = _HeldCall()

        async def hold(_inp):
            await gate.passing()
            return None

        async with self._parked(env, digest, replace=[check], approval_hook=hold) as parked:
            digest["current"] = "sha256:v2"
            gate.arm()
            update = await self._accepted(parked.handle, "refresh-held")
            await gate.wait_entered()
            await self._resume(parked.handle)
            gate.release.set()
            outcome = await self._answer(update)
            assert outcome.outcome == "superseded"
            assert (outcome.old_ref, outcome.new_ref) == ("aar_test", "aar_test_a2")
            assert len(parked.requests) == 3 and read.calls == 1
            await self._abandon(parked.handle)

    @pytest.mark.parametrize("entry", ["stale decision", "resume"])
    async def test_t11_the_re_approval_park_serves_a_refresh(self, env, entry):
        """A decision on a stale grant, or a resume between the decision and
        the flip, parks the loop for a fresh grant (`after_flip=False`):
        `unchanged` and `unknown` ask no new grant (guard: `ticked = True`), a
        rewrite supersedes there too."""
        digest = {"current": "sha256:v1"}
        gate, find = _gated_slug()
        async with self._parked(env, digest, replace=[find]) as parked:
            if entry == "resume":
                gate.arm()  # the slug lookup before the flip
                await self._approve(parked.handle)
                await gate.wait_entered()
                await self._resume(parked.handle)
                gate.release.set()
                await self._wait_idle(parked.handle, count=2)
            else:
                await self._enter_reapproval_park(parked)
            assert (await self._refresh(parked.handle, "refresh-r1")).outcome == "unchanged"
            assert len(parked.requests) == 2
            digest["unreadable"] = True
            await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=1))
            assert (await self._unreadable_refresh(env, parked.handle, "refresh-r2")).outcome == "unknown"
            assert len(parked.requests) == 2
            digest["unreadable"] = False
            digest["current"] = "sha256:v3"
            await env.sleep(REFRESH_MIN_SPACING + timedelta(seconds=1))
            outcome = await self._refresh(parked.handle, "refresh-r3")
            assert (outcome.outcome, outcome.new_ref) == ("superseded", "aar_test_a2")
            assert len(parked.requests) == 3 and parked.delegated == []
            await self._approve(parked.handle, "aar_test_a2")
            await self._result(parked.handle, 60)
        assert [d.approval_ref for d in parked.delegated] == ["aar_test_a2"]

    # -- tests that count history events or depend on server behaviour ------

    async def _event_count(self, handle) -> int:
        return len((await handle.fetch_history()).events)

    async def test_t1_an_investigating_loop_refuses_without_history(self, local_env):
        """While the investigator runs, the loop has not reached its park. The
        validator order of the design answers `freshness_not_enabled` there
        (the marker is recorded at park entry)."""
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(_params):
            entered.set()
            await release.wait()

        activities, _c, _ran, _o = _fake_activities(released=True, investigate_hook=hold)
        async with Worker(local_env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await local_env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(20):
                await entered.wait()
            before = await self._event_count(handle)
            assert await self._refused(handle) == "freshness_not_enabled"
            assert await self._event_count(handle) == before
            release.set()
            await self._abandon(handle)

    async def test_t1_a_merge_watching_loop_refuses_without_history(self, local_env):
        still_open = PRState(found=True, state="OPEN", pr_url="https://github.com/mctlhq/mctl-telegram/pull/9")
        async with self._parked(local_env, pr_states=[still_open]) as parked:
            await self._approve(parked.handle)
            await self._wait_idle(parked.handle, "get_pr_state")
            before = await self._event_count(parked.handle)
            assert await self._refused(parked.handle) == "not_parked"
            assert await self._event_count(parked.handle) == before
            # The watch observes `abandon` only at its next poll, minutes away.
            await parked.handle.terminate()

    async def test_t18_oversized_fields_are_refused_without_history(self, local_env):
        """Guard: each bound, the undeclared fields included."""
        async with self._parked(local_env) as parked:
            before = await self._event_count(parked.handle)
            for args, rid in (
                ([RefreshRequest(requested_by="x" * 129)], None),
                ([RefreshRequest(reason="x" * 513)], None),
                ([RefreshRequest(requested_by="ok")], "refresh-" + "x" * 130),
                ([{"requested_by": "ok", "junk": "x" * 1_000_000}], None),
                ([{"requested_by": 7}], None),
                (["not a request"], None),
            ):
                assert await self._refused(parked.handle, rid, *args) == "invalid_request", rid
            # A second argument is not part of the message.
            with anyio.fail_after(30), pytest.raises(WorkflowUpdateFailedError):
                await parked.handle.execute_update(
                    REFRESH_APPROVAL_UPDATE, args=[RefreshRequest(), "x" * 1_000_000], id="refresh-extra"
                )
            assert await self._event_count(parked.handle) == before
            # The longest declared strings still pass, whatever JSON does to them.
            longest = RefreshRequest(requested_by="\x01" * 128, reason="\U0001f600" * 512)
            with anyio.fail_after(30):
                outcome = await parked.handle.execute_update(
                    REFRESH_APPROVAL_UPDATE, longest, id="refresh-longest", result_type=RefreshOutcome
                )
            assert outcome.outcome == "unchanged"
            await self._abandon(parked.handle)

    async def test_t9_the_history_cost_of_a_refresh_is_bounded(self, local_env):
        """Ceilings of design.md section 4: 18 events for `unchanged`, 45 for
        `superseded` (which includes the re-request, comment and notify)."""
        for changed, ceiling in ((False, 18), (True, 45)):
            async with self._parked(local_env) as parked:
                before = await self._event_count(parked.handle)
                if changed:
                    parked.digest["current"] = "sha256:v2"
                outcome = await self._refresh(parked.handle)
                assert outcome.outcome == ("superseded" if changed else "unchanged")
                await self._wait_idle(parked.handle, count=2 if changed else 1)
                grown = await self._event_count(parked.handle) - before
                assert 0 < grown <= ceiling, (changed, grown)
                await self._abandon(parked.handle)

    async def test_the_rollback_listing_finds_the_runs_that_accepted_a_refresh(self, local_env):
        """The listing of the rollback procedure
        (docs/runbooks/dev-loop-refresh-approval.md): the patch marker is in
        `TemporalChangeVersion`, and only a run that accepted a refresh
        matches."""
        info = await local_env.client.workflow_service.get_system_info(GetSystemInfoRequest())
        assert info.server_version == "1.31.0"
        query = re.search(r'--query "([^"]+)"', _REFRESH_RUNBOOK_TEXT)
        assert query is not None
        async with self._parked(local_env) as refreshed:
            untouched = await local_env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL, work_item_id="wi-2"),
                id=f"dev-loop-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
            )
            await self._wait_idle(untouched)
            await self._refresh(refreshed.handle)
            with anyio.fail_after(30):
                while True:
                    running = {
                        w.id async for w in local_env.client.list_workflows("ExecutionStatus = 'Running'")
                    }
                    blocking = {w.id async for w in local_env.client.list_workflows(query.group(1))}
                    if {refreshed.handle.id, untouched.id} <= running and blocking:
                        break
                    await anyio.sleep(0.2)
            assert blocking == {refreshed.handle.id}
            await self._abandon(refreshed.handle)
            await self._abandon(untouched)
            with anyio.fail_after(30):
                while [w.id async for w in local_env.client.list_workflows(query.group(1))]:  # noqa: ASYNC110
                    await anyio.sleep(0.2)

    def test_the_runbook_names_every_outcome_and_reason(self):
        text = _REFRESH_RUNBOOK_TEXT
        values = {
            getattr(dev_loop, name) for name in dir(dev_loop)
            if name.startswith("REFRESH_") and isinstance(getattr(dev_loop, name), str)
        }
        assert len(values) >= 18
        # The error type, the Update name and the marker are named too.
        missing = sorted(v for v in values if v not in text)
        assert not missing
        for number in (
            REFRESH_MAX_PER_RUN, int(REFRESH_MIN_SPACING.total_seconds() // 60),
            dev_loop._MAX_REFRESH_PAYLOAD, dev_loop._MAX_REQUESTED_BY, dev_loop._MAX_REASON,
        ):
            assert re.search(rf"\b{number}\b", text), number

    async def test_t14_an_unknown_id_starts_nothing_and_a_closed_run_is_not_found(self, local_env, monkeypatch, capsys):
        from orchestrator.temporal import cli

        async def _connect(*_a, **_kw):
            return local_env.client

        async def _send(wid, rid=None):
            with anyio.fail_after(30):
                return await cli.refresh_approval(wid, "op", "why", rid)

        monkeypatch.setattr(cli, "connect", _connect)
        before = [w.id async for w in local_env.client.list_workflows()]
        assert await _send("dev-loop-does-not-exist") == 1
        assert "workflow not found for ID" in capsys.readouterr().err
        assert [w.id async for w in local_env.client.list_workflows()] == before
        async with self._parked(local_env) as parked:
            first = await self._refresh(parked.handle, "refresh-kept")
            await self._abandon(parked.handle)
            assert await _send(parked.handle.id, "refresh-closed") == 1
            assert "workflow execution already completed" in capsys.readouterr().err
            # An id accepted before the run closed returns its original result.
            assert await self._refresh(parked.handle, "refresh-kept") == first

    async def test_t14_a_client_deadline_is_pending_and_the_same_id_retries(self, local_env, monkeypatch, capsys):
        from orchestrator.temporal import cli

        async def _connect(*_a, **_kw):
            return local_env.client

        async def _send(wid):
            with anyio.fail_after(30):
                return await cli.refresh_approval(wid, "op", "why", "refresh-late")

        monkeypatch.setattr(cli, "connect", _connect)
        digest = {"current": "sha256:v1"}
        activities, _c, investigate_ran, _o = _fake_activities(released=True, digest_state=digest)
        wid = f"dev-loop-test-{uuid.uuid4()}"
        async with Worker(local_env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            handle = await local_env.client.start_workflow(
                DevLoopWorkflow.run, IssueRef(issue_url=self.URL), id=wid, task_queue=TASK_QUEUE,
            )
            with anyio.fail_after(20):
                await investigate_ran.wait()
            await self._wait_idle(handle)
        # No worker polls now: nothing is known, so it is `pending`, never a refusal.
        monkeypatch.setattr(cli, "REFRESH_CLIENT_DEADLINE", timedelta(seconds=2))
        assert await _send(wid) == 3
        out = capsys.readouterr().out
        assert out.startswith("pending") and "refresh-late" in out
        async with Worker(local_env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
            code = await _send(wid)
            captured = capsys.readouterr()
            assert code == 0, (captured.out, captured.err)
            assert captured.out.startswith("unchanged")
            await self._abandon(handle)
