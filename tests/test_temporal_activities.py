"""Tests for orchestrator/temporal/activities/*.

Runs each @activity.defn function through temporalio.testing.ActivityEnvironment
(so activity.heartbeat()/activity.logger calls have a real, if fake, activity
context) with httpx wired to a MockTransport instead of a real network call —
mctl-api's actual request/response shapes are asserted against directly
(field names, status codes), not just "was called".
"""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from orchestrator.temporal.activities.argo import SubmitAndWaitInput, _merge_observations, submit_and_wait
from orchestrator.temporal.activities.human_input import (
    HumanInputListingError,
    find_human_input_request,
)
from orchestrator.temporal.activities.identity import MintRequest, mint_execution_context
from orchestrator.temporal.activities.proposals import (
    ProposalListingError,
    find_proposal_slug,
    read_proposal_status,
)
from orchestrator.temporal.activities.registry import resolve_agent_release
from orchestrator.temporal.activities.state import ExecutionRecord, record_execution
from orchestrator.temporal.implement_outcome import ImplementerObservation

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def mctl_token(monkeypatch):
    monkeypatch.setenv("MCTL_TOKEN", "test-token")


@pytest.fixture
def env():
    return ActivityEnvironment()


def _mock_async_client(monkeypatch, handler):
    """Force every httpx.AsyncClient(...) constructed by the activity code to
    route through a MockTransport, while preserving the base_url/timeout
    kwargs the activity passes (asserted on indirectly via request.url)."""
    real_client_cls = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


class TestResolveAgentRelease:
    async def test_resolves_version_and_image(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer test-token"
            if request.url.path == "/api/v1/agents/issue-investigator/resolve":
                assert request.url.params["environment"] == "production"
                return httpx.Response(200, json={"agent": "issue-investigator", "version": "1.2.0"})
            if request.url.path == "/api/v1/agents/issue-investigator/versions":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"version": "1.1.0", "image_repository": "ghcr.io/mctlhq/mctl-agents"},
                            {
                                "version": "1.2.0",
                                "image_repository": "ghcr.io/mctlhq/mctl-agents",
                                "image_digest": "sha256:abc123",
                            },
                        ]
                    },
                )
            raise AssertionError(f"unexpected request: {request.url}")

        _mock_async_client(monkeypatch, handler)
        result = await env.run(resolve_agent_release, "issue-investigator", "production")
        assert result is not None
        assert result.version == "1.2.0"
        assert result.image_ref == "ghcr.io/mctlhq/mctl-agents@sha256:abc123"

    async def test_falls_back_to_tag_without_digest(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/resolve"):
                return httpx.Response(200, json={"version": "1.2.0"})
            return httpx.Response(
                200, json={"items": [{"version": "1.2.0", "image_repository": "ghcr.io/mctlhq/mctl-agents"}]}
            )

        _mock_async_client(monkeypatch, handler)
        result = await env.run(resolve_agent_release, "implementer", "production")
        assert result.image_ref == "ghcr.io/mctlhq/mctl-agents:1.2.0"

    async def test_does_not_double_a_repo_that_already_carries_a_tag(self, env, monkeypatch):
        """Regression for incident 2026-08-06: a row published before
        mctl-api validated image_repository could still have the tag baked
        in (e.g. "ghcr.io/mctlhq/mctl-agents:1.22.0"). Blindly appending
        ":{version}" doubled it into an invalid image reference
        ("...:1.22.0:1.22.0") that the CWFT pod could never pull. resolve
        must trust an already-tagged repo instead of appending again."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/resolve"):
                return httpx.Response(200, json={"version": "1.22.0"})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "version": "1.22.0",
                            "image_repository": "ghcr.io/mctlhq/mctl-agents:1.22.0",
                        }
                    ]
                },
            )

        _mock_async_client(monkeypatch, handler)
        result = await env.run(resolve_agent_release, "issue-investigator", "production")
        assert result.image_ref == "ghcr.io/mctlhq/mctl-agents:1.22.0"

    async def test_does_not_double_a_repo_that_already_carries_a_digest(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/resolve"):
                return httpx.Response(200, json={"version": "1.22.0"})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "version": "1.22.0",
                            "image_repository": "ghcr.io/mctlhq/mctl-agents@sha256:abc123",
                        }
                    ]
                },
            )

        _mock_async_client(monkeypatch, handler)
        result = await env.run(resolve_agent_release, "issue-investigator", "production")
        assert result.image_ref == "ghcr.io/mctlhq/mctl-agents@sha256:abc123"

    async def test_does_not_double_a_repo_carrying_its_own_digest_plus_a_separate_image_digest_field(
        self, env, monkeypatch
    ):
        """The digest branch needs the same already-tagged/digested guard as
        the tag branch: a legacy repo with its own baked-in "@sha256:..."
        that *also* has a populated image_digest field must not produce
        "...@sha256:x@sha256:y". Caught in review of the tag-only fix."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/resolve"):
                return httpx.Response(200, json={"version": "1.22.0"})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "version": "1.22.0",
                            "image_repository": "ghcr.io/mctlhq/mctl-agents@sha256:abc123",
                            "image_digest": "sha256:xyz789",
                        }
                    ]
                },
            )

        _mock_async_client(monkeypatch, handler)
        result = await env.run(resolve_agent_release, "issue-investigator", "production")
        assert result.image_ref == "ghcr.io/mctlhq/mctl-agents@sha256:abc123"

    async def test_returns_none_when_never_released(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"error": "no release"})

        _mock_async_client(monkeypatch, handler)
        result = await env.run(resolve_agent_release, "mentor", "production")
        assert result is None

    async def test_raises_without_mctl_token(self, env, monkeypatch):
        monkeypatch.delenv("MCTL_TOKEN", raising=False)
        with pytest.raises(Exception, match="MCTL_TOKEN"):
            await env.run(resolve_agent_release, "issue-investigator", "production")


# 200 answers that carry no usable live read. The `live` ones keep the
# NotFound note, to show that it does not make them a confirmed "gone".
_GONE_NOTE = '"note": "Live status unavailable: workflows.argoproj.io \\"wf-1\\" not found"'
_UNREADABLE_BODIES = {
    "not-json": b"<html>bad gateway</html>",
    "not-an-object": b"[]",
    "live-false": f'{{"live": false, {_GONE_NOTE}}}'.encode(),
    "live-list": f'{{"live": [], {_GONE_NOTE}}}'.encode(),
    "status-string": f'{{"live": {{"status": "Running"}}, {_GONE_NOTE}}}'.encode(),
    "status-false": f'{{"live": {{"status": false}}, {_GONE_NOTE}}}'.encode(),
    "phase-list": f'{{"live": {{"status": {{"phase": ["Running"]}}}}, {_GONE_NOTE}}}'.encode(),
    "live-null": f'{{"live": null, {_GONE_NOTE}}}'.encode(),
    "note-prefix-only": b'{"note": "Live status unavailable: "}',
    "note-cut-off": b'{"note": "Live status unavailable: workflows.argoproj.io \\"wf-1\\""}',
    "note-other-name": b'{"note": "Live status unavailable: workflows.argoproj.io \\"wf-2\\" not found"}',
    "note-other-404": b'{"note": "Live status unavailable: the server could not find the requested resource"}',
    "note-list": b'{"note": ["Live status unavailable: "]}',
    "phase-empty-string": f'{{"live": {{"status": {{"phase": ""}}}}, {_GONE_NOTE}}}'.encode(),
    "phase-false": f'{{"live": {{"status": {{"phase": false}}}}, {_GONE_NOTE}}}'.encode(),
    "phase-zero": f'{{"live": {{"status": {{"phase": 0}}}}, {_GONE_NOTE}}}'.encode(),
    "phase-empty-list": f'{{"live": {{"status": {{"phase": []}}}}, {_GONE_NOTE}}}'.encode(),
    "phase-empty-object": f'{{"live": {{"status": {{"phase": {{}}}}}}, {_GONE_NOTE}}}'.encode(),
    "audit-string": b'{"audit": "submitted"}',
}


def _poll_response(kind: str) -> httpx.Response:
    """One mctl-api answer to GET /api/v1/workflows/wf-1."""
    if kind == "transport-error":
        raise httpx.ConnectError("connection refused")
    if kind == "corrupt-gzip":
        return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip"))
    if kind == "http-502":
        return httpx.Response(502, json={"error": "bad gateway"})
    if kind == "running":
        return httpx.Response(200, json={"workflow": "wf-1", "live": {"status": {"phase": "Running"}}})
    if kind == "succeeded":
        return httpx.Response(200, json={"workflow": "wf-1", "live": {"status": {"phase": "Succeeded"}}})
    if kind in _UNREADABLE_BODIES:
        return httpx.Response(200, content=_UNREADABLE_BODIES[kind])
    note = {
        "gone": 'Live status unavailable: workflows.argoproj.io "wf-1" not found',
        "gone-devloop-id": (
            "Live status unavailable: no DevLoopWorkflow in Temporal, and in Argo: "
            'workflows.argoproj.io "wf-1" not found'
        ),
        "cluster-error": "Live status unavailable (cluster-side error, not confirmed missing): boom",
    }[kind]
    return httpx.Response(200, json={"workflow": "wf-1", "audit": {"status": "submitted"}, "note": note})


