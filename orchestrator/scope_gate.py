"""The scope completion gate (mctlhq/mctl-agents#1153).

`scope_coverage` and `proposal_tasks` are pure. This module is the part that
touches the world: it snapshots the approved `tasks.md`, observes the diff and
the agent's task ledger, renders the verdict for the PR body and
`.status.yaml`, and answers the shepherd's question "may this head be merged
automatically?".

Two rules hold everywhere:

- whatever cannot be observed is `unknown`, never `complete`;
- no agent free text leaves this module: only grammar-checked item ids, reason
  codes, and the accepted paths and test names of `done` items.
"""
from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestrator import proposal_tasks, scope_coverage
from orchestrator.proposal_state import (
    PROPOSAL_DIGEST_FILES,
    content_digest_of,
    proposal_content_digest,
)

#: The agent's per-item report, in the clone root. Never committed.
LEDGER_FILENAME = ".implementer-ledger.json"
GIT_TIMEOUT_SECONDS = 120

COVERAGE_COMPLETE = "complete"
_HELD_COVERAGE = ("partial", "unverified", "unknown")

NO_CLOSING_KEYWORD_LINE = (
    "- Never write a closing keyword (close, fix or resolve, in any form) next to an "
    "issue\n  or PR number in a commit message. Write `Refs` instead."
)

LEDGER_PROMPT = f"""
Task ledger (required): before you finish, write `{LEDGER_FILENAME}` in the
repository root. Do NOT commit it. It is JSON:

{{"ledger_version": 1,
 "items": [
  {{"id": "1", "status": "done", "files": ["path/changed.py"], "tests": ["test_name"]}},
  {{"id": "2", "status": "not_done", "reason": "why"}},
  {{"id": "3", "status": "not_applicable", "reason": "why"}}]}}

Give one entry for every checkbox item of tasks.md, with the item's own id.
No other keys than id, status, files, tests, reason, report. `files` are
repository-relative paths your commits add or change. `tests` are test names
that appear on lines your commits add. A `done` item with nothing to point at
takes a `report` string instead and stays unverified. `not_done` is expected
when you did not do an item: it gives a `Refs` PR that a human finishes. Never
claim an item you did not do.
{NO_CLOSING_KEYWORD_LINE}
"""


def enabled() -> bool:
    """Only `off` disables the implementer-side evaluation. The shepherd's
    merge hold has no switch: without a verdict it holds."""
    return os.environ.get("IMPLEMENTER_SCOPE_GATE", "").strip().lower() != "off"


@dataclass(frozen=True)
class ScopeResult:
    coverage: scope_coverage.Coverage
    proposal_digest: str | None

    @property
    def state(self) -> str:
        return self.coverage.state


def snapshot_tasks(proposal_dir: Path, *expected_digests: str | None) -> bytes | None:
    """The `tasks.md` bytes, read BEFORE the model run and only if the four
    proposal files hash to every non-empty expected digest. None otherwise."""
    try:
        files = {
            name: (proposal_dir / name).read_bytes() if (proposal_dir / name).is_file() else None
            for name in PROPOSAL_DIGEST_FILES
        }
    except OSError as exc:
        print(f"warn: scope gate cannot read the proposal ({type(exc).__name__}: {exc})")
        return None
    wanted = [d for d in expected_digests if d]
    actual = content_digest_of(files)
    if not wanted or any(d != actual for d in wanted):
        return None
    return files["tasks.md"]


def _git(repo_dir: Path, *args: str) -> bytes:
    return subprocess.run(  # noqa: S603 - argv list, fixed program
        ["git", "-c", "core.quotePath=false", *args],  # noqa: S607
        cwd=repo_dir,
        check=True,
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
    ).stdout


def _read_ledger(repo_dir: Path) -> bytes | None:
    path = repo_dir / LEDGER_FILENAME
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("rb") as fh:
        return fh.read(scope_coverage.MAX_LEDGER_BYTES + 1)


def _observe_diff(repo_dir: Path, base_sha: str) -> scope_coverage.DiffObservation:
    span = f"{base_sha}...HEAD"
    flags = ("--no-ext-diff", "--no-textconv", "--no-renames")
    names = scope_coverage.parse_name_status_z(_git(repo_dir, "diff", "--name-status", "-z", *flags, span))
    text = _git(repo_dir, "diff", "-U0", *flags, span).decode("utf-8", errors="replace")
    added, truncated = scope_coverage.parse_added_lines(text)
    return scope_coverage.DiffObservation(names, added, truncated)


