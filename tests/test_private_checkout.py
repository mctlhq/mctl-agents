"""Synthetic Git objects only. No provider, shared checkout or credentials."""

import hashlib
import json
from dataclasses import replace
from time import monotonic

import pytest

from orchestrator import private_checkout as checkout
from orchestrator.private_execution import source_fingerprint
from orchestrator.private_proposals import MctlApiStore
from orchestrator.proposal_store import BindingState, SourceBinding, StoreUnknown
from orchestrator.temporal.issue_ref import workflow_id_for


def fixture(*, name=b"hello.sh", mode=b"100755", extra=b"", revoke=False):
    objects = {}

    def put(kind, data):
        oid = hashlib.sha1(f"{kind} {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
        objects[kind, oid] = data
        return bytes.fromhex(oid)

    blob = put("blob", b"fixture")
    sub = put("tree", mode + b" " + name + b"\0" + blob + extra)
    root = put("tree", b"40000 src\0" + sub)
    commit = put("commit", b"tree " + root.hex().encode() + b"\n\nfixture\n")
    source = SourceBinding("https://github.com/mctlhq/issues-only/issues/7", BindingState.BOUND)
    checks = []
    reads = []

    def api(method, url, body):
        assert method == "GET" and url.endswith("/source-binding") and body is None
        checks.append(True)
        if revoke and len(checks) > 1:
            return 403, b"{}"
        return 200, json.dumps(
            dict(
                issue_url=source.issue_url,
                work_item_id="wi_fixture",
                binding_id="sb_" + "1" * 16,
                source_sha=commit.hex(),
            )
        ).encode()

    def read(binding_id, kind, oid, cap, deadline):
        assert binding_id == "sb_" + "1" * 16 and cap <= 4 * 1024 * 1024
        reads.append(kind)
        return objects[kind, oid]

    store = MctlApiStore(source, "wi_fixture", "we_fixture", "sb_" + "1" * 16, commit.hex(), api)
    workflow = workflow_id_for(source.issue_url)
    return (store, workflow, source_fingerprint(store, workflow), read), checks, reads


def stage(volume, store, workflow, pin, read):
    return checkout.private_checkout(volume, lambda _: store, workflow, pin, read, deadline=monotonic() + 10)


def test_materialize_bound_tree(tmp_path):
    args, checks, reads = fixture()
    with stage(tmp_path, *args) as root:
        f = root / "src/hello.sh"
        assert f.read_bytes() == b"fixture"
        assert f.stat().st_mode & 0o777 == 0o400
        assert list(root.iterdir()) == [root / "src"]
        assert len(checks) == 6
        assert reads == ["commit", "tree", "tree", "blob"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "name", [b"", b".", b"..", b".Git", b".git.", b"a/b", b"/etc", b"a\\b", b"c:d", b"x\n", b"a" * 201]
)
def test_invalid_names(tmp_path, name):
    args, _, _ = fixture(name=name)
    with pytest.raises(StoreUnknown), stage(tmp_path, *args):
        pytest.fail("bad name")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "bad",
    [
        dict(mode=b"120000"),
        dict(mode=b"160000"),
        dict(extra=b"truncated"),
        dict(extra=b"100644 HELLO.sh\0" + bytes(20)),
        dict(revoke=True),
    ],
)
def test_structure_or_revocation(tmp_path, bad):
    args, _, _ = fixture(**bad)
    with pytest.raises(StoreUnknown), stage(tmp_path, *args):
        pytest.fail("unverified tree")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("kind", ["commit", "tree", "blob", "reader"])
def test_object_integrity(tmp_path, kind):
    (store, workflow, pin, read), _, _ = fixture()

    def wrong(binding_id, k, oid, cap, deadline):
        if kind == "reader":
            raise OSError("private canary")
        return read(binding_id, k, oid, cap, deadline) + (b"!" if k == kind else b"")

    with pytest.raises(StoreUnknown) as e, stage(tmp_path, store, workflow, pin, wrong):
        pytest.fail("bad object")
    assert str(e.value) == "private checkout unavailable"
    assert e.value.__context__ is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("limit", ["_MAX_ENTRIES", "_MAX_BYTES", "_MAX_OBJECT"])
def test_bounded_input(tmp_path, monkeypatch, limit):
    args, _, _ = fixture()
    monkeypatch.setattr(checkout, limit, 2)
    with pytest.raises(StoreUnknown), stage(tmp_path, *args):
        pytest.fail("limit ignored")
    assert not list(tmp_path.iterdir())


def test_no_read_on_wrong_grant(tmp_path):
    (store, workflow, pin, read), checks, reads = fixture()
    for other in (replace(store, execution="we_other"), replace(store, sha="c" * 40)):
        with pytest.raises(StoreUnknown), stage(tmp_path, other, workflow, pin, read):
            pytest.fail("unbound read")
    assert not reads and not checks


def test_consumer_failure_cleans_tree(tmp_path):
    args, _, _ = fixture()
    with pytest.raises(RuntimeError, match="stop"), stage(tmp_path, *args):
        raise RuntimeError("stop")
    assert not list(tmp_path.iterdir())