def _script_polls(monkeypatch, script: list[str]) -> dict[str, int]:
    """Answer the submit, then each status poll with the next `script` entry."""
    calls = {"status": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
        calls["status"] += 1
        return _poll_response(script[calls["status"] - 1])

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
    _mock_async_client(monkeypatch, handler)
    return calls


class TestSubmitAndWait:
    async def test_submits_and_polls_to_success(self, env, monkeypatch):
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/api/v1/operations/mctl-agents-investigate/execute":
                body = json.loads(request.content)
                assert body == {"issue_url": "https://github.com/mctlhq/mctl-telegram/issues/1"}
                return httpx.Response(
                    202,
                    json={
                        "operation": "mctl-agents-investigate",
                        "workflow": {"workflowName": "mctl-agents-investigate-ab12cd34"},
                    },
                )
            if request.url.path == "/api/v1/workflows/mctl-agents-investigate-ab12cd34":
                calls["status"] += 1
                # First poll: not yet terminal. Second poll: Succeeded.
                phase = "Running" if calls["status"] == 1 else "Succeeded"
                return httpx.Response(
                    200,
                    json={
                        "workflow": "mctl-agents-investigate-ab12cd34",
                        "live": {"status": {"phase": phase, "startedAt": "2026-08-05T00:00:00Z"}},
                    },
                )
            raise AssertionError(f"unexpected request: {request.method} {request.url}")

        # Skip the real sleep between polls so the test is instant.
        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(
            submit_and_wait,
            SubmitAndWaitInput(
                operation="mctl-agents-investigate",
                params={"issue_url": "https://github.com/mctlhq/mctl-telegram/issues/1"},
            ),
        )
        assert result.workflow_name == "mctl-agents-investigate-ab12cd34"
        assert result.phase == "Succeeded"
        assert result.succeeded is True
        assert calls["status"] == 2

    async def test_failed_phase_is_not_succeeded(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            return httpx.Response(200, json={"live": {"status": {"phase": "Failed"}}})

        _mock_async_client(monkeypatch, handler)
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.phase == "Failed"
        assert result.succeeded is False

    @pytest.mark.parametrize(
        ("operation", "kept"),
        [
            ("mctl-agents-incidents", {"mode": "incident-responder"}),
            (
                "mctl-agents-investigate",
                {"mode": "incident-responder", "agent_image": "ghcr.io/x:1.0.0", "agent_version": "a@1.0.0"},
            ),
        ],
    )
    async def test_only_the_incident_operation_loses_its_image_pin(self, env, monkeypatch, operation, kept):
        """A run past its registry lookup at the deploy replays the old branch
        and still carries a pin; the responder's image must not follow it."""
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                sent.append(json.loads(request.content))
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            return httpx.Response(200, json={"live": {"status": {"phase": "Succeeded"}}})

        _mock_async_client(monkeypatch, handler)
        params = {"mode": "incident-responder", "agent_image": "ghcr.io/x:1.0.0", "agent_version": "a@1.0.0"}
        await env.run(submit_and_wait, SubmitAndWaitInput(operation=operation, params=params))
        assert sent == [kept]

    async def test_raises_on_submit_http_error(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error": "agent registry is admin-only"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(httpx.HTTPStatusError):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))

    async def test_heartbeats_workflow_name_right_after_submit(self, env, monkeypatch):
        """The first heartbeat must carry workflow_name — a retried attempt
        depends on reading this back via heartbeat_details to know not to
        resubmit (see the next two tests)."""
        heartbeats = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            return httpx.Response(200, json={"live": {"status": {"phase": "Succeeded"}}})

        _mock_async_client(monkeypatch, handler)
        await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        # Detail [0] is the resume key and must stay a bare string; detail
        # [1] is the runtime projection (#395) and is never read back.
        assert heartbeats[0][0] == "wf-1"
        assert heartbeats[0][1]["phase"] == "submitted"
        assert heartbeats[0][1]["submitted_at"]

    async def test_unparseable_submit_response_heartbeats_sentinel_and_raises(self, env, monkeypatch):
        """mctl-api returning 2xx (Argo run genuinely created) with a body
        that doesn't parse into a workflow name must not silently swallow
        the fact that a run exists — and a retry after this must never
        resubmit, since that would duplicate the real SDK run."""
        heartbeats = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            return httpx.Response(202, json={"unexpected": "shape"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(RuntimeError, match="could not parse the workflow"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert heartbeats == [("<submitted, workflow name unparseable>",)]

    async def test_retry_after_unparseable_response_refuses_to_resubmit(self, env, monkeypatch):
        import dataclasses

        env.info = dataclasses.replace(
            env.info, heartbeat_details=["<submitted, workflow name unparseable>"]
        )

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("must never make an HTTP call once the unparseable-response sentinel is seen")

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(RuntimeError, match="refusing to resubmit"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))

    async def test_resumes_from_heartbeat_details_without_resubmitting(self, env, monkeypatch):
        """Simulates a retried attempt after a worker crash: heartbeat_details
        already has the workflow_name from a prior attempt's submission. The
        activity must go straight to polling, never POSTing a second run —
        that's the whole point of allowing SDK_STEP_RETRY_POLICY > 1."""
        import dataclasses

        env.info = dataclasses.replace(env.info, heartbeat_details=["mctl-agents-investigate-ab12cd34"])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise AssertionError("must not re-submit when heartbeat_details already has a workflow_name")
            assert request.url.path == "/api/v1/workflows/mctl-agents-investigate-ab12cd34"
            return httpx.Response(200, json={"live": {"status": {"phase": "Succeeded"}}})

        _mock_async_client(monkeypatch, handler)
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.workflow_name == "mctl-agents-investigate-ab12cd34"
        assert result.succeeded is True

    async def test_resume_keeps_the_runtime_projection_it_was_left(self, env, monkeypatch):
        """A retried attempt must not rewind the projection #389 reads.

        The next heartbeat replaces the details wholesale, so a resume that
        rebuilt a fresh dict would report a workflow that has been running
        for an hour as freshly `admitted`, and would erase the submit and
        pod-start timestamps that are the only record of when the attempt
        actually began."""
        import dataclasses

        prior = {
            "phase": "running",
            "admitted_at": "2026-09-19T01:00:00Z",
            "submitted_at": "2026-09-19T01:00:05Z",
            "implementer_started_at": "2026-09-19T01:02:00Z",
        }
        env.info = dataclasses.replace(env.info, heartbeat_details=["wf-1", prior])
        heartbeats = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise AssertionError("must not re-submit on resume")
            return httpx.Response(200, json={"live": {"status": {"phase": "Succeeded"}}})

        _mock_async_client(monkeypatch, handler)
        await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert heartbeats[0][1] == prior

    async def test_resume_from_the_old_name_only_shape_reports_submitted(self, env, monkeypatch):
        """An attempt that heartbeated before the projection existed carries
        the name alone. The resume key proves the POST already happened, so
        the phase floor is `submitted`, never `admitted`."""
        import dataclasses

        env.info = dataclasses.replace(env.info, heartbeat_details=["wf-1"])
        heartbeats = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise AssertionError("must not re-submit on resume")
            return httpx.Response(200, json={"live": {"status": {"phase": "Succeeded"}}})

        _mock_async_client(monkeypatch, handler)
        await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert heartbeats[0][1]["phase"] == "submitted"

    async def test_rides_out_transient_poll_errors(self, env, monkeypatch):
        """A handful of consecutive poll failures (mctl-api 5xx blip) must
        not kill the activity — only a persistent run of them should."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            calls["status"] += 1
            if calls["status"] <= 3:
                return httpx.Response(502, json={"error": "bad gateway"})
            return httpx.Response(200, json={"live": {"status": {"phase": "Succeeded"}}})

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert calls["status"] == 4  # 3 failures + 1 success

    async def test_gives_up_after_too_many_consecutive_poll_errors(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            return httpx.Response(502, json={"error": "bad gateway"})

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        with pytest.raises(httpx.HTTPStatusError):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))

    async def test_gone_workflow_resolves_from_terminal_audit_status(self, env, monkeypatch):
        """Regression for mctl-agents#501: once the Argo Workflow is reaped,
        mctl-api answers 200 with an audit record and a note but no "live"
        block. An empty phase ("") from a missing status block used to be
        treated as "keep polling" forever; it must instead be read from the
        audit log's own terminal status."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-gone"}})
            return httpx.Response(
                200,
                json={
                    "workflow": "wf-gone",
                    "audit": {"status": "succeeded"},
                    "note": "Live status unavailable: workflows.argoproj.io \"wf-gone\" not found",
                },
            )

        _mock_async_client(monkeypatch, handler)
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert result.succeeded is True

    async def test_gone_workflow_with_no_terminal_audit_status_fails_after_bounded_polls(self, env, monkeypatch):
        """Without a resolvable audit status, a gone workflow must not be
        polled toward SDK_STEP_TIMEOUT (hours) — it fails the activity after
        a small, bounded number of consecutive "gone" polls instead."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-gone"}})
            calls["status"] += 1
            return httpx.Response(
                200,
                json={
                    "workflow": "wf-gone",
                    "audit": {"status": "submitted"},
                    "note": "Live status unavailable: workflows.argoproj.io \"wf-gone\" not found",
                },
            )

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        with pytest.raises(RuntimeError, match="Argo Workflow is gone"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        # MAX_CONSECUTIVE_GONE_POLLS=3: polls 1-3 tolerated, poll 4 gives up.
        assert calls["status"] == 4

    async def test_a_cluster_side_read_error_is_not_confirmed_gone(self, env, monkeypatch):
        """mctl-api omits "live" for two different reasons (review on #1247):
        a NotFound note means the Workflow is actually gone, but a
        cluster-side error note ("...not confirmed missing...") means only
        that THIS poll could not observe it -- the Workflow may be very much
        alive. "Could not observe" must never be read as "observed absent"
        (AGENTS.md): more consecutive cluster-side-error reads than
        MAX_CONSECUTIVE_GONE_POLLS must still resolve once a real live read
        gets through, not raise."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            calls["status"] += 1
            if calls["status"] <= 5:
                return httpx.Response(
                    200,
                    json={
                        "workflow": "wf-1",
                        "audit": {"status": "submitted"},
                        "note": (
                            "Live status unavailable (cluster-side error, not confirmed "
                            "missing): dial tcp: connection refused"
                        ),
                    },
                )
            return httpx.Response(200, json={"workflow": "wf-1", "live": {"status": {"phase": "Succeeded"}}})

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        # MAX_CONSECUTIVE_GONE_POLLS is 3; 5 cluster-side-error reads exceed
        # it, so this would previously raise "Argo Workflow is gone" -- the
        # exact bug report's repro.
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert calls["status"] == 6

    async def test_a_cluster_side_read_error_still_eventually_gives_up(self, env, monkeypatch):
        """Unconfirmed does not mean unbounded: a Workflow whose live status
        can never be read must still fail the activity eventually, rather
        than holding the slot to SDK_STEP_TIMEOUT."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            calls["status"] += 1
            return httpx.Response(
                200,
                json={
                    "workflow": "wf-1",
                    "audit": {"status": "submitted"},
                    "note": "Live status unavailable (cluster-side error, not confirmed missing): boom",
                },
            )

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        with pytest.raises(RuntimeError, match="not confirmed gone"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        # MAX_POLLS_WITHOUT_LIVE=20: polls 1-20 tolerated, poll 21 gives up.
        assert calls["status"] == 21

    async def test_an_unrecognized_note_shape_is_treated_as_unknown_not_gone(self, env, monkeypatch):
        """A note this activity doesn't recognise is safer read as "could
        not observe" than guessed at as either terminal-worthy or
        confirmed-gone -- it must count toward the unknown-live bound, not
        the gone bound."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            calls["status"] += 1
            if calls["status"] <= 10:
                return httpx.Response(
                    200,
                    json={"workflow": "wf-1", "audit": {"status": "submitted"}, "note": "some future mctl-api shape"},
                )
            return httpx.Response(200, json={"workflow": "wf-1", "live": {"status": {"phase": "Succeeded"}}})

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        # 10 polls exceed MAX_CONSECUTIVE_GONE_POLLS (3) but not
        # MAX_POLLS_WITHOUT_LIVE (20): it must resolve, not raise.
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"

    async def test_gone_workflow_recovers_if_a_later_poll_turns_terminal(self, env, monkeypatch):
        """A transient "gone" read (e.g. a replica lagging the delete) must
        not count against the bound once the audit log catches up with a
        terminal status, and must not count against it once a later poll
        finds the workflow alive again either."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                # Must match the name _poll_response("gone")'s NotFound note
                # names (review on #1249/#622-era test-review: a mismatched
                # name here made _confirms_gone always False, so this test
                # never actually exercised a confirmed-gone poll at all).
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            calls["status"] += 1
            if calls["status"] == 1:
                return _poll_response("gone")
            return httpx.Response(200, json={"workflow": "wf-1", "audit": {"status": "failed"}})

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Failed"
        assert calls["status"] == 2

    async def test_a_live_response_resets_the_consecutive_gone_count(self, env, monkeypatch):
        """3 "gone" polls (the MAX_CONSECUTIVE_GONE_POLLS bound) followed by
        a genuinely live, non-terminal response must clear the gone streak:
        a "gone" poll afterwards is the START of a new streak, not the 4th
        of one that should already have failed. Without the reset this
        activity raises on poll 5 below instead of reaching the terminal
        result on poll 6."""
        calls = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            calls["status"] += 1
            n = calls["status"]
            if n in (1, 2, 3):
                return _poll_response("gone")
            if n == 4:
                return httpx.Response(200, json={"workflow": "wf-1", "live": {"status": {"phase": "Running"}}})
            if n == 5:
                return _poll_response("gone")
            return httpx.Response(200, json={"workflow": "wf-1", "audit": {"status": "succeeded"}})

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert calls["status"] == 6

    @pytest.mark.parametrize("unobserved", ["cluster-error", "http-502", "transport-error", "corrupt-gzip"])
    async def test_an_unobserved_poll_does_not_bridge_a_gone_streak(self, env, monkeypatch, unobserved):
        """Review P2 on #1247: gone x3, one poll that observed nothing, gone.
        "Could not observe" is not "observed gone", so the last poll starts a
        new streak. It must not be read as the 4th consecutive confirmation."""
        calls = _script_polls(monkeypatch, ["gone"] * 3 + [unobserved] + ["gone"] * 3 + ["succeeded"])

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert calls["status"] == 8

    @pytest.mark.parametrize("unobserved", ["cluster-error", "http-502"])
    async def test_alternating_gone_and_unobserved_polls_still_give_up(self, env, monkeypatch, unobserved):
        """The other side of the reset above: answers that keep mixing "gone"
        with "could not observe" never build a gone streak, so a bound on
        polls without ANY live read has to end them."""
        calls = _script_polls(monkeypatch, ["gone", unobserved] * 50)

        with pytest.raises(RuntimeError, match="not confirmed gone"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        # MAX_POLLS_WITHOUT_LIVE=20: polls 1-20 tolerated, poll 21 gives up.
        assert calls["status"] == 21

    @pytest.mark.parametrize("kind", ["gone", "gone-devloop-id"])
    async def test_both_not_found_notes_confirm_gone(self, env, monkeypatch, kind):
        """The whole note is matched, so both texts mctl-api writes for a
        NotFound have to be known (the second one comes with mctl-api#1360)."""
        calls = _script_polls(monkeypatch, [kind] * 50)
        with pytest.raises(RuntimeError, match="no longer exists"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert calls["status"] == 4

    @pytest.mark.parametrize("kind", sorted(_UNREADABLE_BODIES))
    async def test_an_unreadable_answer_is_not_a_live_read(self, env, monkeypatch, kind):
        """Review P2 on #1247: `live: false` reset both counters, so repeating
        it held the slot forever. A 200 answer of the wrong shape observed
        nothing: it is bounded, and it is neither live nor "gone"."""
        calls = _script_polls(monkeypatch, [kind] * 100)
        with pytest.raises((RuntimeError, ValueError)) as excinfo:
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert "no longer exists" not in str(excinfo.value)
        assert calls["status"] == 21

    @pytest.mark.parametrize("kind", sorted(_UNREADABLE_BODIES))
    async def test_an_unreadable_answer_does_not_bridge_a_gone_streak(self, env, monkeypatch, kind):
        calls = _script_polls(monkeypatch, ["gone"] * 3 + [kind] + ["gone"] * 3 + ["succeeded"])
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert calls["status"] == 8

    @pytest.mark.parametrize("live", [{}, {"status": None}, {"status": {}}])
    async def test_a_workflow_argo_has_not_picked_up_yet_is_a_live_read(self, env, monkeypatch, live):
        """Pending workflows legitimately have no `status` key, or a `status`
        with no `phase` KEY at all (Argo's `omitempty`). They must be polled
        for as long as they stay that way, not given up on after 20 polls."""
        answers = iter([httpx.Response(200, json={"live": live}) for _ in range(30)] + [_poll_response("succeeded")])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            return next(answers)

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)
        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"

    async def test_an_explicit_null_phase_is_not_a_live_read(self, env, monkeypatch):
        """Review on #1247: `{"status": {"phase": None}}` used to pass as a
        live read -- indistinguishable from the legitimate "no phase KEY
        yet" shape once `.get("phase")` is used, since both return None.
        But Argo's `omitempty` means an unset phase is left OUT of the
        object; a PRESENT `phase: null` says nothing about the Workflow and
        must not reset the give-up bounds. Repeated nulls must still give
        up after MAX_POLLS_WITHOUT_LIVE, not hold the slot forever."""
        answers = iter([httpx.Response(200, json={"live": {"status": {"phase": None}}}) for _ in range(30)])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "wf-1"}})
            return next(answers)

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)
        with pytest.raises(RuntimeError, match="not confirmed gone"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))

    async def test_failed_requests_mixed_with_cluster_errors_still_give_up(self, env, monkeypatch):
        """A failed request and a cluster-side read error must share one
        bound: neither may restart the count the other has built up."""
        calls = _script_polls(monkeypatch, ["cluster-error", "http-502"] * 50)

        with pytest.raises(RuntimeError, match="not confirmed gone"):
            await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert calls["status"] == 21

    async def test_a_live_response_resets_the_polls_without_live_count(self, env, monkeypatch):
        """20 unobserved polls, one live read, 20 more: the live read proves
        the Workflow is there, so the bound starts over."""
        script = ["cluster-error"] * 20 + ["running"] + ["cluster-error"] * 20 + ["succeeded"]
        calls = _script_polls(monkeypatch, script)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.phase == "Succeeded"
        assert calls["status"] == 42


class TestRecordExecution:
    async def test_posts_execution_record(self, env, monkeypatch):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/v1/agents/executions"
            seen["body"] = json.loads(request.content)
            return httpx.Response(201, json={"ok": True})

        _mock_async_client(monkeypatch, handler)
        await env.run(
            record_execution,
            ExecutionRecord(
                temporal_workflow_id="dev-loop-mctlhq-mctl-telegram-1",
                agent="issue-investigator",
                environment="production",
                version="1.2.0",
                image_ref="ghcr.io/mctlhq/mctl-agents@sha256:abc123",
                target_repo="mctl-telegram",
                argo_workflow_name="mctl-agents-investigate-ab12cd34",
                phase="Succeeded",
            ),
        )
        assert seen["body"]["agent"] == "issue-investigator"
        assert seen["body"]["version"] == "1.2.0"
        assert seen["body"]["image_ref"] == "ghcr.io/mctlhq/mctl-agents@sha256:abc123"
        assert seen["body"]["temporal_workflow_id"] == "dev-loop-mctlhq-mctl-telegram-1"
        assert seen["body"]["phase"] == "Succeeded"
        assert seen["body"]["target_repo"] == "mctl-telegram"
        # Neither field was set on this record, so neither is sent (#418).
        assert "outcome" not in seen["body"]
        assert "pre_start_reason" not in seen["body"]

    async def test_a_replayed_incident_run_does_not_record_the_registry_image(self, env, monkeypatch):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content)
            return httpx.Response(201, json={"ok": True})

        _mock_async_client(monkeypatch, handler)
        await env.run(
            record_execution,
            ExecutionRecord(
                temporal_workflow_id="incidents-1",
                agent="incident-responder",
                environment="production",
                version="1.2.0",
                image_ref="ghcr.io/mctlhq/mctl-agents:1.2.0",
                target_repo="",
                argo_workflow_name="wf-1",
                phase="Succeeded",
            ),
        )
        assert (seen["body"]["version"], seen["body"]["image_ref"]) == ("", "")
        assert seen["body"]["argo_workflow_name"] == "wf-1"

    async def test_outcome_and_pre_start_reason_are_posted_only_when_set(self, env, monkeypatch):
        """#418: the audit trail must be able to tell "killed while queued
        on the lock" apart from "ran and produced nothing", sent only when
        non-empty since a `pre_start` record from a non-implement agent
        never carries a reason at all."""
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content)
            return httpx.Response(201, json={"ok": True})

        _mock_async_client(monkeypatch, handler)
        await env.run(
            record_execution,
            ExecutionRecord(
                temporal_workflow_id="dev-loop-mctlhq-mctl-telegram-1",
                agent="implementer",
                environment="production",
                version="",
                image_ref="",
                target_repo="mctl-telegram",
                argo_workflow_name="mctl-agents-implement-ab12cd34",
                phase="Failed",
                outcome="pre_start",
                pre_start_reason="lock_wait",
            ),
        )
        assert seen["body"]["outcome"] == "pre_start"
        assert seen["body"]["pre_start_reason"] == "lock_wait"

    @staticmethod
    def _implement_record() -> ExecutionRecord:
        return ExecutionRecord(
            temporal_workflow_id="dev-loop-mctlhq-mctl-telegram-1",
            agent="implementer",
            environment="production",
            version="",
            image_ref="",
            target_repo="mctl-telegram",
            argo_workflow_name="mctl-agents-implement-ab12cd34",
            phase="Failed",
            outcome="pre_start",
            pre_start_reason="lock_wait",
        )

    async def test_a_4xx_on_the_optional_keys_retries_once_without_them(self, env, monkeypatch):
        """#459 review P2: every implement record carries `outcome`, so an
        mctl-api that rejects unknown keys must cost those keys, never the
        whole execution row (callers swallow a failed record_execution)."""
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            if "outcome" in body or "pre_start_reason" in body:
                return httpx.Response(400, json={"error": 'json: unknown field "outcome"'})
            return httpx.Response(201, json={"ok": True})

        _mock_async_client(monkeypatch, handler)
        await env.run(record_execution, self._implement_record())
        assert len(bodies) == 2
        assert bodies[0]["outcome"] == "pre_start"
        assert "outcome" not in bodies[1] and "pre_start_reason" not in bodies[1]
        assert bodies[1]["temporal_workflow_id"] == "dev-loop-mctlhq-mctl-telegram-1"
        assert bodies[1]["phase"] == "Failed"

    async def test_a_4xx_without_optional_keys_is_not_retried(self, env, monkeypatch):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(400, json={"error": "invalid"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(httpx.HTTPStatusError):
            await env.run(
                record_execution,
                ExecutionRecord(
                    temporal_workflow_id="x",
                    agent="issue-investigator",
                    environment="production",
                    version="",
                    image_ref="",
                    target_repo="",
                    argo_workflow_name="wf",
                    phase="Succeeded",
                ),
            )
        assert len(calls) == 1

    async def test_a_5xx_is_not_retried_without_the_optional_keys(self, env, monkeypatch):
        """A server error is not a schema mismatch: it surfaces to Temporal's
        own retry policy with the full body, rather than silently dropping
        fields mctl-api might well have accepted."""
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(503, json={"error": "unavailable"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(httpx.HTTPStatusError):
            await env.run(record_execution, self._implement_record())
        assert len(bodies) == 1
        assert bodies[0]["outcome"] == "pre_start"

    async def test_a_4xx_that_persists_without_the_optional_keys_still_raises(self, env, monkeypatch):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(400, json={"error": "missing required fields"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(httpx.HTTPStatusError):
            await env.run(record_execution, self._implement_record())
        assert len(calls) == 2

    async def test_raises_on_error_response(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(httpx.HTTPStatusError):
            await env.run(
                record_execution,
                ExecutionRecord(
                    temporal_workflow_id="x",
                    agent="issue-investigator",
                    environment="production",
                    version="",
                    image_ref="",
                    target_repo="",
                    argo_workflow_name="wf",
                    phase="Succeeded",
                ),
            )


class TestMintExecutionContext:
    _REQUEST = MintRequest(
        trace_id="a" * 32,
        workflow_type="investigate",
        actor_type="github_user",
        actor_id="octocat",
        actor_verification="signal-asserted",
        executor_type="issue-investigator",
        trigger_type="github_issue",
        temporal_workflow_id="dev-loop-mctlhq-mctl-agents-196",
        executor_agent="issue-investigator",
        executor_version="1.0.0",
        argo_workflow_name="mctl-agents-investigate-ab12cd34",
    )

    async def test_posts_the_sealed_context_and_reports_stored(self, env, monkeypatch):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/v1/agents/executions/context"
            assert request.headers["authorization"] == "Bearer test-token"
            seen["body"] = json.loads(request.content)
            return httpx.Response(201, json={"ok": True})

        _mock_async_client(monkeypatch, handler)
        result = await env.run(mint_execution_context, self._REQUEST)

        assert result.stored is True
        assert result.context_id == seen["body"]["context_id"]
        assert result.trace_id == "a" * 32
        assert seen["body"]["assertions"]["asserted_by"] == "control-plane"
        assert seen["body"]["actor"]["id"] == "octocat"
        assert seen["body"]["executor"]["agent"] == "issue-investigator"
        assert seen["body"]["correlation"]["temporal_workflow_id"] == "dev-loop-mctlhq-mctl-agents-196"

    async def test_degrades_to_a_local_unverified_context_on_a_non_2xx_response(self, env, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "down"})

        _mock_async_client(monkeypatch, handler)
        result = await env.run(mint_execution_context, self._REQUEST)

        assert result.stored is False
        assert result.context_id
        assert result.trace_id == "a" * 32

    async def test_degrades_without_raising_when_mctl_token_is_unset(self, env, monkeypatch):
        monkeypatch.delenv("MCTL_TOKEN", raising=False)

        result = await env.run(mint_execution_context, self._REQUEST)

        assert result.stored is False
        assert result.context_id
        assert result.trace_id == "a" * 32

    async def test_degrades_when_the_request_vocabulary_is_invalid(self, env, monkeypatch):
        """Outer degrade branch (identity.py `except ExecutionIdentityError`):
        a caller-supplied vocabulary field fails seal()'s validate(), and the
        activity degrades to mint_local() instead of raising — the module
        docstring's "never raises" promise."""
        from dataclasses import replace

        monkeypatch.delenv("MCTL_TOKEN", raising=False)
        req = replace(self._REQUEST, actor_type="not-a-vocabulary-value")

        result = await env.run(mint_execution_context, req)

        assert result.stored is False
        assert result.context_id
        assert result.trace_id == "a" * 32

    async def test_degrades_when_the_trace_id_is_malformed(self, env, monkeypatch):
        """Inner retry branch: mint_local() forwards trace_id unchanged, so
        the first degrade attempt re-raises and the nested retry with
        mint_local()'s own known-valid defaults must be what succeeds."""
        from dataclasses import replace

        monkeypatch.delenv("MCTL_TOKEN", raising=False)
        req = replace(self._REQUEST, trace_id="nope")

        result = await env.run(mint_execution_context, req)

        assert result.stored is False
        assert result.context_id
        # The retry minted its own trace_id; the malformed one must be gone.
        assert result.trace_id != "nope"


class TestDiscoverAndProject:
    async def test_discover_and_project_empty_dir(self, env, tmp_path):
        from orchestrator.temporal.activities.discovery import discover_and_project
        result = await env.run(discover_and_project, str(tmp_path))
        assert result.total_inspected == 0
        assert result.projections == []


class TestDetectOrphans:
    async def test_detect_orphans_empty_dir(self, env, tmp_path):
        from orchestrator.temporal.activities.orphans import detect_orphans
        result = await env.run(detect_orphans, str(tmp_path), [])
        assert result.total_actionable == 0
        assert result.orphans == []

    async def test_detect_orphans_filters_active_workflow(self, env, tmp_path, monkeypatch):
        from orchestrator.run_shepherd import ProposalRef, PRSnapshot
        from orchestrator.temporal.activities.orphans import detect_orphans

        # Slug carries the issue-<N>- prefix the investigator always writes;
        # the expected workflow id is derived from that issue number (the id
        # scheme in start.py:workflow_id_for), NOT from the full slug — the
        # old slug-based reconstruction matched nothing (mctl-agents#151).
        fake_ref = ProposalRef(
            service="mctl-web",
            slug="issue-10-test-slug",
            proposal_dir=tmp_path / "mctl-web" / "proposals" / "issue-10-test-slug",
            status="accepted",
            pr_url="https://github.com/mctlhq/mctl-web/pull/10",
        )
        fake_pr = PRSnapshot(
            number=10,
            repo="mctlhq/mctl-web",
            state="OPEN",
            merged=False,
            closed_unmerged=False,
            merge_commit=None,
            close_comment_or_default="",
            head_sha="abc12345",
            head_pushed_at="2026-08-06T00:00:00Z",
            merge_state_status="CLEAN",
            checks_green=True,
            is_draft=False,
        )

        monkeypatch.setattr("orchestrator.temporal.activities.orphans._discover_refs", lambda *a, **kw: [fake_ref])
        monkeypatch.setattr("orchestrator.temporal.activities.orphans.find_pr_for_proposal", lambda *a, **kw: fake_pr)

        result_active = await env.run(detect_orphans, str(tmp_path), ["dev-loop-mctlhq-mctl-web-10"])
        assert len(result_active.orphans) == 0

        result_orphan = await env.run(detect_orphans, str(tmp_path), [])
        assert len(result_orphan.orphans) == 1
        assert result_orphan.orphans[0].slug == "issue-10-test-slug"


class TestVisibilityActivities:
    async def test_list_active_dev_loop_ids_collects_running_ids(self, env):
        from orchestrator.temporal.activities.visibility import (
            ACTIVE_DEV_LOOPS_QUERY,
            VisibilityActivities,
        )

        class _Exec:
            def __init__(self, wid: str) -> None:
                self.id = wid

        class _FakeClient:
            def __init__(self) -> None:
                self.query = None

            def list_workflows(self, query: str):
                self.query = query

                async def gen():
                    yield _Exec("dev-loop-mctlhq-mctl-web-10")
                    yield _Exec("dev-loop-mctlhq-mctl-api-7")

                return gen()

        client = _FakeClient()
        acts = VisibilityActivities(client)
        ids = await env.run(acts.list_active_dev_loop_ids)
        assert ids == ["dev-loop-mctlhq-mctl-web-10", "dev-loop-mctlhq-mctl-api-7"]
        assert client.query == ACTIVE_DEV_LOOPS_QUERY
        # Running-only is load-bearing: closed DevLoops are exactly the
        # orphan case detect_orphans exists to catch.
        assert "ExecutionStatus = 'Running'" in ACTIVE_DEV_LOOPS_QUERY




class TestFindProposalSlug:
    def _entries(self, *names: str) -> list[dict[str, str]]:
        return [{"name": n, "type": "dir"} for n in names]

    async def test_matches_exact_issue_prefix(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == (
                "/repos/mctlhq/mctl-gitops/contents/"
                "platform-gitops/agents-state/mctl-portal/proposals"
            )
            assert request.url.params["ref"] == "main"
            assert request.headers["authorization"] == "Bearer gh-test-token"
            return httpx.Response(
                200,
                json=self._entries(
                    "issue-9-other-thing",
                    "issue-79-remove-unauthenticated-access-from-githu",
                    "issue-80-enforce-tenant-ownership-in-custom-domai",
                ),
            )

        _mock_async_client(monkeypatch, handler)
        slug = await env.run(find_proposal_slug, "mctl-portal", "80")
        assert slug == "issue-80-enforce-tenant-ownership-in-custom-domai"

    async def test_prefix_dash_prevents_issue_number_prefix_collision(self, env, monkeypatch):
        """issue-9 must not match issue-98's directory (and vice versa)."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=self._entries("issue-98-fail-closed"))

        _mock_async_client(monkeypatch, handler)
        assert await env.run(find_proposal_slug, "mctl-agent", "9") is None

    async def test_missing_proposals_dir_is_none_not_error(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": "Not Found"})

        _mock_async_client(monkeypatch, handler)
        assert await env.run(find_proposal_slug, "mctl-docs", "5") is None

    async def test_server_error_raises_for_retry(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway")

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError):
            await env.run(find_proposal_slug, "mctl-portal", "80")

    async def test_duplicate_dirs_for_one_issue_refuse_to_guess(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json=self._entries("issue-80-old-title", "issue-80-new-title")
            )

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ApplicationError) as excinfo:
            await env.run(find_proposal_slug, "mctl-portal", "80")
        assert excinfo.value.non_retryable

    async def test_files_matching_prefix_are_ignored(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[
                    {"name": "issue-80-stray-file.md", "type": "file"},
                    {"name": "issue-80-enforce-tenant", "type": "dir"},
                ],
            )

        _mock_async_client(monkeypatch, handler)
        assert await env.run(find_proposal_slug, "mctl-portal", "80") == "issue-80-enforce-tenant"

    async def test_empty_token_raises_instead_of_unauthenticated_404(self, env, monkeypatch):
        """An unauthenticated lookup against the private gitops repo would
        404 and masquerade as a missing proposal — the activity must raise
        (retryably) instead of ever sending that request."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        requests_made: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_made.append(str(request.url))
            return httpx.Response(404)

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError, match="no GitHub token available"):
            await env.run(find_proposal_slug, "mctl-portal", "80")
        assert requests_made == []

    async def test_leading_zero_issue_number_is_normalized(self, env, monkeypatch):
        """A manually started workflow can carry /issues/007 — the dir on
        disk is issue-7-*, so the prefix must use the canonical number."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=self._entries("issue-7-some-title"))

        _mock_async_client(monkeypatch, handler)
        assert await env.run(find_proposal_slug, "mctl-docs", "007") == "issue-7-some-title"

    async def test_listing_at_contents_api_cap_raises(self, env, monkeypatch):
        """A 1000-entry listing may be silently truncated by the contents
        API — a missing match proves nothing, so the activity must refuse."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            names = [f"issue-{i}-old" for i in range(1000)]
            return httpx.Response(200, json=self._entries(*names))

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ApplicationError, match="listing cap") as excinfo:
            await env.run(find_proposal_slug, "mctl-portal", "80")
        assert excinfo.value.non_retryable

    # -- a `rejected` leftover must not block its replacement (#438) --------

    _LISTING = (
        "/repos/mctlhq/mctl-gitops/contents/"
        "platform-gitops/agents-state/mctl-agents/proposals"
    )
    V1 = "issue-404-devloopworkflow-never-calls-continue-as"
    V2 = "issue-404-devloopworkflow-never-calls-continue-as-v2"

    def _status_body(self, status: str) -> dict[str, str]:
        raw = f"status: {status}\nupdated_by: test\n".encode()
        return {"encoding": "base64", "content": base64.b64encode(raw).decode()}

    def _handler_for(self, statuses: dict[str, str | None], seen: list[str] | None = None):
        """Serve the proposals listing plus each proposal's .status.yaml.

        A None status serves 404 — the file is absent, which the resolver
        must read as "live", never as "ignorable".
        """

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if seen is not None:
                seen.append(path)
            if path == self._LISTING:
                return httpx.Response(200, json=self._entries(*statuses))
            for slug, status in statuses.items():
                if path == f"{self._LISTING}/{slug}/.status.yaml":
                    if status is None:
                        return httpx.Response(404)
                    return httpx.Response(200, json=self._status_body(status))
            return httpx.Response(404)

        return handler

    async def test_a_rejected_duplicate_does_not_block_its_replacement(self, env, monkeypatch):
        """The production case behind mctl-agents#438."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        _mock_async_client(
            monkeypatch, self._handler_for({self.V1: "rejected", self.V2: "accepted"})
        )

        assert await env.run(find_proposal_slug, "mctl-agents", "404") == self.V2

    async def test_two_rejected_duplicates_are_refused(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        _mock_async_client(
            monkeypatch, self._handler_for({self.V1: "rejected", self.V2: "rejected"})
        )

        with pytest.raises(ApplicationError, match="rejected") as excinfo:
            await env.run(find_proposal_slug, "mctl-agents", "404")
        assert excinfo.value.non_retryable

    async def test_two_accepted_duplicates_are_refused(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        _mock_async_client(
            monkeypatch, self._handler_for({self.V1: "accepted", self.V2: "accepted"})
        )

        with pytest.raises(ApplicationError) as excinfo:
            await env.run(find_proposal_slug, "mctl-agents", "404")
        assert excinfo.value.non_retryable

    async def test_merged_beside_accepted_is_refused(self, env, monkeypatch):
        """Reopened/continued-issue semantics are out of scope for this fix."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        _mock_async_client(
            monkeypatch, self._handler_for({self.V1: "merged", self.V2: "accepted"})
        )

        with pytest.raises(ApplicationError) as excinfo:
            await env.run(find_proposal_slug, "mctl-agents", "404")
        assert excinfo.value.non_retryable

    async def test_an_absent_status_file_keeps_the_proposal_live(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        _mock_async_client(monkeypatch, self._handler_for({self.V1: None, self.V2: "accepted"}))

        with pytest.raises(ApplicationError):
            await env.run(find_proposal_slug, "mctl-agents", "404")

    async def test_a_status_read_failure_raises_for_retry(self, env, monkeypatch):
        """A GitHub outage must not read as "unreadable status" and change
        which slug wins — it must retry instead."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self._LISTING:
                return httpx.Response(200, json=self._entries(self.V1, self.V2))
            return httpx.Response(500, text="boom")

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError, match="reading"):
            await env.run(find_proposal_slug, "mctl-agents", "404")

    async def test_a_transport_failure_names_the_status_url_not_the_listing(
        self, env, monkeypatch
    ):
        """The listing answered fine — the error must not blame it."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self._LISTING:
                return httpx.Response(200, json=self._entries(self.V1, self.V2))
            raise httpx.ConnectError("connection reset", request=request)

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError) as excinfo:
            await env.run(find_proposal_slug, "mctl-agents", "404")
        assert ".status.yaml failed" in str(excinfo.value)

    async def test_a_single_match_reads_no_status_file(self, env, monkeypatch):
        """The steady-state cost of a lookup is unchanged: one request."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        seen: list[str] = []
        _mock_async_client(monkeypatch, self._handler_for({self.V1: "rejected"}, seen))

        assert await env.run(find_proposal_slug, "mctl-agents", "404") == self.V1
        assert seen == [self._LISTING]


class TestReadProposalStatus:
    """mctlhq/mctl-agents#542: DevLoopWorkflow's context-only-resume branch
    reads a known slug's current status through this activity."""

    def _content_response(self, status_yaml: str) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": base64.b64encode(status_yaml.encode()).decode(),
            },
        )

    async def test_reads_the_status_field(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == (
                "/repos/mctlhq/mctl-gitops/contents/"
                "platform-gitops/agents-state/mctl-portal/proposals/"
                "issue-80-x/.status.yaml"
            )
            return self._content_response("status: accepted\n")

        _mock_async_client(monkeypatch, handler)
        status = await env.run(read_proposal_status, "mctl-portal", "issue-80-x")
        assert status == "accepted"

    async def test_missing_status_file_is_none_not_error(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": "Not Found"})

        _mock_async_client(monkeypatch, handler)
        assert await env.run(read_proposal_status, "mctl-portal", "issue-80-x") is None

    async def test_malformed_yaml_is_none_never_read_as_proposed(self, env, monkeypatch):
        """A hand-edited or half-written status file is missing evidence,
        never "definitely still proposed" — the caller (DevLoopWorkflow)
        must treat this the same as an absent file, not as license to end
        the loop OR to assume the ordinary path."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return self._content_response("{not: valid: yaml:")

        _mock_async_client(monkeypatch, handler)
        assert await env.run(read_proposal_status, "mctl-portal", "issue-80-x") is None

    async def test_server_error_raises_for_retry(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway")

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError):
            await env.run(read_proposal_status, "mctl-portal", "issue-80-x")

    async def test_no_token_raises_instead_of_unauthenticated_404(self, env, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        requests_made: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_made.append(str(request.url))
            return httpx.Response(404)

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError, match="no GitHub token available"):
            await env.run(read_proposal_status, "mctl-portal", "issue-80-x")
        assert requests_made == []


class TestFindHumanInputRequest:
    """T19 (mctlhq/mctl-agents#333): mirrors TestFindProposalSlug's cases —
    same token resolution, same retryable-vs-404 distinction — for a file
    read instead of a directory listing."""

    PATH = (
        "/repos/mctlhq/mctl-gitops/contents/platform-gitops/agents-state/"
        "mctl-web/proposals/issue-10-test/human-input/request.json"
    )

    @staticmethod
    def _file_payload(body: str) -> dict:
        import base64 as _b64

        return {"type": "file", "encoding": "base64", "content": _b64.b64encode(body.encode()).decode()}

    async def test_404_returns_none(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == self.PATH
            assert request.url.params["ref"] == "main"
            assert request.headers["authorization"] == "Bearer gh-test-token"
            return httpx.Response(404, json={"message": "Not Found"})

        _mock_async_client(monkeypatch, handler)
        assert await env.run(find_human_input_request, "mctl-web", "issue-10-test") is None

    async def test_file_content_is_decoded(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        body = '{"kind": "HumanInputRequest"}'

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=self._file_payload(body))

        _mock_async_client(monkeypatch, handler)
        result = await env.run(find_human_input_request, "mctl-web", "issue-10-test")
        assert result == body

    async def test_server_error_raises_for_retry(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway")

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(HumanInputListingError):
            await env.run(find_human_input_request, "mctl-web", "issue-10-test")

    async def test_empty_token_raises_instead_of_unauthenticated_404(self, env, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        requests_made: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_made.append(str(request.url))
            return httpx.Response(404)

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(HumanInputListingError, match="no GitHub token available"):
            await env.run(find_human_input_request, "mctl-web", "issue-10-test")
        assert requests_made == []

    async def test_unexpected_encoding_raises(self, env, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"type": "file", "encoding": "utf-8", "content": "hi"})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(HumanInputListingError, match="encoding"):
            await env.run(find_human_input_request, "mctl-web", "issue-10-test")

    async def test_oversized_file_fails_permanently_not_retryably(self, env, monkeypatch):
        """The contents API answers `encoding: "none"` for blobs over 1 MB.
        That is corruption by contract, and it must surface as a
        NON-retryable ApplicationError — the retryable listing error would
        re-run the identical read forever (claude P3 on #450)."""
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"type": "file", "encoding": "none", "content": ""})

        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ApplicationError) as excinfo:
            await env.run(find_human_input_request, "mctl-web", "issue-10-test")
        assert excinfo.value.type == "human_input_malformed"
        assert excinfo.value.non_retryable is True


class TestGetPRState:
    STATUS_PATH = (
        "/repos/mctlhq/mctl-gitops/contents/platform-gitops/agents-state/"
        "mctl-web/proposals/issue-10-test/.status.yaml"
    )

    @staticmethod
    def _status_payload(body: str) -> dict:
        import base64 as _b64

        return {"content": _b64.b64encode(body.encode()).decode()}

    def _handler(self, monkeypatch, *, status_yaml, pr_json=None, pr_status=200):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer gh-test-token"
            if request.url.path == self.STATUS_PATH:
                if status_yaml is None:
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(200, json=self._status_payload(status_yaml))
            if request.url.path == "/repos/mctlhq/mctl-web/pulls/99":
                return httpx.Response(pr_status, json=pr_json or {})
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)

    async def test_head_sha_is_parsed_from_the_github_payload(self, env, monkeypatch):
        """Calls the REAL activity.

        An earlier version of this test re-implemented the extraction
        expression and asserted on its own copy, so deleting `head_sha=` from
        pr_state.py left it green — a test of the test.

        A None here disables progress recording silently: the workflow compares
        a head it never learned against a value it never set and concludes
        nothing moved, so a PR whose head changes every hour looks idle.
        """
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_json={
                "state": "open",
                "merged": False,
                "html_url": "https://github.com/mctlhq/mctl-web/pull/99",
                "head": {"sha": "d" * 40},
            },
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.head_sha == "d" * 40

    async def test_head_sha_is_none_when_github_omits_it(self, env, monkeypatch):
        """An absent head is "unknown", not "unchanged" — and must not raise."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        for head in (None, "not-a-dict", {}):
            payload = {
                "state": "open",
                "merged": False,
                "html_url": "https://github.com/mctlhq/mctl-web/pull/99",
            }
            if head is not None:
                payload["head"] = head
            self._handler(
                monkeypatch,
                status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
                pr_json=payload,
            )
            state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
            assert state.head_sha is None, head

    async def test_open_pr(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="status: implemented\npr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_json={"state": "open", "merged": False, "html_url": "https://github.com/mctlhq/mctl-web/pull/99"},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is True
        assert (state.repo, state.number, state.state, state.merged) == ("mctlhq/mctl-web", 99, "OPEN", False)

    async def test_merged_pr_carries_merge_commit(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_json={"state": "closed", "merged": True, "merge_commit_sha": "cafe1234"},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.state == "MERGED"
        assert state.merged is True
        assert state.merge_commit == "cafe1234"

    async def test_closed_unmerged_pr(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_json={"state": "closed", "merged": False},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.state == "CLOSED"
        assert state.merged is False
        assert state.merge_commit is None

    async def test_missing_status_file_is_not_found(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(monkeypatch, status_yaml=None)
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False

    async def test_status_without_pr_field_is_not_found(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(monkeypatch, status_yaml="status: implemented\n")
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False

    async def test_vanished_pr_is_not_found_but_keeps_reference(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_status=404,
            pr_json={"message": "Not Found"},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False
        assert (state.repo, state.number) == ("mctlhq/mctl-web", 99)

    async def test_server_error_raises_for_retry(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state
        from orchestrator.temporal.activities.proposals import ProposalListingError

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_status=502,
            pr_json={"message": "bad gateway"},
        )
        with pytest.raises(ProposalListingError):
            await env.run(get_pr_state, "mctl-web", "issue-10-test")

    async def test_no_token_raises_instead_of_unauthenticated_404(self, env, monkeypatch):
        from orchestrator.temporal.activities.pr_state import get_pr_state
        from orchestrator.temporal.activities.proposals import ProposalListingError

        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        with pytest.raises(ProposalListingError, match="no GitHub token"):
            await env.run(get_pr_state, "mctl-web", "issue-10-test")

    async def test_api_style_pr_url_is_accepted(self, env, monkeypatch):
        """run_shepherd._parse_pr_url supports the API URL form too — a
        repaired .status.yaml carrying it must not read as 'no PR'."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://api.github.com/repos/mctlhq/mctl-web/pulls/99\n",
            pr_json={"state": "open", "merged": False},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is True
        assert (state.repo, state.number, state.state) == ("mctlhq/mctl-web", 99, "OPEN")

    async def test_pr_link_outside_proposal_repo_is_refused(self, env, monkeypatch):
        """A stale/hand-edited link to another repo's PR must not complete
        merge detection with an unrelated PR's state."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-api/pull/99\n",
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False
        assert state.repo == "mctlhq/mctl-api"
        assert state.number == 99

    async def test_repo_comparison_is_case_insensitive(self, env, monkeypatch):
        """GitHub URLs are case-insensitive — a mixed-case recorded link to
        the proposal's own repo must still be tracked."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self.STATUS_PATH:
                return httpx.Response(
                    200,
                    json=self._status_payload(
                        "pr: https://github.com/MCTLHQ/MCTL-Web/pull/99\n"
                    ),
                )
            if request.url.path == "/repos/MCTLHQ/MCTL-Web/pulls/99":
                return httpx.Response(200, json={"state": "open", "merged": False})
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is True
        assert state.state == "OPEN"

    async def test_proposal_status_is_parsed_alongside_a_found_pr(self, env, monkeypatch):
        """mctl-agents#516: the proposal's own `status:` field comes back on
        the SAME read that resolves the PR — no extra HTTP request."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="status: review-fixing\npr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_json={"state": "open", "merged": False},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is True
        assert state.proposal_status == "review-fixing"

    async def test_proposal_status_is_parsed_when_no_pr_field_exists(self, env, monkeypatch):
        """The `found=False` no-commits shape: no `pr:` field at all, but the
        status IS readable — this is what lets a needs-triage proposal with
        no PR link end the merge watch after PROPOSAL_TERMINAL_CONFIRM_POLLS
        consecutive polls instead of after the grace polls."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(monkeypatch, status_yaml="status: needs-triage\n")
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False
        assert state.proposal_status == "needs-triage"

    async def test_proposal_status_is_parsed_on_a_vanished_pr(self, env, monkeypatch):
        """found=False from a 404'd PR still carries the proposal's status —
        it was decoded from the same file read as the (now dead) pr: link."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="status: review-stuck\npr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_status=404,
            pr_json={"message": "Not Found"},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False
        assert state.proposal_status == "review-stuck"

    async def test_proposal_status_is_parsed_on_a_wrong_repo_refusal(self, env, monkeypatch):
        """The wrong-repo refusal also decoded the file — the status must
        not be dropped just because the PR link was refused."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="status: error\npr: https://github.com/mctlhq/mctl-api/pull/99\n",
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False
        assert state.proposal_status == "error"

    async def test_proposal_status_is_none_when_the_status_file_is_missing(self, env, monkeypatch):
        """None means "could not be read" — a 404'd file, never "live"."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(monkeypatch, status_yaml=None)
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is False
        assert state.proposal_status is None

    async def test_proposal_status_is_none_when_the_status_field_is_absent(self, env, monkeypatch):
        """A decoded file with no `status:` line at all — still None, not a
        crash, and distinct from "the file itself could not be read"."""
        from orchestrator.temporal.activities.pr_state import get_pr_state

        self._handler(
            monkeypatch,
            status_yaml="pr: https://github.com/mctlhq/mctl-web/pull/99\n",
            pr_json={"state": "open", "merged": False},
        )
        state = await env.run(get_pr_state, "mctl-web", "issue-10-test")
        assert state.found is True
        assert state.proposal_status is None

    async def test_directory_contents_payload_raises_listing_error(self, env, monkeypatch):
        """The contents API returns a JSON list for a directory — that must
        surface as a retryable ProposalListingError, not an AttributeError."""
        from orchestrator.temporal.activities.pr_state import get_pr_state
        from orchestrator.temporal.activities.proposals import ProposalListingError

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"name": "x", "type": "file"}])

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError, match="payload type"):
            await env.run(get_pr_state, "mctl-web", "issue-10-test")

    async def test_malformed_pulls_json_raises_listing_error(self, env, monkeypatch):
        """A 200 with a non-JSON pulls body (broken proxy) must stay a
        retryable read error, not an unhandled ValueError."""
        from orchestrator.temporal.activities.pr_state import get_pr_state
        from orchestrator.temporal.activities.proposals import ProposalListingError

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self.STATUS_PATH:
                return httpx.Response(
                    200,
                    json=self._status_payload(
                        "pr: https://github.com/mctlhq/mctl-web/pull/99\n"
                    ),
                )
            return httpx.Response(200, text="<html>gateway</html>")

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)
        with pytest.raises(ProposalListingError, match="non-JSON"):
            await env.run(get_pr_state, "mctl-web", "issue-10-test")


class TestResolveDeployTarget:
    """#215: repo → (team, app), the mapping that exists only as dispatch args."""

    PATH = "/repos/mctlhq/mctl-agents/contents/.github/workflows/release-please.yml"

    @staticmethod
    def _contents(body: str) -> dict:
        import base64 as _b64

        return {"content": _b64.b64encode(body.encode()).decode()}

    def _handler(self, monkeypatch, *, body: str | None):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self.PATH:
                if body is None:
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(200, json=self._contents(body))
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)

    async def test_values_path_wins_over_component_name(self, env, monkeypatch):
        """The real mctl-agents case, and the whole reason this is not trivial.

        component_name is `mctl-agents`, but the deployed ArgoCD app is
        `admins-mctl-agents-worker`; asking mctl-api for admins/mctl-agents
        returns "application not found".
        """
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            body=(
                "            -f team_name=admins \\\n"
                "            -f component_name=mctl-agents \\\n"
                '            -f values_glob="platform-gitops/argo-workflows/cluster-templates/cwft-*.yaml" \\\n'
                '            -f values_path="platform-gitops/services/admins/mctl-agents-worker/values.yaml"\n'
            ),
        )
        target = await env.run(resolve_deploy_target, "mctlhq/mctl-agents")
        assert target is not None
        assert (target.team, target.app) == ("admins", "mctl-agents-worker")

    async def test_falls_back_to_component_when_values_path_is_not_a_service(
        self, env, monkeypatch
    ):
        """mctl-api bumps a bootstrap template, which names no service dir."""
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            body=(
                "            -f team_name=admins \\\n"
                "            -f component_name=mctl-api \\\n"
                '            -f values_path="platform-gitops/bootstrap/templates/mctl-platform/mctl-api.yaml"\n'
            ),
        )
        target = await env.run(resolve_deploy_target, "mctlhq/mctl-agents")
        assert target is not None
        assert (target.team, target.app) == ("admins", "mctl-api")

    async def test_no_dispatch_args_means_no_target(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(monkeypatch, body="name: release-please\non: push\n")
        assert await env.run(resolve_deploy_target, "mctlhq/mctl-agents") is None

    async def test_missing_workflow_file_means_no_target(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(monkeypatch, body=None)
        assert await env.run(resolve_deploy_target, "mctlhq/mctl-agents") is None


class TestGetReleaseAfter:
    PATH = "/repos/mctlhq/mctl-web/releases"

    def _handler(self, monkeypatch, payload):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self.PATH:
                return httpx.Response(200, json=payload)
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)

    async def test_picks_the_newest_release_after_the_merge(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import get_release_after

        self._handler(
            monkeypatch,
            [
                {"tag_name": "1.0.0", "published_at": "2026-08-29T10:00:00Z"},
                {"tag_name": "1.2.0", "published_at": "2026-08-30T12:00:00Z"},
                {"tag_name": "1.1.0", "published_at": "2026-08-30T09:00:00Z"},
            ],
        )
        release = await env.run(get_release_after, "mctlhq/mctl-web", "2026-08-30T08:00:00Z")
        assert release is not None and release.tag == "1.2.0"

    async def test_a_release_older_than_the_merge_is_not_ours(self, env, monkeypatch):
        """Otherwise every merge would 'observe' the previous release."""
        from orchestrator.temporal.activities.deploy_state import get_release_after

        self._handler(
            monkeypatch, [{"tag_name": "1.0.0", "published_at": "2026-08-29T10:00:00Z"}]
        )
        assert await env.run(get_release_after, "mctlhq/mctl-web", "2026-08-30T08:00:00Z") is None

    async def test_drafts_are_ignored(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import get_release_after

        self._handler(
            monkeypatch,
            [{"tag_name": "1.3.0", "published_at": "2026-08-30T12:00:00Z", "draft": True}],
        )
        assert await env.run(get_release_after, "mctlhq/mctl-web", "2026-08-30T08:00:00Z") is None


class TestGetDeployStatus:
    def _handler(self, monkeypatch, payload, status=200):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/status/admins/mctl-web":
                return httpx.Response(status, json=payload)
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("MCTL_TOKEN", "mctl-test-token")
        _mock_async_client(monkeypatch, handler)

    async def test_reads_tag_health_and_sync(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import get_deploy_status

        self._handler(
            monkeypatch,
            {
                "argocd": {"health": "Healthy", "syncStatus": "Synced"},
                "service": {"imageTag": "7.4.0"},
            },
        )
        status = await env.run(get_deploy_status, "admins", "mctl-web")
        assert (status.found, status.image_tag, status.health, status.sync_status) == (
            True,
            "7.4.0",
            "Healthy",
            "Synced",
        )

    async def test_platform_app_without_a_service_record_has_no_tag(self, env, monkeypatch):
        """mctl-api answers argocd-only for its own platform application."""
        from orchestrator.temporal.activities.deploy_state import get_deploy_status

        self._handler(
            monkeypatch,
            {"argocd": {"health": "Healthy", "syncStatus": "Synced"}, "service": None},
        )
        status = await env.run(get_deploy_status, "admins", "mctl-web")
        assert status.found is True and status.image_tag is None

    async def test_missing_application_is_not_found(self, env, monkeypatch):
        """mctl-api answers 200 with argocd:null and a note, not a 404."""
        from orchestrator.temporal.activities.deploy_state import get_deploy_status

        self._handler(
            monkeypatch, {"argocd": None, "note": "ArgoCD application not found", "service": None}
        )
        status = await env.run(get_deploy_status, "admins", "mctl-web")
        assert status.found is False

    async def test_a_non_string_updated_at_is_dropped_at_the_boundary(self, env, monkeypatch):
        """agy P1 (#236): an int epoch must never enter the dataclass.

        This is where that gets decided. Downstream, `_at_or_after` would
        call `.replace()` on it and raise AttributeError inside the
        workflow loop — Temporal retries that forever on identical input,
        wedging the state machine. It cannot get that far twice over:
        Temporal's own converter refuses to decode a non-str into this
        `str | None` field, and the activity drops it here first. Assert
        the drop, so tightening this parse is never mistaken for dead code.
        """
        from orchestrator.temporal.activities.deploy_state import get_deploy_status

        self._handler(
            monkeypatch,
            {
                "argocd": {
                    "health": "Healthy",
                    "syncStatus": "Synced",
                    "updatedAt": 1756512000,  # epoch, not ISO-8601
                },
                "service": {"imageTag": "7.4.0"},
            },
        )
        status = await env.run(get_deploy_status, "admins", "mctl-web")
        assert status.updated_at is None


class TestDeployTargetPathSafety:
    """agy P1 on #235: the target ends up in an mctl-api URL path.

    release-please.yml is editable by any merged PR, so a crafted
    team/component would otherwise normalise into an authenticated GET
    against an arbitrary internal endpoint — whose body this module quotes
    back in its exception messages.
    """

    PATH = "/repos/mctlhq/evil/contents/.github/workflows/release-please.yml"

    def _handler(self, monkeypatch, body: str):
        import base64 as _b64

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == self.PATH:
                return httpx.Response(
                    200, json={"content": _b64.b64encode(body.encode()).decode()}
                )
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
        _mock_async_client(monkeypatch, handler)

    async def test_traversal_in_dispatch_args_is_refused(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            "            -f team_name=.. \\\n            -f component_name=admin/secrets\n",
        )
        assert await env.run(resolve_deploy_target, "mctlhq/evil") is None

    async def test_traversal_in_values_path_is_refused(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            '            -f values_path="platform-gitops/services/../admin/values.yaml"\n',
        )
        assert await env.run(resolve_deploy_target, "mctlhq/evil") is None

    async def test_ordinary_names_still_resolve(self, env, monkeypatch):
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            "            -f team_name=admins \\\n            -f component_name=mctl-api\n",
        )
        target = await env.run(resolve_deploy_target, "mctlhq/evil")
        assert target is not None and (target.team, target.app) == ("admins", "mctl-api")

    async def test_dotted_names_are_allowed(self, env, monkeypatch):
        """ArgoCD app names are DNS subdomains and may contain dots (agy P2)."""
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            "            -f team_name=admins \\\n            -f component_name=api.mctl.ai\n",
        )
        target = await env.run(resolve_deploy_target, "mctlhq/evil")
        assert target is not None and target.app == "api.mctl.ai"

    async def test_a_leading_dot_is_still_refused(self, env, monkeypatch):
        """Allowing interior dots must not let ".." back in."""
        from orchestrator.temporal.activities.deploy_state import resolve_deploy_target

        self._handler(
            monkeypatch,
            "            -f team_name=admins \\\n            -f component_name=..evil\n",
        )
        assert await env.run(resolve_deploy_target, "mctlhq/evil") is None

class TestListServiceIncidents:
    """#216: scoped incident query — service + window, nothing stronger."""

    def _handler(self, monkeypatch, payload, status=200, capture=None):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/incidents":
                if capture is not None:
                    capture.update(dict(request.url.params))
                return httpx.Response(status, json=payload)
            raise AssertionError(f"unexpected request: {request.url}")

        monkeypatch.setenv("MCTL_TOKEN", "mctl-test-token")
        _mock_async_client(monkeypatch, handler)

    async def test_scopes_the_query_to_service_and_window(self, env, monkeypatch):
        from orchestrator.temporal.activities.incidents import list_service_incidents

        params: dict = {}
        self._handler(monkeypatch, {"items": [], "count": 0}, capture=params)
        await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert params["service"] == "mctl-web"
        assert params["since"] == "2026-08-30T00:00:00Z"

    async def test_maps_incident_fields(self, env, monkeypatch):
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(
            monkeypatch,
            {
                "items": [
                    {
                        "id": "alert-7",
                        "title": "pods crashlooping",
                        "severity": "critical",
                        "status": "firing",
                        "started_at": "2026-08-30T00:05:00Z",
                    }
                ],
                "count": 1,
            },
        )
        result = await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert len(result.incidents) == 1
        assert result.incidents[0].id == "alert-7"
        assert result.incidents[0].severity == "critical"

    async def test_falls_back_to_fingerprint_when_there_is_no_id(self, env, monkeypatch):
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(
            monkeypatch, {"items": [{"fingerprint": "fp-1", "title": "x"}], "count": 1}
        )
        result = await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert [i.id for i in result.incidents] == ["fp-1"]

    async def test_unexpected_items_shape_is_an_error_not_a_clean_window(
        self, env, monkeypatch
    ):
        """Reporting "no incidents" for a changed payload would be a lie."""
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(monkeypatch, {"items": {"unexpected": True}})
        with pytest.raises(Exception, match="incidents items"):
            await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")

    async def test_non_string_id_falls_through_to_fingerprint(self, env, monkeypatch):
        """An int id must not shadow a usable fingerprint (claude P3 on #236)."""
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(
            monkeypatch,
            {"items": [{"id": 12345, "fingerprint": "fp-2", "title": "x"}], "count": 1},
        )
        result = await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert [i.id for i in result.incidents] == ["fp-2"]

    async def test_truncation_is_reported(self, env, monkeypatch):
        """A storm exceeding the cap must not read like a quiet window."""
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(
            monkeypatch,
            {"items": [{"id": "alert-1", "title": "x"}], "count": 400},
        )
        result = await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert result.truncated is True

    async def test_not_truncated_when_count_matches(self, env, monkeypatch):
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(monkeypatch, {"items": [{"id": "alert-1", "title": "x"}], "count": 1})
        result = await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert result.truncated is False

    async def test_a_numeric_id_is_kept_not_dropped(self, env, monkeypatch):
        """Dropping an alert because its id was an int would report a clean
        window while it was firing — the one lie this stage must not tell."""
        from orchestrator.temporal.activities.incidents import list_service_incidents

        self._handler(monkeypatch, {"items": [{"id": 4242, "title": "x"}], "count": 1})
        result = await env.run(list_service_incidents, "mctl-web", "2026-08-30T00:00:00Z")
        assert [i.id for i in result.incidents] == ["4242"]


class TestReconcileReadsGitHub:
    """The reconcile sweep with no state_dir_path (#270).

    Until this landed, both activities resolved their default to
    /workdir/mctl-gitops/... — a path the worker never has — took the
    `not is_dir()` branch and returned empty on every tick since
    2026-08-06. These tests pin the GitHub-backed path that replaced it,
    and the refusal to report an empty sweep as a clean one.
    """

    STATUS_SHA = "sha-implemented"

    @pytest.fixture(autouse=True)
    def _reset_stale_directive_cursor(self):
        """`discovery._stale_directive_cursor` is process-lifetime module
        state (see its own comment) — left dirty by one test it silently
        changes which window a LATER test's rotation sees, an ordering
        dependency the sibling `_bot_identity_checked` global already avoids
        via its own autouse fixture (tests/test_run_issue_directive_poller.py)
        (claude P3 on #421)."""
        from orchestrator.temporal.activities import discovery as discovery_mod

        discovery_mod._stale_directive_cursor = 0
        yield
        discovery_mod._stale_directive_cursor = 0

    def _tree(self, paths, truncated=False):
        return {
            "truncated": truncated,
            "tree": [
                {"type": "blob", "path": p, "sha": s} for p, s in paths
            ],
        }

    def _handler(self, monkeypatch, *, tree, blobs, pulls, seen=None):
        import base64 as _b64

        def handler(request):
            url = str(request.url)
            if "/git/trees/" in url:
                return httpx.Response(200, json=tree)
            if "/git/blobs/" in url:
                sha = url.rsplit("/", 1)[-1]
                if seen is not None:
                    seen.append(sha)
                body = blobs[sha]
                return httpx.Response(
                    200, json={"content": _b64.b64encode(body.encode()).decode()}
                )
            if "/pulls/" in url:
                key = url.split("/repos/")[1]
                if key not in pulls:
                    return httpx.Response(404, json={})
                return httpx.Response(200, json=pulls[key])
            raise AssertionError(f"unexpected request {url}")

        _mock_async_client(monkeypatch, handler)
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

    def _clear_cache(self):
        from orchestrator.temporal.activities import gitops_state

        gitops_state._blob_cache.clear()

    async def test_a_merged_pr_is_projected_onto_an_implemented_proposal(
        self, env, monkeypatch
    ):
        """The drift #270 found in production: eight proposals sat at
        `implemented` while their PR was long merged."""
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-turnstile/.status.yaml", self.STATUS_SHA)]
            ),
            blobs={
                self.STATUS_SHA: (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
            },
            pulls={"mctlhq/mctl-web/pulls/76": {"merged": True, "state": "closed"}},
        )

        result = await env.run(discover_and_project, "")

        assert result.total_inspected == 1
        assert [p.projected_status for p in result.projections] == ["merged"]
        assert result.projections[0].service == "mctl-web"
        assert result.projections[0].current_status == "implemented"

    @pytest.mark.parametrize(
        "status",
        ["review-stuck", "accepted", "in-progress", "error", "needs-triage", "rejected"],
    )
    async def test_a_merged_pr_is_projected_from_every_reconcile_status(
        self, env, monkeypatch, status
    ):
        """mctl-gitops#2993: a `review-stuck` proposal whose PR a human
        merged was never projected, so the apply step never ran and the
        status stayed stuck. Every reconcile input status must project."""
        from orchestrator.run_shepherd import RECONCILE_INPUT_STATUSES
        from orchestrator.temporal.activities.discovery import discover_and_project

        assert status in RECONCILE_INPUT_STATUSES
        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-gitops/proposals/issue-2993-runners/.status.yaml", "sha-stuck")]
            ),
            blobs={
                "sha-stuck": (
                    f"status: {status}\n"
                    "pr: https://github.com/mctlhq/mctl-gitops/pull/2995\n"
                )
            },
            pulls={"mctlhq/mctl-gitops/pulls/2995": {"merged": True, "state": "closed"}},
        )

        result = await env.run(discover_and_project, "")

        assert [p.projected_status for p in result.projections] == ["merged"]
        assert result.projections[0].current_status == status

    async def test_a_merged_pr_on_a_merged_proposal_projects_nothing(
        self, env, monkeypatch
    ):
        """Already converged: no projection, so no apply submit."""
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-gitops/proposals/issue-2993-runners/.status.yaml", "sha-done")]
            ),
            blobs={
                "sha-done": (
                    "status: merged\n"
                    "pr: https://github.com/mctlhq/mctl-gitops/pull/2995\n"
                )
            },
            pulls={"mctlhq/mctl-gitops/pulls/2995": {"merged": True, "state": "closed"}},
        )

        result = await env.run(discover_and_project, "")

        assert result.projections == []

    async def test_a_pr_closed_unmerged_projects_rejected(self, env, monkeypatch):
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-academy/proposals/issue-14-smoke/.status.yaml", "sha-closed")]
            ),
            blobs={
                "sha-closed": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-academy/pull/23\n"
                )
            },
            pulls={"mctlhq/mctl-academy/pulls/23": {"merged": False, "state": "closed"}},
        )

        result = await env.run(discover_and_project, "")

        assert [p.projected_status for p in result.projections] == ["rejected"]

    async def test_an_open_pr_projects_nothing(self, env, monkeypatch):
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-open")]
            ),
            blobs={
                "sha-open": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
            },
            pulls={"mctlhq/mctl-web/pulls/76": {"merged": False, "state": "open"}},
        )

        result = await env.run(discover_and_project, "")

        assert result.total_inspected == 1
        assert result.projections == []

    async def test_a_truncated_tree_is_refused_not_reported_clean(self, env, monkeypatch):
        """A partial sweep reported as complete is the failure mode this
        whole change exists to remove."""
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-x/.status.yaml", "sha-x")], truncated=True
            ),
            blobs={"sha-x": "status: implemented\n"},
            pulls={},
        )

        with pytest.raises(Exception) as excinfo:
            await env.run(discover_and_project, "")
        assert "truncated" in str(excinfo.value).lower()

    async def test_a_missing_token_refuses_instead_of_sweeping_empty(
        self, env, monkeypatch
    ):
        """Unauthenticated reads of a private repo 404, which would look
        exactly like 'no proposals anywhere'."""
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        with pytest.raises(Exception) as excinfo:
            await env.run(discover_and_project, "")
        assert "token" in str(excinfo.value).lower()

    async def test_blob_contents_are_cached_by_sha_across_sweeps(self, env, monkeypatch):
        """A .status.yaml cannot change without its blob SHA changing, so a
        steady-state tick must not re-read all 200+ proposals."""
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        seen: list[str] = []
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-stable")]
            ),
            blobs={
                "sha-stable": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
            },
            pulls={"mctlhq/mctl-web/pulls/76": {"merged": False, "state": "open"}},
            seen=seen,
        )

        await env.run(discover_and_project, "")
        await env.run(discover_and_project, "")

        assert seen == ["sha-stable"], "the second sweep re-read an unchanged blob"

    async def test_a_pr_in_another_repo_is_not_tracked(self, env, monkeypatch):
        """A stale or hand-edited pr: must not complete a proposal with an
        unrelated repository's PR."""
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-foreign")]
            ),
            blobs={
                "sha-foreign": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-telegram/pull/415\n"
                )
            },
            pulls={"mctlhq/mctl-telegram/pulls/415": {"merged": True, "state": "closed"}},
        )

        result = await env.run(discover_and_project, "")

        assert result.projections == []

    async def test_one_unreadable_status_file_does_not_blind_the_sweep(
        self, env, monkeypatch
    ):
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [
                    ("mctl-web/proposals/issue-1-bad/.status.yaml", "sha-bad"),
                    ("mctl-web/proposals/issue-66-good/.status.yaml", "sha-good"),
                ]
            ),
            blobs={
                "sha-bad": "status: [unclosed\n",
                "sha-good": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                ),
            },
            pulls={"mctlhq/mctl-web/pulls/76": {"merged": True, "state": "closed"}},
        )

        result = await env.run(discover_and_project, "")

        assert [p.slug for p in result.projections] == ["issue-66-good"]

    async def test_orphans_are_detected_from_github_too(self, env, monkeypatch):
        """detect_orphans returned empty SILENTLY — no warning at all — so
        nothing in the logs distinguished 'no orphans' from 'never ran'."""
        from orchestrator.temporal.activities.orphans import detect_orphans

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-orphan")]
            ),
            blobs={
                "sha-orphan": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
            },
            pulls={"mctlhq/mctl-web/pulls/76": {"merged": False, "state": "open"}},
        )

        orphaned = await env.run(detect_orphans, "", [])
        assert [o.slug for o in orphaned.orphans] == ["issue-66-turnstile"]
        assert orphaned.total_actionable == 1

        self._clear_cache()
        adopted = await env.run(detect_orphans, "", ["dev-loop-mctlhq-mctl-web-66"])
        assert adopted.orphans == []

    # mctl-agents#413: the never-started signal on the GitHub path.
    NS_AUTHORIZED_OLD = (
        "status: accepted\n"
        "approval:\n  approved_by: mashkovd\n  approval_ref: aar_0123abcd\n  approved_at: '2026-10-01T10:00:00Z'\n"
    )
    NS_LEGACY = "status: accepted\n"

    def _never_started_tree(self, monkeypatch):
        self._handler(
            monkeypatch,
            tree=self._tree(
                [
                    ("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-orphan"),
                    ("mctl-agents/proposals/issue-5-never-started/.status.yaml", "sha-ns"),
                    ("mctl-agents/proposals/issue-6-legacy/.status.yaml", "sha-legacy"),
                ]
            ),
            blobs={
                "sha-orphan": (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                ),
                "sha-ns": self.NS_AUTHORIZED_OLD,
                "sha-legacy": self.NS_LEGACY,
            },
            pulls={"mctlhq/mctl-web/pulls/76": {"merged": False, "state": "open"}},
        )

    async def test_never_started_is_reported_beside_the_orphan(self, env, monkeypatch, caplog):
        """T7: both signals come back, in separate fields, with distinct
        reasons; the PR orphan is reported exactly as before."""
        import logging

        from orchestrator.temporal.activities.orphans import (
            NEVER_STARTED_REASON,
            detect_orphans,
        )

        self._clear_cache()
        self._never_started_tree(monkeypatch)
        with caplog.at_level(logging.INFO):
            result = await env.run(detect_orphans, "", [])

        assert [o.slug for o in result.orphans] == ["issue-66-turnstile"]
        assert [s.slug for s in result.never_started] == ["issue-5-never-started"]
        assert result.never_started[0].reason == NEVER_STARTED_REASON
        assert result.orphans[0].reason != NEVER_STARTED_REASON
        assert result.never_started_unauthorized == 1
        # Task 6: one WARNING per signal, one INFO summary with the counts.
        warnings = [r for r in caplog.records if r.getMessage().startswith("NEVER_STARTED ")]
        assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
        assert "slug=issue-5-never-started" in warnings[0].getMessage()
        summary = [r for r in caplog.records if r.getMessage().startswith("detect_orphans:")]
        assert len(summary) == 1
        assert "never_started=1 never_started_unauthorized=1" in summary[0].getMessage()

    async def test_never_started_needs_a_known_active_set(self, env, monkeypatch):
        """T8: None is "visibility unknown", [] is "nothing running"."""
        from orchestrator.temporal.activities.orphans import detect_orphans

        self._clear_cache()
        self._never_started_tree(monkeypatch)
        unknown = await env.run(detect_orphans, "", None)
        assert unknown.never_started == []
        assert unknown.never_started_unauthorized == 0

        self._clear_cache()
        live = await env.run(detect_orphans, "", ["dev-loop-mctlhq-mctl-agents-5"])
        assert live.never_started == []

    async def test_local_and_github_paths_agree(self, env, monkeypatch, tmp_path):
        """T9: the same proposals give the same never-started answer on both
        paths, because both parse the file with _parse_status_yaml."""
        from orchestrator.temporal.activities import orphans

        self._clear_cache()
        self._never_started_tree(monkeypatch)
        remote = await env.run(orphans.detect_orphans, "", [])

        for service, slug, body in [
            ("mctl-agents", "issue-5-never-started", self.NS_AUTHORIZED_OLD),
            ("mctl-agents", "issue-6-legacy", self.NS_LEGACY),
        ]:
            d = tmp_path / service / "proposals" / slug
            d.mkdir(parents=True)
            (d / ".status.yaml").write_text(body)
        monkeypatch.setattr(orphans, "find_pr_for_proposal", lambda *a, **k: None)
        local = await env.run(orphans.detect_orphans, str(tmp_path), [])

        def key(r):
            return [(s.service, s.slug, s.status, s.approved_at) for s in r.never_started]

        assert key(local) == key(remote) != []
        assert local.never_started_unauthorized == remote.never_started_unauthorized == 1

        # T8 on the local path, through the activity itself: detect_orphans
        # must hand None (not an empty set) down to _sync_detect_orphans.
        unknown = await env.run(orphans.detect_orphans, str(tmp_path), None)
        assert unknown.never_started == []

    async def test_a_named_state_dir_that_is_missing_raises(self, env, tmp_path):
        """The old default silently swallowed exactly this."""
        from orchestrator.temporal.activities.orphans import detect_orphans

        with pytest.raises(Exception) as excinfo:
            await env.run(detect_orphans, str(tmp_path / "nope"), [])
        assert "does not exist" in str(excinfo.value)

    async def test_a_failed_read_lets_its_siblings_finish_first(self, env, monkeypatch):
        """gather must not strand in-flight reads on the first failure.

        Plain gather raises immediately without cancelling siblings, so the
        enclosing `async with httpx.AsyncClient` closed the pool under reads
        that were still running — each then failed into nobody's hands
        (claude P3 + agy P2 on #271). Here the second blob 500s; the first
        must still have completed against a live client.
        """
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        finished: list[str] = []

        # The slow read is the point: it must still be in flight when the
        # fast one fails. Without the wait both reads complete before the
        # exception propagates and a broken gather looks identical to a
        # fixed one — this test passed against plain gather until the
        # delay was added.
        async def handler(request):
            url = str(request.url)
            if "/git/trees/" in url:
                return httpx.Response(
                    200,
                    json=self._tree(
                        [
                            ("mctl-web/proposals/issue-1-a/.status.yaml", "sha-a"),
                            ("mctl-web/proposals/issue-2-b/.status.yaml", "sha-boom"),
                        ]
                    ),
                )
            if url.endswith("sha-boom"):
                return httpx.Response(500, text="boom")
            if "/git/blobs/" in url:
                await asyncio.sleep(0.1)
                finished.append(url.rsplit("/", 1)[-1])
                import base64 as _b64

                body = "status: implemented\n"
                return httpx.Response(
                    200, json={"content": _b64.b64encode(body.encode()).decode()}
                )
            raise AssertionError(f"unexpected request {url}")

        _mock_async_client(monkeypatch, handler)
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        with pytest.raises(Exception) as excinfo:
            await env.run(discover_and_project, "")

        # The failure surfaces with its own type, so Temporal still retries…
        assert "500" in str(excinfo.value)
        # …and the sibling read completed rather than being stranded.
        assert finished == ["sha-a"]

    async def test_a_rate_limited_pr_read_raises_instead_of_reading_clean(
        self, env, monkeypatch
    ):
        """A 403 from the pulls API is not 'this PR is still open'.

        Swallowing it would silently drop the proposal from the sweep —
        the same shape of false-clean this whole change removes.
        """
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()

        def handler(request):
            url = str(request.url)
            if "/git/trees/" in url:
                return httpx.Response(
                    200,
                    json=self._tree(
                        [("mctl-web/proposals/issue-66-x/.status.yaml", "sha-rl")]
                    ),
                )
            if "/git/blobs/" in url:
                import base64 as _b64

                body = (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
                return httpx.Response(
                    200, json={"content": _b64.b64encode(body.encode()).decode()}
                )
            if "/pulls/" in url:
                return httpx.Response(403, text="API rate limit exceeded")
            raise AssertionError(f"unexpected request {url}")

        _mock_async_client(monkeypatch, handler)
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        with pytest.raises(Exception) as excinfo:
            await env.run(discover_and_project, "")
        assert "403" in str(excinfo.value)

    async def test_one_undecodable_blob_does_not_fail_the_whole_sweep(
        self, env, monkeypatch
    ):
        """A corrupt blob is one proposal's defect, not the sweep's.

        _read_blob wrapped the decode failure in ProposalListingError, which
        the per-file skip does not catch — so a single unreadable
        .status.yaml failed the whole tick, and kept failing it every 15
        minutes, since the retry re-reads the same bad blob (agy P2).
        """
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()

        def handler(request):
            url = str(request.url)
            if "/git/trees/" in url:
                return httpx.Response(
                    200,
                    json=self._tree(
                        [
                            ("mctl-web/proposals/issue-1-corrupt/.status.yaml", "sha-corrupt"),
                            ("mctl-web/proposals/issue-66-good/.status.yaml", "sha-ok"),
                        ]
                    ),
                )
            if url.endswith("sha-corrupt"):
                # Not valid base64: one character more than a multiple of 4.
                return httpx.Response(200, json={"content": "abcde"})
            if "/git/blobs/" in url:
                import base64 as _b64

                body = (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
                return httpx.Response(
                    200, json={"content": _b64.b64encode(body.encode()).decode()}
                )
            if "/pulls/" in url:
                return httpx.Response(200, json={"merged": True, "state": "closed"})
            raise AssertionError(f"unexpected request {url}")

        _mock_async_client(monkeypatch, handler)
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        result = await env.run(discover_and_project, "")

        assert [p.slug for p in result.projections] == ["issue-66-good"]
        assert result.total_inspected == 1

    async def test_a_malformed_pr_payload_is_retryable_not_a_bare_valueerror(
        self, env, monkeypatch
    ):
        """A 200 with a broken body is transport noise, not a verdict.

        Left bare, the ValueError would read like the per-file skip signal
        list_proposal_refs uses for a corrupt status file (agy P3).
        """
        from orchestrator.temporal.activities.discovery import discover_and_project
        from orchestrator.temporal.activities.proposals import ProposalListingError

        self._clear_cache()

        def handler(request):
            url = str(request.url)
            if "/git/trees/" in url:
                return httpx.Response(
                    200,
                    json=self._tree(
                        [("mctl-web/proposals/issue-66-x/.status.yaml", "sha-j")]
                    ),
                )
            if "/git/blobs/" in url:
                import base64 as _b64

                body = (
                    "status: implemented\n"
                    "pr: https://github.com/mctlhq/mctl-web/pull/76\n"
                )
                return httpx.Response(
                    200, json={"content": _b64.b64encode(body.encode()).decode()}
                )
            if "/pulls/" in url:
                return httpx.Response(200, text="<html>gateway hiccup</html>")
            raise AssertionError(f"unexpected request {url}")

        _mock_async_client(monkeypatch, handler)
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token")
        monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)

        with pytest.raises(ProposalListingError):
            await env.run(discover_and_project, "")

    async def test_updated_at_is_extracted_from_the_status_blob(self, env, monkeypatch):
        """mctlhq/mctl-agents#417: a field extraction from the blob already
        being read, not a second fetch."""
        from orchestrator.temporal.activities.gitops_state import list_proposal_refs

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-updated-at")]
            ),
            blobs={
                "sha-updated-at": (
                    "status: implemented\n"
                    "updated_at: '2026-09-19T10:00:00Z'\n"
                )
            },
            pulls={},
        )

        refs = await env.run(list_proposal_refs)
        assert [r.updated_at for r in refs] == ["2026-09-19T10:00:00Z"]

    async def test_a_status_file_missing_updated_at_yields_none(self, env, monkeypatch):
        from orchestrator.temporal.activities.gitops_state import list_proposal_refs

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree([("mctl-web/proposals/issue-66-turnstile/.status.yaml", "sha-old")]),
            blobs={"sha-old": "status: implemented\n"},
            pulls={},
        )

        refs = await env.run(list_proposal_refs)
        assert refs[0].updated_at is None

    async def test_a_newer_unacked_directive_is_reported_stale(self, env, monkeypatch):
        """The condition mctlhq/mctl-agents#417's reconcile report exists
        for: run_issue_directive_poller's own scan missed it (broken, down,
        or capped-out), and reconcile is the belt-and-braces that notices."""
        from orchestrator.directives import RawComment
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-9-fix/.status.yaml", "sha-proposed")]
            ),
            blobs={
                "sha-proposed": (
                    "status: proposed\n"
                    "updated_at: '2026-09-19T10:00:00Z'\n"
                )
            },
            pulls={},
        )
        monkeypatch.setattr(
            discovery_mod,
            "read_issue_comments",
            lambda issue_url: [
                RawComment(
                    id="c1", author="octocat", created_at="2026-09-19T12:00:00Z",
                    body="@MCTL reinvestigate", author_association="OWNER",
                )
            ],
        )

        result = await env.run(discover_and_project, "")

        assert [d.comment_id for d in result.stale_directives] == ["c1"]
        assert result.stale_directives[0].service == "mctl-web"
        assert result.stale_directives[0].slug == "issue-9-fix"
        # "proposed" is excluded from RECONCILE_INPUT_STATUSES — the
        # projection sweep never looks at it — but the directive-staleness
        # check must, since it is exactly the status a reinvestigate
        # directive acts on.
        assert result.total_inspected == 0

    async def test_an_acked_directive_is_not_reported_stale(self, env, monkeypatch):
        from orchestrator.directives import RawComment, ack_trailer
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-9-fix/.status.yaml", "sha-proposed-acked")]
            ),
            blobs={
                "sha-proposed-acked": (
                    "status: proposed\n"
                    "updated_at: '2026-09-19T10:00:00Z'\n"
                )
            },
            pulls={},
        )
        monkeypatch.setattr(
            discovery_mod,
            "read_issue_comments",
            lambda issue_url: [
                RawComment(
                    id="c1", author="octocat", created_at="2026-09-19T12:00:00Z",
                    body="@MCTL reinvestigate", author_association="OWNER",
                ),
                RawComment(
                    id="ack1", author="mctl-agents[bot]", created_at="2026-09-19T12:05:00Z",
                    body=f"done\n\n{ack_trailer('c1')}", author_association="NONE",
                ),
            ],
        )

        result = await env.run(discover_and_project, "")

        assert result.stale_directives == []

    async def test_two_sibling_refs_sharing_an_issue_report_the_stale_directive_once(
        self, env, monkeypatch
    ):
        """Two proposal directories resolving to the same GitHub issue (a
        re-intake that left its old slug's directory behind) must not
        report the same unanswered directive comment twice — once per
        sibling ref — nor fetch that issue's comments twice (claude P3 on
        #421, on top of the earlier agy P3 that only deduped the `gh`
        call)."""
        from orchestrator.directives import RawComment
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [
                    ("mctl-web/proposals/issue-9-fix/.status.yaml", "sha-live"),
                    ("mctl-web/proposals/issue-9-fix-old/.status.yaml", "sha-old"),
                ]
            ),
            blobs={
                "sha-live": "status: proposed\nupdated_at: '2026-09-19T10:00:00Z'\n",
                "sha-old": "status: proposed\nupdated_at: '2026-09-18T10:00:00Z'\n",
            },
            pulls={},
        )
        calls = []

        def _recording_read(issue_url):
            calls.append(issue_url)
            return [
                RawComment(
                    id="c1", author="octocat", created_at="2026-09-19T12:00:00Z",
                    body="@MCTL reinvestigate", author_association="OWNER",
                )
            ]

        monkeypatch.setattr(discovery_mod, "read_issue_comments", _recording_read)

        result = await env.run(discover_and_project, "")

        assert len(calls) == 1
        assert [d.comment_id for d in result.stale_directives] == ["c1"]

    async def test_sibling_dedup_uses_the_least_recently_updated_ref_not_the_most(
        self, env, monkeypatch
    ):
        """This is a belt-and-braces report for what the poller's own scan
        might have missed, so a false negative (silently suppressing a
        directive that some sibling has NOT actually addressed) is the
        expensive failure direction — the representative sibling for the
        staleness comparison must be the least recently updated one, not the
        most recently updated one (claude P3 on head `6c1aea8`). Picking the
        most-recently-updated sibling would suppress this exact directive,
        since it falls before that sibling's `updated_at` but after the
        other's."""
        from orchestrator.directives import RawComment
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [
                    ("mctl-web/proposals/issue-9-fix/.status.yaml", "sha-early"),
                    ("mctl-web/proposals/issue-9-fix-old/.status.yaml", "sha-late"),
                ]
            ),
            blobs={
                "sha-early": "status: proposed\nupdated_at: '2026-09-19T08:00:00Z'\n",
                "sha-late": "status: proposed\nupdated_at: '2026-09-19T14:00:00Z'\n",
            },
            pulls={},
        )
        monkeypatch.setattr(
            discovery_mod,
            "read_issue_comments",
            lambda issue_url: [
                RawComment(
                    id="c1", author="octocat", created_at="2026-09-19T10:00:00Z",
                    body="@MCTL reinvestigate", author_association="OWNER",
                )
            ],
        )

        result = await env.run(discover_and_project, "")

        assert [d.comment_id for d in result.stale_directives] == ["c1"]
        # Suppression compares against the oldest sibling (`sha-early`), but
        # attribution names the newest one (`sha-late`) — the one likeliest
        # to still be the live proposal in the re-published-proposal shape
        # this grouping exists for (claude P3 on head `f7a42ab`).
        assert result.stale_directives[0].slug == "issue-9-fix-old"

    async def test_stale_directive_scan_honours_the_feature_kill_switch(
        self, env, monkeypatch
    ):
        """MCTL_DIRECTIVE_SCAN_ENABLED=false is documented as the fastest
        kill for the whole #417 feature — the reconcile belt-and-braces
        sweep must stop making `gh` calls too, not only
        run_issue_directive_poller.scan()."""
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-9-fix/.status.yaml", "sha-proposed-off")]
            ),
            blobs={"sha-proposed-off": "status: proposed\n"},
            pulls={},
        )

        def _boom(issue_url):
            raise AssertionError("read_issue_comments must not run when the scan is disabled")

        monkeypatch.setattr(discovery_mod, "read_issue_comments", _boom)
        monkeypatch.setenv("MCTL_DIRECTIVE_SCAN_ENABLED", "false")

        result = await env.run(discover_and_project, "")

        # None, not [] — the kill switch means the sweep was never run, not
        # that it ran and found nothing stale; `[]` already means the
        # latter, and ReconcileDiscoveryResult.stale_directives already has
        # None as its "not checked" sentinel (claude P3 on #421).
        assert result.stale_directives is None

    async def test_an_unquoted_yaml_timestamp_still_suppresses_an_earlier_directive(
        self, env, monkeypatch
    ):
        """An unquoted `updated_at:` in `.status.yaml` parses to a native
        `datetime.datetime`, not a string — `_parse_status_yaml` then
        renders it as `str(datetime)`, which uses a space separator and a
        `+00:00` offset ('2026-09-19 10:00:00+00:00') instead of GitHub's
        `T`/`Z` form ('2026-09-19T08:00:00Z'). A raw string `<=` comparison
        across that format boundary is wrong (`'T' > ' '` and `'Z' > '+'`
        in ASCII), so a directive created BEFORE `updated_at` on the same
        day would misclassify as stale. Regression test for the P2 this
        would have caught."""
        from orchestrator.directives import RawComment
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import discover_and_project

        self._clear_cache()
        self._handler(
            monkeypatch,
            tree=self._tree(
                [("mctl-web/proposals/issue-9-fix/.status.yaml", "sha-unquoted")]
            ),
            blobs={
                # Unquoted timestamp: PyYAML parses this to datetime.datetime,
                # not str.
                "sha-unquoted": "status: proposed\nupdated_at: 2026-09-19 10:00:00\n"
            },
            pulls={},
        )
        monkeypatch.setattr(
            discovery_mod,
            "read_issue_comments",
            lambda issue_url: [
                RawComment(
                    id="c1", author="octocat", created_at="2026-09-19T08:00:00Z",
                    body="@MCTL reinvestigate", author_association="OWNER",
                )
            ],
        )

        result = await env.run(discover_and_project, "")

        assert result.stale_directives == []

    async def test_stale_directive_scan_rotates_past_the_cap_across_ticks(
        self, env, monkeypatch
    ):
        """`MAX_STALE_DIRECTIVE_CANDIDATES` bounds one tick's scan, but the
        window must rotate — a fixed alphabetical-prefix slice would starve
        every candidate past the cap forever, since `list_proposal_refs`
        returns the same stable order every tick and this scan is otherwise
        stateless (agy P2 on #421)."""
        from orchestrator.directives import RawComment
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import (
            MAX_STALE_DIRECTIVE_CANDIDATES,
            discover_and_project,
        )

        total = MAX_STALE_DIRECTIVE_CANDIDATES + 1
        entries = [
            (f"mctl-web/proposals/issue-{i}-x/.status.yaml", f"sha-{i}")
            for i in range(total)
        ]
        blobs = {f"sha-{i}": "status: proposed\nupdated_at: '2026-01-01T00:00:00Z'\n" for i in range(total)}

        def comments_for(issue_url: str):
            # Every candidate has exactly one unacked directive, so which
            # ones got scanned this tick is observable from the result.
            return [
                RawComment(
                    id=f"c-{issue_url}", author="octocat",
                    created_at="2026-09-19T08:00:00Z",
                    body="@MCTL reinvestigate", author_association="OWNER",
                )
            ]

        monkeypatch.setattr(discovery_mod, "read_issue_comments", comments_for)

        self._clear_cache()
        self._handler(monkeypatch, tree=self._tree(entries), blobs=blobs, pulls={})
        first = await env.run(discover_and_project, "")

        self._clear_cache()
        self._handler(monkeypatch, tree=self._tree(entries), blobs=blobs, pulls={})
        second = await env.run(discover_and_project, "")

        first_slugs = {d.slug for d in first.stale_directives}
        second_slugs = {d.slug for d in second.stale_directives}
        assert len(first_slugs) == MAX_STALE_DIRECTIVE_CANDIDATES
        # The window advanced: the second tick did not scan the identical
        # prefix the first tick did, so the tail-end candidate the first
        # tick skipped is reachable within a bounded number of ticks.
        assert first_slugs != second_slugs
        assert first_slugs | second_slugs == {f"issue-{i}-x" for i in range(total)}


