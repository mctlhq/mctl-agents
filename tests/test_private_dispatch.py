"""Exercise one job across separate handlers, process restarts and duplicate deliveries."""

from __future__ import annotations

import fcntl
import multiprocessing
import os
import stat
import threading
from dataclasses import replace
from unittest.mock import MagicMock, Mock

import pytest

from orchestrator.private_channel import _REQUEST, Route, serve_once
from orchestrator.private_dispatch import InvestigationDispatcher, JobRetirementRequired, _seal
from orchestrator.private_metadata import ProposalRef
from orchestrator.private_proposals import MctlApiStore
from orchestrator.proposal_store import StoreUnknown
from orchestrator.temporal.issue_ref import workflow_id_for
from tests.test_private_handoff import FILES, PIN, SOURCE, Service

NS = "private"
WORKFLOW = workflow_id_for(SOURCE.issue_url)
JOB = "job-1"


def store(service):
    return MctlApiStore(SOURCE, "wi_x", "we_y", PIN["binding_id"], PIN["source_sha"], service)


def dispatcher(control, authority, staged=lambda: FILES, job=JOB):
    return InvestigationDispatcher(NS, WORKFLOW, job, control, authority, staged)


def prepare(dispatch):
    source = dispatch(NS, WORKFLOW, "first", "pin", "", 0, "")
    return dispatch(NS, WORKFLOW, "first", "prepare", source, 0, "")


def send(dispatch, intent, run="successor", action="publish"):
    return dispatch(NS, WORKFLOW, run, action, intent.source_digest, intent.base, intent.content_digest)


@pytest.fixture
def job(tmp_path):
    control = tmp_path / "state"
    control.mkdir(mode=0o700)
    service = Service()
    auth = Mock(return_value=store(service))
    handler = dispatcher(control, auth)
    return control, service, auth, handler, prepare(handler)


def test_directory_sync_failure_before_post_parks_job(job, monkeypatch):
    control, service, auth, handler, intent = job
    sync = os.fsync
    events = []

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            events.append("directory")
            raise OSError("fixture sync failure")
        events.append("file")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    with pytest.raises(StoreUnknown):
        send(handler, intent)
    assert events == ["file", "file", "directory"] and service.posts == 0
    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(StoreUnknown):
        send(dispatcher(control, auth), intent)
    assert service.posts == 0


def test_restart_after_uncertain_post(job):
    control, service, auth, handler, intent = job
    service.lost = True
    with pytest.raises(StoreUnknown):
        send(handler, intent)
    staged = Mock(side_effect=AssertionError("workspace already gone"))
    replay = dispatcher(control, auth, staged)
    assert send(replay, intent) == ProposalRef(intent.source_digest, 1, intent.content_digest)
    assert send(replay, intent, action="reconcile") == send(handler, intent)
    assert service.posts == 1
    staged.assert_not_called()
    for entry in control.iterdir():
        assert len(entry.read_bytes()) == 32
        assert not entry.stat().st_mode & 0o077


def test_early_reconciliation_blocks_late_delivery(job):
    _, service, _, handler, intent = job
    for action in ("reconcile", "publish"):
        with pytest.raises(StoreUnknown):
            send(handler, intent, action=action)
    assert service.posts == 0


def test_successor_must_be_authorized(job):
    _, service, auth, handler, intent = job
    auth.side_effect = RuntimeError("restricted path")
    with pytest.raises(StoreUnknown) as failure:
        send(handler, intent)
    auth.assert_called_with(NS, WORKFLOW, "successor", JOB)
    assert failure.value.__context__ is None
    assert service.posts == 0


def test_other_job_or_execution(job):
    control, service, auth, handler, intent = job
    for other in [
        dispatcher(control, auth, job="job-2"),
        dispatcher(control, Mock(return_value=replace(auth.return_value, execution="we_other"))),
    ]:
        for action in ("publish", "reconcile"):
            with pytest.raises(StoreUnknown):
                send(other, intent, action=action)
    assert service.posts == 0
    assert send(handler, intent).version == 1


@pytest.mark.parametrize("record", ["attempt", "intent", "source"])
def test_partial_control_record_parks(job, record):
    control, service, _, handler, intent = job
    (control / record).write_bytes(b"partial")
    with pytest.raises(StoreUnknown):
        send(handler, intent)
    assert service.posts == 0


