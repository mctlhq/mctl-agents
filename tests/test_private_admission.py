"""Temporal run authorization with synthetic policy state and SDK messages."""

import asyncio
import hashlib
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from temporalio.api.enums.v1 import ContinueAsNewInitiator, EventType, HistoryEventFilterType, WorkflowExecutionStatus
from temporalio.api.workflowservice.v1 import DescribeWorkflowExecutionResponse, GetWorkflowExecutionHistoryResponse

from orchestrator.private_admission import (
    AdmissionServer,
    InvestigationAccess,
    RemoteAuthority,
    RunDecision,
    RunGrant,
    TemporalRunAuthority,
)
from orchestrator.private_channel import Route
from orchestrator.private_execution import source_fingerprint
from orchestrator.proposal_store import StoreUnknown
from tests.test_private_channel import identities
from tests.test_private_dispatch import JOB, NS, WORKFLOW, store
from tests.test_private_handoff import Service

ROUTE = Route(NS, WORKFLOW, JOB)
FIRST, NEXT = str(uuid4()), str(uuid4())
GRANT = RunGrant(ROUTE, FIRST, NEXT, "PrivateWorkflow", "private-queue", "a" * 64)


def description():
    reply = DescribeWorkflowExecutionResponse()
    info = reply.workflow_execution_info
    info.execution.workflow_id = WORKFLOW
    info.execution.run_id = NEXT
    info.first_run_id = FIRST
    info.status = WorkflowExecutionStatus.WORKFLOW_EXECUTION_STATUS_RUNNING
    info.type.name = GRANT.workflow_type
    info.task_queue = GRANT.task_queue
    return reply


def closure(target=NEXT):
    reply = GetWorkflowExecutionHistoryResponse()
    event = reply.history.events.add()
    event.event_id = 5
    event.event_type = EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
    link = event.workflow_execution_continued_as_new_event_attributes
    link.new_execution_run_id = target
    link.workflow_task_completed_event_id = 4
    link.workflow_type.name = GRANT.workflow_type
    link.task_queue.name = GRANT.task_queue
    link.initiator = ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW
    return reply


@pytest.fixture
def authority():
    client = Mock(namespace=NS)
    client.workflow_service.describe_workflow_execution = AsyncMock(return_value=description())
    client.workflow_service.get_workflow_execution_history = AsyncMock(return_value=closure())
    return TemporalRunAuthority(client, AsyncMock(return_value=GRANT))


