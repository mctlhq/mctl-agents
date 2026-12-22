"""S3 transport probes using real HTTP framing over in-memory sockets."""

from __future__ import annotations

import io
import json
import socket
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection, HTTPResponse
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from orchestrator.private_proposals import run_store
from orchestrator.proposal_store import BindingState, SourceBinding, StoreUnknown
from orchestrator.run_token import RunToken, exchange
from tests.test_private_channel import certificate

SOURCE = SourceBinding("https://github.com/mctlhq/mctl-agents/issues/7", BindingState.BOUND)
PIN = {"binding_id": "sb_" + "a" * 16, "issue_url": SOURCE.issue_url, "work_item_id": "wi_x", "source_sha": "b" * 40}
BASE = "/api/v1/work-items/wi_x/executions/we_y/"
TOKEN = "art_" + "A" * 43


CREDENTIAL = RunToken(TOKEN, "art_00000000-0000-4000-8000-000000000001", "investigate", "we_y", "2099-01-01T00:00:00Z")


def client(provider, scope="investigate"):
    return run_store(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], scope=scope, run_token=provider)


def reply(status, data, headers=b"Content-Type: application/json"):
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(f"HTTP/1.1 {status} test\r\n".encode() + headers + b"\r\n\r\n" + data)
    response = HTTPResponse(sock)
    response.begin()
    return response


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_rotation_and_authorized_miss(connect):
    second = "art_" + "B" * 42 + "Q"
    store = client(
        Mock(side_effect=[CREDENTIAL, replace(CREDENTIAL, token=second, token_id=CREDENTIAL.token_id[:-1] + "2")])
    )
    miss = {"error": "version absent", "code": "proposal_version_absent", "details": {"access_confirmed": True}}
    conn = connect.return_value
    conn.getresponse.side_effect = [reply(200, json.dumps(PIN).encode()), reply(404, json.dumps(miss).encode())]
    assert store.read(1) is None
    assert connect.call_count == conn.close.call_count == 2
    assert all(c.args == ("api.mctl.ai",) and 0 < c.kwargs["timeout"] <= 10 for c in connect.call_args_list)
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
        client(lambda: replace(CREDENTIAL, token=token)).read()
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
        client(lambda: CREDENTIAL).transport("GET", "https://api.mctl.ai" + BASE + "source-binding", None)
    conn.request.assert_called_once()
    conn.close.assert_called_once()


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_lost_write(connect):
    conn = connect.return_value
    conn.getresponse.side_effect = [reply(200, json.dumps(PIN).encode()), TimeoutError(TOKEN)]
    with pytest.raises(StoreUnknown) as exc:
        client(lambda: CREDENTIAL).publish(0, {"requirements.md": b"", "design.md": b"", "tasks.md": b""})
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
    version = client(lambda: CREDENTIAL).publish(0, files)
    assert version.version == 1 and version.digest == digest
    assert json.loads(conn.request.call_args.args[2])["content_digest"] == digest


