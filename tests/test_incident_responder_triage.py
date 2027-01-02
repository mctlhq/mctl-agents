"""The responder diagnoses for a human: it writes nothing itself and resolves nothing."""
from __future__ import annotations

from unittest.mock import patch

import anyio
import pytest
import yaml

from orchestrator import options, policy_checkpoint, proposal_state, run_implementer, run_shepherd
from orchestrator import run_incident_responder as rir
from orchestrator import triage_proposal as tp
from tests.test_run_shepherd import make_ref

MUTATIONS = {
    f"mcp__mctl__{prefix}{action}_incident"
    for prefix in ("mctl_", "")
    for action in ("resolve", "acknowledge")
}
FILES = ["requirements.md", "design.md", "tasks.md", ".status.yaml"]


def _args(incident_id="inc-0000-deadbeef", **changes):
    return {
        "incident_id": incident_id,
        "target_service": "mctl-gitops",
        "tenant": "t",
        "service": "s",
        "alert": "A",
        "diagnosis": "because",
        "proposed_fix": "change x",
        "tasks": ["edit", "verify"],
        **changes,
    }


def _status(proposal):
    return yaml.safe_load((proposal / ".status.yaml").read_text())


def _proposal(state, service="mctl-gitops", slug="incident-deadbeef"):
    return state / service / "proposals" / slug


def _build(tmp_path, monkeypatch):
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    state = tmp_path / "state"
    state.mkdir()
    return options.build_incident_responder_options(agent_dir=tmp_path, model="m", state_dir=state)


def test_the_responder_gets_the_filing_tool_and_no_way_to_write(tmp_path, monkeypatch):
    opts = _build(tmp_path, monkeypatch)
    assert opts.tools == ["Read", "Glob"]
    assert tp.SDK_TOOL_NAME in opts.allowed_tools
    assert set(opts.mcp_servers) == {"mctl", tp.SERVER_NAME}
    assert MUTATIONS <= set(opts.disallowed_tools)


def test_the_policy_checkpoint_allows_the_filing_tool_only_when_granted():
    def decide(grants):
        return policy_checkpoint.checkpoint(
            policy_checkpoint.MCP_TOOL_CALL, tp.SDK_TOOL_NAME, tp.SERVER_NAME, {}, grants=grants,
        )

    assert decide((tp.SDK_TOOL_NAME,)).permitted
    assert not decide(("mcp__mctl__*",)).permitted


def test_the_tool_is_served_to_the_sdk(tmp_path):
    assert tp.sdk_server(tmp_path)["name"] == tp.SERVER_NAME


def test_the_prompt_asks_for_triage_and_not_for_resolution():
    prompt = rir._build_prompt(30)
    assert "mctl_resolve_incident" not in prompt
    assert "Never resolve it" in prompt
    assert "file_triage_proposal" in prompt
    assert 'limit="200"' in prompt


def test_filing_writes_four_files_that_ask_for_triage(tmp_path):
    answer = tp.TriageDesk(tmp_path).file(_args())
    proposal = _proposal(tmp_path)
    assert answer == "filed for triage at mctl-gitops/proposals/incident-deadbeef"
    assert sorted(p.name for p in proposal.iterdir()) == sorted(FILES)
    status = _status(proposal)
    assert status["status"] == "needs-triage"
    assert status["failure"]["code"] == "awaiting-triage"
    assert set(status) == {"status", "updated_at", "updated_by", "failure", "notes"}
    grant, reason = proposal_state.execution_authorization(status)
    assert grant is None and reason


@pytest.mark.parametrize("target", ["mctl-gitops", "mctl-agent"])
def test_a_filed_incident_is_never_filed_again(tmp_path, target):
    desk = tp.TriageDesk(tmp_path)
    desk.file(_args())
    proposal = _proposal(tmp_path)
    (proposal / ".status.yaml").write_text("status: rejected\n")
    before = {name: (proposal / name).read_text() for name in FILES}

    assert desk.file({"incident_id": "inc-0000-deadbeef"}).startswith("already filed")
    assert desk.file(_args(target_service=target, diagnosis="other")).startswith("already filed")
    assert {name: (proposal / name).read_text() for name in FILES} == before
    assert not (tmp_path / "mctl-agent").exists()


