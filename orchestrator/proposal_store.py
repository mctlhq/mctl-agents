"""Proposal operations for an already classified source (mctl-agents#1174).

S1 only defines the boundary. Worker registration, workflow history and the
GitOps checkout/commit steps remain unchanged. Never infer binding state from
issue content. Only a confirmed unbound source can use this adapter.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Protocol

from orchestrator.temporal.issue_ref import parse_issue_url, workflow_id_for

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


@dataclass(frozen=True, slots=True)
class SourceBinding:
    """One decision from the binding authority, scoped to one issue."""

    issue_url: str
    state: BindingState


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

    binding: SourceBinding

    def __post_init__(self) -> None:
        if self.binding.state is not BindingState.UNBOUND:
            raise StoreUnknown("public GitOps requires a confirmed unbound source")
        try:
            source = parse_issue_url(self.binding.issue_url)
        except ValueError:
            raise StoreUnknown("invalid proposal source") from None
        if source.repo in {".", ".."} or source.number.startswith("0"):
            raise StoreUnknown("invalid proposal source")

    def _check_proposal(self, service: str, slug: str) -> None:
        source = parse_issue_url(self.binding.issue_url)
        if service != source.repo or not re.fullmatch(rf"issue-{source.number}-[a-z0-9-]+", slug):
            raise StoreUnknown("proposal outside the selected source")

    async def find_slug(self, service: str, issue_number: str) -> str | None:
        from orchestrator.temporal.activities.proposals import find_proposal_slug

        source = parse_issue_url(self.binding.issue_url)
        if (service, issue_number) != (source.repo, source.number):
            raise StoreUnknown("issue outside the selected source")
        slug = await find_proposal_slug(service, issue_number)
        if slug is not None:
            self._check_proposal(service, slug)
        return slug

    async def read_status(self, service: str, slug: str) -> str | None:
        from orchestrator.temporal.activities.proposals import read_proposal_status

        self._check_proposal(service, slug)
        return await read_proposal_status(service, slug)

    async def read_content_digest(self, service: str, slug: str) -> tuple[str, str]:
        from orchestrator.temporal.activities.proposals import read_proposal_content_digest

        self._check_proposal(service, slug)
        return await read_proposal_content_digest(service, slug)

    async def read_human_input(self, service: str, slug: str) -> str | None:
        from orchestrator.temporal.activities.human_input import find_human_input_request

        self._check_proposal(service, slug)
        return await find_human_input_request(service, slug)

    def write_proposal(
        self, issue_url: str, *, dry_run: bool = False, context: InvestigationContext
    ) -> InvestigateResult:
        """Keep staging and rollback in the investigator. The CWFT owns publication."""
        from orchestrator.run_issue_investigator import DEFAULT_STATE_DIR, investigate

        if issue_url != self.binding.issue_url:
            raise StoreUnknown("write outside the selected source")
        if context.temporal_workflow_id not in (None, workflow_id_for(issue_url)):
            raise StoreUnknown("workflow outside the selected source")
        return investigate(self.binding.issue_url, state_dir=DEFAULT_STATE_DIR, dry_run=dry_run, **asdict(context))

    async def flip_status(self, request: DelegatedApproveInput) -> DelegatedApproveResult:
        """Run inside the approval activity context, preserving grant and heartbeat checks."""
        from orchestrator.temporal.activities.delegated_approval import submit_delegated_approve

        self._check_proposal(request.service, request.slug)
        return await submit_delegated_approve(request)