@pytest.mark.parametrize(
    "fields",
    [
        {"scope": "implement"},
        {"scope": ""},
        {"execution_id": "we_z"},
        {"execution_id": ""},
        {"grant_id": "aar_fixture"},
        {"expires_at": "2020-01-01T00:00:00Z"},
        {"expires_at": "2099-01-01"},
        {"expires_at": ""},
        {"token_id": TOKEN},
    ],
)
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_wrong_run_never_connects(connect, fields):
    with pytest.raises(StoreUnknown):
        client(lambda: replace(CREDENTIAL, **fields)).read()
    connect.assert_not_called()


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_implementer_transport_refuses_publication(connect):
    provider = Mock(return_value=replace(CREDENTIAL, scope="implement"))
    store = client(provider, scope="implement")
    with pytest.raises(StoreUnknown):
        store.transport("POST", "https://api.mctl.ai" + BASE + "proposals/" + PIN["binding_id"], b"{}")
    provider.assert_not_called()
    connect.assert_not_called()


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_projected_token_exchange_contract(connect, tmp_path):
    projected = tmp_path / "projected"
    projected.write_text("fixture-only")
    response = Mock(status_code=201)
    response.json.return_value = {
        "token": TOKEN,
        "token_id": CREDENTIAL.token_id,
        "scope": "investigate",
        "execution_id": "we_y",
        "expires_at": "2099-01-01T00:00:00.123456789Z",
    }
    post = Mock(return_value=response)
    credential = exchange(str(projected), post=post)
    post.assert_called_once_with("https://api.mctl.ai/api/v1/agent-run-tokens/exchange", "fixture-only")
    connect.return_value.getresponse.return_value = reply(200, json.dumps(PIN).encode())
    client(lambda: credential).check_binding()
    assert connect.return_value.request.call_args.args[3]["Authorization"] == "Bearer " + TOKEN


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_staging_limits_binding_transport(connect, monkeypatch):
    now = 50.0
    monkeypatch.setattr("orchestrator.private_proposals.monotonic", lambda: now)
    provider = Mock(return_value=CREDENTIAL)

    def store():
        return run_store(
            SOURCE,
            "wi_x",
            "we_y",
            PIN["binding_id"],
            PIN["source_sha"],
            scope="investigate",
            run_token=provider,
            deadline=52.0,
        )

    conn = connect.return_value
    conn.getresponse.return_value = reply(200, json.dumps(PIN).encode())
    store().check_binding()
    connect.assert_called_once_with("api.mctl.ai", timeout=2.0)
    conn.sock.settimeout.assert_called_with(2.0)
    now = 52.0
    with pytest.raises(StoreUnknown):
        store().check_binding()
    provider.assert_called_once()
    connect.assert_called_once()


@pytest.mark.parametrize("framing", ["headers", "chunk-size"])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_deadline_interrupts_trickled_framing(connect, framing):
    # The stdlib can make many socket reads inside getresponse or read1.
    # A separate per-recv inactivity timeout would allow the whole stream.
    stopped = threading.Event()
    sent_all = threading.Event()
    local, remote = socket.socketpair()

    def trickle():
        try:
            remote.settimeout(3)
            if not remote.recv(4096):
                return
            headers = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n"
            prefix = b"X-Test: " if framing == "headers" else b"Transfer-Encoding: chunked\r\n\r\n1;"
            remote.sendall(headers + prefix)
            for _ in range(80):
                if stopped.wait(0.025):
                    return
                remote.sendall(b"a")
            sent_all.set()
            remote.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    with local, remote:
        conn = HTTPConnection("fixture.invalid")
        conn.sock = local
        connect.return_value = conn
        peer = threading.Thread(target=trickle)
        peer.start()
        try:
            store = run_store(
                SOURCE,
                "wi_x",
                "we_y",
                PIN["binding_id"],
                PIN["source_sha"],
                scope="investigate",
                run_token=lambda: CREDENTIAL,
                deadline=monotonic() + 0.4,
            )
            with pytest.raises(StoreUnknown):
                store.check_binding()
        finally:
            stopped.set()
            peer.join(timeout=4)
    assert not sent_all.is_set() and not peer.is_alive()
    connect.assert_called_once()


@patch("orchestrator.private_proposals.HTTPSConnection")
@pytest.mark.parametrize("deadline", [None, 90.0])
def test_default_request_budget_is_shared_across_body_reads(connect, monkeypatch, deadline):
    now = 50.0
    monkeypatch.setattr("orchestrator.private_proposals.monotonic", lambda: now)
    response = reply(200, json.dumps(PIN).encode())
    read = response.read1

    def slow(*_):
        nonlocal now
        now += 4
        return read(1)

    response.read1 = Mock(side_effect=slow)
    conn = connect.return_value
    conn.getresponse.return_value = response
    store = run_store(
        SOURCE,
        "wi_x",
        "we_y",
        PIN["binding_id"],
        PIN["source_sha"],
        scope="investigate",
        run_token=lambda: CREDENTIAL,
        deadline=deadline,
    )
    with pytest.raises(StoreUnknown):
        store.check_binding()
    assert response.read1.call_count == 3
    assert [entry.args[0] for entry in conn.sock.settimeout.call_args_list] == [10, 10, 10, 6, 2]


