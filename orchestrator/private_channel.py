"""One authenticated metadata exchange per fresh connection. No listener or retries."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import ssl
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from orchestrator.private_dispatch import JobRetirementRequired
from orchestrator.private_metadata import Action, ProposalRef, WriteIntent
from orchestrator.proposal_store import StoreUnknown

type Result = str | WriteIntent | ProposalRef

if TYPE_CHECKING:
    from orchestrator.private_dispatch import InvestigationDispatcher

# Fixed lengths bound memory before parsing. No fields for paths, URLs or diagnostics.
_ACTIONS: tuple[Action, ...] = ("pin", "prepare", "publish", "reconcile")
_REQUEST = struct.Struct("!32s16sB32sQ32s")
_REPLY = struct.Struct("!32s32s")
_EMPTY = bytes(32)


@dataclass(frozen=True)
class Identity:
    certificate: Path
    key: Path
    peer_der: bytes

    def context(self, *, server: bool) -> ssl.SSLContext:
        # Trust only the independently provisioned peer leaf for this route.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = False  # Exact peer DER is checked before application I/O.
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        ctx.load_verify_locations(cadata=self.peer_der)
        ctx.load_cert_chain(self.certificate, self.key)
        return ctx

    def connect(self, raw: socket.socket, *, server: bool) -> ssl.SSLSocket:
        ctx = self.context(server=server)
        raw.settimeout(5)
        channel = ctx.wrap_socket(raw, server_side=server)
        if channel.getpeercert(binary_form=True) != self.peer_der:
            channel.close()
            raise StoreUnknown()
        return channel


def _read(channel: ssl.SSLSocket, size: int) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + 5
    while len(data) < size:
        channel.settimeout(max(0.0, deadline - time.monotonic()))
        block = channel.recv(size - len(data))
        if not block:
            raise StoreUnknown()
        data.extend(block)
    return bytes(data)


def _hash(value: str, prefix: str = "") -> bytes:
    if type(value) is not str or not re.fullmatch(prefix + "[0-9a-f]{64}", value):
        raise StoreUnknown()
    return bytes.fromhex(value.removeprefix(prefix))


@dataclass(frozen=True)
class Route:
    namespace: str
    workflow: str
    job_uid: str

    def fingerprint(self) -> bytes:
        fields = (self.namespace, self.workflow, self.job_uid)
        if not all(type(x) is str and x.strip() for x in fields):
            raise StoreUnknown()
        return hashlib.sha256(b"private-v1/" + json.dumps(fields).encode()).digest()


@dataclass(frozen=True)
class RemoteInvestigation:
    route: Route
    identity: Identity
    dial: Callable[[], socket.socket]

    def __call__(
        self, namespace: str, workflow: str, run: str, action: Action, source: str, base: int, digest: str
    ) -> Result:
        try:
            if (namespace, workflow) != (self.route.namespace, self.route.workflow):
                raise StoreUnknown()
            uid = UUID(run)
            if not uid.int or str(uid) != run or type(base) is not int or not 0 <= base < 2**63 - 1:
                raise StoreUnknown()
            if (action == "pin" and (source != "" or base)) or (action in ("pin", "prepare") and digest != ""):
                raise StoreUnknown()
            request = _REQUEST.pack(
                self.route.fingerprint(),
                uid.bytes,
                _ACTIONS.index(action),
                _EMPTY if action == "pin" else _hash(source),
                base,
                _EMPTY if action in ("pin", "prepare") else _hash(digest, "sha256:"),
            )
            with self.dial() as raw, self.identity.connect(raw, server=False) as channel:
                channel.sendall(request)
                tag, value = _REPLY.unpack(_read(channel, _REPLY.size))
            if tag != hashlib.sha256(request).digest():
                raise StoreUnknown()
            if action == "pin":
                return value.hex()
            if action == "prepare":
                return WriteIntent(source, base, "sha256:" + value.hex())
            if value == _hash(digest, "sha256:"):
                return ProposalRef(source, base + 1, digest)
        except Exception:  # noqa: BLE001, S110 -- keep transport errors outside workflow history
            pass
        raise StoreUnknown("private proposal unavailable")


def serve_once(raw: socket.socket, identity: Identity, dispatch: InvestigationDispatcher) -> bool:
    """Close without a reply on any failure. Never transmit exception text.

    JobRetirementRequired still reaches the job's trusted launcher.
    """
    retire = False
    try:
        with raw, identity.connect(raw, server=True) as channel:
            route = Route(*dispatch.address)
            request = _read(channel, _REQUEST.size)
            tag, run, index, src, base, doc = _REQUEST.unpack(request)
            action = _ACTIONS[index]
            if tag != route.fingerprint() or not any(run) or base >= 2**63 - 1:
                return False
            if (action == "pin" and (src != _EMPTY or base)) or (action in ("pin", "prepare") and doc != _EMPTY):
                return False
            source = "" if action == "pin" else src.hex()
            digest = "" if action in ("pin", "prepare") else "sha256:" + doc.hex()
            try:
                result = dispatch(route.namespace, route.workflow, str(UUID(bytes=run)), action, source, base, digest)
            except JobRetirementRequired:
                # Keep the decision outside both socket context managers.
                retire = True
                raise
            if action == "pin" and type(result) is str:
                value = _hash(result)
            elif action == "prepare" and type(result) is WriteIntent:
                if type(result.base) is not int or (result.source_digest, result.base) != (source, base):
                    return False
                value = _hash(result.content_digest, "sha256:")
            elif action in ("publish", "reconcile") and type(result) is ProposalRef:
                if type(result.version) is not int or result != ProposalRef(source, base + 1, digest):
                    return False
                value = doc
            else:
                return False
            channel.sendall(_REPLY.pack(hashlib.sha256(request).digest(), value))
            return True
    except JobRetirementRequired:
        raise
    except Exception:  # noqa: BLE001 -- never forward diagnostics to the caller
        if not retire:
            return False
    if retire:
        raise JobRetirementRequired("private job must be retired") from None
    return False