def test_invalid_envelope_never_resolves(job):
    _, service, auth, handler, intent = job
    auth.reset_mock()
    args = [NS, WORKFLOW, "first", "publish", intent.source_digest, 0, intent.content_digest]
    for i, value in enumerate(["elsewhere", "other", "", "unknown", "invalid", True, "not-a-digest"]):
        with pytest.raises(StoreUnknown):
            handler(*args[:i], value, *args[i + 1 :])
    auth.assert_not_called()
    assert service.posts == 0


def test_conflicting_intent_and_replaced_control(job):
    control, service, auth, handler, intent = job
    with pytest.raises(StoreUnknown):
        send(handler, replace(intent, base=1))
    with pytest.raises(StoreUnknown):
        prepare(dispatcher(control, auth, lambda: {**FILES, "design.md": b"changed"}))
    control.rename(control.with_name("old"))
    control.mkdir(mode=0o700)
    with pytest.raises(StoreUnknown):
        send(handler, intent)
    assert service.posts == 0


def _deliver(control, intent, ready, count):
    service = Service()

    def transport(method, url, body):
        if method == "POST":
            with count.get_lock():
                count.value += 1
        return service(method, url, body)

    handler = dispatcher(control, Mock(return_value=store(transport)))
    ready.wait(timeout=20)
    try:
        send(handler, intent)
    except StoreUnknown:
        # The losing process cannot see the winner's synthetic S2 head.
        pass


def test_competing_processes_send_one_post(job):
    control, _, _, _, intent = job
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(2)
    count = ctx.Value("i", 0)
    processes = [ctx.Process(target=_deliver, args=(control, intent, ready, count)) for _ in range(2)]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
        assert count.value == 1
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)


@pytest.mark.parametrize("cause", ["missing", "shared", "link"])
def test_control_directory_required(tmp_path, cause):
    control = tmp_path / "state"
    if cause == "shared":
        control.mkdir()
        control.chmod(0o755)
    elif cause == "link":
        control.symlink_to(tmp_path, target_is_directory=True)
    auth = Mock()
    with pytest.raises(StoreUnknown):
        dispatcher(control, auth)
    auth.assert_not_called()


def test_restored_job_without_records_cannot_publish(job, tmp_path):
    _, service, auth, _, intent = job
    empty = tmp_path / "new"
    empty.mkdir(mode=0o700)
    with pytest.raises(StoreUnknown):
        send(dispatcher(empty, auth), intent)
    assert service.posts == 0


def test_reconcile_without_space_prevents_late_post(job, monkeypatch):
    control, service, auth, handler, intent = job
    original = os.open

    def no_space(name, flags, *args, **kwargs):
        if name == "attempt" and flags & os.O_CREAT:
            raise OSError("no space")
        return original(name, flags, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "open", no_space)
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    for _ in range(3):
        with pytest.raises(StoreUnknown):
            send(dispatcher(control, auth), intent)
        assert not (control / "attempt").exists()
    assert service.posts == 0


def test_reconcile_mode_failure_does_not_restore_post(job, monkeypatch):
    control, service, auth, handler, intent = job
    with monkeypatch.context() as m:
        m.setattr(os, "fchmod", Mock(side_effect=OSError("fixture mode failure")))
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    with pytest.raises(StoreUnknown):
        send(dispatcher(control, auth), intent)
    assert service.posts == 0


def test_reconcile_validates_and_consumes_one_descriptor(job, monkeypatch):
    control, service, auth, handler, intent = job
    original = os.open
    opened = 0

    def limited(name, *args, **kwargs):
        nonlocal opened
        if name == "intent":
            opened += 1
            if opened > 1:
                raise OSError("descriptor limit")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "open", limited)
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    with pytest.raises(StoreUnknown):
        send(dispatcher(control, auth), intent)
    assert opened == 1 and service.posts == 0


