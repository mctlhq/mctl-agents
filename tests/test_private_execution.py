"""Private job filesystem and control boundary. No credentials or network."""

from __future__ import annotations

import os
from dataclasses import replace
from unittest.mock import Mock

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from orchestrator.private_execution import private_output
from orchestrator.private_metadata import ProposalRef, WriteIntent
from orchestrator.proposal_store import StoreUnknown
from orchestrator.temporal.activities.private_handoff import PrivateHandoff
from tests.test_private_handoff import FILES

SOURCE = "a" * 64
DIGEST = "sha256:" + "b" * 64


def test_workspace_disposal(tmp_path):
    with private_output(tmp_path) as (path, read):
        for name, data in FILES.items():
            (path / name).write_bytes(data)
        assert read() == FILES
        optional = "proposed-content.md"
        (path / optional).write_bytes(b"")
        assert read() == {**FILES, optional: b""}
        assert not (path.stat().st_mode & 0o077)
    assert not list(tmp_path.iterdir())
    with pytest.raises(StoreUnknown):
        read()


@pytest.mark.parametrize(
    "defect", ["missing", "extra", "symlink", "hardlink", "directory", "fifo", "oversize", "replaced"]
)
def test_invalid_output(tmp_path, defect):
    volume = tmp_path / "isolated"
    volume.mkdir()
    external = tmp_path / "fixture"
    external.write_bytes(b"private canary")
    with pytest.raises(StoreUnknown) as failure, private_output(volume) as (path, read):
        for name, data in FILES.items():
            (path / name).write_bytes(data)
        target = path / "design.md"
        target.unlink()
        if defect == "extra":
            target.touch()
            (path / ".status.yaml").touch()
        elif defect == "symlink":
            target.symlink_to(external)
        elif defect == "hardlink":
            target.hardlink_to(external)
        elif defect == "directory":
            target.mkdir()
        elif defect == "fifo":
            os.mkfifo(target)
        elif defect == "oversize":
            target.write_bytes(b"x" * (256 * 1024))
        elif defect == "replaced":
            path.rename(path.parent / "renamed")
            path.mkdir()
            for name, data in FILES.items():
                (path / name).write_bytes(data)
        read()
    assert not list(volume.iterdir())
    assert external.read_bytes() == b"private canary"
    assert str(tmp_path) not in str(failure.value)


@pytest.mark.parametrize(
    "result",
    [
        FILES,
        "private canary",
        WriteIntent(SOURCE, 0, "private canary"),
        WriteIntent(SOURCE, False, DIGEST),
        WriteIntent("c" * 64, 0, DIGEST),
        ProposalRef(SOURCE, 1, DIGEST),
    ],
)
def test_reject_unexpected_job_output(result):
    env = ActivityEnvironment()
    ops = PrivateHandoff(Mock(return_value=result))
    with pytest.raises(ApplicationError) as failure:
        env.run(ops.prepare, SOURCE, 0)
    assert failure.value.non_retryable
    assert "private canary" not in str(failure.value)


def test_malformed_intent_and_mismatched_reply():
    env = ActivityEnvironment()
    intent = WriteIntent(SOURCE, 0, DIGEST)
    dispatch = Mock(return_value=ProposalRef(SOURCE, 2, DIGEST))
    ops = PrivateHandoff(dispatch)
    for change in [{"source_digest": "path"}, {"content_digest": "private canary"}, {"base": True}]:
        with pytest.raises(ApplicationError):
            env.run(ops.publish, replace(intent, **change))
    dispatch.assert_not_called()
    with pytest.raises(ApplicationError):
        env.run(ops.publish, intent)
    dispatch.assert_called_once()
