"""The responder diagnoses for a human: it resolves nothing and schedules nothing."""
from __future__ import annotations

from unittest.mock import patch

import anyio
import pytest
import yaml

from config.settings import AGENTS_DIR
from orchestrator import options, proposal_state, run_implementer, run_shepherd
from orchestrator import run_incident_responder as rir
from tests.test_run_shepherd import make_ref

MUTATIONS = {
    f"mcp__mctl__{prefix}{action}_incident"
    for prefix in ("mctl_", "")
    for action in ("resolve", "acknowledge")
}


def _build(tmp_path, monkeypatch):
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    agent_dir = tmp_path / "_incident-responder"
    agent_dir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    return options.build_incident_responder_options(agent_dir=agent_dir, model="m", state_dir=state), state


TRIAGE = (
    "status: needs-triage\nfailure:\n  code: awaiting-triage\n"
    "  stage: triage\n  message: m\n"
)


def _write_denied(opts, path, content=TRIAGE) -> bool:
    async def run() -> bool:
        call = {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}}
        for matcher in opts.hooks["PreToolUse"]:
            if "Write" not in (matcher.matcher or "").split("|"):
                continue
            for hook in matcher.hooks:
                out = await hook(call, None, None)
                if out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
                    return True
        return False

    return anyio.run(run)


def test_the_responder_cannot_change_incidents(tmp_path, monkeypatch):
    opts, _ = _build(tmp_path, monkeypatch)
    assert MUTATIONS <= set(opts.disallowed_tools)


def test_the_prompt_asks_for_triage_and_not_for_resolution(tmp_path):
    prompt = rir._build_prompt(tmp_path, 30)
    assert "mctl_resolve_incident" not in prompt
    assert "Never resolve it" in prompt
    assert "It has no proposal yet" in prompt
    assert "finish that proposal" in prompt
    assert 'limit="200"' in prompt


def test_the_status_template_is_needs_triage_and_not_executable():
    text = (AGENTS_DIR / "_incident-responder" / "CLAUDE.md").read_text()
    block = text.split("```yaml\n", 1)[1].split("```", 1)[0]
    status = yaml.safe_load(block.replace("<the current time", "x <the current time"))
    assert status["status"] == "needs-triage"
    assert status["failure"]["code"] == "awaiting-triage"
    grant, reason = proposal_state.execution_authorization(status)
    assert grant is None and reason


@pytest.mark.parametrize("status", ["needs-triage", "accepted", "rejected"])
def test_a_filed_proposal_cannot_be_changed(tmp_path, monkeypatch, status):
    opts, state = _build(tmp_path, monkeypatch)
    proposal = state / "mctl-gitops" / "proposals" / "incident-deadbeef"
    proposal.mkdir(parents=True)
    files = ("requirements.md", "design.md", "tasks.md", ".status.yaml")
    for name in files:
        assert not _write_denied(opts, proposal / name), name
    (proposal / ".status.yaml").write_text(f"status: {status}\n")
    for name in files:
        assert _write_denied(opts, proposal / name), name
    assert _write_denied(opts, proposal / ".." / "incident-deadbeef" / "design.md")


@pytest.mark.parametrize("content", [
    "status: accepted\n",
    "status: needs-triage\n",
    TRIAGE + "approval:\n  approved_by: x\n",
    TRIAGE + "control: {}\n",
    TRIAGE + "pr: https://github.com/o/r/pull/1\n",
    "not: [valid",
])
def test_a_new_status_file_can_only_ask_for_triage(tmp_path, monkeypatch, content):
    opts, state = _build(tmp_path, monkeypatch)
    assert _write_denied(opts, state / "s" / "proposals" / "incident-1" / ".status.yaml", content)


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


@pytest.mark.parametrize("destination", ["elsewhere.txt", ".status.yaml"])
def test_a_symlink_is_not_written_through(tmp_path, monkeypatch, destination):
    opts, state = _build(tmp_path, monkeypatch)
    proposal = state / "s" / "proposals" / "incident-1"
    proposal.mkdir(parents=True)
    (proposal / ".status.yaml").symlink_to(destination)  # dangling, or a loop
    assert _write_denied(opts, proposal / ".status.yaml", "status: accepted\n")
    assert _write_denied(opts, proposal / "design.md")


def test_the_target_of_a_linked_status_file_is_protected(tmp_path, monkeypatch):
    opts, state = _build(tmp_path, monkeypatch)
    filed = state / "s" / "proposals" / "incident-1"
    filed.mkdir(parents=True)
    target = state / "s" / "shared.yaml"
    target.write_text("status: rejected\n")
    (filed / ".status.yaml").symlink_to(target)
    assert _write_denied(opts, target, "status: accepted\n")


@pytest.mark.parametrize("relative", [
    "s/proposals/incident-1/appendix/evidence.md",
    "s/proposals/incident-2/notes.md",
    "s/shared.yaml",
    "s/proposals/issue-12-x/design.md",
])
def test_only_the_four_proposal_files_can_be_written(tmp_path, monkeypatch, relative):
    opts, state = _build(tmp_path, monkeypatch)
    (state / "s" / "proposals" / "incident-1" / "appendix").mkdir(parents=True)
    assert _write_denied(opts, state / relative)