def evaluate_scope(
    repo_dir: Path,
    proposal_dir: Path,
    *,
    tasks_bytes: bytes | None,
    proposal_digest: str | None,
    base_sha: str | None,
    marker_remaining: Sequence[tuple[str, str]] = (),
) -> ScopeResult:
    """Coverage of the pushed-to-be head. Never raises.

    `base_sha` is the HEAD captured before the model run, not `origin/HEAD`:
    the agent can move a ref, and a moved base would widen the diff.
    """
    tasks: proposal_tasks.TaskList | None = None
    ledger = scope_coverage.parse_ledger(None)
    try:
        if tasks_bytes is None:
            raise _Unobserved("scope_unobserved")
        tasks = proposal_tasks.parse_task_items(tasks_bytes.decode("utf-8"))
        if proposal_content_digest(proposal_dir) != proposal_digest:
            raise _Unobserved("proposal_changed_during_run")
        if not base_sha:
            raise _Unobserved("diff_unobserved")
        ledger = scope_coverage.parse_ledger(_read_ledger(repo_dir))
        diff = _observe_diff(repo_dir, base_sha)
        tracked = bool(_git(repo_dir, "ls-files", "-z", "--", LEDGER_FILENAME)) or (
            LEDGER_FILENAME in diff.changed_files
        )
        coverage = scope_coverage.evaluate(
            tasks, ledger, diff, ledger_tracked=tracked, marker_remaining=marker_remaining
        )
    except Exception as exc:  # noqa: BLE001 - an unobservable scope is unknown
        code = exc.code if isinstance(exc, _Unobserved) else "scope_unobserved"
        if not isinstance(exc, _Unobserved):
            print(f"warn: scope evaluation failed ({type(exc).__name__}: {exc})")
        coverage = scope_coverage.evaluate(
            tasks, ledger, None, unknown_reason=code, marker_remaining=marker_remaining
        )
    return ScopeResult(coverage, proposal_digest)


class _Unobserved(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def status_block(result: ScopeResult, *, head_sha: str | None, pr_url: str | None) -> dict[str, Any]:
    """The `.status.yaml` `scope:` block."""
    cov = result.coverage
    block: dict[str, Any] = {"coverage": cov.state}
    if cov.reason:
        block["reason"] = cov.reason
    block["proposal_digest"] = result.proposal_digest
    if cov.ledger_digest:
        block["ledger_digest"] = cov.ledger_digest
    block["head_sha"] = head_sha
    items: list[dict[str, Any]] = []
    for item in cov.items:
        entry: dict[str, Any] = {"id": item.id, "status": item.status}
        if item.status == "done":
            if item.files:
                entry["files"] = list(item.files)
            if item.tests:
                entry["tests"] = list(item.tests)
        else:
            entry["reason"] = item.reason
        items.append(entry)
    block["items"] = items
    if cov.state != COVERAGE_COMPLETE:
        block["continuation"] = {
            "state": "recorded",
            "items": list(cov.remaining_ids),
            "from_pr": pr_url,
        }
    return block


def not_evaluated_block(head_sha: str | None) -> dict[str, Any]:
    return {"coverage": "unknown", "reason": "not_evaluated", "head_sha": head_sha}


def adopted_block(
    existing: Any, proposal_dir: Path, head_sha: str | None
) -> dict[str, Any]:
    """The block for a PR a previous run opened: keep a matching one."""
    if (
        isinstance(existing, dict)
        and head_sha
        and existing.get("head_sha") == head_sha
        and existing.get("proposal_digest") == _digest_or_none(proposal_dir)
    ):
        return existing
    return not_evaluated_block(head_sha)


def _digest_or_none(proposal_dir: Path) -> str | None:
    try:
        return proposal_content_digest(proposal_dir)
    except OSError:
        return None


def body_section(result: ScopeResult | None) -> str:
    """The PR body section. Orchestrator text, item ids and reason codes only,
    so it can never add a closing reference."""
    head = "\n\n## Scope coverage (tasks.md)\n\n"
    if result is None:
        return head + "Not evaluated. This PR does not claim the full approved scope."
    cov = result.coverage
    lines = [f"- {i.id}: {i.status} ({i.reason})" for i in cov.items]
    text = head + f"State: {cov.state}" + (f" ({cov.reason})" if cov.reason else "")
    if lines:
        text += "\n\n" + "\n".join(lines)
    if cov.state != COVERAGE_COMPLETE:
        missing = ", ".join(cov.remaining_ids) or "scope could not be observed"
        text += f"\n\nNot verified: {missing}.\nThis PR does not claim the full approved scope."
    return text


def merge_hold(status: dict[str, Any], head_sha: str, proposal_dir: Path) -> str:
    """Why this head must not be merged automatically, or "" to allow it.

    Default deny: only a `complete` verdict for exactly this head and exactly
    the current proposal content allows a merge.
    """
    scope = status.get("scope")
    if not isinstance(scope, dict):
        return "scope-not-evaluated"
    coverage = scope.get("coverage")
    if coverage != COVERAGE_COMPLETE:
        return f"scope-{coverage}" if coverage in _HELD_COVERAGE else "scope-invalid"
    if not head_sha or scope.get("head_sha") != head_sha:
        return "scope-stale-head"
    digest = _digest_or_none(proposal_dir)
    if digest is None:
        return "scope-proposal-unreadable"
    if scope.get("proposal_digest") != digest:
        return "scope-proposal-changed"
    return ""
