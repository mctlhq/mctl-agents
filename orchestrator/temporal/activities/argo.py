"""Activity: submit an mctl-api operation (which maps 1:1 to an Argo
ClusterWorkflowTemplate, e.g. "mctl-agents-investigate") and poll it to a
terminal status.

Retry ownership (plan phase 4's explicit rule): the CWFTs already retry
*within* a run — on a failed attempt they re-run on a second OAuth account
(claude-code-oauth-token-2), which exists precisely because the first
account hits the five-hour 429. A Temporal RetryPolicy that re-submitted
would multiply real SDK runs (3 attempts x 2 accounts = 6), burning quota
hardest exactly when it's already exhausted. To get resumability without
that multiplication, this activity distinguishes "retry before submission
happened" (must re-submit) from "retry after submission happened" (must
NOT re-submit, only resume polling): the first successful submission is
recorded via `activity.heartbeat(workflow_name)` before the poll loop
starts, and a new attempt reads it back via
`activity.info().heartbeat_details` — if present, submission is skipped
entirely and polling resumes against the same Argo workflow name.
DevLoopWorkflow's retry policy for this activity may therefore allow a
small number of attempts (see SDK_STEP_RETRY_POLICY in workflows/dev_loop.py)
without a retry resubmitting once a workflow_name has actually been
heartbeated — including a response mctl-api returned 2xx for but whose body
couldn't be parsed for a name (see _SUBMITTED_UNKNOWN_NAME below), which
fails loudly on retry rather than guessing. The one gap this doesn't close:
a crash strictly between the Argo POST succeeding and that first heartbeat
call landing at the Temporal server — no I/O happens in between, so it's
vanishingly unlikely, but not impossible.

Do not re-read Argo for a result: mctl-agents-investigate carries
ttlStrategy.secondsAfterCompletion=86400, so a workflow that resumes after
that finds the Argo Workflow gone. This activity returns the terminal
result at completion time; callers must persist whatever they need (see
activities/state.py's record_execution) rather than re-querying Argo later.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from temporalio import activity

from orchestrator import tracing
from orchestrator.temporal.constants import IMPLEMENTATION_OPERATION
from orchestrator.temporal.implement_outcome import ImplementerObservation, PreStartReason, observe_implementer
from orchestrator.temporal.mctl_client import MCTL_API_BASE_URL, auth_headers

REQUEST_TIMEOUT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 15.0
# Argo Workflow status.phase terminal values. "" / "Pending" / "Running" all
# mean "keep polling" — anything not in this set is treated as non-terminal
# rather than guessed at, since a not-yet-populated status block also reads
# as an empty phase right after submission.
TERMINAL_PHASES = frozenset({"Succeeded", "Failed", "Error"})
# mctl-api's audit.Status values (internal/audit/logger.go) that map to a
# terminal Argo phase, for the case where the Workflow object itself is gone
# (mctl-agents#501): the response carries "audit" and a "note" but no "live"
# block, because ttlStrategy already reaped it. "submitted" and "expired"
# are deliberately absent — "submitted" means mctl-api itself never saw a
# terminal outcome, and "expired" means the reconciler gave up waiting for
# one, so neither is a result this activity may return as a fact.
TERMINAL_AUDIT_PHASES = {"succeeded": "Succeeded", "failed": "Failed", "error": "Error"}
# mctl-api (internal/api/handlers_read.go) omits "live" for TWO different
# reasons, and only one of them means the Workflow is actually gone:
#   - NotFound:            note = "Live status unavailable: " + err
#   - any other API/cluster error: note = "Live status unavailable
#     (cluster-side error, not confirmed missing): " + err
# The second is a plain "could not observe", not "observed absent" (AGENTS.md
# review on #1247) — a dial-tcp blip or an RBAC hiccup says nothing about
# whether the Workflow exists, and a run that is very much alive must not be
# abandoned because mctl-api's cluster read happened to fail a few times in a
# row. Only the first shape counts toward MAX_CONSECUTIVE_GONE_POLLS; the
# second (and anything that doesn't match either known shape, which is safer
# read as "could not observe" than guessed at) ends that streak and counts
# toward MAX_POLLS_WITHOUT_LIVE only, below.
# The note is compared whole, not by prefix: a cut-off one confirms nothing.
_NOT_FOUND_NOTES = (
    'Live status unavailable: workflows.argoproj.io "{name}" not found',
    # mctl-api#1360, for DevLoop-shaped ids: Temporal was asked first.
    "Live status unavailable: no DevLoopWorkflow in Temporal, and in Argo: "
    'workflows.argoproj.io "{name}" not found',
)


def _confirms_gone(body: dict[str, Any], workflow_name: str) -> bool:
    """mctl-api says it looked and this Workflow is not there: it leaves the
    `live` key out (an explicit null is not its answer) and its note is the
    API server's own NotFound text for this name."""
    return "live" not in body and body.get("note") in [n.format(name=workflow_name) for n in _NOT_FOUND_NOTES]


