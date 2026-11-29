"""mctl-agents#335 on the 1.117.x line: a failed proposal (needs-triage /
review-stuck) with no recorded PR may be re-investigated; one with a PR, and
every in-flight state, stays protected. Backported from b2304de + 638d899."""
from __future__ import annotations

import pytest
import yaml

from orchestrator import run_issue_investigator as inv
from orchestrator.temporal.workflows import dev_loop


# --- #335 -----------------------------------------------------------------
@pytest.mark.parametrize("status", ["needs-triage", "review-stuck"])
def test_failure_states_rewritable_only_without_pr(status):
    assert inv._rewrite_allowed({"status": status})
    assert not inv._rewrite_allowed({"status": status, "pr": "https://github.com/o/r/pull/1"})


@pytest.mark.parametrize("status", ["accepted", "implemented", "merged", "rejected"])
def test_in_flight_states_stay_protected(status):
    assert not inv._rewrite_allowed({"status": status})
    assert inv._rewrite_allowed({}) and inv._rewrite_allowed({"status": "proposed"})


def test_workflow_set_is_not_widened():
    # Replay safety and "refused rewrite keeps ending early" (see dev_loop).
    assert set(dev_loop._OVERWRITABLE_PROPOSAL_STATUSES) == {"proposed"}


def test_reopened_from_is_persisted(tmp_path):
    from tests.test_run_issue_investigator import _issue

    marker = {"status": "review-stuck", "updated_by": "shepherd", "updated_at": "t0"}
    path = inv.write_status_yaml(tmp_path / "p", _issue(), reopened_from=marker)
    assert yaml.safe_load(path.read_text())["reopened_from"] == marker
    plain = inv.write_status_yaml(tmp_path / "q", _issue())
    assert "reopened_from" not in yaml.safe_load(plain.read_text())