@pytest.mark.parametrize("stage", ["open", "read", "short"])
@pytest.mark.parametrize("record", ["intent", "source"])
def test_reconcile_record_io_failure_parks_job(job, monkeypatch, stage, record):
    control, service, auth, handler, intent = job
    original_open, original_read = os.open, os.read
    target = None

    def track(name, *args, **kwargs):
        nonlocal target
        if name != record:
            return original_open(name, *args, **kwargs)
        if stage == "open":
            raise OSError("open failure")
        target = original_open(name, *args, **kwargs)
        return target

    def read(fd, size):
        if fd == target:
            if stage == "short":
                return original_read(fd, min(5, size))
            raise OSError("read failure")
        return original_read(fd, size)

    with monkeypatch.context() as m:
        m.setattr(os, "open", track)
        m.setattr(os, "read", read)
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    with pytest.raises(StoreUnknown):
        send(dispatcher(control, auth), intent)
    assert service.posts == 0


def test_intent_fault_and_no_space_retire_directory(job, monkeypatch):
    control, service, auth, handler, intent = job
    original = os.open

    def fault(name, *args, **kwargs):
        if name in ("intent", "parked"):
            raise OSError("fixture failure")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "open", fault)
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    try:
        with pytest.raises(StoreUnknown):
            send(dispatcher(control, auth), intent)
        assert service.posts == 0
    finally:
        control.chmod(0o700)


@pytest.mark.parametrize("unlockable", [False, True])
def test_park_during_publication_decision(job, monkeypatch, unlockable):
    """A reconcile cannot open the intent while a publish is already past its parked check."""
    control, service, auth, handler, intent = job
    original_open, original_chmod, original_flock = os.open, os.fchmod, fcntl.flock
    other = threading.current_thread
    parked_first = []
    failures = []

    def reconcile():
        try:
            send(dispatcher(control, auth), intent, action="reconcile")
        except StoreUnknown as exc:
            failures.append(exc)

    racer = threading.Thread(target=reconcile, daemon=True)

    def fault(name, *args, **kwargs):
        if name == "intent" and other() is racer:
            raise OSError("transient")
        return original_open(name, *args, **kwargs)

    def flock(fd, operation):
        if unlockable and other() is racer:
            raise OSError("no locks")
        return original_flock(fd, operation)

    def pause(fd, mode):
        racer.start()
        racer.join(timeout=1)
        parked_first.append((control / "parked").exists())
        original_chmod(fd, mode)

    with monkeypatch.context() as m:
        m.setattr(os, "open", fault)
        m.setattr(os, "fchmod", pause)
        m.setattr(fcntl, "flock", flock)
        if unlockable:
            with pytest.raises(StoreUnknown):
                send(handler, intent)
        else:
            assert send(handler, intent).version == 1
        racer.join(timeout=10)
    assert not racer.is_alive() and len(failures) == 1
    # Parking either precedes the decision and denies it, or waits for it.
    assert parked_first == [unlockable]
    assert service.posts == (0 if unlockable else 1)


@pytest.mark.parametrize("broken", ["chmod", "sync"])
def test_unpersisted_denial_requires_retirement(job, monkeypatch, broken):
    control, service, _, handler, intent = job
    original_open, original_sync = os.open, os.fsync

    def fault(name, *args, **kwargs):
        if name in ("intent", "parked"):
            raise OSError("fixture failure")
        return original_open(name, *args, **kwargs)

    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("fixture sync failure")
        original_sync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "open", fault)
        if broken == "chmod":
            m.setattr(os, "fchmod", Mock(side_effect=OSError("fixture mode failure")))
        else:
            m.setattr(os, "fsync", sync)
        with pytest.raises(JobRetirementRequired) as failure:
            send(handler, intent, action="reconcile")
    assert failure.value.__context__ is None or failure.value.__suppress_context__
    control.chmod(0o700)
    # The same handler stays closed even though the volume recovered.
    with pytest.raises(JobRetirementRequired):
        send(handler, intent)
    assert service.posts == 0