@pytest.mark.parametrize("framing", ["length", "eof", "chunked"])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_staging_deadline_survives_detached_connection(connect, monkeypatch, framing):
    """Use the stdlib's actual Connection: close handoff, without a remote server."""
    now = 1.0
    monkeypatch.setattr("orchestrator.private_proposals.monotonic", lambda: now)
    body = json.dumps(PIN).encode()
    headers = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n"
    if framing == "length":
        headers += f"Content-Length: {len(body)}\r\n".encode()
    elif framing == "chunked":
        headers += b"Transfer-Encoding: chunked\r\n"
        body = f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n"
    observed = []
    local, remote = socket.socketpair()
    with local, remote:
        remote.sendall(headers + b"\r\n" + body)
        remote.shutdown(socket.SHUT_WR)
        conn = HTTPConnection("fixture.invalid")
        conn.sock = local
        connect.return_value = conn
        getresponse = conn.getresponse

        def after_headers():
            nonlocal now
            response = getresponse()
            assert conn.sock is None
            now = 2.75
            read = response.read1

            def read_body(size):
                observed.append(local.gettimeout())
                return read(size)

            response.read1 = read_body
            return response

        monkeypatch.setattr(conn, "getresponse", after_headers)
        store = run_store(
            SOURCE,
            "wi_x",
            "we_y",
            PIN["binding_id"],
            PIN["source_sha"],
            scope="investigate",
            run_token=lambda: CREDENTIAL,
            deadline=3.0,
        )
        store.check_binding()
    assert observed and set(observed) == {0.25}


@pytest.mark.parametrize("expire_at", ["token", "request", "headers", "chunk"])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_staging_discards_late_transport(connect, monkeypatch, expire_at):
    now = 1.0
    monkeypatch.setattr("orchestrator.private_proposals.monotonic", lambda: now)

    def step(label, value):
        nonlocal now
        if label == expire_at:
            now = 3.0
        return value

    response = reply(200, json.dumps(PIN).encode())
    read = response.read1
    response.read1 = Mock(side_effect=lambda limit: step("chunk", read(limit)))
    conn = connect.return_value
    conn.request.side_effect = lambda *_: step("request", None)
    conn.getresponse.side_effect = lambda: step("headers", response)
    store = run_store(
        SOURCE,
        "wi_x",
        "we_y",
        PIN["binding_id"],
        PIN["source_sha"],
        scope="investigate",
        run_token=lambda: step("token", CREDENTIAL),
        deadline=3.0,
    )
    with pytest.raises(StoreUnknown) as exc:
        store.check_binding()
    assert exc.value.__context__ is None
    assert connect.call_count == int(expire_at != "token")
    assert conn.getresponse.call_count == int(expire_at in ("headers", "chunk"))
    assert response.read1.call_count == int(expire_at == "chunk")


@pytest.mark.parametrize("delimiter", [b"\r\n", b"XX"])
@pytest.mark.parametrize("end", [b"", b"\r", b"X-Incomplete: yes\r\n", b"\n", b"\r\n"])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_version_absence_requires_a_complete_chunked_reply(connect, end, delimiter):
    body = json.dumps(
        {"code": "proposal_version_absent", "error": "version absent", "details": {"access_confirmed": True}}
    ).encode()
    local, peer = socket.socketpair()
    with local, peer:
        peer.sendall(
            b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n" + f"{len(body):x}\r\n".encode() + body + delimiter + b"0\r\n" + end
        )
        peer.shutdown(socket.SHUT_WR)
        conn = HTTPConnection("fixture.invalid")
        conn.sock = local
        binding = Mock()
        binding.getresponse.return_value = reply(200, json.dumps(PIN).encode())
        connect.side_effect = [binding, conn]
        store = client(lambda: CREDENTIAL)
        if end == delimiter == b"\r\n":
            assert store.read(1) is None
        else:
            with pytest.raises(StoreUnknown):
                store.read(1)
        assert connect.call_count == 2


