"""S3 wire adapter. No workflow registration, implicit credential or public fallback.

Only the caller that has already classified the run may supply its immutable
source identity and a run-scoped transport. No HTTP redirects or retries are
part of this interface. A lost write response requires explicit reconciliation.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import ssl
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.client import HTTPResponse, HTTPSConnection
from socket import SHUT_RDWR, SOCK_STREAM, getaddrinfo, socket
from threading import BoundedSemaphore, Thread, Timer
from time import monotonic
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from orchestrator.proposal_state import PROPOSAL_DIGEST_FILES, content_digest_of
from orchestrator.proposal_store import BindingState, GitHubGitopsStore, SourceBinding, StoreUnknown
from orchestrator.temporal.issue_ref import parse_issue_url

if TYPE_CHECKING:
    from orchestrator.run_token import RunToken

_ORIGIN = "https://api.mctl.ai/api/v1"
_HOST = "api.mctl.ai"
_DNS_SLOTS = BoundedSemaphore(8)
_CAP = 360 * 1024
_LIMIT = 2**63 - 1
_LINE = 64 * 1024
Transport = Callable[[str, str, bytes | None], tuple[int, bytes]]


def _require(ok: bool) -> None:
    if not ok:
        raise StoreUnknown("private proposal unavailable")


class _APIResponse(HTTPResponse):
    def _read_next_chunk_size(self) -> int:
        # CPython 3.12 also accepts a bare LF, signs, spaces, 0x prefixes and
        # arbitrary extensions. The API sends none.
        _require(self.fp is not None)
        line = self.fp.readline(_LINE + 1)
        match = re.fullmatch(rb"([0-9A-Fa-f]+)\r\n", line)
        if len(line) > _LINE or match is None:
            raise StoreUnknown("private proposal unavailable")
        return int(match[1], 16)

    def _get_chunk_left(self) -> int | None:
        # CPython 3.12 otherwise discards two arbitrary bytes after a chunk.
        if self.chunk_left == 0:
            _require(self.fp is not None and self.fp.read(2) == b"\r\n")
            self.chunk_left = None
        left: int | None = super()._get_chunk_left()  # type: ignore[misc]
        return left

    def _read_and_discard_trailer(self) -> None:
        # CPython 3.12 accepts EOF instead of the terminating blank line.
        # The proposal API never uses trailers. Require its exact delimiter.
        _require(self.fp is not None and self.fp.readline(3) == b"\r\n")


def _addresses(remaining: Callable[[], float]) -> list[tuple[int, int, int, str, Any]]:
    # getaddrinfo has no timeout. A late resolver only holds a local address
    # list and a slot. It cannot open a connection or access the request.
    addresses: list[tuple[int, int, int, str, Any]] = []

    def lookup() -> None:
        try:
            addresses.extend(getaddrinfo(_HOST, 443, type=SOCK_STREAM))
        except OSError:
            pass
        finally:
            _DNS_SLOTS.release()

    resolver = Thread(target=lookup, daemon=True)
    _require(_DNS_SLOTS.acquire(timeout=remaining()))
    try:
        resolver.start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise
    resolver.join(timeout=remaining())
    _require(not resolver.is_alive() and bool(addresses))
    return addresses


def _dial_api(remaining: Callable[[], float]) -> ssl.SSLSocket:
    # HTTPSConnection.connect carries its initial timeout across DNS, each
    # address and the TLS handshake. Recompute it before every blocking step.
    _require(not os.getenv("SSLKEYLOGFILE"))
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    for family, kind, proto, _, address in _addresses(remaining):
        with socket(family, kind, proto) as raw:
            raw.settimeout(remaining())
            try:
                raw.connect(address)
            except OSError:
                continue
            raw.settimeout(remaining())
            return context.wrap_socket(raw, server_hostname=_HOST, suppress_ragged_eofs=False)
    raise StoreUnknown()


@contextmanager
def _bounded_io(conn: HTTPSConnection, remaining: Callable[[], float]) -> Iterator[socket]:
    """Interrupt the underlying descriptor even inside a multi-read HTTP parser."""
    conn.response_class = _APIResponse
    if conn.sock is None:
        conn.sock = _dial_api(remaining)
    sock = conn.sock
    expired = False

    def interrupt() -> None:
        nonlocal expired
        expired = True
        # Keep TLS handling in the requesting thread. A close-delimited
        # response may already own the last reference to the descriptor.
        with suppress(OSError):
            socket.shutdown(sock, SHUT_RDWR)

    timer = Timer(remaining(), interrupt)
    timer.start()
    try:
        sock.settimeout(remaining())
        yield sock
    finally:
        timer.cancel()
        timer.join()
    _require(not expired)
    remaining()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def proposal_digest(files: dict[str, bytes]) -> str:
    _require(set(PROPOSAL_DIGEST_FILES[:3]) <= files.keys() <= set(PROPOSAL_DIGEST_FILES))
    _require(all(type(data) is bytes for data in files.values()))
    _require(sum(map(len, files.values())) <= 256 * 1024)
    for data in files.values():
        try:
            data.decode("utf-8")
        except UnicodeError:
            raise StoreUnknown("invalid proposal bytes") from None
    return content_digest_of({name: files.get(name) for name in PROPOSAL_DIGEST_FILES})


@dataclass(frozen=True, slots=True, repr=False)
class Version:
    version: int
    status: str
    digest: str
    files: Mapping[str, bytes]


@dataclass(frozen=True, slots=True, repr=False)
class MctlApiStore:
    source: SourceBinding
    item: str
    execution: str
    binding_id: str
    sha: str
    transport: Transport = field(compare=False)
    scope: Literal["investigate", "implement"] = field(default="investigate", kw_only=True)

    def __post_init__(self) -> None:
        _require(self.source.state is BindingState.BOUND and callable(self.transport))
        _require(self.scope in ("investigate", "implement"))
        _require(self.sha != "0" * 40)
        try:
            issue = parse_issue_url(self.source.issue_url)
        except (TypeError, ValueError):
            raise StoreUnknown("invalid source") from None
        _require(issue.repo not in {".", ".."} and not issue.number.startswith("0"))
        for value, pattern in (
            (self.item, r"wi_[A-Za-z0-9_-]{1,128}"),
            (self.execution, r"we_[A-Za-z0-9_-]{1,128}"),
            (self.binding_id, r"sb_[a-f0-9]{16}"),
            (self.sha, r"[a-f0-9]{40}"),
        ):
            _require(isinstance(value, str) and re.fullmatch(pattern, value) is not None)

    def _request(self, suffix: str, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
        url = f"{_ORIGIN}/work-items/{self.item}/executions/{self.execution}/{suffix}"
        try:
            status, raw = self.transport("GET" if body is None else "POST", url, body)
            _require(type(status) is int and type(raw) is bytes and len(raw) <= _CAP)
            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            _require(isinstance(obj, dict))
            return status, obj
        except Exception:  # noqa: BLE001, S110 -- never carry a transport diagnostic into a workflow
            pass
        raise StoreUnknown("private proposal unavailable")

    def check_binding(self) -> None:
        status, source = self._request("source-binding")
        _require(
            status == 200
            and source.get("issue_url") == self.source.issue_url
            and source.get("work_item_id") == self.item
            and source.get("binding_id") == self.binding_id
            and source.get("source_sha") == self.sha
        )

    def read(self, version: int | None = None) -> Version | None:
        """None input means latest. Only an authorized exact miss returns None."""
        _require(version is None or (type(version) is int and 0 < version <= _LIMIT))
        self.check_binding()
        status, obj = self._request(f"proposals/{self.binding_id}/{version or 'latest'}")
        if (
            status == 404
            and version is not None
            and obj
            == {"code": "proposal_version_absent", "error": "version absent", "details": {"access_confirmed": True}}
            and obj["details"]["access_confirmed"] is True
        ):
            return None
        _require(status == 200 and set(obj) == {"binding_id", "version", "status", "content_digest", "files"})
        n = obj["version"]
        _require(type(n) is int and 0 < n <= _LIMIT and (version is None or version == n))
        _require(obj["binding_id"] == self.binding_id and obj["status"] in ("proposed", "accepted", "rejected"))
        _require(self.scope == "investigate" or obj["status"] == "accepted")
        _require(isinstance(obj["files"], dict))
        files: dict[str, bytes] = {}
        for key, value in obj["files"].items():
            _require(isinstance(value, str))
            try:
                data = base64.b64decode(value, validate=True)
            except ValueError:
                raise StoreUnknown("invalid proposal encoding") from None
            _require(base64.b64encode(data).decode("ascii") == value)
            files[key] = data
        digest = proposal_digest(files)
        _require(obj["content_digest"] == digest)
        return Version(n, obj["status"], digest, MappingProxyType(files))

    def reconcile_publish(self, base: int, expected_digest: str) -> Version:
        """Confirm a previously attempted write from its pre-recorded intent.

        Never resubmit, even after a miss. Only an identical, still pending
        head can resume normal review. Decisions require separate handling.
        """
        _require(self.scope == "investigate" and type(base) is int and 0 <= base < _LIMIT)
        _require(type(expected_digest) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", expected_digest) is not None)
        head = self.read()
        if head is None or head.version != base + 1 or head.digest != expected_digest or head.status != "proposed":
            raise StoreUnknown("private proposal unavailable")
        return head

    def publish(self, base: int, content: Mapping[str, bytes]) -> Version:
        _require(self.scope == "investigate" and type(base) is int and 0 <= base < _LIMIT)
        files = dict(content)
        digest = proposal_digest(files)
        body = json.dumps(
            {
                "base_version": base,
                "content_digest": digest,
                "files": {k: base64.b64encode(v).decode("ascii") for k, v in files.items()},
            },
            separators=(",", ":"),
        ).encode()
        _require(len(body) <= _CAP)
        self.check_binding()
        status, obj = self._request(f"proposals/{self.binding_id}", body)
        _require(
            status == 201
            and type(obj.get("version")) is int
            and obj
            == {
                "binding_id": self.binding_id,
                "version": base + 1,
                "status": "proposed",
                "content_digest": digest,
            }
        )
        return Version(base + 1, "proposed", digest, MappingProxyType(files))


def select_store(source: SourceBinding, private: MctlApiStore | None) -> GitHubGitopsStore | MctlApiStore:
    """Select from the loop's pinned classification, never from an HTTP miss."""
    if source.state is BindingState.UNBOUND and private is None:
        return GitHubGitopsStore(source)
    if source.state is BindingState.BOUND and isinstance(private, MctlApiStore) and private.source == source:
        return private
    raise StoreUnknown("unresolved proposal store")