@pytest.mark.parametrize("failure", ["none", "tls", "raw", "both", "suppressed"])
def test_retirement_reaches_the_launcher(monkeypatch, failure):
    channel = Mock()
    channel.__enter__ = Mock(return_value=channel)
    channel.__exit__ = Mock(return_value=failure == "suppressed")
    raw = MagicMock()
    if failure in ("tls", "both"):
        channel.__exit__.side_effect = OSError("fixture TLS shutdown failure")
    if failure in ("raw", "both"):
        raw.__exit__.side_effect = OSError("fixture socket close failure")
    identity = Mock()
    identity.connect.return_value = channel
    route = (NS, WORKFLOW, JOB)
    request = _REQUEST.pack(Route(*route).fingerprint(), b"r" * 16, 3, b"s" * 32, 0, b"d" * 32)
    monkeypatch.setattr("orchestrator.private_channel._read", lambda *_: request)
    dispatch = Mock(side_effect=JobRetirementRequired("private job must be retired"))
    dispatch.address = route
    with pytest.raises(JobRetirementRequired):
        serve_once(raw, identity, dispatch)
    channel.sendall.assert_not_called()


@pytest.mark.parametrize("action", ["reconcile", "publish"])
def test_unopenable_control_directory(job, monkeypatch, action):
    control, service, _, handler, intent = job
    original = os.open

    def fault(name, *args, **kwargs):
        if name == control:
            raise OSError("fixture failure")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "open", fault)
        expected = JobRetirementRequired if action == "reconcile" else StoreUnknown
        with pytest.raises(expected) as failure:
            send(handler, intent, action=action)
        assert type(failure.value) is expected
    if action == "reconcile":
        # The directory recovered, but nothing was persisted. This handler stays closed.
        with pytest.raises(JobRetirementRequired):
            send(handler, intent)
        assert service.posts == 0
    else:
        assert send(handler, intent).version == 1


def test_unauthorized_reconcile_cannot_retire_job(job, monkeypatch):
    control, _, auth, handler, intent = job
    auth.side_effect = RuntimeError("denied")
    original = os.open

    def fault(name, *args, **kwargs):
        if name == control:
            raise OSError("fixture failure")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", fault)
    with pytest.raises(StoreUnknown) as failure:
        send(handler, intent, action="reconcile")
    assert type(failure.value) is StoreUnknown


@pytest.mark.parametrize("parkable", [True, False])
def test_uninspectable_control_directory_denies_authorized_reconcile(job, monkeypatch, parkable):
    control, service, _, handler, intent = job
    original_open, original_stat, original_chmod = os.open, os.fstat, os.fchmod
    opened = []

    def spy(name, *args, **kwargs):
        fd = original_open(name, *args, **kwargs)
        if name == control:
            opened.append(fd)
        return fd

    def fstat(fd):
        if fd in opened:
            raise OSError("fixture EIO")
        return original_stat(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "open", spy)
        m.setattr(os, "fstat", fstat)
        if not parkable:
            m.setattr(os, "fchmod", Mock(side_effect=OSError("fixture mode failure")))
            m.setattr(os, "fsync", Mock(side_effect=OSError("fixture sync failure")))
        with pytest.raises(JobRetirementRequired):
            send(handler, intent, action="reconcile")
    assert not (control / "parked").exists()
    with pytest.raises(JobRetirementRequired):
        send(handler, intent)
    assert service.posts == 0
    assert original_chmod is os.fchmod


@pytest.mark.parametrize("replacement", [True, False])
def test_wrong_control_identity_or_permissions_retire_reconcile(job, replacement):
    control, service, _, handler, intent = job
    old = control.with_name("saved")
    if replacement:
        control.rename(old)
        control.mkdir(mode=0o700)
    else:
        control.chmod(0o755)
    try:
        with pytest.raises(JobRetirementRequired):
            send(handler, intent, action="reconcile")
        assert not (control / "parked").exists()
    finally:
        if replacement:
            control.rmdir()
            old.rename(control)
        control.chmod(0o700)
    with pytest.raises(JobRetirementRequired):
        send(handler, intent)
    assert service.posts == 0


def test_short_parked_write_retires_directory(job, monkeypatch):
    control, service, auth, handler, intent = job
    original_open, original_write = os.open, os.write
    parked = []

    def fault(name, *args, **kwargs):
        if name == "intent":
            raise OSError("fixture failure")
        fd = original_open(name, *args, **kwargs)
        if name == "parked":
            parked.append(fd)
        return fd

    def short(fd, data):
        return original_write(fd, data[:-1] if fd in parked else data)

    with monkeypatch.context() as m:
        m.setattr(os, "open", fault)
        m.setattr(os, "write", short)
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    try:
        # The unsynced partial marker is not trusted: the directory itself is retired.
        assert not control.stat().st_mode & stat.S_IWUSR
        with pytest.raises(StoreUnknown):
            send(dispatcher(control, auth), intent)
        assert service.posts == 0
    finally:
        control.chmod(0o700)


