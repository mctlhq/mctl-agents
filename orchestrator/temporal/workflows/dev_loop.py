"""DevLoopWorkflow: the durable orchestrator for one GitHub issue's path
through investigate -> human approval -> implement.

This is the phase-4 "first vertical slice" from the plan, deliberately
narrower than the full issue -> ... -> deploy -> monitor pipeline: it covers
exactly the acceptance slice the plan defines ("mctl_trigger_issue ->
Temporal -> registry resolve -> Argo investigate -> proposal in gitops ->
approval signal -> implement -> PR"). The review/fix loop (shepherd) and
deploy/monitor stages are phase 5/6 work, layered on top of this workflow
once the slice is proven, not reimplemented here.

Approval is atomic as of the phase-5 cutover (mctl-agents#150): `approve()`
unblocks this workflow's wait_condition AND the workflow then submits the
`mctl-agents-approve` CWFT, which flips exactly this issue's proposal from
`proposed` to `accepted` as a gitops commit under the
`mctl-gitops-main-writes` mutex. The flip runs inside Argo because this
worker deliberately holds no gitops checkout or deploy key — every gitops
write must go through Argo. The signal optionally carries the approver's
identity, which lands in the proposal's approval block, the gitops commit
message, and the execution audit trail. The flip CWFT is idempotent
(already-accepted is a successful no-op), so a Temporal retry or a racing
manual approve never fails the loop. Histories recorded before this change
replay the legacy signal-only branch via workflow.patched("atomic-approve");
for those in-flight loops the manual gitops flip remains the affordance.

Grant freshness (mctl-agents#701, #681, mctlhq/.github#182): a canonical
loop's `aar_` is bound to the proposal content digest read when it was
asked. `@MCTL reinvestigate` rewrites the proposal without signalling the
loop, so under the `grant-freshness` patch the loop re-reads the digest
(`check_grant_freshness`) every `GRANT_FRESHNESS_INTERVAL` while parked and
once more immediately before `_delegated_approve`. On a mismatch it
supersedes the grant (a `GRANT_SUPERSEDED` log naming both digests, an issue
comment naming the fresh `aar_`), never adopts the old ref again, and asks a
new grant on the same `we_` as a new attempt; an unreadable digest never
counts as a match, and `MAX_GRANT_SUPERSEDES` bounds the cycle. Histories
without the marker replay the previous commands unchanged.

On-demand refresh (mctl-agents#1154): the Workflow Update `refresh_approval.v1`
(`RefreshRequest` in, `RefreshOutcome` out) makes the approval park run that
same check now instead of at the next hourly tick. It decides nothing and
never starts a workflow. Operator command, caller contract and rollback:
docs/runbooks/dev-loop-refresh-approval.md. In short:

- Outcomes: `unchanged` (digest still matches), `superseded` (it changed: the
  existing supersede and re-request ran, `old_ref` and `new_ref` name both
  grants), `unknown` (the digest could not be read: fail-closed, never to be
  treated as `unchanged`) and `not_applicable` with a reason. A client that
  hears nothing before its deadline has `pending`, not a refusal: retry with
  the same update id.
- Refusals are raised by the validator as `ApplicationError` of type
  `RefreshNotApplicable` with the reason in `details[0]`, and write no history:
  `disabled`, `invalid_request`, `abandoned`, `freshness_not_enabled`,
  `not_parked`, `in_flight`, `already_decided`, `no_bound_grant` (retryable),
  `budget_exhausted` (`REFRESH_MAX_PER_RUN`), `supersede_budget`
  (`REFRESH_SUPERSEDE_RESERVE` kept for the hourly tick) and `rate_limited`
  (`REFRESH_MIN_SPACING`). A refresh accepted and then overtaken answers
  `not_applicable` with `already_decided`, `abandoned` or `park_ended`, or
  `superseded` with `grant_replaced`.
- Transport: a closed run and an unknown id are both NOT_FOUND and differ only
  by message; an unknown update name is a generic failure naming the handler.
  Send it only to an existing workflow (`get_workflow_handle`), never with a
  start or with-start call. `DEVLOOP_REFRESH_ENABLED` (worker env, read at
  import, default on; anything but `true` refuses with `disabled`) is the
  rollback switch: a run that accepted a refresh cannot be replayed by an
  older worker.
- A refresh does not move the park's end: after a wake caused only by a
  refresh the running timer is resumed, even past the deadline, and a tick or
  a transition that a refresh delayed past the deadline still gets its next
  interval.

The implement step stays scoped to this issue's own repo AND its own
proposal slug (see `_target_repo` and `find_proposal_slug` below), so even
a mis-signalled approve can never implement a different repo's — or a
different issue's — proposal.

The approval park is bounded (mctl-agents#420): `run()` no longer parks at
an unbounded `wait_condition`. Under the `approval-watch` patch it polls
every `APPROVAL_POLL_INTERVAL`, re-reading the source issue's state and
ending the execution if the issue closed while parked, and gives up at
`APPROVAL_WAIT_DEADLINE` if nothing resolves the wait first. An `abandon`
signal (a graceful, cluster-access-free alternative to Temporal
`terminate`) ends either this park or an in-progress merge watch at their
next observation point. The post-implement merge watch (`_watch_pr`) itself
ends early, under the `proposal-terminal-end` patch, when the proposal's own
`.status.yaml` `status:` reaches a `LOOP_TERMINAL_PROPOSAL_STATUSES` member
(`needs-triage`, `review-stuck`, `rejected`, `error`) on
`PROPOSAL_TERMINAL_CONFIRM_POLLS` consecutive polls with no pull request
linked and none resolved OPEN earlier in the watch (mctl-agents#516). This ends
a PR-less watch sooner than the `pr_lookup_grace_polls` give-up that already
bounded it, and records why --
`merged` deliberately does NOT trigger this exit, since the existing
MERGED/CLOSED pull-request arm already ends the watch and is what drives the
deploy-observation and incident-watch stages. Every one of these paths
records why it ended in `DevLoopResult.ended`.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RawValue, RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
)
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)

with workflow.unsafe.imports_passed_through():
    from orchestrator import human_input, tracing
    from orchestrator.lifecycle.contract import (
        OWNED_BY_OTHER,
        UNKNOWN,
        UNOWNED,
        EntityRef,
    )
    from orchestrator.temporal.activities.action_approval import GatedActionInput
    from orchestrator.temporal.activities.argo import SubmitAndWaitInput, WorkflowResult, submit_and_wait
    from orchestrator.temporal.activities.canonical_execution import (
        ENSURE_EXECUTION_TIMEOUT,
        EnsuredExecution,
        EnsureExecutionInput,
        ensure_issue_execution,
    )
    from orchestrator.temporal.activities.decide_notify import (
        DecideNotifyInput,
        DecideNotifyResult,
        notify_devloop_decision,
    )
    from orchestrator.temporal.activities.delegated_approval import (
        ApprovalRequestInput,
        ApprovalRequestResult,
        DelegatedApproveInput,
        DelegatedApproveResult,
        GrantFreshnessInput,
        GrantFreshnessResult,
        check_grant_freshness,
        request_devloop_approval,
        submit_delegated_approve,
    )
    from orchestrator.temporal.activities.deploy_state import (
        DeployStatus,
        DeployTarget,
        ReleaseInfo,
        get_deploy_status,
        get_release_after,
        resolve_deploy_target,
    )
    from orchestrator.temporal.activities.execution_requests import (
        AdvanceInput,
        BindInput,
        BoundExecution,
        advance_dispatched_execution,
        bind_dispatched_execution,
    )
    from orchestrator.temporal.activities.human_input import find_human_input_request
    from orchestrator.temporal.activities.identity import MintedContext, MintRequest, mint_execution_context
    from orchestrator.temporal.activities.incidents import (
        Incident,
        IncidentQueryResult,
        list_service_incidents,
    )
    from orchestrator.temporal.activities.issue_state import IssueState, get_issue_state, post_issue_comment
    from orchestrator.temporal.activities.lifecycle import (
        OwnershipRequest,
        OwnershipResult,
        lifecycle_ownership,
    )
    from orchestrator.temporal.activities.pr_state import PRState, get_pr_state
    from orchestrator.temporal.activities.proposals import find_proposal_slug, read_proposal_status
    from orchestrator.temporal.activities.registry import ResolvedRelease, resolve_agent_release
    from orchestrator.temporal.activities.security_findings import security_record_landed
    from orchestrator.temporal.activities.state import ExecutionRecord, record_execution
    from orchestrator.temporal.constants import (
        EXECUTION_TASK_QUEUE,
        IMPLEMENTATION_OPERATION,
        IMPLEMENTATION_TASK_QUEUE,
    )
    from orchestrator.temporal.implement_outcome import (
        Outcome,
        classify,
        finalization_evidence,
    )
    from orchestrator.temporal.implement_outcome import (
        pre_start_reason as render_pre_start_reason,
    )
    from orchestrator.temporal.issue_ref import parse_issue_url, request_engine_ref, run_engine_ref
    from orchestrator.temporal.workflows.action_approval import (
        DEFAULT_MAX_WAIT_SECONDS,
        GATED_ACTIVITY_TIMEOUT,
        OUTCOME_BLOCKED,
        OUTCOME_CONSUMED,
        OUTCOME_DENIED,
        OUTCOME_EFFECT_FAILED,
        OUTCOME_EXPIRED,
        OUTCOME_REFUSED,
        OUTCOME_TIMED_OUT,
        ApprovalWaitResult,
        run_gated_action,
    )
    from orchestrator.work_context.contract import (
        ACTOR_KINDS,
        PRINCIPAL_ID_RE,
        SURFACE_KINDS,
        ActorRef,
        ExecutionRef,
        SurfaceRef,
        execution_id_for,
    )
    from orchestrator.work_context.execution_requests import KIND_RESUME, KIND_START, KINDS

ENVIRONMENT = "production"

# Workflow-phase vocabulary (mctlhq/mctl-agents#333, ADR 013). Introduced
# alongside the durable clarification wait — before this there was no
# phase vocabulary at all; "WAITING_FOR_APPROVAL" merely NAMES the existing
# `wait_condition(lambda: self._approved)` below so the two durable gates
# are distinguishable by construction, not just by comment.
RUNNING = "RUNNING"
WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
WAITING_FOR_INPUT = "WAITING_FOR_INPUT"
INPUT_TIMED_OUT = "INPUT_TIMED_OUT"

# Ceiling on queued-but-unvalidated `human_input_response` payloads. One
# valid answer resolves a wait, so anything past a small burst is a
# misbehaving surface, not a legitimate backlog — payloads beyond the cap
# (or arriving while no wait is pending) are counted and dropped, mirroring
# `resume`'s bounded-state invariant. Rejected payloads are pruned as they
# are rejected, so only genuinely pending entries count toward the cap.
HUMAN_INPUT_RESPONSE_QUEUE_LIMIT = 16

# How much older than this execution's own start a request's `created_at`
# may be before the request is retired as another execution's leftover.
# Generous against clock skew between the sealing container and Temporal,
# tiny against the hours-to-days age of a real leftover.
HUMAN_INPUT_PRIOR_RUN_SLACK = timedelta(minutes=10)

# The Argo CWFTs already retry within a run (second-OAuth-account fallback on
# a 429/five_hour limit) — see activities/argo.py's module docstring. A
# Temporal retry that re-submitted on top of that would multiply real SDK
# runs, so this bound only exists to let a retried attempt RESUME polling
# (via activity.info().heartbeat_details, see submit_and_wait) after a worker
# crash or missed heartbeat — submit_and_wait detects "already submitted" and
# refuses to re-POST once it has a workflow_name (including the "submitted
# but name unparseable" sentinel, which fails loudly instead of guessing).
# The only gap this doesn't close: a crash strictly between the Argo POST
# succeeding and the first activity.heartbeat() call actually landing at the
# Temporal server — vanishingly small (no I/O in between), but real. 3, not
# unlimited: still fail loudly on a genuinely wedged activity rather than
# retry forever.
SDK_STEP_RETRY_POLICY = RetryPolicy(maximum_attempts=3)
SDK_STEP_TIMEOUT = timedelta(hours=2)
# Deliberately no schedule_to_start_timeout and no schedule_to_close_timeout
# on submit_and_wait — see _run_cwft. On the implementation queue (#395) the
# schedule-to-start wait IS the admission queue: bounding it would turn
# "waiting for capacity" into a failure, which is the shape of the bug
# admission exists to remove.

# How many times an implement submit that never started an implementer pod
# is re-submitted before the loop gives up (#395, implement_outcome.py).
# A pre-start failure attempted nothing — it waited on capacity or a mutex
# and was killed by a deadline, or Argo accepted the workflow and never
# scheduled the pod — so it is not an implementation attempt and needs no
# human. Bounded, because a cluster that cannot start pods at all must
# eventually surface as a failed loop rather than resubmit forever.
MAX_PRESTART_REQUEUES = 3
# ...and waited between, so the bound is a time budget and not a burst.
# A pre-start cause can be fast: Argo accepts the workflow and the pod is
# never scheduled (quota, taint, an admission webhook), which comes back in
# seconds. Requeueing straight away would spend all three tries before the
# transient condition could clear and fail a loop that a minute of patience
# would have saved. The sleep costs nothing — a requeue is not an attempt,
# and the wait does not touch the implementation slot, which the completed
# activity already released.
#
# The budget is also spent by the Argo-side mutex: admission lets N
# implement submits exist at once, so if the CWFT's `synchronization` mutex
# is narrower than N, the surplus queues inside Argo against its own
# deadline and comes back pre_start. That is requeued rather than lost, but
# N and the mutex capacity have to move together — ADR-008 D7 records that
# the gitops mutex is expected to be at least N.
PRESTART_REQUEUE_BACKOFF = timedelta(minutes=2)
SDK_STEP_HEARTBEAT_TIMEOUT = timedelta(minutes=2)

FAST_ACTIVITY_TIMEOUT = timedelta(seconds=30)
# Bounded, not the Temporal default of unlimited attempts: resolve/record are
# plain HTTP round trips to mctl-api, so a handful of retries covers a real
# transient blip. Unlimited retries on _record in particular would otherwise
# wedge wait_condition forever if mctl-api's executions endpoint were ever
# down — the real SDK work (submit_and_wait) already succeeded by the time
# _record runs, so its own failure must never block workflow progress (see
# _record's try/except below).
FAST_ACTIVITY_RETRY_POLICY = RetryPolicy(maximum_attempts=5)

# mctl-agents#809: the security landed-revision bind lists up to 10 pages and
# reads each candidate, so it gets a longer bound than a single round trip.
SECURITY_LANDED_TIMEOUT = timedelta(minutes=2)
SECURITY_LANDED_RETRY_POLICY = RetryPolicy(maximum_attempts=3)

# find_proposal_slug hits GitHub, not mctl-api: its worst realistic failure
# is a rate limit whose reset window is up to an hour. FAST (5 attempts,
# default backoff) burns through in under a minute and would permanently
# fail the workflow over a transient limit — reintroducing the manual
# re-trigger toil this fix exists to remove. Spread bounded retries across
# well over an hour instead; the activity is one cheap GET, so patience is
# free. Still bounded: a genuinely broken lookup must eventually surface.
SLUG_LOOKUP_TIMEOUT = timedelta(seconds=30)
SLUG_LOOKUP_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=15),
    maximum_attempts=12,
)

# The approve CWFT is clone + one-line flip + push — no agent, no SDK, and
# its own activeDeadlineSeconds is 600. Anything near SDK_STEP_TIMEOUT here
# would just mean a wedged mutex holding the loop for hours.
APPROVE_STEP_TIMEOUT = timedelta(minutes=15)

# mctl-agents#420: the approval park (`workflow.wait_condition` a few lines
# into `run()`) had no bound of its own -- every other stage in this module
# does. Matched to `MERGE_WATCH_DEADLINE` so the worst-case lifetime of an
# execution is two bounded fortnights, not infinity: 56 polls over the
# deadline is a negligible history footprint against Temporal's 50k event
# limit, two orders of magnitude below the ~1344 polls `_watch_pr` already
# budgets for its own 14-day watch.
APPROVAL_POLL_INTERVAL = timedelta(hours=6)
APPROVAL_WAIT_DEADLINE = timedelta(days=14)

#: mctlhq/mctl-agents#636 (mctl-api#571, #376 Slice C). Guards the canonical
#: identity path of a NEW loop: its own WorkItem and `we_` from the start, an
#: `aar_` bound to that `we_` before the human is asked, and the approve
#: operation exercised through a run token on that grant instead of a direct
#: `mctl-agents-approve` CWFT carrying a free-text approver. Evaluated once,
#: at the start of a loop that is not a continued merge watch. A history
#: recorded before it never records the marker and replays the legacy path
#: verbatim; a history that does record it has no legacy branch to fall back
#: to, whatever the outcome (fail closed).
CANONICAL_APPROVAL_PATCH = "canonical-approval"
#: The `ApplicationError.type` of a start that could not obtain its canonical
#: WorkItem/`we_`: the loop fails here, it never runs without an identity.
CANONICAL_EXECUTION_ERROR_TYPE = "CanonicalExecutionRefused"
#: Bounded: a grant is spent by the first request mctl-api accepts, so a
#: blind retry of an ambiguous one meets `approval_consumed` and stops there.
DELEGATED_APPROVE_RETRY_POLICY = RetryPolicy(maximum_attempts=3)
#: How long the loop's `aar_` stays decidable, and so how long it parks for:
#: mctl-api caps a request at 7 days, so the 14-day park of the legacy path
#: would outlive any grant it could still be approved with. A literal, not
#: derived from `action_approvals.MAX_TTL_S`: it times parks already in
#: flight, so a later change to that constant must not move their deadline
#: on replay (tests/test_dev_loop_workflow.py pins the two together).
CANONICAL_APPROVAL_WAIT = timedelta(seconds=7 * 24 * 3600 - 300)
#: The shape of an `approval_ref` this loop accepts from a signal: mctl-api's
#: `aar_` ids. Anything else is ignored, so a malformed value never reaches an
#: HTTP header as a transport error instead of a typed refusal.
_APPROVAL_REF = re.compile(r"aar_[A-Za-z0-9_-]{1,124}")
#: How many signalled refs a run remembers: enough for every attempt a loop
#: plausibly makes, bounded so a signal flood cannot grow workflow state.
_MAX_SIGNALLED_REFS = 16
#: mctlhq/mctl-agents#701 (mctlhq/.github#182). A canonical loop proves its
#: pending grant still describes the current proposal bytes before it
#: presents or spends it, and supersedes it when a rewrite (for example
#: `@MCTL reinvestigate`) changed them. Evaluated once when the canonical
#: park begins; a history without the marker replays the old commands.
GRANT_FRESHNESS_PATCH = "grant-freshness"
#: How often a parked canonical loop re-reads the proposal digest. Budget: one
#: hour over a ~7 day `CANONICAL_APPROVAL_WAIT` is at most ~168 ticks (about
#: 1,700 history events, ~840 gitops API reads), well under Temporal's
#: 10,240-event warn limit. A 15-minute cadence would be ~672 ticks and
#: ~7,000 events, the same history-budget problem the merge watch hops around.
GRANT_FRESHNESS_INTERVAL = timedelta(hours=1)
#: Supersedes one loop tolerates before it ends rather than ask again.
MAX_GRANT_SUPERSEDES = 8
SUPERSEDE_REASON = "superseded: proposal rewritten"
_MAX_SUPERSEDED_REFS = 16
#: mctlhq/mctl-agents#1154: an operator asks a parked canonical loop to run
#: the `grant-freshness` check now, instead of at the next hourly tick. It is a
#: Workflow Update, so the caller gets a typed `RefreshOutcome` and a request
#: that cannot apply is refused by the validator without writing history. The
#: marker is evaluated lazily by the first ACCEPTED refresh of a run, so a
#: history without a refresh never records it. The refresh decides nothing: it
#: re-reads the digest and, on a change, takes the existing supersede and
#: re-request path.
REFRESH_APPROVAL_UPDATE = "refresh_approval.v1"
GRANT_REFRESH_PATCH = "grant-refresh-on-demand"
#: One accepted refresh at least this far after the previous one.
REFRESH_MIN_SPACING = timedelta(minutes=5)
#: Accepted refreshes per run; the hourly tick is unaffected by this budget.
REFRESH_MAX_PER_RUN = 24
#: Supersedes kept back from `MAX_GRANT_SUPERSEDES` for the hourly tick, so a
#: series of refresh-driven supersedes can never end the loop.
REFRESH_SUPERSEDE_RESERVE = 2
_MAX_REQUESTED_BY = 128
_MAX_REASON = 512
_MAX_UPDATE_ID = 128
#: Bound on the encoded request. The two declared strings at their limits, with
#: every character escaped by JSON, stay under it; it stops an undeclared field
#: from being written to history (the converter would silently drop it).
_MAX_REFRESH_PAYLOAD = 8192
_MAX_REFRESH_OUTCOMES = 8
#: Typed rejection the validator raises; `details[0]` is one of the reasons below.
REFRESH_NOT_APPLICABLE_ERROR_TYPE = "RefreshNotApplicable"
REFRESH_UNCHANGED = "unchanged"
REFRESH_SUPERSEDED = "superseded"
REFRESH_UNKNOWN = "unknown"
REFRESH_NOT_APPLICABLE = "not_applicable"
REFRESH_REASON_DISABLED = "disabled"
REFRESH_REASON_INVALID = "invalid_request"
REFRESH_REASON_ABANDONED = "abandoned"
REFRESH_REASON_NO_FRESHNESS = "freshness_not_enabled"
REFRESH_REASON_NOT_PARKED = "not_parked"
REFRESH_REASON_IN_FLIGHT = "in_flight"
REFRESH_REASON_DECIDED = "already_decided"
REFRESH_REASON_NO_GRANT = "no_bound_grant"
REFRESH_REASON_BUDGET = "budget_exhausted"
REFRESH_REASON_SUPERSEDE_BUDGET = "supersede_budget"
REFRESH_REASON_RATE_LIMITED = "rate_limited"
REFRESH_REASON_PARK_ENDED = "park_ended"
REFRESH_REASON_GRANT_REPLACED = "grant_replaced"
# Read once at import. Under the sandboxed runner an `os.environ` read inside
# the validator raises RestrictedWorkflowAccessError and would reject every
# refresh. Used only by the validator, which does not run on replay, so the
# switch may differ between the process that recorded a history and the one
# that replays it. Any value other than unset or "true" disables the feature.
_REFRESH_ENABLED = os.environ.get("DEVLOOP_REFRESH_ENABLED", "true") == "true"
# C0, DEL, C1 and the Unicode line and paragraph separators: nothing a caller
# sends may start a new log line.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
#: `request_devloop_approval`'s state for a grant a human already approved.
APPROVAL_APPROVED = "approved"
#: Its state for a grant that waits for a decision; the only one announced.
APPROVAL_PENDING = "pending"
#: mctlhq/mctl-api#964: once per pending grant, tell the operator through a
#: Telegram URL button to mctl-api's decide page. The notification is
#: best-effort and decides nothing; a history without the marker replays
#: without the activity.
DECIDE_NOTIFY_PATCH = "decide-notify"
#: Grants a run remembers having notified, bounded like the signalled refs.
_MAX_NOTIFIED_REFS = 16
DECIDE_NOTIFY_RETRY = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=10))

# A dispatched loop (mctlhq/mctl-agents#461) waits for its execution request
# to be fulfilled before it runs anything: the dispatcher starts the loop
# first and fulfils second. The wait is the bind activity's retry policy,
# bounded by FULFILMENT_WAIT. Longer than mctl-api's longest claim lease
# (15 min), so a dispatcher that crashed between the start and the fulfil
# has one full lease to lapse and the next claim to converge on this loop
# before it gives up. A loop that gives up ends having run nothing; a later
# claim of its still-unfulfilled request starts the issue's loop again for it
# (#461 option A, `start.DISPATCH_ID_REUSE_POLICY`).
FULFILMENT_WAIT = timedelta(minutes=30)
FULFILMENT_POLL_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
)
# The success-path advance of a dispatched execution (mctlhq/mctl-agents#461).
# Patient, in the style of SLUG_LOOKUP_RETRY_POLICY: the loop is about to park
# at approval for up to APPROVAL_WAIT_DEADLINE, and while the `we_` stays
# Running mctl-api refuses every other request for the item
# (`execution_active`) — a state the dispatcher's reconciliation cannot heal,
# because the loop is still RUNNING. One cheap POST, retried over roughly an
# hour (10 s doubling to a 10-minute cap, 10 attempts), costs nothing
# against a multi-day park. Bounded, so a store that stays down still lets the
# loop reach the park; `run` then re-attempts once right before it. The
# unwind path (`_fail_dispatched_execution`) keeps FAST_ACTIVITY_RETRY_POLICY:
# that loop closes next, and a closed dispatched loop is reconciled.
DISPATCHED_ADVANCE_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=10,
)
# The same re-attempt right before a HUMAN-INPUT park, deliberately short
# (about two minutes at worst: 4 attempts, 2 s doubling to a 15 s cap, each
# bounded by FAST_ACTIVITY_TIMEOUT). The request that park waits on is not
# read until `_await_human_input` runs, so its TTL is unknown here, and
# `human_input` bounds a TTL only from above (MAX_REQUEST_TTL_SECONDS, 7
# days): any `expires_at` after `created_at` is valid, so no minimum makes an
# hour-long attempt safe. The default TTL is a day, so two minutes costs the
# person answering nothing in practice; a pending advance is tried again
# before every later park, patiently before the approval park.
DISPATCHED_ADVANCE_BRIEF_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=15),
    maximum_attempts=4,
)
#: The patch id guarding the dispatched path. Consulted only for a loop
#: whose start input carries an execution request, so no other history
#: records it.
EXECUTION_REQUEST_PATCH = "execution-request-dispatch"
#: A dispatched loop whose bind is refused while an execution of its own
#: engine ref exists (`BoundExecution.stranded`) ends that execution `Failed`
#: before it ends. Consulted only on that path, so no history that did not
#: reach it records it; a history recorded before it (the loop ended without
#: the advance) replays unchanged.
EXECUTION_REQUEST_STRANDED_PATCH = "execution-request-stranded"

# A `resume` execution request delivered onto a LIVE loop (mctlhq/mctl-
# agents#461, ADR 011 §8). The dispatcher hands the loop the request through
# the `accept_execution_request` Update BEFORE it fulfils the request, so the
# loop's own history is the durable "accepted, not yet bound" record; the
# loop then binds the `we_` the fulfil mints (engine ref `<loop id>#<request
# id>`, `issue_ref.request_engine_ref`) and ends it. The patch id is recorded
# where a delivery starts, so no history without a delivery records it.
EXECUTION_REQUEST_RESUME_PATCH = "execution-request-resume"
ACCEPT_EXECUTION_REQUEST_UPDATE = "accept_execution_request"
# Option A of mctlhq/mctl-agents#461: every DevLoop is issue-keyed. The
# dispatcher no longer starts `dev-loop-xr_<request id>`: it starts or joins
# `dev-loop-<owner>-<repo>-<n>` through Update-with-Start, with the request
# delivered by `accept_execution_request` in the same call, so the intake
# poller and the dispatcher converge on one workflow atomically. A loop
# started that way binds its execution under `<loop id>#<request id>`
# (`issue_ref.request_engine_ref`), the ref every dispatched execution has;
# a history recorded before it bound under its own workflow id, and replays
# that way. Consulted only on the dispatched path.
ISSUE_KEYED_DISPATCH_PATCH = "issue-keyed-dispatch"
#: Marks a loop that passed its approval gates under the deferred-resume
#: contract (mctlhq/mctl-agents#996, DevLoop M1): a `resume` delivered after
#: the gates is refused or deferred by the validator instead of landing a
#: false `Succeeded`. Evaluated once in `run`, immediately before
#: `_gates_passed` is set, and carried across continue-as-new in
#: `MergeWatchResume.deferred_resume_contract` (never re-evaluated). A history
#: that passed that point before this marker replays it as False and stays a
#: `legacy-loop` for its whole life. The marker is the only command added.
DEFERRED_RESUME_PATCH = "deferred-resume-contract"
# Also option A: a dispatched run that ends having run nothing (its request
# was rejected, refused at fulfil, never fulfilled, or its bind refused) ends
# the workflow FAILED instead of COMPLETED. Its id is the issue's now, and the
# intake poller starts it with ALLOW_DUPLICATE_FAILED_ONLY: a COMPLETED run
# that did nothing would make every later `agents:intake` label a silent
# "already handled". Before option A that run had its own `dev-loop-xr_*` id
# and could not shadow the issue's. Recorded where the run ends.
DISPATCHED_NOT_RUN_FAILS_PATCH = "dispatched-not-run-fails"
#: The error type of that failure, for whoever reads why the run ended.
DISPATCHED_NOT_RUN_ERROR_TYPE = "DispatchedRequestNotRun"
#: Guards ending the loop right after a dispatched resume's investigate step
#: when the proposal it targeted was past `proposed` and so was never
#: rewritten (mctlhq/mctl-agents#542, ADR 011 §8): the investigator sealed a
#: context-only ContextSnapshot instead (mctl-agents#542's own change to
#: `orchestrator/run_issue_investigator.py`), and there is no new proposal
#: revision for this loop to wait on approval for. Not
#: PROPOSAL_TERMINAL_PATCH — that name is already taken by the unrelated
#: merge-watch "end on the proposal's own terminal status" branch; the
#: collision here would be textual only, but a shared name for two different
#: `workflow.patched` decisions is exactly the kind of thing that makes a
#: replay bug quiet. An execution whose history predates this patch takes
#: its old command sequence — proceeding into the human-input/approval wait
#: on a proposal that will never move — exactly as it always has.
CONTEXT_ONLY_RESUME_PATCH = "context-only-resume"
#: `ended` reason this branch returns, named once so the workflow and its
#: tests agree on the exact string.
CONTEXT_ONLY_RESUME_ENDED_REASON = "investigate context-only: proposal-terminal"
#: The proposal statuses a resumed investigate leaves REWRITABLE — mirrors
#: `run_issue_investigator._OVERWRITABLE_STATUSES` (that module's own status
#: word is never imported here: it drags in anyio/claude_agent_sdk and the
#: rest of a non-workflow-safe module tree into the sandbox).
#:
#: Deliberately NOT widened to the failure states the investigator can reopen
#: (mctl-agents#335): this is read AFTER the investigate CWFT succeeded, so a
#: reopened proposal already reads `proposed`; one still at `needs-triage` /
#: `review-stuck` was refused (it records a PR) and must keep ending here.
#: Widening it would also change replay for in-flight histories.
_OVERWRITABLE_PROPOSAL_STATUSES = {"proposed"}
#: Guards the correlation params added to the implement and shepherd submits
#: (mctlhq/mctl-agents#505, owner decision 4 on mctlhq/.github#50). Depends on
#: mctl-gitops#1408 declaring `temporal_workflow_id` / `temporal_run_id` /
#: `work_item_id` on `cwft-mctl-agents-implement.yaml` and
#: `cwft-mctl-agents-shepherd.yaml` and mapping them to the pod env vars
#: `WORKFLOW_TEMPORAL_WORKFLOW_ID` / `WORKFLOW_TEMPORAL_RUN_ID` /
#: `WORKFLOW_WORK_ITEM_ID` that `orchestrator/usage_ledger.py`'s
#: `_CORRELATION_ENV` reads. mctl-agents CI cannot check that sibling repo
#: out to assert it; if those templates are ever changed to drop or rename
#: the parameters, this silently reverts to sending unread values.
LAUNCH_CORRELATION_PATCH = "launch-correlation"
#: Guards ending the merge watch on the proposal's own terminal `status:`
#: (mctlhq/mctl-agents#516) rather than only on the PR's state. Evaluated
#: once in `_watch_pr`'s `resume is None` arm and carried across a hop in
#: `MergeWatchResume.proposal_terminal_end` — the same migration-by-attrition
#: rule every other marker here follows: an execution whose history predates
#: this one keeps polling to `MERGE_WATCH_DEADLINE`, exactly as it always has
#: (`tests/test_patch_memoization.py`).
PROPOSAL_TERMINAL_PATCH = "proposal-terminal-end"
#: Guards the terminal reconcile of the merge watch (mctlhq/mctl-agents#1021,
#: slice M2b-1b). Evaluated once in `_watch_pr`'s `resume is None` arm and
#: carried across a hop in `MergeWatchResume.terminal_reconcile`; NEVER
#: evaluated in `_resume_merge_watch` or on a resumed run. Consumed by nothing
#: until M2b-1d: this slice only records the decision.
MERGE_WATCH_RECONCILE_PATCH = "merge-watch-terminal-reconcile"
#: The kinds of mctl-api execution request a delivery can carry: the
#: dispatcher's own vocabulary (`execution_requests.KINDS`), one source.
DELIVERY_KIND_START = KIND_START
DELIVERY_KIND_RESUME = KIND_RESUME
DELIVERY_KINDS = KINDS
#: The Update's only successful answer. A repeated request id answers it too.
DELIVERY_ACCEPTED = "accepted"
#: The validator's permanent refusal: the dispatcher rejects the request with
#: `resume_refused:<reason>`, before any fulfil, so no `we_` is minted.
RESUME_REFUSED_ERROR_TYPE = "ResumeRefused"
#: A delivery landing refusal: a delivery of a loop whose merge watch needs
#: reconciliation never lands `Succeeded`. Deliberately NOT in
#: `RESUME_DEFERRAL_REASONS` (the validator's closed vocabulary).
MERGE_WATCH_RECONCILE_REFUSAL = "merge-watch-reconcile-required"
#: The validator's transient refusal (the loop is not ready, or is ending):
#: the dispatcher defers, and a later claim delivers or starts a continuation.
RESUME_DEFERRED_ERROR_TYPE = "ResumeDeferred"
#: The closed vocabulary of `ResumeDeferred` reasons; the dispatcher
#: normalises anything else to `unspecified`.
RESUME_DEFERRAL_REASONS = frozenset(
    {
        "loop-not-ready",
        "loop-ending",
        "legacy-loop",
        "implement-running",
        "recovery-not-ready",
        "feedback-not-ready",
    }
)
#: The validator's answer to a `start` request delivered onto a loop that was
#: not started for it: the issue already has a DevLoop, so the dispatcher
#: rejects the request `loop_active`, as it always has.
LOOP_ACTIVE_ERROR_TYPE = "LoopActive"
# How long an exiting loop still waits for an accepted delivery's fulfilment.
# The dispatcher fulfils within seconds of the Update, and re-checks the loop
# after the fulfil (failing the execution itself when the loop has closed),
# so this only has to cover one fulfil round trip. A request still open after
# it is picked up by a later claim, which finds the loop closed and starts a
# continuation instead.
DELIVERY_EXIT_GRACE = timedelta(minutes=2)
# How long a delivery whose terminal advance did not land (every attempt of
# its retry policy went unanswered: an mctl-api outage) waits before it tries
# again. It never lets go while the loop runs: its execution would stay
# non-terminal, which the dispatcher's reconciliation cannot heal while this
# loop is RUNNING and which blocks every later request for the item.
DELIVERY_ADVANCE_RETRY_INTERVAL = timedelta(minutes=10)

# Stage 6.1 merge detection (ADR-006, #214): after implement, poll the PR's
# state until it merges/closes. Two cheap GitHub reads per poll — 15 min is
# responsive enough for a merge event nothing downstream reacts to in
# real time yet, and ~5.8k history events over the full 14-day deadline
# stays far under Temporal's 50k event limit. The deadline bounds the
# workflow's lifetime: a PR still open after two weeks is returned as-is
# (state="OPEN"), not waited on forever.
#
# It was 30 min until the `fast-shepherd-cadence` marker. The poll interval is
# the clock every other cadence in this module is expressed against, so
# halving it would silently halve four unrelated wall-clock intents; each of
# the poll COUNTS below is doubled in the same change to hold them steady, and
# both sets are carried in `_Cadence` so a reader sees they are one decision.
MERGE_POLL_INTERVAL = timedelta(minutes=15)
LEGACY_MERGE_POLL_INTERVAL = timedelta(minutes=30)
MERGE_WATCH_DEADLINE = timedelta(days=14)
# mctl-agents#404 v2: a complete 14-day watch at MERGE_POLL_INTERVAL is
# ~15,500 history events, crossing Temporal's default
# `limit.historyCount.warn` of 10,240. The watch hops via continue_as_new
# once its history is large enough -- normally decided by the server's own
# `workflow.info().is_continue_as_new_suggested()`, but the cluster's
# `temporal-dynamic-config` is empty, so this local floor is what makes the
# bound not depend on that ever being set. It matches Temporal's documented
# `limit.historyCount.suggestContinueAsNew` default (4096). A module
# constant, not a literal, so a test can force a hop deterministically by
# lowering it.
MERGE_WATCH_HISTORY_FLOOR = 4096
# How many times one merge watch is allowed to continue_as_new. The watch
# is observational, not correctness-critical, so crossing this must never
# fail the workflow -- past it the loop logs an error and keeps watching in
# the current run until MERGE_WATCH_DEADLINE, exactly as it did before this
# change existed.
MERGE_WATCH_MAX_HOPS = 16

# The gated merge (mctlhq/mctl-agents#519, docs/adr/016-shepherd-merge-
# approval.md): the shepherd's own merge decision, run through
# `run_gated_action` as the first adopter of the Temporal action-approval
# primitives. The registered activity name -- scheduled by string, like every
# other cross-module Temporal call, so a dropped registration is not a type
# error anywhere (see tests/test_worker_roles.py).
MERGE_GATE_ACTIVITY = "merge_pull_request_gated"
#: The gated activity's answers meaning "this gate does not apply to this
#: service" (`activities/pr_merge.py`'s CODE_MERGE_GATE_DISABLED and
#: CODE_MERGE_FORBIDDEN, mirrored as strings so workflow code does not
#: import the activity module; tests/test_dev_loop_workflow.py pins the
#: two copies equal). After one, the watch stops asking for
#: MERGE_GATE_OFF_REPROBE_POLLS polls instead of scheduling the activity on
#: every poll just to hear it again.
MERGE_GATE_OFF_CODES = frozenset({"merge_gate_disabled", "merge_forbidden"})
#: How long a gate found off stays latched off: 8 polls, two hours at the
#: 15-minute MERGE_POLL_INTERVAL. Long enough to cut the off-state cost to
#: an eighth, short enough that turning the gate ON mid-watch is noticed
#: within hours rather than never (a gated service's shepherd already
#: defers its merge to this watch the moment its own env says so).
MERGE_GATE_OFF_REPROBE_POLLS = 8
#: Outcomes that settle the gate for the head they were decided about: the
#: same head asks again under the same intent, hence the same idempotency
#: key, and gets the same spent or refused receipt back. Only a NEW head
#: (a new intent, a new human decision) is worth another attempt.
MERGE_GATE_SETTLED_OUTCOMES = frozenset({
    OUTCOME_DENIED, OUTCOME_EXPIRED, OUTCOME_TIMED_OUT, OUTCOME_CONSUMED, OUTCOME_EFFECT_FAILED,
})
# No pre-existing workflow history ever recorded the gate's commands (the
# identity mint, the gated activity, the child approval wait), so entering it
# unconditionally would replay a command an in-flight execution never made.
MERGE_GATE_PATCH = "gated-merge"
# The merge gate's execution context used to carry a `workflow.uuid4()`
# trace id; it now carries the run's OTel trace id (mctlhq/mctl-agent#97).
# A history that already drew that uuid must keep drawing it, or every later
# `workflow.uuid4()` in the run shifts.
MERGE_GATE_OTEL_TRACE_ID_PATCH = "merge-gate-otel-trace-id"
# The implementer writes the pr: link into .status.yaml in the same commit
# that flips it to implemented, so the link should be visible on the first
# poll. A few polls of grace absorb gitops main lag; after that, a missing
# link means the status write failed — give up rather than poll for 14 days.
# Eight polls at the 15-min interval is the same ~2 h of grace four polls
# bought at 30 min.
PR_LOOKUP_GRACE_POLLS = 8
LEGACY_PR_LOOKUP_GRACE_POLLS = 4
PR_STATE_TIMEOUT = timedelta(minutes=2)
PR_STATE_RETRY_POLICY = RetryPolicy(maximum_attempts=5)
# The deadline decision's final PR read (#1052, slice 1d-2a): how many read
# attempts one set makes, and the wait between them.
FINAL_READ_ATTEMPTS = 3
FINAL_READ_BACKOFF = timedelta(minutes=2)
# Log tag / error type for the interim end 1d-2b wires in.
MERGE_WATCH_RECONCILE_UNRECORDED = "MergeWatchReconcileUnrecorded"

# The proposal statuses that mean "no machine will advance this any further"
# (mctlhq/mctl-agents#516): `review-stuck` (run_shepherd, MAX_REVIEW_ATTEMPTS
# exhausted), `needs-triage` (run_implementer._mark_needs_triage, e.g.
# code="no-commits", and run_shepherd's own merge-conflict write), `rejected`
# and `error`. `merged` is deliberately EXCLUDED: the existing MERGED/CLOSED
# arm in `_watch_pr`'s `found` branch already ends the watch on a merged PR,
# and is what drives stages 6.2-6.4 in `_finish_after_watch` (deploy
# observation, incident watch) -- ending on the *status* instead would skip
# them. `proposed`, `accepted`, `in-progress`, `implemented` and
# `review-fixing` are the live set and are simply not members of this set.
#
# Membership here is necessary but NOT sufficient to end the watch: these
# statuses are a human-wait state, not a dead end, while a pull request is
# still OPEN (`run_shepherd.RECONCILE_INPUT_STATUSES`' reconcile repair moves
# them back to `implemented`) -- see the `not saw_open_pr` guard in
# `_watch_pr`'s not-found branch, the only place this set is consulted.
LOOP_TERMINAL_PROPOSAL_STATUSES = frozenset({
    "needs-triage",
    "review-stuck",
    "rejected",
    "error",
})


# How many CONSECUTIVE not-found polls must read a loop-terminal status before
# the watch ends on it (mctlhq/mctl-agents#516). The status comes from a
# contents-API read of `.status.yaml` on `main`, which can lag the latest
# write -- the same "gitops main lag" PR_LOOKUP_GRACE_POLLS absorbs. A proposal
# re-driven out of `needs-triage` could otherwise be ended by one stale sample.
# Two costs one extra poll against a change whose benefit is ending ~2 h
# (pr_lookup_grace_polls) earlier; it must stay below pr_lookup_grace_polls.
PROPOSAL_TERMINAL_CONFIRM_POLLS = 2


def _loop_terminal_status(status: str | None) -> str:
    """The normalized loop-terminal status `status` names, or "".

    Pure and importable with no workflow context (tasks.md T11). Strips and
    case-folds -- the same normalisation `ProposalCandidate.ignorable`
    already applies to a proposal's status -- and returns "" for `None` or
    anything outside `LOOP_TERMINAL_PROPOSAL_STATUSES`. Missing or unknown
    evidence is never terminal: the same fail-open rule
    `orchestrator/proposal_identity.py` states for an unreadable status.
    """
    if status is None:
        return ""
    normalized = status.strip().lower()
    return normalized if normalized in LOOP_TERMINAL_PROPOSAL_STATUSES else ""


# Stage 6.1 review loop (#213): while the PR stays open, the workflow runs
# its OWN shepherd ticks instead of relying on the global cron (which
# narrows to a sweeper and skips slugs a running DevLoop owns — see
# run_shepherd._dev_loop_owns). Cadence: every poll ≈ 15 min.
#
# It was every 8th poll ≈ 4 h, justified as "each tick provisions a Hetzner
# volume, so hours not minutes (ADR-006 cost note)". That cost no longer
# exists: mctl-gitops `193dbe5c` (2026-09-05) took cwft-mctl-agents-shepherd
# off its workdir PVC, and no agent template has a volumeClaimTemplate any
# more — a tick is a clone and a few gh reads on an emptyDir.
#
# What a tick can still cost is an implementer run, and that is charged on the
# `address-review` decision, not on the tick: a tick that finds the review
# still pending decides `wait`, spends no MAX_REVIEW_ATTEMPTS slot and posts
# nothing. So this constant only sets how long a FINISHED review sits
# uncollected — four hours of dead time per round, on a review that lands in
# minutes.
#
# The first poll runs at t=0, before the loop's first sleep, so `% 1` alone
# would tick seconds after the PR opened — agy P2 round 1 caught that the
# "don't tick before claude review has even started" property the old `% 8`
# gave for free does NOT survive the change. `_watch_pr` therefore skips
# poll 1 explicitly; the first tick lands one interval (15 min) in. The guard
# is a no-op for LEGACY_CADENCE, whose first boundary is poll 8 either way,
# so it needs no patch marker.
SHEPHERD_TICK_EVERY_POLLS = 1
LEGACY_SHEPHERD_TICK_EVERY_POLLS = 8
# Capped: after SHEPHERD_TICKS_MAX active ticks the loop keeps watching
# passively — the shepherd itself flips review-stuck after
# MAX_REVIEW_ATTEMPTS address-review attempts, so a stuck PR must not tick
# for the rest of a fourteen-day watch. 96 ticks is ~24 h of active
# shepherding (it was 12 ticks ≈ 48 h at the old cadence): rounds that used
# to take a day now take an hour, and a PR still unresolved 24 h in needs a
# human, not a 97th tick.
SHEPHERD_TICKS_MAX = 96
LEGACY_SHEPHERD_TICKS_MAX = 12

# Ownership liveness is refreshed every 8th poll (~2 h at MERGE_POLL_INTERVAL),
# on its OWN cadence rather than riding the shepherd tick boundary.
#
# It cannot ride the ticks: those stop after SHEPHERD_TICKS_MAX (~24 h) while
# the watch runs up to MERGE_WATCH_DEADLINE (14 days), so a loop that is
# healthily watching a long-lived PR would stop proving liveness after two days
# and start reading as a crashed owner.
#
# It is not every poll either: a 14-day watch is ~1344 polls, and one extra
# activity per poll doubles the history of the longest-lived workflow in the
# system to record something that changes nothing. At 2 h against the 10 h
# liveness bound, four consecutive heartbeats can be lost before the owner
# looks dead.
LIFECYCLE_HEARTBEAT_EVERY_POLLS = 8
LEGACY_LIFECYCLE_HEARTBEAT_EVERY_POLLS = 4

# Consecutive ownership WRITES that answer neither "mine" nor "someone else's"
# before the loop drops back to the heartbeat cadence.
#
# Not a permanent give-up. A store that is down for three hours is usually back
# later in a fourteen-day watch, and a loop that stopped forever would hold no
# claim for the rest of it; retrying on the heartbeat boundary is the cheaper
# answer. Twelve polls is about three hours, and continuing to ask every poll
# for the remaining fortnight is ~1340 activities against an endpoint that is not
# answering, with the cron sweeper owning the PR throughout — the same outcome
# as before any of this existed.
#
# It applies to the acquire AND to the progress write. They are counted
# separately because they fail separately: a claimed loop whose /progress 500s
# still has a working acquire, and throttling one must not throttle the other.
# (Contrast the refusal a few lines into _track_ownership: "somebody else owns
# this" is an answer, not a failure to answer, so it is believed for far longer
# — LIFECYCLE_REFUSAL_BACKOFF_POLLS rather than one heartbeat boundary. It is
# not believed forever, though; see that constant for why.)
LIFECYCLE_UNKNOWN_WRITE_LIMIT = 12
LEGACY_LIFECYCLE_UNKNOWN_WRITE_LIMIT = 6

# Polls a refusal is believed for before the loop asks again.
#
# "Somebody else owns this" IS an answer, unlike the unanswered writes above —
# but it is an answer with an expiry date, and treating it as permanent is what
# this constant fixes. ADR-010 §5 force-releases a row whose owner stopped
# proving liveness, so the named owner can be reaped and the entity become
# claimable again inside the same watch. A loop holding a permanent refusal
# never finds out.
#
# 40 polls is 10 h at MERGE_POLL_INTERVAL, which is the liveness bound itself:
# a refusal must be re-tested at most one bound later, because past that point
# the owner it names may already be gone. Re-testing sooner would spend
# activities re-learning a fact that cannot yet have changed.
LIFECYCLE_REFUSAL_BACKOFF_POLLS = 40
LEGACY_LIFECYCLE_REFUSAL_BACKOFF_POLLS = 20

# Consecutive REFUSALS naming THE SAME owner before the loop stops asking for
# good.
#
# Refusals, not re-tests, and the distinction is the whole arithmetic:
# `_refuse_claim` counts the FIRST refusal too, so three of them is the initial
# refusal plus two re-tests — the loop asks twice more and then stops.
#
# Two re-tests is 20 h at LIFECYCLE_REFUSAL_BACKOFF_POLLS, i.e. two full
# liveness bounds during which one competitor kept holding and refreshing the
# row. That is not a reaped owner this loop could inherit; it is a live actor
# doing its job, which is the case the original permanent flag described
# correctly, and the reconciler is what resolves it.
#
# The owner identity is part of the condition: three refusals from three
# DIFFERENT owners is a busy entity, not a settled one, and restarts the count.
LIFECYCLE_REFUSAL_GIVE_UP = 3

# The owner type this workflow writes and reads back. Written once by
# `_ownership` and compared in two arms; as three separate literals they had to
# agree by inspection, and nothing failed if one of them changed.
OWNER_TYPE = "devloop-workflow"

# Consecutive failed HEARTBEATS before the loop stops believing it owns the
# entity. A SEPARATE constant, and a smaller number, because it counts a
# different thing.
#
# LIFECYCLE_UNKNOWN_WRITE_LIMIT's two counters advance once per POLL (15 min),
# so twelve of them is about three hours. `_unknown_heartbeats` advances
# inside the `% LIFECYCLE_HEARTBEAT_EVERY_POLLS` block, so it advances once
# per eight polls (~2 h) — and six of THOSE is twelve hours, past the bound the
# give-up exists to beat. Reusing the constant made the correction arrive after
# the event it is meant to precede: the reconciler force-releases at the 10 h
# liveness bound, and the loop went on believing it owned the row for another
# two.
#
# Three is the value the bound implies. ADR-010 derives 10 h as 2 x cadence —
# one missed tick survived — so three consecutive misses (~6 h) is inside it
# with room for the store to come back, and four (~8 h) is the last value that
# still is.
LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT = 3


@dataclass(frozen=True)
class _Cadence:
    """Every duration the watch loop measures in polls, as one value.

    The poll interval and the poll COUNTS are a single decision — halving the
    interval halves each count's wall-clock meaning — so they travel together
    rather than as seven module constants a future change can move one at a
    time. It is also what makes the `fast-shepherd-cadence` marker cheap: a
    replaying execution reads LEGACY_CADENCE and schedules exactly the timers
    and activities its history already records.
    """

    poll_interval: timedelta
    shepherd_tick_every_polls: int
    shepherd_ticks_max: int
    heartbeat_every_polls: int
    unknown_write_limit: int
    refusal_backoff_polls: int
    pr_lookup_grace_polls: int


CADENCE = _Cadence(
    poll_interval=MERGE_POLL_INTERVAL,
    shepherd_tick_every_polls=SHEPHERD_TICK_EVERY_POLLS,
    shepherd_ticks_max=SHEPHERD_TICKS_MAX,
    heartbeat_every_polls=LIFECYCLE_HEARTBEAT_EVERY_POLLS,
    unknown_write_limit=LIFECYCLE_UNKNOWN_WRITE_LIMIT,
    refusal_backoff_polls=LIFECYCLE_REFUSAL_BACKOFF_POLLS,
    pr_lookup_grace_polls=PR_LOOKUP_GRACE_POLLS,
)

# The cadence histories recorded before the `fast-shepherd-cadence` marker.
# Kept verbatim, not derived: an execution started under it must keep sleeping
# 30 min and ticking every 8th poll, because both the timer durations and the
# number of activities per poll are commands its history already holds.
LEGACY_CADENCE = _Cadence(
    poll_interval=LEGACY_MERGE_POLL_INTERVAL,
    shepherd_tick_every_polls=LEGACY_SHEPHERD_TICK_EVERY_POLLS,
    shepherd_ticks_max=LEGACY_SHEPHERD_TICKS_MAX,
    heartbeat_every_polls=LEGACY_LIFECYCLE_HEARTBEAT_EVERY_POLLS,
    unknown_write_limit=LEGACY_LIFECYCLE_UNKNOWN_WRITE_LIMIT,
    refusal_backoff_polls=LEGACY_LIFECYCLE_REFUSAL_BACKOFF_POLLS,
    pr_lookup_grace_polls=LEGACY_PR_LOOKUP_GRACE_POLLS,
)

# Activity bounds for ownership calls. Short and few: ownership is a
# coordination signal, and a loop must never stall on it.
LIFECYCLE_TIMEOUT = timedelta(seconds=30)
LIFECYCLE_RETRY_POLICY = RetryPolicy(maximum_attempts=3)

# Stages 6.2/6.3 (ADR-006, #215). After the PR merges, release-please cuts
# a release on the app repo, that dispatches mctl-gitops release-deploy,
# which bumps the image tag and ArgoCD auto-syncs within ~30 s. The loop
# only watches; it never drives any of it.
#
# Two separate waits, because they fail for different reasons. A release
# that never appears means release-please had nothing to release (a
# docs-only or non-conventional merge) — common, and settled within a few
# minutes, so a short window. A release that appeared but has not gone
# Healthy is a real rollout in progress: image build, gitops commit, sync,
# rollout, probes — minutes, occasionally much longer under a busy runner,
# so a wider window before giving up as "unverified".
RELEASE_LOOKUP_DEADLINE = timedelta(minutes=20)
RELEASE_POLL_INTERVAL = timedelta(minutes=2)
DEPLOY_VERIFY_DEADLINE = timedelta(minutes=45)
DEPLOY_POLL_INTERVAL = timedelta(minutes=1)
# A release can introduce a brand-new ArgoCD application, which takes a
# few reconciliations to appear. Wait that out, but not the full deadline:
# past this, a name that resolves to nothing is a wrong name.
NEW_APP_GRACE_POLLS = 5
DEPLOY_READ_TIMEOUT = timedelta(minutes=2)
DEPLOY_READ_RETRY_POLICY = RetryPolicy(maximum_attempts=5)

# Stage 6.4 (ADR-006, #216). After the rollout is observed, watch that
# service for incidents for a bounded window, then finish. Long enough for
# a bad rollout to announce itself through alert `for:` durations and the
# first real traffic; short enough that the loop still ends, and that what
# it reports is plausibly about THIS deploy rather than the day's news.
INCIDENT_WATCH_WINDOW = timedelta(minutes=30)
INCIDENT_POLL_INTERVAL = timedelta(minutes=5)


@dataclass(frozen=True)
class IssueRef:
    issue_url: str
    #: The canonical WorkItem this execution correlates to (mctlhq/mctl-
    #: agents#267). Defaulted so a history recorded before this field
    #: existed still deserializes — see workflow.patched's convention at
    #: `dev_loop.py:864-869`. None means the caller started this loop the
    #: old way, issue-url-only; the `resume` signal and `work_context`
    #: query still work in that case, just with no seeded first execution.
    work_item_id: str | None = None
    # mctl-agents#404 v2: carries a merge watch's resume record across a
    # continue_as_new boundary. Defaulted and always None on an ordinary
    # start, so `run`'s decoded argument list is `[IssueRef]` on EVERY
    # start -- external or continued (see design.md's "argument-shape
    # decision"; a second parameter on `run` was rejected for exactly this
    # reason). `MergeWatchResume` is defined further down this module
    # (after ImplementExecutionState, which one of its fields needs); that
    # is fine under `from __future__ import annotations` -- the annotation
    # is a string until something resolves it, and by then the whole
    # module has finished loading.
    resume: MergeWatchResume | None = None
    #: The mctl-api execution request (`xr_...`) this loop was dispatched
    #: for (mctlhq/mctl-agents#461). Set only by the dispatcher, always with
    #: `work_item_id`; None on every other start, and on every history
    #: recorded before this field existed, which therefore never enters the
    #: dispatched path. The loop learns its canonical `we_` execution from
    #: the fulfilled request, not from this input: see
    #: `activities/execution_requests.py`.
    execution_request_id: str | None = None
    #: Login of the maintainer whose `@MCTL investigate` comment started this
    #: loop (mctl-agents#799). Defaulted so histories recorded before this
    #: field existed still deserialize; None on every other start.
    requested_by: str | None = None


@dataclass(frozen=True)
class DeployObservation:
    """Outcome of watching this merge's release reach the cluster.

    ``outcome`` is one of:

    - ``healthy``    — the app reports Synced/Healthy on the released tag
    - ``unverified`` — the deadline passed first; ``detail`` says what the
      last read showed. NOT a workflow failure: the deploy may still be
      progressing, and this loop never rolls anything back
    - ``no-release`` — release-please cut nothing for this merge (docs-only
      or non-conventional commits); nothing to observe, and not a fault
    - ``no-target``  — the repo's release deploys no application (it only
      bumps cluster templates, or has no release-please dispatch)
    """

    outcome: str
    team: str | None = None
    app: str | None = None
    release_tag: str | None = None
    image_tag: str | None = None
    health: str | None = None
    sync_status: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class IncidentWatch:
    """Incidents seen for the deployed service after the rollout.

    Correlation is service + time window only — incidents carry no link to
    a release, PR or commit — so this is evidence for a human, not a
    causal claim and not a trigger for anything. ``watched=False`` means
    the stage did not run (no deploy target, or nothing released).
    """

    watched: bool
    service: str | None = None
    window_minutes: int = 0
    since: str | None = None
    incidents: list[Incident] = field(default_factory=list)
    # The store had more incidents than the query cap returned on at least
    # one poll — the list below is a sample, not the whole window.
    truncated: bool = False
    detail: str | None = None


@dataclass(frozen=True)
class LifecycleClaim:
    """What this execution believes about the ownership row it held.

    Exists to give `_owned_entity_id` a reader OUTSIDE `_watch_pr`. The
    cleanup in that method's `finally` refuses to clear the claim when its own
    terminal/release write failed — correctly, because clearing it would record
    that the loop let go of a row the store still shows as active. But the
    workflow returns on the next line and the field is never read again, so no
    test could turn that guard red, and the code said so in a comment. A guard
    that can only pass by not running is not a guard.

    Temporal serves queries against COMPLETED executions, so the terminal value
    of these fields is observable after the watch ends — which is exactly when
    the question "did this loop abandon a live row?" is asked.
    """

    entity_id: str = ""
    epoch: int = 0
    #: The last relinquishing write attempted: "terminal", "release", or "".
    last_op: str = ""
    #: Whether that write landed. False with a non-empty `last_op` is the
    #: abandonment: the store still shows the row active and this loop is gone.
    last_op_landed: bool = False
    abandoned: bool = False


@dataclass(frozen=True)
class HumanInputState:
    """What `human_input_state` reports. Every field defaulted, so a loop
    that never entered `WAITING_FOR_INPUT` (no grant, or none requested)
    returns the all-empty/zero shape rather than None (mctlhq/mctl-
    agents#333, ADR 013) — `mctl-api#261` and the portal can poll this
    query unconditionally.

    `state` is one of RUNNING / WAITING_FOR_INPUT / INPUT_TIMED_OUT and is
    never equal to WAITING_FOR_APPROVAL — the two durable gates answer
    different questions ("is this authorized?" vs. "what is the answer?")
    and must stay distinguishable."""

    state: str = RUNNING
    request_id: str = ""
    request_hash: str = ""
    question_hash: str = ""
    expires_at: str = ""
    round: int = 0
    resume_count: int = 0
    # How many delivered payloads this execution rejected (invalid, dropped
    # while not waiting, or over the queue cap) — the observable counterpart
    # of `_human_input_rejected_count`, so a surface can see its answers are
    # being refused instead of silently swallowed.
    rejected_count: int = 0
    # The deadline the wait ACTUALLY uses: `expires_at` bounded against the
    # workflow clock at MAX_REQUEST_TTL_SECONDS. Differs from `expires_at`
    # exactly when a model-written far-future timestamp was clamped, so a
    # poller (and the clamp's test) can see the bound that is really in
    # force.
    effective_deadline: str = ""


@dataclass(frozen=True)
class HumanInputOutcome:
    """What `_await_human_input` returns when a request was actually seen
    (None means "no pending request, proceed exactly as today"). Carries
    just enough to (a) resubmit the continuation step with a
    `human_input_response` param and (b) record the outcome in
    `DevLoopResult` — never the question or the raw surface transcript."""

    outcome: str = ""  # "answered" | "timed_out" | "abandoned"
    request_id: str = ""
    request_hash: str = ""
    # `Any`, not bare `object`: temporalio's value_to_type special-cases Any
    # (returned as-is) but has no handler for object, so a recorded outcome
    # would fail to decode on handle.result() / replay with object here.
    value: Any = None
    respondent: str = ""
    surface: str = ""
    received_at: str = ""
    round: int = 0
    resume_count: int = 0


@dataclass(frozen=True)
class ResumeRejection:
    """A `resume` signal this workflow declined to apply (mctlhq/mctl-
    agents#267). Recorded, never silent: a caller polling `work_context`
    must be able to see that a resume was refused and why, rather than
    inferring it from the absence of a new execution."""

    execution_id: str = ""
    work_item_id: str = ""
    reason: str = ""
    #: The execution request (`xr_...`) a refused DELIVERY carried
    #: (mctlhq/mctl-agents#461); "" for a `resume` signal.
    execution_request_id: str = ""


@dataclass(frozen=True)
class ResumeDelivery:
    """A `resume` execution request, as the dispatcher delivers it onto a
    live loop through the `accept_execution_request` Update
    (mctlhq/mctl-agents#461). The request id, not a `we_`: the execution is
    minted by the fulfil that follows an accepted delivery, and the loop
    binds it itself. Provenance is the request's own: the surface it was
    made on, and the human it was made by (mctl-api accepts a request only
    from a person, or a surface relaying for its linked person)."""

    execution_request_id: str
    work_item_id: str
    surface: str = ""
    actor_kind: str = ""
    actor_id: str = ""
    #: The request's kind, `start` or `resume` (DELIVERY_KINDS). Defaulted to
    #: `resume`, the only kind delivered before #461 option A, so a payload
    #: recorded then still decodes to what it was.
    kind: str = DELIVERY_KIND_RESUME
    #: The request's identity (mctlhq/mctl-agents#996, DevLoop M1), carried
    #: for a later slice; recorded only. Defaulted so a payload recorded
    #: before M1 decodes unchanged.
    intent_id: int | None = None
    expected_state_version: int = 0
    resumed_from_execution_id: str = ""


@dataclass(frozen=True)
class OpenDelivery:
    """An accepted delivery whose execution has not ended yet: carried
    across continue-as-new, so a loop never forgets a request it said yes
    to."""

    delivery: ResumeDelivery
    #: Whether accepting it changed the surface or the actor (and so cleared
    #: the approval). Decided at acceptance, against the provenance then.
    surface_transition: bool = False
    #: The terminal phase its execution was decided to end in, while that
    #: advance has not landed yet ("" before the decision). A delivery with
    #: one only re-attempts the advance, in this run or the next.
    pending_phase: str = ""
    #: What `_end_delivery` records once that advance lands.
    pending_refusal: str = ""
    #: Accepted while the gates had passed under the deferred-resume
    #: contract (M1). The validator already blocks that; `_deliver` fails
    #: such a delivery closed (`feedback-not-ready`) if one ever gets here.
    accepted_after_gates: bool = False


@dataclass(frozen=True)
class RefreshRequest:
    """Payload of the `refresh_approval.v1` Update (#1154)."""

    requested_by: str = ""  # audit only, never authority
    reason: str = ""


def _decode_refresh_request(payload: RawValue) -> RefreshRequest:
    """The Update's argument as a `RefreshRequest`; unknown fields are ignored."""
    decoded = workflow.payload_converter().from_payloads([payload.payload], [RefreshRequest])[0]
    if not isinstance(decoded, RefreshRequest):
        raise TypeError("not a refresh request")
    return decoded


@dataclass(frozen=True)
class RefreshOutcome:
    """What a refresh found. `unknown` is fail-closed: the digest could not be
    read, so nothing is known and a caller must not treat it as `unchanged`."""

    refresh_id: str
    outcome: str  # unchanged | superseded | unknown | not_applicable
    reason: str = ""
    old_ref: str = ""
    new_ref: str = ""
    bound_digest: str = ""
    current_digest: str = ""
    checked_at: str = ""


@dataclass
class _PendingRefresh:
    """The one refresh being processed. `accepted` -> (`held`) -> resolved:
    `held` is a supersede whose fresh grant is not yet asked."""

    refresh_id: str
    requested_by: str
    old_ref: str
    attempt: int
    state: str = "accepted"
    held_reason: str = ""
    bound_digest: str = ""
    current_digest: str = ""
    checked_at: str = ""
    result: RefreshOutcome | None = None


@dataclass(frozen=True)
class AbandonState:
    """Whether an operator told this execution to end early, and why.

    mctl-agents#420: a small, dedicated query rather than folding this into
    `LifecycleClaim` -- that dataclass already uses `abandoned` for a
    different question (did this loop let go of a lifecycle-ownership row it
    still held), and conflating the two would make one field answer two
    unrelated questions depending on which caller is asking.
    """

    abandoned: bool = False
    reason: str = ""


@dataclass(frozen=True)
class WorkContextState:
    """The `work_context` query's answer: enough for a trace view to
    correlate every execution of one `WorkItem`, without exposing anything
    an authorization decision could read (ADR 009 sec. 5 boundary, extended
    by ADR 011)."""

    work_item_id: str = ""
    execution_id: str = ""
    execution_sequence: int = 0
    executions: tuple[ExecutionRef, ...] = ()
    last_surface: SurfaceRef = field(default_factory=SurfaceRef)
    last_actor: ActorRef = field(default_factory=ActorRef)
    resume_rejections: tuple[ResumeRejection, ...] = ()
    #: This loop's own canonical `we_` and whether it is still open
    #: (mctl-agents#758). Unlike `execution_id` (`_executions[-1]`, which a
    #: resume or a delivery appends to), this is the identity the loop hands
    #: its own investigate step.
    canonical_execution_id: str = ""
    canonical_open: bool = False


#: How `DevLoopResult.ended` starts on every path where an operator abandoned
#: the run. A restart keys on it: `start.restart_if_abandoned` here and
#: mctl-api's `restartIfAbandoned` (temporalclient.AbandonedEndedPrefix),
#: which must stay byte-for-byte identical (mctl-api#640).
ABANDONED_ENDED_PREFIX = "abandoned: "

#: Values of `_WatchOutcome.watch_end` / `DevLoopResult.watch_end` (#1021,
#: M2b-1d). `""` is every watch end that exists today. `cli.py` imports these
#: so the producer and the reader cannot drift. Nothing sets them yet.
WATCH_END_FINAL_READ = "final-read"
WATCH_END_RECONCILE_REQUIRED = "reconcile-required"
WATCH_END_NO_PR_CONFIRMED = "no-pr-confirmed"
WATCH_END_ABANDONED_UNVERIFIED = "abandoned-unverified"
#: `DevLoopResult.outcome` of a reconcile-required watch end.
MERGE_WATCH_RECONCILE_REQUIRED_OUTCOME = "merge_watch_reconcile_required"
#: `DevLoopResult.ended` when a reconcile-required end names no reason.
MERGE_WATCH_RECONCILE_ENDED_FALLBACK = "merge watch: pull-request state not established; reconciliation required"

#: How `DevLoopResult.ended` starts when a loop ends because its approval was
#: refused / failed (#702). Together with ABANDONED_ENDED_PREFIX these mark a
#: run that may be restarted on its own workflow id. mctl-api must mirror them
#: byte for byte.
APPROVAL_REFUSED_ENDED_PREFIX = "approval refused: "
APPROVAL_FAILED_ENDED_PREFIX = "approval failed: "
RESTARTABLE_ENDED_PREFIXES = (
    ABANDONED_ENDED_PREFIX,
    APPROVAL_REFUSED_ENDED_PREFIX,
    APPROVAL_FAILED_ENDED_PREFIX,
)
#: Gates every command the typed approval outcomes add (#702).
APPROVAL_FAILURE_OUTCOME_PATCH = "approval-failure-outcome"
#: A delegated refusal whose code contains one of these denotes a stale or
#: drifted grant: re-ask a fresh grant instead of ending the loop.
STALE_GRANT_REFUSAL_CODES = ("digest", "drift", "stale-slug")


@dataclass(frozen=True)
class DevLoopResult:
    investigate: WorkflowResult
    # None if approval was never signalled, investigate failed, or the
    # approve flip failed (see `approve` below to tell those apart).
    implement: WorkflowResult | None
    # None on pre-atomic-approve histories (legacy manual flip) and when the
    # workflow never reached the approve stage. Defaulted so results recorded
    # before this field existed still deserialize.
    approve: WorkflowResult | None = None
    # Stage 6.1 merge detection (ADR-006, #214): the last PR state observed
    # by the post-implement polling loop. None on pre-merge-detection
    # histories and when implement never produced a PR to watch; a PRState
    # with state="OPEN" is the last observed state: by itself it does not mean
    # the deadline expired with the PR verified open. None also on
    # reconcile-required (see `last_observed_pr`). On `abandoned-unverified`
    # it is the last observed state, not verified current state.
    pr: PRState | None = None
    # Stages 6.2/6.3 (ADR-006, #215): what happened to the release this
    # merge produced. None on histories predating the stage and whenever
    # the PR did not merge. See DeployObservation for the outcomes.
    deploy: DeployObservation | None = None
    # Stage 6.4 (ADR-006, #216): incidents raised against the deployed
    # service during the watch window. None when the stage did not run.
    incidents: IncidentWatch | None = None
    # The durable clarification outcome (mctlhq/mctl-agents#333, ADR 013).
    # None on histories predating the stage and whenever no request was ever
    # seen (no capability grant, or the agent never asked). Defaulted so
    # results recorded before this field existed still deserialize.
    human_input: HumanInputOutcome | None = None
    # mctl-agents#420: why this execution ended, when it ended for a reason
    # other than running the pipeline to the end -- "abandoned: ...",
    # "source issue closed ..." (pre- or mid-approval-park), or "approval
    # wait expired". Empty on the full-pipeline path. Defaulted so results
    # recorded before this field existed still deserialize.
    ended: str = ""
    # #702: typed terminal outcome of a failed approval: "approval_refused",
    # "approval_failed", or "" for every other ending.
    outcome: str = ""
    # mctl-agents#809: what binding this merge's landed revision to a security
    # remediation attempt answered, one entry per matched occurrence. None on
    # histories predating the hook and whenever the PR did not merge. A bind
    # only moves an occurrence to `awaiting_verification`; it is never a
    # verification.
    security: list[dict[str, str]] | None = None
    # Why the merge watch ended (`WATCH_END_*`), "" for every end that exists
    # today. Defaulted so results recorded before this field existed still
    # deserialize.
    watch_end: str = ""
    # On reconcile-required: the last PR state the watch observed (`pr` is
    # None then). None otherwise. Defaulted like `watch_end`.
    last_observed_pr: PRState | None = None
    # On reconcile-required: the record of the reconciliation request, "" if
    # none. Defaulted like `watch_end`.
    reconcile_record: str = ""


async def _resolve(agent: str) -> ResolvedRelease | None:
    return await workflow.execute_activity(
        resolve_agent_release,
        args=[agent, ENVIRONMENT],
        start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
        retry_policy=FAST_ACTIVITY_RETRY_POLICY,
    )


def _first_string(args: tuple[object, ...], key: str) -> str | None:
    """Best-effort extraction of a signal payload's message string.

    Mirrors `approve`'s own defensive parse: a bare non-empty string is
    used directly, a dict is probed for ``key``, and anything else -- or
    no args at all -- yields None. Signal handlers must never raise on an
    unexpected payload shape.
    """
    for arg in args:
        if isinstance(arg, dict):
            candidate = arg.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        elif isinstance(arg, str) and arg:
            return arg
    return None


async def _read_issue_state(issue: IssueRef) -> IssueState | None:
    """Read the source issue's current state, failing open on error.

    Same fail-open rule the `stale-issue-admission` gate below applies: an
    `ActivityError` after retries (a GitHub blip) must delay the caller's
    decision by one interval rather than wedge or fail a workflow that only
    wants to know whether to keep waiting.
    """
    issue_parts = parse_issue_url(issue.issue_url)
    issue_repo = f"{issue_parts.owner}/{issue_parts.repo}"
    issue_number_int = int(issue_parts.number)
    try:
        return await workflow.execute_activity(
            get_issue_state,
            args=[issue_repo, issue_number_int],
            start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
            retry_policy=FAST_ACTIVITY_RETRY_POLICY,
        )
    except ActivityError:
        workflow.logger.warning(
            "get_issue_state failed after retries for %s#%s -- proceeding "
            "without this issue-state check",
            issue_repo,
            issue_number_int,
        )
        return None


async def _run_cwft(
    operation: str, params: dict[str, str], *, step_timeout: timedelta = SDK_STEP_TIMEOUT
) -> WorkflowResult:
    # ADR-008 step 4: every CWFT submit moves to the execution queue. This
    # one funnel covers all four dev-loop submits (investigate, approve,
    # implement, the in-loop shepherd tick), so the check sits here and is
    # evaluated once per call, before the command is scheduled — never
    # inside a branch that has already scheduled one (#223).
    #
    # Migration is by ATTRITION, not mid-life. patched() memoizes per id
    # (temporalio/worker/_workflow_instance.py), so a loop whose history
    # lacks the marker returns False here for the rest of its life — every
    # one of its Argo polls stays on the control queue until it ends, up to
    # MERGE_WATCH_DEADLINE. Only executions started after this deploy route
    # to exec. Pinned by tests/test_patch_memoization.py; the opposite was
    # asserted in ADR-008 until agy caught it on #282.
    #
    # ADR-008 D7 (#395): the implement submit alone goes one step further,
    # to the admission queue. Its slot limit is the number of implementer
    # runs allowed to exist at once; with no free slot this activity stays
    # Scheduled in Temporal and no Argo workflow is created. The marker is
    # consulted only for that operation so other operations' histories do
    # not record a decision they never make, and it nests under exec-queue
    # in intent: a loop new enough to route implement is new enough to
    # route everything else to exec.
    if operation == IMPLEMENTATION_OPERATION and workflow.patched("implement-queue"):
        return await workflow.execute_activity(
            submit_and_wait,
            SubmitAndWaitInput(operation=operation, params=params),
            task_queue=IMPLEMENTATION_TASK_QUEUE,
            start_to_close_timeout=step_timeout,
            heartbeat_timeout=SDK_STEP_HEARTBEAT_TIMEOUT,
            retry_policy=SDK_STEP_RETRY_POLICY,
        )
    if workflow.patched("exec-queue"):
        return await workflow.execute_activity(
            submit_and_wait,
            SubmitAndWaitInput(operation=operation, params=params),
            task_queue=EXECUTION_TASK_QUEUE,
            start_to_close_timeout=step_timeout,
            heartbeat_timeout=SDK_STEP_HEARTBEAT_TIMEOUT,
            retry_policy=SDK_STEP_RETRY_POLICY,
        )
    # Unpatched replay branch, kept verbatim: no task_queue argument at all,
    # which schedules onto the workflow's own queue exactly as the recorded
    # history did.
    return await workflow.execute_activity(
        submit_and_wait,
        SubmitAndWaitInput(operation=operation, params=params),
        start_to_close_timeout=step_timeout,
        heartbeat_timeout=SDK_STEP_HEARTBEAT_TIMEOUT,
        retry_policy=SDK_STEP_RETRY_POLICY,
    )


def _target_repo(issue: IssueRef) -> str:
    return parse_issue_url(issue.issue_url).repo


async def _record(
    agent: str,
    release: ResolvedRelease | None,
    result: WorkflowResult,
    target_repo: str,
    *,
    outcome: str | None = None,
    pre_start_reason: str | None = None,
) -> None:
    # A release with no image_ref means resolve_agent_release found nothing
    # to pin, so the CWFT ran its own baked-in default image instead (see
    # activities/registry.py) — record that as "no pinned version", not as
    # release.version, or the audit trail would claim a specific registry
    # version produced this result when it was never actually passed to the
    # run.
    pinned = release if release and release.image_ref else None

    # Best-effort: this is an audit-trail write, not the real work (the CWFT
    # this records already ran to completion by the time this is called).
    # Letting a persistent failure here fail the whole workflow would make
    # an mctl-api outage on this one endpoint block wait_condition/approval
    # indefinitely for work that already succeeded — worse than a missing
    # execution record.
    try:
        await workflow.execute_activity(
            record_execution,
            ExecutionRecord(
                temporal_workflow_id=workflow.info().workflow_id,
                agent=agent,
                environment=ENVIRONMENT,
                version=pinned.version if pinned else "",
                image_ref=pinned.image_ref if pinned else "",
                target_repo=target_repo,
                argo_workflow_name=result.workflow_name,
                phase=result.phase,
                outcome=outcome or "",
                pre_start_reason=pre_start_reason or "",
            ),
            start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
            retry_policy=FAST_ACTIVITY_RETRY_POLICY,
        )
    except ActivityError:
        workflow.logger.warning(
            "record_execution failed after retries for agent=%s argo_workflow=%s — "
            "continuing without a durable execution record for this step",
            agent,
            result.workflow_name,
        )


def _at_or_after(later: str | None, earlier: str) -> bool:
    """Is ``later`` at or after ``earlier``, comparing real instants?

    Not a string compare: GitHub emits whole seconds ("...:01Z") while
    ArgoCD may emit fractional ones ("...:01.123Z"), and "." sorts BEFORE
    "Z", so the fractional value would read as older than the very second
    it belongs to (agy P2). An unparseable value is treated as "not yet",
    which only ever delays a verdict.
    """
    if not later:
        return False
    try:
        return _as_utc(later) >= _as_utc(earlier)
    except (ValueError, TypeError):
        # TypeError as well as ValueError: this runs inside the workflow
        # loop, and an unhandled exception there is retried by Temporal
        # forever on identical input — a wedged state machine rather than
        # a wrong answer (agy P1). _as_utc already normalises the
        # naive/aware mix that would raise it, so this is the backstop.
        workflow.logger.warning("uncomparable timestamps %r and %r", later, earlier)
        return False


def _owner_principal_of(request: human_input.HumanInputRequest) -> str:
    """The `prn_` a sealed request names its work-item owner by, else "".

    Exactly one `principal:` ref, canonical, under the `work_item_owner`
    audience: the shape `_owner_actor_refs` seals (mctl-agents#668). Anything
    else names no owner principal rather than a guessed one."""
    if request.requested_from.audience != "work_item_owner":
        return ""
    prns = [
        ref.removeprefix("principal:")
        for ref in request.requested_from.actor_refs
        if ref.startswith("principal:")
    ]
    if len(prns) != 1 or not PRINCIPAL_ID_RE.fullmatch(prns[0]):
        return ""
    return prns[0]


def _as_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp as UTC, tolerating a missing offset.

    A payload without an offset would otherwise parse naive, and
    comparing naive to aware raises TypeError. These are all UTC in
    practice — GitHub and ArgoCD both emit Zulu — so an absent offset is
    read as UTC rather than refused.

    A non-string value raises TypeError rather than the AttributeError
    ``.replace()`` would give, so callers' ``except (ValueError,
    TypeError)`` covers it. Belt-and-braces only: agy read this as a live
    P1 (an int epoch from the API wedging the workflow), but a non-str
    cannot actually get here — ``deploy_state`` isinstance-guards both
    ``updatedAt`` and ``published_at`` at the HTTP boundary, and Temporal's
    own converter refuses to decode a non-str into these ``str`` fields
    before the workflow ever sees them. This keeps the helper total for
    its declared contract rather than relying on those two distant checks.
    """
    if not isinstance(value, str):
        raise TypeError(f"expected an ISO-8601 string, got {type(value).__name__}")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _is_transient(exc: ActivityError) -> bool:
    """Is this activity failure a known-transient one, or a bug?

    The read activities wrap every expected failure in
    ProposalListingError, and an activity timeout is transport by
    definition. Anything else escaping an activity is an unexpected defect
    — retrying THAT for the rest of a long deadline would silently mask
    it, which is the lesson _watch_pr already learned (agy P2, round 3 on
    #224).
    """
    cause = exc.cause
    return isinstance(cause, TemporalTimeoutError) or (
        isinstance(cause, ApplicationError) and cause.type == "ProposalListingError"
    )


async def _shepherd_is_pinned() -> bool:
    """Does the shepherd resolve to a pullable image right now?

    A question, not a gate: unlike the investigator and implementer, a
    missing shepherd pin must not fail the loop (see _watch_pr). Answers
    True when unpatched, so histories recorded before this marker keep
    their behaviour — the patch check comes BEFORE the resolve because
    they replay command-for-command, and an unconditional activity here
    would be a command in a position they never recorded.

    A registry outage answers False rather than propagating: this runs
    inside the watch, i.e. after implement already succeeded, and letting
    an ActivityError out here would fail the whole loop over a read — the
    exact fail-open breach this function was written to avoid (agy P2).
    Declining is also the safe direction, since the cron sweeper picks up
    any proposal the loop does not claim.
    """
    if not workflow.patched("registry-required"):
        return True
    try:
        release = await _resolve("shepherd")
    except ActivityError as exc:
        workflow.logger.warning(
            "could not resolve the shepherd release (%r) — declining the "
            "in-loop claim and leaving it to the cron sweeper",
            exc.cause,
        )
        return False
    return release is not None and bool(release.image_ref)


def _require_release(agent: str, release: ResolvedRelease | None) -> ResolvedRelease | None:
    """Enforce that ``agent`` resolves to a pinned image, once patched (A4).

    Until now an unresolvable agent silently fell back to whatever image
    the ClusterWorkflowTemplate had baked in — the phase-5 compatibility
    shim, which existed because the registry was not yet authoritative.
    It is now: every manifest is published and promoted by the release
    pipeline (tools/publish_agent_release.py), so a missing row is a real
    misconfiguration and running an unknown image instead of saying so
    defeats the point of pinning.

    The check lives here, not in resolve_agent_release: the activity's
    signature and return value must stay identical for histories recorded
    before this marker, and changing what it raises would break their
    replay just as surely as changing its arity would (the lesson from
    #223).
    """
    if not workflow.patched("registry-required"):
        return release
    if release is None or not release.image_ref:
        raise ApplicationError(
            f"no released image for {agent} in {ENVIRONMENT} — the agent registry must "
            "pin every agent this loop runs; publish and promote it "
            "(tools/publish_agent_release.py) and retry",
            type="AgentReleaseMissing",
            non_retryable=True,
        )
    return release


def _drain_tick(tick_task: asyncio.Task[None], service: str, slug: str) -> None:
    """Retrieve a finished tick's exception so it is never swallowed.

    _shepherd_tick catches its own failures, so this should find nothing —
    but a task whose exception is never retrieved disappears silently
    (with only an asyncio "exception was never retrieved" warning), and
    the watch loop drops the reference on the next poll. Reading it is the
    cheap way to guarantee that cannot happen.
    """
    if tick_task.cancelled():
        return
    exc = tick_task.exception()
    if exc is not None:
        workflow.logger.error(
            "in-loop shepherd tick for %s/%s ended with an unretrieved %s: %r",
            service,
            slug,
            type(exc).__name__,
            exc,
        )


def _drain_gate(
    gate_task: asyncio.Task[ApprovalWaitResult | None], service: str, slug: str
) -> ApprovalWaitResult | None:
    """Retrieve a finished merge-gate task's result (mctlhq/mctl-agents#519),
    mirroring `_drain_tick`. `_merge_gate` catches its own failures, so this
    should always find a value or a cleanly cancelled task -- but a task
    whose exception is never retrieved disappears silently, and the watch
    loop drops the reference on the next poll either way."""
    if gate_task.cancelled():
        return None
    exc = gate_task.exception()
    if exc is not None:
        workflow.logger.error(
            "merge gate for %s/%s ended with an unretrieved %s: %r",
            service,
            slug,
            type(exc).__name__,
            exc,
        )
        return None
    return gate_task.result()


@dataclass(frozen=True)
class ImplementExecutionState:
    """What THIS workflow knows about its implement step, for #389.

    Deliberately only the orchestrator's half. Whether the activity is
    still Scheduled (waiting on capacity), admitted, submitted or running
    is Temporal's and Argo's knowledge — `describe_workflow_execution`'s
    pending activity plus its heartbeat details carry it — and a query
    that guessed at it would be a second runtime-state surface.
    """

    # "" before the implement step; "implementer" from the first submit.
    stage: str = ""
    # When the current implement submit was scheduled. Admission wait is
    # measured from here; a pre-start requeue resets it.
    queued_at: str | None = None
    prestart_requeues: int = 0
    # success | pre_start | execution | finalization, once the step ended.
    outcome: str | None = None
    # Set only alongside outcome == "pre_start": lock_wait, unscheduled or
    # unknown (#418, implement_outcome.py). None otherwise.
    pre_start_reason: str | None = None


@dataclass(frozen=True)
class ContractState:
    """What the `contract_state` query returns (mctlhq/mctl-agents#1006)."""

    contract: bool = False
    gates_passed: bool = False
    initialized: bool = False
    implement_stage: str = ""
    implement_outcome: str | None = None
    last_pr_state: str = "unknown"
    open_request_ids: tuple[str, ...] = ()
    pending_feedback: tuple[str, ...] = ()
    feedback_done: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeWatchResume:
    """Everything a continue_as_new'd merge watch needs to pick up where the
    previous run left off (mctl-agents#404 v2).

    Every field is defaulted -- `IssueRef.resume` is None on an ordinary
    start, and this dataclass is only ever built by `_watch_pr` (the watch
    cursor, the decisions already taken, and the lifecycle claim) and then
    filled in by `run`/`_resume_merge_watch` (the prior stage results). All
    flat JSON-serialisable data, on the order of a kilobyte.
    """

    # --- Watch cursor: where _watch_pr left off. ---
    service: str = ""
    slug: str = ""
    # ISO-8601 Z string, not a datetime -- this is the ABSOLUTE merge-watch
    # deadline the FIRST run computed. A continued run parses it with
    # _as_utc and must never recompute `workflow.now() +
    # MERGE_WATCH_DEADLINE`, or the watch would restart its 14-day clock on
    # every hop instead of staying bounded from the first poll.
    deadline: str = ""
    last_pr: PRState | None = None
    polls_without_pr: int = 0
    poll_index: int = 0
    shepherd_ticks: int = 0

    # --- Decisions already taken. Carried rather than re-derived from the
    # patch markers at the top of _watch_pr, so a continued run cannot
    # adopt a different cadence/shepherd/ownership behaviour than the run
    # it replaces just because a marker happened to be re-evaluated. ---
    fast_cadence: bool = True
    shepherd_in_loop: bool = False
    concurrent_ticks: bool = False
    track_ownership: bool = False
    # Whether this watch ends on the proposal's own terminal `status:`
    # (mctlhq/mctl-agents#516, PROPOSAL_TERMINAL_PATCH). Carried for the same
    # reason as the four flags above: a continued run must not adopt a
    # different answer than the run it replaces just because
    # `workflow.patched` was re-evaluated on a fresh history.
    proposal_terminal_end: bool = False
    # Whether this watch was started under MERGE_WATCH_RECONCILE_PATCH
    # (mctlhq/mctl-agents#1021). Carried, never re-evaluated; nothing reads it
    # yet. A record from before this field decodes as False.
    terminal_reconcile: bool = False
    # Whether this loop passed its gates under DEFERRED_RESUME_PATCH
    # (mctlhq/mctl-agents#996). Carried, never re-evaluated: a record from
    # before M1 decodes as False, i.e. a legacy loop.
    deferred_resume_contract: bool = False
    # Feedback-dedupe state (mctlhq/mctl-agents#1006, M2a). Carried and
    # restored verbatim, never re-derived; nothing writes to them yet (the
    # feedback tick is a later slice). `feedback_done` is sorted, as
    # `seen_execution_ids` is: no hash order enters recorded state.
    # `pending_feedback` keeps acceptance order. Defaulted so a record from
    # before M2a decodes as empty.
    feedback_done: tuple[str, ...] = ()
    pending_feedback: tuple[str, ...] = ()
    # Whether an OPEN pull request has been resolved at any point earlier in
    # THIS watch. Guards the terminal-status check above: a PR that was
    # OPEN and then becomes unresolvable (a transient 404, lost token
    # access) must keep riding the existing `pr_lookup_grace_polls` rule
    # rather than being treated as "no pull request ever existed".
    saw_open_pr: bool = False
    # Consecutive not-found polls, ending with the latest, that read a
    # loop-terminal status (PROPOSAL_TERMINAL_CONFIRM_POLLS). Carried so a hop
    # between the two observations neither restarts nor skips the count.
    terminal_status_polls: int = 0

    # --- Lifecycle claim: the ownership row this loop holds, or doesn't.
    # Must survive the boundary so a hop is invisible to the reconciler and
    # the cron sweeper. The claim's owner id is workflow_id, which is
    # stable across continue_as_new -- but every OTHER field describing the
    # claim lives only in instance state, set in __init__ and mutated
    # in-loop, and would silently reset to __init__'s empty values on a
    # fresh run if not carried here. ---
    owned_entity_id: str = ""
    owner_epoch: int = 0
    owned_head_sha: str = ""
    poll_index_for_heartbeat: int = 0
    claim_refused: bool = False
    claim_refused_until_poll: int = 0
    refused_by_type: str = ""
    refused_by_id: str = ""
    refusals_observed: int = 0
    unknown_acquires: int = 0
    unknown_progress: int = 0
    unknown_heartbeats: int = 0
    proposal_ref: str = ""
    policy_ref: str = ""
    # The merge gate's execution identity (mctlhq/mctl-agents#519): carried
    # so a hop keeps asking under the SAME identity rather than minting a
    # new one, which would change the approval intent's hash mid-wait. ""
    # until the first gate attempt of this watch.
    merge_gate_execution_id: str = ""
    merge_gate_trace_id: str = ""
    # The head a denied/expired/timed-out/consumed/effect-failed gate
    # attempt was decided about (MERGE_GATE_SETTLED_OUTCOMES): carried so a
    # hop does not re-ask about a head the previous run already settled.
    merge_gate_settled_head: str = ""
    # The head a merge-gate attempt last RAN at (`_gate_ran_head`): carried so
    # a hop does not lose the "a gate already ran at this head" fact the
    # deadline decision reads (mctl-agents#1055).
    gate_ran_head: str = ""
    last_lifecycle_op: str = ""
    last_lifecycle_op_landed: bool = False
    # Deliberately a DIFFERENT question from `abandoned` below -- whether
    # the ownership ROW was let go without its relinquishing write landing
    # (see AbandonState's docstring, and LifecycleClaim.abandoned above),
    # not whether an operator sent the `abandon` signal. Conflating the two
    # here would lose the same distinction those dataclasses keep apart.
    claim_abandoned: bool = False

    # --- Abandon state. New versus the superseded design: without these a
    # hop silently resets the `abandon` signal, and `abandon_state` would
    # answer False in the continued run while an operator believes the
    # execution is ending. ---
    abandoned: bool = False
    abandon_reason: str | None = None

    # --- Work-context binding (mctlhq/mctl-agents#267, ADR 011). The
    # `work_context` query's state: without these a hop resets the query
    # to empty for the rest of the watch, makes `resume`'s
    # `work-item-mismatch` guard vacuous (an empty binding accepts a
    # foreign work_item_id), and forgets `_seen_execution_ids`, so a
    # retrying surface callback's duplicate execution_id forks a new
    # execution instead of being the documented no-op.
    # `seen_execution_ids` is carried sorted, not as a set — set iteration
    # order depends on str hash randomisation, which a workflow must not
    # let into its recorded state. ---
    work_item_id: str = ""
    executions: tuple[ExecutionRef, ...] = ()
    seen_execution_ids: tuple[str, ...] = ()
    current_surface: SurfaceRef = field(default_factory=SurfaceRef)
    current_actor: ActorRef = field(default_factory=ActorRef)
    resume_rejections: tuple[ResumeRejection, ...] = ()
    # The "one resume already pending" window (`resume`'s
    # `resume-already-pending` rejection). Only `approve` ever closes it,
    # so a hop that dropped it would accept an overlapping resume the
    # previous run had promised to reject.
    resume_pending: bool = False
    # Execution requests delivered onto this loop (mctlhq/mctl-agents#461).
    # `accepted_request_ids` is every request id any run of this loop said
    # yes to, sorted (as `seen_execution_ids`): a re-sent Update reaches the
    # NEXT run with a fresh Temporal update registry, so this set is what
    # keeps it a no-op there. `open_deliveries` are the accepted ones still
    # waiting for their fulfilment; the next run binds them.
    accepted_request_ids: tuple[str, ...] = ()
    open_deliveries: tuple[OpenDelivery, ...] = ()
    # This loop's own canonical `we_` (#636) when it is still open at the
    # hop: the end at the approve flip did not land, so `run`'s exit was
    # going to retry it. A continue-as-new is not an exit (`ContinueAsNewError`
    # is a BaseException), so without these the next run would start with
    # `_canonical_open` False and no engine ref, and the `we_` would stay
    # non-terminal, blocking its work item, after the loop ended. A record
    # without them (every hop before this field existed) decodes closed,
    # which is exactly what that run would have done.
    canonical_open: bool = False
    canonical_execution: str = ""
    canonical_pending_phase: str = ""
    canonical_end_phase: str = ""
    own_engine_ref: str = ""

    # --- Prior stage results. A continued run never re-runs investigate,
    # approve or implement, so the final DevLoopResult can only report
    # their outcomes if they are carried here. Filled in by `run` /
    # `_resume_merge_watch` just before continue_as_new, not by
    # `_watch_pr` itself, which has no view of them. ---
    investigate: WorkflowResult | None = None
    implement: WorkflowResult | None = None
    approve: WorkflowResult | None = None
    implement_state: ImplementExecutionState = field(default_factory=ImplementExecutionState)
    approver: str | None = None
    # The clarification round's recorded outcome (mctl-agents#333), a prior
    # stage result like the three above: human input happens before the
    # watch ever starts, so a hop that dropped it would erase the round
    # from the final DevLoopResult.
    human_input: HumanInputOutcome | None = None

    # --- Bookkeeping: how many times THIS watch has already hopped, so
    # MERGE_WATCH_MAX_HOPS bounds the whole watch, not just one run. ---
    hops: int = 0


@dataclass
class _MergeWatchRun:
    """Mutable per-run poll state of `_watch_pr` (#1021 M2b-1b).

    A plain attribute holder: never serialized, no methods, no `workflow.*`
    calls, so it cannot introduce nondeterminism.
    """

    last: PRState | None
    polls_without_pr: int
    terminal_status_polls: int
    saw_open_pr: bool
    track_ownership: bool
    poll_index: int
    terminal_reconcile: bool
    tick_task: asyncio.Task[None] | None = None
    gate_task: asyncio.Task[ApprovalWaitResult | None] | None = None


@dataclass(frozen=True)
class _FinalRead:
    """One final-read set of the deadline decision (#1052, 1d-2a): the first
    found state, if any, and whether abandon cut the set short."""

    fresh: PRState | None
    abandoned: bool


@dataclass(frozen=True)
class _WatchDecision:
    """The deadline decision: `kind` is `final`, `open`, `abandoned` or
    `unrecorded`; `last` is the last observed or fresh state."""

    kind: str
    last: PRState | None


@dataclass(frozen=True)
class _WatchOutcome:
    """What `_watch_pr` decided when its loop ended.

    Either the watch is genuinely done (`resume` is None, `last` is its
    final observed PRState-or-None, exactly what the pre-#404-v2 return
    value meant) or it is hopping (`resume` carries everything the next
    run needs). A plain return value, never serialized -- `_watch_pr`
    returning a decision instead of raising `continue_as_new` itself is the
    load-bearing structural choice here: raising from inside would unwind
    through the `try`/`finally` below and release the lifecycle-ownership
    claim on every hop (see the `finally` block's `hopping` guard).
    """

    last: PRState | None
    resume: MergeWatchResume | None = None
    # Why the watch ended, for a non-pipeline exit (mctlhq/mctl-agents#516,
    # e.g. "proposal needs-triage") -- mapped onto `DevLoopResult.ended` by
    # `_finish_after_watch`. "" on every other exit (merged/closed PR,
    # deadline, grace-polls give-up, a hop): those already say everything
    # they need to through `last`/`resume`.
    ended: str = ""
    # One of `WATCH_END_*` or "" (nothing sets it yet), and the record of a
    # reconcile-required end. Mapped onto `DevLoopResult` by
    # `_finish_after_watch`.
    watch_end: str = ""
    reconcile_record: str = ""


@workflow.defn
class DevLoopWorkflow:
    @workflow.init
    def __init__(self, issue: IssueRef) -> None:
        # The start input, read here rather than in `run` (mctlhq/mctl-
        # agents#461 option A): the dispatcher starts this loop with
        # Update-with-Start, and the `accept_execution_request` Update that
        # comes with the start is validated and handled in the first
        # activation, before `run` has executed a line. The request this run
        # was started for is its own and needs none of `run`'s state; a
        # continued run's accepted requests come with its resume record.
        # Nothing here schedules a command, so no history changes shape.
        self._start_request_id = issue.execution_request_id or ""
        self._start_work_item_id = issue.work_item_id or ""
        # The engine ref this loop's own dispatched execution was bound under
        # (`_bind_dispatched_execution`); "" until then, and for every loop
        # that was not dispatched.
        self._own_engine_ref = ""
        # The canonical identity path (#636), all empty/false on a history
        # that did not record `CANONICAL_APPROVAL_PATCH`. `_canonical_open`
        # is true while this loop holds a non-terminal `we_` that it must end.
        self._canonical = False
        self._canonical_open = False
        self._canonical_end_phase = ""
        self._approve_refusal_code = ""
        # The phase an end of the own `we_` still has to reach when its
        # advance did not land; `run`'s exit retries it with this phase.
        self._canonical_pending_phase = ""
        # This loop's own `we_`, pinned when it is opened or bound: the one
        # every grant is requested for, minted against and flipped under.
        # Never `_executions[-1]`, which a resume or a delivery appends to.
        self._canonical_execution = ""
        # The grant this loop will exercise: set only when it is the one this
        # loop requested (`_requested_ref`) AND a human decided it, i.e. a
        # signal named it or the request found it already approved.
        self._approval_ref = ""
        # The `aar_` the current attempt asked for; cleared by a transition.
        self._requested_ref = ""
        # Refs signalled to this run, in order, bounded. A signal is only a
        # claim; it counts once it matches the requested grant, whichever of
        # the two arrives first.
        self._signalled_refs: list[str] = []
        #: Set by a transition, cleared when the fresh grant is asked for.
        self._grant_refresh = False
        #: `len(self._executions)` at the latest transition.
        self._transition_mark = 0
        #: Transitions so far, and when the latest one that landed while a
        #: refresh was pending did, until the approval park has handled it
        #: (#1154: a refresh must not move that park's tick or end).
        self._transition_count = 0
        self._transition_during_refresh: datetime | None = None
        self._approval_slug = ""
        # #701: the digest/commit the current grant is bound to, the grants
        # this loop superseded (never adopted again), and the audit note
        # still to be posted once the fresh grant is known.
        self._grant_freshness = False
        # #1154: on-demand refresh of a parked grant. `_refresh_park` is true
        # only while a park that can serve one is waiting.
        self._refresh_park = False
        self._refresh_pending: _PendingRefresh | None = None
        self._refresh_results: list[RefreshOutcome] = []
        self._refresh_count = 0
        self._last_refresh_at: datetime | None = None
        self._approval_digest = ""
        self._approval_commit = ""
        self._superseded_refs: list[str] = []
        # mctl-api#964: grants this run already sent a decide notification for.
        self._notified_refs: list[str] = []
        self._supersede_count = 0
        self._supersede_note: tuple[str, str, str, str] | None = None
        # Bumped by every surface/actor transition: the re-asked grant gets a
        # new idempotency key, so a decision made before the transition is
        # never found again as the fresh one the transition requires.
        self._approval_attempt = 0
        self._implement_state = ImplementExecutionState()
        # Which cadence this execution runs at. Bound for real in _watch_pr,
        # once, off the `fast-shepherd-cadence` marker; CADENCE here so every
        # path that reads it before the watch starts (and every unit test that
        # drives a method directly) sees the current numbers rather than None.
        self._cadence = CADENCE
        self._approved = False
        self._approver: str | None = None
        self._shepherd_in_loop = False
        # Lifecycle ownership (mctlhq/.github#57). Set once the PR is known
        # and this execution has positively claimed it; empty means this loop
        # owns nothing and the cron sweeper is the owner.
        self._owned_entity_id = ""
        self._owner_epoch = 0
        self._owned_head_sha = ""
        self._poll_index_for_heartbeat = 0
        # Set once another actor is known to own this PR, so the loop stops
        # re-asking on every poll. Believed until `_claim_refused_until_poll`
        # rather than forever: the named owner can be force-released inside
        # this watch (ADR-010 §5), after which the entity is claimable again.
        self._claim_refused = False
        self._claim_refused_until_poll = 0
        # Who refused, and how many consecutive re-tests have named them. The
        # identity is what separates "a competitor is working" from "a row I
        # could have inherited three times over".
        self._refused_by_type = ""
        self._refused_by_id = ""
        self._refusals_observed = 0
        self._unknown_acquires = 0
        self._unknown_progress = 0
        self._unknown_heartbeats = 0
        self._proposal_ref = ""
        self._policy_ref = ""
        # The merge gate's own execution identity (mctlhq/mctl-agents#519):
        # minted once, on the first gate attempt, and reused for every
        # revalidation of that attempt AND across a continue_as_new hop
        # (`MergeWatchResume.merge_gate_execution_id`/`_trace_id`) — never
        # re-minted, since a changed execution_id would change the approval
        # intent's hash and orphan a pending receipt.
        self._merge_gate_execution_id = ""
        self._merge_gate_trace_id = ""
        # The head the in-flight (or last finished) gate attempt asked about;
        # the head a settled outcome was decided about (carried across a hop
        # as `MergeWatchResume.merge_gate_settled_head`); and the poll index
        # before which a gate found off is not asked again (per run: a
        # continued run re-probes at once). See `_gate_may_start`.
        self._gate_head = ""
        self._gate_settled_head = ""
        self._gate_off_until_poll = 0
        # Deadline decision state (#1052, 1d-2a), instance-only, never
        # serialized: the head a gate attempt that RAN was asked about, and
        # the interim retention flag held from decision start until it
        # returns final/open/abandoned.
        self._gate_ran_head = ""
        self._watch_unrecorded = False
        # The last relinquishing write and whether it landed, so the
        # abandonment branch in _watch_pr's finally has a reader.
        self._last_lifecycle_op = ""
        self._last_lifecycle_op_landed = False
        self._claim_abandoned = False
        # Durable clarification (mctlhq/mctl-agents#333, ADR 013). Raw signal
        # payloads, processed in delivery order inside _await_human_input —
        # never touched by the signal handler itself, so `human_input_response`
        # can never raise and never needs to know whether the payload it just
        # received will turn out to be valid.
        self._input_responses: list[object] = []
        self._human_input_state = HumanInputState()
        # question_hash values already answered in THIS execution, so a
        # continuation step that re-asks (despite being told the ambiguity is
        # resolved) is ignored rather than re-entering WAITING_FOR_INPUT.
        self._resolved_question_hashes: set[str] = set()
        self._human_input_resume_count = 0
        self._human_input_rejected_count = 0
        # The owner principal an earlier request of THIS execution named
        # (mctl-agents#684), handed to every continuation: a continuation
        # runs without the work item, so it cannot resolve the owner itself.
        self._human_input_owner_principal_id = ""
        # Work-context resume state (mctlhq/mctl-agents#267, ADR 011).
        self._work_item_id = ""
        self._executions: list[ExecutionRef] = []
        self._seen_execution_ids: set[str] = set()
        # True from an accepted, surface/actor-changing resume until the
        # next `approve()` — see `resume`'s docstring for why this is the
        # window "already pending" means, rather than true concurrency
        # (Temporal serialises signal delivery to one workflow instance).
        self._resume_pending = False
        self._resume_rejections: list[ResumeRejection] = []
        self._current_surface = SurfaceRef()
        self._current_actor = ActorRef()
        # The surface and actor of the execution request this run was started
        # for (Update-with-Start, #461 option A), forwarded to that request's
        # investigator (mctlhq/mctl-agents#573, #904). Kept apart from
        # `_current_*` on purpose: those are the approval baseline, and
        # adopting a start request's provenance there would change when a
        # later resume re-arms approval. Empty unless the own start delivery
        # carried a valid one, which forwards nothing (the investigator then
        # seals the transition as unknown).
        self._start_surface = SurfaceRef()
        self._start_actor = ActorRef()
        # mctl-agents#420: set by the `abandon` signal. Observed by both long
        # waits (the approval park and _watch_pr's merge watch) so an operator
        # can end an execution gracefully without Temporal `terminate`, which
        # would skip _watch_pr's `finally` and its lifecycle-ownership release.
        self._abandoned = False
        self._abandon_reason: str | None = None
        # Resume delivery onto this live loop (mctlhq/mctl-agents#461). See
        # `accept_execution_request`. `_issue_url` and `_initialized` are set
        # by `run` before its first await (after the rehydration, on a
        # continued run), so the validator can tell a loop that has its state
        # from one still in the activation that starts it.
        self._issue_url = ""
        self._initialized = False
        self._accepted_request_ids: set[str] = set(issue.resume.accepted_request_ids) if issue.resume else set()
        self._open_deliveries: dict[str, OpenDelivery] = {}
        self._delivery_tasks: dict[str, asyncio.Task[None]] = {}
        # Set once the implement step is submitted: no approval gate is left
        # ahead, so a delivered resume has no decision left to wait for.
        self._gates_passed = False
        # Plain instance state: True when the merge watch ended needing
        # reconciliation, so no delivery may land `Succeeded`. Set by nothing
        # yet (M2b-1d-3); not carried across a hop.
        self._reconcile_required = False
        # True when this loop passed its gates under DEFERRED_RESUME_PATCH
        # (set in `run`, restored by `_resume_merge_watch`); see the patch.
        self._deferred_resume_contract = False
        # Feedback-dedupe state (M2a): empty until the feedback tick exists;
        # only the hop carry and restore touch these.
        self._feedback_done: set[str] = set()
        self._pending_feedback: tuple[str, ...] = ()
        # The last PR state the merge watch observed, for the validator.
        self._last_pr: PRState | None = None
        # Set by `_settle_deliveries` right before this run ends (`_exiting`)
        # or continues as new (`_hopping`).
        self._exiting = False
        self._hopping = False
        # True only while a `mctl-agents-investigate` CWFT is being awaited
        # (mctl-agents#799). Plain instance state: adds no command.
        self._investigate_in_flight = False

    @workflow.query
    def contract_state(self) -> ContractState:
        """Read-only view of the deferred-resume contract state (M2a).

        Schedules no command and records no history event. `last_pr_state`
        is "unknown" when no PR was observed, never "absent"."""
        last_pr = self._last_pr
        return ContractState(
            contract=self._deferred_resume_contract,
            gates_passed=self._gates_passed,
            initialized=self._initialized,
            implement_stage=self._implement_state.stage,
            implement_outcome=self._implement_state.outcome,
            last_pr_state=(last_pr.state or "unknown") if last_pr is not None else "unknown",
            open_request_ids=tuple(sorted(self._open_deliveries)),
            pending_feedback=self._pending_feedback,
            feedback_done=tuple(sorted(self._feedback_done)),
        )

    @workflow.query
    def investigate_in_flight(self) -> bool:
        """Is this loop awaiting a `mctl-agents-investigate` CWFT right now?"""
        return self._investigate_in_flight

    @workflow.query
    def holds_execution_request(self, request_id: str) -> bool:
        """Did THIS run (or a run it continued from) take `request_id`?

        The dispatcher's reconciliation asks it before failing a stranded
        `<loop>#<request>` execution of a RUNNING loop (#461 option A): the
        loop id is the issue's and shared by every run, so "the loop is
        running" no longer proves the run that holds the execution is. A
        later run that never took the request never ends its execution."""
        # Never True for "": a loop that was not dispatched has an empty
        # start request id, and a spurious yes shields a stranded execution.
        return bool(request_id) and (request_id == self._start_request_id or request_id in self._accepted_request_ids)

    @workflow.query
    def implement_execution(self) -> ImplementExecutionState:
        """The orchestrator's view of the implement step (#389, #395)."""
        return self._implement_state

    @workflow.query
    def shepherd_in_loop(self) -> bool:
        """Does THIS execution run its own shepherd ticks? (#213)

        The shepherd cron asks mctl-api, which asks this query, because
        "Running" alone cannot answer it: an execution that started before
        the `shepherd-in-loop` patch replays that branch as False and will
        never tick, yet stays Running until the merge-watch deadline. The
        cron must keep sweeping those proposals, so it needs the patch
        marker this workflow actually recorded — not its status.
        """
        return self._shepherd_in_loop

    @workflow.query
    def lifecycle_claim(self) -> LifecycleClaim:
        """The ownership row this execution holds, or abandoned.

        `entity_id` non-empty after the watch ended means the loop did NOT let
        go: either it never reached the cleanup, or the cleanup's own write
        failed and it deliberately kept the claim so the record does not show a
        row nobody believes they own.

        This is the reader that makes the cleanup's guard falsifiable. It is
        also useful on its own — the reconciler and an operator both need to
        know which live execution, if any, still asserts a row.
        """
        return LifecycleClaim(
            entity_id=self._owned_entity_id,
            epoch=self._owner_epoch,
            last_op=self._last_lifecycle_op,
            last_op_landed=self._last_lifecycle_op_landed,
            abandoned=self._claim_abandoned,
        )

    @workflow.query
    def work_context(self) -> WorkContextState:
        """Correlate every execution of this workflow's `WorkItem`
        (mctlhq/mctl-agents#267, ADR 011), so a trace view can show two
        executions started on different surfaces as one task without either
        execution's own record having been rewritten.
        """
        current = self._executions[-1] if self._executions else None
        return WorkContextState(
            work_item_id=self._work_item_id,
            execution_id=current.execution_id if current is not None else "",
            execution_sequence=current.sequence if current is not None else 0,
            executions=tuple(self._executions),
            last_surface=self._current_surface,
            last_actor=self._current_actor,
            resume_rejections=tuple(self._resume_rejections),
            canonical_execution_id=self._canonical_execution_id(),
            canonical_open=self._canonical_open,
        )

    @workflow.query
    def abandon_state(self) -> AbandonState:
        """Was this execution told to end early by an operator, and why?

        mctl-agents#420: the `abandon` signal handler below sets this and
        never raises, so a status reader (`cli.py status`, and eventually
        mctl-api) can distinguish "still parked" from "an operator ended
        this" without waiting for the execution to complete.
        """
        return AbandonState(
            abandoned=self._abandoned, reason=self._abandon_reason or ""
        )

    @workflow.signal
    def approve(self, *args: object) -> None:
        # Optional payload for the audit trail: legacy senders signal with no
        # args (still valid), new senders pass {"approver": "..."} or a bare
        # approver string. Signals must never raise, so parse defensively and
        # treat anything unrecognized as an approve with no identity.
        for arg in args:
            if isinstance(arg, dict):
                approver = arg.get("approver")
                if isinstance(approver, str) and approver:
                    self._approver = approver
                # mctl-api signals `{"approval_ref": "aar_..."}` once a human
                # decided this loop's grant (#636). It is the only authority
                # a canonical loop acts on; an `approver` string never is,
                # and neither is a ref this loop did not request for its
                # current attempt (a stale or replayed decision).
                approval_ref = arg.get("approval_ref")
                if (
                    isinstance(approval_ref, str)
                    and _APPROVAL_REF.fullmatch(approval_ref)
                    and approval_ref not in self._superseded_refs
                ):
                    if approval_ref not in self._signalled_refs:
                        self._signalled_refs = [*self._signalled_refs, approval_ref][-_MAX_SIGNALLED_REFS:]
                    if self._requested_ref and approval_ref == self._requested_ref:
                        self._approval_ref = approval_ref
            elif isinstance(arg, str) and arg:
                self._approver = arg
        self._approved = True
        # A fresh approval closes the "one resume already pending" window
        # (see `resume`): the actor who just approved is the current one,
        # and a subsequent resume is free to open a new window of its own.
        self._resume_pending = False

    def _reject_resume(
        self, execution_id: str, work_item_id: str, reason: str, *, execution_request_id: str = ""
    ) -> None:
        """Record one rejection per (execution_id, request id, reason). A
        retrying surface callback re-delivering the same rejected payload —
        for the days this workflow can legitimately stay open — must not grow
        workflow state or every `work_context` query response without
        bound."""
        if any(
            r.execution_id == execution_id and r.execution_request_id == execution_request_id and r.reason == reason
            for r in self._resume_rejections
        ):
            return
        self._resume_rejections.append(
            ResumeRejection(
                execution_id=execution_id,
                work_item_id=work_item_id,
                reason=reason,
                execution_request_id=execution_request_id,
            )
        )

    @staticmethod
    def _resume_provenance(surface_raw: object, actor_kind_raw: object, actor_id_raw: object) -> tuple[
        SurfaceRef, ActorRef, str
    ]:
        """A resume's surface and actor, and why they refuse it ("" when they
        do not). Shared by the `resume` signal and the
        `accept_execution_request` Update, so both apply the same rules.

        Fail closed on provenance, not open: a resume that does not say
        where it comes from and who is acting cannot have its approval
        semantics evaluated at all — accepting it would record an execution
        while silently keeping the PREVIOUS actor's approval, the exact
        cross-surface privilege inheritance #267 forbids. And the same
        closed vocabularies the CLI enforces (_work_context_from_args): an
        out-of-vocabulary kind would land in `work_context` query responses
        and, mirrored back into a WorkItem, make `work_item_verdict_for` read
        the whole item as UNKNOWN."""
        surface = SurfaceRef(kind=surface_raw) if isinstance(surface_raw, str) and surface_raw else SurfaceRef()
        actor = (
            ActorRef(kind=actor_kind_raw, actor_id=actor_id_raw if isinstance(actor_id_raw, str) else "")
            if isinstance(actor_kind_raw, str) and actor_kind_raw
            else ActorRef()
        )
        if not surface.kind or not actor.kind:
            return surface, actor, "surface-or-actor-missing"
        if surface.kind not in SURFACE_KINDS or actor.kind not in ACTOR_KINDS:
            return surface, actor, "surface-or-actor-unrecognised"
        return surface, actor, ""

    def _take_resume_provenance(self, surface: SurfaceRef, actor: ActorRef) -> bool:
        """Adopt an accepted resume's provenance; True when it is a surface
        or actor transition, which re-arms both approval gates.

        No `self._executions` gate here: production starts
        (orchestrator/temporal/start.py) construct IssueRef without a
        work_item_id, so the seeded-execution list is empty for every real
        loop and a gate on it made this transition inert exactly where it
        matters. With no recorded baseline, `_current_surface`/
        `_current_actor` are empty and any declared surface/actor differs
        from them — the un-provable "same surface, same actor" case
        deliberately counts as a transition (fail closed)."""
        transition = (surface != self._current_surface) or (actor != self._current_actor)
        if surface.kind:
            self._current_surface = surface
        if actor.kind:
            self._current_actor = actor
        if transition:
            self._approved = False
            self._approver = None
            self._approval_ref = ""
            self._requested_ref = ""
            # A decision signalled before the transition belongs to the
            # attempt it ended; only one asked for afterwards can release.
            self._signalled_refs = []
            # Wakes a canonical park, whose grant is now the wrong attempt's,
            # so it asks for a fresh one (claude P2 on #651).
            self._grant_refresh = True
            # The execution this transition opens is the first one recorded
            # after it (bound at its fulfil, or appended by the signal).
            self._transition_mark = len(self._executions)
            self._approval_attempt += 1
            self._resume_pending = True
            self._transition_count += 1
            if self._refresh_pending is not None:
                self._transition_during_refresh = workflow.now()
        return transition

    async def _request_canonical_approval(
        self,
        issue: IssueRef,
        target_repo: str,
        investigate_result: WorkflowResult,
        human_input: HumanInputOutcome | None,
        *,
        execution_id: str = "",
    ) -> DevLoopResult | None:
        """Create (or find) the `aar_` for exactly the flip that will follow:
        this loop's `we_`, `mctl-agents-approve`, `<service>/<slug>`. Returns
        the result that ends the loop, or None to park for the decision.

        The slug is looked up here and again after the park; the flip refuses
        to run if the two differ, so a human never approves one proposal and
        has another flipped."""
        slug = await workflow.execute_activity(
            find_proposal_slug,
            args=[target_repo, parse_issue_url(issue.issue_url).number],
            start_to_close_timeout=SLUG_LOOKUP_TIMEOUT,
            retry_policy=SLUG_LOOKUP_RETRY_POLICY,
        )
        if not slug:
            raise ApplicationError(
                f"no proposal dir issue-{parse_issue_url(issue.issue_url).number}-* found under "
                f"agents-state/{target_repo}/proposals on gitops main; refusing to request an approval for it",
                non_retryable=True,
            )
        # A signal that arrived before there was a grant to decide cannot be
        # one: the grant is created only now.
        if not self._approval_ref:
            self._approved = False
        # A transition can land while the request is in flight (claude P2 on
        # #651): its answer is then the ended attempt's, and is not adopted.
        attempt = self._approval_attempt
        try:
            requested: ApprovalRequestResult = await workflow.execute_activity(
                request_devloop_approval,
                ApprovalRequestInput(
                    execution_id=execution_id or self._canonical_execution_id(),
                    service=target_repo,
                    slug=slug,
                    ttl_seconds=int(CANONICAL_APPROVAL_WAIT.total_seconds()),
                    attempt=attempt,
                ),
                start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                retry_policy=FAST_ACTIVITY_RETRY_POLICY,
            )
        except ActivityError as exc:
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                human_input=human_input,
                ended=f"approval request unavailable: {type(exc.cause).__name__ if exc.cause else 'unknown'}",
            )
        if attempt != self._approval_attempt:
            # `_grant_refresh` is still set, so the park asks again under
            # the new attempt.
            return None
        if not requested.ok:
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                human_input=human_input,
                ended=f"approval request refused: {requested.reason}",
            )
        if not _APPROVAL_REF.fullmatch(requested.approval_ref):
            # It becomes a header value, like a signalled one (claude P3).
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                human_input=human_input,
                ended="approval request refused: mctl-api answered no well-formed approval ref",
            )
        if requested.approval_ref in self._superseded_refs:
            # #701: a grant this loop superseded is never adopted again. A new
            # digest is a new intent and key, so this is not expected; ask anew.
            self._approval_attempt += 1
            self._supersede_count += 1
            self._grant_refresh = True
            if self._supersede_count > MAX_GRANT_SUPERSEDES:
                return DevLoopResult(
                    investigate=investigate_result, implement=None, human_input=human_input,
                    ended="approval superseded too many times",
                )
            return None
        self._approval_slug = slug
        self._requested_ref = requested.approval_ref
        self._approval_digest = requested.content_digest
        self._approval_commit = requested.content_commit
        if self._supersede_note is not None:
            old_ref, old_digest, new_digest, _ = self._supersede_note
            self._supersede_note = None
            parts = parse_issue_url(issue.issue_url)
            body = (
                f"Approval grant `{old_ref}` was superseded because the proposal was rewritten. "
                f"It was bound to digest `{old_digest}`; the current digest is `{new_digest}`. "
                f"Please decide the fresh grant `{requested.approval_ref}`."
            )
            try:
                await workflow.execute_activity(
                    post_issue_comment,
                    args=[f"{parts.owner}/{parts.repo}", int(parts.number), body],
                    start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            except ActivityError:
                workflow.logger.warning("GRANT_SUPERSEDED comment on %s failed", issue.issue_url)
        if requested.state == APPROVAL_APPROVED and requested.approval_ref:
            # Found already decided (a new run of this loop re-finding the
            # grant a human approved for an earlier run): signals are per
            # run, so this run would otherwise never learn it. `approved`
            # means exactly that a human decided; nothing else is adopted.
            self._approval_ref = requested.approval_ref
            self._approved = True
        elif requested.approval_ref and requested.approval_ref in self._signalled_refs:
            # The decision's signal overtook the request's answer.
            self._approval_ref = requested.approval_ref
            self._approved = True
        elif (
            requested.state == APPROVAL_PENDING
            and requested.approval_ref not in self._notified_refs
            and workflow.patched(DECIDE_NOTIFY_PATCH)
        ):
            # Only a grant that waits is announced. `ok`, the ref and
            # supersedes are checked above; the state is checked here too
            # rather than inferred from `ok` (agy P2 on #1054).
            await self._notify_decision(issue, target_repo, slug, requested)
        return None

    async def _notify_decision(
        self, issue: IssueRef, target_repo: str, slug: str, requested: ApprovalRequestResult
    ) -> None:
        """Send the decide link for a grant that is still pending (#964).
        Recorded as notified before the send, so a replay or a later park of
        the same grant never sends twice from this run; a superseded grant
        has a new ref and is notified anew. A failed or refused send is only
        logged: it is a missed notification, never a decision."""
        self._notified_refs = [*self._notified_refs, requested.approval_ref][-_MAX_NOTIFIED_REFS:]
        try:
            result: DecideNotifyResult = await workflow.execute_activity(
                notify_devloop_decision,
                DecideNotifyInput(
                    workflow_id=workflow.info().workflow_id,
                    approval_ref=requested.approval_ref,
                    context_digest=requested.context_digest,
                    content_digest=requested.content_digest,
                    target=f"{target_repo}/{slug}",
                    issue_url=issue.issue_url,
                ),
                start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                retry_policy=DECIDE_NOTIFY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("DECIDE_NOTIFY for %s failed", requested.approval_ref)
            return
        if result.status != "sent":
            workflow.logger.info("DECIDE_NOTIFY for %s: %s %s", requested.approval_ref, result.status, result.detail)

    async def _supersede_grant_if_stale(self, target_repo: str, slug: str) -> str:
        """Prove the pending grant still describes the current proposal
        bytes (#701). Returns "fresh", "superseded" (the grant was dropped
        and a fresh one must be asked), "unreadable" (the digest could not
        be read: the grant must not be presented, retry later) or "capped"
        (too many supersedes: the loop ends). An unreadable digest is never
        a match."""
        if not (self._requested_ref and self._approval_digest):
            return "fresh"
        attempt = self._approval_attempt
        old_ref = self._approval_ref or self._requested_ref
        try:
            checked: GrantFreshnessResult = await workflow.execute_activity(
                check_grant_freshness,
                GrantFreshnessInput(service=target_repo, slug=slug, bound_digest=self._approval_digest),
                start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                retry_policy=FAST_ACTIVITY_RETRY_POLICY,
            )
        except ActivityError:
            return "unreadable"
        if attempt != self._approval_attempt:
            # A transition already cleared this grant while the read ran.
            return "superseded"
        if checked.fresh:
            return "fresh"
        workflow.logger.warning(
            "GRANT_SUPERSEDED aar=%s we=%s target=%s/%s old_digest=%s old_commit=%s "
            "new_digest=%s new_commit=%s reason=%s",
            old_ref, self._canonical_execution_id(), target_repo, slug,
            self._approval_digest, self._approval_commit,
            checked.current_digest, checked.current_commit, SUPERSEDE_REASON,
        )
        self._supersede_note = (old_ref, self._approval_digest, checked.current_digest, checked.current_commit)
        self._superseded_refs = [*self._superseded_refs, old_ref][-_MAX_SUPERSEDED_REFS:]
        self._approved = False
        self._approver = None
        self._approval_ref = ""
        self._requested_ref = ""
        self._signalled_refs = []
        self._approval_digest = ""
        self._approval_commit = ""
        self._approval_attempt += 1
        self._supersede_count += 1
        self._grant_refresh = True
        if self._supersede_count > MAX_GRANT_SUPERSEDES:
            return "capped"
        return "superseded"

    @workflow.update(name=REFRESH_APPROVAL_UPDATE)
    async def refresh_approval(self, payload: RawValue) -> RefreshOutcome:
        """Run the grant-freshness check of a parked canonical loop now (#1154).

        Carries no authority and decides nothing: the park re-reads the
        proposal digest through the existing `check_grant_freshness` and, on a
        change, takes the existing supersede and re-request path. The handler
        only records the request and waits for the park to answer it; the park
        always does, at the latest when it ends, so the wait needs no timer.
        The validator has refused everything that cannot apply, without a
        history event. The argument is a `RefreshRequest`, taken raw so the
        validator can bound its encoded size."""
        workflow.patched(GRANT_REFRESH_PATCH)
        request = _decode_refresh_request(payload)
        info = workflow.current_update_info()
        refresh_id = info.id if info is not None else ""
        pending = _PendingRefresh(
            refresh_id=refresh_id,
            requested_by=request.requested_by,
            old_ref=self._requested_ref,
            attempt=self._approval_attempt,
        )
        self._refresh_count += 1
        self._last_refresh_at = workflow.now()
        self._refresh_pending = pending
        workflow.logger.info(
            "GRANT_REFRESH_ACCEPTED refresh_id=%s requested_by=%s we=%s aar=%s reason=%s",
            _CONTROL_CHARS.sub("", refresh_id),
            _CONTROL_CHARS.sub("", request.requested_by),
            self._canonical_execution_id(),
            self._requested_ref,
            _CONTROL_CHARS.sub("", request.reason),
        )
        await workflow.wait_condition(lambda: pending.result is not None)
        if pending.result is None:  # unreachable: the wait ends only on a result
            raise ApplicationError("refresh ended without an answer", non_retryable=True)
        return pending.result

    @refresh_approval.validator
    def _validate_refresh(self, payload: RawValue) -> None:
        """Refuse a refresh that cannot apply. Read-only, in this order; a
        rejected Update writes no history event, so a flood of refused
        requests costs nothing."""

        def refuse(reason: str, detail: str = "") -> ApplicationError:
            return ApplicationError(
                f"refresh_approval refused: {reason}" + (f" ({detail})" if detail else ""),
                reason,
                type=REFRESH_NOT_APPLICABLE_ERROR_TYPE,
                non_retryable=True,
            )

        if not _REFRESH_ENABLED:
            raise refuse(REFRESH_REASON_DISABLED)
        info = workflow.current_update_info()
        if info is not None and len(info.id) > _MAX_UPDATE_ID:
            raise refuse(REFRESH_REASON_INVALID)
        if payload.payload.ByteSize() > _MAX_REFRESH_PAYLOAD:
            raise refuse(REFRESH_REASON_INVALID)
        try:
            request = _decode_refresh_request(payload)
            oversized = len(request.requested_by) > _MAX_REQUESTED_BY or len(request.reason) > _MAX_REASON
        except Exception as exc:
            raise refuse(REFRESH_REASON_INVALID) from exc
        if oversized:
            raise refuse(REFRESH_REASON_INVALID)
        if self._abandoned:
            raise refuse(REFRESH_REASON_ABANDONED)
        if not (self._canonical and self._grant_freshness):
            raise refuse(REFRESH_REASON_NO_FRESHNESS)
        if not self._refresh_park:
            raise refuse(REFRESH_REASON_NOT_PARKED)
        if self._refresh_pending is not None:
            raise refuse(REFRESH_REASON_IN_FLIGHT)
        if self._is_approved():
            raise refuse(REFRESH_REASON_DECIDED)
        if not (self._requested_ref and self._approval_digest and self._approval_slug):
            raise refuse(REFRESH_REASON_NO_GRANT)
        if self._refresh_count >= REFRESH_MAX_PER_RUN:
            raise refuse(REFRESH_REASON_BUDGET)
        if self._supersede_count >= MAX_GRANT_SUPERSEDES - REFRESH_SUPERSEDE_RESERVE:
            raise refuse(REFRESH_REASON_SUPERSEDE_BUDGET)
        if self._last_refresh_at is not None and workflow.now() - self._last_refresh_at < REFRESH_MIN_SPACING:
            last = self._refresh_results[-1].outcome if self._refresh_results else "none"
            raise refuse(REFRESH_REASON_RATE_LIMITED, f"last outcome {last}")

    @workflow.query
    def approval_refresh_state(self) -> tuple[RefreshOutcome, ...]:
        """The last `_MAX_REFRESH_OUTCOMES` refresh outcomes of this run."""
        return tuple(self._refresh_results)

    def _refresh_accepted(self) -> bool:
        """A refresh waits for the park to process it (the wake predicate term)."""
        return self._refresh_pending is not None and self._refresh_pending.state == "accepted"

    def _resolve_refresh(
        self, outcome: str, reason: str = "", *, new_ref: str = "", current_digest: str | None = None
    ) -> None:
        """Answer the pending refresh and clear it."""
        pending = self._refresh_pending
        if pending is None:
            return
        result = RefreshOutcome(
            refresh_id=pending.refresh_id,
            outcome=outcome,
            reason=reason,
            old_ref=pending.old_ref if outcome == REFRESH_SUPERSEDED else "",
            new_ref=new_ref,
            bound_digest=pending.bound_digest,
            current_digest=pending.current_digest if current_digest is None else current_digest,
            checked_at=pending.checked_at,
        )
        pending.result = result
        self._refresh_results = [*self._refresh_results, result][-_MAX_REFRESH_OUTCOMES:]
        self._refresh_pending = None
        # Every resolved refresh, once: `workflow.logger` is silent on replay.
        workflow.logger.info(
            "GRANT_REFRESH requested_by=%s refresh_id=%s outcome=%s outcome_reason=%s",
            _CONTROL_CHARS.sub("", pending.requested_by),
            _CONTROL_CHARS.sub("", pending.refresh_id),
            outcome,
            reason,
        )

    def _settle_held_refresh(self, *, loop_ended: bool) -> None:
        """A held refresh is answered once the fresh grant has been asked, with
        its ref; if that request ended the loop, with an empty ref. A request
        whose answer was not adopted (a transition replaced the attempt again)
        leaves it held for the next one."""
        pending = self._refresh_pending
        if pending is None or pending.state != "held":
            return
        if not (loop_ended or self._requested_ref):
            return
        self._resolve_refresh(
            REFRESH_SUPERSEDED, pending.held_reason, new_ref="" if loop_ended else self._requested_ref
        )

    def _end_refresh_park(self) -> None:
        """A park that served refreshes ended: answer any still pending, so
        no Update handler is left running when the workflow completes."""
        self._refresh_park = False
        if self._refresh_pending is None:
            return
        if self._abandoned:
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_ABANDONED)
        elif self._is_approved():
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_DECIDED)
        else:
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_PARK_ENDED)

    async def _run_pending_refresh(self, target_repo: str) -> str:
        """Process the accepted refresh from the park (#1154). Returns
        "capped" when the check ended the loop, else "". Never decides: it
        reuses `_supersede_grant_if_stale`, and a changed digest only leaves
        the refresh `held` until the caller has asked the fresh grant."""
        pending = self._refresh_pending
        if pending is None or pending.state != "accepted":
            return ""
        if self._abandoned:
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_ABANDONED)
            return ""
        if self._is_approved():
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_DECIDED)
            return ""
        if pending.attempt != self._approval_attempt:
            # The hourly tick or a transition replaced the grant meanwhile.
            if not self._grant_refresh and self._requested_ref:
                self._resolve_refresh(
                    REFRESH_SUPERSEDED, REFRESH_REASON_GRANT_REPLACED, new_ref=self._requested_ref
                )
            else:
                pending.state = "held"
                pending.held_reason = REFRESH_REASON_GRANT_REPLACED
            return ""
        pending.bound_digest = self._approval_digest
        supersedes = self._supersede_count
        note_before = self._supersede_note
        outcome = await self._supersede_grant_if_stale(target_repo, self._approval_slug)
        if self._refresh_pending is not pending:
            return "capped" if outcome == "capped" else ""
        pending.checked_at = workflow.now().isoformat()
        if self._abandoned and outcome != "capped":
            # An operator ended the loop while the digest was read: that wins.
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_ABANDONED)
            return ""
        if outcome == "fresh":
            self._resolve_refresh(REFRESH_UNCHANGED, current_digest=pending.bound_digest)
        elif outcome == "unreadable":
            self._resolve_refresh(REFRESH_UNKNOWN, current_digest="")
        elif outcome == "capped":
            self._resolve_refresh(REFRESH_NOT_APPLICABLE, REFRESH_REASON_PARK_ENDED)
            return "capped"
        else:
            # "superseded": by this check, or by a transition while it read.
            note = self._supersede_note
            if self._supersede_count > supersedes and note is not None and note is not note_before:
                pending.current_digest = note[2]
                pending.held_reason = ""
            else:
                pending.held_reason = REFRESH_REASON_GRANT_REPLACED
            pending.state = "held"
        return ""

    async def _ensure_fresh_grant(
        self,
        issue: IssueRef,
        target_repo: str,
        slug: str,
        investigate_result: WorkflowResult,
        human_input: HumanInputOutcome | None,
    ) -> DevLoopResult | None:
        """Decision-time gate (#701): returns None only when the approved
        grant is bound to the current proposal digest. A stale grant is
        superseded and re-asked; an unreadable digest keeps the loop here
        (bounded by one CANONICAL_APPROVAL_WAIT) rather than presenting it."""
        deadline = workflow.now() + CANONICAL_APPROVAL_WAIT

        def ended(reason: str) -> DevLoopResult:
            return DevLoopResult(
                investigate=investigate_result, implement=None, human_input=human_input, ended=reason
            )

        while True:
            # A cleared grant (a resume landed while the digest was
            # unreadable) is missing, not fresh: ask again.
            # A stale-true `_grant_refresh` beside a decided grant is not
            # missing: test the state, not the hint.
            missing = not self._is_approved(needs_grant=True) and (
                self._grant_refresh or not self._requested_ref
            )
            outcome = "superseded" if missing else await self._supersede_grant_if_stale(target_repo, slug)
            if outcome == "fresh":
                return None
            if outcome == "capped":
                return ended("approval superseded too many times")
            if outcome == "superseded":
                result = await self._await_canonical_reapproval(
                    issue, target_repo, investigate_result, human_input=human_input
                )
                if result is not None:
                    return result
                continue
            if workflow.now() >= deadline:
                return ended("approval freshness unreadable")
            try:
                await workflow.wait_condition(
                    lambda: self._abandoned or (self._grant_refresh and not self._is_approved(needs_grant=True)),
                    timeout=GRANT_FRESHNESS_INTERVAL,
                )
            except TimeoutError:
                pass
            if self._abandoned:
                return ended(f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}")

    async def _delegated_approve(self, target_repo: str, slug: str) -> tuple[WorkflowResult | None, str]:
        """Flip the proposal through mctl-api's delegated operation, under the
        signalled grant. Returns (result, "") or (None, why the loop ends)."""
        if slug != self._approval_slug:
            self._approve_refusal_code = "stale-slug"
            return None, "approve flip refused: the proposal changed since the approval was requested"
        if not self._approval_ref:
            self._approve_refusal_code = "missing-grant"
            return None, "approve flip refused: no approval grant was signalled"
        try:
            delegated: DelegatedApproveResult = await workflow.execute_activity(
                submit_delegated_approve,
                DelegatedApproveInput(
                    execution_id=self._canonical_execution_id(),
                    approval_ref=self._approval_ref,
                    service=target_repo,
                    slug=slug,
                ),
                task_queue=EXECUTION_TASK_QUEUE,
                start_to_close_timeout=APPROVE_STEP_TIMEOUT,
                heartbeat_timeout=SDK_STEP_HEARTBEAT_TIMEOUT,
                retry_policy=DELEGATED_APPROVE_RETRY_POLICY,
            )
        except ActivityError as exc:
            self._approve_refusal_code = ""
            return None, f"approve flip unavailable: {type(exc.cause).__name__ if exc.cause else 'unknown'}"
        if delegated.refusal or delegated.result is None:
            self._approve_refusal_code = delegated.code or ""
            return None, f"approve flip refused: {delegated.refusal or 'no result'}" + (
                f" ({delegated.code})" if delegated.code else ""
            )
        return delegated.result, ""

    def _approval_ended(
        self,
        kind: str,
        detail: str,
        investigate_result: WorkflowResult,
        approve: WorkflowResult | None,
        human_input: HumanInputOutcome | None,
    ) -> DevLoopResult:
        """A typed terminal approval outcome (#702): the own `we_` ends Failed
        on every exit path, never with the investigator's phase."""
        prefix = APPROVAL_REFUSED_ENDED_PREFIX if kind == "approval_refused" else APPROVAL_FAILED_ENDED_PREFIX
        workflow.logger.warning(
            "APPROVAL_OUTCOME outcome=%s we=%s detail=%s", kind, self._canonical_execution_id(), detail
        )
        self._canonical_end_phase = "Failed"
        return DevLoopResult(
            investigate=investigate_result,
            implement=None,
            approve=approve,
            human_input=human_input,
            ended=prefix + detail,
            outcome=kind,
        )

    def _canonical_execution_id(self) -> str:
        """This canonical loop's own `we_`, pinned when it was opened or
        bound. A resume or a delivery records other executions after it; the
        grant, the run token and the flip must all name this one."""
        return self._canonical_execution

    def _is_approved(self, *, needs_grant: bool = True) -> bool:
        """Has this loop been approved? A canonical loop's approval is the
        signalled `aar_` and nothing else: a legacy `{"approver"}` signal, or a
        bare one, never counts, so the park keeps waiting for the grant.
        `needs_grant=False` is the gate AFTER the flip, where the grant is
        already spent and only a resume's re-approval is being re-asked."""
        if not self._approved:
            return False
        return not (self._canonical and needs_grant) or bool(self._approval_ref)

    async def _await_reapproval(
        self,
        investigate_result: WorkflowResult,
        *,
        approve: WorkflowResult | None = None,
        human_input: HumanInputOutcome | None = None,
        needs_grant: bool = False,
        wait: timedelta | None = None,
        refreshable: bool = False,
    ) -> DevLoopResult | None:
        """Park until a resume-cleared approval is re-granted — releasable
        and bounded, per #420's rule for every approval park in this
        workflow. Observes `_abandoned` and expires at APPROVAL_WAIT_DEADLINE
        so a resumed-but-never-re-approved loop never needs a Temporal
        `terminate` (which would skip _watch_pr's `finally` and leak the
        lifecycle-ownership row). Returns the terminal DevLoopResult to
        return, or None to proceed. No issue-state polling here: unlike the
        original pre-slug park, a closed source issue is caught by the
        stale-issue gate that already ran, and the flip/implement below are
        guarded by their own checks."""
        try:
            await workflow.wait_condition(
                lambda: (
                    self._is_approved(needs_grant=needs_grant)
                    or self._abandoned
                    or (self._canonical and needs_grant and self._grant_refresh)
                    or (refreshable and self._refresh_accepted())
                ),
                # A canonical grant is decidable for at most its TTL.
                timeout=wait
                or (CANONICAL_APPROVAL_WAIT if (self._canonical and needs_grant) else APPROVAL_WAIT_DEADLINE),
            )
        except TimeoutError:
            # A signal landing while the timeout fired must not be
            # discarded — same late-signal rule as the original park.
            if not (
                self._is_approved(needs_grant=needs_grant)
                or self._abandoned
                or (self._canonical and needs_grant and self._grant_refresh)
                or (refreshable and self._refresh_accepted())
            ):
                return DevLoopResult(
                    investigate=investigate_result,
                    implement=None,
                    approve=approve,
                    human_input=human_input,
                    ended="re-approval wait expired",
                )
        if self._abandoned:
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                approve=approve,
                human_input=human_input,
                ended=f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}",
            )
        return None

    async def _await_canonical_reapproval(
        self,
        issue: IssueRef,
        target_repo: str,
        investigate_result: WorkflowResult,
        *,
        approve: WorkflowResult | None = None,
        human_input: HumanInputOutcome | None = None,
        after_flip: bool = False,
    ) -> DevLoopResult | None:
        """The re-approval park, serving an on-demand refresh (#1154) before
        the flip: after it the grant is spent and there is nothing to
        refresh. Every exit answers a refresh still pending."""
        if after_flip or not self._grant_freshness:
            return await self._await_canonical_reapproval_loop(
                issue, target_repo, investigate_result,
                approve=approve, human_input=human_input, after_flip=after_flip,
            )
        self._refresh_park = True
        try:
            return await self._await_canonical_reapproval_loop(
                issue, target_repo, investigate_result,
                approve=approve, human_input=human_input, after_flip=after_flip,
            )
        finally:
            self._end_refresh_park()

    async def _await_canonical_reapproval_loop(
        self,
        issue: IssueRef,
        target_repo: str,
        investigate_result: WorkflowResult,
        *,
        approve: WorkflowResult | None = None,
        human_input: HumanInputOutcome | None = None,
        after_flip: bool = False,
    ) -> DevLoopResult | None:
        """The canonical re-approval park (#636): ask for a fresh grant
        whenever a transition cleared the decision, and wait for a decision
        on exactly that grant. A transition can land while parked (claude P2
        on #651), so the ask is repeated after every wake it caused, not
        only before the first. The whole park is bounded by one
        CANONICAL_APPROVAL_WAIT from its start, however many transitions
        land in it (#420).

        Before the flip the grant is asked on this loop's own `we_`; after it
        that `we_` has ended and its grant is spent, so it is asked on the
        execution the LATEST transition opened (claude P2 on #651: not any
        execution but the own one, which an earlier resume's also is)."""
        deadline = workflow.now() + CANONICAL_APPROVAL_WAIT

        def ended(reason: str) -> DevLoopResult:
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                approve=approve,
                human_input=human_input,
                ended=reason,
            )

        def opened() -> bool:
            return len(self._executions) > self._transition_mark

        ticked = False
        # #1154: after a wake caused only by a refresh the tick time stays.
        next_tick_at: datetime | None = None
        refresh_wake = False
        while True:
            if self._abandoned:
                return ended(f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}")
            remaining = deadline - workflow.now()
            if remaining <= timedelta(0) and not self._is_approved(needs_grant=True):
                return ended("re-approval wait expired")
            if not self._is_approved(needs_grant=True) and not (ticked and not self._grant_refresh):
                if after_flip:
                    # The resume's `we_` is bound at its fulfil, after the
                    # transition; a grant asked before that would be asked
                    # on an ended one, and refused.
                    try:
                        await workflow.wait_condition(lambda: self._abandoned or opened(), timeout=remaining)
                    except TimeoutError:
                        pass
                    if self._abandoned:
                        return ended(f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}")
                    if not opened():
                        return ended("re-approval wait expired")
                self._grant_refresh = False
                self._transition_during_refresh = None  # this request answers it
                refused = await self._request_canonical_approval(
                    issue, target_repo, investigate_result, human_input,
                    execution_id=self._executions[-1].execution_id if after_flip else "",
                )
                self._settle_held_refresh(loop_ended=refused is not None)
                if refused is not None:
                    return dataclasses.replace(refused, approve=approve)
            ticked = False
            tick = bool(self._grant_freshness and self._approval_slug and not after_flip)
            if refresh_wake and next_tick_at is not None:
                # Never sleep past the deadline because of a refresh; the 1 s
                # floor is the one today's wait already has.
                wait = max(min(next_tick_at, deadline) - workflow.now(), timedelta(seconds=1))
            else:
                wait = max(deadline - workflow.now(), timedelta(seconds=1))
                if tick:
                    wait = min(wait, GRANT_FRESHNESS_INTERVAL)
                next_tick_at = workflow.now() + wait
            refresh_wake = False
            result = await self._await_reapproval(
                investigate_result, approve=approve, human_input=human_input, needs_grant=True,
                wait=wait, refreshable=tick,
            )
            if tick and result is None and self._refresh_accepted():
                # #1154: the on-demand check. A decision wins over it.
                if await self._run_pending_refresh(target_repo) == "capped":
                    return ended("approval superseded too many times")
                if self._is_approved(needs_grant=True):
                    return None
                ticked = True
                # A transition that landed while the refresh was pending
                # restarts the tick, as it would have without the refresh.
                delayed, self._transition_during_refresh = self._transition_during_refresh, None
                refresh_wake = delayed is None
                continue
            if (
                tick
                and result is not None
                and result.ended == "re-approval wait expired"
                and workflow.now() < deadline
                and not self._is_approved(needs_grant=True)
            ):
                # #701: re-check the pending grant's digest at a bounded
                # interval, as the main approval park does.
                ticked = True
                if await self._supersede_grant_if_stale(target_repo, self._approval_slug) == "capped":
                    return ended("approval superseded too many times")
                continue
            if result is not None or self._is_approved(needs_grant=True):
                return result

    @workflow.signal
    def resume(self, *args: object) -> None:
        """Pick up this work item's task from a possibly different surface
        or actor (mctlhq/mctl-agents#267, ADR 011).

        Parses defensively and never raises, exactly like `approve` above.
        Expected payload: a single dict with `work_item_id`, `execution_id`,
        `surface` and `actor_kind` (plus optional `actor_id`). Anything
        else — no args, a non-dict arg, a dict missing `work_item_id` or
        `execution_id` — is silently ignored: a signal handler that raised
        on a malformed payload would fail the workflow task, and a resume is
        exactly the kind of externally-triggered input that must never do
        that (the same reasoning `approve`'s docstring gives). A payload
        that parses but omits `surface` or `actor_kind` is REJECTED with
        `reason="surface-or-actor-missing"` rather than ignored: without
        provenance the approval semantics below cannot be evaluated, and
        accepting it would let the new execution silently inherit the
        previous actor's approval.

        Idempotent, never forking: a duplicate `execution_id` (the common
        case, since `execution_id_for` is deterministic) is a no-op; a
        DIFFERENT `execution_id` arriving while one accepted resume is still
        awaiting fresh approval, or while a delivered execution request is
        still open, is rejected with `reason="resume-already-pending"`; a
        `work_item_id` that disagrees with the one already bound is rejected
        with `reason="work-item-mismatch"`.
        Every rejection is recorded, never merely dropped, so `work_context`
        can surface it.

        An ACCEPTED resume that changes the surface or the actor clears
        `_approved`/`_approver`, so both of `run`'s `await
        workflow.wait_condition(lambda: self._approved)` calls — the
        original gate before the slug/approve-flip/implementer-release
        chain, and the second one immediately before the implement CWFT is
        submitted — re-arm, and approval is re-evaluated by the current
        actor. A same-surface, same-actor resume (e.g. a retry from the
        same place) never touches approval at all: that would be
        re-litigating a decision nobody changed. "Same" requires a recorded
        baseline: on a loop whose own launch carried no surface/actor (every
        production start today), the first accepted resume always counts as
        a transition — an unprovable "same" fails closed.
        """
        payload: dict[str, object] | None = None
        for arg in args:
            if isinstance(arg, dict):
                payload = arg
                break
        if payload is None:
            return
        # (rejections are deduplicated on (execution_id, reason) by
        # _reject_resume: a surface callback re-delivering the same bad
        # payload for days must not grow workflow state without bound)

        work_item_id = payload.get("work_item_id")
        execution_id = payload.get("execution_id")
        if not isinstance(work_item_id, str) or not work_item_id:
            return
        if not isinstance(execution_id, str) or not execution_id:
            return

        if self._work_item_id and work_item_id != self._work_item_id:
            self._reject_resume(execution_id, work_item_id, "work-item-mismatch")
            return

        if execution_id in self._seen_execution_ids:
            return  # idempotent no-op — the same execution resuming again

        # An open delivery (`accept_execution_request`) is a pending resume
        # too, as its validator says: never two at once, whichever way each
        # arrived. `_open_deliveries` is non-empty only in a history that took
        # a delivery, so no history recorded before it changes.
        if self._resume_pending or self._open_deliveries:
            self._reject_resume(execution_id, work_item_id, "resume-already-pending")
            return

        # Rejected and recorded, never merely dropped (see _resume_provenance).
        surface, actor, refusal = self._resume_provenance(
            payload.get("surface"), payload.get("actor_kind"), payload.get("actor_id")
        )
        if refusal:
            self._reject_resume(execution_id, work_item_id, refusal)
            return

        self._work_item_id = self._work_item_id or work_item_id
        self._seen_execution_ids.add(execution_id)
        surface_transition = self._take_resume_provenance(surface, actor)
        self._executions.append(
            ExecutionRef(
                execution_id=execution_id,
                sequence=len(self._executions) + 1,
                surface=surface,
                actor=actor,
                surface_transition=surface_transition,
            )
        )

    @workflow.update(name=ACCEPT_EXECUTION_REQUEST_UPDATE)
    def accept_execution_request(self, delivery: ResumeDelivery) -> str:
        """Accept a `resume` execution request onto this live loop
        (mctlhq/mctl-agents#461, ADR 011 §8).

        The dispatcher sends it with `update_id = the request id` BEFORE it
        fulfils the request. Once accepted, the Update is in this loop's
        history: that is the durable "accepted, not yet bound" record, so no
        crash of the dispatcher can lose the request. The handler is
        synchronous: it records the request and starts `_deliver`, which
        binds the `we_` once the fulfil has minted it and ends that
        execution. It must not wait for the bind itself: the dispatcher
        fulfils only after this Update has answered.

        Idempotent at two levels: Temporal answers a repeated update id in
        the same run from its own registry without calling this handler, and
        `_accepted_request_ids` (carried across continue-as-new, where that
        registry is fresh) makes a repeated request id a no-op here.

        The rules are the `resume` signal's (see `_validate_execution_request`),
        and so is the approval semantics: a surface or actor transition
        clears the approval AT ACCEPTANCE, so from the moment this loop says
        yes to another actor's resume it cannot proceed on the previous
        actor's approval. A resume never inherits an approval."""
        rid = delivery.execution_request_id
        if rid in self._accepted_request_ids:
            return DELIVERY_ACCEPTED
        if rid == self._start_request_id:
            # The request this run was started for (Update-with-Start): `run`
            # binds and runs it on the dispatched path; nothing to deliver.
            # Its provenance is recorded only for the investigate submission
            # (#573/#904), and only when it passes the same closed
            # vocabularies a resume must: anything else stays unknown.
            # No command is scheduled, so replay is unaffected.
            surface, actor, refusal = self._resume_provenance(
                delivery.surface, delivery.actor_kind, delivery.actor_id
            )
            if not refusal:
                self._start_surface, self._start_actor = surface, actor
            self._accepted_request_ids.add(rid)
            return DELIVERY_ACCEPTED
        surface, actor, _ = self._resume_provenance(delivery.surface, delivery.actor_kind, delivery.actor_id)
        self._accepted_request_ids.add(rid)
        self._work_item_id = self._work_item_id or delivery.work_item_id
        opened = OpenDelivery(
            delivery=delivery,
            surface_transition=self._take_resume_provenance(surface, actor),
            accepted_after_gates=self._gates_passed and self._deferred_resume_contract,
        )
        self._open_deliveries[rid] = opened
        self._start_delivery(opened)
        return DELIVERY_ACCEPTED

    @accept_execution_request.validator
    def _validate_execution_request(self, delivery: ResumeDelivery) -> None:
        """Refuse before anything is recorded (a rejected Update writes no
        history event), so the dispatcher can reject the request before a
        `we_` is minted for a resume this loop would not take.

        Two kinds of no, as `ApplicationError` types the dispatcher reads:
        `ResumeDeferred` while this loop cannot decide yet or is ending (the
        request stays claimed; a later claim delivers it, or finds the loop
        closed and starts a continuation), and `ResumeRefused` with the
        `resume` signal's own reasons, which reject it."""
        rid, wid = delivery.execution_request_id, delivery.work_item_id

        def refuse(error_type: str, reason: str) -> ApplicationError:
            return ApplicationError(
                f"execution request {rid}: {reason}", reason, type=error_type, non_retryable=True
            )

        if not isinstance(rid, str) or not rid.startswith("xr_") or not isinstance(wid, str) or not wid:
            raise refuse(RESUME_REFUSED_ERROR_TYPE, "malformed-delivery")
        if delivery.kind not in DELIVERY_KINDS:
            raise refuse(RESUME_REFUSED_ERROR_TYPE, "malformed-delivery")
        if rid in self._accepted_request_ids:
            return
        if rid == self._start_request_id:
            # This run was started for this request (#461 option A), so it is
            # this run's to take whatever its kind, and before `run` has its
            # state: that is exactly when Update-with-Start delivers it. Its
            # work item was part of the same start input; a delivery naming
            # another fails closed.
            if wid != self._start_work_item_id:
                raise refuse(RESUME_REFUSED_ERROR_TYPE, "work-item-mismatch")
            return
        if delivery.kind == DELIVERY_KIND_START:
            # A `start` for an issue whose DevLoop already runs (the intake
            # poller's, or another request's): the loop is the one arbiter,
            # so a start is never "delivered" to a loop it did not start.
            raise refuse(LOOP_ACTIVE_ERROR_TYPE, "loop-active")
        # Before `run` has its state (the activation that starts this run, or
        # the continue-as-new gap before the rehydration), every guard below
        # would be vacuous: an empty binding accepts a foreign item, an empty
        # set accepts a request the previous run already took.
        if not self._initialized:
            raise refuse(RESUME_DEFERRED_ERROR_TYPE, "loop-not-ready")
        if self._exiting or self._hopping or self._abandoned:
            raise refuse(RESUME_DEFERRED_ERROR_TYPE, "loop-ending")
        if self._work_item_id and wid != self._work_item_id:
            raise refuse(RESUME_REFUSED_ERROR_TYPE, "work-item-mismatch")
        if self._open_deliveries or self._resume_pending:
            raise refuse(RESUME_REFUSED_ERROR_TYPE, "resume-already-pending")
        _, _, refusal = self._resume_provenance(delivery.surface, delivery.actor_kind, delivery.actor_id)
        if refusal:
            raise refuse(RESUME_REFUSED_ERROR_TYPE, refusal)
        if self._gates_passed:
            # One ordered list, first match wins (mctlhq/mctl-agents#996).
            pr = self._last_pr
            st = self._implement_state
            if pr is not None and pr.merged:
                raise refuse(RESUME_REFUSED_ERROR_TYPE, "work_merged")
            if not self._deferred_resume_contract:
                raise refuse(RESUME_DEFERRED_ERROR_TYPE, "legacy-loop")
            if st.stage == "implementer" and st.outcome is None:
                raise refuse(RESUME_DEFERRED_ERROR_TYPE, "implement-running")
            if delivery.intent_id is None:
                raise refuse(RESUME_REFUSED_ERROR_TYPE, "no_actionable_intent")
            if (st.outcome not in (None, "success")) or (pr is not None and pr.state == "CLOSED"):
                raise refuse(RESUME_DEFERRED_ERROR_TYPE, "recovery-not-ready")
            raise refuse(RESUME_DEFERRED_ERROR_TYPE, "feedback-not-ready")

    def _start_delivery(self, opened: OpenDelivery) -> None:
        rid = opened.delivery.execution_request_id
        self._delivery_tasks[rid] = asyncio.create_task(self._deliver(opened))

    async def _deliver(self, opened: OpenDelivery) -> None:
        """Bind an accepted delivery's `we_`, advance it through `Running`,
        and end it (mctlhq/mctl-agents#461).

        The execution is the resumed run of this loop up to its next
        approval decision: `Succeeded` once the (re-armed) approval is
        granted, or at once when no approval gate is left ahead (the
        implement step was already submitted); `Failed` when the loop is
        abandoned or ends any other way first (`_settle_deliveries`). A
        terminal phase on every exit: while it is non-terminal mctl-api
        refuses every other request for the item.

        The wait for the fulfil never gives up while this loop runs: a
        re-sent Update is answered from Temporal's registry, not by this
        loop, so a later claim of the request would fulfil it for this loop
        whatever this loop had decided. It polls in FULFILMENT_WAIT chunks
        until the request is fulfilled (bind) or rejected (drop), and stops
        only when the run hops (the delivery is carried) or ends (one last
        DELIVERY_EXIT_GRACE poll)."""
        delivery = opened.delivery
        rid = delivery.execution_request_id
        if not workflow.patched(EXECUTION_REQUEST_RESUME_PATCH):
            # Only a history that took a delivery before this path existed
            # could answer False, and none can: the Update is new with it.
            self._end_delivery(opened, "unsupported")
            return
        engine_ref = request_engine_ref(workflow.info().workflow_id, rid)
        if opened.pending_phase:
            # Decided by an earlier attempt (maybe an earlier run) whose
            # advance did not land: land it, nothing else.
            await self._land_delivery(opened, opened.pending_phase, opened.pending_refusal, engine_ref)
            return
        bind = BindInput(
            work_item_id=delivery.work_item_id,
            execution_request_id=rid,
            engine_ref=engine_ref,
            issue_url=self._issue_url,
        )
        bound: BoundExecution | None = None
        while bound is None:
            if self._hopping:
                return  # still open: carried across the hop, bound by the next run
            if self._exiting:
                bound = await self._poll_delivery_bind(bind, DELIVERY_EXIT_GRACE, interruptible=False)
                if bound is None:
                    self._end_delivery(opened, "request-not-fulfilled")
                    return
                break
            bound = await self._poll_delivery_bind(bind, FULFILMENT_WAIT, interruptible=True)
        if not bound.bound:
            if bound.stranded:
                # The fulfil minted an execution under this delivery's engine
                # ref, but the loop must not run it (the item is about another
                # issue, or its advance to Running was refused). End it: while
                # it is non-terminal mctl-api refuses every other request for
                # the item, and the dispatcher's reconciliation never touches
                # the execution of a loop that is still RUNNING.
                await self._land_delivery(opened, "Failed", bound.outcome, engine_ref)
                return
            # Otherwise rejected by the platform, or fulfilled for another
            # loop (a re-claim that delivered elsewhere): nothing of ours.
            self._end_delivery(opened, bound.outcome)
            return
        if bound.execution_id not in self._seen_execution_ids:  # (re-bound after a hop: already recorded)
            self._seen_execution_ids.add(bound.execution_id)
            self._executions.append(
                ExecutionRef(
                    execution_id=bound.execution_id,
                    sequence=bound.sequence,
                    temporal_workflow_id=engine_ref,
                    surface=SurfaceRef(kind=delivery.surface),
                    actor=ActorRef(kind=delivery.actor_kind, actor_id=delivery.actor_id),
                    surface_transition=opened.surface_transition,
                )
            )
        if opened.accepted_after_gates:
            # Defence in depth (M1): the validator defers a post-gates
            # resume, so this is unreachable; if reached, fail closed
            # rather than land a false `Succeeded`.
            await self._land_delivery(opened, "Failed", "feedback-not-ready", engine_ref)
            return
        if self._reconcile_required:
            await self._land_delivery(opened, "Failed", MERGE_WATCH_RECONCILE_REFUSAL, engine_ref)
            return
        # A canonical loop's decision is a grant (#636): a bare or legacy
        # `approver` signal decides no delivery either.
        await workflow.wait_condition(
            lambda: self._abandoned or self._exiting or self._hopping
            or ((self._is_approved() or self._gates_passed) and not self._watch_unrecorded)
        )
        if self._reconcile_required:
            # wait_condition suspends even when already true: a flag set in the
            # activation that resolves the wait is seen only here.
            await self._land_delivery(opened, "Failed", MERGE_WATCH_RECONCILE_REFUSAL, engine_ref)
            return
        decided = (
            (self._is_approved() or self._gates_passed) and not self._abandoned and not self._watch_unrecorded
        )
        if self._hopping and not decided and not self._abandoned:
            return  # still open, undecided: carried across the hop, re-bound by the next run
        await self._land_delivery(opened, "Succeeded" if decided else "Failed", "", engine_ref)

    async def _land_delivery(self, opened: OpenDelivery, phase: str, refusal: str, engine_ref: str) -> None:
        """Advance a delivery's execution to its terminal `phase`, then close
        the delivery. An advance that does not land (no answer within its
        retry policy) keeps the delivery OPEN with the phase pending: it is
        re-attempted every DELIVERY_ADVANCE_RETRY_INTERVAL while this loop
        runs, carried across a hop (the next run lands it), and given one
        last attempt when the loop ends — after which a closed loop's `#xr_`
        execution is the dispatcher's reconciliation's to end."""
        delivery = opened.delivery
        rid = delivery.execution_request_id
        while True:
            patient = phase == "Succeeded" or bool(refusal)
            policy = DISPATCHED_ADVANCE_RETRY_POLICY if patient and not self._exiting else FAST_ACTIVITY_RETRY_POLICY
            landed = await self._advance_dispatched_execution(
                phase, retry_policy=policy, work_item_id=delivery.work_item_id, engine_ref=engine_ref
            )
            if landed or self._exiting:
                self._end_delivery(opened, refusal)
                return
            opened = dataclasses.replace(opened, pending_phase=phase, pending_refusal=refusal)
            self._open_deliveries[rid] = opened
            if self._hopping:
                return  # carried with its pending phase
            try:
                await workflow.wait_condition(
                    lambda: self._exiting or self._hopping, timeout=DELIVERY_ADVANCE_RETRY_INTERVAL
                )
            except TimeoutError:
                pass
            if self._hopping:
                return

    async def _poll_delivery_bind(
        self, bind: BindInput, wait: timedelta, *, interruptible: bool
    ) -> BoundExecution | None:
        """One bounded wait for the fulfil: the bind activity retries until
        the request is fulfilled or `wait` runs out (None). An interruptible
        wait is cancelled as soon as the run starts to hop or end, so
        neither waits out a whole FULFILMENT_WAIT."""
        handle = workflow.start_activity(
            bind_dispatched_execution,
            bind,
            start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=wait,
            retry_policy=FULFILMENT_POLL_RETRY_POLICY,
        )
        cancelled = False
        if interruptible:
            await workflow.wait_condition(lambda: handle.done() or self._exiting or self._hopping)
            if not handle.done():
                handle.cancel()
                cancelled = True
        try:
            return await handle
        except ActivityError:
            return None
        except asyncio.CancelledError:
            if not cancelled:
                raise
            return None

    def _end_delivery(self, opened: OpenDelivery, refusal: str) -> None:
        """Close a delivery. The approval it cleared stays cleared (fail
        closed); the pending window it opened ends with it, so a later
        resume can be accepted."""
        delivery = opened.delivery
        self._open_deliveries.pop(delivery.execution_request_id, None)
        if opened.surface_transition:
            self._resume_pending = False
        if refusal:
            self._reject_resume(
                "", delivery.work_item_id, f"delivery-{refusal}", execution_request_id=delivery.execution_request_id
            )

    async def _settle_deliveries(self, *, hopping: bool) -> None:
        """Let every delivery of this run finish before the run ends
        (`hopping=False`: each one binds within DELIVERY_EXIT_GRACE or lets
        go, and a bound one ends `Failed` unless its decision was already
        made) or continues as new (`hopping=True`: an unbound one stops and
        is carried). No command and no await when this run took no
        delivery, so no history without one changes shape."""
        if not self._delivery_tasks:
            return
        if hopping:
            self._hopping = True
        else:
            self._exiting = True
        await workflow.wait_condition(lambda: all(t.done() for t in self._delivery_tasks.values()))

    @workflow.signal
    def human_input_response(self, *args: object) -> None:
        """A candidate answer to the pending clarification request.

        Signals must never raise (Temporal delivers them outside any
        `try/except` the workflow author controls), so this only appends the
        raw payload — validation (`human_input.validate_response`) happens
        inside `_await_human_input`, where a rejection can be recorded and
        answered for rather than crashing signal delivery. Deliberately
        never touches `self._approved`: an answer is data with provenance,
        never an authorization (ADR 013's "clarification is not approval"
        invariant) — a value that reads as an approval, e.g. "use option B
        and merge it", resumes THIS wait and nothing else.

        Bounded like `resume` right above: a payload arriving while no wait
        is pending, or beyond the queue cap, is counted and dropped — a
        misbehaving surface re-delivering for days must not grow workflow
        state without bound (claude P2 on #450).
        """
        for arg in args:
            if (
                self._human_input_state.state != WAITING_FOR_INPUT
                or len(self._input_responses) >= HUMAN_INPUT_RESPONSE_QUEUE_LIMIT
            ):
                self._human_input_rejected_count += 1
                continue
            self._input_responses.append(arg)

    @workflow.query
    def human_input_state(self) -> HumanInputState:
        """The pending (or last) clarification state, for mctl-api#261 and
        the portal to poll without owning this workflow. Never equal to the
        approval wait's state string — see HumanInputState's docstring."""
        return self._human_input_state

    async def _await_human_input(self, service: str, slug: str) -> HumanInputOutcome | None:
        """Check for, and if present durably wait on, a pending
        `HumanInputRequest` for this execution's proposal.

        Returns None when there is nothing to wait on (no request written,
        or the model re-asked an already-resolved question) — the caller
        proceeds exactly as it does today. Returns a `HumanInputOutcome`
        when the wait actually concluded (answered or timed out).

        `find_human_input_request` is a plain GitHub contents-API read
        (ADR 013's "Transport" open question): no Argo workflow, no Claude
        Agent SDK session and no activity slot are held for any part of the
        wait itself — only this activity call before it, and one more when a
        continuation resubmits `mctl-agents-investigate`.
        """
        raw = await workflow.execute_activity(
            find_human_input_request,
            args=[service, slug],
            start_to_close_timeout=SLUG_LOOKUP_TIMEOUT,
            retry_policy=SLUG_LOOKUP_RETRY_POLICY,
        )
        if raw is None:
            # `is None` deliberately: None is the activity's "no file"
            # answer, while a zero-byte request.json is corruption and must
            # fall through to the malformed guard below, not be skipped.
            return None

        try:
            request = human_input.HumanInputRequest.from_dict(json.loads(raw))
        except (ValueError, human_input.HumanInputError, TypeError) as exc:
            # A corrupt request document is corruption in gitops main, not a
            # transient condition — fail loudly rather than silently skip
            # clarification (which would strand the agent's own instruction
            # to wait for an answer) or wedge on an unparseable document
            # forever.
            raise ApplicationError(
                f"malformed human-input request for {service}/{slug}: {exc}",
                type="human_input_malformed",
                non_retryable=True,
            ) from exc

        if request.question_hash in self._resolved_question_hashes:
            # Already answered earlier in this execution; the agent re-asked
            # despite being told the ambiguity is resolved. Ignore rather
            # than re-enter WAITING_FOR_INPUT for a question with a known
            # answer.
            return None

        # A request sealed by a DIFFERENT dev-loop execution is a leftover,
        # not this run's question: `_resolved_question_hashes` is in-memory
        # per-instance state, so without this check an answered-but-unexpired
        # request.json from an earlier execution of the same issue would park
        # a fresh execution on an already-answered question for the rest of
        # its TTL (claude P2 on #450). Three discriminators, any one retires:
        # a foreign workflow id (a different issue's document at this path),
        # a stamped run id that is not this run's (the producer receives this
        # run's id in investigate_params), and — the one that still fires
        # for same-issue re-runs whose producer stamps no run id, where
        # `workflow_id_for` makes the workflow id IDENTICAL — a `created_at`
        # that predates this execution's own start. A request this run's
        # investigator sealed cannot be older than the run; the slack absorbs
        # clock skew between the sealing container and Temporal. `created_at`
        # is not hash-covered, but a backdated forgery only retires itself.
        info = workflow.info()
        sealed_before_this_run = (
            _as_utc(request.created_at)
            < info.start_time.astimezone(UTC) - HUMAN_INPUT_PRIOR_RUN_SLACK
        )
        if (
            request.execution.temporal_workflow_id != info.workflow_id
            or (
                request.execution.temporal_run_id is not None
                and request.execution.temporal_run_id != info.run_id
            )
            or sealed_before_this_run
        ):
            workflow.logger.info(
                "human_input.foreign_execution",
                extra={"human_input": human_input.request_log_dict(request)},
            )
            return None

        effective_deadline_iso = ""

        def _state(state: str) -> HumanInputState:
            return HumanInputState(
                state=state,
                request_id=request.request_id,
                request_hash=request.request_hash,
                question_hash=request.question_hash,
                expires_at=request.expires_at,
                round=request.round,
                resume_count=self._human_input_resume_count,
                rejected_count=self._human_input_rejected_count,
                effective_deadline=effective_deadline_iso,
            )

        try:
            expires_at = _as_utc(request.expires_at)
        except (ValueError, TypeError) as exc:
            # Same failure mode as the malformed-request guard above: an
            # unhandled exception here is a workflow-task failure that
            # Temporal retries forever on identical input, not a workflow
            # failure — a wedged state machine rather than a loud error.
            raise ApplicationError(
                f"malformed expires_at for {service}/{slug}: {exc}",
                type="human_input_malformed",
                non_retryable=True,
            ) from exc

        if (expires_at - workflow.now()).total_seconds() <= 0:
            # Already expired when READ, not watched expiring: a leftover
            # request.json from an earlier execution that timed out. Treat it
            # as no pending request rather than as a fresh timeout — a
            # timed_out return here would end every later execution of the
            # same issue instantly, forever (the file is never rewritten by a
            # run that dies on reading it). If the re-run investigator still
            # needs an answer it seals a fresh request with a fresh
            # expires_at, overwriting this one; if it did not re-ask,
            # proceeding is exactly right. No gitops write, replay-safe.
            # Deliberately BEFORE the round guards below: an expired leftover
            # whose round is exhausted must be retired, not turned into a
            # permanent non-retryable failure for every later execution of
            # the issue (claude P2 on #450).
            self._human_input_state = _state(RUNNING)
            workflow.logger.info(
                "human_input.stale_expired",
                extra={"human_input": human_input.request_log_dict(request)},
            )
            return None

        if request.round > human_input.MAX_CLARIFICATION_ROUNDS:
            raise ApplicationError(
                f"clarification rounds exhausted for {service}/{slug}: "
                f"round={request.round} > MAX_CLARIFICATION_ROUNDS="
                f"{human_input.MAX_CLARIFICATION_ROUNDS}",
                type="clarification_rounds_exhausted",
                non_retryable=True,
            )

        # The real bound. `request.round` above is agent-written — a producer
        # that always writes round=1 with a fresh question each time would
        # never trip it. `_human_input_resume_count` is incremented by THIS
        # workflow, once per accepted answer, so it bounds the continuation
        # loop no matter what the producer writes.
        if self._human_input_resume_count >= human_input.MAX_CLARIFICATION_ROUNDS:
            raise ApplicationError(
                f"clarification rounds exhausted for {service}/{slug}: "
                f"resume_count={self._human_input_resume_count} >= "
                f"MAX_CLARIFICATION_ROUNDS={human_input.MAX_CLARIFICATION_ROUNDS}",
                type="clarification_rounds_exhausted",
                non_retryable=True,
            )

        # This run's own request, past every guard. Learned once and kept:
        # a later round sealed by a continuation names the same owner only
        # because this value was carried to it.
        self._human_input_owner_principal_id = (
            self._human_input_owner_principal_id or _owner_principal_of(request)
        )
        workflow.logger.info("human_input.requested", extra={"human_input": human_input.request_log_dict(request)})
        workflow.logger.info("human_input.wait_started", extra={"human_input": human_input.request_log_dict(request)})

        # The TTL cap in `validate()` is RELATIVE (expires - created); neither
        # timestamp is compared against a clock there, and request.json is
        # model-written, so a hallucinated far-future year seals cleanly and
        # would park this loop for years (claude P1 on #450). Bound the actual
        # wait against the workflow clock: the request still gets its full
        # TTL, never more.
        horizon = workflow.now() + timedelta(seconds=human_input.MAX_REQUEST_TTL_SECONDS)
        if expires_at > horizon:
            workflow.logger.info(
                "human_input.expiry_clamped",
                extra={"human_input": human_input.request_log_dict(request)},
            )
            expires_at = horizon
        effective_deadline_iso = expires_at.isoformat()
        self._human_input_state = _state(WAITING_FOR_INPUT)

        def _abandoned_outcome() -> HumanInputOutcome:
            # mctl-agents#420's escape hatch, honoured inside this park too:
            # checked BEFORE any delivered answer is consumed, so an operator
            # abandon always wins over a response racing it. The projection
            # is reset OUT of WAITING_FOR_INPUT — queries are served on
            # closed workflows too, and a surface polling one must not keep
            # prompting for an answer nobody is waiting on any more.
            self._human_input_state = _state(RUNNING)
            self._input_responses.clear()
            workflow.logger.info(
                "human_input.abandoned", extra={"human_input": human_input.request_log_dict(request)}
            )
            return HumanInputOutcome(
                outcome="abandoned", request_id=request.request_id,
                round=request.round, resume_count=self._human_input_resume_count,
            )

        while True:
            if self._abandoned:
                return _abandoned_outcome()
            remaining = (expires_at - workflow.now()).total_seconds()
            if remaining <= 0:
                self._input_responses.clear()
                self._human_input_state = _state(INPUT_TIMED_OUT)
                workflow.logger.info(
                    "human_input.timed_out", extra={"human_input": human_input.request_log_dict(request)}
                )
                return HumanInputOutcome(
                    outcome="timed_out", request_id=request.request_id,
                    round=request.round, resume_count=self._human_input_resume_count,
                )
            try:
                def _answer_arrived() -> bool:
                    return bool(self._input_responses) or self._abandoned

                await workflow.wait_condition(_answer_arrived, timeout=remaining)
            except TimeoutError:
                self._input_responses.clear()
                self._human_input_state = _state(INPUT_TIMED_OUT)
                workflow.logger.info(
                    "human_input.timed_out", extra={"human_input": human_input.request_log_dict(request)}
                )
                return HumanInputOutcome(
                    outcome="timed_out", request_id=request.request_id,
                    round=request.round, resume_count=self._human_input_resume_count,
                )
            except asyncio.CancelledError:
                workflow.logger.info(
                    "human_input.cancelled", extra={"human_input": human_input.request_log_dict(request)}
                )
                raise

            if self._abandoned:
                return _abandoned_outcome()

            raw_response = self._input_responses[0]
            workflow.logger.info("human_input.delivered", extra={"request_id": request.request_id})

            try:
                payload = raw_response if isinstance(raw_response, dict) else json.loads(str(raw_response))
                response = human_input.HumanInputResponse.from_dict(payload)
                human_input.validate_response(request, response, now=workflow.now())
            except (ValueError, TypeError, human_input.HumanInputError):
                # PRUNE the rejected payload — a rejected entry left queued
                # would count toward HUMAN_INPUT_RESPONSE_QUEUE_LIMIT for the
                # rest of the wait, and enough typos would lock the one
                # correct answer out of the handler forever (claude+agy P2 on
                # #450). Rebuilding the projection here is what keeps
                # `rejected_count` live for a polling surface: the state
                # object is a frozen snapshot, not a view.
                del self._input_responses[0]
                self._human_input_rejected_count += 1
                self._human_input_state = _state(WAITING_FOR_INPUT)
                workflow.logger.info(
                    "human_input.responded",
                    extra={"request_id": request.request_id, "accepted": False},
                )
                continue

            self._resolved_question_hashes.add(request.question_hash)
            self._human_input_resume_count += 1
            # A round already answered must not linger for the NEXT wait
            # this execution enters — clear rather than let a stale queued
            # item be misread as an answer to a different, later request.
            self._input_responses.clear()
            self._human_input_state = _state(RUNNING)
            workflow.logger.info(
                "human_input.responded",
                extra={"human_input": human_input.response_log_dict(response), "accepted": True},
            )
            workflow.logger.info("human_input.resumed", extra={"human_input": human_input.response_log_dict(response)})
            return HumanInputOutcome(
                outcome="answered",
                request_id=response.request_id,
                request_hash=response.request_hash,
                value=response.value,
                respondent=response.respondent.reference(),
                surface=response.surface,
                received_at=response.received_at,
                round=request.round,
                resume_count=self._human_input_resume_count,
            )

    def _dispatched_engine_ref(self, issue: IssueRef) -> str:
        """The engine ref this dispatched loop's own execution runs under:
        `<loop id>#<request id>` since #461 option A (the loop is issue-keyed,
        so its bare id no longer names one request), the bare workflow id in
        a history recorded before (`dev-loop-xr_<id>` was the request)."""
        workflow_id = workflow.info().workflow_id
        if workflow.patched(ISSUE_KEYED_DISPATCH_PATCH):
            return request_engine_ref(workflow_id, str(issue.execution_request_id))
        return workflow_id

    async def _bind_dispatched_execution(self, issue: IssueRef) -> tuple[BoundExecution | None, str]:
        """Wait for this loop's execution request to be fulfilled with this
        workflow's own engine run, and adopt the `we_` it was given.

        (bound execution, "") to run; (None, why) to end without running
        anything: the request was rejected, the store's answer does not
        describe this loop (`work-item-mismatch`), or it was never fulfilled
        within FULFILMENT_WAIT."""
        if not issue.work_item_id:
            return None, "execution request without a work item: refused"
        self._work_item_id = issue.work_item_id
        engine_ref = self._dispatched_engine_ref(issue)
        self._own_engine_ref = engine_ref
        try:
            bound = await workflow.execute_activity(
                bind_dispatched_execution,
                BindInput(
                    work_item_id=issue.work_item_id,
                    execution_request_id=str(issue.execution_request_id),
                    engine_ref=engine_ref,
                    issue_url=issue.issue_url,
                ),
                start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                schedule_to_close_timeout=FULFILMENT_WAIT,
                retry_policy=FULFILMENT_POLL_RETRY_POLICY,
            )
        except ActivityError:
            return None, f"execution request {issue.execution_request_id} was not fulfilled within {FULFILMENT_WAIT}"
        if not bound.bound:
            if bound.stranded and workflow.patched(EXECUTION_REQUEST_STRANDED_PATCH):
                # An execution of this loop's own engine ref exists that it
                # must not run: end it before the loop ends (the reconciliation
                # only runs once a later request for the item is claimed, and
                # mctl-api refuses to create one while it is non-terminal:
                # hence the patient policy).
                await self._advance_dispatched_execution("Failed", retry_policy=DISPATCHED_ADVANCE_RETRY_POLICY)
            return None, f"execution request {issue.execution_request_id}: {bound.outcome}: {bound.reason}"
        self._seen_execution_ids.add(bound.execution_id)
        self._executions.append(
            ExecutionRef(
                execution_id=bound.execution_id,
                sequence=bound.sequence,
                temporal_workflow_id=engine_ref,
            )
        )
        return bound, ""

    async def _ensure_canonical_execution(self, issue: IssueRef) -> None:
        """Resolve this loop's WorkItem and attach its own engine run, or fail
        the start (#636). Both mctl-api routes are idempotent, so a retry of
        the activity lands on the same `wi_` and `we_`; a new run under the
        same id attaches its own `we_` (and creates the next `wi_` if the
        previous one ended). A refusal, `external_key_in_use` included, and an
        unreadable store alike stop the loop before it runs anything: it never
        creates another WorkItem and never runs without one."""
        # Per run (`run_engine_ref`): an ended `we_` is never re-opened, and a
        # failed loop may be started again under the same workflow id.
        engine_ref = run_engine_ref(workflow.info().workflow_id, workflow.info().run_id)
        try:
            ensured: EnsuredExecution = await workflow.execute_activity(
                ensure_issue_execution,
                EnsureExecutionInput(
                    issue_url=issue.issue_url, engine_ref=engine_ref, work_item_id=issue.work_item_id or "",
                ),
                # Its own timeout, not FAST's 30s: a dead-run heal adds HTTP
                # round trips (limitation 8 on #651). Replay does not compare
                # an activity's timeout, so no patch marker is needed.
                start_to_close_timeout=ENSURE_EXECUTION_TIMEOUT,
                retry_policy=FAST_ACTIVITY_RETRY_POLICY,
            )
        except ActivityError as exc:
            raise ApplicationError(
                f"no canonical work item/execution for {issue.issue_url}: the work-item store gave no usable answer",
                type=CANONICAL_EXECUTION_ERROR_TYPE,
                non_retryable=True,
            ) from exc
        if not ensured.ok:
            raise ApplicationError(ensured.reason, type=CANONICAL_EXECUTION_ERROR_TYPE, non_retryable=True)
        self._work_item_id = ensured.work_item_id
        self._own_engine_ref = engine_ref
        self._seen_execution_ids.add(ensured.execution_id)
        self._executions.append(
            ExecutionRef(
                execution_id=ensured.execution_id,
                sequence=ensured.sequence,
                temporal_workflow_id=engine_ref,
            )
        )
        self._canonical_execution = ensured.execution_id
        self._canonical_open = True

    async def _fail_dispatched_execution(self) -> None:
        """Advance the dispatched execution to `Failed` while the loop is
        unwinding, including on a workflow cancellation.

        Awaited in place from the `except` handler, NOT wrapped in
        `asyncio.shield`: a Temporal cancellation cancels the workflow's task
        once, and an activity scheduled from the handler that caught it runs
        to completion (the SDK's cleanup idiom), which
        `test_a_cancelled_dispatched_loop_still_ends_its_execution` pins. A
        shield would add nothing for that, and costs a separate task that an
        EVICTION cannot account for: the SDK tears an evicted workflow down
        by cancelling its tasks, and a task created in that teardown outlives
        it and later runs on another event loop (measured: a terminated
        dispatched loop did exactly that). Awaiting in place, the eviction's
        own `_WorkflowBeingEvictedError` stops the attempt before any command
        is scheduled.

        A loop TERMINATED instead runs no code at all; the dispatcher closes
        that gap (`dispatcher._reconcile_closed_loops`)."""
        await self._advance_dispatched_execution("Failed")

    async def _land_pending_advance(self, pending: str, *, before: str) -> str:
        """Re-attempt a dispatched execution's advance that has not landed
        yet, right before a park that holds this loop RUNNING — the one state
        the dispatcher's reconciliation must not touch. Returns what is still
        pending ("" once it landed). No-op, and no command, when nothing is
        pending: always so for an undispatched loop and on the path where
        the first advance landed.

        `before` is "approval" (patient: that park lasts days and has no
        deadline of its own to protect) or "human-input" (brief: see
        DISPATCHED_ADVANCE_BRIEF_RETRY_POLICY)."""
        if not pending:
            return ""
        policy = DISPATCHED_ADVANCE_RETRY_POLICY if before == "approval" else DISPATCHED_ADVANCE_BRIEF_RETRY_POLICY
        landed = await self._advance_dispatched_execution(pending, retry_policy=policy)
        return "" if landed else pending

    async def _advance_dispatched_execution(
        self,
        phase: str,
        *,
        retry_policy: RetryPolicy = FAST_ACTIVITY_RETRY_POLICY,
        work_item_id: str | None = None,
        engine_ref: str | None = None,
    ) -> bool:
        """Best effort, like `_record`: a store that will not take the phase
        must not fail the loop. But an execution left non-terminal blocks
        EVERY later request for the item, not only a resume: mctl-api's
        attach rule refuses any new non-terminal execution while one is
        (`execution_active`). The dispatcher reconciles one it can prove
        dead (`dispatcher._reconcile_closed_loops`), but not one whose loop
        is still RUNNING: hence the patient policy on the success path, and
        `_land_pending_advance` before every park.

        True when the store answered (the phase landed, or a definite
        refusal that no retry would change); False when every attempt failed
        without an answer, so the caller can try again later.

        `work_item_id`/`engine_ref` default to this loop's own dispatched
        execution (the ref it was bound under); a delivered resume passes its
        own (`<loop id>#<xr id>`)."""
        own_ref = self._own_engine_ref
        if engine_ref is None and not own_ref:
            # Only a loop that bound its own execution has one to advance; its
            # ref is never re-derived here (the bare workflow id is no longer
            # any execution's ref). A continued run has it only when the hop
            # carried it (`MergeWatchResume.own_engine_ref`).
            workflow.logger.error("no dispatched execution of this run to advance to %s", phase)
            # Not "landed": a caller holding a pending advance keeps it.
            return False
        try:
            outcome = await workflow.execute_activity(
                advance_dispatched_execution,
                AdvanceInput(
                    work_item_id=self._work_item_id if work_item_id is None else work_item_id,
                    engine_ref=own_ref if engine_ref is None else engine_ref,
                    phase=phase,
                ),
                start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                retry_policy=retry_policy,
            )
            workflow.logger.info("dispatched execution -> %s: %s", phase, outcome)
            return True
        except ActivityError:
            workflow.logger.warning("dispatched execution could not be advanced to %s", phase)
            return False

    @workflow.signal
    def abandon(self, *args: object) -> None:
        """Gracefully end this execution at its next observation point.

        mctl-agents#420: the operator-driven, cluster-access-free escape
        hatch for a wedged execution -- deliberately a signal rather than
        Temporal `terminate`, because `terminate` skips `_watch_pr`'s
        `finally`, which is where the lifecycle-ownership row is released
        (see `_ownership`). A signal handler is not a workflow command, so
        adding this one needs no `workflow.patched` marker and changes no
        recorded history. Same defensive parse as `approve`: signals must
        never raise, so an unrecognised payload shape just falls back to a
        generic reason instead of erroring.
        """
        self._abandon_reason = _first_string(args, "reason") or "abandoned by operator"
        self._abandoned = True

    @workflow.run
    async def run(self, issue: IssueRef) -> DevLoopResult:
        # Every exit of this run — a result, a failure, a cancellation —
        # first settles the resume deliveries it accepted
        # (mctlhq/mctl-agents#461), so each one's execution ends: none left
        # `Pending`/`Running` behind a loop that no longer runs. Not
        # BaseException: GeneratorExit and the SDK eviction teardown must
        # unwind untouched (see `_fail_dispatched_execution`), and a
        # continue-as-new (`ContinueAsNewError`, a BaseException) settled
        # its deliveries itself, as a hop, before raising. Without a
        # delivery nothing here awaits, so no history changes shape.
        self._issue_url = issue.issue_url
        if issue.resume is None:
            self._initialized = True
        try:
            result = await self._run_loop(issue)
        except (Exception, asyncio.CancelledError):
            # #1154: no refresh Update is left waiting on a loop that exits.
            self._end_refresh_park()
            # A canonical loop's own `we_` ends on every exit too (#636): it
            # is held non-terminal through the approval, and a loop that no
            # longer runs must not leave it blocking the work item.
            # The unwind keeps FAST_ACTIVITY_RETRY_POLICY (see
            # DISPATCHED_ADVANCE_RETRY_POLICY): this loop closes next, and the
            # dispatcher reconciles the own `we_` of a closed loop.
            await self._end_canonical_execution(
                self._canonical_pending_phase or "Failed", retry_policy=FAST_ACTIVITY_RETRY_POLICY
            )
            await self._settle_deliveries(hopping=False)
            raise
        self._end_refresh_park()
        # Still open here: either the flip's own end did not land (retry it
        # with that phase), or the loop exited before any flip: the `we_`
        # then ends with the investigator's phase, as a dispatched one always
        # did (claude P2 on #651), and Failed if it never got that far. An
        # approval outcome (#702) sets the end phase to Failed first.
        await self._end_canonical_execution(
            self._canonical_pending_phase or self._canonical_end_phase or "Failed"
        )
        await self._settle_deliveries(hopping=False)
        return result

    async def _end_canonical_execution(
        self, phase: str, *, retry_policy: RetryPolicy = DISPATCHED_ADVANCE_RETRY_POLICY
    ) -> None:
        """End this loop's own canonical `we_` in `phase`, once.

        A no-op, and no command, unless the loop opened one (a history that
        recorded `CANONICAL_APPROVAL_PATCH`). Held non-terminal from the start
        through the approval because mctl-api only binds an `aar_` to, mints a
        run token for, and resolves an approve to a NON-TERMINAL execution; it
        ends right after the approve flip, or on whichever exit comes first."""
        if not self._canonical_open:
            return
        # Stay open when the store gave no answer, so the exit path in `run`
        # tries once more rather than leaving the `we_` blocking the item.
        if await self._advance_dispatched_execution(phase, retry_policy=retry_policy):
            self._canonical_open = False
            self._canonical_pending_phase = ""
        else:
            self._canonical_pending_phase = phase

    async def _run_loop(self, issue: IssueRef) -> DevLoopResult:
        # mctl-agents#404 v2: a continued run of a hopped merge watch. Every
        # OTHER start (external, or `USE_EXISTING` attaching to a running
        # execution) has `issue.resume is None` and falls through to the
        # full pipeline below -- `run`'s decoded argument list stays
        # `[IssueRef]` either way (design.md's "argument-shape decision").
        if issue.resume is not None:
            return await self._resume_merge_watch(issue)

        target_repo = _target_repo(issue)

        # Work-context seeding (mctlhq/mctl-agents#267, ADR 011): when the
        # caller supplied a canonical WorkItem, this loop's OWN launch is
        # execution #1 of it. `workflow.info()` is a local, deterministic
        # read — no command is scheduled — so this seeding is safe on every
        # replay, unguarded, exactly like the rest of `resume`'s state
        # mutations (see that signal's docstring for why no
        # `workflow.patched` gate is needed here: nothing below schedules a
        # new command as a result).
        # A dispatched loop (mctlhq/mctl-agents#461) is bound to exactly one
        # work item and one execution request, and its execution #1 is the
        # store's canonical `we_`, never a locally derived id: it runs nothing
        # until the request is fulfilled with this workflow's own engine run.
        #
        # #636: a loop new enough to record `CANONICAL_APPROVAL_PATCH` always
        # has a canonical WorkItem and `we_` — the dispatched one below, or
        # its own, resolved through `POST /work-items` and attached as
        # `(temporal, <workflow id>#run_<run id>)` — and holds that `we_` non-terminal
        # until the approve flip, because the approval chain is bound to it.
        self._canonical = workflow.patched(CANONICAL_APPROVAL_PATCH)
        dispatched: BoundExecution | None = None
        if issue.execution_request_id and workflow.patched(EXECUTION_REQUEST_PATCH):
            dispatched, refused = await self._bind_dispatched_execution(issue)
            if dispatched is None:
                if workflow.patched(DISPATCHED_NOT_RUN_FAILS_PATCH):
                    raise ApplicationError(refused, type=DISPATCHED_NOT_RUN_ERROR_TYPE, non_retryable=True)
                return DevLoopResult(
                    investigate=WorkflowResult(workflow_name="", phase="NotStarted"),
                    implement=None,
                    ended=refused,
                )
            # Reuses the fulfilled request's WorkItem and `we_`; creates and
            # attaches nothing. The advance to a terminal phase is deferred.
            self._canonical_open = self._canonical
            if self._canonical:
                self._canonical_execution = dispatched.execution_id
        elif self._canonical:
            await self._ensure_canonical_execution(issue)
        elif issue.work_item_id:
            self._work_item_id = issue.work_item_id
            seed_execution_id = execution_id_for(issue.work_item_id, 1, str(workflow.info().attempt))
            self._seen_execution_ids.add(seed_execution_id)
            self._executions.append(
                ExecutionRef(
                    execution_id=seed_execution_id,
                    sequence=1,
                    temporal_workflow_id=workflow.info().workflow_id,
                )
            )

        # A dispatched execution must end on EVERY exit from here to its
        # advance below, not only the successful one: the investigator
        # container, handed a `we_`, never writes it, so an exception here
        # (an unpinned release, an Argo submit that exhausted its retries or
        # its timeout, a cancelled workflow) would otherwise leave it
        # non-terminal forever, and mctl-api refuses every later request for
        # the item while it is (`execution_active`). No command is added on
        # the path that does not raise, and none at all for an undispatched
        # loop, so no history recorded before this changes shape.
        try:
            # Pin the investigator version ONCE, at the start of this step. A
            # later promote/rollback in the registry must not retroactively
            # change what an in-flight (or replayed) workflow already ran.
            investigator_release = _require_release(
                "issue-investigator", await _resolve("issue-investigator")
            )
            investigate_params = {"issue_url": issue.issue_url}
            if investigator_release and investigator_release.image_ref:
                investigate_params["agent_image"] = investigator_release.image_ref
                investigate_params["agent_version"] = f"issue-investigator@{investigator_release.version}"
            # This loop's own ids (mctlhq/mctl-agents#461, #451), declared on
            # the investigate CWFT by gitops#1345 and forwarded as
            # --temporal-workflow-id / --temporal-run-id. The investigator
            # names this loop in its approve instructions and stamps both on
            # what it seals, so `_await_human_input` recognises the request as
            # its own. Every loop is issue-keyed since #461 option A, so the
            # investigator could derive the workflow id itself, but not the run
            # id, which retires a same-id leftover that the `created_at` check
            # misses.
            # Inert until mctl-api declares them (mctl-api#372 strips
            # undeclared params). Replay-safe without a marker: activity
            # input is not compared on replay (tests/test_workflow_replay.py,
            # "an extra argument added to an existing activity"), and
            # `workflow.info()` schedules no command.
            loop_info = workflow.info()
            investigate_params["temporal_workflow_id"] = loop_info.workflow_id
            investigate_params["temporal_run_id"] = loop_info.run_id
            if dispatched is not None or self._canonical_open:
                # The investigate CWFT's declared `work_item_id`/`execution_id`
                # parameters (gitops#1279) become `--work-item-id`/`--execution-id`:
                # the investigator uses this `we_` as its execution identity and
                # refuses it unless it is in that item's ledger, and refuses an
                # item about another issue (`work-item mismatch`). A canonical
                # loop's own `we_` is handed over the same way: it is Running,
                # so an investigator attaching its own Argo run would meet
                # `execution_active`.
                investigate_params["work_item_id"] = self._work_item_id
                investigate_params["execution_id"] = (
                    dispatched.execution_id if dispatched is not None else self._canonical_execution_id()
                )
            if dispatched is not None:
                # Correlation only (gitops#1345's `execution_request_id`):
                # the execution identity is still `execution_id`.
                investigate_params["execution_request_id"] = str(issue.execution_request_id)
            if dispatched is not None:
                # The dispatched request's provenance (mctlhq/mctl-agents#573,
                # #904): without it the investigator seals an empty
                # `current_surface` and cannot tell a Telegram -> MCP resume
                # from no transition at all. It is what the own start delivery
                # carried: the dispatcher's `request.surface` and the
                # authenticated `requested_by`, never a client, session or
                # model name. Each key is omitted when empty, like the ones
                # above. Inert until the investigate CWFT and mctl-api's
                # operation registry declare them (mctl-api strips undeclared
                # params); with them stripped the investigator seals the
                # transition as unknown, never false. Replay-safe without a
                # marker for the same reason as the temporal_* ids above:
                # activity input is not compared on replay.
                if self._start_surface.kind:
                    investigate_params["surface"] = self._start_surface.kind
                if self._start_actor.kind:
                    investigate_params["actor_kind"] = self._start_actor.kind
                    if self._start_actor.actor_id:
                        investigate_params["actor_id"] = self._start_actor.actor_id

            self._investigate_in_flight = True
            try:
                investigate_result = await _run_cwft("mctl-agents-investigate", investigate_params)
            finally:
                self._investigate_in_flight = False
            await _record("issue-investigator", investigator_release, investigate_result, target_repo)
        except (Exception, asyncio.CancelledError):
            # Not BaseException: GeneratorExit and the SDK eviction teardown
            # must unwind untouched (see `_fail_dispatched_execution`). A
            # canonical loop's `we_` is ended by `run`'s own exit handling.
            if dispatched is not None and not self._canonical:
                await self._fail_dispatched_execution()
            raise
        # The phase the dispatched execution still has to reach, when its
        # advance below did not land (mctlhq/mctl-agents#461); "" otherwise.
        dispatched_advance_pending = ""
        if self._canonical_open:
            # Held non-terminal through the approval (#636): the phase it ends
            # with is the investigator's, applied at the approve flip or on
            # whichever exit comes first.
            self._canonical_end_phase = "Succeeded" if investigate_result.succeeded else "Failed"
        elif dispatched is not None:
            # The dispatched execution IS this investigator run: it ends
            # here, whatever the loop does next, so the item's one
            # non-terminal slot is free again for a later request.
            advance_phase = "Succeeded" if investigate_result.succeeded else "Failed"
            policy = DISPATCHED_ADVANCE_RETRY_POLICY if investigate_result.succeeded else FAST_ACTIVITY_RETRY_POLICY
            if not await self._advance_dispatched_execution(advance_phase, retry_policy=policy):
                dispatched_advance_pending = advance_phase

        if not investigate_result.succeeded:
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                ended=f"investigate ended {investigate_result.phase}",
            )

        if dispatched is not None and workflow.patched(CONTEXT_ONLY_RESUME_PATCH):
            # mctlhq/mctl-agents#542: the investigate CWFT that just
            # succeeded may have taken the context-only path — a dispatched
            # resume onto a proposal already past `proposed`, which the
            # investigator refuses to rewrite and instead seals a
            # context-only ContextSnapshot for
            # (`orchestrator/run_issue_investigator.py`'s own change).
            # There is no new proposal revision for this loop to wait on
            # approval for, so it ends here rather than parking.
            #
            # Learned from the proposal's own status — the same source
            # `find_proposal_slug`'s multi-match disambiguation already
            # reads below — rather than a new CWFT output channel: an
            # ordinary investigate always (re)writes `.status.yaml` to
            # `proposed`, while a context-only run leaves it exactly as it
            # found it.
            issue_number_for_status = parse_issue_url(issue.issue_url).number
            status_slug = await workflow.execute_activity(
                find_proposal_slug,
                args=[target_repo, issue_number_for_status],
                start_to_close_timeout=SLUG_LOOKUP_TIMEOUT,
                retry_policy=SLUG_LOOKUP_RETRY_POLICY,
            )
            if status_slug:
                proposal_status = await workflow.execute_activity(
                    read_proposal_status,
                    args=[target_repo, status_slug],
                    start_to_close_timeout=SLUG_LOOKUP_TIMEOUT,
                    retry_policy=SLUG_LOOKUP_RETRY_POLICY,
                )
                # None (unreadable) is never treated as "definitely not
                # proposed" — "could not observe is never observed absent"
                # — so an unreadable status falls through to the ordinary
                # path below, exactly as it always has.
                if proposal_status is not None and proposal_status not in _OVERWRITABLE_PROPOSAL_STATUSES:
                    return DevLoopResult(
                        investigate=investigate_result,
                        implement=None,
                        ended=CONTEXT_ONLY_RESUME_ENDED_REASON,
                    )

        # Durable clarification (mctlhq/mctl-agents#333, ADR 013), gated so
        # an in-flight history recorded before this change takes its old
        # command sequence verbatim: an unconditional find_proposal_slug/
        # find_human_input_request pair here would be exactly the command
        # mismatch that wedges a replaying execution (see _run_cwft's
        # exec-queue comment for the identical rule applied to #251).
        # Unlike atomic-approve/slug-scoped-implement below, this branch does
        # its OWN find_proposal_slug lookup rather than hoisting and reusing
        # the later one — one extra idempotent GitHub GET on a granted,
        # patched execution, traded for not touching that already-delicate
        # ordering at all.
        human_input_outcome: HumanInputOutcome | None = None
        accepted_answers: list[dict[str, Any]] = []
        if workflow.patched("human-input"):
            issue_number_for_input = parse_issue_url(issue.issue_url).number
            input_slug = await workflow.execute_activity(
                find_proposal_slug,
                args=[target_repo, issue_number_for_input],
                start_to_close_timeout=SLUG_LOOKUP_TIMEOUT,
                retry_policy=SLUG_LOOKUP_RETRY_POLICY,
            )
            while input_slug:
                # Every park, not only the approval one: a clarification wait
                # also holds the loop RUNNING, for up to a request's TTL.
                dispatched_advance_pending = await self._land_pending_advance(
                    dispatched_advance_pending, before="human-input"
                )
                hi_outcome = await self._await_human_input(target_repo, input_slug)
                if hi_outcome is None:
                    break
                human_input_outcome = hi_outcome
                if hi_outcome.outcome == "abandoned":
                    return DevLoopResult(
                        investigate=investigate_result, implement=None,
                        human_input=human_input_outcome,
                        ended=f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}",
                    )
                if hi_outcome.outcome == "timed_out":
                    return DevLoopResult(
                        investigate=investigate_result, implement=None,
                        human_input=human_input_outcome,
                        ended=f"human input wait expired for request {hi_outcome.request_id}",
                    )
                # "answered": resubmit investigate with EVERY answer accepted
                # this execution as a `human_input_responses` JSON array
                # (request_id/request_hash/value/respondent/surface/
                # received_at per entry — never a transcript), then loop back
                # to check whether a further request is pending. The full
                # history, not just the latest answer: a continuation that
                # only saw round N's answer would re-ask round 1's question,
                # which the `_resolved_question_hashes` skip then refuses to
                # re-answer — the pipeline would proceed on a run that was
                # still waiting (claude P2 on #450).
                # MAX_CLARIFICATION_ROUNDS (enforced inside
                # _await_human_input) bounds this loop.
                accepted_answers.append({
                    "request_id": hi_outcome.request_id,
                    "request_hash": hi_outcome.request_hash,
                    "value": hi_outcome.value,
                    "respondent": hi_outcome.respondent,
                    "surface": hi_outcome.surface,
                    "received_at": hi_outcome.received_at,
                })
                continuation_params = dict(investigate_params)
                if dispatched is not None or self._canonical_open:
                    # The dispatched `we_` ended with the first run and sealed
                    # that run's context; a continuation is a different
                    # context, which the store would refuse as a divergence
                    # under the same execution. It runs without the identity.
                    continuation_params.pop("work_item_id", None)
                    continuation_params.pop("execution_id", None)
                    # Provenance describes the dispatched execution; without
                    # its identity there is no work context to seal it into.
                    for key in ("surface", "actor_kind", "actor_id"):
                        continuation_params.pop(key, None)
                continuation_params["human_input_responses"] = json.dumps(accepted_answers)
                if self._human_input_owner_principal_id:
                    # Popping the identity above also dropped the owner the
                    # first run resolved from the work item. Carried on its
                    # own (mctl-agents#684), so a further question still
                    # names `principal:<prn>`; a loop whose requests never
                    # named one sends nothing. Replay-safe without a marker:
                    # it changes only an existing activity's input, which
                    # replay does not compare, and schedules no command.
                    continuation_params["work_item_owner_principal_id"] = self._human_input_owner_principal_id
                self._investigate_in_flight = True
                try:
                    investigate_result = await _run_cwft("mctl-agents-investigate", continuation_params)
                finally:
                    self._investigate_in_flight = False
                if self._canonical_open:
                    # The own `we_` is still open (#636): it ends with the
                    # latest investigate's phase (agy P2 on #651). A raise
                    # ends it Failed through `run`'s own exit handling.
                    self._canonical_end_phase = "Succeeded" if investigate_result.succeeded else "Failed"
                await _record("issue-investigator", investigator_release, investigate_result, target_repo)
                if not investigate_result.succeeded:
                    return DevLoopResult(
                        investigate=investigate_result, implement=None,
                        human_input=human_input_outcome,
                        ended=f"investigate ended {investigate_result.phase}",
                    )

        # Durable wait: this workflow can sit here for days without costing
        # anything beyond Temporal's own history storage — exactly the
        # "durable per-issue state" the plan's problem statement calls out
        # as missing from the current polling-cron pipeline.
        #
        # mctl-agents#420: an unbounded wait_condition here never released on
        # its own -- not on the source issue closing, not on an `abandon`
        # signal, not ever, if `approve` never arrived (see the module
        # docstring addendum). `approval-watch` bounds the park with a poll
        # loop that re-reads the issue's state on every boundary and expires
        # at APPROVAL_WAIT_DEADLINE if nothing resolves it first. The
        # unpatched branch is byte-identical to the historical call apart
        # from also observing `_abandoned`, which is not itself a new
        # command (see `abandon`'s docstring): a parked execution has no
        # history event to diverge from at this position.
        # The success-path advance never got an answer (nor before any
        # clarification park): once more, patiently, before the approval
        # park, which may last days with the loop RUNNING. Still best effort.
        dispatched_advance_pending = await self._land_pending_advance(dispatched_advance_pending, before="approval")
        if self._canonical:
            self._grant_freshness = workflow.patched(GRANT_FRESHNESS_PATCH)
        if self._canonical:
            # #636: the grant this park waits for exists before the wait
            # starts. It is bound to this loop's own `we_` and to exactly the
            # proposal that will be flipped, so mctl-api can tell the human
            # what they are deciding and signal back its id.
            self._grant_refresh = False
            ended = await self._request_canonical_approval(
                issue, target_repo, investigate_result, human_input_outcome
            )
            if ended is not None:
                return ended
        approval_wait = CANONICAL_APPROVAL_WAIT if self._canonical else APPROVAL_WAIT_DEADLINE
        approval_ended: str | None = None
        if workflow.patched("approval-watch"):
            approval_deadline = workflow.now() + approval_wait
            park_interval = GRANT_FRESHNESS_INTERVAL if self._grant_freshness else APPROVAL_POLL_INTERVAL
            last_issue_read = workflow.now()
            # #1154: the park can serve an on-demand refresh. `next_tick_at`
            # is absolute, so a refresh never moves the hourly check: it is
            # reset exactly where today's code starts a fresh timer.
            self._refresh_park = self._canonical and self._grant_freshness
            next_tick_at = workflow.now() + park_interval
            reset_tick = True
            # A tick or a transition that was due before the deadline but that
            # a refresh's activities pushed past it: the park without that
            # refresh would have started one more interval after it. Kept until
            # that interval's own timer fires.
            late_tick = False
            seen_transitions = self._transition_count
            # Without a refresh `reset_tick` is true and `late_tick` false at
            # every test, so this is the historical deadline check. After a
            # refresh-only wake the timer that was running is resumed even past
            # the deadline: that timer is what ends the park, and a refresh
            # must not end it sooner.
            while workflow.now() < approval_deadline or not reset_tick or late_tick:
                if reset_tick:
                    next_tick_at = workflow.now() + park_interval
                    tick_timeout = park_interval
                else:
                    tick_timeout = max(next_tick_at - workflow.now(), timedelta(seconds=1))
                resumed_early_tick = not reset_tick and next_tick_at < approval_deadline
                reset_tick = True
                try:
                    # wait_condition with a timeout raises asyncio.TimeoutError
                    # on expiry rather than returning False -- it never
                    # returns a value at all (see its own signature).
                    await workflow.wait_condition(
                        lambda: (
                            self._is_approved()
                            or self._abandoned
                            or (self._canonical and self._grant_refresh)
                            or self._refresh_accepted()
                        ),
                        timeout=tick_timeout,
                    )
                except TimeoutError:
                    late_tick = resumed_early_tick and workflow.now() >= approval_deadline
                    if not self._grant_freshness or workflow.now() - last_issue_read >= APPROVAL_POLL_INTERVAL:
                        last_issue_read = workflow.now()
                        parked_state = await _read_issue_state(issue)
                        if parked_state is not None and parked_state.state == "closed":
                            approval_ended = (
                                "source issue closed while parked "
                                f"({parked_state.state_reason or 'completed'})"
                            )
                            break
                    if self._grant_freshness and self._approval_slug:
                        # #701: a rewrite while parked supersedes the grant
                        # before any decision arrives.
                        fresh_outcome = await self._supersede_grant_if_stale(target_repo, self._approval_slug)
                        if fresh_outcome == "capped":
                            self._end_refresh_park()
                            return DevLoopResult(
                                investigate=investigate_result, implement=None,
                                human_input=human_input_outcome,
                                ended="approval superseded too many times",
                            )
                    continue
                refreshed = False
                if self._refresh_accepted():
                    # #1154: the on-demand check. The approved and abandoned
                    # exits win over it (the helper answers `already_decided`
                    # or `abandoned`).
                    if await self._run_pending_refresh(target_repo) == "capped":
                        self._end_refresh_park()
                        return DevLoopResult(
                            investigate=investigate_result, implement=None,
                            human_input=human_input_outcome,
                            ended="approval superseded too many times",
                        )
                    refreshed = True
                if self._canonical and self._grant_refresh and not (self._is_approved() or self._abandoned):
                    # #636 (claude P2 on #651): a transition landed while
                    # parked, so the grant asked for is the wrong attempt's.
                    # Ask for the fresh one.
                    self._grant_refresh = False
                    ended = await self._request_canonical_approval(
                        issue, target_repo, investigate_result, human_input_outcome
                    )
                    self._settle_held_refresh(loop_ended=ended is not None)
                    if ended is not None:
                        self._end_refresh_park()
                        return ended
                    # The deadline stays: the park is bounded from its start,
                    # however many transitions land in it (#420).
                    landed = self._transition_count != seen_transitions
                    seen_transitions = self._transition_count
                    delayed, self._transition_during_refresh = self._transition_during_refresh, None
                    if delayed is not None:
                        # One more interval if it landed in time (#1154).
                        late_tick = delayed < approval_deadline
                    elif landed and workflow.now() >= approval_deadline:
                        # It landed in the owed interval: no further one, as
                        # without a refresh.
                        late_tick = False
                    # A wake a refresh caused too keeps the tick, unless a
                    # transition landed while that refresh was pending.
                    reset_tick = delayed is not None or not refreshed
                    continue
                if refreshed and not (self._is_approved() or self._abandoned):
                    # A wake caused only by a refresh keeps the tick time.
                    reset_tick = False
                    continue
                break
            else:
                approval_ended = "approval wait expired"
            self._end_refresh_park()
        else:
            await workflow.wait_condition(lambda: self._is_approved() or self._abandoned)

        # mctl-agents#420: an approve or abandon signal landing while the final
        # poll's in-flight get_issue_state activity was executing must not be
        # silently discarded just because the wait deadline was crossed.
        # But if the source issue was confirmed closed on GitHub, a late
        # approve must NOT resurrect it.
        if approval_ended is not None:
            if approval_ended == "approval wait expired" and (
                self._is_approved() or self._abandoned
            ):
                pass
            else:
                return DevLoopResult(
                    investigate=investigate_result, implement=None,
                    human_input=human_input_outcome, ended=approval_ended
                )

        if self._abandoned:
            return DevLoopResult(
                investigate=investigate_result,
                implement=None,
                human_input=human_input_outcome,
                ended=f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}",
            )

        # mctl-agents#410: the issue that started this loop can close between
        # the approval signal and this point -- reopened elsewhere,
        # superseded, or resolved directly. Check BEFORE find_proposal_slug
        # and BEFORE the mctl-agents-approve CWFT below, so a closed issue is
        # never spent flipping a proposal to `accepted` (and then
        # implementing it) for a reason that is already gone.
        #
        # workflow.patched: get_issue_state is a brand-new command in every
        # position it could go, so an unpatched (pre-existing) history must
        # take the legacy branch untouched -- inserting it unconditionally
        # would be a command mismatch that wedges every in-flight approved
        # loop on replay, the same hazard slug-scoped-implement's own guard
        # exists to avoid two paragraphs down.
        if workflow.patched("stale-issue-admission"):
            issue_state = await _read_issue_state(issue)
            if issue_state is not None and issue_state.state == "closed":
                return DevLoopResult(
                    investigate=investigate_result,
                    implement=None,
                    approve=None,
                    human_input=human_input_outcome,
                    ended=f"source issue closed ({issue_state.state_reason or 'completed'})",
                )

        # Scoped to this issue's own proposal, not just its repo. Service
        # scoping alone left a same-repo race: two approved loops for the
        # same repo both discovered the full accepted list from their own
        # (stale) gitops clones, claimed overlapping proposals, and their
        # commit-and-push steps rebase-conflicted on each other's
        # .status.yaml (2026-08-28, mctl-portal 79/80 — mctl-agents#203).
        # With the slug pinned, concurrent same-repo loops touch disjoint
        # proposal dirs and the commit step's rebase-retry stays clean.
        #
        # Failing loudly beats falling back to an unscoped run: unscoped,
        # this loop could implement a DIFFERENT accepted proposal in the
        # repo — the exact wrong-proposal hazard scoping exists to prevent.
        # The proposal must exist by now (investigate committed it before
        # this workflow ever reached wait_condition), so a missing slug
        # after retries means agents-state is in a state a human needs to
        # look at anyway.
        # workflow.patched: histories recorded before this change scheduled
        # submit_and_wait directly after the implementer resolve — replaying
        # them through an unconditional find_proposal_slug would be a command
        # mismatch (nondeterminism) that permanently wedges every in-flight
        # approved loop at deploy time. Old histories take the legacy
        # unscoped branch; new executions record the patch marker and get
        # slug scoping. Drop to workflow.deprecate_patch once no pre-patch
        # execution can still be running.
        slug: str | None = None
        approve_result: WorkflowResult | None = None
        implementer_release: ResolvedRelease | None = None
        # Evaluate the atomic-approve patch ONCE, up front, because it also
        # decides the position of the implementer resolve. Histories from the
        # slug-scoped-but-pre-approve era (1.29.2..1.29.4) recorded
        # resolve → slug-lookup → implement; unconditionally moving the
        # resolve after the flip would be a command mismatch that wedges
        # every such in-flight loop on replay (codex P1 round 2, PR #212).
        # patched() returns a stable answer per execution, so both branches
        # below see the same value.
        atomic_approve = workflow.patched("atomic-approve")
        if not atomic_approve:
            # Legacy position: pre-atomic-approve histories resolved the
            # implementer before the slug lookup — keep their command order.
            implementer_release = _require_release("implementer", await _resolve("implementer"))
        if workflow.patched("slug-scoped-implement"):
            issue_number = parse_issue_url(issue.issue_url).number
            slug = await workflow.execute_activity(
                find_proposal_slug,
                args=[target_repo, issue_number],
                start_to_close_timeout=SLUG_LOOKUP_TIMEOUT,
                retry_policy=SLUG_LOOKUP_RETRY_POLICY,
            )
            if not slug:
                raise ApplicationError(
                    f"no proposal dir issue-{issue_number}-* found under "
                    f"agents-state/{target_repo}/proposals on gitops main; "
                    "refusing an unscoped implement run",
                    non_retryable=True,
                )
            # Atomic approve (phase-5 cutover, mctl-agents#150): flip THIS
            # proposal proposed → accepted as an Argo-executed gitops commit,
            # instead of relying on the operator's manual edit. Nested inside
            # the slug-scoped branch because the flip needs the slug, and any
            # execution new enough to record this patch marker records the
            # outer one too; old in-flight histories replay the legacy
            # signal-only path (manual flip stays their affordance). The CWFT
            # is idempotent on already-accepted, so a Temporal retry or a
            # racing manual approve is a successful no-op — but any other
            # failure (missing proposal dir, unexpected status, push failure)
            # stops the loop HERE: proceeding to implement without a durable
            # accepted status would just be a silent no-op run.
            if atomic_approve:
                # Re-check approval immediately before the durable flip
                # (mctlhq/mctl-agents#267, ADR 011). The slug lookup above
                # is a real activity await; a `resume` that changes surface
                # or actor can land in that gap, clearing `_approved` AND
                # `_approver` — without this gate the flip below would
                # commit a gitops approval attributed to "unknown" on the
                # new actor's behalf. Unlike the original park, this wait
                # also observes `_abandoned` and is bounded by
                # APPROVAL_WAIT_DEADLINE — a resumed-but-never-re-approved
                # loop must stay releasable by `abandon` and must expire the
                # way the first park does (#420), not park forever with
                # `terminate` as the only exit. The twin gate before the
                # implement CWFT covers the later gaps (implementer resolve,
                # the flip itself).
                if workflow.patched("work-context-resume"):
                    if self._canonical:
                        # A transition cleared the grant: ask for a fresh one
                        # on the same `we_` (a new attempt), or nobody could
                        # ever decide this loop again.
                        ended = await self._await_canonical_reapproval(
                            issue, target_repo, investigate_result, human_input=human_input_outcome
                        )
                    else:
                        ended = await self._await_reapproval(
                            investigate_result, human_input=human_input_outcome, needs_grant=True
                        )
                    if ended is not None:
                        return ended
                typed = workflow.patched(APPROVAL_FAILURE_OUTCOME_PATCH)
                if self._canonical:
                    # #636: the flip is the delegated operation under the
                    # grant a human decided, with a run token for this `we_`.
                    # No branch below this one is a fallback: every refusal
                    # ends the loop, none reaches the legacy relay.
                    while True:
                        if self._grant_freshness:
                            # #701: never spend a grant bound to bytes that are
                            # no longer the proposal's.
                            stale = await self._ensure_fresh_grant(
                                issue, target_repo, slug, investigate_result, human_input_outcome
                            )
                            if stale is not None:
                                if typed and not stale.ended.startswith(ABANDONED_ENDED_PREFIX):
                                    kind = (
                                        "approval_failed"
                                        if stale.ended == "approval freshness unreadable"
                                        else "approval_refused"
                                    )
                                    return self._approval_ended(
                                        kind, stale.ended, investigate_result, None, human_input_outcome
                                    )
                                return stale
                        approve_result, refused = await self._delegated_approve(target_repo, slug)
                        if not typed:
                            if approve_result is None:
                                return DevLoopResult(
                                    investigate=investigate_result,
                                    implement=None,
                                    human_input=human_input_outcome,
                                    ended=refused,
                                )
                            break
                        if approve_result is not None and approve_result.succeeded:
                            break
                        # Failed or refused: a provably stale grant is re-asked
                        # on the same `we_`; anything else ends the loop Failed.
                        code = self._approve_refusal_code
                        maybe_stale = approve_result is not None or any(
                            c in code.lower() for c in STALE_GRANT_REFUSAL_CODES
                        )
                        fresh = await self._supersede_grant_if_stale(target_repo, slug) if maybe_stale else "fresh"
                        if fresh == "superseded":
                            reasked = await self._await_canonical_reapproval(
                                issue, target_repo, investigate_result, human_input=human_input_outcome
                            )
                            if reasked is not None:
                                return reasked
                            continue
                        if fresh == "capped":
                            return self._approval_ended(
                                "approval_refused",
                                "approval superseded too many times",
                                investigate_result,
                                approve_result,
                                human_input_outcome,
                            )
                        if approve_result is None:
                            unavailable = refused.startswith("approve flip unavailable")
                            kind = "approval_failed" if unavailable else "approval_refused"
                            return self._approval_ended(
                                kind, refused, investigate_result, None, human_input_outcome
                            )
                        return self._approval_ended(
                            "approval_failed",
                            f"approve flip ended {approve_result.phase}",
                            investigate_result,
                            approve_result,
                            human_input_outcome,
                        )
                else:
                    approve_result = await _run_cwft(
                        "mctl-agents-approve",
                        {
                            "service": target_repo,
                            "slug": slug,
                            "approver": self._approver or "unknown",
                        },
                        step_timeout=APPROVE_STEP_TIMEOUT,
                    )
                # No record_execution here: the executions ledger is for
                # SDK-backed agent runs (see docs/agent-inventory.yaml), and
                # this deterministic flip is already triply audited — the
                # .status.yaml approval block, the gitops commit message,
                # and this workflow's own history all carry the approver.
                if not approve_result.succeeded:
                    if typed and not self._canonical:
                        return self._approval_ended(
                            "approval_failed",
                            f"approve flip ended {approve_result.phase}",
                            investigate_result,
                            approve_result,
                            human_input_outcome,
                        )
                    return DevLoopResult(
                        investigate=investigate_result,
                        implement=None,
                        approve=approve_result,
                        human_input=human_input_outcome,
                        ended=f"approve flip ended {approve_result.phase}",
                    )
        if self._canonical:
            # The grant is spent and the proposal is accepted: this loop's
            # `we_` ends here with the phase the investigator's run had.
            await self._end_canonical_execution(self._canonical_end_phase or "Failed")
        if atomic_approve:
            # Resolve the implementer only AFTER the approval flip is
            # durable: _resolve can fail permanently (registry outage
            # outlasting its five retries), and if that happened before the
            # flip, the operator's approval would evaporate with the failed
            # workflow (codex P1 on PR #212). The reverse case — the gate
            # below failing AFTER the flip — leaves an accepted proposal
            # that never implements. Recovery is to publish the missing
            # release and re-add the intake label: ALLOW_DUPLICATE_FAILED_ONLY
            # lets the issue start again, and the approve CWFT is a no-op on
            # an already-accepted proposal. It is a restart, not a resume —
            # the new run re-investigates and waits for a fresh approve
            # signal, and if the issue TITLE changed in between, the
            # investigator derives a different slug and find_proposal_slug
            # then refuses the ambiguous issue-<N>-* match (codex P2). Both
            # are acceptable for a misconfiguration that should not happen
            # once every release refreshes the registry, and neither is
            # silent. Pre-atomic-approve histories already resolved above,
            # in their recorded position.
            implementer_release = _require_release("implementer", await _resolve("implementer"))
        #
        # Depends on mctl-gitops's cwft-mctl-agents-implement.yaml already
        # declaring this `service` parameter and threading it to
        # `run_implementer.py --service <value>` — verified directly
        # (not assumed) as of this comment: see
        # cwft-mctl-agents-implement.yaml's `arguments.parameters` (name:
        # service) and its `implement-proposals` step, which does
        # `[ -n "$WORKFLOW_SERVICE" ] && set -- "$@" --service "$WORKFLOW_SERVICE"`
        # before invoking run_implementer.py. mctl-agents' CI can't check
        # this out to assert it directly (mctl-gitops is a sibling repo), so
        # if that CWFT is ever changed to drop/rename the parameter, this
        # scoping silently reverts to today's unscoped behavior with no
        # error on this side.
        implement_params: dict[str, str] = {"service": target_repo}
        if slug:
            implement_params["slug"] = slug
        if implementer_release and implementer_release.image_ref:
            implement_params["agent_image"] = implementer_release.image_ref
            implement_params["agent_version"] = f"implementer@{implementer_release.version}"
        # This loop's ids (mctlhq/mctl-agents#505, owner decision 4 on
        # mctlhq/.github#50), added before `_implement`'s pre-start requeue
        # loop so every requeued attempt carries the same values. See
        # `_launch_correlation` for the patch gate and why `work_item_id` is
        # omitted rather than sent empty.
        implement_params.update(self._launch_correlation())

        # Re-check approval immediately before implementing (mctlhq/mctl-
        # agents#267, ADR 011) — the twin of the gate before the approve
        # flip above. That one closes the slug-lookup gap so a resume cannot
        # produce an "unknown"-attributed flip; this one closes the
        # remaining gaps (the flip itself and the implementer resolve are
        # both real activity awaits), so a resume landing after the flip
        # still forces re-approval before any implementer is released.
        # Same abandon/deadline semantics as its twin — see the comment
        # there and #420.
        if workflow.patched("work-context-resume"):
            if self._canonical:
                # #636: a transition after the flip cleared the decision, and
                # a login (or a bare signal) is never the authority that
                # releases the implementer: a human decides a fresh grant.
                ended = await self._await_canonical_reapproval(
                    issue, target_repo, investigate_result,
                    approve=approve_result, human_input=human_input_outcome, after_flip=True,
                )
            else:
                ended = await self._await_reapproval(
                    investigate_result, approve=approve_result, human_input=human_input_outcome
                )
            if ended is not None:
                return ended

        # No approval gate is left from here on: a resume delivered from now
        # (mctlhq/mctl-agents#461) has no decision to wait for.
        self._deferred_resume_contract = workflow.patched(DEFERRED_RESUME_PATCH)
        self._gates_passed = True
        implement_result = await self._implement(implementer_release, implement_params, target_repo)

        # mctl-agents#420: an abandon signal arriving while _implement was running
        # ends the loop immediately without entering the merge watch or deploy stages.
        if self._abandoned:
            return DevLoopResult(
                investigate=investigate_result,
                implement=implement_result,
                approve=approve_result,
                human_input=human_input_outcome,
                ended=f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}",
            )

        # Stage 6.1 merge detection (ADR-006, #214): watch the implement PR
        # until it merges/closes, bounded by MERGE_WATCH_DEADLINE. Requires
        # the slug (the PR is resolved from this proposal's .status.yaml);
        # any execution new enough to record this marker also recorded
        # slug-scoped-implement, so slug is set whenever the branch is taken.
        outcome = _WatchOutcome(last=None)
        if workflow.patched("merge-detection") and implement_result.succeeded and slug:
            outcome = await self._watch_pr(target_repo, slug)
            if outcome.resume is not None:
                # The watch's own history grew large enough to hop
                # (mctl-agents#404 v2). `_watch_pr` never re-runs investigate,
                # approve or implement, so their results have to be carried
                # here -- `_watch_pr` itself has no view of them. Deliveries
                # first: an unbound one is carried, not dropped (#461).
                await self._settle_deliveries(hopping=True)
                resume = self._carry_work_context(
                    dataclasses.replace(
                        outcome.resume,
                        investigate=investigate_result,
                        implement=implement_result,
                        approve=approve_result,
                        implement_state=self._implement_state,
                        approver=self._approver,
                        human_input=human_input_outcome,
                    )
                )
                workflow.continue_as_new(
                    IssueRef(issue_url=issue.issue_url, work_item_id=issue.work_item_id, resume=resume),
                )

        return await self._finish_after_watch(
            target_repo=target_repo,
            investigate_result=investigate_result,
            implement_result=implement_result,
            approve_result=approve_result,
            human_input_outcome=human_input_outcome,
            outcome=outcome,
        )

    def _carry_work_context(self, resume: MergeWatchResume) -> MergeWatchResume:
        """Fold the work-context instance state into a hop's resume record
        (mctlhq/mctl-agents#267) — the counterpart of the rehydration block
        in `_resume_merge_watch`, kept in one place so the two hop sites
        cannot drift."""
        return dataclasses.replace(
            resume,
            work_item_id=self._work_item_id,
            executions=tuple(self._executions),
            seen_execution_ids=tuple(sorted(self._seen_execution_ids)),
            current_surface=self._current_surface,
            current_actor=self._current_actor,
            resume_rejections=tuple(self._resume_rejections),
            resume_pending=self._resume_pending,
            accepted_request_ids=tuple(sorted(self._accepted_request_ids)),
            open_deliveries=tuple(self._open_deliveries[rid] for rid in sorted(self._open_deliveries)),
            deferred_resume_contract=self._deferred_resume_contract,
            feedback_done=tuple(sorted(self._feedback_done)),
            pending_feedback=self._pending_feedback,
            canonical_open=self._canonical_open,
            canonical_execution=self._canonical_execution,
            canonical_pending_phase=self._canonical_pending_phase,
            canonical_end_phase=self._canonical_end_phase,
            own_engine_ref=self._own_engine_ref,
        )

    def _rehydrate_work_context(self, resume: MergeWatchResume) -> None:
        """The counterpart of `_carry_work_context`: restore the carried
        binding, then re-apply whatever `resume` signals delivered in the
        continue_as_new gap recorded against __init__'s empty state —
        re-deriving sequence and transition against the carried baseline,
        and re-checking the two guards the empty state made vacuous
        (work-item-mismatch, resume-already-pending).

        A transitioning gap resume also cleared `_approved`, which
        `_resume_merge_watch` has already force-set back to True before
        calling this — deliberately harmless: a continued run reaches no
        approval gate (investigate/approve/implement never re-run), so the
        cleared approval has nothing left to gate."""
        gap_work_item_id = self._work_item_id
        gap_executions = self._executions
        gap_rejections = self._resume_rejections
        self._work_item_id = resume.work_item_id or self._work_item_id
        self._executions = list(resume.executions)
        self._seen_execution_ids = set(resume.seen_execution_ids)
        self._current_surface = resume.current_surface
        self._current_actor = resume.current_actor
        self._resume_rejections = list(resume.resume_rejections)
        # Not OR-ed with the gap value: the only pre-rehydration setter is a
        # gap resume, and the loop below re-derives the pending window for
        # the gap executions it actually ACCEPTS — a rejected (foreign) gap
        # resume must not leave its window open.
        self._resume_pending = resume.resume_pending
        # Deliveries (#461) need no gap re-check: the Update's validator
        # defers until `_initialized`, so none was accepted in the gap.
        self._accepted_request_ids = set(resume.accepted_request_ids)
        self._open_deliveries = {d.delivery.execution_request_id: d for d in resume.open_deliveries}
        # Restored exactly as carried; an inconsistency with `open_deliveries`
        # is shown by `contract_state`, not silently dropped.
        self._feedback_done = set(resume.feedback_done)
        self._pending_feedback = tuple(resume.pending_feedback)
        # The own `we_` (#636), as the previous run left it. Plain
        # assignments: no signal or delivery in the gap touches these.
        self._canonical_open = resume.canonical_open
        self._canonical_execution = resume.canonical_execution
        self._canonical_pending_phase = resume.canonical_pending_phase
        self._canonical_end_phase = resume.canonical_end_phase
        self._own_engine_ref = resume.own_engine_ref
        # A gap `resume` ran against an EMPTY binding, so the
        # work-item-mismatch guard was vacuous for it: a resume naming a
        # foreign work item was accepted there. Re-applying it here would
        # graft the foreign execution onto the carried work item — reject
        # it now, with the same reason the guard gives when the binding is
        # in place.
        gap_is_foreign = bool(
            gap_work_item_id and self._work_item_id and gap_work_item_id != self._work_item_id
        )
        for execution in gap_executions:
            if gap_is_foreign:
                self._reject_resume(execution.execution_id, gap_work_item_id, "work-item-mismatch")
                continue
            if execution.execution_id in self._seen_execution_ids:
                continue
            # The other guard the empty gap state made vacuous: the carried
            # record may say one accepted resume is still awaiting fresh
            # approval, and a gap resume must be rejected against that
            # window exactly as `resume` itself would have rejected it a
            # second earlier or later.
            if self._resume_pending:
                self._reject_resume(
                    execution.execution_id, self._work_item_id, "resume-already-pending"
                )
                continue
            self._seen_execution_ids.add(execution.execution_id)
            transition = (
                execution.surface != self._current_surface or execution.actor != self._current_actor
            )
            self._executions.append(
                dataclasses.replace(
                    execution,
                    sequence=len(self._executions) + 1,
                    surface_transition=transition,
                )
            )
            if execution.surface.kind:
                self._current_surface = execution.surface
            if execution.actor.kind:
                self._current_actor = execution.actor
            if transition:
                self._resume_pending = True
        for rejection in gap_rejections:
            if not any(
                r.execution_id == rejection.execution_id and r.reason == rejection.reason
                for r in self._resume_rejections
            ):
                self._resume_rejections.append(rejection)

    async def _resume_merge_watch(self, issue: IssueRef) -> DevLoopResult:
        """Continue a merge watch that hopped via continue_as_new
        (mctl-agents#404 v2).

        Rehydrates every piece of instance state carried in `issue.resume`
        BEFORE the first await, so all four `@workflow.query` handlers
        answer correctly from the very first workflow task of this run --
        including `_abandoned`/`_abandon_reason`, re-checked here so an
        `abandon` observed by the previous run still ends the watch instead
        of being silently lost at the continue_as_new boundary.

        Never re-runs investigate, the approval park, the stale-issue
        admission check, `find_proposal_slug`, the approve CWFT or the
        implement submit -- their results are already in `issue.resume`,
        produced by an earlier run of this same watch.
        """
        resume = issue.resume
        assert resume is not None  # only called when it is (see `run`)  # noqa: S101
        target_repo = _target_repo(issue)

        self._implement_state = resume.implement_state
        self._cadence = CADENCE if resume.fast_cadence else LEGACY_CADENCE
        self._shepherd_in_loop = resume.shepherd_in_loop
        self._approved = True
        self._approver = resume.approver
        self._owned_entity_id = resume.owned_entity_id
        self._owner_epoch = resume.owner_epoch
        self._owned_head_sha = resume.owned_head_sha
        self._poll_index_for_heartbeat = resume.poll_index_for_heartbeat
        self._claim_refused = resume.claim_refused
        self._claim_refused_until_poll = resume.claim_refused_until_poll
        self._refused_by_type = resume.refused_by_type
        self._refused_by_id = resume.refused_by_id
        self._refusals_observed = resume.refusals_observed
        self._unknown_acquires = resume.unknown_acquires
        self._unknown_progress = resume.unknown_progress
        self._unknown_heartbeats = resume.unknown_heartbeats
        self._proposal_ref = resume.proposal_ref
        self._policy_ref = resume.policy_ref
        self._merge_gate_execution_id = resume.merge_gate_execution_id
        self._merge_gate_trace_id = resume.merge_gate_trace_id
        self._gate_settled_head = resume.merge_gate_settled_head
        self._gate_ran_head = resume.gate_ran_head
        self._last_lifecycle_op = resume.last_lifecycle_op
        self._last_lifecycle_op_landed = resume.last_lifecycle_op_landed
        self._claim_abandoned = resume.claim_abandoned
        # Re-checked before the first sleep of this run (`_watch_pr`'s own
        # first statement observes `_abandoned`): a signal that landed in
        # the previous run, or in the instant between the hop decision and
        # this run starting, still ends the watch. `resume.abandoned` is
        # always `False` by construction (`_merge_watch_hop_suggested`
        # never fires once `_abandoned` is set, so a resume record can
        # never carry `abandoned=True`) -- OR it in rather than assigning,
        # so an `abandon` signal delivered in the continue_as_new gap
        # (applied before `initialize_workflow` per temporalio's job
        # ordering) is never clobbered by this rehydration.
        self._abandoned = self._abandoned or resume.abandoned
        if self._abandoned and not self._abandon_reason:
            self._abandon_reason = resume.abandon_reason or "abandoned by operator"

        # Work-context binding (#267): same clobber hazard as `abandoned`
        # above — a `resume` signal delivered in the continue_as_new gap ran
        # against __init__'s empty state before this method did.
        self._rehydrate_work_context(resume)
        # A continued run is past every approval gate (it never re-runs
        # them), and from here its state is whole: the Update validator may
        # decide, and the deliveries the previous run left open resume
        # waiting for their fulfilment (#461).
        self._deferred_resume_contract = resume.deferred_resume_contract
        self._last_pr = resume.last_pr
        self._gates_passed = True
        self._initialized = True
        for rid in sorted(self._open_deliveries):
            self._start_delivery(self._open_deliveries[rid])
        # The own `we_` is still open only when the previous run's end of it
        # did not land: try again now rather than when the watch ends, which
        # can be days away, since it blocks the work item until it ends. A
        # record from before these fields existed carries it closed, so this
        # schedules nothing on such a history. Still pending after this,
        # `run`'s exit (or the next hop) keeps it.
        if self._canonical_open:
            await self._end_canonical_execution(
                self._canonical_pending_phase or self._canonical_end_phase or "Failed"
            )

        outcome = await self._watch_pr(resume.service, resume.slug, resume=resume)
        if outcome.resume is not None:
            await self._settle_deliveries(hopping=True)
            next_resume = self._carry_work_context(
                dataclasses.replace(
                    outcome.resume,
                    investigate=resume.investigate,
                    implement=resume.implement,
                    approve=resume.approve,
                    implement_state=self._implement_state,
                    approver=self._approver,
                    human_input=resume.human_input,
                )
            )
            workflow.continue_as_new(
                IssueRef(issue_url=issue.issue_url, work_item_id=issue.work_item_id, resume=next_resume),
            )

        investigate_result = resume.investigate
        # A resume record is only ever built after investigate has already
        # succeeded (run() only reaches _watch_pr past that point), so this
        # is always set in practice -- asserted so the type checker (and a
        # reader) can see the invariant rather than infer it.
        assert investigate_result is not None  # noqa: S101
        return await self._finish_after_watch(
            target_repo=target_repo,
            investigate_result=investigate_result,
            implement_result=resume.implement,
            approve_result=resume.approve,
            human_input_outcome=resume.human_input,
            outcome=outcome,
        )

    async def _finish_after_watch(
        self,
        *,
        target_repo: str,
        investigate_result: WorkflowResult,
        implement_result: WorkflowResult | None,
        approve_result: WorkflowResult | None,
        human_input_outcome: HumanInputOutcome | None,
        outcome: _WatchOutcome,
    ) -> DevLoopResult:
        """Shared tail of `run`/`_resume_merge_watch`: deploy observation,
        incident watch, and the final `DevLoopResult` -- reached whether or
        not the merge watch hopped across a continue_as_new boundary along
        the way (mctl-agents#404 v2). Identical to the pre-#404-v2 tail of
        `run`, just factored out so the resume path does not duplicate it.
        """
        reconcile = outcome.watch_end == WATCH_END_RECONCILE_REQUIRED
        # Gate the stages below through `pr_state`, never an early return: all
        # three `workflow.patched` calls stay evaluated on every path.
        pr_state = None if reconcile else outcome.last

        # Stages 6.2/6.3 (ADR-006, #215): only a merged PR produces a
        # release to observe. A closed-unmerged or still-open PR ends the
        # loop here, exactly as before.
        # Stage 6.4's window opens HERE, not after the deploy observation:
        # _observe_deploy can block for over an hour, and a rollout that
        # breaks the app does it immediately — those incidents fire while
        # the observation is still running, and a window opened afterwards
        # would miss exactly the ones worth catching (agy P2).
        watch_since = workflow.now().isoformat().replace("+00:00", "Z")
        deploy: DeployObservation | None = None
        if (
            workflow.patched("deploy-observation")
            and pr_state is not None
            and pr_state.merged
        ):
            deploy = await self._observe_deploy(target_repo, pr_state)

        # mctl-agents#809: bind the landed merge commit to the security
        # remediation attempt this DevLoop owns, if any. Bounded retries, and a
        # failure only logs: the verifier sweep re-binds from the occurrence side.
        security: list[dict[str, str]] | None = None
        if (
            workflow.patched("security-record-landed")
            and pr_state is not None
            and pr_state.merged
            and pr_state.merge_commit
        ):
            security = await self._record_security_landed(target_repo, pr_state)

        # Stage 6.4 (ADR-006, #216): only worth asking when something
        # actually rolled out. no-release/no-target mean nothing shipped,
        # so any incident in the window belongs to someone else.
        incidents: IncidentWatch | None = None
        if (
            workflow.patched("incident-watch")
            and deploy is not None
            and deploy.outcome in ("healthy", "unverified")
            and deploy.app
        ):
            incidents = await self._watch_incidents(deploy.app, watch_since)

        if reconcile:
            ended = outcome.ended or MERGE_WATCH_RECONCILE_ENDED_FALLBACK
            workflow.logger.warning(
                "MERGE_WATCH_RECONCILE_REQUIRED repo=%s workflow=%s ended=%s record=%s",
                target_repo,
                workflow.info().workflow_id,
                ended,
                outcome.reconcile_record,
            )
        else:
            ended = f"{ABANDONED_ENDED_PREFIX}{self._abandon_reason}" if self._abandoned else outcome.ended

        return DevLoopResult(
            investigate=investigate_result,
            implement=implement_result,
            approve=approve_result,
            pr=pr_state,
            deploy=deploy,
            incidents=incidents,
            human_input=human_input_outcome,
            security=security,
            # mctl-agents#420: an `abandon` signal delivered during the merge
            # watch cuts _watch_pr short (its own `while` condition observes
            # `_abandoned`) rather than raising, so the only place left to
            # record it is here, on the result the watch's caller returns.
            # Correct across a hop too: `_abandoned`/`_abandon_reason` are
            # rehydrated by `_resume_merge_watch` before this is ever
            # reached (mctl-agents#404 v2). Abandon takes precedence over
            # `outcome.ended` (mctlhq/mctl-agents#516's terminal-proposal
            # exit): the two cannot both actually happen -- `_watch_pr`'s own
            # `while` condition exits on `_abandoned` before its terminal
            # check ever runs -- but if a future change made them race, an
            # operator's explicit abandon should still be what the result
            # reports.
            # A reconcile-required end takes precedence over abandon.
            ended=ended,
            outcome=MERGE_WATCH_RECONCILE_REQUIRED_OUTCOME if reconcile else "",
            watch_end=outcome.watch_end,
            last_observed_pr=outcome.last if reconcile else None,
            reconcile_record=outcome.reconcile_record if reconcile else "",
        )

    async def _record_security_landed(self, target_repo: str, pr_state: PRState) -> list[dict[str, str]] | None:
        try:
            return await workflow.execute_activity(
                security_record_landed,
                args=[workflow.info().workflow_id, target_repo, pr_state.pr_url or "", pr_state.merge_commit or ""],
                start_to_close_timeout=SECURITY_LANDED_TIMEOUT,
                retry_policy=SECURITY_LANDED_RETRY_POLICY,
            )
        except ActivityError:
            workflow.logger.warning("security_record_landed failed after retries; the verifier sweep will re-bind")
            return None

    def _launch_correlation(self) -> dict[str, str]:
        """This loop's ids, for a CWFT that declares them (#505).

        Empty for an execution whose history predates the marker:
        `workflow.patched` memoises per id (tests/test_patch_memoization.py),
        so such a loop keeps submitting exactly the params it recorded for
        the rest of its life, including a merge watch that outlives the
        deploy by up to MERGE_WATCH_DEADLINE.

        `workflow.info()` schedules no command, so this adds nothing to
        history beyond the marker itself.
        """
        if not workflow.patched(LAUNCH_CORRELATION_PATCH):
            return {}
        info = workflow.info()
        correlation = {
            "temporal_workflow_id": info.workflow_id,
            "temporal_run_id": info.run_id,
        }
        if self._work_item_id:
            correlation["work_item_id"] = self._work_item_id
        return correlation

    async def _implement(
        self,
        implementer_release: ResolvedRelease | None,
        params: dict[str, str],
        target_repo: str,
    ) -> WorkflowResult:
        """Submit the implementer, requeue pre-start failures, fail loudly.

        Before #395 this was one submit whose result was recorded and then
        carried to the end of the loop: an implementer that never ran and
        one that ran and failed both ended the workflow as Completed with
        `implement.phase == "Failed"`. On 2026-09-19 six such loops read as
        success while six approved proposals sat untouched.

        Now the outcome is classified (implement_outcome.py) and:

        - `pre_start` is resubmitted, up to MAX_PRESTART_REQUEUES, without
          counting an implementation attempt — nothing was attempted;
        - `execution` and `finalization` fail the workflow with a typed
          ApplicationError carrying the result, so the loop's terminal
          status is the truth and a human is pointed at the right layer.

        Guarded by `implement-outcome`: an execution that predates the
        marker keeps the recorded behaviour (single submit, Completed).
        """
        requeues = 0
        while True:
            self._implement_state = ImplementExecutionState(
                stage="implementer",
                queued_at=workflow.now().isoformat().replace("+00:00", "Z"),
                prestart_requeues=requeues,
            )
            result = await _run_cwft(IMPLEMENTATION_OPERATION, params)

            # classify() and render_pre_start_reason() are pure lookups over
            # `result` — no workflow command is issued — so computing them
            # here is safe. What must NOT move is `_record`'s activity
            # relative to `workflow.patched("implement-outcome")` below: every
            # workflow already past this point has that activity recorded in
            # history BEFORE the patch marker, and reordering them makes
            # replay diverge from history and wedges the workflow.
            outcome: Outcome = classify(
                result.phase,
                implementer_ran=result.implementer_ran,
                implementer_phase=result.implementer_phase,
                finalization_phase=result.finalization_phase,
            )
            # Only meaningful alongside a pre_start verdict: render() maps
            # `None` to "unknown", so a success/execution/finalization
            # outcome must not be given a reason it never had.
            reason = render_pre_start_reason(result.pre_start_reason) if outcome == "pre_start" else None
            await _record(
                "implementer", implementer_release, result, target_repo, outcome=outcome, pre_start_reason=reason
            )

            if not workflow.patched("implement-outcome"):
                return result

            self._implement_state = dataclasses.replace(
                self._implement_state, outcome=outcome, pre_start_reason=reason
            )

            if outcome == "success":
                return result
            if outcome == "pre_start" and requeues < MAX_PRESTART_REQUEUES:
                requeues += 1
                workflow.logger.warning(
                    "implementer for %s never started (%s, %s, %s); requeueing %d/%d without "
                    "counting an attempt",
                    target_repo,
                    result.workflow_name,
                    result.phase,
                    reason,
                    requeues,
                    MAX_PRESTART_REQUEUES,
                )
                await workflow.sleep(PRESTART_REQUEUE_BACKOFF)
                continue

            error_type = {
                "pre_start": "ImplementationNotStarted",
                "execution": "ImplementationFailed",
                "finalization": "ImplementationFinalizationFailed",
            }[outcome]
            raise ApplicationError(
                f"implementation of {target_repo} ended {result.phase} ({outcome}) in Argo "
                f"workflow {result.workflow_name}"
                + (f" after {requeues} pre-start requeues" if requeues else "")
                + (f" ({reason})" if outcome == "pre_start" else "")
                + (
                    f": {finalization_evidence(result.finalization_phase)}"
                    if outcome == "finalization"
                    else ""
                ),
                result,
                type=error_type,
                non_retryable=True,
            )

    async def _watch_incidents(self, service: str, since: str) -> IncidentWatch:
        """Collect incidents raised against ``service`` during the window.

        Observational and terminal: whatever it finds lands in the result
        for a human to read. No remediation, no rollback, and no failing
        the workflow — by this point implement, the merge and the rollout
        have all already happened, and an incident here is information
        about the platform, not about this loop's success.
        """
        deadline = workflow.now() + INCIDENT_WATCH_WINDOW
        # Derived, not the constant: `since` predates the deploy
        # observation, which can add an hour of its own, so reporting a
        # flat 30 would understate the span these incidents were drawn
        # from (claude P2).
        try:
            window_minutes = int((deadline - _as_utc(since)).total_seconds() // 60)
        except (ValueError, TypeError):
            window_minutes = int(INCIDENT_WATCH_WINDOW.total_seconds() // 60)
        seen: dict[str, Incident] = {}
        truncated = False
        detail: str | None = None
        while workflow.now() < deadline:
            await workflow.sleep(INCIDENT_POLL_INTERVAL)
            try:
                result: IncidentQueryResult = await workflow.execute_activity(
                    list_service_incidents,
                    args=[service, since],
                    start_to_close_timeout=DEPLOY_READ_TIMEOUT,
                    retry_policy=DEPLOY_READ_RETRY_POLICY,
                )
            except ActivityError as exc:
                # Keep watching: one failed read must not discard the
                # incidents already collected, nor end the window early.
                detail = f"at least one incident read failed: {exc.cause!r}"
                workflow.logger.warning(
                    "incident read failed for %s — continuing the watch: %r", service, exc.cause
                )
                continue
            truncated = truncated or result.truncated
            for incident in result.incidents:
                # Deduplicated by id across polls: an incident firing for
                # the whole window would otherwise be reported once per
                # poll. First sighting wins, so the recorded status is the
                # one it had when this loop first saw it.
                seen.setdefault(incident.id, incident)
        if seen:
            workflow.logger.warning(
                "incident watch for %s saw %d incident(s) within %d minute(s) "
                "of the rollout",
                service,
                len(seen),
                window_minutes,
            )
        return IncidentWatch(
            watched=True,
            service=service,
            window_minutes=window_minutes,
            since=since,
            incidents=list(seen.values()),
            truncated=truncated,
            detail=detail,
        )

    async def _observe_deploy(self, service: str, pr_state: PRState) -> DeployObservation:
        """Watch this merge's release land, then verify the rollout (#215).

        Read-only and non-fatal by construction: every unhappy path
        returns a DeployObservation describing what was seen. implement
        already succeeded and the PR already merged — an unobserved deploy
        must not turn that into a failed workflow, and this loop has no
        rollback to offer (wft-rollback-service stays human-invoked).
        """
        repo = pr_state.repo or f"mctlhq/{service}"
        try:
            target: DeployTarget | None = await workflow.execute_activity(
                resolve_deploy_target,
                args=[repo],
                start_to_close_timeout=DEPLOY_READ_TIMEOUT,
                retry_policy=DEPLOY_READ_RETRY_POLICY,
            )
        except ActivityError as exc:
            return DeployObservation(
                outcome="unverified",
                detail=f"could not resolve the deploy target for {repo}: {exc.cause!r}",
            )
        if target is None:
            return DeployObservation(
                outcome="no-target",
                detail=f"{repo} releases deploy no application",
            )

        # merged_at is absent on PRStates recorded before the field
        # existed; the merge commit is still minutes old at worst here, so
        # anchoring on "now" only risks missing a release cut in the same
        # instant, which the next poll picks up anyway.
        after = pr_state.merged_at or workflow.now().isoformat().replace("+00:00", "Z")
        release, failure = await self._await_release(repo, after)
        if failure is not None:
            # A broken read is not the same as nothing being released, and
            # labelling it no-release would hide a defect behind an
            # outcome that reads as normal (agy P2).
            return DeployObservation(
                outcome="unverified",
                team=target.team,
                app=target.app,
                detail=failure,
            )
        if release is None:
            return DeployObservation(
                outcome="no-release",
                team=target.team,
                app=target.app,
                detail=f"no release published for {repo} within {RELEASE_LOOKUP_DEADLINE}",
            )
        return await self._verify_rollout(target, release)

    async def _await_release(self, repo: str, after: str) -> tuple[ReleaseInfo | None, str | None]:
        """Poll until release-please publishes a release newer than ``after``.

        Returns (release, failure). A failure string means the lookup
        itself broke; the caller must not read that as "nothing was
        released", which is what a bare None would have looked like.
        """
        deadline = workflow.now() + RELEASE_LOOKUP_DEADLINE
        while workflow.now() < deadline:
            try:
                release: ReleaseInfo | None = await workflow.execute_activity(
                    get_release_after,
                    args=[repo, after],
                    start_to_close_timeout=DEPLOY_READ_TIMEOUT,
                    retry_policy=DEPLOY_READ_RETRY_POLICY,
                )
            except ActivityError as exc:
                if not _is_transient(exc):
                    workflow.logger.warning(
                        "release lookup for %s failed with a non-transient error — "
                        "giving up on the release watch: %r",
                        repo,
                        exc.cause,
                    )
                    return None, f"release lookup failed with a non-transient error: {exc.cause!r}"
                workflow.logger.warning(
                    "release lookup failed for %s — retrying next interval: %r", repo, exc.cause
                )
                await workflow.sleep(RELEASE_POLL_INTERVAL)
                continue
            if release is not None:
                return release, None
            await workflow.sleep(RELEASE_POLL_INTERVAL)
        return None, None

    async def _verify_rollout(self, target: DeployTarget, release: ReleaseInfo) -> DeployObservation:
        """Wait until the app reports Synced/Healthy on the released tag."""
        deadline = workflow.now() + DEPLOY_VERIFY_DEADLINE
        last: DeployStatus | None = None
        polls_without_app = 0
        while workflow.now() < deadline:
            try:
                status: DeployStatus = await workflow.execute_activity(
                    get_deploy_status,
                    args=[target.team, target.app],
                    start_to_close_timeout=DEPLOY_READ_TIMEOUT,
                    retry_policy=DEPLOY_READ_RETRY_POLICY,
                )
            except ActivityError as exc:
                if not _is_transient(exc):
                    return DeployObservation(
                        outcome="unverified",
                        team=target.team,
                        app=target.app,
                        release_tag=release.tag,
                        detail=f"deploy status read failed with a non-transient error: {exc.cause!r}",
                    )
                workflow.logger.warning(
                    "deploy status read failed for %s/%s — retrying next interval: %r",
                    target.team,
                    target.app,
                    exc.cause,
                )
                await workflow.sleep(DEPLOY_POLL_INTERVAL)
                continue
            if not status.found:
                # A PR can introduce a NEW application, which ArgoCD only
                # registers a little after the release lands (app-of-apps)
                # — so this is a pending state at first, not a verdict
                # (agy P2). Still bounded: after the grace polls a name
                # that resolves to nothing is a wrong name, and waiting
                # out the full deadline would only delay the same answer.
                polls_without_app += 1
                if polls_without_app >= NEW_APP_GRACE_POLLS:
                    return DeployObservation(
                        outcome="unverified",
                        team=target.team,
                        app=target.app,
                        release_tag=release.tag,
                        detail=(
                            f"no ArgoCD application {target.team}/{target.app} after "
                            f"{polls_without_app} polls"
                        ),
                    )
                await workflow.sleep(DEPLOY_POLL_INTERVAL)
                continue
            polls_without_app = 0
            last = status
            # mctl-api resolves no service record — and therefore no image
            # tag — for platform applications such as mctl-api itself.
            # Waiting for a tag that will never be reported would make
            # every such loop time out, so sync+health is the signal there.
            if status.image_tag is not None:
                landed = status.image_tag == release.tag
            else:
                # No service record, so no tag to compare (mctl-api's own
                # platform application). Healthy/Synced alone would be
                # satisfied by the state the app was ALREADY in before this
                # release synced, so the first poll would report success
                # without anything having happened (claude P3). ArgoCD's
                # own updatedAt is the freshness signal: it must be at
                # least as new as the release we are waiting for.
                landed = _at_or_after(status.updated_at, release.published_at)
            if landed and status.health == "Healthy" and status.sync_status == "Synced":
                return DeployObservation(
                    outcome="healthy",
                    team=target.team,
                    app=target.app,
                    release_tag=release.tag,
                    image_tag=status.image_tag,
                    health=status.health,
                    sync_status=status.sync_status,
                )
            await workflow.sleep(DEPLOY_POLL_INTERVAL)
        return DeployObservation(
            outcome="unverified",
            team=target.team,
            app=target.app,
            release_tag=release.tag,
            image_tag=last.image_tag if last else None,
            health=last.health if last else None,
            sync_status=last.sync_status if last else None,
            detail=f"still not Synced/Healthy on {release.tag} after {DEPLOY_VERIFY_DEADLINE}",
        )

    async def _shepherd_tick(self, service: str, slug: str) -> None:
        """One in-loop shepherd run for exactly this proposal (#213).

        The same one-shot the cron ran, scoped to service+slug (which puts
        run_shepherd in targeted mode, bypassing the ownership filter). A
        failed tick is logged, not raised: the watch itself is the durable
        part, and the next boundary retries.
        """
        try:
            # Pin the released shepherd image exactly like the
            # investigate/implement steps do, so a promotion or rollback in
            # the agent registry reaches in-loop ticks too — otherwise
            # DevLoop-owned proposals would silently run the CWFT's
            # baked-in default while cron-driven ones ran the intended
            # release.
            shepherd_release = _require_release("shepherd", await _resolve("shepherd"))
            tick_params = {"service": service, "slug": slug}
            if shepherd_release and shepherd_release.image_ref:
                tick_params["agent_image"] = shepherd_release.image_ref
                tick_params["agent_version"] = f"shepherd@{shepherd_release.version}"
            # This loop's ids (mctlhq/mctl-agents#505); see
            # `_launch_correlation` for the patch gate.
            tick_params.update(self._launch_correlation())
            tick_result = await _run_cwft("mctl-agents-shepherd", tick_params)
            await _record("shepherd", shepherd_release, tick_result, service)
        except ActivityError as exc:
            workflow.logger.warning(
                "in-loop shepherd tick failed for %s/%s — the watch "
                "continues: %r",
                service,
                slug,
                exc.cause,
            )
        except ApplicationError as exc:
            if exc.type != "AgentReleaseMissing":
                raise
            # The watch gated this before claiming ownership, so getting
            # here means the pin disappeared mid-watch (a rollback that
            # unpublished the row). Not fatal at this point: the loop is
            # already the owner, and tearing it down would abandon merge
            # detection for a PR that is open and being reviewed. Skip the
            # tick loudly instead — the next boundary retries, and the
            # message says which agent to republish.
            workflow.logger.error(
                "in-loop shepherd tick for %s/%s skipped: %s", service, slug, exc.message
            )
        except Exception as exc:  # noqa: BLE001 — a bug in the tick must not sink silently
            # Running as a task means an escaping exception is stored on
            # the task instead of raised: nothing would surface it, and
            # the next poll overwrites the reference. Log it here, at the
            # only point that still has the context.
            workflow.logger.error(
                "in-loop shepherd tick for %s/%s raised an unexpected %s: %r",
                service,
                slug,
                type(exc).__name__,
                exc,
            )

    async def _settle_tick(self, tick_task: asyncio.Task[None] | None, service: str, slug: str) -> None:
        """Leave no pending tick behind when the watch ends (#231).

        A workflow that completes with an outstanding task is a Temporal
        error, and once the PR is merged/closed the tick's verdict is moot
        — so cancel rather than wait, which is the whole point of running
        it concurrently. Cancelling the activity does not stop the Argo
        workflow it submitted; that run finishes on its own, exactly as it
        would have if this loop had never waited for it.
        """
        if tick_task is None:
            return
        if tick_task.done():
            _drain_tick(tick_task, service, slug)
            return
        workflow.logger.info(
            "cancelling an in-flight shepherd tick for %s/%s — the watch is ending",
            service,
            slug,
        )
        tick_task.cancel()
        try:
            await tick_task
        except asyncio.CancelledError:
            # The expected outcome of the cancel above. CancelledError is a
            # BaseException since 3.8, so `except Exception` does NOT catch
            # it: letting it escape here would propagate out of _watch_pr's
            # finally, discard the state the watch was about to return, and
            # fail a workflow whose implement and merge both succeeded —
            # in exactly the case this concurrency exists to handle.
            workflow.logger.debug("in-flight shepherd tick cancelled for %s/%s", service, slug)
        except Exception as exc:  # noqa: BLE001 — whatever the tick raised on its way out
            workflow.logger.warning(
                "in-flight shepherd tick for %s/%s ended with %r", service, slug, exc
            )

    async def _merge_gate_identity(self) -> tuple[str, str]:
        """The stable execution identity every merge-gate attempt of THIS
        watch binds to (mctlhq/mctl-agents#519). Minted once, on the first
        attempt, and cached (`self._merge_gate_execution_id`/`_trace_id`,
        carried across a hop via `MergeWatchResume`) rather than re-minted:
        `execution_id` is a field of the approval intent hash, so a changed
        identity would orphan a pending receipt as a fresh, unrelated
        request every time this method ran.

        `trace_id` is the run's OTel trace id (`tracing.workflow_trace_ids`),
        so the execution context, its policy checkpoints and the execution
        trace share ONE id rather than two parallel schemes (mctlhq/mctl-agent#97).
        It is a pure function of the workflow and run ids, so it is as
        replay-safe as the `workflow.uuid4()` it replaces. That call stays
        behind MERGE_GATE_OTEL_TRACE_ID_PATCH for histories that already made
        it, because dropping it would shift every later `workflow.uuid4()`.
        After a merge-watch hop the cached id is the minting run's trace, not
        the continued run's.
        """
        if self._merge_gate_execution_id:
            return self._merge_gate_execution_id, self._merge_gate_trace_id
        info = workflow.info()
        if workflow.patched(MERGE_GATE_OTEL_TRACE_ID_PATCH):
            trace_id = f"{tracing.workflow_trace_ids(info.workflow_id, info.run_id)[0]:032x}"
        else:
            trace_id = workflow.uuid4().hex
        try:
            minted: MintedContext = await workflow.execute_activity(
                mint_execution_context,
                MintRequest(
                    trace_id=trace_id,
                    workflow_type="review-fix",
                    actor_type="system",
                    actor_id="devloop-workflow",
                    actor_verification="control-plane-verified",
                    executor_type="devloop-workflow",
                    trigger_type="pull_request",
                    temporal_workflow_id=info.workflow_id,
                    temporal_run_id=info.run_id,
                ),
                start_to_close_timeout=FAST_ACTIVITY_TIMEOUT,
                retry_policy=FAST_ACTIVITY_RETRY_POLICY,
            )
        except Exception as exc:  # noqa: BLE001 — ActivityError and friends
            # Same convention as `_ownership`: nothing on this loop's path may
            # fail a watch whose implement already succeeded -- and this runs
            # on every fresh watch, gated or not. A mint that fails at the
            # Temporal level (e.g. a hung mctl-api timing the activity out)
            # skips the gate this poll; the next poll mints again.
            workflow.logger.warning(
                "merge gate identity mint failed for %s: %r -- skipping the gate this poll",
                info.workflow_id,
                exc,
            )
            return "", ""
        if not minted.stored:
            # A locally-minted, `unverified` context mctl-api has never seen:
            # the approval create this attempt makes under it is refused.
            # Not cached, so the next attempt mints again and recovers once
            # mctl-api does, instead of the whole watch being refused under
            # one dead identity. Nothing was created under this one, so
            # re-minting orphans no receipt.
            workflow.logger.warning(
                "merge gate identity for %s could not be stored in mctl-api "
                "(degraded to an unverified local context); this attempt will "
                "likely be refused, the next one mints again",
                info.workflow_id,
            )
            return minted.context_id, minted.trace_id
        self._merge_gate_execution_id = minted.context_id
        self._merge_gate_trace_id = minted.trace_id
        return self._merge_gate_execution_id, self._merge_gate_trace_id

    async def _merge_gate(
        self,
        *,
        repo: str,
        number: int,
        head_sha: str,
        service: str,
        slug: str,
        execution_id: str,
        trace_id: str,
        max_wait_seconds: float,
    ) -> ApprovalWaitResult | None:
        """One merge-approval attempt for the head this poll observed
        (mctlhq/mctl-agents#519): runs `merge_pull_request_gated` through
        `run_gated_action`, which recomputes the world in the activity and
        may durably wait on a human for as long as `max_wait_seconds`.

        Run as a background task beside the poll loop (mirrors
        `_shepherd_tick`), never awaited inline: the human wait inside can
        span days, and awaiting it here would freeze `get_pr_state` polling,
        in-loop shepherd ticks and the lifecycle-ownership heartbeat for the
        same span. `None` on an unexpected failure — logged here, since
        running as a task means nothing else would see it.
        """
        try:
            return await run_gated_action(
                MERGE_GATE_ACTIVITY,
                GatedActionInput(
                    payload={
                        "repo": repo, "pr_number": number, "head_sha": head_sha, "service": service, "slug": slug,
                    },
                    execution_id=execution_id,
                    actor="system:devloop-workflow",
                    trace_id=trace_id,
                ),
                max_wait_seconds=max(1, int(max_wait_seconds)),
            )
        except Exception as exc:  # noqa: BLE001 — a bug here must not sink silently
            workflow.logger.error(
                "merge gate for %s#%s (%s/%s) raised an unexpected %s: %r",
                repo,
                number,
                service,
                slug,
                type(exc).__name__,
                exc,
            )
            return None

    def _apply_gate_outcome(self, result: ApprovalWaitResult | None, *, repo: str, number: int) -> None:
        """Log a finished merge-gate attempt per the outcome table
        (mctlhq/mctl-agents#519, docs/adr/016-shepherd-merge-approval.md).
        `ran` merges through the activity itself, so the next poll observes
        MERGED via the ordinary `get_pr_state` path; nothing here ever calls
        `next_attempt()`, so a denial or an expiry is never worn down.
        Whether the watch asks again is `_record_gate_result`'s call.
        """
        if result is None:
            # An unexpected failure, already logged by `_merge_gate`/`_drain_gate`.
            return
        if result.ran:
            workflow.logger.info(
                "MERGE_APPROVED pr=%s#%s approval_ref=%s approver=%s decided_at=%s",
                repo,
                number,
                result.approval_id,
                result.approver,
                result.decided_at,
            )
            return
        if result.outcome in MERGE_GATE_SETTLED_OUTCOMES or result.outcome == OUTCOME_REFUSED:
            workflow.logger.info(
                "merge gate for %s#%s ended %s (code=%s approval_ref=%s): %s",
                repo,
                number,
                result.outcome,
                result.code,
                result.approval_id,
                result.reason,
            )
        # "blocked" (gate off, forbidden, precondition unmet, approval_required),
        # "mismatch" (the head moved — the next poll asks about the new one),
        # "already_waiting" and "undecided": nothing to log, just keep watching.

    def _record_gate_result(self, result: ApprovalWaitResult | None, *, poll_index: int) -> None:
        """Decide whether the watch asks again after a finished attempt
        (mctlhq/mctl-agents#519 review). A gate that answered "off" for this
        service is latched off for MERGE_GATE_OFF_REPROBE_POLLS polls; a
        settled outcome (MERGE_GATE_SETTLED_OUTCOMES) latches the head it was
        decided about until the PR's head moves, as does `ran` (that head is
        merged). Everything else — a precondition not met yet, `mismatch`, `refused`, `undecided`, an
        unexpected failure (`None`) — is asked again on the next poll.
        """
        if result is None:
            return
        if result.outcome == OUTCOME_BLOCKED and result.code in MERGE_GATE_OFF_CODES:
            self._gate_off_until_poll = poll_index + MERGE_GATE_OFF_REPROBE_POLLS
        elif result.outcome in MERGE_GATE_SETTLED_OUTCOMES or result.ran:
            # `ran` too: the PR at this head was just merged, and a fresh
            # attempt on this very poll would only re-read it to answer
            # `merge_precondition_unmet`.
            self._gate_settled_head = self._gate_head
        if result.ran:
            self._gate_ran_head = self._gate_head

    def _gate_may_start(self, *, head_sha: str, poll_index: int) -> bool:
        """Whether this poll may start a new gate attempt for `head_sha`:
        not while the gate is latched off, and not for a head an earlier
        attempt already settled (see `_record_gate_result`)."""
        return poll_index >= self._gate_off_until_poll and head_sha != self._gate_settled_head

    def _finish_gate(
        self, gate_task: asyncio.Task[ApprovalWaitResult | None], service: str, slug: str,
        *, repo: str, number: int, poll_index: int,
    ) -> None:
        """Drain a finished gate task, log its outcome and record it. The
        one path every finished attempt takes, whichever way the watch
        reaches it — a later poll, the hop, or `_settle_gate` on any exit —
        so `MERGE_APPROVED` is never drained and dropped."""
        result = _drain_gate(gate_task, service, slug)
        self._apply_gate_outcome(result, repo=repo, number=number)
        self._record_gate_result(result, poll_index=poll_index)

    async def _settle_gate(
        self, gate_task: asyncio.Task[ApprovalWaitResult | None] | None, service: str, slug: str,
        *, repo: str = "", number: int = 0, poll_index: int = 0,
    ) -> None:
        """Leave no pending merge-gate task behind (mctlhq/mctl-agents#519),
        mirroring `_settle_tick`: when the watch ends, and when the PR's
        head moves under an attempt still waiting on a human. A finished
        task goes through `_finish_gate`, so its outcome is logged on every
        exit. An in-flight one is cancelled: that propagates into
        `run_gated_action`'s child `ActionApprovalWaitWorkflow`, and a
        receipt nobody approved simply expires.

        What cancellation does NOT stop is a gated activity already running
        with an approved receipt: activities are cancelled TRY_CANCEL and
        this one does not heartbeat, so a consume already under way still
        runs `gh pr merge` (for the head the human approved — the activity
        re-checks the head before it merges), and its result is not
        recorded here. A cancelled wait never STARTS a merge; it cannot
        recall one already in flight.
        """
        if gate_task is None:
            return
        if gate_task.done():
            self._finish_gate(gate_task, service, slug, repo=repo, number=number, poll_index=poll_index)
            return
        workflow.logger.info(
            "cancelling an in-flight merge gate for %s/%s — the watch is ending",
            service,
            slug,
        )
        gate_task.cancel()
        try:
            await gate_task
        except asyncio.CancelledError:
            # Same rule as `_settle_tick`: CancelledError is a BaseException
            # and must not propagate out of _watch_pr's finally.
            workflow.logger.debug("in-flight merge gate cancelled for %s/%s", service, slug)
        except Exception as exc:  # noqa: BLE001 — whatever the gate raised on its way out
            workflow.logger.warning(
                "in-flight merge gate for %s/%s ended with %r", service, slug, exc
            )

    async def _ownership(self, op: str, *, repo: str, number: int, head_sha: str = "",
                         evidence: str = "", reason: str = "") -> OwnershipResult | None:
        """Run one ownership operation as an ACTIVITY.

        Never raises. Ownership is a coordination signal, not the work: a
        workflow that died because it could not reach the ownership store
        would trade a bookkeeping outage for a delivery outage, and the loop
        has already produced a PR by this point.

        A failure returns None. On the unclaimed path that means "no claim" —
        the conservative direction, since the cron sweeper only stands down for
        a positive claim. On the two CLAIMED paths (progress, heartbeat) it
        means "this write did not land": the claim is kept, the counter
        advances, and the give-up below is what eventually drops it. Collapsing
        the two readings is how a transient 503 used to cost a claim.
        """
        info = workflow.info()
        req = OwnershipRequest(
            op=op,
            kind="pull-request",
            entity_id=EntityRef.for_pull_request(repo, number, head_sha).id,
            phase="review-remediation",
            version=head_sha,
            owner_type=OWNER_TYPE,
            owner_id=info.workflow_id,
            epoch=self._owner_epoch,
            evidence=evidence,
            reason=reason,
            proposal_ref=self._proposal_ref,
            policy_ref=self._policy_ref,
            temporal_workflow_id=info.workflow_id,
            # NOTE: `handoff` is the only op that reads these, and this
            # workflow never hands its claim to a named successor — it
            # releases and lets the next holder acquire. The parameter that
            # used to thread an `Owner` here had no caller passing it in any
            # of the five call sites, so it was a dead branch carrying an
            # import (claude P3 on `8ac2080`). Add it back with the caller
            # that needs it, not before.
            to_owner_type="",
            to_owner_id="",
        )
        try:
            return await workflow.execute_activity(
                lifecycle_ownership,
                req,
                start_to_close_timeout=LIFECYCLE_TIMEOUT,
                retry_policy=LIFECYCLE_RETRY_POLICY,
            )
        except asyncio.CancelledError:
            # CancelledError is a BaseException, so `except Exception` below
            # does NOT catch it. This method is called from _watch_pr's finally,
            # and letting it escape there would discard the state the watch was
            # about to return and fail a workflow whose implement and merge both
            # succeeded — the exact hazard _settle_tick documents one line
            # earlier. Swallowing it here does not swallow the workflow's own
            # cancellation: whatever triggered the unwind keeps propagating out
            # of the try block this finally belongs to.
            #
            # What this does NOT do is complete the write. On cancellation the
            # activity never runs, so the row is left `active` and the
            # reconciler's liveness bound is what recovers it once this
            # execution stops being seen. Shielding it is possible in principle
            # (asyncio.shield applies), and deliberately not done: it would
            # hold a cancelling workflow open on a store that may itself be why
            # the unwind started. Pretending the release lands would be worse
            # than saying it does not.
            workflow.logger.info(
                "lifecycle %s cancelled for %s#%s — the watch is ending", op, repo, number
            )
            return None
        except Exception as exc:  # noqa: BLE001 — ActivityError and friends
            workflow.logger.warning("lifecycle %s failed for %s#%s: %r", op, repo, number, exc)
            return None


    def _lost_to_someone_else(self, result: OwnershipResult) -> bool:
        """Is the OWNED_BY_OTHER record naming somebody other than this loop?

        It can name US. `verdict_for` answers OWNED_BY_OTHER for an `active`
        record whose owner IS the caller whenever `healthy` is False:

            if asking is not None and own.owner == asking and own.healthy:
                return OWNED_BY_ME
            return OWNED_BY_OTHER

        and both callers of `_lose_claim` sit on the CLAIMED path, which is
        precisely where the owner named back is us. Without this check the log
        read "lost mctlhq/mctl-web#99 to devloop-workflow/dev-loop-…-99" — this
        loop's own workflow_id — and the refusal then ended every
        ownership call for the remaining watch INCLUDING the heartbeat, which
        is the write whose absence made the row unhealthy in the first place.
        One unhealthy read of our own row permanently stopped the write that
        would have restored it.

        The reachable case does not depend on how mctl-api defines `healthy`:
        after a ~10 h gap — a pod restart, or the /acquire outage the heartbeat
        give-up below handles — the row is dead, and the first call that does
        reach the store returns OUR OWN record unhealthy. If `healthy` also
        excludes `stuck`, every PR quiet for longer than the 48 h progress
        bound trips it too, which ADR-010 §4 note 2 calls the correct
        behaviour of a healthy owner.

        Our own row read back unhealthy is handled where it belongs: the
        heartbeat block counts it, logs it, and gives up the claim WITHOUT
        recording a refusal, so the loop re-acquires under its own gate.
        """
        # A non-empty id is half the question. A 409 whose body is not a
        # record answers OWNED_BY_OTHER with `owner_id=""` (answer_from's
        # `record_of(payload) is None` branch), and "" != our workflow_id — so
        # that reached _lose_claim, logged `lost … to /`, and recorded a
        # refusal naming nobody, on a refusal that may well have been caused by
        # this loop's own stale belief.
        return bool(result.owner_id) and result.owner_id != workflow.info().workflow_id

    def _refuse_claim(self, result: OwnershipResult) -> None:
        """Record that a named owner refused this loop's claim, with an expiry.

        The expiry is the whole point. A refusal used to be permanent, and the
        flag was reachable from the PROGRESS branch — so a single
        OWNED_BY_OTHER on one /progress write ended every later ownership call
        for the rest of the watch, the liveness heartbeat included. The owner
        that refused could then be force-released at the 10 h bound (ADR-010
        §5) and the entity sit claimable for thirteen days with a live loop
        beside it that had stopped asking.
        """
        same_owner = (
            result.owner_type == self._refused_by_type
            and result.owner_id == self._refused_by_id
        )
        self._refusals_observed = self._refusals_observed + 1 if same_owner else 1
        self._refused_by_type = result.owner_type
        self._refused_by_id = result.owner_id
        self._claim_refused = True
        self._claim_refused_until_poll = (
            self._poll_index_for_heartbeat + self._cadence.refusal_backoff_polls
        )

    def _finish_claim(
        self, op: str, result: OwnershipResult | None, repo: str, number: int
    ) -> None:
        """Let go of the claim, but only if the relinquishing write landed.

        One writer for both relinquishing paths — the in-loop terminal on a
        MERGED/CLOSED poll, and the cleanup in _watch_pr's finally. They stated
        the same policy in two places and phrased it differently, which is how
        one of them came to clear the claim on a failed write while the other
        did not.

        Clearing on a write that did not land records that this loop let go of
        a row the store still shows as ACTIVE: the zero-owner state, produced
        by the cleanup meant to prevent it. Keeping the claim instead leaves
        the row to the reconciler's liveness bound, which is the mechanism that
        exists for it.
        """
        landed = result is not None and result.accepted
        self._last_lifecycle_op = op
        self._last_lifecycle_op_landed = landed
        # Reflects the LAST write, not "ever failed". The in-loop terminal can
        # fail and the cleanup's retry then land — at which point the claim is
        # not abandoned, and a sticky flag would report abandoned=True beside
        # entity_id="" and last_op_landed=True, contradicting the invariant
        # this query exists to make checkable.
        self._claim_abandoned = not landed
        if landed:
            self._owned_entity_id = ""
            # The epoch goes with it, as at every other site that drops the
            # claim (_lose_claim, the heartbeat's UNOWNED arm, the give-up).
            # It is a fencing generation for a row this loop no longer holds,
            # and `lifecycle_claim` exposes it — so leaving it set reports a
            # live epoch beside an empty entity_id, in the query added to make
            # that pair legible.
            self._owner_epoch = 0
            return
        # NOT the stable metric prefix. This call may not be the last one: the
        # in-loop terminal can fail here and the cleanup in _watch_pr's finally
        # then retries the same write. Counting an abandonment per failed
        # ATTEMPT would report one for an entity the retry goes on to release
        # — a false positive in the soak — and two for one that is genuinely
        # abandoned. The metric is emitted once, at the end of the watch, by
        # _report_claim_abandonment.
        workflow.logger.warning(
            "lifecycle: %s for %s#%s did not land; the claim is kept for now",
            op,
            repo,
            number,
        )

    def _report_claim_abandonment(self) -> None:
        """Emit the abandonment metric ONCE, after the last relinquishing write.

        Separate from _finish_claim because that runs per attempt and this
        counts entities. `lifecycle_claim_abandoned_total` is built from this
        prefix, and a counter that advances per retry answers a different
        question from the one an operator is asking.

        Called at the very end of the watch, where `_claim_abandoned` has its
        terminal value — the same point the query reads.
        """
        if not self._claim_abandoned:
            return
        # Stable prefix so this is countable in production, not only assertable
        # in a test: the worker's namespace is already inside the Promtail
        # metrics-stage selector, so one regex turns it into a counter.
        workflow.logger.warning(
            "LIFECYCLE-CLAIM-ABANDONED entity=%s op=%s reason=%s",
            self._owned_entity_id or "<unknown>",
            self._last_lifecycle_op or "<none>",
            "the relinquishing write did not land; the reconciler reaps the "
            "row at the liveness bound",
        )

    def _forget_refusal(self) -> None:
        """Clear the refusal and its streak.

        Called when this loop positively holds the entity: the streak counts
        one continuous hold by one competitor, and holding the entity ourselves
        ends any such run by definition.
        """
        self._claim_refused = False
        self._claim_refused_until_poll = 0
        self._refused_by_type = ""
        self._refused_by_id = ""
        self._refusals_observed = 0

    def _refusal_still_holds(self) -> bool:
        """Should the acquire be skipped because somebody else owns this?

        Returns False — i.e. ask again — once the backoff expires, which is how
        a force-released row is ever reclaimed by a loop that was refused once.
        """
        if not self._claim_refused:
            return False
        if not workflow.patched("lifecycle-refusal-backoff"):
            # Executions that started before this patch replay the refusal as
            # permanent. Not a policy choice: re-testing schedules an activity
            # their history does not contain.
            return True
        if self._refusals_observed >= LIFECYCLE_REFUSAL_GIVE_UP:
            # The same owner has held it across every re-test. This is the case
            # the permanent flag described correctly.
            return True
        if self._poll_index_for_heartbeat < self._claim_refused_until_poll:
            return True
        workflow.logger.info(
            "lifecycle: re-testing the claim refused by %s/%s (refusal %d of %d) "
            "— the owner may have been force-released since",
            self._refused_by_type or "<unnamed>",
            self._refused_by_id or "<unnamed>",
            self._refusals_observed,
            LIFECYCLE_REFUSAL_GIVE_UP,
        )
        self._claim_refused = False
        return False

    def _lose_claim(self, repo: str, number: int, result: OwnershipResult) -> None:
        """Another actor holds this PR now. Stop claiming to own it.

        Callers MUST gate on `_lost_to_someone_else` — the verdict alone does
        not mean a competitor, only that the record is not usable as ours.

        The epoch is NOT adopted. It belongs to the winner, and carrying it
        would make every later call from this loop assert a fencing generation
        it never held — which the server would reject, and which would read in
        the events as this workflow trying to act on somebody else's claim.
        """
        workflow.logger.info(
            "lifecycle: lost %s#%s to %s/%s — this loop no longer claims it",
            repo, number, result.owner_type, result.owner_id,
        )
        self._owned_entity_id = ""
        self._owner_epoch = 0
        self._owned_head_sha = ""
        self._unknown_progress = 0
        self._refuse_claim(result)

    async def _track_ownership(self, state: PRState) -> None:
        """Claim the PR, then keep the claim honest.

        Three distinct things, deliberately not collapsed into one call:

        - **Claim.** The first successful poll that resolves a PR acquires
          ownership. It cannot happen earlier: until then this loop knows a
          service and a slug, and the entity ownership attaches to is the pull
          request.
        - **Liveness.** Every LIFECYCLE_HEARTBEAT_EVERY_POLLS-th poll
          re-acquires, which is idempotent and refreshes ``last_seen_at``
          without touching the epoch or the progress timestamp. It says "this
          owner still exists", which is all a heartbeat is evidence of.
        - **Progress.** Only when the head SHA actually moved. A poll that
          observed nothing new must not write progress: the whole point of
          separating the two timestamps is that an owner cannot prove
          usefulness by continuing to breathe.

        A failed call leaves ``_owned_entity_id`` empty, so the loop simply
        holds no claim and the cron sweeper keeps the PR — the same
        fail-toward-the-sweeper direction the shepherd claim already takes.
        """
        repo = state.repo or ""
        number = state.number or 0
        head = state.head_sha or ""

        if not self._owned_entity_id:
            if self._backed_off(self._unknown_acquires):
                # The store has been unreachable, or answering something
                # unusable, for this many consecutive attempts. Re-asking on
                # every poll for the rest of a 14-day watch is ~1340 activities
                # against an endpoint that is not answering; the sweeper owns
                # the PR meanwhile, which is the same outcome as before any of
                # this existed.
                return
            if self._refusal_still_holds():
                # Somebody else owns this PR and said so. Re-asking on every
                # poll for the rest of a 14-day watch is ~1340 activities to
                # re-learn one fact; the reconciler is what resolves a
                # conflict, not this loop.
                #
                # Believed for LIFECYCLE_REFUSAL_BACKOFF_POLLS, not forever:
                # the owner named in the refusal can be force-released inside
                # this watch, and a loop that never asks again cannot notice.
                return
            result = await self._ownership(
                "acquire", repo=repo, number=number, head_sha=head
            )
            if result is not None and result.owned_by_caller:
                self._owned_entity_id = EntityRef.for_pull_request(repo, number).id
                self._owner_epoch = result.epoch
                self._owned_head_sha = head
                self._unknown_acquires = 0
                # The refusal EPISODE is over, so its streak ends with it.
                #
                # LIFECYCLE_REFUSAL_GIVE_UP counts CONSECUTIVE re-tests that
                # keep naming the same owner — one competitor holding the
                # entity across the whole window. A successful acquire in
                # between is proof of the opposite: this loop got the entity,
                # so whatever the earlier refusals were, they were not one
                # unbroken hold.
                #
                # Without this reset the counter survives the recovery, and a
                # fixed-identity actor (a steward, a sweeper) refusing this
                # loop once per episode across three SEPARATE episodes — each
                # interrupted by a genuine re-acquire — trips the permanent
                # give-up that is meant to describe a single continuous one.
                self._forget_refusal()
            elif (
                result is not None
                and result.verdict == OWNED_BY_OTHER
                and self._lost_to_someone_else(result)
            ):
                # Somebody else owns this PR. Nothing to escalate here: the
                # reconciler is what resolves a conflict, and this loop simply
                # does not record itself as the owner.
                workflow.logger.info(
                    "lifecycle: %s#%s is owned by %s/%s — this loop holds no claim",
                    repo, number, result.owner_type, result.owner_id,
                )
                self._refuse_claim(result)
            elif result is not None and result.accepted and result.verdict == UNKNOWN:
                # The server took the write and told us nothing more. It is not
                # a claim — no epoch came back, and a claim without an epoch is
                # a fencing generation this loop cannot assert — but it is also
                # not a failure, and silently taking neither branch is how a
                # loop ends up never claiming and never backing off.
                #
                # NOT on `verdict == WROTE_NO_RECORD`, which is what this arm
                # used to read. That verdict is UNREACHABLE from here:
                # `answer_from` answers it only for a RELINQUISHING route, and
                # `RELINQUISHING_PATH_SUFFIXES` is closed on ("/release",
                # "/terminal") — deliberately, because the verdict's
                # `blocks_others` is False and an acquire leaves the CALLER
                # holding the entity. A body-less 2xx on /acquire arrives here
                # as UNKNOWN with `accepted` True.
                #
                # So the predicate is the pair: `accepted` is the contract's
                # "mctl-api took the write", `verdict == UNKNOWN` is "and told
                # us nothing usable". Both halves are load-bearing — accepted
                # alone also covers a 2xx carrying a released record (UNOWNED)
                # or one naming somebody else, which the arms above and below
                # answer differently.
                workflow.logger.info(
                    "lifecycle: acquire for %s#%s was accepted but told us "
                    "nothing usable (state=%r, %s); no claim recorded this poll",
                    repo, number, result.state,
                    result.reason or "no reason given",
                )
                self._unknown_acquires += 1
            else:
                # A None result — the activity failed outright, or was
                # cancelled — OR a real result this loop cannot use: an UNKNOWN
                # the server did not accept (503, 412, a 404 on the route, a
                # missing MCTL_TOKEN, an unrecognised state) and UNOWNED, which
                # is the common case and is why the log names `result.reason`
                # when there is one. Dereferencing a None would raise
                # AttributeError INSIDE
                # workflow code, which is not a FailureError: the workflow task
                # fails, and because replay is deterministic it fails the same
                # way forever, wedging the loop until somebody terminates it.
                #
                # The likeliest trigger is this change's own rollout: a control
                # worker on the previous image has no lifecycle_ownership
                # registered, the activity retries out, and execute_activity
                # raises. The fakes never raise, so no test reached it.
                self._unknown_acquires += 1
                workflow.logger.warning(
                    "lifecycle: could not establish ownership of %s#%s (%s) — "
                    "this loop holds no claim and the sweeper keeps the PR",
                    repo, number,
                    result.reason if result is not None else "the activity failed outright",
                )
            return

        if head and head != self._owned_head_sha and not self._backed_off(self._unknown_progress):
            result = await self._ownership(
                "progress",
                repo=repo,
                number=number,
                head_sha=head,
                evidence=f"head moved to {head[:8]}",
            )
            # `is not None` is NOT "the write succeeded". The activity never
            # raises — that is its contract — so a 503, a timeout, a missing
            # token and a lost claim all come back as a real result carrying an
            # unknown or owned-by-other verdict. Advancing _owned_head_sha on
            # those would drop the progress signal permanently: the next poll
            # sees head == _owned_head_sha and never retries.
            if result is not None and result.owned_by_caller:
                # RecordProgress refreshes last_seen_at server-side, so a
                # landed progress write IS this poll's heartbeat.
                self._owned_head_sha = head
                self._owner_epoch = result.epoch or self._owner_epoch
                self._unknown_progress = 0
                # ...so it resets the HEARTBEAT counter too. Both landed arms
                # return, which skips the heartbeat block on this poll, so the
                # counter neither advanced nor decayed across a write that
                # refreshed last_seen_at — and the give-up reads it as a count
                # of CONSECUTIVE missed heartbeats. With /acquire answering 503
                # while /progress stays healthy (the mirror of the case this
                # loop already handles) every progress write would land, the
                # heartbeat would fail on every fourth poll, and the claim
                # would be dropped on the premise that last_seen_at had not
                # moved for six hours — which its own landed writes disprove.
                self._unknown_heartbeats = 0
                return
            if (
                result is not None
                and result.accepted
                and result.verdict == UNKNOWN
                and result.state
            ):
                # A record came back and its STATE is one this image does not
                # recognise — `verdict_for` classifies against two CLOSED sets
                # and answers UNKNOWN rather than guessing, because this
                # container lags mctl-api by a release.
                #
                # This arm is a LOG, and nothing else. Deleting it leaves every
                # test green, because the fall-through below produces exactly
                # the behaviour it wants: the head is not advanced, so the
                # evidence is re-sent rather than treated as recorded, and
                # `_unknown_progress` closes the `_backed_off` gate so the
                # re-sends drop to the heartbeat cadence. Said here rather than
                # asserted, because a predicate no test can turn red is not a
                # guard — and the reason to keep it is that an unrecognised
                # state is otherwise completely silent on this path, while the
                # heartbeat names it.
                #
                # Two earlier versions of this arm did have behaviour and both
                # were wrong. The first advanced the head, which is the
                # body-less arm's behaviour applied to a record that says
                # somebody may hold the row. The second incremented
                # `_unknown_heartbeats` and returned, which inverted the
                # constant it counted into: that counter is three HEARTBEATS —
                # about six hours, inside the 10h liveness bound — and this arm
                # runs once per POLL, so the claim was dropped after three
                # polls, about ninety minutes. (Found by agy, not by this
                # suite.)
                #
                # Falling through also gives the right answer, not merely a
                # safe one. If the row really has moved to a state this image
                # cannot read, the heartbeat's own /acquire answers the same
                # way and counts it at the heartbeat cadence, where the
                # give-up's number means what it says. If only /progress is
                # answering strangely while /acquire still says the row is
                # ours, then it is ours and the claim should stand.
                workflow.logger.warning(
                    "lifecycle: progress on %s#%s came back in state %r, which "
                    "this image does not recognise — the head is not advanced "
                    "and the evidence will be re-sent",
                    repo, number, result.state,
                )
            if (
                result is not None
                and result.accepted
                and result.verdict == UNKNOWN
                and not result.state
            ):
                # The write LANDED — mctl-api took it — and carried NO record
                # at all (an empty state is the body-less 2xx), so the head
                # must advance, and
                # counting it as unanswered would be the opposite of what the
                # gate is for.
                #
                # This arm read `verdict == WROTE_NO_RECORD` for two rounds,
                # and that predicate is UNREACHABLE for /progress: `answer_from`
                # answers WROTE_NO_RECORD only for a route in
                # `RELINQUISHING_PATH_SUFFIXES`, and that list is closed on
                # ("/release", "/terminal") — with /progress named in its own
                # comment as one of the two routes an earlier version got
                # wrong, because /progress leaves the record active and owned
                # by the caller. So the defect below was still live and the
                # test that claimed to pin it was a false guard: the fake
                # hand-built the verdict for whatever op it was handed.
                #
                # Without this arm the same evidence is re-sent for the rest of
                # the watch, because _owned_head_sha never advances. That
                # refreshes last_progress_at forever for a head that stopped
                # moving, so the stuck bound can NEVER fire — the one property
                # the liveness/progress split exists to provide. Throttling to
                # the heartbeat cadence does not help: a refresh every two
                # hours clears a stuck bound just as well as one every thirty
                # seconds.
                #
                # `not result.state` is explicit rather than implied by the
                # arm above, which no longer returns: a record whose state this
                # image cannot read must not fall out of that arm and into this
                # one, where the head would advance after all.
                #
                # No epoch came back, so the caller keeps the one it had.
                self._owned_head_sha = head
                self._unknown_progress = 0
                self._unknown_heartbeats = 0
                return
            if (
                result is not None
                and result.verdict == OWNED_BY_OTHER
                and self._lost_to_someone_else(result)
            ):
                self._lose_claim(repo, number, result)
                return
            if (
                result is not None
                and result.accepted
                and result.verdict == OWNED_BY_OTHER
                and result.owner_type == OWNER_TYPE
            ):
                # The owner TYPE too, because `_lost_to_someone_else` cannot
                # carry this alone.
                #
                # It answers "is this owner TYPE ours", not "is this record
                # ours", and under the same premise — mctl-api emitting an
                # owner with no id — a record naming another DEVLOOP execution
                # reads as ours here. Second order: two DevLoops on one PR is
                # what this record exists to prevent, and with the id empty
                # there is no better predicate available. Written down so the
                # next reader does not have to re-derive that it is a known
                # limit rather than an oversight. `Ownership.from_payload` does not require
                # `owner.id`, so a 2xx carrying `owner: {"type": "pr-steward"}`
                # parses, answers OWNED_BY_OTHER, and is declined as a loss by
                # the `bool(result.owner_id)` guard — which exists for the
                # `lost … to /` case and is right to be there. Without this
                # conjunct such a record landed on an arm whose comment says
                # "our OWN record read back unhealthy", and the arm kept the
                # claim and advanced the head against a row a real competitor
                # holds. Narrow — it needs mctl-api to emit an owner with no id
                # — but the arm should cover what its comment says it covers.
                #
                # BELOW the guard above, deliberately: a real competitor can
                # answer with `accepted` True too, and must still reach
                # _lose_claim.
                #
                # And narrowed to OWNED_BY_OTHER, which is the only verdict
                # this arm's reasoning covers. Gated on `accepted` alone it
                # also caught UNOWNED — a 2xx carrying a RELEASED record has
                # `accepted` True — and then did the opposite of what the
                # fall-through below documents for exactly that verdict:
                # it kept the claim, so the unclaimed re-acquire path stayed
                # unreachable; advanced the head, so the progress signal was
                # treated as recorded although it landed on a row this loop
                # does not hold; and returned, so neither _backed_off nor the
                # give-up could ever fire. The heartbeat block puts its UNOWNED
                # arm ABOVE its accepted arm for this reason, and the two
                # blocks then answered the same wire shape in opposite ways.
                #
                # The cost was the §5 recovery this epic is built on: the pod
                # stalls past the liveness bound, the reconciler force-releases
                # the row, the pod resumes pushing fixes, and because every
                # poll moves the head every poll takes this arm and returns —
                # the heartbeat is never reached, which is the starvation shape
                # an earlier commit removed. A live worker and a zero-owner row
                # is the #239 gap this PR closes, reached from inside it.
                #
                # What is left here is our OWN record read back unhealthy.
                # `verdict_for` answers OWNED_BY_OTHER for an active row whose
                # owner IS the caller whenever `healthy` is False, and
                # `_lost_to_someone_else` correctly declines to call that a
                # loss — but mctl-api still TOOK the write, and the heartbeat
                # block has enumerated this shape since 089cb6a while this
                # branch matched none of its guards on it and fell to the
                # counter.
                #
                # Three costs, and the second is the one this PR exists to
                # prevent: `_unknown_progress` counted a write the store
                # accepted, which is the defect 089cb6a removed from the
                # heartbeat; `_owned_head_sha` never advanced, so the identical
                # evidence was re-sent for the rest of the watch, every send
                # landed, and last_progress_at was refreshed forever for a head
                # that stopped moving — so the stuck bound could never fire,
                # which is the argument already written on the body-less arm
                # above, reached by the shape that arm does not cover; and it
                # was silent, where the heartbeat gives this same record a
                # warning because ADR-010 §4 makes `stuck` an escalation.
                workflow.logger.warning(
                    "lifecycle: progress on %s#%s landed but the record is not "
                    "usable as ours (verdict=%s, state=%r, healthy=%s) — the "
                    "claim stands and the head advances",
                    repo, number, result.verdict, result.state, result.healthy,
                )
                self._owned_head_sha = head
                self._unknown_progress = 0
                self._unknown_heartbeats = 0
                return
            self._unknown_progress += 1

            # Everything else falls THROUGH to the heartbeat below, and the
            # unconditional return that used to sit here was a liveness bug.
            #
            # A failed progress write correctly does not advance
            # _owned_head_sha, so `head != _owned_head_sha` stays true on every
            # later poll and control reaches this block every time. Returning
            # here therefore made the heartbeat unreachable for the rest of the
            # watch: a /progress answering 412 — the record moved, which is
            # exactly what the fencing epoch is for — while `acquire` would
            # still have succeeded stopped refreshing last_seen_at entirely.
            # The 10h liveness bound then expires and the reconciler declares
            # this owner dead and force-releases the row, while the workflow is
            # alive, polling and shepherding the PR.
            #
            # UNOWNED had the mirror problem: progress against a row the
            # reconciler already released matches neither branch above, so the
            # claim was never dropped — and, because of the same return, never
            # re-acquired either. The heartbeat's acquire re-establishes it.
            #
            # The retries are bounded by _backed_off on the way IN, with the
            # counter this arm advances. Without it a /progress that 500s from
            # poll 2 onward costs one activity per poll for the remaining ~1340
            # polls of a fourteen-day watch — precisely the history cost
            # LIFECYCLE_UNKNOWN_WRITE_LIMIT exists to refuse, arriving by the
            # path that falling through created. An earlier version of this
            # comment claimed the existing counter already covered it; it did
            # not, because that counter is only read and only written inside
            # the unclaimed branch.

        if self._poll_index_for_heartbeat % self._cadence.heartbeat_every_polls == 0:
            result = await self._ownership(
                "acquire", repo=repo, number=number, head_sha=head
            )
            if result is not None and result.owned_by_caller:
                self._owner_epoch = result.epoch or self._owner_epoch
                self._unknown_heartbeats = 0
                return
            if (
                result is not None
                and result.verdict == OWNED_BY_OTHER
                and self._lost_to_someone_else(result)
            ):
                # Discarding the verdict and keeping only the epoch meant this
                # loop could never notice it had LOST the PR — and it adopted
                # the winner's fencing generation while failing to notice,
                # so every later call carried a competitor's epoch.
                self._lose_claim(repo, number, result)
                return

            # Everything else: an UNKNOWN this loop cannot read as a landed
            # write, UNOWNED, and a None result all used to fall off the end of
            # this block in silence. (WROTE_NO_RECORD is not among them:
            # `answer_from` reserves it for /release and /terminal.)
            #
            # This is the path where silence costs most. Once the head stops
            # moving, the heartbeat is the ONLY liveness write a claimed loop
            # makes, so an /acquire answering 503 — or a worker that lost
            # MCTL_TOKEN, or a 404 from a wrong ingress path, each of which
            # `answer_from` gives its own reason — stopped refreshing
            # last_seen_at with zero log lines and zero history signal, and the
            # reconciler force-released the row at the 10h bound while the
            # workflow was alive and polling.
            if result is not None and result.verdict == UNOWNED:
                # The row this loop believed it held names nobody — the
                # reconciler released it, or it was never written. The acquire
                # did NOT take it (an acquire that took it would answer
                # owned-by-caller), so this is not a refreshed heartbeat.
                #
                # Drop the claim rather than counting toward the give-up: the
                # unclaimed path re-acquires on the next poll, which is the
                # recovery the progress branch's UNOWNED note already names.
                # NOT a refusal — nobody said they own this.
                workflow.logger.info(
                    "lifecycle: %s#%s is owned by nobody — this loop drops its "
                    "stale claim and re-acquires",
                    repo, number,
                )
                self._owned_entity_id = ""
                self._owner_epoch = 0
                self._owned_head_sha = ""
                self._unknown_heartbeats = 0
                self._unknown_progress = 0
                return

            if result is not None and result.accepted and result.verdict == UNKNOWN and result.state:
                # A record came back in a 2xx and its STATE is one this image
                # does not recognise — `verdict_for` classifies against two
                # CLOSED sets and answers UNKNOWN rather than guessing, because
                # this container lags mctl-api by a release.
                #
                # Counted, NOT reset, and it is the one accepted shape that
                # must be. mctl-api took the write, so liveness is refreshed —
                # but liveness is not the question here. A holding state added
                # server-side means the row may now be held by somebody else in
                # a state this image cannot read, and an arm that zeroed the
                # counter on every such heartbeat made the give-up UNFIREABLE:
                # the loop would hold its claim indefinitely, and invisibly,
                # against a row another actor owns. Uncertainty resolves toward
                # dropping the claim, the same direction `verdict_for` itself
                # takes.
                self._unknown_heartbeats += 1
                workflow.logger.warning(
                    "lifecycle: heartbeat for %s#%s came back in state %r, which "
                    "this image does not recognise — %d consecutive; the claim is "
                    "dropped at %d",
                    repo, number, result.state, self._unknown_heartbeats,
                    LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT,
                )
            elif (
                result is not None
                and result.accepted
                and (
                    result.verdict != OWNED_BY_OTHER
                    or result.owner_type == OWNER_TYPE
                )
            ):
                # The same competitor check the progress branch got, which this
                # block was missing — one branch over, which is where every
                # defect in this PR has turned out to live.
                #
                # `Ownership.from_payload` does not require `owner.id`, so a
                # 2xx carrying `owner: {"type": "pr-steward"}` answers
                # OWNED_BY_OTHER, is declined as a loss by
                # `_lost_to_someone_else`'s `bool(result.owner_id)` guard, and
                # then landed HERE — where `accepted` is True, so the loop read
                # a COMPETITOR's record as a successful refresh of its own
                # claim, reset `_unknown_heartbeats`, and kept the claim alive
                # indefinitely against a row it does not hold. The give-up
                # could never fire, which is the state this whole block exists
                # to prevent. (Found by agy.)
                #
                # mctl-api TOOK the write, so last_seen_at IS refreshed; this
                # loop simply learned nothing usable from the record that came
                # back. That is not a missed heartbeat, and counting it toward
                # a give-up whose entire premise is "liveness stopped" was the
                # opposite of what the gate is for.
                #
                # Two shapes, and neither is a reason to stop claiming: a
                # body-less 2xx on /ownership/acquire (the pair the claim and
                # progress arms were rewritten to read — the heartbeat IS an
                # acquire and got neither), which carries no record at all; and
                # our own record read back unhealthy, which
                # `_lost_to_someone_else` correctly declines to treat as a loss
                # and which the give-up must not act on either, since ADR-010
                # §4 gives `stuck` an ESCALATION and only `dead` a takeover.
                #
                # Getting this wrong was not cosmetic. Three of them dropped a
                # claim the loop still held, after which it writes no progress,
                # writes no terminal when the PR merges, and the finally
                # releases nothing — the zero-owner state this epic exists to
                # remove — on the strength of a warning that said liveness had
                # stopped when it had not.
                #
                # Logged rather than returning in silence, which is the defect
                # the previous commit fixed one block up and this arm
                # reintroduced. The unhealthy-own-record case is precisely the
                # condition ADR-010 wants an operator to see.
                if not result.state:
                    # No record at all — the body-less 2xx. Routine on a
                    # healthy watch, so info.
                    workflow.logger.info(
                        "lifecycle: heartbeat for %s#%s landed but carried no "
                        "record (verdict=%s) — the claim stands",
                        repo, number, result.verdict,
                    )
                elif not result.healthy:
                    # Our own record, read back unhealthy — and WHICH kind
                    # matters. ADR-010 §4 gives `stuck` an ESCALATION (a human
                    # is told and ownership does NOT move) and only `dead` a
                    # takeover, so an operator needs the distinction and not
                    # merely "unhealthy". The wire type carries both now.
                    workflow.logger.warning(
                        "lifecycle: %s#%s reads back as OUR record, unhealthy "
                        "(state=%r, dead=%s, stuck=%s) — the claim stands and "
                        "the reconciler %s",
                        repo, number, result.state, result.dead, result.stuck,
                        "may take it" if result.dead else "escalates rather than taking it",
                    )
                else:
                    # A record, healthy, our own owner TYPE — but not
                    # owned_by_caller, so it named a different id, or none.
                    # The arm above keeps the claim on the type alone and the
                    # log said "carried no record" for a response that carried
                    # one, which is the third shape neither branch described.
                    workflow.logger.warning(
                        "lifecycle: heartbeat for %s#%s came back as %s/%r in "
                        "state %r — same owner type, different identity; the "
                        "claim stands on the type alone",
                        repo, number, result.owner_type, result.owner_id, result.state,
                    )
                self._unknown_heartbeats = 0
                return
            else:
                self._unknown_heartbeats += 1
                workflow.logger.warning(
                    "lifecycle: heartbeat for %s#%s did not land (verdict=%s, %s) — "
                    "%d consecutive, last_seen_at is not being refreshed",
                    repo, number,
                    result.verdict if result is not None else "none",
                    # `reason` is "" for every 2xx that carried a record, so the
                    # verdict above is what makes those cases self-describing.
                    (result.reason or "no reason given") if result is not None
                    else "the activity failed outright",
                    self._unknown_heartbeats,
                )

            self._give_up_claim_if_unanswered(repo, number)

    def _give_up_claim_if_unanswered(self, repo: str, number: int) -> None:
        """Drop the claim once the store has stopped confirming it.

        One writer and one caller: the heartbeat block. It was extracted when
        a second path briefly counted into `_unknown_heartbeats`, and that
        path has since been removed — counting a per-POLL event into a
        per-HEARTBEAT constant was the defect, not the location of the check.
        The name is kept because the block is long enough to deserve one, not
        because anything else calls it.
        """
        if self._unknown_heartbeats < LIFECYCLE_UNKNOWN_HEARTBEAT_LIMIT:
            return
        # Deliberately NOT a back-off. Skipping the heartbeat is the one thing
        # that cannot help here — it is the write whose absence is the problem.
        #
        # What is wrong after this many is the BELIEF. At
        # LIFECYCLE_HEARTBEAT_EVERY_POLLS x MERGE_POLL_INTERVAL per heartbeat,
        # either last_seen_at has not moved for about six hours, or the record
        # has come back that many times in a state this image cannot read.
        # Either way the reconciler will take the row at the 10h bound whatever
        # this loop thinks, and the correction has to arrive BEFORE that, not
        # after. A loop that goes on believing it owns an entity the store is
        # about to hand to somebody else is the divergence this epic exists to
        # remove. Dropping the claim makes the belief match the outcome and
        # returns the loop to the unclaimed path, which re-acquires under its
        # own gate.
        workflow.logger.warning(
            "lifecycle: giving up the claim on %s#%s after %d unanswered "
            "liveness writes — the sweeper keeps the PR",
            repo, number, self._unknown_heartbeats,
        )
        self._owned_entity_id = ""
        self._owner_epoch = 0
        self._owned_head_sha = ""
        self._unknown_heartbeats = 0
        # _unknown_progress too: it counts failures under the claim being
        # dropped here, and carrying it forward would start the NEXT claim
        # already throttled on a write path never tried under it.
        self._unknown_progress = 0
        # NOT a refusal: nobody said they own this. A refusal means "somebody
        # else answered", which is the opposite of what just happened — and it
        # carries an owner identity this path has none of.

    def _backed_off(self, unanswered: int) -> bool:
        """Whether an ownership write should be skipped on this poll.

        The store has answered neither "mine" nor "someone else's" this many
        times running. Asking again on every remaining poll is the history cost
        LIFECYCLE_UNKNOWN_WRITE_LIMIT refuses; asking on the heartbeat boundary
        keeps the loop recovering when the store comes back. Deliberately not a
        give-up, and deliberately evaluated per counter so a failing /progress
        does not throttle the acquire that is still working.
        """
        return (
            unanswered >= self._cadence.unknown_write_limit
            and self._poll_index_for_heartbeat % self._cadence.heartbeat_every_polls != 0
        )

    def _merge_watch_hop_suggested(
        self,
        *,
        polls_this_run: int,
        tick_task: asyncio.Task[None] | None,
        gate_task: asyncio.Task[ApprovalWaitResult | None] | None = None,
        hops: int,
    ) -> bool:
        """Should the merge watch end this run via continue_as_new right now?

        mctl-agents#404 v2. Pure enough to unit-test by monkeypatching
        `dev_loop.workflow` (the pattern `TestTickSettling` uses): it reads
        `workflow.info()` itself, so a test can substitute a fake whose
        `is_continue_as_new_suggested`/`get_current_history_length` are
        under its control. Does NOT itself check
        `workflow.patched("merge-watch-continue-as-new")` -- `_watch_pr`
        evaluates that once, beside its other markers, and only calls this
        at all when it is true, so an unpatched execution never reaches it.
        """
        if self._abandoned:
            # An abandon already observed must end the watch through the
            # existing abandon path below, never be traded for a
            # continuation that would silently lose it.
            return False
        if polls_this_run < 1:
            # At least one completed poll in THIS run, so a mis-set floor
            # (or a server that suggests continue-as-new immediately after
            # a hop) cannot produce a continue-as-new storm.
            return False
        if tick_task is not None and not tick_task.done():
            # Never hop with an in-loop shepherd tick in flight. The
            # suggestion stays true once crossed, so the hop simply happens
            # at the next clean boundary instead of here.
            return False
        if gate_task is not None and not gate_task.done():
            # mctlhq/mctl-agents#519: never hop while a merge-approval wait
            # is in flight -- the wait is a plain `asyncio.Task` wrapping a
            # `run_gated_action` call, which cannot be carried across a
            # continue_as_new boundary. Same rule as the shepherd tick above:
            # the suggestion stays true once crossed, so the hop happens at
            # the next clean boundary (once the gate task settles) instead.
            return False
        if hops >= MERGE_WATCH_MAX_HOPS:
            workflow.logger.error(
                "merge watch has already hopped %d times (MERGE_WATCH_MAX_HOPS=%d) "
                "-- continuing to watch in this run until the deadline instead "
                "of hopping again",
                hops,
                MERGE_WATCH_MAX_HOPS,
            )
            return False
        info = workflow.info()
        # `is_continue_as_new_suggested` is a METHOD on `Info` in temporalio
        # 1.31.0 (temporalio/workflow/_context.py:186), not a property --
        # reading it without calling it is a bound method object, which is
        # always truthy, and would hop on the first poll of every watch.
        if info.is_continue_as_new_suggested():
            return True
        return info.get_current_history_length() >= MERGE_WATCH_HISTORY_FLOOR

    async def _apply_found_state(self, state: PRState, watch: _MergeWatchRun) -> None:
        """Book-keeping for a poll that resolved a pull request (#1021 M2b-1b).

        A verbatim extraction of `_watch_pr`'s found branch; the statement
        order, and so the command order, is unchanged.
        """
        watch.last = state
        self._last_pr = state
        watch.polls_without_pr = 0
        watch.terminal_status_polls = 0
        if state.state not in ("MERGED", "CLOSED"):
            # mctlhq/mctl-agents#516: an OPEN PR resolved at any
            # point in this watch guards the terminal-status
            # check in the not-found branch below -- once seen, a
            # later transient 404 (lost token access, a deleted
            # status file) still rides the existing
            # pr_lookup_grace_polls rule instead of ending the
            # watch as if no PR had ever existed.
            watch.saw_open_pr = True
        if watch.track_ownership and state.repo and state.number is not None:
            self._poll_index_for_heartbeat += 1
            await self._track_ownership(state)

    async def _terminal_claim(self, state: PRState, watch: _MergeWatchRun) -> None:
        """The terminal lifecycle-ownership write for a MERGED/CLOSED PR
        (#1021 M2b-1b); a verbatim extraction from `_watch_pr`."""
        if watch.track_ownership and self._owned_entity_id:
            done = await self._ownership(
                "terminal",
                # `or ""` like the head_sha below: the fields
                # are Optional on PRState, and the block is
                # guarded by _owned_entity_id, which is only
                # set when repo was present. Narrowing it for
                # the type checker rather than for the reader.
                repo=state.repo or "",
                number=state.number or 0,
                head_sha=state.head_sha or "",
                reason=f"pull request {(state.state or '').lower()}",
            )
            self._finish_claim(
                "terminal", done, state.repo or "", state.number or 0
            )

    async def _wait_unless_abandoned(self, duration: timedelta) -> bool:
        """Wait `duration`, ending early on abandon. True when abandoned."""
        if self._abandoned:
            return True
        if duration <= timedelta(0):
            return False
        try:
            await workflow.wait_condition(lambda: self._abandoned, timeout=duration)
            return True
        except TimeoutError:
            return False  # a workflow cancel is NOT caught here

    async def _settle_watch_work(self, watch: _MergeWatchRun, service: str, slug: str) -> bool:
        """Cancel and drain the in-flight shepherd tick and merge gate.
        True when at least one was in flight (an own attempt unobserved)."""
        in_flight = [t for t in (watch.tick_task, watch.gate_task) if t is not None and not t.done()]
        for t in in_flight:
            t.cancel()
        if in_flight:
            await workflow.wait(in_flight)
        await self._settle_tick(watch.tick_task, service, slug)
        await self._settle_gate(
            watch.gate_task, service, slug,
            repo=(watch.last.repo if watch.last is not None else None) or "",
            number=(watch.last.number if watch.last is not None else None) or 0,
            poll_index=watch.poll_index,
        )
        watch.tick_task = None
        watch.gate_task = None
        return bool(in_flight)

    async def _final_pr_read(self, watch: _MergeWatchRun, service: str, slug: str) -> _FinalRead:
        """One final-read set: up to FINAL_READ_ATTEMPTS reads of the PR."""
        for attempt in range(FINAL_READ_ATTEMPTS):
            if attempt and await self._wait_unless_abandoned(FINAL_READ_BACKOFF):
                return _FinalRead(None, True)
            try:
                state = await workflow.execute_activity(
                    get_pr_state,
                    args=[service, slug],
                    start_to_close_timeout=PR_STATE_TIMEOUT,
                    retry_policy=PR_STATE_RETRY_POLICY,
                )
            except ActivityError:
                state = None  # includes a cancelled attempt: accepted interim limit (S3)
            if state is not None and state.found:
                await self._apply_found_state(state, watch)
                terminal = state.state in ("MERGED", "CLOSED")
                return _FinalRead(state, self._abandoned and not terminal)
            if self._abandoned:
                return _FinalRead(None, True)
        return _FinalRead(None, False)

    def _settled(self, decision: _WatchDecision) -> _WatchDecision:
        self._watch_unrecorded = False
        return decision

    async def _decide_watch_end(
        self, exit_name: str, watch: _MergeWatchRun, service: str, slug: str
    ) -> _WatchDecision:
        """The deadline decision (#1052, 1d-2a; inert, no production caller):
        settle, read the PR, decide. `_watch_unrecorded` is True from the
        start and stays True on `unrecorded` and on any exception."""
        assert exit_name == "deadline"  # noqa: S101 -- the other exits are 1d-4
        self._watch_unrecorded = True
        unobserved = await self._settle_watch_work(watch, service, slug)
        settled_at = workflow.now()
        if self._abandoned:
            return self._settled(_WatchDecision("abandoned", watch.last))
        read = await self._final_pr_read(watch, service, slug)
        if read.abandoned:
            return self._settled(_WatchDecision("abandoned", read.fresh or watch.last))
        fresh = read.fresh
        if (
            fresh is not None
            and fresh.state == "OPEN"
            and fresh.head_sha
            and fresh.head_sha == self._gate_ran_head
        ):
            unobserved = True
        if unobserved and (fresh is None or fresh.state == "OPEN"):
            if await self._wait_unless_abandoned(settled_at + GATED_ACTIVITY_TIMEOUT - workflow.now()):
                return self._settled(_WatchDecision("abandoned", fresh or watch.last))
            read = await self._final_pr_read(watch, service, slug)
            if read.abandoned:
                return self._settled(_WatchDecision("abandoned", read.fresh or watch.last))
            fresh = read.fresh
        if fresh is not None and fresh.state in ("MERGED", "CLOSED"):
            await self._terminal_claim(fresh, watch)
            return self._settled(_WatchDecision("final", fresh))
        if fresh is not None and not unobserved:
            return self._settled(_WatchDecision("open", fresh))
        if self._abandoned:
            return self._settled(_WatchDecision("abandoned", fresh or watch.last))
        return _WatchDecision("unrecorded", fresh or watch.last)

    async def _watch_pr(
        self, service: str, slug: str, resume: MergeWatchResume | None = None
    ) -> _WatchOutcome:
        """Poll get_pr_state until the PR reaches a terminal state -- or,
        once this run's history is large enough, break out with a resume
        record for `run`/`_resume_merge_watch` to continue_as_new with
        (mctl-agents#404 v2).

        Observational, fail-open for the read-error exit: a persistently
        failing read (GitHub outage outlasting the activity retries) returns
        the last known state instead of failing a loop whose implement
        already succeeded. That state is the last observed one, not a
        verified final answer. The DEADLINE exit of a patched watch is
        different (mctl-agents#1055): it reads the PR once more through
        `_decide_watch_end` and, when that state cannot be established, fails
        closed with `MERGE_WATCH_RECONCILE_UNRECORDED`, retaining the claim.
        Later slices (#1021 M2b-1d) mark the remaining exits. Returns
        a `last` of None when no PR link ever appeared within the grace
        polls -- UNLESS this is a resumed run carrying an abandon, in which
        case the carried `resume.last_pr` is returned instead: task 5a's
        guard must not erase the PR state an earlier run already observed.

        An already-true `self._abandoned` on a RESUMED call is deliberately
        NOT an early return here (round 2 on mctl-agents#404 v2, claude +
        agy P2): an early return before `try` would skip this method's own
        `finally`, which is what releases the lifecycle-ownership claim a
        hop kept held. Instead, when `resume` carries the claim
        (`track_ownership`/`owned_entity_id`, rehydrated by
        `_resume_merge_watch` before this call), execution falls through to
        the `while` loop below, whose own `not self._abandoned` condition is
        already false on entry -- the loop body never runs, but `finally`
        still does, issuing the same relinquishing write a normal
        (non-hopped) watch end would. `last` stays `resume.last_pr`,
        matching what the old guard used to return directly.

        The narrow case that IS still an early return: `resume is None` and
        `self._abandoned` is already true. Unreachable in production --
        `run()` checks `self._abandoned` immediately before ever calling
        `_watch_pr(target_repo, slug)` with no resume (see `run`, just above
        the `merge-detection` patch check) -- so no ownership claim can be
        outstanding here to release; this call shape only exists as a direct
        unit-test entry point with no workflow context.
        """
        if resume is None and self._abandoned:
            return _WatchOutcome(last=None)
        if resume is not None:
            # The ABSOLUTE deadline the first run of this watch computed.
            # Never recomputed here -- doing so would restart the 14-day
            # clock on every hop instead of staying bounded from the first
            # poll of the watch.
            deadline = _as_utc(resume.deadline)
        else:
            deadline = workflow.now() + MERGE_WATCH_DEADLINE
        polls_without_pr = resume.polls_without_pr if resume is not None else 0
        last: PRState | None = resume.last_pr if resume is not None else None
        # mctl-agents#404 v2: evaluated once, beside the markers below,
        # exactly like them -- an execution whose history predates this
        # marker keeps polling in one run for the rest of its life
        # (migration by attrition, tests/test_patch_memoization.py).
        hop_enabled = workflow.patched("merge-watch-continue-as-new")
        if resume is not None:
            # Carried, not re-derived: a continued run must not adopt a
            # different cadence/shepherd/ownership behaviour than the run
            # it replaces just because a patch marker was re-evaluated.
            cadence = CADENCE if resume.fast_cadence else LEGACY_CADENCE
            self._cadence = cadence
            shepherd_in_loop = resume.shepherd_in_loop
            self._shepherd_in_loop = shepherd_in_loop
            concurrent_ticks = resume.concurrent_ticks
            track_ownership = resume.track_ownership
            proposal_terminal_end = resume.proposal_terminal_end
            terminal_reconcile = resume.terminal_reconcile
            saw_open_pr = resume.saw_open_pr
            terminal_status_polls = resume.terminal_status_polls
        else:
            # In-loop shepherd (#213): evaluated once — the marker also fixes
            # whether tick commands appear in this execution's history at all.
            # Poll interval, tick cadence and every poll COUNT below, as one
            # value (#213 follow-up). Its own marker because it changes both the
            # timer durations and the number of activities a poll schedules: an
            # execution recorded under the old 30-min/4-h cadence must keep
            # replaying it, and `_Cadence` is what lets it.
            cadence = CADENCE if workflow.patched("fast-shepherd-cadence") else LEGACY_CADENCE
            self._cadence = cadence
            shepherd_in_loop = workflow.patched("shepherd-in-loop")
            # Published to the sweeper via the shepherd_in_loop query the moment
            # the watch starts, not at the first tick a poll later: between those
            # two points this execution IS the owner, and the cron must already
            # be standing down.
            if shepherd_in_loop and not await _shepherd_is_pinned():
                # Decline the claim rather than fail (round 2 on #241). The
                # first fix raised here, which failed the whole workflow after
                # investigate, approve and implement had all succeeded —
                # contradicting this function's own fail-open contract and
                # throwing away merge detection and deploy observation over a
                # tick that is an optimisation, not correctness. But it cannot
                # simply be left to _shepherd_tick either: that runs as a
                # background task whose exceptions it swallows, so the loop
                # would keep answering shepherd_in_loop=True while the sweeper
                # stood down and nothing shepherded the PR for 14 days (codex
                # P1, claude P2). Declining gives the same protection with no
                # loss: nothing runs unpinned, and the cron sweeper picks the
                # proposal up exactly as it did before #213.
                workflow.logger.warning(
                    "no released shepherd image — %s/%s keeps watching but leaves "
                    "shepherding to the cron sweeper",
                    service,
                    slug,
                )
                shepherd_in_loop = False
            self._shepherd_in_loop = shepherd_in_loop
            # #231: run the tick concurrently so polling continues while it
            # runs. Awaiting it inline stalled merge detection for the tick's
            # whole duration — up to the 2 h SDK_STEP_TIMEOUT when the shepherd
            # spawns a follow-up implementation, against a 30-min poll
            # interval. Its own marker, because it changes the ORDER of
            # commands in history: executions that already recorded a
            # sequential tick must keep replaying one.
            concurrent_ticks = shepherd_in_loop and workflow.patched("concurrent-shepherd-tick")
            # Lifecycle ownership (mctlhq/.github#57). Gated on the same claim as
            # the in-loop shepherd: if this execution declined to shepherd, the
            # cron sweeper owns the PR and this loop must not record itself as the
            # owner. Its own marker, because it adds commands to history.
            track_ownership = shepherd_in_loop and workflow.patched("lifecycle-ownership")
            # mctlhq/mctl-agents#516: evaluated once here, in the fresh-start
            # arm only -- carried across a hop (MergeWatchResume field above)
            # rather than re-evaluated, same rule as every other marker in
            # this block. `saw_open_pr` starts False: no poll of this watch
            # has resolved an OPEN PR yet.
            proposal_terminal_end = workflow.patched(PROPOSAL_TERMINAL_PATCH)
            terminal_reconcile = workflow.patched(MERGE_WATCH_RECONCILE_PATCH)
            saw_open_pr = False
            terminal_status_polls = 0
            # NOTE (ADR-010 phase 2, #352): there is deliberately no
            # "lifecycle-claims" patch marker here. This PR reverted the watch-end
            # write to a bare `release` because nothing in this repository calls
            # `handoff/complete` yet, so the branch the marker would gate does not
            # exist. A `workflow.patched` call writes a marker into EVERY new
            # execution's history and can only be retired through
            # `deprecate_patch` plus a second deploy — a cost with no branch to
            # pay for. The marker belongs in the change that actually ships the
            # handoff (#353), where it will guard a real fork in behaviour.
            if track_ownership:
                # ADR-010 §12 asks for the resolved policy to be recorded on the
                # row, so "why does this actor own it" is answerable without
                # reconstructing a CWFT env var in another repository. Both are
                # derived here, once, because this is where service and slug are
                # in scope — and both are plain strings, so no policy lookup runs
                # inside workflow code.
                self._proposal_ref = f"{service}/{slug}"
                self._policy_ref = f"devloop:{service}"

        # mctlhq/mctl-agents#519: evaluated once, like `hop_enabled` just
        # above -- NOT carried through `MergeWatchResume`, so a continued run
        # (a fresh history) re-evaluates it against the currently deployed
        # code exactly as `hop_enabled` does, and an execution whose history
        # predates this marker never enters the gate at all (migration by
        # attrition, tests/test_patch_memoization.py).
        gate_enabled = workflow.patched(MERGE_GATE_PATCH)
        poll_index = resume.poll_index if resume is not None else 0
        watch = _MergeWatchRun(
            last=last,
            polls_without_pr=polls_without_pr,
            terminal_status_polls=terminal_status_polls,
            saw_open_pr=saw_open_pr,
            track_ownership=track_ownership,
            poll_index=poll_index,
            terminal_reconcile=terminal_reconcile,
        )
        shepherd_ticks = resume.shepherd_ticks if resume is not None else 0
        hops = resume.hops if resume is not None else 0
        polls_this_run = 0
        # Set when the loop breaks out to continue_as_new rather than
        # because the watch genuinely ended. The `finally` block below reads
        # this to decide whether to issue the relinquishing lifecycle write
        # -- a hop must keep the claim, never release/terminal it.
        hopping = False
        resume_record: MergeWatchResume | None = None
        # Set (mctlhq/mctl-agents#516) when the not-found branch below ends
        # the watch on the proposal's own terminal status. "" on every other
        # exit -- the `finally` block's `reason=` and the final
        # `_WatchOutcome.ended` both read it.
        watch_ended = ""
        # Set only by the deadline decision below (mctl-agents#1055).
        watch_end = ""
        decision_kind = ""
        try:
            # mctl-agents#420: `and not self._abandoned` lets an `abandon`
            # signal cut a 14-day merge watch short at its next poll boundary
            # while still running this `finally` block, so the
            # lifecycle-ownership row is released rather than left active --
            # the reason `abandon` is a signal and not a Temporal `terminate`.
            while workflow.now() < deadline and not self._abandoned:
                if hop_enabled and self._merge_watch_hop_suggested(
                    polls_this_run=polls_this_run, tick_task=watch.tick_task, gate_task=watch.gate_task, hops=hops
                ):
                    hopping = True
                    if watch.gate_task is not None:
                        # The hop predicate refuses while a gate attempt is in
                        # flight, so this one is done. Finish it BEFORE the
                        # resume record is built, so a settled head it
                        # records is carried into the continued run.
                        self._finish_gate(
                            watch.gate_task, service, slug,
                            repo=(watch.last.repo if watch.last is not None else None) or "",
                            number=(watch.last.number if watch.last is not None else None) or 0,
                            poll_index=watch.poll_index,
                        )
                        watch.gate_task = None
                    remaining = deadline - workflow.now()
                    workflow.logger.info(
                        "merge watch for %s/%s hopping via continue_as_new: "
                        "history_length=%d polls_this_run=%d hop=%d remaining=%s",
                        service,
                        slug,
                        workflow.info().get_current_history_length(),
                        polls_this_run,
                        hops + 1,
                        remaining,
                    )
                    resume_record = MergeWatchResume(
                        service=service,
                        slug=slug,
                        deadline=deadline.isoformat().replace("+00:00", "Z"),
                        last_pr=watch.last,
                        polls_without_pr=watch.polls_without_pr,
                        poll_index=watch.poll_index,
                        shepherd_ticks=shepherd_ticks,
                        fast_cadence=cadence is CADENCE,
                        shepherd_in_loop=shepherd_in_loop,
                        concurrent_ticks=concurrent_ticks,
                        track_ownership=watch.track_ownership,
                        proposal_terminal_end=proposal_terminal_end,
                        terminal_reconcile=watch.terminal_reconcile,
                        saw_open_pr=watch.saw_open_pr,
                        terminal_status_polls=watch.terminal_status_polls,
                        owned_entity_id=self._owned_entity_id,
                        owner_epoch=self._owner_epoch,
                        owned_head_sha=self._owned_head_sha,
                        poll_index_for_heartbeat=self._poll_index_for_heartbeat,
                        claim_refused=self._claim_refused,
                        claim_refused_until_poll=self._claim_refused_until_poll,
                        refused_by_type=self._refused_by_type,
                        refused_by_id=self._refused_by_id,
                        refusals_observed=self._refusals_observed,
                        unknown_acquires=self._unknown_acquires,
                        unknown_progress=self._unknown_progress,
                        unknown_heartbeats=self._unknown_heartbeats,
                        proposal_ref=self._proposal_ref,
                        policy_ref=self._policy_ref,
                        merge_gate_execution_id=self._merge_gate_execution_id,
                        merge_gate_trace_id=self._merge_gate_trace_id,
                        merge_gate_settled_head=self._gate_settled_head,
                        gate_ran_head=self._gate_ran_head,
                        last_lifecycle_op=self._last_lifecycle_op,
                        last_lifecycle_op_landed=self._last_lifecycle_op_landed,
                        claim_abandoned=self._claim_abandoned,
                        abandoned=self._abandoned,
                        abandon_reason=self._abandon_reason,
                        hops=hops + 1,
                    )
                    break
                try:
                    state: PRState = await workflow.execute_activity(
                        get_pr_state,
                        args=[service, slug],
                        start_to_close_timeout=PR_STATE_TIMEOUT,
                        retry_policy=PR_STATE_RETRY_POLICY,
                    )
                except ActivityError as exc:
                    # A read outage longer than the activity's retries must not
                    # abort a 14-day watch — ride KNOWN-transient failures out
                    # and poll again next interval (the deadline still bounds
                    # the loop). But only those: get_pr_state wraps every
                    # expected read failure in ProposalListingError, and an
                    # activity timeout is transport by definition, so anything
                    # else here is an unexpected bug in the activity — retrying
                    # that for 14 days would silently mask the defect (agy P2
                    # round 3). End the watch with the last observed state
                    # instead; implement already succeeded, so the loop's
                    # outcome must still not become a workflow failure.
                    cause = exc.cause
                    if not _is_transient(exc):
                        workflow.logger.warning(
                            "get_pr_state failed with a non-transient error for "
                            "%s/%s — ending the merge watch with the last "
                            "observed state: %r",
                            service,
                            slug,
                            cause,
                        )
                        return _WatchOutcome(last=watch.last)
                    workflow.logger.warning(
                        "get_pr_state failed after retries for %s/%s — retrying "
                        "next poll interval",
                        service,
                        slug,
                    )
                    await workflow.sleep(cadence.poll_interval)
                    continue
                if state.found:
                    await self._apply_found_state(state, watch)
                    if state.state in ("MERGED", "CLOSED"):
                        # A gate attempt that just merged this PR is finished
                        # by `_settle_gate` in the `finally` below, which logs
                        # MERGE_APPROVED on this exit as on every other.
                        await self._terminal_claim(state, watch)
                        return _WatchOutcome(last=state)
                    # Counted only on a successful read, so a transient
                    # get_pr_state failure delays the next tick instead of
                    # consuming its boundary and dropping it for a whole
                    # tick period.
                    watch.poll_index += 1
                    if (
                        shepherd_in_loop
                        # Poll 1 happens at t=0 (the sleep is at the bottom of
                        # the loop), so a tick on it would fire before claude
                        # review has started. Harmless — it would decide `wait`
                        # — but it burns a tick from the budget for nothing.
                        and watch.poll_index > 1
                        and watch.poll_index % cadence.shepherd_tick_every_polls == 0
                        and shepherd_ticks < cadence.shepherd_ticks_max
                    ):
                        # The tick is the same one-shot the cron ran, scoped to
                        # exactly this proposal (service+slug → run_shepherd's
                        # targeted mode, which bypasses the ownership filter).
                        # A failed tick is logged, not fatal: the watch itself
                        # is the durable part, and the next tick retries.
                        if not concurrent_ticks:
                            # Legacy sequential path. Histories recorded before
                            # the concurrent-shepherd-tick marker interleave the
                            # tick's commands with the poll's in exactly this
                            # order; running them as a task instead would be a
                            # command mismatch on replay.
                            shepherd_ticks += 1
                            await self._shepherd_tick(service, slug)
                        elif watch.tick_task is not None and not watch.tick_task.done():
                            # Never two shepherds on one proposal: they would
                            # race on the same .status.yaml, and the tick cap
                            # accounting assumes one at a time. A boundary that
                            # lands on a still-running tick is skipped, not
                            # queued — and does not consume the budget.
                            workflow.logger.info(
                                "in-loop shepherd tick still running for %s/%s — "
                                "skipping this tick boundary",
                                service,
                                slug,
                            )
                        else:
                            # Drain the previous, already-finished tick
                            # before dropping the reference: after this
                            # rebind nothing else can retrieve its
                            # exception, and only the final task is
                            # guaranteed to reach _settle_tick.
                            if watch.tick_task is not None:
                                _drain_tick(watch.tick_task, service, slug)
                            shepherd_ticks += 1
                            watch.tick_task = asyncio.create_task(self._shepherd_tick(service, slug))
                    # The merge gate (mctlhq/mctl-agents#519): a background
                    # task beside this poll, never awaited inline -- see
                    # `_merge_gate`'s docstring. At most one in flight: while
                    # `gate_task` is not done it IS the pending human wait
                    # (`run_gated_action` awaits its whole child workflow
                    # internally), so a fresh attempt is never started on top
                    # of one already asking.
                    if gate_enabled and state.repo and state.number is not None and state.head_sha:
                        if (
                            watch.gate_task is not None
                            and not watch.gate_task.done()
                            and state.head_sha != self._gate_head
                        ):
                            # The head moved under an attempt still waiting on
                            # a human: that approval would be for a commit that
                            # is no longer the PR (the activity would refuse to
                            # merge it anyway). Cancel it and ask about the new
                            # head now, rather than after the old receipt
                            # expires.
                            workflow.logger.info(
                                "head of %s#%s moved from %s to %s -- cancelling the merge gate "
                                "waiting on the old head",
                                state.repo,
                                state.number,
                                self._gate_head,
                                state.head_sha,
                            )
                            await self._settle_gate(
                                watch.gate_task, service, slug,
                                repo=state.repo, number=state.number, poll_index=watch.poll_index,
                            )
                            watch.gate_task = None
                        if watch.gate_task is not None and watch.gate_task.done():
                            self._finish_gate(
                                watch.gate_task, service, slug,
                                repo=state.repo, number=state.number, poll_index=watch.poll_index,
                            )
                            watch.gate_task = None
                        execution_id = trace_id = ""
                        if watch.gate_task is None and self._gate_may_start(
                            head_sha=state.head_sha, poll_index=watch.poll_index
                        ):
                            execution_id, trace_id = await self._merge_gate_identity()
                        if watch.gate_task is None and execution_id:
                            # Bounded by the watch's remaining budget AND the
                            # wait's own hard ceiling, which exists for the
                            # receipt whose expiry is unreadable.
                            remaining_budget = min(
                                (deadline - workflow.now()).total_seconds(), float(DEFAULT_MAX_WAIT_SECONDS)
                            )
                            self._gate_head = state.head_sha
                            watch.gate_task = asyncio.create_task(self._merge_gate(
                                repo=state.repo,
                                number=state.number,
                                head_sha=state.head_sha,
                                service=service,
                                slug=slug,
                                execution_id=execution_id,
                                trace_id=trace_id,
                                max_wait_seconds=remaining_budget,
                            ))
                else:
                    watch.polls_without_pr += 1
                    if watch.last is None and state.number is not None:
                        # A PR link IS recorded but cannot be resolved right now
                        # (repo/PR deleted, token lost access, wrong-repo link).
                        # Preserve the reference in the result — it is the only
                        # diagnostic pointer an operator gets. Only when nothing
                        # better exists: a previously RESOLVED state must not be
                        # downgraded to a found=False reference by a later 404.
                        watch.last = state
                    # mctlhq/mctl-agents#516: end the watch here, before the
                    # grace-polls give-up below, when the proposal's own
                    # status has gone loop-terminal AND this same poll found
                    # no pull request AND no OPEN pull request has resolved
                    # earlier in this watch. Checked ONLY in this not-found
                    # branch -- an OPEN PR with a terminal-set status (e.g.
                    # needs-triage/merge-conflict, mctl-agents#511) is a
                    # human-wait state the in-loop shepherd tick's reconcile
                    # repair resolves, not a dead end. `not saw_open_pr` is
                    # what stops a PR that WAS open and then becomes
                    # momentarily unresolvable (a transient 404, lost token
                    # access) from being treated as "no pull request ever
                    # existed" -- that case still rides out
                    # pr_lookup_grace_polls exactly as before.
                    terminal_status = (
                        _loop_terminal_status(state.proposal_status) if proposal_terminal_end else ""
                    )
                    # Confirmed over PROPOSAL_TERMINAL_CONFIRM_POLLS consecutive
                    # polls, never on one possibly-stale read: any poll that
                    # resolves a PR or reads a live status resets the count.
                    watch.terminal_status_polls = (
                        watch.terminal_status_polls + 1 if terminal_status and not watch.saw_open_pr else 0
                    )
                    if watch.terminal_status_polls >= PROPOSAL_TERMINAL_CONFIRM_POLLS:
                        watch_ended = f"proposal {terminal_status}"
                        break
                    # Give up after GRACE consecutive unresolvable polls — this
                    # covers the link never appearing, a recorded PR that stays
                    # unresolvable, AND a status file deleted after the PR was
                    # once found (agy P3's zombie loop). The counter resets on
                    # every successful resolve, so one transient blip never
                    # ends the watch.
                    if watch.polls_without_pr >= cadence.pr_lookup_grace_polls:
                        workflow.logger.warning(
                            "merge watch for %s/%s giving up after %d consecutive "
                            "polls without a resolvable PR (last=%s)",
                            service,
                            slug,
                            watch.polls_without_pr,
                            "none" if watch.last is None else (watch.last.pr_url or "unresolved"),
                        )
                        return _WatchOutcome(last=watch.last)
                # Counted only after a poll that reached here -- i.e. one
                # that neither hopped nor returned above -- so "at least one
                # completed poll in this run" (the hop predicate's own
                # guard) means what it says.
                polls_this_run += 1
                await workflow.sleep(cadence.poll_interval)
            else:
                # The loop condition went false. Only a patched (or resumed
                # patched) watch decides; an ordinary operator abandon keeps
                # today's path and `watch_end == ""`. `break`/`return` exits
                # skip this arm.
                if watch.terminal_reconcile and not self._abandoned:
                    decision = await self._decide_watch_end("deadline", watch, service, slug)
                    decision_kind = decision.kind
                    if decision.last is not None:
                        watch.last = decision.last
                    if decision.kind == "final":
                        return _WatchOutcome(last=decision.last, watch_end=WATCH_END_FINAL_READ)
                    if decision.kind == "open":
                        watch_end = WATCH_END_FINAL_READ
                    elif decision.kind == "abandoned":
                        watch_end = WATCH_END_ABANDONED_UNVERIFIED
                    # "unrecorded": the flag stays True; `finally` keeps the claim.
        finally:
            await self._settle_tick(watch.tick_task, service, slug)
            # mctlhq/mctl-agents#519: same rule as the shepherd tick above --
            # every exit from this watch (MERGED/CLOSED, the #516 terminal
            # exit, the deadline, `abandon`, a hop) must leave no pending
            # merge-gate task behind.
            await self._settle_gate(
                watch.gate_task, service, slug,
                repo=(watch.last.repo if watch.last is not None else None) or "",
                number=(watch.last.number if watch.last is not None else None) or 0,
                poll_index=watch.poll_index,
            )
            # A hop keeps the claim: this run is not the one relinquishing
            # it, the continued run is still watching, and the owner id
            # (workflow_id) plus the epoch both stay valid across
            # continue_as_new. Skipping this block on `hopping` is what
            # keeps `test_abandon_signal_cuts_short_a_merge_watch_and_releases_ownership`
            # (an ABANDON, which releases) independent of a HOP (which does
            # not) -- the two are mutually exclusive by construction, since
            # the hop predicate refuses to fire while `self._abandoned`.
            if not hopping and not self._watch_unrecorded and watch.track_ownership and self._owned_entity_id:
                # The watch ended without the PR reaching a terminal state —
                # the deadline expired, or the PR stopped resolving. RELEASE,
                # not terminal: the work remains and somebody must be able to
                # pick it up, which is precisely the zero-owner gap #239
                # describes. Released is the state Acquire can take.
                repo, _, raw_number = self._owned_entity_id.partition("#")
                # Parsed once. The entity id is this loop's own construction
                # (`EntityRef.for_pull_request`), so the digits are there — but
                # the conversion used to sit inline in the _ownership call and
                # the raw string went on to the log, which is how the two
                # readings of `number` in this block drifted apart.
                number = int(raw_number) if raw_number.isdigit() else 0
                # Pick the op from what the PR actually reached. A terminal
                # write that failed leaves the claim behind deliberately (the
                # branch above says so), and the watch then ends on a MERGED
                # PR — releasing it here would mark a finished entity as
                # "somebody must take this", which is the one state this
                # contract defines as work remaining.
                terminal_state = watch.last is not None and watch.last.state in ("MERGED", "CLOSED")
                # Non-terminal end: still a bare RELEASE, not "handoff-start".
                # `handoff-start` writes a HOLDING `handing-off` state
                # (contract.py) that only `/handoff/complete` can resolve —
                # and nothing in this repository calls `handoff/complete`
                # anywhere (no reconciler yet, #353), so issuing
                # `handoff-start` here would leave the row stuck in
                # `handing-off` forever, which is worse than the zero-owner
                # gap a release leaves. Revert to `release` until a completer
                # exists; the flip back to `handoff-start` belongs to #353,
                # together with the patch marker that must gate it.
                op = "terminal" if terminal_state else "release"
                done = await self._ownership(
                    op,
                    repo=repo,
                    number=number,
                    # The head this watch last saw. `_payload` sends `version`
                    # unconditionally, so omitting it made the LAST write of
                    # the watch the only one carrying an empty one — and the
                    # version is what the row records about the entity it is
                    # letting go of.
                    head_sha=(watch.last.head_sha or "") if watch.last is not None else "",
                    # mctlhq/mctl-agents#516: `watch_ended` is a defensive
                    # fallback here only. The terminal-status break cannot
                    # reach this write today: a claim (`_owned_entity_id`) is
                    # only taken on a found poll, which also sets
                    # `saw_open_pr` and so rules that break out. If a future
                    # path combines them, the row names the status rather
                    # than the generic text.
                    reason=(
                        f"pull request {(watch.last.state or '').lower()}"
                        if terminal_state and watch.last is not None
                        else (watch_ended or "merge watch ended without a terminal pull-request state")
                    ),
                )
                # Same policy as the in-loop terminal path, and now the same
                # code: two phrasings of one rule is how they came to disagree.
                #
                # The guard used to be unfalsifiable — the workflow returns on
                # the next line and `_owned_entity_id` was never read again, so
                # no test could turn it red, and the comment here said so. The
                # `lifecycle_claim` query is the reader that fixes that:
                # Temporal serves queries against completed executions, so the
                # terminal value of these fields is observable exactly when the
                # question is asked.
                self._finish_claim(op, done, repo, number)
            elif not hopping and self._watch_unrecorded and watch.track_ownership:
                # Fail closed: the deadline decision could not establish the
                # PR state (or was unwound by an exception/cancel), so no
                # release/terminal is written; the reconciler reaps the claim.
                workflow.logger.warning(
                    "%s repo=%s workflow=%s exit=deadline last=%s",
                    MERGE_WATCH_RECONCILE_UNRECORDED,
                    self._owned_entity_id.partition("#")[0] if self._owned_entity_id else None,
                    workflow.info().workflow_id,
                    (watch.last.state if watch.last is not None else None),
                )
            # After the LAST relinquishing write of this watch, whichever path
            # made it. One metric line per abandoned entity, not per failed
            # attempt — see _report_claim_abandonment. Also skipped on a hop:
            # a hop never attempts a relinquishing write, so `_claim_abandoned`
            # cannot have changed here, and reporting it again per hop would
            # turn a once-per-entity metric into one per continuation.
            # Deliberately NOT guarded by `_watch_unrecorded` (mctl-agents#1055
            # R10): an unrecorded end makes no relinquishing attempt, so this
            # still reports a claim an earlier failed write abandoned, once.
            if not hopping and watch.track_ownership:
                self._report_claim_abandonment()
        if hopping:
            assert resume_record is not None  # noqa: S101 -- set right before every `break` above
            return _WatchOutcome(last=watch.last, resume=resume_record)
        if decision_kind == "unrecorded":
            raise ApplicationError(
                "merge watch deadline: pull-request state not established; claim retained",
                type=MERGE_WATCH_RECONCILE_UNRECORDED,
                non_retryable=True,
            )
        return _WatchOutcome(last=watch.last, ended=watch_ended, watch_end=watch_end)
