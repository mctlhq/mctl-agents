"""Shared pytest fixtures.

The repo has no pyproject.toml; we resolve the project root by walking
up from this file so `pytest` can be run from anywhere.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

# Put the repo root on sys.path so `import orchestrator.run_shepherd`
# resolves without an editable install.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def followup_enabled(monkeypatch):
    """Open the follow-up switch for one test.

    The shipped code never does (`orchestrator.followup_policy`). Requested
    by name, never autouse: the tests that ask for it cover what runs behind
    the switch, which stays in the tree. `test_followup_disabled.py` covers
    the shipped behaviour and must not use it.
    """
    policy = importlib.import_module("orchestrator.followup_policy")
    monkeypatch.setattr(policy, "followup_enabled", lambda *args, **kwargs: True)


@pytest.fixture(autouse=True)
def _no_live_refusal_replies(monkeypatch):
    """Keep the shepherd's refusal arm from talking to GitHub in tests.

    `process_one`'s refusal arm calls `run_shepherd.post_refusal_replies`,
    which lists the PR's comments and posts the implementer's reason with
    `gh`. Dozens of existing tests drive that arm with fixture PRs that point
    at real repositories (`mctlhq/mctl-web`), and on a machine where `gh` is
    authenticated a stray run would post a real comment. Stubbed for every
    test; the tests of the function itself hold a reference taken at import
    time (before this fixture runs) and drive it with `_run`/`_gh_api_json`
    stubbed.
    """
    # Imported unconditionally, not looked up in sys.modules: the guarantee
    # must not depend on some other test module having imported it first.
    shepherd = importlib.import_module("orchestrator.run_shepherd")
    monkeypatch.setattr(shepherd, "post_refusal_replies", lambda *_a, **_kw: None)
    # Same reason, read side: the address-review path reads the PR's agy
    # comment before the follow-up. "Unknown" (None) is its no-op answer.
    monkeypatch.setattr(shepherd, "read_agy_advisory", lambda *_a, **_kw: None)
    yield


@pytest.fixture(autouse=True)
def _scope_gate_off(request, monkeypatch):
    """The scope completion gate (mctl-agents#1153) is opt-out in production
    and opt-in here: the existing implementer and shepherd tests drive
    proposals with no `tasks.md` and no verdict. `test_scope_gate.py` covers
    the gate as shipped and is excluded."""
    if request.module.__name__.rsplit(".", 1)[-1] == "test_scope_gate":
        return
    scope_gate = importlib.import_module("orchestrator.scope_gate")
    monkeypatch.setenv("IMPLEMENTER_SCOPE_GATE", "off")
    monkeypatch.setattr(scope_gate, "merge_hold", lambda *_a, **_kw: "")


@pytest.fixture(autouse=True)
def _reset_credential_state(monkeypatch):
    """The last-good credential cache and the 429 rotation flag are process state."""
    credential_files = importlib.import_module("orchestrator.credential_files")
    auth = importlib.import_module("orchestrator.auth")
    credential_files._LAST_GOOD.clear()
    monkeypatch.setattr(auth, "_use_secondary", False)
    yield
    credential_files._LAST_GOOD.clear()


@pytest.fixture(autouse=True)
def _granted_approval(monkeypatch):
    """Answer the implementer's approval-grant check as a spent human grant.

    `_implement_one` verifies the mctl-api grant behind every accepted
    proposal (`orchestrator.approval_evidence`) and marks it executed before
    `gh pr create`. Dozens of implementer tests drive it past that point with
    fixture proposals and no mctl-api, so both calls are stubbed for every
    test. The gate's own tests (`test_run_implementer_approval_grant.py`)
    hold references taken at import time, before this fixture runs, and
    restore them.
    """
    from orchestrator import action_approvals as aa
    from orchestrator import approval_evidence as ae

    implementer = importlib.import_module("orchestrator.run_implementer")
    monkeypatch.setattr(
        implementer, "_verify_grant",
        lambda *_a, **_kw: ae.GrantVerdict(ok=True, grant_id="aar_test", allow_new_run=True),
    )
    monkeypatch.setattr(implementer, "_execute_grant", lambda *_a, **_kw: aa.ApprovalAnswer(aa.EXECUTED_NOW))
    yield


@pytest.fixture(autouse=True)
def _authorized_execution(monkeypatch):
    """Answer the implementer's execution-authorization gate as a human approval.

    `_implement_one` applies `proposal_state.execution_authorization` to every
    accepted proposal before it runs (mctl-agents#703), the same contract the
    implement sweep schedules by. The implementer tests that drive it further
    use fixture status files with no approval block, so the gate is answered
    for every test, exactly like the grant check above. The contract's own
    tests (`test_execution_authorization_contract.py`) hold the real function,
    taken at import time, and restore it.
    """
    from orchestrator.proposal_state import AUTHORIZATION_HUMAN_APPROVAL

    implementer = importlib.import_module("orchestrator.run_implementer")
    monkeypatch.setattr(implementer, "_execution_authorization", lambda _ref: (AUTHORIZATION_HUMAN_APPROVAL, None))
    yield


@pytest.fixture(autouse=True, scope="session")
def _evict_cached_runs_when_a_worker_stops():
    """Make every SDK worker the suite stops evict the runs it still caches,
    instead of leaving them for the garbage collector to finalize inside some
    later workflow's activation (mctlhq/mctl-agents#912; the mechanism is
    written up in tests/temporal_harness.py).

    Patched on the SDK's `_WorkflowWorker` rather than in
    `temporal_harness.Worker`, because every worker the process stops has
    the hazard: the bare `temporalio.worker.Worker`s some modules build, and
    the ones orchestrator/temporal/worker.py builds under test_worker_roles.
    `setattr` raises if `run` is ever gone, and a missing run cache fails the
    test through `_unevicted_runs_fail_the_test`, so an SDK upgrade cannot
    quietly turn this into a no-op. tests/test_worker_teardown_eviction.py
    replays #912 itself, which is what catches a cache the SDK still has but
    no longer fills.
    """
    from temporalio.worker._workflow import _WorkflowWorker

    from tests.temporal_harness import evicting_after_shutdown

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_WorkflowWorker, "run", evicting_after_shutdown(_WorkflowWorker.run))
        yield


@pytest.fixture(autouse=True)
def _unevicted_runs_fail_the_test():
    """Fail the test whose worker stopped with a run the teardown eviction
    could not tear down: that run's coroutines are still suspended, which is
    exactly the state #912 came from."""
    yield
    from tests.temporal_harness import EVICTION_FAILURES

    failures = list(EVICTION_FAILURES)
    EVICTION_FAILURES.clear()
    if failures:
        pytest.fail("a stopped worker left runs its eviction could not tear down (#912): " + "; ".join(failures))


@pytest.fixture
def anyio_backend() -> str:
    # Pins anyio's pytest plugin (auto-registered since anyio is already a
    # pinned dependency — no separate pytest-asyncio needed) to asyncio only.
    # temporalio's own async machinery (ActivityEnvironment,
    # WorkflowEnvironment) is asyncio-native; anyio's other backend (trio)
    # would not interoperate with it.
    return "asyncio"


class FakeMcpClient:
    """Stands in for ClaudeSDKClient across the mctl-MCP-guard tests.

    ``statuses`` is a list of {"mcpServers": [...]} dicts consumed in order
    by get_mcp_status() — the last entry repeats once exhausted. ``messages``
    is what receive_response()/receive_messages() yield. Pass ``status_error`` to make
    get_mcp_status() raise instead (SDK control-request failure). If
    get_mcp_status is never expected to be called (mcp_configured=False),
    leave ``statuses`` empty — it will raise AssertionError on any call.
    """

    def __init__(self, *, options=None, statuses=(), messages=(), status_error=None):
        self._statuses = list(statuses)
        self._messages = messages
        self._status_error = status_error
        self.status_calls = 0
        self.queried_prompt = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get_mcp_status(self):
        self.status_calls += 1
        if self._status_error is not None:
            raise self._status_error
        if not self._statuses:
            raise AssertionError("get_mcp_status() called but no statuses were configured")
        if len(self._statuses) > 1:
            return self._statuses.pop(0)
        return self._statuses[0]

    async def query(self, prompt):
        self.queried_prompt = prompt

    async def _iter_messages(self):
        # `messages` may be a plain sequence or a zero-argument callable
        # returning an async generator. The callable form is what the #366
        # drain tests need: it lets a test block the stream, record what the
        # driver actually consumed, or relaunch a task mid-drain.
        if callable(self._messages):
            async for message in self._messages():
                yield message
            return
        for message in self._messages:
            yield message

    async def receive_response(self):
        async for message in self._iter_messages():
            yield message

    async def receive_messages(self):
        # The drivers converted for mctl-agents#366 read this one: it must not
        # stop at the first ResultMessage, or an async-launched sub-agent is
        # abandoned mid-flight.
        async for message in self._iter_messages():
            yield message


def fake_mcp_client_factory(*, statuses=(), messages=(), status_error=None):
    """Returns a ClaudeSDKClient-shaped factory: `Factory(options=...)`."""
    def _factory(*, options):
        return FakeMcpClient(
            options=options, statuses=statuses, messages=messages,
            status_error=status_error,
        )
    return _factory


# ---------------------------------------------------------------------------
# SDK lifecycle-message builders (mctl-agents#366).
#
# The drain tests in test_run_implementer_timeout.py, test_run_service_agent.py
# and test_run_issue_investigator.py all need the same three task messages.
# Built here so a future SDK field addition is one edit rather than one per
# driver — the same reason FakeMcpClient lives here rather than in each file.
# ---------------------------------------------------------------------------
def task_started_message(task_id="t1", *, task_type="local_agent", description="delegated work"):
    """A delegated sub-agent launching. `task_type` is what decides whether the
    ledger adopts it — `local_agent`/`local_workflow` are awaited, anything
    else (including None) is deliberately not."""
    from claude_agent_sdk import TaskStartedMessage

    return TaskStartedMessage(
        subtype="task_started", data={}, task_id=task_id,
        description=description, uuid="u", session_id="s", task_type=task_type,
    )


def task_updated_message(task_id="t1", status="completed"):
    """A status patch. The SDK documents that a terminal state can arrive this
    way with no accompanying notification, so drains must honour both."""
    from claude_agent_sdk import TaskUpdatedMessage

    return TaskUpdatedMessage(
        subtype="task_updated", data={}, task_id=task_id,
        patch={"status": status}, status=status,
    )


def task_notification_message(task_id="t1", status="completed", summary="done"):
    """The other terminal vocabulary: reports `stopped` where task_updated
    reports the raw `killed`."""
    from claude_agent_sdk import TaskNotificationMessage

    return TaskNotificationMessage(
        subtype="task_notification", data={}, task_id=task_id, status=status,
        output_file="/dev/null", summary=summary, uuid="u", session_id="s",
    )


def result_message(*, is_error=False, api_error_status=None, subtype="success"):
    """A result frame — which ends one TURN, not the RUN."""
    from claude_agent_sdk import ResultMessage

    return ResultMessage(
        subtype=subtype, duration_ms=1, duration_api_ms=0, is_error=is_error,
        num_turns=1, session_id="s", api_error_status=api_error_status,
    )


@pytest.fixture(autouse=True)
def _live_loop_default(monkeypatch):
    """Default: the issue has a live canonical DevLoop (mctl-agents#758), so
    unit tests never open a real Temporal connection."""
    from orchestrator import run_issue_directive_poller
    from orchestrator.directive_execution import LoopExecution

    execution = LoopExecution(
        work_item_id="wi_x", execution_id="we_y",
        workflow_id="dev-loop-mctlhq-mctl-web-9", run_id="run-1",
    )

    async def _resolve(issue_url):
        return execution

    monkeypatch.setattr(run_issue_directive_poller, "resolve_loop_execution", _resolve)