# How many consecutive polls may find the Workflow CONFIRMED gone (200 OK,
# no "live" block, and mctl-api said so via a NotFound note) with no
# terminal audit status to fall back on, before this activity fails rather
# than polling toward SDK_STEP_TIMEOUT for a workflow that, by definition,
# no longer exists to transition to anything (#501). Strictly consecutive:
# a poll that could not observe the Workflow (cluster-side error, failed
# request) neither counts as "gone" nor joins the gone polls around it.
MAX_CONSECUTIVE_GONE_POLLS = 3
# How many consecutive poll failures (mctl-api 5xx, network blip) to ride
# out before giving up. Because this activity runs with maximum_attempts=1
# (see the module docstring), letting any single poll failure propagate
# would kill the whole activity hours into an already-submitted Argo run —
# losing track of it entirely, since the workflow_name isn't persisted
# anywhere else. At POLL_INTERVAL_SECONDS=15s, this rides out ~5 minutes of
# a down mctl-api before finally raising.
MAX_CONSECUTIVE_POLL_ERRORS = 20
# How many polls in a row may pass without a live read, whatever the reason:
# a failed request, a cluster-side read error, an unrecognised note, or a
# "gone" answer. Only a "live" block resets it. The gone streak above is
# broken by every unobserved poll, so on its own it would let answers that
# alternate between "gone" and "could not observe" hold the slot until
# SDK_STEP_TIMEOUT; this is the bound that ends any such mix. Same length as
# MAX_CONSECUTIVE_POLL_ERRORS, because all of these are the same condition:
# the Workflow's state has not been established for ~5 minutes.
MAX_POLLS_WITHOUT_LIVE = MAX_CONSECUTIVE_POLL_ERRORS


@dataclass(frozen=True)
class SubmitAndWaitInput:
    # mctl-api operation name — matches the target ClusterWorkflowTemplate
    # name 1:1 for every mctl-agents-* operation (see
    # internal/operations/registry.go and AgentManifest.cluster_workflow_template).
    operation: str
    params: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowResult:
    workflow_name: str
    phase: str  # Succeeded | Failed | Error
    started_at: str | None = None
    finished_at: str | None = None
    # What the implementer itself did, for the implement operation only
    # (#395; see implement_outcome.py). None on every other operation and
    # on results recorded before these fields existed — which the
    # classifier treats as "unknown", never as "did not run".
    implementer_ran: bool | None = None
    implementer_phase: str | None = None
    implementer_started_at: str | None = None
    finalization_phase: str | None = None
    # WHY a pre_start verdict never started (#418) — "lock_wait",
    # "unscheduled" or "unknown". None when `implementer_ran` is not False
    # (it ran, or the graph was never readable enough to say). Additive,
    # like the four fields above: an older recorded payload deserializes
    # with this defaulting to None.
    pre_start_reason: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.phase == "Succeeded"


