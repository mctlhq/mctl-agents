"""Manual DevLoopWorkflow control: `python -m orchestrator.temporal.cli ...`.

Stand-in for the mctl-api MCP-tool trigger path (mctl_trigger_issue's planned
use_temporal flag — plan phase 4's "Trigger change", not yet wired as of this
module's introduction). Lets an operator start and approve a real workflow
run directly against the Temporal frontend for verification, without waiting
on the Go-side client.
"""
from __future__ import annotations

import argparse
import asyncio
import shlex
import sys
import uuid
from datetime import timedelta
from typing import Any

from temporalio.client import (
    RPCError,
    RPCStatusCode,
    WorkflowUpdateFailedError,
    WorkflowUpdateRPCTimeoutOrCancelledError,
)
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from orchestrator.temporal.issue_ref import parse_issue_url
from orchestrator.temporal.start import connect, restart_if_restartable, start_dev_loop_workflow
from orchestrator.temporal.workflows.dev_loop import (
    REFRESH_APPROVAL_UPDATE,
    REFRESH_NOT_APPLICABLE,
    REFRESH_NOT_APPLICABLE_ERROR_TYPE,
    REFRESH_SUPERSEDED,
    REFRESH_UNCHANGED,
    WATCH_END_ABANDONED_UNVERIFIED,
    WATCH_END_NO_PR_CONFIRMED,
    WATCH_END_RECONCILE_REQUIRED,
    DevLoopResult,
    DevLoopWorkflow,
    RefreshOutcome,
    RefreshRequest,
)

#: How long `refresh-approval` waits for the park's answer before it reports
#: `pending` (the Update may still run once a worker is back). It bounds the
#: whole call: `rpc_timeout` bounds one RPC, and the SDK repeats it until the
#: Update is accepted, then polls for the result with no timeout.
REFRESH_CLIENT_DEADLINE = timedelta(seconds=60)

#: Exit codes of `refresh-approval`. 0 is `unchanged` or `superseded` only.
REFRESH_EXIT_OK = 0
REFRESH_EXIT_NOT_APPLICABLE = 1  # refused, answered `not_applicable`, or an error
REFRESH_EXIT_PENDING = 3
REFRESH_EXIT_UNKNOWN = 4
#: RPC answers that say nothing about the refresh: it may have been accepted.
#: Never reported with the refusal code.
_REFRESH_UNANSWERED_STATUSES = frozenset(
    {
        RPCStatusCode.ABORTED,
        RPCStatusCode.CANCELLED,
        RPCStatusCode.DEADLINE_EXCEEDED,
        RPCStatusCode.INTERNAL,
        RPCStatusCode.RESOURCE_EXHAUSTED,
        RPCStatusCode.UNAVAILABLE,
        RPCStatusCode.UNKNOWN,
    }
)


