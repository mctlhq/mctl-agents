"""Synthetic Git objects only. No provider, shared checkout or credentials."""

import hashlib
import json
from dataclasses import replace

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

    def read(binding_id, kind, oid, cap):
        assert binding_id == "sb_" + "1" * 16 and cap <= 4 * 1024 * 1024
        reads.append(kind)
        return objects[kind, oid]

    store = MctlApiStore(source, "wi_fixture", "we_fixture", "sb_" + "1" * 16, commit.hex(), api)
    workflow = workflow_id_for(source.issue_url)
    return (store, workflow, source_fingerprint(store, workflow), read), checks, reads


def stage(volume, store, workflow, pin, read):
    return checkout.private_checkout(volume, lambda: store, workflow, pin, read)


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

    def wrong(binding_id, k, oid, cap):
        if kind == "reader":
            raise OSError("private canary")
        return read(binding_id, k, oid, cap) + (b"!" if k == kind else b"")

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

    def provider(binding_id, kind, oid, cap):
        seen.append(bindings[binding_id])
        return read(binding_id, kind, oid, cap)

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

    def resolve():
        if len(checks) == cut:
            if failure == "revoked":
                raise StoreUnknown()
            if failure == "rebound":
                return replace(store, execution="we_replaced")
            raise TimeoutError("private canary")
        return store

    with pytest.raises(StoreUnknown) as err, checkout.private_checkout(tmp_path, resolve, workflow, pin, read):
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
