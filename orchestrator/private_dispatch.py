"""Command handler for one admitted investigation inside one isolated Argo job.

The trusted launcher supplies a fresh, producer-inaccessible control directory
on the job's ephemeral volume. Keep it across process restarts. Never recreate
it to retry a lost job. Only S2 and the recorded workflow intent survive the job.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from orchestrator.private_execution import investigate, source_fingerprint
from orchestrator.private_metadata import Action, ProposalRef, WriteIntent
from orchestrator.private_proposals import MctlApiStore
from orchestrator.proposal_store import StoreUnknown

type Authorize = Callable[[str, str, str, str], MctlApiStore]


class JobRetirementRequired(StoreUnknown):
    """Denial could not be persisted. The trusted launcher must retire the job."""


def _seal(*fields: str | int) -> bytes:
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).digest()


def _claim(fd: int, name: str, expected: bytes, *, create: bool, durable: bool = False) -> bool:
    """One winner across processes. A partial or conflicting record must park."""
    if create:
        try:
            new = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        except FileExistsError:
            pass
        else:
            try:
                if os.write(new, expected) != len(expected):
                    raise StoreUnknown()
                os.fsync(new)
            finally:
                os.close(new)
            # Persist the directory entry before any outbound write.
            # A failed sync consumes this attempt and must park the job.
            os.fsync(fd)
            return True
    # An earlier creator may have failed either sync after a complete write.
    durable = durable or create
    existing = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        _validate(existing, expected)
        if durable:
            # A concurrent creator may not have synced this marker yet.
            # Never report a denial as persisted on its word alone.
            os.fsync(existing)
    finally:
        os.close(existing)
    if durable:
        os.fsync(fd)
    return False


def _validate(record: int, expected: bytes) -> None:
    info = os.fstat(record)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
        or info.st_size != len(expected)
    ):
        raise StoreUnknown()
    data = bytearray()
    while len(data) < len(expected):
        chunk = os.read(record, len(expected) - len(data))
        if not chunk:
            raise OSError("incomplete control record")
        data.extend(chunk)
    if data != expected or os.fstat(record).st_size != len(expected):
        raise StoreUnknown()


def _park(fd: int, seal: bytes, retired: threading.Event) -> None:
    try:
        _claim(fd, "parked", seal, create=True, durable=True)
    except (OSError, StoreUnknown):
        # No free inode, an inaccessible intent, or a short write that left
        # an unsynced marker. Retire the already open control directory and
        # check this mode even when running as root.
        try:
            os.fchmod(fd, 0o500)
            os.fsync(fd)
        except OSError:
            # Nothing on the volume is guaranteed to deny a later delivery.
            # Latch this handler and tell the launcher, unlike a plain denial.
            retired.set()
            raise JobRetirementRequired("private job must be retired") from None
        raise


def _check_mode(fd: int, mode: int, retired: threading.Event) -> None:
    if mode & stat.S_IWUSR:
        return
    # A concurrent fallback may have changed permissions but not synced yet.
    try:
        os.fsync(fd)
    except OSError:
        retired.set()
        raise JobRetirementRequired("private job must be retired") from None
    raise StoreUnknown()


def _require_open(fd: int, retired: threading.Event) -> None:
    _check_mode(fd, os.fstat(fd).st_mode, retired)
    if retired.is_set():
        raise StoreUnknown()
    try:
        marker = os.open("parked", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return
    try:
        # A visible marker may belong to a handler that has not synced it yet.
        os.fsync(marker)
    finally:
        os.close(marker)
    os.fsync(fd)
    raise StoreUnknown()


def _consume(fd: int, seal: bytes, retired: threading.Event) -> bool:
    # One decision at a time, including parking when the intent cannot be
    # opened. The control directory is already open, so lock that.
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        _park(fd, seal, retired)
        raise
    try:
        return _decide(fd, seal, retired)
    finally:
        # Closing the descriptor releases the lock if this fails.
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


def _decide(fd: int, seal: bytes, retired: threading.Event) -> bool:
    # Burn the existing intent before allocating another inode. If the
    # volume is full during early reconciliation, even a restarted handler
    # must not treat a missing attempt record as permission to publish.
    try:
        intent = os.open("intent", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError:
        _park(fd, seal, retired)
        raise
    try:
        try:
            _require_open(fd, retired)
            _validate(intent, seal)
            mode = stat.S_IMODE(os.fstat(intent).st_mode)
            if mode == 0o400:
                os.fsync(intent)
                return _claim(fd, "attempt", seal, create=False, durable=True)
            if mode != 0o600:
                raise StoreUnknown()
            os.fchmod(intent, 0o400)
            os.fsync(intent)
        except OSError:
            # An I/O fault is never evidence of a publication attempt.
            # Preserve the denial separately, without repairing lost history.
            _park(fd, seal, retired)
            raise
        claimed = _claim(fd, "attempt", seal, create=True)
        # A caller that could not take the lock parks without it.
        _require_open(fd, retired)
        return claimed
    finally:
        # Cleanup must not turn a required job retirement into a retryable denial.
        with suppress(OSError):
            os.close(intent)


class InvestigationDispatcher:
    """Authorize each Temporal run against the same immutable job UID.

    authorize must check an independent admission record and return only an
    investigation-scoped store. A successor run is never trusted by inheritance.
    """

    def __init__(
        self,
        namespace: str,
        workflow: str,
        job_uid: str,
        control: Path,
        authorize: Authorize,
        staged: Callable[[], dict[str, bytes]],
    ) -> None:
        if not all(type(x) is str and x.strip() for x in (namespace, workflow, job_uid)):
            raise StoreUnknown()
        self._namespace = namespace
        self._workflow = workflow
        self._job_uid = job_uid
        self._control = control
        try:
            self._root = control.lstat()
        except OSError:
            raise StoreUnknown("private proposal unavailable") from None
        if not stat.S_ISDIR(self._root.st_mode) or self._root.st_mode & 0o077 or self._root.st_uid != os.geteuid():
            raise StoreUnknown()
        self._authorize = authorize
        self._staged = staged
        self._retired = threading.Event()

    @property
    def address(self) -> tuple[str, str, str]:
        return self._namespace, self._workflow, self._job_uid

    def __call__(
        self, namespace: str, workflow: str, run: str, action: Action, source: str, base: int, digest: str
    ) -> str | WriteIntent | ProposalRef:
        if self._retired.is_set():
            raise JobRetirementRequired("private job must be retired")
        try:
            if (namespace, workflow) != (self._namespace, self._workflow) or type(run) is not str or not run.strip():
                raise StoreUnknown()
            if type(base) is not int or not 0 <= base < 2**63 - 1:
                raise StoreUnknown()
            if action == "pin":
                if (source, base, digest) != ("", 0, ""):
                    raise StoreUnknown()
            elif not re.fullmatch("[a-f0-9]{64}", source):
                raise StoreUnknown()
            elif action == "prepare":
                if digest != "":
                    raise StoreUnknown()
            elif action not in ("publish", "reconcile") or not re.fullmatch("sha256:[a-f0-9]{64}", digest):
                raise StoreUnknown()
            # Authorize first. Only an authorized reconcile may demand retirement
            # when the directory itself cannot be opened to persist a denial.
            store = self._authorize(namespace, workflow, run, self._job_uid)
            if not isinstance(store, MctlApiStore):
                raise StoreUnknown()
            fd = self._open_control(action)
            try:
                try:
                    info = os.fstat(fd)
                except OSError:
                    # Never write to an unverified directory. Retire the job
                    # if we cannot prove the denial would reach its own volume.
                    if action == "reconcile":
                        self._retired.set()
                        raise JobRetirementRequired("private job must be retired") from None
                    raise
                if (
                    not os.path.samestat(info, self._root)
                    or info.st_nlink == 0
                    or info.st_mode & 0o077
                    or info.st_uid != os.geteuid()
                ):
                    if action == "reconcile":
                        self._retired.set()
                        raise JobRetirementRequired("private job must be retired")
                    raise StoreUnknown()
                _check_mode(fd, info.st_mode, self._retired)
                return self._handle(fd, store, action, source, base, digest)
            finally:
                # Never mask a retirement signal or retry a possibly reused fd.
                with suppress(OSError):
                    os.close(fd)
        except JobRetirementRequired:
            raise JobRetirementRequired("private job must be retired") from None
        except Exception:  # noqa: BLE001, S110 -- suppress private paths and authority errors
            pass
        raise StoreUnknown("private proposal unavailable")

    def _open_control(self, action: Action) -> int:
        try:
            return os.open(self._control, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            if action == "reconcile":
                # Nothing can be persisted without the directory. Close this handler.
                self._retired.set()
                raise JobRetirementRequired("private job must be retired") from None
            raise

    def _handle(
        self, fd: int, store: MctlApiStore, action: Action, source: str, base: int, digest: str
    ) -> str | WriteIntent | ProposalRef:
        workflow = self._workflow
        if action == "pin":
            pin = investigate(store, self._staged, workflow, action, source, base, digest)
            if not isinstance(pin, str):
                raise StoreUnknown()
            _claim(fd, "source", _seal(self._namespace, workflow, self._job_uid, pin), create=True)
            return pin
        if source_fingerprint(store, workflow) != source:
            raise StoreUnknown()
        try:
            _claim(fd, "source", _seal(self._namespace, workflow, self._job_uid, source), create=False)
        except OSError:
            # Close an authorized reconciliation on transient I/O failure.
            # A verified mismatch (StoreUnknown) cannot consume another job.
            if action == "reconcile":
                _consume(fd, _seal(source, base, digest), self._retired)
            raise
        if action == "prepare":
            intent = investigate(store, self._staged, workflow, action, source, base, digest)
            if not isinstance(intent, WriteIntent):
                raise StoreUnknown()
            _claim(fd, "intent", _seal(source, base, intent.content_digest), create=True)
            return intent
        # Consume the right to POST before any outbound write. A timeout or
        # process death cannot restore it. All duplicates are read-only.
        if not _consume(fd, _seal(source, base, digest), self._retired):
            action = "reconcile"
        return investigate(store, self._staged, workflow, action, source, base, digest)
