"""Concurrent synthetic Temporal histories, a local TLS channel and no production routing."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

with workflow.unsafe.imports_passed_through():
    from orchestrator.private_admission import RunGrant, TemporalRunAuthority
    from orchestrator.private_channel import Route
    from orchestrator.private_dispatch import InvestigationDispatcher
    from orchestrator.private_execution import source_fingerprint
    from orchestrator.private_proposals import MctlApiStore, select_store
    from orchestrator.proposal_store import BindingState, GitHubGitopsStore, SourceBinding, StoreUnknown
    from orchestrator.temporal.activities import proposals
    from orchestrator.temporal.activities.private_handoff import PrivateHandoff
    from orchestrator.temporal.issue_ref import workflow_id_for
    from tests.test_private_channel import channel
    from tests.test_private_handoff import PIN, SOURCE, Service


@workflow.defn
class MixedProbe:
    """The harness intentionally sends each workflow to both boundaries."""

    @workflow.run
    async def run(self) -> list[str]:
        timeout = timedelta(seconds=10)
        once = RetryPolicy(maximum_attempts=1)
        outcomes = []
        for name in ("fixture_public_read", "private_proposal_pin"):
            try:
                value = await workflow.execute_activity(
                    name, result_type=str, start_to_close_timeout=timeout, retry_policy=once
                )
            except ActivityError as err:
                expected = "FixturePublicDenied" if name == "fixture_public_read" else "PrivateProposalUnknown"
                if (
                    not isinstance(err.cause, ApplicationError)
                    or not err.cause.non_retryable
                    or err.cause.type != expected
                ):
                    raise
                value = "denied"
            outcomes.append(value)
        return outcomes


@pytest.mark.anyio
async def test_private_and_public_history_isolation(tmp_path, monkeypatch):
    """Same repository, adjacent issue numbers, only one positive public binding."""
    import httpx

    public = SourceBinding(SOURCE.issue_url.removesuffix("/7") + "/70", BindingState.UNBOUND)
    uncertain = SourceBinding(SOURCE.issue_url.removesuffix("/7") + "/71", BindingState.UNKNOWN)
    bindings = {workflow_id_for(x.issue_url): x for x in (SOURCE, public, uncertain)}
    private_id, public_id, unknown_id = bindings
    service = Service()
    store = MctlApiStore(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], service)
    private_digest = source_fingerprint(store, private_id)
    public_reads = []
    authorizations = []
    request_seen, private_seen = asyncio.Event(), asyncio.Event()

    async def listing(request):
        assert request.method == "GET" and request.url.path.endswith("/mctl-agents/proposals")
        assert request.headers["Authorization"] == "Bearer synthetic-only"
        public_reads.append(activity.info().workflow_id)
        request_seen.set()
        await asyncio.wait_for(private_seen.wait(), 8)
        return httpx.Response(200, json=[{"name": "issue-70-fixture", "type": "dir"}])

    def client(*, timeout):
        return httpx.AsyncClient(transport=httpx.MockTransport(listing), timeout=timeout, trust_env=False)

    monkeypatch.setattr(proposals, "_resolve_token", lambda: "synthetic-only")
    monkeypatch.setattr(proposals, "httpx", SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError))

    @activity.defn(name="fixture_public_read")
    async def read_public() -> str:
        source = bindings[activity.info().workflow_id]
        try:
            selected = select_store(source, None)
        except StoreUnknown:
            raise ApplicationError(
                "private or unresolved source", type="FixturePublicDenied", non_retryable=True
            ) from None
        assert isinstance(selected, GitHubGitopsStore)
        slug = await selected.find_slug("mctl-agents", source.issue_url.rsplit("/", 1)[1])
        assert slug
        return slug

    loop = asyncio.get_running_loop()
    queue = "mixed-test-only"
    async with await WorkflowEnvironment.start_local() as env:
        handles = {}
        for wid in bindings:
            handles[wid] = await env.client.start_workflow(
                MixedProbe.run, id=wid, task_queue=queue, execution_timeout=timedelta(seconds=45)
            )

        address = Route(env.client.namespace, private_id, "synthetic-job")
        approved = handles[private_id].first_execution_run_id

        async def lookup(route, run):
            if route != address or run != approved:
                return None
            return RunGrant(address, approved, approved, "MixedProbe", queue, private_digest)

        authority = TemporalRunAuthority(env.client, lookup)

        def authorize(ns, wid, run, uid):
            authorizations.append((wid, run))
            assert Route(ns, wid, uid) == address
            grant = asyncio.run_coroutine_threadsafe(authority.confirm(address, run), loop).result(4)
            assert grant.source_digest == private_digest
            asyncio.run_coroutine_threadsafe(request_seen.wait(), loop).result(5)
            loop.call_soon_threadsafe(private_seen.set)
            return select_store(bindings[wid], store)

        control = tmp_path / "control"
        control.mkdir(mode=0o700)
        dispatch = InvestigationDispatcher(
            env.client.namespace, private_id, address.job_uid, control, authorize, lambda: pytest.fail("read workspace")
        )
        with channel(tmp_path, dispatch) as remote, ThreadPoolExecutor(max_workers=3) as pool:
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[MixedProbe],
                activity_executor=pool,
                activities=[read_public, PrivateHandoff(remote).pin],
            ):
                results = await asyncio.gather(*(handle.result() for handle in handles.values()))
        assert dict(zip(handles, results, strict=True)) == {
            private_id: ["denied", private_digest],
            public_id: ["issue-70-fixture", "denied"],
            unknown_id: ["denied", "denied"],
        }
        assert public_reads == [public_id] and authorizations == [(private_id, approved)]
        assert service.posts == 0 and request_seen.is_set() and private_seen.is_set()
        for wid, handle in handles.items():
            history = await handle.fetch_history()
            for event in history.events:
                wire = event.SerializeToString()
                for marker in ("synthetic-only", PIN["binding_id"], PIN["source_sha"], "we_y", "wi_x"):
                    assert marker.encode() not in wire
                if wid != private_id:
                    assert private_digest.encode() not in wire
                if wid != public_id:
                    assert b"issue-70-fixture" not in wire
            await Replayer(workflows=[MixedProbe]).replay_workflow(history)
        assert public_reads == [public_id] and authorizations == [(private_id, approved)]
