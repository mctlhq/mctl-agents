"""S3 private activities with Temporal SDK serialization and a synthetic S2 service."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from temporalio.converter import DataConverter
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from orchestrator.private_dispatch import InvestigationDispatcher
from orchestrator.private_execution import accepted_files
from orchestrator.private_metadata import ProposalRef, WriteIntent
from orchestrator.private_proposals import MctlApiStore
from orchestrator.proposal_store import BindingState, SourceBinding, StoreUnknown
from orchestrator.temporal.activities.private_handoff import PrivateHandoff
from orchestrator.temporal.issue_ref import workflow_id_for

SOURCE = SourceBinding("https://github.com/mctlhq/mctl-agents/issues/7", BindingState.BOUND)
PIN = {"binding_id": "sb_" + "a" * 16, "issue_url": SOURCE.issue_url, "work_item_id": "wi_x", "source_sha": "b" * 40}
FILES = {"requirements.md": b"private fixture", "tasks.md": b"one", "design.md": b""}


class Service:
    def __init__(self):
        self.posts = 0
        self.head = {}
        self.lost = False
        self.revoked = False

    def __call__(self, method, url, body):
        if self.revoked:
            return 403, b"{}"
        if url.endswith("/source-binding"):
            return 200, json.dumps(PIN).encode()
        if method == "POST":
            self.posts += 1
            data = json.loads(body)
            receipt = {
                "binding_id": PIN["binding_id"],
                "version": 1,
                "content_digest": data["content_digest"],
                "status": "proposed",
            }
            self.head = {**receipt, "files": data["files"]}
            if self.lost:
                raise TimeoutError("private fixture")
            return 201, json.dumps(receipt).encode()
        assert url.endswith("/latest")
        return 200, json.dumps(self.head).encode()


class FakeJob:
    def __init__(self, store, staged, control):
        self.resolve = Mock(return_value=store)
        self.staged = staged
        control.mkdir(mode=0o700)
        self.dispatch = InvestigationDispatcher(
            "default", workflow_id_for(store.source.issue_url), "fixture-job", control, self.authorize, self.staged
        )
        self.ops = PrivateHandoff(self.dispatch)

    def authorize(self, namespace, workflow, run, job_uid):
        assert job_uid == "fixture-job"
        return self.resolve(namespace, workflow, run, "investigate")

    def accepted_files(self, env, ref):
        info = env.info
        store = self.resolve(info.workflow_namespace, info.workflow_id, info.workflow_run_id, "implement")
        return accepted_files(store, info.workflow_id, ref)


@pytest.fixture
def setup_handoff(tmp_path):
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_id=workflow_id_for(SOURCE.issue_url))
    service = Service()
    store = MctlApiStore(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], service)
    job = FakeJob(store, Mock(return_value=FILES), tmp_path / "control")
    ops = job.ops
    pin = env.run(ops.pin)
    intent = env.run(ops.prepare, pin, 0)
    return env, job, service, intent


def roundtrip(value, cls):
    conv = DataConverter.default.payload_converter
    payloads = conv.to_payloads([value])
    raw = payloads[0].data
    for private in [*PIN.values(), "we_y", "private fixture", "files"]:
        assert private.encode() not in raw
    return conv.from_payloads(payloads, [cls])[0]


def test_private_handoff(setup_handoff):
    env, job, service, intent = setup_handoff
    ops = job.ops
    restored = roundtrip(intent, WriteIntent)
    receipt = roundtrip(env.run(ops.publish, restored), ProposalRef)
    assert receipt == env.run(ops.reconcile, restored)
    assert all(call.args[-1] == "investigate" for call in job.resolve.call_args_list)
    with pytest.raises(StoreUnknown):
        job.accepted_files(env, receipt)
    service.head["status"] = "accepted"
    with pytest.raises(StoreUnknown):
        job.accepted_files(env, receipt)
    job.resolve.return_value = replace(job.resolve.return_value, scope="implement")
    env.info = replace(env.info, workflow_run_id="authorized-successor")
    assert job.accepted_files(env, receipt) == FILES
    job.resolve.assert_called_with("default", env.info.workflow_id, "authorized-successor", "implement")
    with pytest.raises(ApplicationError):
        env.run(ops.pin)
    with pytest.raises(StoreUnknown):
        job.resolve.return_value.publish(1, FILES)
    with pytest.raises(StoreUnknown):
        job.resolve.return_value.reconcile_publish(0, receipt.content_digest)
    assert service.posts == 1
    for bad in (replace(receipt, version=2), replace(receipt, content_digest="wrong"), replace(receipt, version=True)):
        with pytest.raises(StoreUnknown):
            job.accepted_files(env, bad)
    service.revoked = True
    with pytest.raises(StoreUnknown):
        job.accepted_files(env, receipt)


@pytest.mark.parametrize(
    "change", [{"execution": "we_other"}, {"item": "wi_other"}, {"binding_id": "sb_" + "c" * 16}, {"sha": "d" * 40}]
)
def test_source_drift_before_staging(setup_handoff, change):
    env, job, service, intent = setup_handoff
    ops = job.ops
    job.resolve.return_value = replace(job.resolve.return_value, **change)
    job.staged.reset_mock()
    with pytest.raises(ApplicationError):
        env.run(ops.prepare, intent.source_digest, 0)
    with pytest.raises(ApplicationError):
        env.run(ops.publish, intent)
    job.staged.assert_not_called()
    assert service.posts == 0


def test_lost_response(setup_handoff):
    env, job, service, intent = setup_handoff
    ops = job.ops
    service.lost = True
    with pytest.raises(ApplicationError) as fail:
        env.run(ops.publish, intent)
    assert fail.value.non_retryable and fail.value.__context__ is None
    receipt = env.run(ops.reconcile, intent)
    env.info = replace(env.info, attempt=2)
    job.staged.reset_mock()
    assert env.run(ops.publish, intent) == receipt
    job.staged.assert_not_called()
    assert service.posts == 1


@pytest.mark.parametrize("cause", ["changed", "revoked", "denied", "wrong-loop", "missing", "local"])
def test_no_write_on_unknown(setup_handoff, cause):
    env, job, service, intent = setup_handoff
    ops = job.ops
    if cause == "changed":
        job.staged.return_value = {**FILES, "design.md": b"changed"}
    elif cause == "revoked":
        service.revoked = True
    elif cause == "denied":
        job.resolve.side_effect = RuntimeError("private fixture")
    elif cause == "wrong-loop":
        env.info = replace(env.info, workflow_id="other")
    elif cause == "local":
        env.info = replace(env.info, is_local=True)
    else:
        job.resolve.return_value = None
    with pytest.raises(ApplicationError) as fail:
        env.run(ops.publish, intent)
    assert "private fixture" not in str(fail.value)
    assert fail.value.__context__ is None
    assert service.posts == 0
