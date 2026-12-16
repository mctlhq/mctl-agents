"""Materialize a bound Git tree without running Git or repository code.

Only a trusted staging controller may supply the fresh, private volume and
object reader. The reader must enforce repository authorization, time and byte
limits before buffering. No provider token or Git metadata crosses this boundary.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from orchestrator.private_execution import source_fingerprint
from orchestrator.private_proposals import MctlApiStore
from orchestrator.proposal_store import StoreUnknown

type Kind = Literal["commit", "tree", "blob"]
type Authorize = Callable[[], MctlApiStore]
type ReadObject = Callable[[str, Kind, str, int], bytes]
_MAX_OBJECT = 4 * 1024 * 1024
_MAX_BYTES = 32 * 1024 * 1024
_MAX_ENTRIES = 4096


def _materialize(root: Path, store: MctlApiStore, read: ReadObject, authorize: Authorize) -> None:
    remaining = _MAX_BYTES
    entries = _MAX_ENTRIES

    def load(kind: Kind, oid: str) -> bytes:
        nonlocal remaining, entries
        if entries <= 0 or oid == "0" * 40:
            raise StoreUnknown()
        entries -= 1
        cap = min(remaining, _MAX_OBJECT)
        # The GitHub issue can point to a different repository or provider.
        # Only the trusted reader resolves the sealed binding to a target.
        data = read(store.binding_id, kind, oid, cap)
        # Recheck even after the final read. A changed or revoked grant
        # must stop the walk before using these bytes or fetching a child.
        authorize()
        if type(data) is not bytes or len(data) > cap:
            raise StoreUnknown()
        remaining -= len(data)
        # The S2 binding carries Git SHA-1 object IDs. Authorization is
        # independently checked by the store and trusted repository reader.
        digest = hashlib.sha1(usedforsecurity=False)
        digest.update(f"{kind} {len(data)}\0".encode())
        digest.update(data)
        if digest.hexdigest() != oid:
            raise StoreUnknown()
        return data

    def tree(path: Path, oid: str, depth: int) -> None:
        if depth > 32:
            raise StoreUnknown()
        raw = load("tree", oid)
        cursor = 0
        names = set()
        while cursor < len(raw):
            end = raw.index(b"\0", cursor)
            mode, name = raw[cursor:end].split(b" ", 1)
            if end + 21 > len(raw) or not re.fullmatch(rb"[ -~]{1,200}", name):
                raise StoreUnknown()
            normalized = name.lower()
            if (
                normalized in names
                or normalized in (b".", b"..", b".git")
                or name.endswith((b".", b" "))
                or any(c in name for c in (b"/", b"\\", b":"))
            ):
                raise StoreUnknown()
            names.add(normalized)
            child = path / name.decode("ascii")
            target = raw[end + 1 : end + 21].hex()
            cursor = end + 21
            if mode == b"40000":
                child.mkdir(mode=0o700)
                tree(child, target, depth + 1)
            elif mode in (b"100644", b"100755"):
                data = load("blob", target)
                with child.open("xb") as f:
                    f.write(data)
                child.chmod(0o400)
            else:
                raise StoreUnknown()

    header = load("commit", store.sha).partition(b"\n")[0]
    if not re.fullmatch(rb"tree [0-9a-f]{40}", header):
        raise StoreUnknown()
    tree(root, header[5:].decode("ascii"), 0)


@contextmanager
def private_checkout(
    volume: Path, resolve: Authorize, workflow: str, fingerprint: str, read: ReadObject
) -> Iterator[Path]:
    """Stage before starting a producer. Expose only a read-only mount of the result."""

    def authorize() -> MctlApiStore:
        current = resolve()
        if source_fingerprint(current, workflow) != fingerprint:
            raise StoreUnknown()
        current.check_binding()
        return current

    with TemporaryDirectory(dir=volume) as staging:
        root = Path(staging)
        try:
            _materialize(root, authorize(), read, authorize)
            authorize()
        except Exception:  # noqa: BLE001, S110 -- never propagate repo names, object data or provider diagnostics
            pass
        else:
            yield root
            return
        raise StoreUnknown("private checkout unavailable")