def test_provider_binding_is_independent_of_issue_repository(tmp_path):
    (store, workflow, pin, read), checks, reads = fixture()
    assert "issues-only" in store.source.issue_url
    bindings = {store.binding_id: ("forgejo", "fixture", "sample", 2)}
    seen = []

    def provider(binding_id, kind, oid, cap, deadline):
        seen.append(bindings[binding_id])
        return read(binding_id, kind, oid, cap, deadline)

    with stage(tmp_path, store, workflow, pin, provider) as root:
        assert (root / "src/hello.sh").is_file()
    assert seen == [("forgejo", "fixture", "sample", 2)] * 4
    swapped = replace(store, binding_id="sb_" + "2" * 16)
    with (
        pytest.raises(StoreUnknown),
        stage(tmp_path, swapped, workflow, source_fingerprint(swapped, workflow), provider),
    ):
        pytest.fail("unverified binding")
    assert len(checks) == 7 and len(reads) == len(seen) == 4


@pytest.mark.parametrize("cut", range(6))
@pytest.mark.parametrize("failure", ["revoked", "rebound", "unavailable"])
def test_grant_changes_never_publish_or_read_next_object(tmp_path, cut, failure):
    (store, workflow, pin, read), checks, reads = fixture()

    def resolve(_deadline):
        if len(checks) == cut:
            if failure == "revoked":
                raise StoreUnknown()
            if failure == "rebound":
                return replace(store, execution="we_replaced")
            raise TimeoutError("private canary")
        return store

    with (
        pytest.raises(StoreUnknown) as err,
        checkout.private_checkout(tmp_path, resolve, workflow, pin, read, deadline=monotonic() + 10),
    ):
        pytest.fail("grant lost")
    assert err.value.__context__ is None
    assert len(reads) == min(cut, 4)
    assert not list(tmp_path.iterdir())


def test_source_binding_loss_stops_before_next_read(tmp_path):
    args, checks, reads = fixture(revoke=True)
    with pytest.raises(StoreUnknown), stage(tmp_path, *args):
        pytest.fail("binding lost")
    assert reads == ["commit"] and len(checks) == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("deadline", [None, True, 0, -1, float("nan"), float("inf"), float("-inf"), "12"])
def test_bad_budget_never_contacts_authority(tmp_path, monkeypatch, deadline):
    (_store, workflow, pin, read), checks, reads = fixture()
    monkeypatch.setattr(checkout, "monotonic", lambda: 10.0)
    with (
        pytest.raises(StoreUnknown) as err,
        checkout.private_checkout(
            tmp_path, lambda _: pytest.fail("resolver invoked"), workflow, pin, read, deadline=deadline
        ),
    ):
        pytest.fail("bad deadline")
    assert str(err.value) == "private checkout unavailable" and err.value.__context__ is None
    assert not checks and not reads and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "phase,cut",
    [(phase, cut) for phase, steps in [("resolve", 6), ("binding", 6), ("read", 4)] for cut in range(steps)],
)
def test_single_deadline_discards_every_late_callback(tmp_path, monkeypatch, phase, cut):
    (store, workflow, pin, original), checks, reads = fixture()
    now = 1.0
    deadline = 10.0
    events = []
    monkeypatch.setattr(checkout, "monotonic", lambda: now)

    def tick(where):
        nonlocal now
        assert now < deadline
        if phase == where and events.count(where) == cut:
            now = deadline
        events.append(where)

    def api(*args):
        tick("binding")
        return store.transport(*args)

    def resolve(end):
        assert end == deadline
        tick("resolve")
        return replace(store, transport=api)

    def read(binding_id, kind, oid, cap, end):
        assert end == deadline
        tick("read")
        return original(binding_id, kind, oid, cap, end)

    with (
        pytest.raises(StoreUnknown) as err,
        checkout.private_checkout(tmp_path, resolve, workflow, pin, read, deadline=deadline),
    ):
        pytest.fail("late callback published a tree")
    assert now == deadline and events[-1] == phase
    assert len(checks) == cut + (phase != "resolve")
    assert len(reads) == min(cut + (phase == "read"), 4)
    assert err.value.__context__ is None and not list(tmp_path.iterdir())


@pytest.mark.parametrize("output", [True, False])
@pytest.mark.parametrize("cleanup", [True, False])
def test_scratch_errors_are_private(tmp_path, monkeypatch, output, cleanup):
    from tempfile import TemporaryDirectory

    from orchestrator.private_execution import private_output

    volume = tmp_path if cleanup else tmp_path / "sensitive"
    if cleanup:
        original = TemporaryDirectory.cleanup

        def fail(self):
            original(self)
            raise OSError("sensitive")

        monkeypatch.setattr(TemporaryDirectory, "cleanup", fail)
    manager = private_output(volume) if output else stage(volume, *fixture()[0])
    with pytest.raises(StoreUnknown) as failure, manager:
        assert cleanup
    assert "sensitive" not in str(failure.value)
    assert failure.value.__context__ is None
