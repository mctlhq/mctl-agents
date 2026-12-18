"""S3 contract probes. A fake transport is the only I/O."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestrator.private_proposals import MctlApiStore, select_store
from orchestrator.proposal_store import BindingState, GitHubGitopsStore, SourceBinding, StoreUnknown

SOURCE = SourceBinding("https://github.com/mctlhq/mctl-agents/issues/7", BindingState.BOUND)
PIN = {"binding_id": "sb_" + "a" * 16, "issue_url": SOURCE.issue_url, "work_item_id": "wi_x", "source_sha": "b" * 40}
FILES = {"requirements.md": "# R\né \r\n".encode(), "tasks.md": b"- [ ] one\n", "design.md": b""}
DIGEST = json.loads((Path(__file__).parent / "fixtures/proposal-store-s1.json").read_text())["digest"]
RECEIPT = {"binding_id": PIN["binding_id"], "content_digest": DIGEST, "version": 1, "status": "proposed"}
MISS = {"error": "version absent", "code": "proposal_version_absent", "details": {"access_confirmed": True}}


def answer(status, obj):
    return status, json.dumps(obj).encode()


def store(*responses):
    return MctlApiStore(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], Mock(side_effect=responses))


def test_roundtrip():
    pin = answer(200, PIN)
    writer = store(pin, answer(201, RECEIPT))
    assert select_store(SOURCE, writer) is writer
    assert writer.publish(0, FILES).digest == DIGEST
    method, url, body = writer.transport.call_args.args
    assert (method, url) == (
        "POST",
        "https://api.mctl.ai/api/v1/work-items/wi_x/executions/we_y/proposals/" + PIN["binding_id"],
    )
    assert json.loads(body)["base_version"] == 0
    data = {**RECEIPT, "files": json.loads(body)["files"]}
    reader = store(pin, answer(200, data), pin, answer(200, data))
    assert reader.read().files == FILES
    assert reader.read(1).digest == DIGEST
    for bad in (
        {"version": 2},
        {"version": True},
        {"binding_id": "other"},
        {"status": "other"},
        {"files": {**data["files"], "design.md": "QQ=="}},
        {"files": {}},
        {"content_digest": "wrong"},
    ):
        with pytest.raises(StoreUnknown):
            store(pin, answer(200, {**data, **bad})).read(1)


@pytest.mark.parametrize(
    "bad",
    [
        TimeoutError("private-canary"),
        (403, b"{}"),
        (404, b"{}"),
        (409, b"{}"),
        (413, b"{}"),
        (503, b"{}"),
        (200, b'{"a":1,"a":2}'),
        (200, b"private-canary"),
        (200, b"x" * 400000),
    ],
)
@pytest.mark.parametrize("write", [True, False])
def test_failure_parks_without_retry(bad, write):
    s = store(answer(200, PIN), bad)
    with pytest.raises(StoreUnknown) as error:
        if write:
            s.publish(0, FILES)
        else:
            s.read(1)
    assert "private-canary" not in str(error.value)
    assert s.transport.call_count == 2


def test_absent():
    pin = answer(200, PIN)
    assert store(pin, answer(404, MISS)).read(1) is None
    for version, details in [
        (None, MISS["details"]),
        (1, {}),
        (1, {"access_confirmed": 1}),
        (1, {"access_confirmed": False}),
    ]:
        with pytest.raises(StoreUnknown):
            store(pin, answer(404, {**MISS, "details": details})).read(version)


def test_pin_and_selection():
    public = replace(SOURCE, state=BindingState.UNBOUND)
    assert isinstance(select_store(public, None), GitHubGitopsStore)
    for source, adapter in [
        (SOURCE, None),
        (public, store()),
        (replace(SOURCE, state=BindingState.UNKNOWN), None),
        (replace(SOURCE, issue_url=SOURCE.issue_url + "1"), store()),
    ]:
        with pytest.raises(StoreUnknown):
            select_store(source, adapter)
    for key in PIN:
        s = store(answer(200, {**PIN, key: "other"}))
        with pytest.raises(StoreUnknown):
            s.publish(0, FILES)
        assert s.transport.call_count == 1
    for bad in [
        {"item": "../bad"},
        {"execution": "we_/path"},
        {"transport": None},
        {"sha": "0" * 40},
        {"source": public},
    ]:
        with pytest.raises(StoreUnknown):
            replace(store(), **bad)


def test_invalid_files_and_lost_response():
    s = store()
    for files in [
        {},
        {**FILES, "design.md": b"\xff"},
        {**FILES, "../tasks.md": b""},
        {**FILES, "tasks.md": b"x" * (256 * 1024)},
    ]:
        with pytest.raises(StoreUnknown):
            s.publish(0, files)
    s.transport.assert_not_called()
    for change in [{"version": True}, {"version": 2}, {"status": "accepted"}, {"content_digest": "wrong"}]:
        with pytest.raises(StoreUnknown):
            store(answer(200, PIN), answer(201, {**RECEIPT, **change})).publish(0, FILES)


@pytest.mark.parametrize("change", [{}, {"version": 2}, {"status": "accepted"}, {"status": "rejected"}])
def test_reconcile_only_pending_matching_head(change):
    pin = answer(200, PIN)
    writer = store(pin, answer(201, RECEIPT))
    writer.publish(0, FILES)
    data = {**RECEIPT, **change, "files": json.loads(writer.transport.call_args.args[2])["files"]}
    reader = store(pin, answer(200, data))
    if change:
        with pytest.raises(StoreUnknown):
            reader.reconcile_publish(0, DIGEST)
    else:
        assert reader.reconcile_publish(0, DIGEST).files == FILES
    assert [call.args[0] for call in reader.transport.call_args_list] == ["GET", "GET"]
    assert reader.transport.call_args.args[1].endswith("/latest")
    with pytest.raises(StoreUnknown):
        store(pin, answer(200, data)).reconcile_publish(0, "sha256:" + "0" * 64)


@pytest.mark.parametrize("response", [answer(404, MISS), answer(403, {}), TimeoutError()])
def test_reconcile_does_not_retry_or_infer_absence(response):
    reader = store(answer(200, PIN), response)
    with pytest.raises(StoreUnknown):
        reader.reconcile_publish(0, DIGEST)
    assert [call.args[0] for call in reader.transport.call_args_list] == ["GET", "GET"]
