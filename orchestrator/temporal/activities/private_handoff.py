"""Unregistered private-only S3 activities. Never resolve through a public store.

The resolver must independently authorize the namespace, workflow and run,
including any successor run and requested scope, against durable admission. Only activity-local
dependencies may open private staging. Never register with public workers.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from temporalio import activity
from temporalio.exceptions import ApplicationError

from orchestrator.private_proposals import MctlApiStore, proposal_digest
from orchestrator.proposal_store import StoreUnknown
from orchestrator.temporal.issue_ref import workflow_id_for


@dataclass(frozen=True)
class WriteIntent:
    source_digest: str
    base: int
    content_digest: str


@dataclass(frozen=True)
class ProposalRef:
    source_digest: str
    version: int
    content_digest: str


def _source(store: MctlApiStore) -> str:
    fields = [store.source.issue_url, store.item, store.execution, store.binding_id, store.sha]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _private[T](operation: Callable[[], T]) -> T:
    try:
        return operation()
    except Exception:  # noqa: BLE001, S110 -- discard provider diagnostics before Temporal serializes failures
        pass
    raise ApplicationError("private proposal unavailable", type="PrivateProposalUnknown", non_retryable=True)


type Scope = Literal["investigate", "implement"]


class PrivateHandoff:
    def __init__(
        self,
        resolve: Callable[[str, str, str, Scope], MctlApiStore],
        staged: Callable[[MctlApiStore], Mapping[str, bytes]],
    ) -> None:
        self.resolve = resolve
        self.staged = staged

    def _current(self, expected: str | None = None, *, scope: Scope = "investigate") -> MctlApiStore:
        info = activity.info()
        if not info.workflow_namespace or not info.workflow_id or not info.workflow_run_id or info.is_local:
            raise StoreUnknown()
        store = self.resolve(info.workflow_namespace, info.workflow_id, info.workflow_run_id, scope)
        if not isinstance(store, MctlApiStore) or workflow_id_for(store.source.issue_url) != info.workflow_id:
            raise StoreUnknown()
        if expected is not None and expected != _source(store):
            raise StoreUnknown()
        return store

    @activity.defn(name="private_proposal_pin")
    def pin(self) -> str:
        """Record once on entry. Carry this result through continue-as-new."""

        def operation() -> str:
            store = self._current()
            store.check_binding()
            return _source(store)

        return _private(operation)

    @activity.defn(name="private_proposal_prepare")
    def prepare(self, source_digest: str, base: int) -> WriteIntent:
        """The workflow must record this result before scheduling a write."""

        def operation() -> WriteIntent:
            if type(source_digest) is not str or type(base) is not int or not 0 <= base < 2**63 - 1:
                raise StoreUnknown()
            store = self._current(source_digest)
            store.check_binding()
            return WriteIntent(_source(store), base, proposal_digest(dict(self.staged(store))))

        return _private(operation)

    @activity.defn(name="private_proposal_publish")
    def publish(self, intent: WriteIntent) -> ProposalRef:
        """Schedule once. Redelivery can only inspect the current head."""

        def operation() -> ProposalRef:
            if type(intent.source_digest) is not str:
                raise StoreUnknown()
            store = self._current(intent.source_digest)
            if activity.info().attempt == 1:
                store.check_binding()
                files = dict(self.staged(store))
                if proposal_digest(files) != intent.content_digest:
                    raise StoreUnknown()
                head = store.publish(intent.base, files)
            else:
                head = store.reconcile_publish(intent.base, intent.content_digest)
            return ProposalRef(_source(store), head.version, head.digest)

        return _private(operation)

    @activity.defn(name="private_proposal_reconcile")
    def reconcile(self, intent: WriteIntent) -> ProposalRef:
        """Use after an ambiguous activity failure. Never schedule a new publish."""

        def operation() -> ProposalRef:
            if type(intent.source_digest) is not str:
                raise StoreUnknown()
            store = self._current(intent.source_digest)
            head = store.reconcile_publish(intent.base, intent.content_digest)
            return ProposalRef(_source(store), head.version, head.digest)

        return _private(operation)

    def accepted_files(self, ref: ProposalRef) -> Mapping[str, bytes]:
        """Activity-local implementer input. Never return these bytes to a workflow."""

        def operation() -> Mapping[str, bytes]:
            if type(ref.source_digest) is not str or type(ref.version) is not int:
                raise StoreUnknown()
            store = self._current(ref.source_digest, scope="implement")
            head = store.read()
            if (
                not head
                or head.status != "accepted"
                or head.version != ref.version
                or head.digest != ref.content_digest
            ):
                raise StoreUnknown()
            return head.files

        return _private(operation)