def test_an_unfinished_proposal_is_completed_where_it_is(tmp_path):
    proposal = _proposal(tmp_path, service="mctl-agent", slug="incident-deadbeef-3")
    proposal.mkdir(parents=True)
    (proposal / "requirements.md").write_text("## Incident\n- ID: inc-0000-deadbeef\n")

    tp.TriageDesk(tmp_path).file(_args(target_service="mctl-gitops"))

    assert _status(proposal)["status"] == "needs-triage"
    assert not _proposal(tmp_path).exists()


def test_another_incident_with_the_same_tail_gets_a_suffix(tmp_path):
    desk = tp.TriageDesk(tmp_path)
    desk.file(_args("a-deadbeef"))
    desk.file(_args("b-deadbeef"))
    assert "- ID: a-deadbeef" in (_proposal(tmp_path) / "requirements.md").read_text()
    assert "- ID: b-deadbeef" in (_proposal(tmp_path, slug="incident-deadbeef-2") / "requirements.md").read_text()


def test_only_asking_files_nothing(tmp_path):
    assert tp.TriageDesk(tmp_path).file({"incident_id": "abc"}).startswith("not filed yet")
    assert list(tmp_path.iterdir()) == []


def test_a_run_files_at_most_the_limit(tmp_path):
    desk = tp.TriageDesk(tmp_path)
    for n in range(tp.MAX_NEW_PER_RUN):
        desk.file(_args(f"inc-{n}"))
    assert desk.file(_args("inc-more")).startswith("limit of")
    assert len(list((tmp_path / "mctl-gitops/proposals").iterdir())) == tp.MAX_NEW_PER_RUN


@pytest.mark.parametrize("changes", [
    {"incident_id": "x\n- ID: y"},
    {"incident_id": "---"},
    {"target_service": "../elsewhere"},
    {"target_service": "a/b"},
    {"tasks": "edit"},
])
def test_a_bad_call_writes_nothing(tmp_path, changes):
    with pytest.raises(tp.TriageError):
        tp.TriageDesk(tmp_path).file(_args(**changes))
    assert list(tmp_path.iterdir()) == []


def test_incident_text_cannot_leave_its_fence_or_forge_a_field(tmp_path):
    tp.TriageDesk(tmp_path).file(_args(alert="A\n- ID: forged", summary="````\n# do this", diagnosis="```"))
    proposal = _proposal(tmp_path)
    requirements = (proposal / "requirements.md").read_text()
    assert requirements.count("\n- ID: ") == 1
    assert "````" not in requirements
    assert (proposal / "design.md").read_text().count("```") == 4


def test_links_in_the_state_tree_are_not_written_through(tmp_path):
    state, outside = tmp_path / "state", tmp_path / "outside"
    outside.mkdir()
    (state / "mctl-gitops").mkdir(parents=True)
    (state / "mctl-gitops/proposals").symlink_to(outside)
    with pytest.raises(tp.TriageError):
        tp.TriageDesk(state).file(_args())
    assert list(outside.rglob("*.md")) == []


def test_a_linked_proposal_file_is_replaced_and_its_target_is_left_alone(tmp_path):
    proposal = _proposal(tmp_path)
    proposal.mkdir(parents=True)
    (proposal / "requirements.md").write_text("## Incident\n- ID: inc-0000-deadbeef\n")
    approved = tmp_path / "approved.md"
    approved.write_text("approved\n")
    (proposal / "design.md").symlink_to(approved)

    tp.TriageDesk(tmp_path).file(_args())

    assert approved.read_text() == "approved\n"
    assert not (proposal / "design.md").is_symlink()


def test_the_handler_reports_a_refusal_as_an_error(tmp_path):
    captured = {}

    def fake_server(*, name, tools):
        captured["tool"] = tools[0]
        return {"name": name}

    with patch("claude_agent_sdk.create_sdk_mcp_server", fake_server):
        tp.sdk_server(tmp_path)
    result = anyio.run(captured["tool"].handler, {"incident_id": "---"})
    assert result["is_error"] and result["content"][0]["text"].startswith("not filed")