@pytest.mark.anyio
async def test_successors_follow_only_pinned_close_events(authority):
    service = authority.client.workflow_service
    middle = str(uuid4())
    service.get_workflow_execution_history.side_effect = [closure(middle), closure()]
    assert await authority.confirm(ROUTE, NEXT) == GRANT
    assert authority.lookup.await_count == 3
    assert service.describe_workflow_execution.await_count == 2
    for call in service.describe_workflow_execution.await_args_list:
        assert not call.args[0].execution.run_id
    calls = service.get_workflow_execution_history.await_args_list
    assert [call.args[0].execution.run_id for call in calls] == [FIRST, middle]
    for call in calls:
        req = call.args[0]
        assert req.namespace == NS and req.execution.workflow_id == WORKFLOW
        assert req.history_event_filter_type == HistoryEventFilterType.HISTORY_EVENT_FILTER_TYPE_CLOSE_EVENT
        assert req.skip_archival and not call.kwargs["retry"]


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["namespace", "workflow", "job", "missing", "wrong-run", "invalid", "nil"])
async def test_no_history_lookup_without_admission(authority, fault):
    route = ROUTE
    run = NEXT
    if fault == "namespace":
        route = replace(ROUTE, namespace="other")
    elif fault == "workflow":
        route = replace(ROUTE, workflow="other")
    elif fault == "job":
        route = replace(ROUTE, job_uid="replacement")
    elif fault == "missing":
        authority.lookup.return_value = None
    elif fault == "wrong-run":
        run = FIRST
    elif fault == "invalid":
        run = "private detail"
    else:
        run = "00000000-0000-0000-0000-000000000000"
    with pytest.raises(StoreUnknown) as exc:
        await authority.confirm(route, run)
    assert exc.value.__context__ is None
    authority.client.workflow_service.describe_workflow_execution.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault", ["reset", "closed", "wrong-name", "queue", "type", "superseded", "revoked", "rebound", "unavailable"]
)
async def test_live_run_and_policy_must_still_match(authority, fault):
    service = authority.client.workflow_service
    info = service.describe_workflow_execution.return_value.workflow_execution_info
    if fault == "reset":
        info.first_run_id = str(uuid4())
    elif fault == "closed":
        info.status = WorkflowExecutionStatus.WORKFLOW_EXECUTION_STATUS_COMPLETED
    elif fault == "wrong-name":
        info.execution.workflow_id = "other"
    elif fault == "queue":
        info.task_queue = "public"
    elif fault == "type":
        info.type.name = "unexpected"
    elif fault == "superseded":
        later = description()
        later.workflow_execution_info.execution.run_id = str(uuid4())
        service.describe_workflow_execution.side_effect = [description(), later]
    elif fault == "revoked":
        authority.lookup.side_effect = [GRANT, None]
    elif fault == "rebound":
        authority.lookup.side_effect = [GRANT, replace(GRANT, source_digest="b" * 64)]
    else:
        service.describe_workflow_execution.side_effect = RuntimeError("sensitive diagnostic")
    with pytest.raises(StoreUnknown) as exc:
        await authority.confirm(ROUTE, NEXT)
    assert str(exc.value) == "private proposal unavailable" and exc.value.__context__ is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault",
    ["retry", "cron", "reset", "fork", "empty", "duplicate", "archive", "partial", "loop", "limit", "queue", "type"],
)
async def test_only_explicit_workflow_continuations(authority, fault):
    read = authority.client.workflow_service.get_workflow_execution_history
    response = read.return_value
    event = response.history.events[0]
    link = event.workflow_execution_continued_as_new_event_attributes
    if fault == "retry":
        link.initiator = ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_RETRY
    elif fault == "cron":
        link.initiator = ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_CRON_SCHEDULE
    elif fault == "reset":
        event.event_type = EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED
    elif fault == "fork":
        link.new_execution_run_id = str(uuid4())
    elif fault == "empty":
        response.history.Clear()
    elif fault == "duplicate":
        response.history.events.add()
    elif fault == "archive":
        response.archived = True
    elif fault == "partial":
        response.next_page_token = b"x"
    elif fault == "loop":
        link.new_execution_run_id = FIRST
    elif fault == "limit":
        read.side_effect = [closure(str(uuid4())) for _ in range(16)] + [closure()]
    elif fault == "queue":
        link.task_queue.name = "public"
    else:
        link.workflow_type.name = "other"
    with pytest.raises(StoreUnknown):
        await authority.confirm(ROUTE, NEXT)
    assert read.await_count <= 16


