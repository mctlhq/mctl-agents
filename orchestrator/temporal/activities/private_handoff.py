"""Unregistered S3 control activities. Only metadata may cross the pod boundary.

The dispatch adapter must independently authorize namespace, workflow and
run (including successor runs) and address the same isolated investigation
for every command. Never mount its workspace or write token on a worker.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from temporalio import activity
from temporalio.exceptions import ApplicationError

from orchestrator.private_metadata import Action, ProposalRef, WriteIntent

type Dispatch = Callable[[str, str, str, Action, str, int, str], str | WriteIntent | ProposalRef]


def _digest(value: object, prefix: str = "") -> bool:
    return type(value) is str and re.fullmatch(prefix + "[a-f0-9]{64}", value) is not None


class PrivateHandoff:
    def __init__(self, dispatch: Dispatch) -> None:
        self.dispatch = dispatch

    def _send(
        self, action: Action, source: str = "", base: int = 0, digest: str = ""
    ) -> str | WriteIntent | ProposalRef:
        try:
            info = activity.info()
            if not info.workflow_namespace or not info.workflow_id or not info.workflow_run_id or info.is_local:
                raise ValueError
            if action != "pin" and not _digest(source):
                raise ValueError
            if type(base) is not int or not 0 <= base < 2**63 - 1:
                raise ValueError
            if action in ("publish", "reconcile") and not _digest(digest, "sha256:"):
                raise ValueError
            result = self.dispatch(
                info.workflow_namespace, info.workflow_id, info.workflow_run_id, action, source, base, digest
            )
            if action == "pin" and type(result) is str and _digest(result):
                return result
            if action == "prepare" and type(result) is WriteIntent and _digest(result.content_digest, "sha256:"):
                expected = WriteIntent(source, base, result.content_digest)
                if type(result.base) is int and result == expected:
                    return expected
            if action in ("publish", "reconcile") and type(result) is ProposalRef:
                ref = ProposalRef(source, base + 1, digest)
                if type(result.version) is int and result == ref:
                    return ref
        except Exception:  # noqa: BLE001, S110 -- never serialize upstream diagnostics
            pass
        raise ApplicationError("private proposal unavailable", type="PrivateProposalUnknown", non_retryable=True)

    @activity.defn(name="private_proposal_pin")
    def pin(self) -> str:
        return str(self._send("pin"))

    @activity.defn(name="private_proposal_prepare")
    def prepare(self, source_digest: str, base: int) -> WriteIntent:
        result = self._send("prepare", source_digest, base)
        if isinstance(result, WriteIntent):
            return result
        raise ApplicationError("private proposal unavailable", non_retryable=True)

    def _write(self, action: Action, intent: WriteIntent) -> ProposalRef:
        result = self._send(action, intent.source_digest, intent.base, intent.content_digest)
        if isinstance(result, ProposalRef):
            return result
        raise ApplicationError("private proposal unavailable", non_retryable=True)

    @activity.defn(name="private_proposal_publish")
    def publish(self, intent: WriteIntent) -> ProposalRef:
        return self._write("publish" if activity.info().attempt == 1 else "reconcile", intent)

    @activity.defn(name="private_proposal_reconcile")
    def reconcile(self, intent: WriteIntent) -> ProposalRef:
        return self._write("reconcile", intent)