# Runtime phases an implement submit passes through, published as the
# second heartbeat detail so Temporal's describe API can project them
# (mctl-agents#389). This IS the runtime-state surface: Temporal + Argo are
# the durable runtime state, git is the durable lifecycle state, and no
# in-progress marker is pushed to git mid-attempt.
#
#   admitted   a worker slot took the activity (schedule-to-start is over)
#   submitted  Argo accepted the workflow; the pod may still be Pending
#   running    an implementer pod is executing
PHASE_ADMITTED = "admitted"
PHASE_SUBMITTED = "submitted"
PHASE_RUNNING = "running"


# Heartbeat sentinel for "the POST succeeded (raise_for_status didn't raise,
# so Argo already created the run server-side) but the response body couldn't
# be parsed for a workflow name" — an edge case narrower than a submit
# failure: the SDK run already exists, we just don't know its name. A retry
# that sees this must NOT resubmit (that would duplicate the real SDK run,
# the one failure mode this whole resume design exists to prevent) — it
# fails loudly instead, for manual recovery, which is a strictly better
# outcome than a silent duplicate.
_SUBMITTED_UNKNOWN_NAME = "<submitted, workflow name unparseable>"


def _merge_observations(
    best: ImplementerObservation | None, latest: ImplementerObservation
) -> ImplementerObservation:
    """Fold a poll's observation into the best one seen so far.

    `ran=True` is sticky and keeps the `started_at` and phase that came
    with it; below that, the newest readable answer wins and unknown never
    outranks a definite one in either direction. `pre_start_reason` follows
    the same sticky rule as `ran=True`, in the other direction: once a
    `lock_wait` mark has been seen, a later poll whose terminal node message
    is gone (Argo can drop it mid-flight -> terminal) must not downgrade the
    reason to `unscheduled` or `unknown` (#418).
    """
    if best is None:
        return latest
    if best.ran is True or latest.ran is True:
        # A pod that ran cannot come to have not run.
        ran: bool | None = True
    elif latest.ran is not None:
        # The newest READABLE graph wins over an older one and over an
        # unreadable newer one. Unknown must not be sticky: the first poll
        # of a fresh workflow routinely sees no node map at all, and
        # letting that `None` outrank the definite `False` that arrives
        # once the node appears would classify every implementer killed
        # while Pending as an execution failure — the 2026-09-19 shape,
        # which is exactly the one that has to requeue.
        ran = latest.ran
    else:
        ran = best.ran
    if ran is not False:
        # A pod known (or now known) to have run, or a graph that has never
        # given a definite answer, carries no pre-start reason at all.
        reason: PreStartReason | None = None
    elif best.pre_start_reason == "lock_wait" or latest.pre_start_reason == "lock_wait":
        # Sticky: the poll that SEES the lock wait is mid-flight, and the
        # poll the terminal result is built from can find the node message
        # already gone.
        reason = "lock_wait"
    else:
        reason = latest.pre_start_reason if latest.pre_start_reason is not None else best.pre_start_reason
    return ImplementerObservation(
        ran=ran,
        phase=latest.phase if latest.phase is not None else best.phase,
        started_at=best.started_at if best.started_at is not None else latest.started_at,
        finalization_phase=(
            latest.finalization_phase if latest.finalization_phase is not None else best.finalization_phase
        ),
        pre_start_reason=reason,
    )


def _now_iso() -> str:
    return _iso(datetime.now(UTC)) or ""


def _iso(moment: datetime | None) -> str | None:
    """One spelling of an instant across the whole projection.

    `datetime.isoformat()` alone would put `+00:00` on a tz-aware value and
    no offset at all on a naive one, so the three timestamps in a heartbeat
    could arrive in three spellings and leave the consumer (#389) parsing
    all of them.
    """
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


_ISSUE_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([0-9]+)$")
_OPERATION_PREFIX = "mctl-agents-"