def _implement_status(phase: str, nodes: dict | None) -> dict:
    status = {"phase": phase, "startedAt": "2026-09-19T00:12:31Z"}
    if nodes is not None:
        status["nodes"] = nodes
    return {"live": {"status": status}}


def _node(
    template: str, phase: str, *, ran: bool, started_at: str | None = None, lock_wait: bool = False
) -> dict:
    node = {"type": "Pod", "templateName": template, "phase": phase}
    if started_at:
        node["startedAt"] = started_at
    if ran:
        node["hostNodeName"] = "k3s-worker-1"
    if lock_wait:
        node["message"] = "Waiting for argo-workflows/Mutex/mctl-agents-proposal-claims. Lock status: 0/1"
    return node


class TestMergeObservationsStickyLockWait:
    """T2: `lock_wait` is sticky the same way `ran=True` is sticky (#418) —
    a mid-flight poll SEES the lock wait, and the terminal poll the result
    is built from can find the node message already gone."""

    def _obs(self, ran, reason=None) -> ImplementerObservation:
        return ImplementerObservation(
            ran=ran, phase=None, started_at=None, finalization_phase=None, pre_start_reason=reason
        )

    def test_a_lock_wait_survives_a_later_poll_that_lost_the_message(self) -> None:
        best = _merge_observations(None, self._obs(False, "lock_wait"))
        merged = _merge_observations(best, self._obs(False, "unscheduled"))
        assert merged.ran is False
        assert merged.pre_start_reason == "lock_wait"

    def test_a_lock_wait_seen_later_still_wins(self) -> None:
        best = _merge_observations(None, self._obs(False, "unscheduled"))
        merged = _merge_observations(best, self._obs(False, "lock_wait"))
        assert merged.pre_start_reason == "lock_wait"

    def test_a_pod_that_ran_clears_the_reason(self) -> None:
        """`ran=True` from any poll clears the reason — a pod that ran
        needs no explanation for why it "never started"."""
        best = _merge_observations(None, self._obs(False, "lock_wait"))
        merged = _merge_observations(best, self._obs(True, None))
        assert merged.ran is True
        assert merged.pre_start_reason is None

    def test_ran_true_first_then_false_still_clears_the_reason(self) -> None:
        best = _merge_observations(None, self._obs(True, None))
        merged = _merge_observations(best, self._obs(False, "lock_wait"))
        assert merged.ran is True
        assert merged.pre_start_reason is None


