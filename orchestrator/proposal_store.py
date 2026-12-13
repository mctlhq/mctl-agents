"""Proposal operations for an already classified source (mctl-agents#1174).

S1 only defines the boundary. Worker registration, workflow history and the
GitOps checkout/commit steps remain unchanged. Never infer binding state from
issue content. Only a confirmed unbound source can use this adapter.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from orchestrator.run_issue_investigator import InvestigateResult
    from orchestrator.temporal.activities.delegated_approval import (
        DelegatedApproveInput,
        DelegatedApproveResult,
    )


class BindingState(Enum):
    UNBOUND = auto()
    BOUND = auto()
    UNKNOWN = auto()


class StoreUnknown(RuntimeError):
    """No safe proposal store is available for this source."""


@dataclass(frozen=True, slots=True)
class InvestigationContext:
    """Existing investigator metadata. The caller cannot supply a checkout or remote."""

    work_item_id: str | None = None
    execution_id: str | None = None
    resume_from_execution_id: str | None = None
    surface: str | None = None
    actor_kind: str | None = None
    actor_id: str | None = None
    requested_by: str | None = None
    requested_comment_url: str | None = None
    temporal_workflow_id: str | None = None
    temporal_run_id: str | None = None
    execution_request_id: str | None = None
    human_input_responses: str | None = None
    work_item_owner_principal_id: str | None = None


class ProposalStore(Protocol):
    async def find_slug(self, service: str, issue_number: str) -> str | None: ...
    async def read_status(self, service: str, slug: str) -> str | None: ...
    async def read_content_digest(self, service: str, slug: str) -> tuple[str, str]: ...
    async def read_human_input(self, service: str, slug: str) -> str | None: ...
    def write_proposal(
        self, issue_url: str, *, dry_run: bool = False, context: InvestigationContext
    ) -> InvestigateResult: ...
    async def flip_status(self, request: DelegatedApproveInput) -> DelegatedApproveResult: ...


@dataclass(frozen=True, slots=True)
class GitHubGitopsStore:
    """Public GitOps only. Construct once per source, before any I/O."""

    binding: BindingState

    def __post_init__(self) -> None:
        if self.binding is not BindingState.UNBOUND:
            raise StoreUnknown("public GitOps requires a confirmed unbound source")

    async def find_slug(self, service: str, issue_number: str) -> str | None:
        from orchestrator.temporal.activities.proposals import find_proposal_slug

        return await find_proposal_slug(service, issue_number)

    async def read_status(self, service: str, slug: str) -> str | None:
        from orchestrator.temporal.activities.proposals import read_proposal_status

        return await read_proposal_status(service, slug)

    async def read_content_digest(self, service: str, slug: str) -> tuple[str, str]:
        from orchestrator.temporal.activities.proposals import read_proposal_content_digest

        return await read_proposal_content_digest(service, slug)

    async def read_human_input(self, service: str, slug: str) -> str | None:
        from orchestrator.temporal.activities.human_input import find_human_input_request

        return await find_human_input_request(service, slug)

    def write_proposal(
        self, issue_url: str, *, dry_run: bool = False, context: InvestigationContext
    ) -> InvestigateResult:
        """Keep staging and rollback in the investigator. The CWFT owns publication."""
        from orchestrator.run_issue_investigator import DEFAULT_STATE_DIR, investigate

        return investigate(issue_url, state_dir=DEFAULT_STATE_DIR, dry_run=dry_run, **asdict(context))

    async def flip_status(self, request: DelegatedApproveInput) -> DelegatedApproveResult:
        """Run inside the approval activity context, preserving grant and heartbeat checks."""
        from orchestrator.temporal.activities.delegated_approval import submit_delegated_approve

        return await submit_delegated_approve(request)