@pytest.mark.parametrize("late", [False, True])
@patch("orchestrator.private_proposals.HTTPSConnection")
@patch("orchestrator.private_proposals.ssl.create_default_context")
@patch("orchestrator.private_proposals.socket")
@patch("orchestrator.private_proposals.getaddrinfo")
def test_dns_tcp_and_tls_share_one_deadline(lookup, sockets, context, connect, late, monkeypatch):
    now = 10.0
    monkeypatch.setattr("orchestrator.private_proposals.monotonic", lambda: now)
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", n)) for n in (10, 11)]

    def resolve(host, port, **kwargs):
        nonlocal now
        assert host == "api.mctl.ai" and port == 443 and kwargs == {"type": socket.SOCK_STREAM}
        now += 0.25
        return addresses

    def dial(address):
        nonlocal now
        if address == addresses[0][-1]:
            now += 0.75
            raise ConnectionRefusedError
        now += 0.5

    def handshake(sock, **kwargs):
        assert context.return_value.minimum_version == ssl.TLSVersion.TLSv1_2
        nonlocal now
        assert kwargs == {"server_hostname": "api.mctl.ai", "suppress_ragged_eofs": False}
        assert sock.settimeout.call_args.args == (0.5,)
        now += 0.75 if late else 0.25
        return tls

    lookup.side_effect = resolve
    raw = sockets.return_value.__enter__.return_value
    raw.connect.side_effect = dial
    tls = Mock()
    context.return_value.wrap_socket.side_effect = handshake
    conn = connect.return_value
    conn.sock = None
    conn.getresponse.return_value = reply(200, json.dumps(PIN).encode())
    store = run_store(
        SOURCE,
        "wi_x",
        "we_y",
        PIN["binding_id"],
        PIN["source_sha"],
        scope="investigate",
        run_token=lambda: CREDENTIAL,
        deadline=12,
    )
    if late:
        with pytest.raises(StoreUnknown):
            store.check_binding()
        conn.request.assert_not_called()
    else:
        store.check_binding()
        tls.settimeout.assert_called_with(0.25)
    assert [entry.args[0] for entry in raw.settimeout.call_args_list] == [1.75, 1, 0.5]
    conn.close.assert_called_once()


@patch("orchestrator.private_proposals.getaddrinfo")
def test_late_resolver_cannot_connect(lookup, monkeypatch):
    from orchestrator import private_proposals

    released = threading.Event()
    finished = threading.Event()
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(private_proposals, "_DNS_SLOTS", slots)

    def delayed(*args, **kwargs):
        try:
            released.wait(3)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 10))]
        finally:
            finished.set()

    lookup.side_effect = delayed
    with patch("orchestrator.private_proposals.socket") as sockets:
        try:
            with pytest.raises(StoreUnknown):
                private_proposals._dial_api(lambda: 0.15)
            assert not finished.is_set()
            with pytest.raises(StoreUnknown):
                private_proposals._dial_api(lambda: 0.05)
            lookup.assert_called_once()
        finally:
            released.set()
        assert finished.wait(timeout=1) and slots.acquire(timeout=1)
        slots.release()
        sockets.assert_not_called()


@pytest.mark.parametrize("name", ["fixture.invalid", "other.invalid"])
def test_loopback_verified_https(tmp_path, monkeypatch, name):
    certificate(tmp_path, name)
    root = tmp_path / name
    monkeypatch.setenv("SSL_CERT_FILE", str(root / "cert"))
    monkeypatch.setattr("orchestrator.private_proposals._HOST", "fixture.invalid")
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(root / "cert", root / "key")
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.settimeout(3)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        addr = socket.getaddrinfo(*listener.getsockname(), type=socket.SOCK_STREAM)
        monkeypatch.setattr("orchestrator.private_proposals.getaddrinfo", lambda *args, **kwargs: addr)

        def serve():
            raw, _ = listener.accept()
            with raw:
                raw.settimeout(3)
                try:
                    secure = server.wrap_socket(raw, server_side=True)
                except ssl.SSLError:
                    return False
                with secure:
                    headers = b""
                    while b"\r\n\r\n" not in headers:
                        part = secure.recv(4096)
                        assert part and len(headers) < 8192
                        headers += part
                    assert headers.startswith(b"GET " + BASE.encode() + b"source-binding HTTP/1.1\r\n")
                    body = json.dumps(PIN).encode()
                    secure.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                    return True

        result = pool.submit(serve)
        if name == "fixture.invalid":
            client(lambda: CREDENTIAL).check_binding()
            assert result.result(timeout=4)
        else:
            with pytest.raises(StoreUnknown):
                client(lambda: CREDENTIAL).check_binding()
            assert not result.result(timeout=4)