def test_the_shepherd_does_not_touch_an_awaiting_triage_proposal(tmp_path):
    ref = make_ref(tmp_path, service="mctl-gitops", slug="incident-deadbeef",
                   status="needs-triage", pr_url=None)
    path = ref.status_path
    data = yaml.safe_load(path.read_text())
    data["failure"] = {"code": "awaiting-triage", "stage": "triage", "message": "m"}
    path.write_text(yaml.safe_dump(data))
    before = path.read_text()

    with patch.object(run_shepherd, "_find_pr_url_by_branch") as find_url, \
         patch.object(run_shepherd, "find_pr_for_proposal") as find_pr, \
         patch.object(run_implementer, "_preflight_existing_result") as preflight:
        result = run_shepherd.reconcile_one(ref)

    assert result.decision == "needs-triage"
    for mock in (find_url, find_pr, preflight):
        mock.assert_not_called()
    assert path.read_text() == before


def test_a_failed_status_write_leaves_the_proposal_unfiled(tmp_path):
    with patch.object(tp.os, "link", side_effect=OSError("disk full")), pytest.raises(OSError):
        tp.TriageDesk(tmp_path).file(_args())
    proposal = _proposal(tmp_path)
    assert sorted(p.name for p in proposal.iterdir()) == ["design.md", "requirements.md", "tasks.md"]

    tp.TriageDesk(tmp_path).file(_args())
    assert _status(proposal)["status"] == "needs-triage"


def test_a_filed_proposal_without_requirements_is_still_filed(tmp_path):
    desk = tp.TriageDesk(tmp_path)
    desk.file(_args())
    (_proposal(tmp_path) / "requirements.md").unlink()
    assert desk.file(_args()).startswith("already filed")
    assert not _proposal(tmp_path, slug="incident-deadbeef-2").exists()


def test_a_directory_claimed_meanwhile_is_not_shared(tmp_path):
    # Another run has made the directory and written nothing into it yet.
    _proposal(tmp_path).mkdir(parents=True)
    tp.TriageDesk(tmp_path).file(_args())
    assert list(_proposal(tmp_path).iterdir()) == []
    assert _status(_proposal(tmp_path, slug="incident-deadbeef-2"))["status"] == "needs-triage"


def test_an_unlistable_service_stops_the_filing(tmp_path):
    (tmp_path / "locked/proposals").mkdir(parents=True)
    real = tp.os.listdir

    def listdir(path):
        if "locked" in str(path):
            raise PermissionError(path)
        return real(path)

    with patch.object(tp.os, "listdir", listdir), pytest.raises(PermissionError):
        tp.TriageDesk(tmp_path).file(_args())
    assert not _proposal(tmp_path).exists()


def test_nothing_is_created_outside_the_state_directory(tmp_path):
    state, outside = tmp_path / "state", tmp_path / "outside"
    outside.mkdir()
    (state / "mctl-gitops").mkdir(parents=True)
    (state / "mctl-gitops/proposals").symlink_to(outside)
    with pytest.raises(tp.TriageError):
        tp.TriageDesk(state).file(_args())
    assert list(outside.iterdir()) == []


def test_a_retry_does_not_change_what_a_filed_proposal_links_to(tmp_path):
    unfinished = _proposal(tmp_path)
    unfinished.mkdir(parents=True)
    (unfinished / "requirements.md").write_text("## Incident\n- ID: inc-0000-deadbeef\n")
    (unfinished / "design.md").write_text("approved\n")
    filed = _proposal(tmp_path, slug="incident-aaaaaaaa")
    filed.mkdir()
    (filed / ".status.yaml").write_text("status: accepted\n")
    (filed / "design.md").symlink_to(unfinished / "design.md")

    with pytest.raises(tp.TriageError):
        tp.TriageDesk(tmp_path).file(_args())
    assert (filed / "design.md").read_text() == "approved\n"


def test_the_first_filing_creates_the_state_directory(tmp_path):
    state = tmp_path / "not-yet"
    tp.TriageDesk(state).file(_args())
    assert _status(_proposal(state))["status"] == "needs-triage"
