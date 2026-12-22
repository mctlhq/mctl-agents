"""Mutual TLS with fresh synthetic identities and local sockets only."""

from __future__ import annotations

import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from orchestrator.private_channel import Identity, RemoteInvestigation, Route, serve_once
from orchestrator.private_metadata import ProposalRef, WriteIntent
from orchestrator.proposal_store import StoreUnknown


def certificate(root, name):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    path = root / name
    path.mkdir(mode=0o700)
    (path / "cert").write_bytes(cert.public_bytes(pem))
    (path / "key").write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert.public_bytes(serialization.Encoding.DER)


def identities(root, wrong=None):
    worker = certificate(root, "worker")
    job = certificate(root, "job")
    if wrong == "worker":
        worker = certificate(root, "other")
    if wrong == "job":
        job = certificate(root, "other")
    client = Identity(root / "worker/cert", root / "worker/key", job)
    server = Identity(root / "job/cert", root / "job/key", worker)
    return client, server


@contextmanager
def channel(root, dispatch, wrong=None):
    client, server = identities(root, wrong)
    route = Route(*dispatch.address)
    with ThreadPoolExecutor(max_workers=1) as pool:

        def dial():
            local, remote = socket.socketpair()
            pool.submit(serve_once, remote, server, dispatch)
            return local

        yield RemoteInvestigation(route, client, dial)


def call(remote, action="pin", source="", base=0, digest=""):
    return remote("default", "workflow", str(uuid4()), action, source, base, digest)


@pytest.mark.parametrize("wrong", ["job", "worker", "route"])
def test_wrong_peer_or_job_never_dispatches(tmp_path, wrong):
    dispatch = Mock(address=("default", "workflow", "job"))
    with channel(tmp_path, dispatch, wrong) as remote:
        if wrong == "route":
            remote = replace(remote, route=replace(remote.route, job_uid="another"))
        with pytest.raises(StoreUnknown):
            call(remote)
    dispatch.assert_not_called()


def test_no_dial_on_invalid_input():
    remote = RemoteInvestigation(Route("default", "workflow", "job"), Mock(), Mock())
    for args in [("pin", "x"), ("prepare", "a" * 64, False), ("publish", "a" * 64, 0, "private"), ("other", "a" * 64)]:
        with pytest.raises(StoreUnknown):
            call(remote, *args)
    remote.dial.assert_not_called()


def test_bad_result_and_diagnostics_are_suppressed(tmp_path):
    pin = "b" * 64
    doc = "sha256:" + "c" * 64
    dispatch = Mock(
        address=("default", "workflow", "job"),
        side_effect=[RuntimeError("private"), "private", WriteIntent(pin, 1, doc), ProposalRef(pin, 2, doc)],
    )
    with channel(tmp_path, dispatch) as remote:
        for args in [(), (), ("prepare", pin), ("publish", pin, 0, doc)]:
            with pytest.raises(StoreUnknown) as err:
                call(remote, *args)
            assert str(err.value) == "private proposal unavailable"
            assert err.value.__context__ is None
    assert dispatch.call_count == 4


@pytest.mark.parametrize("reply", [b"", b"x" * 63, b"x" * 64])
def test_truncated_or_unrelated_response(tmp_path, reply):
    client, server = identities(tmp_path)
    local, remote = socket.socketpair()

    def respond():
        with remote, server.connect(remote, server=True) as conn:
            request = conn.recv(122)
            assert len(request) == 121
            conn.sendall(reply)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(respond)
        with pytest.raises(StoreUnknown):
            call(RemoteInvestigation(Route("default", "workflow", "job"), client, lambda: local))
        future.result()


@pytest.mark.parametrize("offset", [48, 49, 81, 89])
def test_invalid_command_never_dispatches(tmp_path, offset):
    client, server = identities(tmp_path)
    local, remote = socket.socketpair()
    dispatch = Mock(address=("default", "workflow", "job"))
    frame = bytearray(Route(*dispatch.address).fingerprint() + uuid4().bytes + bytes(73))
    frame[offset] = 255
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(serve_once, remote, server, dispatch)
        with local, client.connect(local, server=False) as conn:
            conn.sendall(frame)
            # TLS may report an abrupt peer close as EOF or a socket error.
            # Any application byte is a failure. Check the server outcome too.
            with suppress(BrokenPipeError, ConnectionResetError):
                assert conn.recv(1) == b""
        assert not future.result()
    dispatch.assert_not_called()
