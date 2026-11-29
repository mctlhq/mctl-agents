"""The swap-time re-check for reopened failure states (agy P2 on #1148)."""
from __future__ import annotations

import pytest
import yaml

from orchestrator import run_issue_investigator as inv


# --- the swap-time re-check (agy P2 on #1148) ------------------------------


def _harness(tmp_path, monkeypatch, number):
    from tests.test_run_issue_investigator import _investigate_harness

    return _investigate_harness(
        tmp_path, monkeypatch, number=number,
        agent=lambda repo_dir, prompt, proposal_dir: [
            (proposal_dir / name).write_text(f"v1 {name}")
            for name in ("requirements.md", "design.md", "tasks.md")
        ],
    )


def _set_status(proposal_dir, **fields):
    status = proposal_dir / ".status.yaml"
    data = yaml.safe_load(status.read_text())
    data.update(fields)
    status.write_text(yaml.safe_dump(data))


def _racing_agent(proposal_dir, **fields):
    def _agent(repo_dir, prompt, staging):
        for name in ("requirements.md", "design.md", "tasks.md"):
            (staging / name).write_text(f"v2 {name}")
        _set_status(proposal_dir, **fields)
    return _agent


@pytest.mark.parametrize("racing_to", ["needs-triage", "review-stuck"])
def test_a_proposal_that_fails_mid_run_is_not_overwritten(tmp_path, monkeypatch, racing_to):
    issue = _harness(tmp_path, monkeypatch, 901)
    first = inv.investigate(issue.ref.url, state_dir=tmp_path)
    assert first.error is None

    monkeypatch.setattr(inv, "_run_agent", _racing_agent(
        first.proposal_dir, status=racing_to, updated_at="mid-run"))
    second = inv.investigate(issue.ref.url, state_dir=tmp_path)

    assert second.error is not None and "refusing to overwrite" in second.error
    live = yaml.safe_load((first.proposal_dir / ".status.yaml").read_text())
    assert live["status"] == racing_to
    assert (first.proposal_dir / "design.md").read_text() == "v1 design.md"


def test_a_failure_state_that_changed_mid_run_is_not_overwritten(tmp_path, monkeypatch):
    issue = _harness(tmp_path, monkeypatch, 902)
    first = inv.investigate(issue.ref.url, state_dir=tmp_path)
    _set_status(first.proposal_dir, status="needs-triage", updated_at="t0")

    monkeypatch.setattr(inv, "_run_agent", _racing_agent(
        first.proposal_dir, status="review-stuck", updated_at="t1"))
    second = inv.investigate(issue.ref.url, state_dir=tmp_path)

    assert second.error is not None and "refusing to overwrite" in second.error
    assert yaml.safe_load((first.proposal_dir / ".status.yaml").read_text())["status"] == "review-stuck"


def test_an_unchanged_failure_state_is_reopened_with_its_audit(tmp_path, monkeypatch):
    issue = _harness(tmp_path, monkeypatch, 903)
    first = inv.investigate(issue.ref.url, state_dir=tmp_path)
    _set_status(first.proposal_dir, status="needs-triage", updated_at="t0", updated_by="mctl-agents[bot]")

    monkeypatch.setattr(inv, "_run_agent", _racing_agent(first.proposal_dir))
    second = inv.investigate(issue.ref.url, state_dir=tmp_path)

    assert second.error is None, second.error
    live = yaml.safe_load((first.proposal_dir / ".status.yaml").read_text())
    assert live["status"] == "proposed"
    assert live["reopened_from"] == {"status": "needs-triage", "updated_by": "mctl-agents[bot]", "updated_at": "t0"}
    assert (first.proposal_dir / "design.md").read_text() == "v2 design.md"


def test_a_failure_state_with_a_pr_is_refused_end_to_end(tmp_path, monkeypatch):
    issue = _harness(tmp_path, monkeypatch, 904)
    first = inv.investigate(issue.ref.url, state_dir=tmp_path)
    _set_status(first.proposal_dir, status="needs-triage", pr="https://github.com/o/r/pull/1")

    second = inv.investigate(issue.ref.url, state_dir=tmp_path)

    assert second.skipped_reason and "refusing to overwrite" in second.skipped_reason
    assert yaml.safe_load((first.proposal_dir / ".status.yaml").read_text())["status"] == "needs-triage"
