"""Replay fixtures for the canonical `grant-freshness` approval park
(mctl-agents#1154).

`dev_loop_parked_ticks.json` is a canonical DevLoop parked at its approval
gate while several hourly freshness ticks fire, and then approved. It was
recorded on the code as it stood BEFORE the on-demand refresh landed, and is
never re-recorded: it is the evidence that the park's wake predicate and
timers are unchanged for a history that carries no refresh. No other fixture
is that shape: `dev_loop_parked.json` is a pre-`approval-watch` park with no
timer at all, so mutating the park's wake predicate leaves every older
fixture green.

Regenerating (only when the park's command shape is MEANT to change, and
never to turn a red run green):
`uv run python -m tests.test_dev_loop_refresh_replay [parked_ticks]`.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer

from orchestrator.temporal.workflows.dev_loop import DevLoopWorkflow, IssueRef
from tests.temporal_harness import Worker

HISTORY_DIR = Path(__file__).resolve().parent / "fixtures" / "histories"
PARKED_TICKS_HISTORY = HISTORY_DIR / "dev_loop_parked_ticks.json"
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


def _regenerate(names: list[str]) -> None:  # pragma: no cover — a maintenance entry point, not a test
    recorders = {"parked_ticks": (PARKED_TICKS_HISTORY, record_parked_ticks)}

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


if __name__ == "__main__":  # pragma: no cover
    import sys

    _regenerate(sys.argv[1:])
