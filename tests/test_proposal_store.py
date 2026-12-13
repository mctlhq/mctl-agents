"""S1 compatibility with the public GitOps path at 878e36e (mctl-agents#1174)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from temporalio.testing import ActivityEnvironment

from orchestrator import run_implementer as implementer
from orchestrator import run_issue_investigator as investigator
from orchestrator.proposal_state import proposal_content_digest
from orchestrator.proposal_store import (
    BindingState,
    GitHubGitopsStore,
    InvestigationContext,
    ProposalStore,
    SourceBinding,
    StoreUnknown,
)
from orchestrator.temporal.activities import delegated_approval as approval
from orchestrator.temporal.issue_ref import workflow_id_for
from tests.test_delegated_approval import AAR, EXECUTE, SERVICE_TOKEN, WE, _Api, _route
from tests.test_proposal_digest_remote import FILES, SHA, _GitHub
from tests.test_run_issue_investigator import _investigate_harness

ISSUE = "https://github.com/mctlhq/mctl-agents/issues/7"
SERVICE = "mctl-agents"
GOLDEN = json.loads((Path(__file__).parent / "fixtures/proposal-store-s1.json").read_bytes())


@pytest.mark.parametrize("state", [BindingState.BOUND, BindingState.UNKNOWN, None, False, "UNBOUND"])
def test_fc_1_refuse_public_store_before_writing(state, monkeypatch):
    write = Mock()
    monkeypatch.setattr(investigator, "investigate", write)
    with pytest.raises(StoreUnknown):
        GitHubGitopsStore(SourceBinding(ISSUE, state)).write_proposal(ISSUE, context=InvestigationContext())
    write.assert_not_called()


@pytest.fixture
def store() -> ProposalStore:
    return GitHubGitopsStore(SourceBinding(ISSUE, BindingState.UNBOUND))


def test_fc_3_investigation_uses_the_existing_checkout(store, monkeypatch):
    write = Mock()
    monkeypatch.setattr(investigator, "investigate", write)
    context = InvestigationContext(work_item_id="wi_7", temporal_workflow_id=GOLDEN["workflow"])
    assert store.write_proposal(ISSUE, context=context, dry_run=True) is write.return_value
    assert write.call_args.args == (ISSUE,)
    assert write.call_args.kwargs["state_dir"] == investigator.DEFAULT_STATE_DIR
    assert write.call_args.kwargs["dry_run"] is True
    assert write.call_args.kwargs["work_item_id"] == "wi_7"
    assert write.call_args.kwargs["temporal_workflow_id"] == GOLDEN["workflow"]


@pytest.mark.anyio
async def test_fc_3_public_paths_and_digest(store, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN_FILE", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    listing = "/repos/mctlhq/mctl-gitops/contents/platform-gitops/agents-state/mctl-agents/proposals"
    github = _GitHub({**FILES, ".status.yaml": b"status: proposed\n", "human-input/request.json": b"{}\n"})

    def route(request):
        assert request.url.host == "api.github.com"
        assert request.method == "GET"
        if request.url.path == listing:
            return httpx.Response(200, json=[{"type": "dir", "name": "issue-7-x"}])
        if request.url.path != "/repos/mctlhq/mctl-gitops/commits/main":
            assert request.url.path.startswith(listing + "/issue-7-x/")
        return github(request)

    _route(monkeypatch, route)
    slug = await store.find_slug(SERVICE, "7")
    assert slug == GOLDEN["slug"] == investigator.build_slug(7, "X")
    assert await store.read_status(SERVICE, slug) == "proposed"
    assert await store.read_human_input(SERVICE, slug) == "{}\n"
    assert await store.read_content_digest(SERVICE, slug) == (GOLDEN["digest"], SHA)
    assert github.refs[-4:] == [SHA] * 4


def test_fc_3_issue_and_pr_bytes(monkeypatch, tmp_path):
    assert workflow_id_for(ISSUE) == GOLDEN["workflow"]
    command = Mock()
    monkeypatch.setattr(investigator, "_run", command)
    monkeypatch.setattr(investigator, "policy_checkpoint", Mock())
    investigator.post_proposal_comment(ISSUE, SERVICE, GOLDEN["slug"])
    command.assert_called_once_with(["gh", "issue", "comment", ISSUE, "--body", GOLDEN["comment"]])

    (tmp_path / ".status.yaml").write_text(
        "status: accepted\nsource: {type: github_issue, repo: mctlhq/mctl-agents, issue: 7}\n"
    )
    # Unknown spike classification must keep the issue open.
    monkeypatch.setattr(implementer, "_gh_api_json", Mock(side_effect=RuntimeError))
    ref = implementer.ProposalRef(SERVICE, GOLDEN["slug"], tmp_path, "accepted")
    assert implementer._pr_title_and_body(ref) == (GOLDEN["title"], GOLDEN["body"])


@pytest.mark.anyio
async def test_fc_3_flip_uses_the_delegated_operation(store, monkeypatch):
    monkeypatch.setenv("MCTL_TOKEN", SERVICE_TOKEN)
    api = _Api()
    api.phases = ["Succeeded"]
    _route(monkeypatch, api)
    request = approval.DelegatedApproveInput(WE, AAR, SERVICE, GOLDEN["slug"])
    result = await ActivityEnvironment().run(store.flip_status, request)
    assert result.result.succeeded
    execute, = api.to(EXECUTE)
    assert execute.headers[approval.ON_BEHALF_OF_HEADER] == AAR
    assert execute.content == b'{"service":"mctl-agents","slug":"issue-7-x"}'

def test_fc_3_published_files_match_the_remote_digest(tmp_path, monkeypatch):
    def agent(repo_dir, prompt, proposal_dir):
        for name, content in FILES.items():
            (proposal_dir / name).write_bytes(content)

    issue = _investigate_harness(tmp_path, monkeypatch, agent=agent, title="X")
    monkeypatch.setattr(investigator, "DEFAULT_STATE_DIR", tmp_path)
    store = GitHubGitopsStore(SourceBinding(issue.ref.url, BindingState.UNBOUND))
    result = store.write_proposal(issue.ref.url, context=InvestigationContext())
    assert result.error is None
    published = tmp_path / "mctl-telegram/proposals/issue-7-x"
    assert (published / ".status.yaml").is_file()
    assert proposal_content_digest(published) == GOLDEN["digest"]


def test_fc_1_public_writer_cannot_be_reused_for_another_issue(store, monkeypatch):
    write = Mock()
    monkeypatch.setattr(investigator, "investigate", write)
    other = ISSUE.replace("issues/7", "issues/8")
    with pytest.raises(StoreUnknown):
        store.write_proposal(other, context=InvestigationContext())
    with pytest.raises(StoreUnknown):
        store.write_proposal(ISSUE, context=InvestigationContext(temporal_workflow_id=workflow_id_for(other)))
    write.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("service", "slug"), [
    ("other", "issue-7-x"),
    (SERVICE, "issue-70-x"),
    (SERVICE, "issue-7-x/../../issue-8-y"),
])
async def test_fc_1_reads_and_flip_cannot_switch_sources(store, service, slug, monkeypatch):
    client = Mock(side_effect=AssertionError("unexpected I/O"))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    for read in (store.read_status, store.read_content_digest, store.read_human_input):
        with pytest.raises(StoreUnknown):
            await read(service, slug)
    with pytest.raises(StoreUnknown):
        await store.find_slug(service, "8")
    with pytest.raises(StoreUnknown):
        await store.flip_status(approval.DelegatedApproveInput(WE, AAR, service, slug))
    client.assert_not_called()