# The responder session holds MCTL_TOKEN, so its image comes from gitops only
# (mctlhq/mctl-gitops#1980). The workflow stopped sending a pin, but a run that
# was already past its registry lookup at the deploy must replay the old branch
# and still carries one. The activity is not replayed, so the pin ends here.
_GITOPS_IMAGE_OPERATION = "mctl-agents-incidents"
_IMAGE_PIN_PARAMS = ("agent_image", "agent_version")


def _submit_params(input: SubmitAndWaitInput) -> dict[str, str]:
    if input.operation != _GITOPS_IMAGE_OPERATION:
        return input.params
    return {k: v for k, v in input.params.items() if k not in _IMAGE_PIN_PARAMS}
ARGO_PHASE_ATTRIBUTE = "mctl.argo.workflow.phase"


def _trace_attributes(input: SubmitAndWaitInput) -> dict[str, Any]:
    """Correlation attributes for one Argo submission (mctl-agents#195).

    Only identifiers from the operation's own parameters — never the whole
    params dict, which is caller-shaped. `execution_id` / `work_item_id` are
    present once the DevLoop passes them (the CWFT declares both); until
    then the attributes are omitted, not written empty."""
    def param(key: str) -> str:
        # The dataclass says str, but the payload is JSON from the caller; a
        # null or a number must drop the attribute, never raise out of the
        # activity (tracing never fails an execution).
        value = input.params.get(key)
        return value if isinstance(value, str) else ""

    attributes: dict[str, Any] = {
        tracing.WORKFLOW_TYPE: input.operation.removeprefix(_OPERATION_PREFIX),
    }
    execution_id = param("execution_id")
    if execution_id:
        attributes[tracing.EXECUTION_ID] = execution_id
    work_item_id = param("work_item_id")
    if work_item_id:
        attributes[tracing.WORK_ITEM_ID] = work_item_id
    match = _ISSUE_URL_RE.fullmatch(param("issue_url"))
    if match:
        attributes[tracing.REPOSITORY_NAME] = match.group(1)
        attributes[tracing.ISSUE_NUMBER] = int(match.group(2))
    elif service := param("service"):
        attributes[tracing.REPOSITORY_NAME] = f"mctlhq/{service}"
    return attributes


@activity.defn
async def submit_and_wait(input: SubmitAndWaitInput) -> WorkflowResult:
    # One span over the whole Argo run: submit, every poll, the terminal
    # phase. Its context is what `traceparent` carries into the pod, so the
    # pod's root span is its child (mctl-agents#195). Tracing off -> no-op.
    with tracing.span(f"argo.workflow {input.operation}", _trace_attributes(input), kind="client") as trace_span:
        result = await _submit_and_wait(input, trace_span)
        trace_span.set_attributes({ARGO_PHASE_ATTRIBUTE: result.phase})
        if not result.succeeded:
            trace_span.fail(result.phase)
        return result


def _live_status_block(body: dict[str, Any]) -> dict[str, Any] | None:
    """The Argo `status` of a workflow answer, or None when it has no
    readable live read.

    A Workflow Argo has not picked up yet legitimately has no `status` key at
    all, or a `status` with no `phase` KEY, so those read as an empty status.
    A `phase` key that IS present but not a non-empty string is different: it
    says nothing about the Workflow, and taking it for a live read would
    reset the give-up bounds on every poll and hold the slot. This includes
    an explicit `phase: null` — Argo's own `omitempty` means an unset phase
    is left OUT of the object entirely, so a present-but-null value is not
    that "not picked up yet" shape; it is unread (review on #1247: `.get`
    alone cannot tell "absent" from "present and null", and conflating them
    let the give-up counters reset on every repeated `phase: null` answer).
    """
    live = body.get("live")
    if not isinstance(live, dict):
        return None
    status = live.get("status")
    if status is None:
        return {}
    if not isinstance(status, dict):
        return None
    if "phase" in status:
        phase = status["phase"]
        if not (isinstance(phase, str) and phase):
            return None
    return status


