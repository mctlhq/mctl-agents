"""S3 transport probes using real HTTP framing over in-memory sockets."""

from __future__ import annotations

import io
import json
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from orchestrator.private_proposals import run_store
from orchestrator.proposal_store import BindingState, SourceBinding, StoreUnknown

SOURCE = SourceBinding("https://github.com/mctlhq/mctl-agents/issues/7", BindingState.BOUND)
PIN = {"binding_id": "sb_" + "a" * 16, "issue_url": SOURCE.issue_url, "work_item_id": "wi_x", "source_sha": "b" * 40}
BASE = "/api/v1/work-items/wi_x/executions/we_y/"
TOKEN = "art_" + "A" * 43


def client(provider):
    return run_store(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], run_token=provider)


def reply(status, data, headers=b"Content-Type: application/json"):
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(f"HTTP/1.1 {status} test\r\n".encode() + headers + b"\r\n\r\n" + data)
    response = HTTPResponse(sock)
    response.begin()
    return response


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_rotation_and_authorized_miss(connect):
    second = "art_" + "B" * 42 + "Q"
    store = client(Mock(side_effect=[TOKEN, second]))
    miss = {"error": "version absent", "code": "proposal_version_absent", "details": {"access_confirmed": True}}
    conn = connect.return_value
    conn.getresponse.side_effect = [reply(200, json.dumps(PIN).encode()), reply(404, json.dumps(miss).encode())]
    assert store.read(1) is None
    assert connect.call_count == conn.close.call_count == 2
    connect.assert_called_with("api.mctl.ai", timeout=10)
    for call, token, suffix in zip(
        conn.request.call_args_list,
        [TOKEN, second],
        ["source-binding", f"proposals/{PIN['binding_id']}/1"],
        strict=True,
    ):
        assert call.args[:3] == ("GET", BASE + suffix, None)
        assert call.args[3]["Authorization"] == "Bearer " + token
    assert TOKEN not in repr(store)


@pytest.mark.parametrize("token", ["", "service", "art_123", TOKEN + "\r\n", TOKEN[:-1] + "X", None])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_no_ambient_credential(connect, token):
    with pytest.raises(StoreUnknown):
        client(lambda: token).read()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "tail", ["../source-binding", "source-binding?x", "proposals/sb_123/latest", "source-binding/"]
)
def test_reject_before_secret_access(tail):
    provider = Mock()
    store = client(provider)
    for origin in ["https://api.mctl.ai", "https://example.org"]:
        with pytest.raises(StoreUnknown):
            store.transport("GET", origin + BASE + tail, None)
    with pytest.raises(StoreUnknown):
        store.transport("GET", "https://example.org" + BASE + "source-binding", None)
    provider.assert_not_called()


@pytest.mark.parametrize(
    ("status", "extra", "body"),
    [
        (307, b"Location: https://example.org", b""),
        (401, b"", b""),
        (200, b"Content-Encoding: gzip", b"{}"),
        (200, b"Content-Length: 5", b"{}"),
        (200, b"", b"x" * (360 * 1024 + 1)),
    ],
)
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_fail_closed(connect, status, extra, body):
    conn = connect.return_value
    conn.getresponse.return_value = reply(status, body, b"Content-Type: application/json\r\n" + extra)
    with pytest.raises(StoreUnknown):
        client(lambda: TOKEN).transport("GET", "https://api.mctl.ai" + BASE + "source-binding", None)
    conn.request.assert_called_once()
    conn.close.assert_called_once()


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_lost_write(connect):
    conn = connect.return_value
    conn.getresponse.side_effect = [reply(200, json.dumps(PIN).encode()), TimeoutError(TOKEN)]
    with pytest.raises(StoreUnknown) as exc:
        client(lambda: TOKEN).publish(0, {"requirements.md": b"", "design.md": b"", "tasks.md": b""})
    assert exc.value.__context__ is None
    assert TOKEN not in str(exc.value)
    assert conn.request.call_count == conn.close.call_count == 2
    assert conn.request.call_args.args[:2] == ("POST", BASE + "proposals/" + PIN["binding_id"])
    assert conn.request.call_args.args[3]["Content-Type"] == "application/json"


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_write_receipt(connect):
    files = {"requirements.md": "# R\né \r\n".encode(), "tasks.md": b"- [ ] one\n", "design.md": b""}
    digest = json.loads((Path(__file__).parent / "fixtures/proposal-store-s1.json").read_text())["digest"]
    receipt = {"binding_id": PIN["binding_id"], "version": 1, "status": "proposed", "content_digest": digest}
    data = json.dumps(receipt).encode()
    conn = connect.return_value
    conn.getresponse.side_effect = [
        reply(200, json.dumps(PIN).encode()),
        reply(201, data, f"Content-Type: application/json; charset=utf-8\r\nContent-Length: {len(data)}".encode()),
    ]
    version = client(lambda: TOKEN).publish(0, files)
    assert version.version == 1 and version.digest == digest
    assert json.loads(conn.request.call_args.args[2])["content_digest"] == digest