def run_store(
    source: SourceBinding,
    item: str,
    execution: str,
    binding_id: str,
    sha: str,
    *,
    scope: Literal["investigate", "implement"],
    run_token: Callable[[], RunToken],
    deadline: float | None = None,
) -> MctlApiStore:
    """Build inside the isolated job. Keep credentials and transport out of workflow history.

    Read the current exchange result on each request to support rotation. S2 authenticates
    the token and authorizes its execution and scope on every operation.
    """
    _require(callable(run_token) and scope in ("investigate", "implement"))
    base = f"{_ORIGIN}/work-items/{item}/executions/{execution}/"
    proposals = f"{base}proposals/{binding_id}"

    def send(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        end = monotonic() + 10.0
        if deadline is not None:
            _require(type(deadline) in (int, float) and math.isfinite(deadline))
            end = min(end, deadline)

        def timeout() -> float:
            left = end - monotonic()
            _require(left > 0)
            return left

        if method == "GET":
            _require(
                body is None
                and (
                    url == base + "source-binding"
                    or re.fullmatch(re.escape(proposals) + r"/(?:latest|[1-9][0-9]{0,18})", url) is not None
                )
            )
        else:
            _require(
                scope == "investigate"
                and method == "POST"
                and url == proposals
                and type(body) is bytes
                and len(body) <= _CAP
            )
        try:
            timeout()
            credential = run_token()
            _require(
                credential.scope == scope
                and credential.execution_id == execution
                and credential.grant_id == ""
                and re.fullmatch(r"art_[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", credential.token_id) is not None
                and datetime.fromisoformat(credential.expires_at) > datetime.now(UTC)
            )
            token = credential.token
            # S2 issues 32 random bytes as unpadded base64url. Last two bits must be zero.
            _require(type(token) is str and re.fullmatch(r"art_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", token) is not None)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            # One direct TLS connection. No ambient proxy, cookie jar, redirect or retry.
            _require(not os.getenv("SSLKEYLOGFILE"))
            with closing(HTTPSConnection(_HOST, timeout=timeout())) as conn, _bounded_io(conn, timeout) as sock:
                conn.request(method, url.removeprefix("https://api.mctl.ai"), body, headers)
                sock.settimeout(timeout())
                with conn.getresponse() as response:
                    _require(response.status in ((200, 404) if method == "GET" else (201,)))
                    _require(response.headers.get_content_type() == "application/json")
                    _require(response.getheader("Content-Encoding", "identity") == "identity")
                    lengths = [v.strip(" \t") for v in response.headers.get_all("Content-Length", [])]
                    encodings = response.headers.get_all("Transfer-Encoding", [])
                    _require(
                        not encodings
                        or (
                            not lengths
                            and len(encodings) == 1
                            and encodings[0].lower() == "chunked"
                            and response.chunked
                        )
                    )
                    _require(
                        not lengths
                        or (
                            len(lengths) == 1
                            and re.fullmatch(r"[0-9]+", lengths[0]) is not None
                            and str(response.length) == (lengths[0].lstrip("0") or "0")
                        )
                    )
                    size = response.length
                    _require(size is None or size <= _CAP)
                    # Recheck between reads, including ordinary proposal calls.
                    # The last fixed-length read can close the descriptor.
                    data = bytearray()
                    while len(data) <= _CAP and (size is None or len(data) < size):
                        sock.settimeout(timeout())
                        part = response.read1(min(64 * 1024, _CAP + 1 - len(data)))
                        if not part:
                            break
                        data.extend(part)
                    timeout()
                    raw = bytes(data)
                    _require(len(raw) <= _CAP and (size is None or size == len(raw)))
                    return response.status, raw
        except Exception:  # noqa: BLE001, S110 -- suppress credential and protocol diagnostics
            pass
        raise StoreUnknown("private proposal unavailable")

    return MctlApiStore(source, item, execution, binding_id, sha, send, scope=scope)
