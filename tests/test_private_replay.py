"""Isolated private handoff across two real Temporal histories. No production worker."""

from __future__ import annotations

import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta

import pytest
from temporalio import workflow
from temporalio.client import WorkflowContinuedAsNewError
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

with workflow.unsafe.imports_passed_through():
    from orchestrator.private_admission import (
        AdmissionServer,
        InvestigationAccess,
        RemoteAuthority,
        RunGrant,
        TemporalRunAuthority,
    )
    from orchestrator.private_channel import Route
    from orchestrator.private_dispatch import InvestigationDispatcher
    from orchestrator.private_execution import private_output, source_fingerprint
    from orchestrator.private_metadata import ProposalRef, WriteIntent
    from orchestrator.private_proposals import MctlApiStore
    from orchestrator.proposal_store import StoreUnknown
    from orchestrator.temporal.activities.private_handoff import PrivateHandoff
    from orchestrator.temporal.issue_ref import workflow_id_for
    from tests.test_private_channel import channel, identities
    from tests.test_private_handoff import FILES, PIN, SOURCE, Service


@workflow.defn
class PrivateReplayProbe:
    @workflow.run
    async def run(self, intent: WriteIntent | None) -> ProposalRef:
        timeout = timedelta(seconds=10)
        once = RetryPolicy(maximum_attempts=1)
        if intent is None:
            pin = await workflow.execute_activity_method(
                PrivateHandoff.pin, start_to_close_timeout=timeout, retry_policy=once
            )
            intent = await workflow.execute_activity_method(
                PrivateHandoff.prepare, args=[pin, 0], start_to_close_timeout=timeout, retry_policy=once
            )
            workflow.continue_as_new(intent)
        try:
            return await workflow.execute_activity_method(
                PrivateHandoff.publish, intent, start_to_close_timeout=timeout, retry_policy=once
            )
        except ActivityError:
            return await workflow.execute_activity_method(
                PrivateHandoff.reconcile, intent, start_to_close_timeout=timeout, retry_policy=once
            )


@pytest.mark.anyio
async def test_private_replay(tmp_path, request):
    service = Service()
    service.lost = True
    store = MctlApiStore(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], service)
    stack = ExitStack()
    request.addfinalizer(stack.close)
    output, read = stack.enter_context(private_output(tmp_path))
    for name, data in FILES.items():
        (output / name).write_bytes(data)
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    queue = "private-handoff-test"
    runs = []
    loop = asyncio.get_running_loop()
    async with await WorkflowEnvironment.start_local() as env:
        handle = await env.client.start_workflow(
            PrivateReplayProbe.run,
            None,
            id=workflow_id_for(SOURCE.issue_url),
            task_queue=queue,
            execution_timeout=timedelta(seconds=45),
        )

        # The test launcher pins the first run before any activity is polled.
        approved = handle.first_execution_run_id
        successor = asyncio.Event()
        address = Route(env.client.namespace, handle.id, "fixture-job")

        async def lookup(route, run):
            if run != handle.first_execution_run_id:
                await successor.wait()
            if route != address or run != approved:
                return None
            return RunGrant(
                address,
                handle.first_execution_run_id,
                approved,
                "PrivateReplayProbe",
                queue,
                source_fingerprint(store, handle.id),
            )

        authority = TemporalRunAuthority(env.client, lookup)

        certs = tmp_path / "admission"
        certs.mkdir()
        client, server = identities(certs)
        receiver = AdmissionServer(address, server, authority, loop)
        handlers = stack.enter_context(ThreadPoolExecutor(max_workers=2))

        def dial():
            local, remote = socket.socketpair()
            handlers.submit(receiver.serve_once, remote)
            return local

        def confirm(route, run):
            result = RemoteAuthority(address, client, dial)(route, run)
            runs.append(run)
            return result

        dispatch = InvestigationDispatcher(
            env.client.namespace, handle.id, "fixture-job", control, InvestigationAccess(confirm, lambda: store), read
        )
        ops = PrivateHandoff(stack.enter_context(channel(tmp_path, dispatch)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[PrivateReplayProbe],
                activity_executor=pool,
                activities=[ops.pin, ops.prepare, ops.publish, ops.reconcile],
            ):
                with pytest.raises(WorkflowContinuedAsNewError) as continued:
                    await handle.result(follow_runs=False)
                # Simulate the launcher explicitly replacing its live grant.
                approved = continued.value.new_execution_run_id
                successor.set()
                receipt = await env.client.get_workflow_handle_for(
                    PrivateReplayProbe.run, handle.id, run_id=approved
                ).result()
            assert receipt.version == 1
            with pytest.raises(StoreUnknown):
                await authority.confirm(address, approved)
            assert len(runs) == 4
            assert len(set(runs)) == 2 and runs[0] == runs[1] and runs[2] == runs[3]
            for run_id in (runs[0], runs[-1]):
                history = await env.client.get_workflow_handle(handle.id, run_id=run_id).fetch_history()
                for event in history.events:
                    raw = event.SerializeToString()
                    for value in [PIN["binding_id"], PIN["source_sha"], "private fixture", "we_y", "wi_x"]:
                        assert value.encode() not in raw
                await Replayer(workflows=[PrivateReplayProbe]).replay_workflow(history)
    assert service.posts == 1