async def _submit_and_wait(input: SubmitAndWaitInput, trace_span: tracing.SpanHandle) -> WorkflowResult:
    headers = auth_headers()
    async with httpx.AsyncClient(base_url=MCTL_API_BASE_URL, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        # Resume, don't resubmit: a prior attempt of THIS activity execution
        # already heartbeated a workflow_name once submission succeeded (see
        # below). If this attempt has that detail, the Argo run already
        # exists — go straight to polling instead of POSTing a second one.
        info = activity.info()
        heartbeat_details = info.heartbeat_details
        # Detail [0] is the workflow name and is the resume key; everything
        # else is runtime projection and must never be read back to decide
        # anything. Keeping the name first keeps a retry of an activity that
        # heartbeated under the older single-detail shape resumable.
        workflow_name = heartbeat_details[0] if heartbeat_details else None
        runtime: dict[str, str | None] = {
            "phase": PHASE_ADMITTED,
            "admitted_at": _iso(info.started_time),
            "submitted_at": None,
            "implementer_started_at": None,
        }
        # A resumed attempt starts from the projection the previous attempt
        # left, not from scratch: the next heartbeat overwrites the details
        # wholesale, so rebuilding a fresh `admitted` dict here would erase
        # `submitted_at` and `implementer_started_at` from what #389 reads,
        # and would report a workflow already running as merely admitted.
        # Anything unreadable falls through to the fresh dict below, and
        # only keys this shape defines are taken, so a detail written by a
        # future version cannot inject fields.
        prior = heartbeat_details[1] if len(heartbeat_details) > 1 else None
        if workflow_name:
            if isinstance(prior, dict):
                runtime.update({k: v for k, v in prior.items() if k in runtime})
            # Submitted is a floor on every resume, including one from an
            # attempt that heartbeated under the older name-only shape: the
            # resume key exists only because a previous attempt got past the
            # POST.
            if runtime["phase"] == PHASE_ADMITTED:
                runtime["phase"] = PHASE_SUBMITTED
        is_implement = input.operation == IMPLEMENTATION_OPERATION

        if workflow_name == _SUBMITTED_UNKNOWN_NAME:
            raise RuntimeError(
                f"a prior attempt submitted {input.operation} but its Argo workflow name could not be "
                "determined from mctl-api's response — refusing to resubmit (would duplicate the real SDK "
                "run); check Argo/mctl-api for a recent run of this operation and record it manually"
            )

        if workflow_name:
            activity.logger.info(
                "resuming poll for %s -> %s (retry after crash/heartbeat gap, no re-submit)",
                input.operation,
                workflow_name,
            )
        else:
            submit_resp = await client.post(
                f"/api/v1/operations/{input.operation}/execute",
                # `traceparent` is added only behind MCTL_TRACE_ARGO_PARAM,
                # and only here — never in the workflow, so the recorded
                # activity input (and therefore replay) is unchanged.
                json=tracing.with_traceparent(_submit_params(input)),
                headers=headers,
            )
            submit_resp.raise_for_status()
            try:
                workflow_name = submit_resp.json()["workflow"]["workflowName"]
            except (ValueError, KeyError, TypeError) as exc:
                activity.heartbeat(_SUBMITTED_UNKNOWN_NAME)
                raise RuntimeError(
                    f"submitted {input.operation} (mctl-api accepted it) but could not parse the workflow "
                    f"name from its response: {exc!r}"
                ) from exc
            activity.logger.info("submitted %s -> %s", input.operation, workflow_name)
            # Record the submission immediately, before the first poll, so
            # even a crash on the very next line leaves a retry able to find
            # workflow_name via heartbeat_details above instead of resubmitting.
            runtime["phase"] = PHASE_SUBMITTED
            runtime["submitted_at"] = _now_iso()
            activity.heartbeat(workflow_name, dict(runtime))

        trace_span.set(argo_workflow_name=workflow_name)
        consecutive_gone = 0
        polls_without_live = 0
        # Seeded, not empty, when a previous attempt already saw the pod
        # run: that fact is in the projection this attempt just restored,
        # and it is the same knowledge the cross-poll fold protects one
        # level down. Without it a resumed attempt whose terminal poll
        # finds the node map gone reports unknown for a pod the loop
        # watched start, and the finalization/execution distinction is lost
        # exactly when a worker restart makes it hardest to reconstruct.
        #
        # Keyed on the phase, not on the timestamp: `running` is written
        # only where a pod was observed to have run, while the timestamp
        # beside it is whatever Argo had on the node and can legitimately
        # be absent. Keying on the timestamp would drop the seed for a pod
        # that ran without a recorded `startedAt` — the reverse of what
        # this is for. `.get` because a projection restored from an older
        # or partial detail need not carry every key.
        best: ImplementerObservation | None = None
        if is_implement and runtime.get("phase") == PHASE_RUNNING:
            best = ImplementerObservation(
                ran=True,
                phase=None,
                started_at=runtime.get("implementer_started_at"),
                finalization_phase=None,
            )
        while True:
            # Heartbeat before every poll, not just on change: a stuck
            # mctl-api / cluster makes this loop spin on the `continue`
            # below without ever reaching a terminal phase, and the
            # heartbeat is what lets Temporal notice a genuinely wedged
            # activity (worker crash, network partition) instead of the
            # activity looking alive forever because polling itself is
            # still succeeding.
            activity.heartbeat(workflow_name, dict(runtime))

            try:
                status_resp = await client.get(f"/api/v1/workflows/{workflow_name}", headers=headers)
                status_resp.raise_for_status()
                body = status_resp.json()
                if not isinstance(body, dict):
                    raise ValueError(f"workflow status response is not an object: {type(body).__name__}")
            except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as exc:
                # A failed request or an unreadable body (RequestError also
                # covers one that cannot be decompressed) observed nothing: it
                # is not a "gone" read and must not bridge the ones on either
                # side of it.
                consecutive_gone = 0
                polls_without_live += 1
                if polls_without_live > MAX_POLLS_WITHOUT_LIVE:
                    activity.logger.error(
                        "giving up polling %s after %d consecutive polls without a live status: %s",
                        workflow_name,
                        polls_without_live,
                        exc,
                    )
                    raise
                activity.logger.warning(
                    "poll failed for %s (%d/%d consecutive without a live status): %s",
                    workflow_name,
                    polls_without_live,
                    MAX_POLLS_WITHOUT_LIVE,
                    exc,
                )
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                continue

            status_block = _live_status_block(body)
            if status_block is None:
                # mctl-api answered 200 with no (readable) "live" block — "" is NOT a
                # legitimate empty phase here, unlike right after submit,
                # because mctl-api says so explicitly by omitting "live"
                # entirely (mctl-agents#501). Prefer the terminal status
                # mctl-api's own audit log already knows, regardless of why
                # "live" is missing.
                audit = body.get("audit")
                audit_status = str(audit.get("status") or "") if isinstance(audit, dict) else ""
                mapped_phase = TERMINAL_AUDIT_PHASES.get(audit_status)
                if mapped_phase is not None:
                    return WorkflowResult(
                        workflow_name=workflow_name,
                        phase=mapped_phase,
                        implementer_ran=best.ran if best else None,
                        implementer_phase=best.phase if best else None,
                        implementer_started_at=best.started_at if best else None,
                        finalization_phase=best.finalization_phase if best else None,
                        pre_start_reason=best.pre_start_reason if best else None,
                    )
                # Without a terminal audit status, WHY "live" is missing
                # matters: only a NotFound note is mctl-api confirming the
                # Workflow is actually gone. A cluster-side read error (or
                # any note this activity doesn't recognise) is "could not
                # observe", not "observed absent" (AGENTS.md; review on
                # #1247) — the Workflow may be alive and simply unreachable
                # this poll, so it must not count toward
                # MAX_CONSECUTIVE_GONE_POLLS, and it ends the streak: the
                # "gone" polls before it and after it are not consecutive.
                polls_without_live += 1
                note = str(body.get("note") or "")
                if _confirms_gone(body, workflow_name):
                    consecutive_gone += 1
                    if consecutive_gone > MAX_CONSECUTIVE_GONE_POLLS:
                        raise RuntimeError(
                            f"{workflow_name}: Argo Workflow is gone (mctl-api returned no 'live' "
                            f"block, note={note!r}) and the audit log has no terminal status (got "
                            f"{audit_status!r}) after {consecutive_gone} consecutive polls — giving "
                            "up rather than holding the slot to SDK_STEP_TIMEOUT for a workflow "
                            "that no longer exists"
                        )
                    activity.logger.warning(
                        "%s: Argo Workflow gone, no terminal audit status yet (%d/%d consecutive)",
                        workflow_name,
                        consecutive_gone,
                        MAX_CONSECUTIVE_GONE_POLLS,
                    )
                else:
                    consecutive_gone = 0
                    activity.logger.warning(
                        "%s: could not confirm live status (not observed absent), no terminal audit "
                        "status yet (%d/%d consecutive without a live status): %s",
                        workflow_name,
                        polls_without_live,
                        MAX_POLLS_WITHOUT_LIVE,
                        note,
                    )
                if polls_without_live > MAX_POLLS_WITHOUT_LIVE:
                    raise RuntimeError(
                        f"{workflow_name}: no live status for the Argo Workflow in "
                        f"{polls_without_live} consecutive polls (last note={note!r}) and the audit "
                        f"log has no terminal status (got {audit_status!r}) — giving up rather than "
                        "holding the slot indefinitely for a workflow whose state is still unknown, "
                        "not confirmed gone"
                    )
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                continue

            consecutive_gone = 0
            polls_without_live = 0
            phase = status_block.get("phase") or ""

            observation = observe_implementer(status_block) if is_implement else None
            if observation is not None:
                # Remember across polls, because the LAST poll is not always
                # the best-informed one: Argo can offload or prune
                # `status.nodes` by the time a workflow goes terminal, and
                # observe_implementer then reports unknown for a pod this
                # loop already watched run. Keeping what was seen preserves
                # the execution/finalization distinction the recovery plane
                # (#353) keys on. `ran` is sticky one way only — a pod that
                # ran cannot come to have not run — and the rest is kept
                # from the last poll that could see it.
                best = _merge_observations(best, observation)
            if observation is not None and observation.ran and runtime["phase"] != PHASE_RUNNING:
                # The attempt begins HERE — when a pod is known to have run —
                # not at approval, not at admission, not at Argo accepting
                # the workflow. Between submitted and running sits a real
                # class of failure (accepted, never scheduled), and it is
                # still pre-start.
                runtime["phase"] = PHASE_RUNNING
                runtime["implementer_started_at"] = observation.started_at
                activity.logger.info(
                    "%s -> %s: implementer pod running since %s",
                    input.operation,
                    workflow_name,
                    observation.started_at,
                )

            if phase in TERMINAL_PHASES:
                return WorkflowResult(
                    workflow_name=workflow_name,
                    phase=phase,
                    started_at=status_block.get("startedAt"),
                    finished_at=status_block.get("finishedAt"),
                    implementer_ran=best.ran if best else None,
                    implementer_phase=best.phase if best else None,
                    implementer_started_at=best.started_at if best else None,
                    finalization_phase=best.finalization_phase if best else None,
                    pre_start_reason=best.pre_start_reason if best else None,
                )

            await asyncio.sleep(POLL_INTERVAL_SECONDS)
