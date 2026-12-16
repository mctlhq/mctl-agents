"""Loopback TLS fixture for the Temporal authority's API lookup."""

import asyncio
import hashlib
import json
import struct
from dataclasses import asdict, replace
from uuid import UUID

import pytest

from orchestrator.private_grant import ApiGrantLookup
from orchestrator.proposal_store import StoreUnknown
from tests.test_private_admission import FIRST, GRANT, NEXT, ROUTE
from tests.test_private_channel import identities


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "peer",
        "caller",
        "protocol",
        "truncated",
        "oversize",
        "replay",
        "unexpected",
        "route",
        "run",
        "first",
        "queue",
        "digest",
        "duplicate",
        "empty",
        "revoked",
    ],
)
async def test_authenticated_lookup(tmp_path, fault):
    wrong = {"peer": "job", "caller": "worker"}.get(fault)
    client, server = identities(tmp_path, wrong)
    ctx = server.context(server=True)
    if fault != "protocol":
        ctx.set_alpn_protocols(["mctl-source-grant/1"])
    queries = []

    async def handle(reader, writer):
        try:
            req = await reader.readexactly(48)
            queries.append(req)
            data = asdict(GRANT)
            if fault == "unexpected":
                data["unexpected"] = "private"
            elif fault == "route":
                data["route"]["job_uid"] = "other"
            elif fault == "run":
                data["run"] = FIRST
            elif fault == "first":
                data["first_run"] = "invalid"
            elif fault == "queue":
                data["task_queue"] = "bad\nqueue"
            elif fault == "digest":
                data["source_digest"] = "a" * 63
            elif fault == "revoked" and len(queries) == 2:
                return
            raw = json.dumps(data).encode()
            if fault == "duplicate":
                raw = b'{"task_queue":"other",' + raw[1:]
            if fault == "empty":
                raw = b""
            tag = hashlib.sha256(queries[0] if fault == "replay" else req).digest()
            header = struct.pack("!32sI", tag, 8193 if fault == "oversize" else len(raw))
            writer.write(header + (raw[:-1] if fault == "truncated" else raw))
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx) as listener:
        api = ApiGrantLookup(ROUTE, client, "127.0.0.1", listener.sockets[0].getsockname()[1])
        with pytest.raises(StoreUnknown):
            await api(replace(ROUTE, job_uid="another"), NEXT)
        with pytest.raises(StoreUnknown):
            await api(ROUTE, "bad")
        assert not queries
        if fault in ("ok", "replay", "revoked"):
            assert await api(ROUTE, NEXT) == GRANT
        if fault == "ok":
            assert await api(ROUTE, NEXT) == GRANT
        else:
            with pytest.raises(StoreUnknown, match=r"^private proposal unavailable$") as exc:
                await api(ROUTE, NEXT)
            assert exc.value.__context__ is None
        if fault in ("ok", "replay", "revoked"):
            assert len(queries) == 2 and queries[0] != queries[1]
        if fault in ("peer", "caller", "protocol"):
            assert not queries
        else:
            assert queries and all(q[:16] == UUID(NEXT).bytes for q in queries)