def test_existing_parked_marker_is_synced_before_denial(job, monkeypatch):
    control, service, _, handler, intent = job
    seal = _seal(intent.source_digest, intent.base, intent.content_digest)
    marker = control / "parked"
    marker.write_bytes(seal)
    marker.chmod(0o600)
    synced = []
    original_open, original_sync = os.open, os.fsync

    def fault(name, *args, **kwargs):
        if name == "intent":
            raise OSError("fixture failure")
        return original_open(name, *args, **kwargs)

    def sync(fd):
        synced.append(os.fstat(fd).st_ino)
        original_sync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "open", fault)
        m.setattr(os, "fsync", sync)
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
    # A marker created by a concurrent handler may be unsynced: sync it and its directory.
    assert marker.stat().st_ino in synced and control.stat().st_ino in synced
    assert service.posts == 0


def test_visible_parked_marker_is_synced_before_denying_a_decision(job, monkeypatch):
    control, service, _, handler, intent = job
    marker = control / "parked"
    marker.write_bytes(_seal(intent.source_digest, intent.base, intent.content_digest))
    marker.chmod(0o600)
    synced = []
    original_sync = os.fsync

    def sync(fd):
        synced.append(os.fstat(fd).st_ino)
        original_sync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(StoreUnknown):
        send(handler, intent)
    assert marker.stat().st_ino in synced and control.stat().st_ino in synced
    assert service.posts == 0


def test_visible_retirement_is_synced_before_reconcile_denial(job, monkeypatch):
    control, service, _, handler, intent = job
    control.chmod(0o500)
    sync = Mock(wraps=os.fsync)
    monkeypatch.setattr(os, "fsync", sync)
    try:
        with pytest.raises(StoreUnknown):
            send(handler, intent, action="reconcile")
        sync.assert_called_once()
    finally:
        control.chmod(0o700)
    assert service.posts == 0


def test_close_failure_cannot_mask_retirement(job, monkeypatch):
    control, service, _, handler, intent = job
    control.chmod(0o500)
    close = os.close

    def fail_close(fd):
        close(fd)
        raise OSError("fixture close failure")

    try:
        with monkeypatch.context() as m:
            m.setattr(os, "close", fail_close)
            m.setattr(os, "fsync", Mock(side_effect=OSError("fixture sync failure")))
            with pytest.raises(JobRetirementRequired):
                send(handler, intent, action="reconcile")
    finally:
        control.chmod(0o700)
    assert service.posts == 0


def test_intent_close_failure_preserves_retirement(job, monkeypatch):
    control, service, _, handler, intent = job
    inode = (control / "intent").stat().st_ino
    close = os.close
    failed = []

    def fail_intent_close(fd):
        match = os.fstat(fd).st_ino == inode
        close(fd)
        if match:
            failed.append(True)
            raise OSError("fixture intent close failure")

    with monkeypatch.context() as m:
        m.setattr(os, "read", Mock(side_effect=OSError("fixture read failure")))
        m.setattr(os, "fsync", Mock(side_effect=OSError("fixture sync failure")))
        m.setattr(os, "close", fail_intent_close)
        with pytest.raises(JobRetirementRequired):
            send(handler, intent, action="reconcile")
    assert failed == [True]
    assert service.posts == 0


@pytest.mark.parametrize("name", ["source", "intent"])
@pytest.mark.parametrize("directory", [False, True])
def test_duplicate_prepare_syncs_visible_records(job, monkeypatch, name, directory):
    control, service, _, handler, intent = job
    sync = os.fsync
    seen = []

    def fault(fd):
        inode = os.fstat(fd).st_ino
        if inode == (control / name).stat().st_ino:
            seen.append(name)
        if seen and inode == (control if directory else control / name).stat().st_ino:
            raise OSError("fixture persistence failure")
        sync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", fault)
        with pytest.raises(StoreUnknown):
            prepare(handler)
    assert seen and service.posts == 0
    assert prepare(handler) == intent
