"""Replay fixtures for the canonical `grant-freshness` approval park
(mctl-agents#1154).

`dev_loop_parked_ticks.json` is a canonical DevLoop parked at its approval
gate while several hourly freshness ticks fire, and then approved. It was
recorded on the code as it stood BEFORE the on-demand refresh landed, and is
never re-recorded: it is the evidence that the park's wake predicate and
timers are unchanged for a history that carries no refresh. No older fixture
is that shape: `dev_loop_parked.json` is a pre-`approval-watch` park with no
timer at all, so it stays green when the park's wake predicate is mutated.

`dev_loop_refresh.json` is recorded after it, from `record_parked_refresh()`.

Regenerating (only when the park's command shape is MEANT to change, and
never to turn a red run green):
`uv run python -m tests.test_dev_loop_refresh_replay [refresh]`. The parked_ticks fixture predates the refresh,
and today's code cannot record it again: re-recording it is wrong.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

from orchestrator.temporal.workflows.dev_loop import DevLoopWorkflow, IssueRef, RefreshRequest
from tests.temporal_harness import Worker

HISTORY_DIR = Path(__file__).resolve().parent / "fixtures" / "histories"
PARKED_TICKS_HISTORY = HISTORY_DIR / "dev_loop_parked_ticks.json"
#: Recorded AFTER the refresh landed: one `unchanged` refresh, one `superseded`
#: refresh, then the decision on the fresh grant.
REFRESH_HISTORY = HISTORY_DIR / "dev_loop_refresh.json"
URL = "https://github.com/mctlhq/mctl-telegram/issues/1154"
TICK_HOURS = 3

pytestmark = pytest.mark.anyio


def _count(history: dict[str, Any], event_type: str) -> int:
    return sum(1 for e in history["events"] if e["eventType"] == event_type)


async def record_parked_ticks(env: WorkflowEnvironment) -> dict[str, Any]:
    """A canonical loop that parks, lets `TICK_HOURS` hourly freshness ticks
    fire with an unchanged digest, and is then approved, as a history dict."""
    from tests.test_dev_loop_workflow import TASK_QUEUE, _fake_activities

    requests: list[Any] = []
    digest = {"current": "sha256:v1"}
    activities, _calls, investigate_ran, _ops = _fake_activities(
        released=True, approval_requests=requests, digest_state=digest
    )
    async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
        handle = await env.client.start_workflow(
            DevLoopWorkflow.run,
            IssueRef(issue_url=URL),
            id=f"replay-parked-ticks-{uuid.uuid4()}",
            task_queue=TASK_QUEUE,
        )
        with anyio.fail_after(30):
            await investigate_ran.wait()
            while not requests:  # noqa: ASYNC110 - polling a test fake
                await anyio.sleep(0.05)
        await env.sleep(timedelta(hours=TICK_HOURS, minutes=1))
        await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test"})
        await handle.result()
        history = await handle.fetch_history()
    return history.to_json_dict()


async def record_parked_refresh(env: WorkflowEnvironment) -> dict[str, Any]:
    """A parked canonical loop that gets one `unchanged` refresh, one
    `superseded` refresh (the proposal was rewritten) and then the approval of
    the fresh grant, as a history dict."""
    from tests.test_dev_loop_workflow import TASK_QUEUE, _fake_activities

    requests: list[Any] = []
    digest = {"current": "sha256:v1"}
    activities, _calls, investigate_ran, _ops = _fake_activities(
        released=True, approval_requests=requests, digest_state=digest
    )
    async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[DevLoopWorkflow], activities=activities):
        handle = await env.client.start_workflow(
            DevLoopWorkflow.run,
            IssueRef(issue_url=URL),
            id=f"replay-parked-refresh-{uuid.uuid4()}",
            task_queue=TASK_QUEUE,
        )
        with anyio.fail_after(30):
            await investigate_ran.wait()
            while not requests:  # noqa: ASYNC110 - polling a test fake
                await anyio.sleep(0.05)
        await env.sleep(timedelta(minutes=1))
        first = await handle.execute_update(
            DevLoopWorkflow.refresh_approval, RefreshRequest(requested_by="op", reason="check"), id="refresh-1"
        )
        assert first.outcome == "unchanged"
        digest["current"] = "sha256:v2"
        await env.sleep(timedelta(minutes=6))
        second = await handle.execute_update(
            DevLoopWorkflow.refresh_approval, RefreshRequest(requested_by="op", reason="amended"), id="refresh-2"
        )
        assert second.outcome == "superseded" and second.new_ref == "aar_test_a1"
        await handle.signal(DevLoopWorkflow.approve, {"approval_ref": "aar_test_a1"})
        await handle.result()
        history = await handle.fetch_history()
    return history.to_json_dict()


def _regenerate(names: list[str]) -> None:  # pragma: no cover — a maintenance entry point, not a test
    recorders = {
        "parked_ticks": (PARKED_TICKS_HISTORY, record_parked_ticks),
        "refresh": (REFRESH_HISTORY, record_parked_refresh),
    }

    async def main() -> None:
        for name in names or list(recorders):
            target, recorder = recorders[name]
            async with await WorkflowEnvironment.start_time_skipping() as env:
                history = await recorder(env)
            target.write_text(json.dumps(history, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"wrote {target}")

    asyncio.run(main())


async def test_the_parked_ticks_history_replays_against_current_definitions():
    """A canonical park whose hourly ticks fired must replay. This is the
    fixture that detects a change to the park's wake predicate or timers."""
    history = WorkflowHistory.from_json("replay-parked-ticks", PARKED_TICKS_HISTORY.read_text(encoding="utf-8"))
    await Replayer(workflows=[DevLoopWorkflow]).replay_workflow(history)