@pytest.mark.parametrize("chunked", [True, False])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_equivalent_framing(connect, chunked):
    body = json.dumps(PIN).encode()
    if chunked:
        framing = b"Transfer-Encoding: Chunked"
        body = f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n"
    else:
        framing = f"Content-Length: 00{len(body)} \t".encode()
    connect.return_value.getresponse.return_value = reply(200, body, b"Content-Type: application/json\r\n" + framing)
    client(lambda: CREDENTIAL).check_binding()


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_denies_ambient_key_logging(connect, monkeypatch, tmp_path):
    target = tmp_path / "unexpected"
    monkeypatch.setenv("SSLKEYLOGFILE", str(target))
    with pytest.raises(StoreUnknown):
        client(lambda: CREDENTIAL).check_binding()
    connect.assert_not_called()
    assert not target.exists()


@pytest.mark.parametrize(
    ("size", "valid"),
    [
        (b"0\r\n", True),
        (b"0;\r\n", False),
        (b"0;a=b\r\n", False),
        (b"000;name=value\r\n", False),
        (b"0\n", False),
        (b"0 \r\n", False),
        (b" 0\r\n", False),
        (b"+0\r\n", False),
        (b"-0\r\n", False),
        (b"0x0\r\n", False),
        (b"0;a\rb\r\n", False),
        (b"0;" + b"a" * (64 * 1024) + b"\r\n", False),
    ],
)
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_chunk_size_lines_are_strict(connect, size, valid):
    body = json.dumps(PIN).encode()
    local, peer = socket.socketpair()
    with local, peer, ThreadPoolExecutor(max_workers=1) as pool:
        conn = HTTPConnection("fixture.invalid")
        conn.sock = local
        connect.return_value = conn
        sent = pool.submit(
            peer.sendall,
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n" + f"{len(body):x}\r\n".encode() + body + b"\r\n" + size + b"\r\n",
        )
        store = client(lambda: CREDENTIAL)
        if valid:
            store.check_binding()
        else:
            with pytest.raises(StoreUnknown):
                store.check_binding()
        local.close()
        sent.exception(timeout=3)


@patch("orchestrator.private_proposals.HTTPSConnection")
def test_interrupted_close_delimited_body_is_discarded(connect, monkeypatch):
    # The interrupt reads as a clean EOF. Freeze the clock so that only the
    # record of the fired timer can reject an otherwise complete document.
    monkeypatch.setattr("orchestrator.private_proposals.monotonic", lambda: 1.0)
    # Fire well before the 5 s socket timeout that the frozen clock reports.
    monkeypatch.setattr("orchestrator.private_proposals.Timer", lambda _, fire: threading.Timer(0.1, fire))
    local, peer = socket.socketpair()
    with local, peer:
        peer.sendall(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n\r\n"
            + json.dumps(PIN).encode()
        )
        conn = HTTPConnection("fixture.invalid")
        conn.sock = local
        connect.return_value = conn
        store = run_store(
            SOURCE,
            "wi_x",
            "we_y",
            PIN["binding_id"],
            PIN["source_sha"],
            scope="investigate",
            run_token=lambda: CREDENTIAL,
            deadline=6.0,
        )
        with pytest.raises(StoreUnknown):
            store.check_binding()


@pytest.mark.parametrize("terminal", [b"0\r\n", b"0;\r\n", b"0;x=y\r\n"])
@patch("orchestrator.private_proposals.HTTPSConnection")
def test_version_absence_rejects_a_chunk_extension(connect, terminal):
    body = json.dumps(
        {"code": "proposal_version_absent", "error": "version absent", "details": {"access_confirmed": True}}
    ).encode()
    local, peer = socket.socketpair()
    with local, peer:
        peer.sendall(
            b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n" + f"{len(body):x}\r\n".encode() + body + b"\r\n" + terminal + b"\r\n"
        )
        peer.shutdown(socket.SHUT_WR)
        conn = HTTPConnection("fixture.invalid")
        conn.sock = local
        binding = Mock()
        binding.getresponse.return_value = reply(200, json.dumps(PIN).encode())
        connect.side_effect = [binding, conn]
        store = client(lambda: CREDENTIAL)
        if terminal == b"0\r\n":
            assert store.read(1) is None
        else:
            with pytest.raises(StoreUnknown):
                store.read(1)