class TestSubmitAndWaitObservesTheImplementer:
    """The implement operation reads Argo's node graph, not just its phase (#395).

    The 2026-09-19 shapes, verbatim: five workflows whose run-implementer
    node was killed by the workflow deadline while still Pending on the
    mutex ("Step exceeded its deadline", no pod), and one whose pod ran
    for 14 minutes and was killed mid-work ("Pod was active on the node
    longer than the specified deadline"). Same Failed; different classes.
    """

    def _run(self, env, monkeypatch, phase, nodes, operation="mctl-agents-implement"):
        """Wire mctl-api: one mid-flight poll with the given nodes, then terminal."""
        polls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "mctl-agents-implement-0eaa9853"}})
            polls["n"] += 1
            if polls["n"] == 1 and nodes:
                return httpx.Response(200, json=_implement_status("Running", nodes))
            return httpx.Response(200, json=_implement_status(phase, nodes))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)
        heartbeats: list = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)
        return heartbeats, handler

    async def test_a_deadline_killed_pending_node_is_not_a_run(self, env, monkeypatch):
        nodes = {
            "a": _node("run-implementer", "Failed", ran=False, started_at="2026-09-19T00:12:31Z"),
            "b": _node("run-implementer", "Omitted", ran=False),
        }
        heartbeats, _ = self._run(env, monkeypatch, "Failed", nodes)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.phase == "Failed"
        assert result.implementer_ran is False
        assert result.implementer_started_at is None
        # startedAt on a Pending-on-mutex node is when Argo created it, not
        # when anything ran; it must not leak into the attempt's start.
        assert all(hb[1]["phase"] != "running" for hb in heartbeats if len(hb) > 1)

    async def test_a_lock_wait_seen_mid_flight_survives_a_terminal_poll_that_lost_it(self, env, monkeypatch):
        """T3: the poll that SEES the lock wait is mid-flight; the terminal
        poll the result is built from can find the node message already
        gone (#418) — the reason must still make it into the result.

        The terminal poll still returns a READABLE node graph, just without
        the lock mark: on its own that observes as `unscheduled`, so only
        the sticky merge keeps `lock_wait`. (An empty graph would not test
        the rule — `unknown` never outranks a definite answer anyway.)"""
        waiting = _node("run-implementer", "Pending", ran=False, lock_wait=True)
        mark_gone = _node("run-implementer", "Failed", ran=False)
        polls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "mctl-agents-implement-0eaa9853"}})
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json=_implement_status("Running", {"a": waiting}))
            return httpx.Response(200, json=_implement_status("Failed", {"a": mark_gone}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)
        heartbeats: list = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is False
        assert result.pre_start_reason == "lock_wait"
        assert result.implementer_started_at is None
        assert all(hb[1]["phase"] != "running" for hb in heartbeats if len(hb) > 1)

    async def test_a_pod_that_ran_and_was_killed_is_an_execution_failure(self, env, monkeypatch):
        nodes = {
            "a": _node("run-implementer", "Failed", ran=True, started_at="2026-09-19T01:58:09Z"),
            "b": _node("run-implementer", "Failed", ran=True, started_at="2026-09-19T02:12:42Z"),
            "c": _node("commit-and-push", "Succeeded", ran=True),
        }
        heartbeats, _ = self._run(env, monkeypatch, "Failed", nodes)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True
        assert result.implementer_phase == "Failed"
        # The FIRST pod's start is the attempt's start, not the fallback's.
        assert result.implementer_started_at == "2026-09-19T01:58:09Z"
        assert result.finalization_phase == "Succeeded"
        running = [hb[1] for hb in heartbeats if len(hb) > 1 and hb[1]["phase"] == "running"]
        assert running and running[0]["implementer_started_at"] == "2026-09-19T01:58:09Z"

    async def test_a_succeeded_implementer_with_a_failed_commit_is_finalization(self, env, monkeypatch):
        nodes = {
            "a": _node("run-implementer", "Succeeded", ran=True, started_at="2026-09-19T06:45:39Z"),
            "c": _node("commit-and-push", "Failed", ran=True),
            "d": _node("assert-attempt", "Omitted", ran=False),
        }
        self._run(env, monkeypatch, "Failed", nodes)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True
        assert result.implementer_phase == "Succeeded"
        assert result.finalization_phase == "Failed"

    async def test_a_status_without_nodes_is_unknown_not_not_run(self, env, monkeypatch):
        """No node graph is "could not tell", which the classifier must
        treat as a possible run — never as proof that nothing ran."""
        self._run(env, monkeypatch, "Failed", None)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is None

    async def test_an_empty_node_map_is_unknown_not_not_run(self, env, monkeypatch):
        """`nodes: {}` is the offloaded/pruned/not-yet-populated shape, not a
        workflow that ran nothing. Argo moves `status.nodes` out of the
        object once the graph outgrows the etcd limit and strips it on
        archival, so an empty map can sit on a workflow whose implementer
        committed. Calling that "did not run" would requeue it."""
        self._run(env, monkeypatch, "Failed", {})

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is None

    async def test_a_graph_without_an_implementer_node_is_unknown(self, env, monkeypatch):
        """Pods in the graph but none of them the implementer means this
        module and the CWFT disagree on the template name — a rename or a
        switch to templateRef, neither of which CI here can see. It must
        fail closed, or every implement failure would requeue a run that
        may have committed."""
        nodes = {"a": _node("some-other-step", "Succeeded", ran=True)}
        self._run(env, monkeypatch, "Failed", nodes)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is None

    async def test_an_implementer_pulled_in_by_reference_is_still_recognised(self, env, monkeypatch):
        """Argo leaves `templateName` empty on a node resolved through
        `templateRef` and records the name under `templateRef.template`."""
        node = _node("", "Failed", ran=True)
        node.pop("templateName", None)
        node["templateRef"] = {"name": "cwft-mctl-agents-implement", "template": "run-implementer"}
        self._run(env, monkeypatch, "Failed", {"a": node})

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True

    async def test_an_observation_survives_a_terminal_poll_that_lost_the_graph(self, env, monkeypatch):
        """The last poll is not always the best-informed one.

        Argo can offload or prune `status.nodes` by the time the workflow
        goes terminal, and reporting only that poll would throw away a pod
        this loop watched run — turning a finalization failure into a plain
        execution failure, which is the pair #353 exists to tell apart.
        """
        ran = _node("run-implementer", "Succeeded", ran=True)
        ran["startedAt"] = "2026-09-19T01:02:00Z"
        commit = _node("commit-and-push", "Failed", ran=True)
        polls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "mctl-agents-implement-0eaa9853"}})
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json=_implement_status("Running", {"a": ran, "b": commit}))
            # Terminal, with the node map gone.
            return httpx.Response(200, json=_implement_status("Failed", {}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True
        assert result.implementer_phase == "Succeeded"
        assert result.implementer_started_at == "2026-09-19T01:02:00Z"
        assert result.finalization_phase == "Failed"

    async def test_an_empty_first_poll_does_not_outrank_a_later_definite_answer(self, env, monkeypatch):
        """The 2026-09-19 shape, polled the way it actually arrives.

        A freshly submitted workflow has no node map yet, which is unknown
        — and unknown must not stick, or the deadline-killed Pending node
        that appears a poll later is never seen and the loop fails as an
        execution failure instead of requeueing.
        """
        pending = _node("run-implementer", "Failed", ran=False)
        polls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "mctl-agents-implement-0eaa9853"}})
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json=_implement_status("Running", {}))
            return httpx.Response(200, json=_implement_status("Failed", {"a": pending}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is False

    async def test_a_definite_no_run_survives_a_terminal_poll_that_lost_the_graph(self, env, monkeypatch):
        """The same rule in the other direction: the last readable graph
        said no pod ever ran, and a terminal poll that can no longer read
        it adds nothing, so the verdict stays requeueable."""
        pending = _node("run-implementer", "Failed", ran=False)
        polls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"workflow": {"workflowName": "mctl-agents-implement-0eaa9853"}})
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json=_implement_status("Running", {"a": pending}))
            return httpx.Response(200, json=_implement_status("Failed", {}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is False

    async def test_a_resumed_attempt_keeps_the_pod_it_already_watched_start(self, env, monkeypatch):
        """The cross-poll fold has to survive a worker restart too.

        The previous attempt heartbeated `running` with a start time; this
        one restores that projection, so a terminal poll that can no longer
        read the node map must not report the implementer as unknown.
        """
        import dataclasses

        prior = {
            "phase": "running",
            "admitted_at": "2026-09-19T01:00:00Z",
            "submitted_at": "2026-09-19T01:00:05Z",
            "implementer_started_at": "2026-09-19T01:02:00Z",
        }
        env.info = dataclasses.replace(env.info, heartbeat_details=["mctl-agents-implement-0eaa9853", prior])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise AssertionError("must not re-submit on resume")
            return httpx.Response(200, json=_implement_status("Failed", {}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True
        assert result.implementer_started_at == "2026-09-19T01:02:00Z"

    async def test_a_resume_whose_projection_has_no_start_time_still_seeds_the_run(self, env, monkeypatch):
        """`running` without a timestamp is still a pod that ran.

        Argo does not always leave a `startedAt` on the node, and a
        projection restored from an older or partial detail need not carry
        every key. The seed keys on the phase, which is only ever written
        where a pod was observed to have run, so the run survives and the
        missing timestamp stays missing rather than crashing the attempt.
        """
        import dataclasses

        prior = {"phase": "running", "submitted_at": "2026-09-19T01:00:05Z"}
        env.info = dataclasses.replace(env.info, heartbeat_details=["mctl-agents-implement-0eaa9853", prior])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise AssertionError("must not re-submit on resume")
            return httpx.Response(200, json=_implement_status("Failed", {}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True
        assert result.implementer_started_at is None

    async def test_a_resume_that_never_saw_a_pod_does_not_invent_one(self, env, monkeypatch):
        """The seed must not fire on a projection that only got as far as
        `submitted`: nothing ran, and claiming otherwise would take the
        requeue away from an implementer that never started."""
        import dataclasses

        prior = {"phase": "submitted", "submitted_at": "2026-09-19T01:00:05Z"}
        env.info = dataclasses.replace(env.info, heartbeat_details=["mctl-agents-implement-0eaa9853", prior])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise AssertionError("must not re-submit on resume")
            return httpx.Response(200, json=_implement_status("Failed", {}))

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("orchestrator.temporal.activities.argo.asyncio.sleep", no_sleep)
        _mock_async_client(monkeypatch, handler)

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is None

    async def test_a_finalization_step_still_running_is_reported_as_unfinished(self, env, monkeypatch):
        """A commit step that never finished must not read as one that
        finished and was followed by something else: the first means the
        commit may not exist, the second that it probably does."""
        ran = _node("run-implementer", "Succeeded", ran=True)
        commit = _node("commit-and-push", "Running", ran=True)
        self._run(env, monkeypatch, "Failed", {"a": ran, "b": commit})

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-implement", params={}))
        assert result.implementer_ran is True
        assert result.finalization_phase == "Running"

    async def test_other_operations_do_not_observe_nodes(self, env, monkeypatch):
        nodes = {"a": _node("run-implementer", "Succeeded", ran=True)}
        self._run(env, monkeypatch, "Succeeded", nodes, operation="mctl-agents-investigate")

        result = await env.run(submit_and_wait, SubmitAndWaitInput(operation="mctl-agents-investigate", params={}))
        assert result.implementer_ran is None
        assert result.succeeded


class TestParseTimestampAndRotateWindow:
    """Direct unit tests for `discovery._parse_timestamp` and
    `discovery._rotate_window` (agy P3 on #421) — both are pure and were
    previously exercised only indirectly through `_stale_directives`."""

    def test_parses_a_z_suffixed_rfc3339_string(self):
        from datetime import UTC, datetime

        from orchestrator.temporal.activities.discovery import _parse_timestamp

        assert _parse_timestamp("2026-09-19T08:00:00Z") == datetime(2026, 9, 19, 8, 0, 0, tzinfo=UTC)

    def test_parses_an_offset_suffixed_string(self):
        from datetime import UTC, datetime

        from orchestrator.temporal.activities.discovery import _parse_timestamp

        assert _parse_timestamp("2026-09-19T08:00:00+00:00") == datetime(2026, 9, 19, 8, 0, 0, tzinfo=UTC)

    def test_a_naive_string_is_assumed_utc(self):
        from datetime import UTC, datetime

        from orchestrator.temporal.activities.discovery import _parse_timestamp

        assert _parse_timestamp("2026-09-19 08:00:00") == datetime(2026, 9, 19, 8, 0, 0, tzinfo=UTC)

    def test_none_and_empty_are_unparseable(self):
        from orchestrator.temporal.activities.discovery import _parse_timestamp

        assert _parse_timestamp(None) is None
        assert _parse_timestamp("") is None

    def test_a_malformed_string_is_unparseable_not_a_crash(self):
        from orchestrator.temporal.activities.discovery import _parse_timestamp

        assert _parse_timestamp("not-a-timestamp") is None

    def test_a_raw_datetime_degrades_to_unparseable_not_a_typeerror(self):
        # Defense in depth (agy P2 on #421): `gitops_state._parse_status_yaml`
        # normalizes `updated_at` to `str(...)` so this shouldn't happen in
        # practice, but `_parse_timestamp` must not crash the whole reconcile
        # tick if a caller ever hands it a raw PyYAML `datetime` again.
        from datetime import UTC, datetime

        from orchestrator.temporal.activities.discovery import _parse_timestamp

        assert _parse_timestamp(datetime(2026, 9, 19, 8, 0, 0, tzinfo=UTC)) is None  # type: ignore[arg-type]

    def test_rotate_window_wraps_around(self):
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import _rotate_window

        items = list(range(5))
        discovery_mod._stale_directive_cursor = 3
        try:
            window = _rotate_window(items, cap=3)
        finally:
            discovery_mod._stale_directive_cursor = 0
        assert window == [3, 4, 0]

    def test_rotate_window_advances_the_cursor(self):
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import _rotate_window

        items = list(range(10))
        discovery_mod._stale_directive_cursor = 0
        try:
            _rotate_window(items, cap=4)
            assert discovery_mod._stale_directive_cursor == 4
        finally:
            discovery_mod._stale_directive_cursor = 0

    def test_rotate_window_covers_every_item_across_enough_ticks(self):
        from orchestrator.temporal.activities import discovery as discovery_mod
        from orchestrator.temporal.activities.discovery import _rotate_window

        items = list(range(7))
        discovery_mod._stale_directive_cursor = 0
        seen: set[int] = set()
        try:
            for _ in range(4):  # ceil(7/2) = 4 ticks at cap=2 covers everything
                seen.update(_rotate_window(items, cap=2))
        finally:
            discovery_mod._stale_directive_cursor = 0
        assert seen == set(items)
