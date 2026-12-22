"""One authenticated lookup from the Temporal authority to the API per call."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import struct
from dataclasses import dataclass
from uuid import UUID

from orchestrator.private_admission import RunGrant, _uuid
from orchestrator.private_channel import Identity, Route, _hash
from orchestrator.private_proposals import _unique
from orchestrator.proposal_store import StoreUnknown

_PROTOCOL = "mctl-source-grant/1"
_HEADER = struct.Struct("!32sI")


def _decode(raw: bytes, route: Route, run: str) -> RunGrant:
    fields = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    grant = RunGrant(route=Route(**fields.pop("route")), **fields)
    if grant.route != route or grant.run != run or not _uuid(grant.first_run):
        raise StoreUnknown()
    _hash(grant.source_digest)
    for value in (grant.workflow_type, grant.task_queue):
        if (
            type(value) is not str
            or not value
            or len(value.encode()) > 255
            or value != value.strip()
            or not value.isprintable()
        ):
            raise StoreUnknown()
    return grant


@dataclass(frozen=True)
class ApiGrantLookup:
    """Provision separately from the worker and job peers. Never cache grants."""

    route: Route
    identity: Identity
    host: str
    port: int

    async def __call__(self, route: Route, run: str) -> RunGrant:
        # The wire protocol authenticates positive replies only. A close
        # cannot distinguish a revoked grant from a failed transport.
        try:
            async with asyncio.timeout(2):
                if route != self.route or not _uuid(run):
                    raise StoreUnknown()
                route.fingerprint()
                ctx = self.identity.context(server=False)
                ctx.set_alpn_protocols([_PROTOCOL])
                reader, writer = await asyncio.open_connection(
                    self.host, self.port, ssl=ctx, server_hostname="", ssl_shutdown_timeout=0.25
                )
                try:
                    peer = writer.get_extra_info("ssl_object")
                    if peer.selected_alpn_protocol() != _PROTOCOL or peer.getpeercert(True) != self.identity.peer_der:
                        raise StoreUnknown()
                    request = UUID(run).bytes + secrets.token_bytes(32)
                    writer.write(request)
                    await writer.drain()
                    tag, size = _HEADER.unpack(await reader.readexactly(_HEADER.size))
                    if tag != hashlib.sha256(request).digest() or not 0 < size <= 8192:
                        raise StoreUnknown()
                    return _decode(await reader.readexactly(size), route, run)
                finally:
                    writer.close()
                    await writer.wait_closed()
        except Exception:  # noqa: BLE001, S110 -- suppress transport and authorization details
            pass
        raise StoreUnknown("private proposal unavailable")