async def start(issue_url: str) -> None:
    try:
        parse_issue_url(issue_url)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    client = await connect()
    try:
        handle = await start_dev_loop_workflow(issue_url, client=client)
    except WorkflowAlreadyStartedError as exc:
        # The latest run COMPLETED. Only one abandoned before implement is
        # restarted (mctl-api#640); any other completed run means the issue
        # was handled.
        restarted = await restart_if_restartable(issue_url, client)
        if restarted is None:
            print(
                f"not started: {exc.workflow_id} already completed and was not abandoned before "
                f"implement (see `status {exc.workflow_id}`)",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc
        print(f"restarted {restarted.id} after an abandoned run (run_id={restarted.result_run_id})")
        return
    print(f"started {handle.id} (run_id={handle.result_run_id})")


async def approve(workflow_id: str, approver: str) -> None:
    client = await connect()
    handle = client.get_workflow_handle(workflow_id)
    await handle.signal(DevLoopWorkflow.approve, {"approver": approver})
    print(f"signalled approve on {workflow_id} as {approver}")


async def abandon(workflow_id: str, reason: str) -> None:
    """Gracefully end a `DevLoopWorkflow` at its next observation point.

    mctl-agents#420: the cluster-access-free way to end a stuck execution
    without Temporal `terminate` (which would skip the lifecycle-ownership
    cleanup in `_watch_pr`'s `finally`).
    """
    client = await connect()
    handle = client.get_workflow_handle(workflow_id)
    await handle.signal(DevLoopWorkflow.abandon, {"reason": reason})
    print(f"signalled abandon on {workflow_id}: {reason}")


async def refresh_approval(workflow_id: str, requested_by: str, reason: str, update_id: str | None = None) -> int:
    """Ask a parked canonical DevLoop to re-check its pending grant now
    (mctl-agents#1154). Sends the `refresh_approval.v1` Update to an EXISTING
    workflow through `get_workflow_handle`: it must never use a start or a
    with-start call, so an unknown id can never create a loop. Returns the
    exit code (`REFRESH_EXIT_*`).

    A client deadline (it covers the connection too), a failed connection or
    an unanswered RPC prints `pending` with the update id and the retry
    command; it never reports a refusal, because nothing is known then. The
    same id answers from the original result once the worker is back."""
    refresh_id = update_id or f"refresh-{uuid.uuid4()}"

    def pending(cause: str = "") -> int:
        if cause:
            print(f"error: refresh {refresh_id}: {cause}", file=sys.stderr)
        retry = shlex.join(
            [
                "python", "-m", "orchestrator.temporal.cli", "refresh-approval", workflow_id,
                f"--by={requested_by}", f"--reason={reason}", f"--id={refresh_id}",
            ]
        )
        print(f"pending: no answer for {refresh_id} yet; the refresh may still run. Retry with: {retry}")
        return REFRESH_EXIT_PENDING

    try:
        async with asyncio.timeout(REFRESH_CLIENT_DEADLINE.total_seconds()):
            try:
                client = await connect()
            except (OSError, RuntimeError) as exc:
                return pending(f"could not connect: {exc}")
            handle = client.get_workflow_handle(workflow_id)
            # By name: the handler takes the request raw, to bound its size.
            outcome: RefreshOutcome = await handle.execute_update(
                REFRESH_APPROVAL_UPDATE,
                RefreshRequest(requested_by=requested_by, reason=reason),
                id=refresh_id,
                result_type=RefreshOutcome,
                rpc_timeout=REFRESH_CLIENT_DEADLINE,
            )
    except (TimeoutError, WorkflowUpdateRPCTimeoutOrCancelledError):
        return pending()
    except WorkflowUpdateFailedError as exc:
        cause = exc.cause
        if isinstance(cause, ApplicationError) and cause.type == REFRESH_NOT_APPLICABLE_ERROR_TYPE:
            detail = cause.details[0] if cause.details else cause.message
            print(f"{REFRESH_NOT_APPLICABLE} {detail} ({refresh_id})")
        else:
            print(f"error: refresh {refresh_id} failed: {cause}", file=sys.stderr)
        return REFRESH_EXIT_NOT_APPLICABLE
    except RPCError as exc:
        if exc.status in _REFRESH_UNANSWERED_STATUSES:
            return pending(f"rpc error {exc.status.name}: {exc.message}")
        # An unknown id and a closed run are both NOT_FOUND and differ only
        # by message: report the raw reason, never success.
        label = "not found" if exc.status == RPCStatusCode.NOT_FOUND else f"rpc error {exc.status.name}"
        print(f"error: refresh {refresh_id}: {label}: {exc.message}", file=sys.stderr)
        return REFRESH_EXIT_NOT_APPLICABLE
    print(
        f"{outcome.outcome} {outcome.reason} ({outcome.refresh_id}) "
        f"old_ref={outcome.old_ref} new_ref={outcome.new_ref} "
        f"bound={outcome.bound_digest} current={outcome.current_digest}".replace("  ", " ")
    )
    if outcome.outcome in (REFRESH_UNCHANGED, REFRESH_SUPERSEDED):
        return REFRESH_EXIT_OK
    if outcome.outcome == REFRESH_NOT_APPLICABLE:
        return REFRESH_EXIT_NOT_APPLICABLE
    # `unknown`, and any outcome this CLI does not know: never success.
    return REFRESH_EXIT_UNKNOWN


async def status(workflow_id: str) -> None:
    client = await connect()
    handle = client.get_workflow_handle(workflow_id)
    desc = await handle.describe()
    print(f"{workflow_id}: {desc.status}")
    if desc.status is not None and desc.status.name == "RUNNING":
        # mctl-agents#420: the whole point of a dedicated query is telling
        # "still parked" apart from "an operator ended this" WITHOUT waiting
        # for the execution to complete (see `abandon_state`'s docstring) --
        # once it has completed, `result.ended` below already carries the
        # same "abandoned: <reason>" text, so querying again would just
        # print it twice.
        try:
            abandon_state = await handle.query(DevLoopWorkflow.abandon_state)
            if abandon_state.abandoned:
                print(f"  abandoned:   {abandon_state.reason}")
        except Exception:  # noqa: BLE001, S110 — query failure must not fail status print
            pass
    if desc.status is not None and desc.status.name == "COMPLETED":
        result: DevLoopResult = await handle.result()
        # mctl-agents#420: why this execution ended, when it ended for a
        # reason other than running the pipeline to the end (abandoned, the
        # source issue closed while parked, or the approval wait expired).
        # Empty -- and so silent here -- on the full-pipeline path and on
        # results recorded before this field existed.
        if result.ended:
            print(f"  ended:       {result.ended}")
        print(f"  investigate: {result.investigate.phase} ({result.investigate.workflow_name})")
        if result.approve:
            print(f"  approve:     {result.approve.phase} ({result.approve.workflow_name})")
        if result.implement:
            print(f"  implement:   {result.implement.phase} ({result.implement.workflow_name})")
        elif result.approve and not result.approve.succeeded:
            print("  implement:   not reached (the approve flip failed — see above)")
        else:
            print("  implement:   not reached (never approved, or investigate did not succeed)")
        # Merge-detection outcome (stage 6.1, #214). Absent on results from
        # pre-merge-detection histories and when implement never produced a
        # PR to watch.
        if result.watch_end == WATCH_END_RECONCILE_REQUIRED:
            print(f"  pr:          reconcile required ({result.reconcile_record or 'no record'})")
        elif result.pr is not None:
            unverified = (
                " (last observed before abandon, not verified current)"
                if result.watch_end == WATCH_END_ABANDONED_UNVERIFIED
                else ""
            )
            if result.pr.found:
                print(f"  pr:          {result.pr.state} ({result.pr.pr_url}){unverified}")
            else:
                print(
                    "  pr:          unresolvable"
                    + (f" ({result.pr.pr_url})" if result.pr.pr_url else " (no PR link recorded)")
                    + unverified
                )
        elif result.watch_end == WATCH_END_NO_PR_CONFIRMED:
            print("  pr:          none (confirmed)")
        elif result.implement and result.implement.succeeded:
            print("  pr:          not watched (pre-merge-detection history, or no PR link appeared)")
        # Deploy observation (stages 6.2/6.3, #215). Absent unless the PR
        # merged under a history new enough to carry the stage.
        if result.deploy is not None:
            d = result.deploy
            where = f"{d.team}/{d.app}" if d.team and d.app else "-"
            print(f"  deploy:      {d.outcome} ({where})")
            if d.release_tag:
                print(f"    release:   {d.release_tag}")
            if d.health or d.sync_status:
                print(f"    argocd:    {d.sync_status or '?'}/{d.health or '?'} tag={d.image_tag or '-'}")
            if d.detail:
                print(f"    detail:    {d.detail}")
        # Incident watch (stage 6.4, #216).
        if result.incidents is not None and result.incidents.watched:
            w = result.incidents
            more = " (truncated — more than the query cap)" if w.truncated else ""
            print(f"  incidents:   {len(w.incidents)} in {w.window_minutes}m after the rollout{more}")
            for incident in w.incidents:
                print(f"    - [{incident.severity or '?'}] {incident.id} {incident.title}")
            if w.detail:
                print(f"    detail:    {w.detail}")


async def dispatch_once() -> None:
    """Claim and dispatch one execution request (mctlhq/mctl-agents#461).

    The same code path as the worker's dispatcher loop, one claim at a time,
    for an operator verifying the dispatcher end to end. Off unless
    `EXECUTION_REQUEST_DISPATCHER` is on, exactly like the loop: an operator
    command must not be the way around the switch."""
    from orchestrator.temporal import dispatcher
    from orchestrator.work_context.client import WorkItemClient

    if not dispatcher.enabled():
        print(
            f"error: the execution-request dispatcher is off; set {dispatcher.ENABLED_ENV_VAR}=true to run it",
            file=sys.stderr,
        )
        raise SystemExit(2)
    client = await connect()
    outcome = await dispatcher.Dispatcher(WorkItemClient(), dispatcher.TemporalClientPort(client)).dispatch_once()
    print(f"{outcome.action}: request={outcome.execution_request_id or '-'} "
          f"workflow={outcome.workflow_id or '-'} execution={outcome.execution_id or '-'} {outcome.reason}".rstrip())


CONTRACT_DRAIN_QUERY = 'WorkflowType="DevLoopWorkflow" AND ExecutionStatus="Running"'


def classify_contract_state(state: object) -> str:
    """`contract`, `legacy` (gates passed without the contract), or `pre-gates`."""
    if getattr(state, "contract", False):
        return "contract"
    if getattr(state, "gates_passed", False):
        return "legacy"
    return "pre-gates"


async def contract_drain_check(client: Any) -> tuple[list[str], int]:
    """Classify every running DevLoop by its `contract_state` query. Read-only:
    it lists and queries, and signals, updates and starts nothing. Returns the
    output lines and the exit code: 2 when any loop is UNKNOWN (query failed,
    timed out or unsupported by the worker) or the listing failed, else 0."""
    from orchestrator.temporal.dispatcher import DELIVERY_TIMEOUT_SECONDS

    counts = {"contract": 0, "legacy": 0, "pre-gates": 0, "UNKNOWN": 0}
    lines: list[str] = []
    listing_failed = False
    try:
        async for wf in client.list_workflows(CONTRACT_DRAIN_QUERY):
            try:
                handle = client.get_workflow_handle(wf.id)
                state = await asyncio.wait_for(
                    handle.query(DevLoopWorkflow.contract_state), timeout=DELIVERY_TIMEOUT_SECONDS
                )
                verdict = classify_contract_state(state)
            except Exception as exc:  # noqa: BLE001 — an unanswered query is UNKNOWN, never a class
                verdict = "UNKNOWN"
                lines.append(f"{wf.id}: UNKNOWN ({type(exc).__name__})")
            else:
                lines.append(f"{wf.id}: {verdict}")
            counts[verdict] += 1
    except Exception as exc:  # noqa: BLE001 — a failed listing must never read as zero loops
        listing_failed = True
        lines.append(f"listing failed: UNKNOWN ({type(exc).__name__}: {exc})")
    lines.append(", ".join(f"{name}={n}" for name, n in counts.items()))
    return lines, 2 if listing_failed or counts["UNKNOWN"] else 0


async def contract_drain_check_command() -> None:
    client = await connect()
    lines, code = await contract_drain_check(client)
    print("\n".join(lines))
    if code:
        raise SystemExit(code)


def build_parser() -> argparse.ArgumentParser:
    """The CLI's argument parser.

    Split out of main() so tests can assert that the approve command the
    investigator posts to real GitHub issues still parses (gitops#986).
    """
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start a DevLoopWorkflow for one issue")
    p_start.add_argument("issue_url")

    p_approve = sub.add_parser("approve", help="Signal approval on a running DevLoopWorkflow")
    p_approve.add_argument("workflow_id")
    # Required, and deliberately not defaulted. A bare signal carried no
    # payload, so the approver recorded in .status.yaml and in the gitops
    # commit message was the literal string "unknown" - an approval naming
    # nobody. The implementer now refuses those (gitops#986), so a default
    # here would only produce proposals it declines to act on.
    #
    # This is an operator escape hatch against the Temporal frontend, so the
    # value is asserted rather than verified. The trustworthy path is the
    # owner's decision on mctl-api's DevLoop decide page (fresh sign-in with
    # a second factor; link = `decide_url` from
    # GET /api/v1/agents/dev-loop/{workflow_id}/approval). From mctl-api
    # 4.170.0 the POST .../approve route refuses a pending grant with 403
    # `decide_page_required` (mctl-api#1127).
    p_approve.add_argument(
        "--approver",
        required=True,
        help="Identity to record as the approver (not verified here; the "
             "owner decides on the mctl-api DevLoop decide page instead, "
             "which takes it from a fresh MFA sign-in)",
    )

    p_abandon = sub.add_parser(
        "abandon", help="Gracefully end a running DevLoopWorkflow (mctl-agents#420)"
    )
    p_abandon.add_argument("workflow_id")
    # Required, and deliberately not defaulted, for the same reason
    # `--approver` is on `approve`: a recorded reason of "unknown" is worse
    # than no affordance, and this is the audit trail for an operator ending
    # an execution instead of letting it run.
    p_abandon.add_argument(
        "--reason",
        required=True,
        help="Why this execution is being ended (recorded in the result)",
    )

    p_refresh = sub.add_parser(
        "refresh-approval",
        help="Make a parked canonical DevLoop re-check its pending grant now (mctl-agents#1154). "
             "Decides nothing and never starts a workflow. Exit: 0 unchanged or superseded, "
             "1 not_applicable or error, 3 pending, 4 unknown",
    )
    p_refresh.add_argument("workflow_id")
    p_refresh.add_argument("--by", required=True, help="Who asks (audit only, never authority)")
    p_refresh.add_argument("--reason", required=True, help="Why (recorded in the loop's log)")
    p_refresh.add_argument("--id", default=None, help="Update id; repeat it to retry a pending refresh")

    p_status = sub.add_parser("status", help="Print a DevLoopWorkflow's status (and result, if complete)")
    p_status.add_argument("workflow_id")

    sub.add_parser(
        "dispatch-once",
        help="Claim and dispatch one mctl-api execution request (mctl-agents#461; "
             "needs EXECUTION_REQUEST_DISPATCHER=true)",
    )

    sub.add_parser(
        "contract-drain-check",
        help="List running DevLoops as contract, legacy, pre-gates or UNKNOWN (read-only; "
             "exit 2 when any is UNKNOWN or the listing failed)",
    )

    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "start":
        asyncio.run(start(args.issue_url))
    elif args.command == "approve":
        asyncio.run(approve(args.workflow_id, args.approver))
    elif args.command == "abandon":
        asyncio.run(abandon(args.workflow_id, args.reason))
    elif args.command == "refresh-approval":
        raise SystemExit(asyncio.run(refresh_approval(args.workflow_id, args.by, args.reason, args.id)))
    elif args.command == "status":
        asyncio.run(status(args.workflow_id))
    elif args.command == "dispatch-once":
        asyncio.run(dispatch_once())
    elif args.command == "contract-drain-check":
        asyncio.run(contract_drain_check_command())


if __name__ == "__main__":
    main()