def test_the_parked_ticks_history_is_a_freshness_park_with_fired_ticks():
    """What the fixture must contain to be worth replaying: the
    `grant-freshness` marker, several fired timers and a freshness check per
    tick. Without them it covers nothing new."""
    from tests.test_workflow_replay import _patch_ids

    history = json.loads(PARKED_TICKS_HISTORY.read_text(encoding="utf-8"))
    assert "grant-freshness" in _patch_ids(history["events"])
    assert _count(history, "EVENT_TYPE_TIMER_FIRED") >= TICK_HOURS
    checks = [
        e
        for e in history["events"]
        if e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED"
        and e["activityTaskScheduledEventAttributes"]["activityType"]["name"] == "check_grant_freshness"
    ]
    assert len(checks) >= TICK_HOURS


def test_the_parked_ticks_history_predates_the_refresh_marker():
    from tests.test_workflow_replay import _patch_ids

    history = json.loads(PARKED_TICKS_HISTORY.read_text(encoding="utf-8"))
    assert "grant-refresh-on-demand" not in _patch_ids(history["events"]), (
        "dev_loop_parked_ticks.json records the refresh marker, so it was re-recorded after the "
        "refresh landed and no longer proves old histories replay. Restore it from git."
    )


async def test_the_refresh_history_replays_against_current_definitions():
    history = WorkflowHistory.from_json("replay-refresh", REFRESH_HISTORY.read_text(encoding="utf-8"))
    await Replayer(workflows=[DevLoopWorkflow]).replay_workflow(history)


async def test_replaying_a_refresh_logs_nothing_again(caplog):
    """The `GRANT_REFRESH` lines are written once, by the run that resolved the
    refresh, not by every worker that replays it."""
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    history = WorkflowHistory.from_json("replay-refresh-logs", REFRESH_HISTORY.read_text(encoding="utf-8"))
    await Replayer(workflows=[DevLoopWorkflow]).replay_workflow(history)
    assert not [r.getMessage() for r in caplog.records if r.getMessage().startswith("GRANT_REFRESH")]


async def test_a_history_with_a_refresh_replays_with_the_switch_off(monkeypatch):
    """The switch is read only by the validator, which does not run on replay:
    a worker that refuses new refreshes still replays one that accepted."""
    monkeypatch.setenv("DEVLOOP_REFRESH_ENABLED", "false")
    history = WorkflowHistory.from_json("replay-refresh-off", REFRESH_HISTORY.read_text(encoding="utf-8"))
    await Replayer(workflows=[DevLoopWorkflow]).replay_workflow(history)


def test_the_refresh_marker_precedes_the_first_refresh_driven_check():
    """The marker sits before the first command the refresh branch adds: the
    freshness check that a refresh (not an hourly tick) caused."""
    from tests.test_workflow_replay import _patch_ids

    events = json.loads(REFRESH_HISTORY.read_text(encoding="utf-8"))["events"]
    kinds = [e["eventType"] for e in events]
    marker = next(
        i
        for i, e in enumerate(events)
        if e["eventType"] == "EVENT_TYPE_MARKER_RECORDED" and _patch_ids([e]) == {"grant-refresh-on-demand"}
    )
    accepted = [i for i, k in enumerate(kinds) if k == "EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED"]
    assert len(accepted) == 2
    first_check_after_accept = next(
        i
        for i, e in enumerate(events)
        if i > accepted[0]
        and e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED"
        and e["activityTaskScheduledEventAttributes"]["activityType"]["name"] == "check_grant_freshness"
    )
    assert marker < first_check_after_accept
    # Recorded once, by the first accepted refresh only.
    markers = [e for e in events if e["eventType"] == "EVENT_TYPE_MARKER_RECORDED"]
    assert sum(1 for e in markers if "grant-refresh-on-demand" in _patch_ids([e])) == 1


async def test_forcing_the_refresh_wake_term_true_turns_the_parked_ticks_fixture_red(monkeypatch):
    """Negative check: `dev_loop_parked.json` cannot detect a change to the
    park's wake predicate, `dev_loop_parked_ticks.json` can."""
    from temporalio.worker import Replayer as _Replayer

    real = DevLoopWorkflow._refresh_accepted

    def forced_once(self: DevLoopWorkflow) -> bool:
        # True at the park's first wake test only: the term wakes the park
        # that the recording left asleep on its hourly timer.
        if not getattr(self, "_forced", False):
            self._forced = True
            return True
        return real(self)

    monkeypatch.setattr(DevLoopWorkflow, "_refresh_accepted", forced_once)
    history = WorkflowHistory.from_json("replay-mutated", PARKED_TICKS_HISTORY.read_text(encoding="utf-8"))
    replayer = _Replayer(workflows=[DevLoopWorkflow], workflow_runner=UnsandboxedWorkflowRunner())
    with pytest.raises(Exception, match=r"(?i)nondetermin|TMPRL1100"):
        await replayer.replay_workflow(history)


if __name__ == "__main__":  # pragma: no cover
    import sys

    _regenerate(sys.argv[1:])