def test_decision_bound_to_route_run_and_sealed_source():
    db = store(Service())
    grant = RunDecision(ROUTE, NEXT, source_fingerprint(db, WORKFLOW))
    load = Mock(return_value=db)
    verify = Mock(return_value=grant)
    access = InvestigationAccess(verify, load)
    for run, job in [(FIRST, JOB), (NEXT, "another")]:
        with pytest.raises(StoreUnknown):
            access(NS, WORKFLOW, run, job)
    load.assert_not_called()
    assert access(NS, WORKFLOW, NEXT, JOB) is db
    load.return_value = replace(db, execution="we_another")
    with pytest.raises(StoreUnknown):
        access(NS, WORKFLOW, NEXT, JOB)


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["missing-task", "future-task", "failure", "unknown-initiator"])
async def test_missing_initiator_requires_a_workflow_command(authority, fault):
    response = authority.client.workflow_service.get_workflow_execution_history.return_value
    event = response.history.events[0]
    link = event.workflow_execution_continued_as_new_event_attributes
    link.ClearField("initiator")
    assert await authority.confirm(ROUTE, NEXT) == GRANT
    if fault == "missing-task":
        link.ClearField("workflow_task_completed_event_id")
    elif fault == "future-task":
        link.workflow_task_completed_event_id = event.event_id
    elif fault == "failure":
        link.failure.message = "diagnostic"
    else:
        link.initiator = 99
    with pytest.raises(StoreUnknown):
        await authority.confirm(ROUTE, NEXT)


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["job", "worker", "route", "revoked", "policy-error", "wrong-run", "digest"])
async def test_authority_denial_never_loads_store(tmp_path, authority, fault):
    client, server = identities(tmp_path, fault)
    recipient = replace(ROUTE, job_uid="other") if fault == "route" else ROUTE
    if fault == "revoked":
        authority.lookup.side_effect = [GRANT, None]
    elif fault == "policy-error":
        authority.lookup.side_effect = RuntimeError("private diagnostic")
    elif fault == "wrong-run":
        authority = Mock(confirm=AsyncMock(return_value=replace(GRANT, run=FIRST)))
    elif fault == "digest":
        authority = Mock(confirm=AsyncMock(return_value=replace(GRANT, source_digest="private")))
    receiver = AdmissionServer(recipient, server, authority, asyncio.get_running_loop())
    local, remote = socket.socketpair()
    load = Mock()
    access = InvestigationAccess(RemoteAuthority(ROUTE, client, lambda: local), load)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(receiver.serve_once, remote)
        with pytest.raises(StoreUnknown, match=r"^private proposal unavailable$"):
            await asyncio.to_thread(access, NS, WORKFLOW, NEXT, JOB)
        assert not await asyncio.wrap_future(result)
    load.assert_not_called()
    if fault in ("job", "worker", "route"):
        authority.lookup.assert_not_awaited()
    if fault == "revoked":
        assert authority.lookup.await_count == 2


def test_authority_decision_cannot_be_reused(tmp_path):
    client, server = identities(tmp_path)
    requests = []

    def reply(raw):
        with raw, server.connect(raw, server=True) as channel:
            request = channel.recv(80)
            assert len(request) == 80
            requests.append(request)
            channel.sendall(hashlib.sha256(requests[0]).digest() + bytes.fromhex(GRANT.source_digest))

    with ThreadPoolExecutor(max_workers=1) as pool:

        def dial():
            local, remote = socket.socketpair()
            pool.submit(reply, remote)
            return local

        confirm = RemoteAuthority(ROUTE, client, dial)
        assert confirm(ROUTE, NEXT) == RunDecision(ROUTE, NEXT, GRANT.source_digest)
        with pytest.raises(StoreUnknown):
            confirm(ROUTE, NEXT)
    assert requests[0] != requests[1]


def test_authority_invalid_request_never_dials():
    dial = Mock()
    confirm = RemoteAuthority(ROUTE, Mock(), dial)
    for route, run in [(replace(ROUTE, job_uid="other"), NEXT), (ROUTE, "invalid"), (ROUTE, NEXT.replace("-", ""))]:
        with pytest.raises(StoreUnknown):
            confirm(route, run)
    dial.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("first", [True, False])
async def test_run_changes_during_grant_recheck(authority, first):
    grant = replace(GRANT, first_run=NEXT) if first else GRANT
    info = authority.client.workflow_service.describe_workflow_execution.return_value.workflow_execution_info
    info.first_run_id = grant.first_run

    async def lookup(route, run):
        if authority.lookup.await_count == 2:
            info.execution.run_id = str(uuid4())
        return grant

    authority.lookup.side_effect = lookup
    with pytest.raises(StoreUnknown):
        await authority.confirm(ROUTE, NEXT)


@pytest.mark.anyio
async def test_revoked_during_current_run_read(authority):
    service = authority.client.workflow_service

    async def describe(*args, **kwargs):
        if service.describe_workflow_execution.await_count == 2:
            authority.lookup.return_value = None
        return description()

    service.describe_workflow_execution.side_effect = describe
    with pytest.raises(StoreUnknown):
        await authority.confirm(ROUTE, NEXT)
