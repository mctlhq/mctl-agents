"""Private proposal operations for a single isolated job, never the control worker.

The runner supplies a trusted per-execution volume and stops the producer
before preparing a snapshot. No credential is supplied to the producer.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator.private_metadata import Action, ProposalRef, WriteIntent
from orchestrator.private_proposals import MctlApiStore, proposal_digest
from orchestrator.proposal_state import PROPOSAL_DIGEST_FILES
from orchestrator.proposal_store import StoreUnknown
from orchestrator.temporal.issue_ref import workflow_id_for


def source_fingerprint(store: MctlApiStore, workflow: str) -> str:
    if not isinstance(store, MctlApiStore) or workflow_id_for(store.source.issue_url) != workflow:
        raise StoreUnknown()
    fields = [store.source.issue_url, store.item, store.execution, store.binding_id, store.sha]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _snapshot(fd: int, path: Path) -> dict[str, bytes]:
    root = os.fstat(fd)
    if not os.path.samestat(root, path.lstat()) or root.st_nlink == 0:
        raise StoreUnknown()
    names = set()
    with os.scandir(fd) as entries:
        for candidate in entries:
            if candidate.name not in PROPOSAL_DIGEST_FILES or candidate.name in names:
                raise StoreUnknown()
            names.add(candidate.name)
    if not set(PROPOSAL_DIGEST_FILES[:3]) <= names <= set(PROPOSAL_DIGEST_FILES):
        raise StoreUnknown()
    files = {}
    remaining = 256 * 1024
    for name in sorted(names):
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_dev != root.st_dev:
            raise StoreUnknown()
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(handle, "rb") as stream:
            if not os.path.samestat(entry, os.fstat(handle)) or entry.st_size > remaining:
                raise StoreUnknown()
            data = stream.read(remaining + 1)
            after = os.fstat(handle)
            if len(data) != entry.st_size or after.st_nlink != 1 or after.st_ctime_ns != entry.st_ctime_ns:
                raise StoreUnknown()
            remaining -= len(data)
            files[name] = data
    if root.st_ctime_ns != os.fstat(fd).st_ctime_ns or not os.path.samestat(root, path.lstat()):
        raise StoreUnknown()
    return files


def _scratch_io[T](operation: Callable[[], T]) -> T:
    try:
        return operation()
    except (OSError, ValueError):
        pass
    raise StoreUnknown("private workspace unavailable")


@contextmanager
def scratch_directory(volume: Path) -> Iterator[Path]:
    # Keep caller exceptions outside the filesystem error boundary.
    staging = _scratch_io(lambda: TemporaryDirectory(dir=volume))
    try:
        yield Path(staging.name)
    finally:
        _scratch_io(staging.cleanup)


@contextmanager
def private_output(volume: Path) -> Iterator[tuple[Path, Callable[[], dict[str, bytes]]]]:
    """Create before starting the producer. Only expose the output subdirectory."""
    with scratch_directory(volume) as wrapper:
        output = wrapper / "output"
        _scratch_io(lambda: output.mkdir(mode=0o700))
        fd = _scratch_io(lambda: os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
        try:

            def read() -> dict[str, bytes]:
                try:
                    return _snapshot(fd, output)
                except (OSError, ValueError):
                    raise StoreUnknown("private proposal unavailable") from None

            yield output, read
        finally:
            _scratch_io(lambda: os.close(fd))


def investigate(
    store: MctlApiStore,
    staged: Callable[[], dict[str, bytes]],
    workflow: str,
    action: Action,
    source: str,
    base: int,
    digest: str,
) -> str | WriteIntent | ProposalRef:
    """Handle one authorized command inside the investigator's isolated job."""
    if store.scope != "investigate":
        raise StoreUnknown()
    identity = source_fingerprint(store, workflow)
    if action == "pin":
        store.check_binding()
        return identity
    if identity != source or type(base) is not int or not 0 <= base < 2**63 - 1:
        raise StoreUnknown()
    if action == "reconcile":
        head = store.reconcile_publish(base, digest)
    elif action in ("prepare", "publish"):
        store.check_binding()
        files = dict(staged())
        observed = proposal_digest(files)
        if action == "prepare":
            return WriteIntent(identity, base, observed)
        if observed != digest:
            raise StoreUnknown()
        head = store.publish(base, files)
    else:
        raise StoreUnknown()
    return ProposalRef(identity, head.version, head.digest)


def accepted_files(store: MctlApiStore, workflow: str, ref: ProposalRef) -> Mapping[str, bytes]:
    """Use only in the independently authorized implementer job."""
    if (
        store.scope != "implement"
        or source_fingerprint(store, workflow) != ref.source_digest
        or type(ref.version) is not int
    ):
        raise StoreUnknown()
    head = store.read()
    if not head or head.status != "accepted" or head.version != ref.version or head.digest != ref.content_digest:
        raise StoreUnknown()
    return head.files
