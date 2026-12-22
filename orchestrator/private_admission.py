"""S3 run admission. Execute Temporal reads at the trusted authority only."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import socket
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from temporalio.api.common.v1 import WorkflowExecution
from temporalio.api.enums.v1 import ContinueAsNewInitiator, EventType, HistoryEventFilterType, WorkflowExecutionStatus
from temporalio.api.workflowservice.v1 import DescribeWorkflowExecutionRequest, GetWorkflowExecutionHistoryRequest
from temporalio.client import Client

from orchestrator.private_channel import Identity, Route, _hash, _read
from orchestrator.private_execution import source_fingerprint
from orchestrator.private_proposals import MctlApiStore
from orchestrator.proposal_store import StoreUnknown

_MAX_HOPS = 16


@dataclass(frozen=True)
class RunGrant:
    """Independent admission state. New runs need a new explicit grant."""

    route: Route
    first_run: str
    run: str
    workflow_type: str
    task_queue: str
    source_digest: str


def _uuid(value: str) -> bool:
    parsed = UUID(value)
    return type(value) is str and str(parsed) == value and parsed.int != 0


@dataclass(frozen=True)
class TemporalRunAuthority:
    client: Client
    lookup: Callable[[Route, str], Awaitable[RunGrant | None]]

    async def confirm(self, route: Route, run: str) -> RunGrant:
        """Recheck the current run and the independent grant for every operation."""
        try:
            async with asyncio.timeout(3):
                route.fingerprint()
                if self.client.namespace != route.namespace or not _uuid(run):
                    raise StoreUnknown()
                grant = await self.lookup(route, run)
                if (
                    type(grant) is not RunGrant
                    or grant.route != route
                    or grant.run != run
                    or not _uuid(grant.first_run)
                    or not grant.workflow_type.strip()
                    or not grant.task_queue.strip()
                    or not re.fullmatch("[0-9a-f]{64}", grant.source_digest)
                ):
                    raise StoreUnknown()
                await self._current(grant)
                if grant.first_run != run:
                    await self._successors(grant)
                if await self.lookup(route, run) == grant:
                    # Bracket the decision point with independent grant reads.
                    # S2 reauthorizes later operations under its own lock.
                    await self._current(grant)
                    if await self.lookup(route, run) == grant:
                        return grant
        except Exception:  # noqa: BLE001, S110 -- Temporal and policy diagnostics stay local
            pass
        raise StoreUnknown("private proposal unavailable")

    async def _current(self, grant: RunGrant) -> None:
        # Omit run_id so a formerly valid run cannot select its own history.
        reply = await self.client.workflow_service.describe_workflow_execution(
            DescribeWorkflowExecutionRequest(
                namespace=grant.route.namespace, execution=WorkflowExecution(workflow_id=grant.route.workflow)
            ),
            retry=False,
        )
        info = reply.workflow_execution_info
        if (
            info.execution.workflow_id != grant.route.workflow
            or info.execution.run_id != grant.run
            or info.first_run_id != grant.first_run
            or info.status != WorkflowExecutionStatus.WORKFLOW_EXECUTION_STATUS_RUNNING
            or info.type.name != grant.workflow_type
            or info.task_queue != grant.task_queue
        ):
            raise StoreUnknown()

    async def _successors(self, grant: RunGrant) -> None:
        # Follow server-recorded close events forward. A reset or retry can
        # retain a first_run_id without being the intended continuation.
        cursor = grant.first_run
        seen = set()
        for _ in range(_MAX_HOPS):
            seen.add(cursor)
            response = await self.client.workflow_service.get_workflow_execution_history(
                GetWorkflowExecutionHistoryRequest(
                    namespace=grant.route.namespace,
                    execution=WorkflowExecution(workflow_id=grant.route.workflow, run_id=cursor),
                    history_event_filter_type=HistoryEventFilterType.HISTORY_EVENT_FILTER_TYPE_CLOSE_EVENT,
                    skip_archival=True,
                    maximum_page_size=1,
                ),
                retry=False,
            )
            if response.next_page_token or response.archived or response.raw_history:
                raise StoreUnknown()
            (event,) = response.history.events
            link = event.workflow_execution_continued_as_new_event_attributes
            cursor = link.new_execution_run_id
            if (
                event.event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
                # Temporal 1.32.3 leaves initiator unset for an explicit SDK
                # command. Require the workflow-task reference on both forms.
                or link.initiator
                not in (
                    ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW,
                    ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_UNSPECIFIED,
                )
                or not 0 < link.workflow_task_completed_event_id < event.event_id
                or link.HasField("failure")
                or link.workflow_type.name != grant.workflow_type
                or link.task_queue.name != grant.task_queue
                or not _uuid(cursor)
                or cursor in seen
            ):
                raise StoreUnknown()
            if cursor == grant.run:
                return
        raise StoreUnknown()


# A separate peer pair and protocol from worker -> job commands. The job
# supplies no Temporal endpoint, queue, first run or source identifier.
_QUERY = struct.Struct("!32s16s32s")
_DECISION = struct.Struct("!32s32s")


def _route_tag(route: Route) -> bytes:
    return hashlib.sha256(b"admission-v1/" + route.fingerprint()).digest()


@dataclass(frozen=True)
class RunDecision:
    route: Route
    run: str
    source_digest: str


@dataclass(frozen=True)
class RemoteAuthority:
    route: Route
    identity: Identity
    dial: Callable[[], socket.socket]

    def __call__(self, route: Route, run: str) -> RunDecision:
        try:
            if route != self.route or not _uuid(run):
                raise StoreUnknown()
            request = _QUERY.pack(_route_tag(route), UUID(run).bytes, secrets.token_bytes(32))
            with self.dial() as raw, self.identity.connect(raw, server=False) as channel:
                channel.sendall(request)
                echoed, digest = _DECISION.unpack(_read(channel, _DECISION.size))
            if echoed == hashlib.sha256(request).digest():
                return RunDecision(route, run, digest.hex())
        except Exception:  # noqa: BLE001, S110 -- never surface endpoint or policy diagnostics
            pass
        raise StoreUnknown("private proposal unavailable")


@dataclass(frozen=True)
class AdmissionServer:
    """Handle a single connection off the Temporal client event loop."""

    route: Route
    identity: Identity
    authority: TemporalRunAuthority
    loop: asyncio.AbstractEventLoop

    def serve_once(self, raw: socket.socket) -> bool:
        try:
            with raw, self.identity.connect(raw, server=True) as channel:
                request = _read(channel, _QUERY.size)
                tag, uid, _ = _QUERY.unpack(request)
                if tag != _route_tag(self.route) or not any(uid) or not self.loop.is_running():
                    return False
                run = str(UUID(bytes=uid))
                future = asyncio.run_coroutine_threadsafe(self.authority.confirm(self.route, run), self.loop)
                try:
                    grant = future.result(timeout=4)
                finally:
                    future.cancel()
                if type(grant) is not RunGrant or grant.route != self.route or grant.run != run:
                    return False
                channel.sendall(_DECISION.pack(hashlib.sha256(request).digest(), _hash(grant.source_digest)))
                return True
        except Exception:  # noqa: BLE001 -- close without diagnostics on any failure
            return False


@dataclass(frozen=True)
class InvestigationAccess:
    """Job-side adapter. Only the authenticated decision crosses into the job."""

    confirm: Callable[[Route, str], RunDecision]
    load: Callable[[], MctlApiStore]

    def __call__(self, namespace: str, workflow: str, run: str, job_uid: str) -> MctlApiStore:
        route = Route(namespace, workflow, job_uid)
        grant = self.confirm(route, run)
        if type(grant) is not RunDecision or grant.route != route or grant.run != run:
            raise StoreUnknown()
        store = self.load()
        if store.scope != "investigate" or source_fingerprint(store, workflow) != grant.source_digest:
            raise StoreUnknown()
        return store
