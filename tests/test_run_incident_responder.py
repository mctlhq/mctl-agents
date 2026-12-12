"""Unit tests for the incident responder's MCP-connectivity guard.

Regression coverage for the silent false-green bug (see
incident-responder-issue.md): the responder could run with zero
mcp__mctl__* tools, do nothing, and still have the workflow report
Succeeded. The fix has two parts, tested separately:

  1. `run_incident_responder()` switched from the one-shot `query()` to
     `ClaudeSDKClient` so it can call `get_mcp_status()` before dispatching
     the prompt, polling via `_wait_for_mctl_connected()` (not a single
     immediate read — alwaysLoad's blocking guarantee is tied to first-turn
     dispatch, not client construction, so a lone read can race a
     legitimately still-connecting server) and raising
     `McpNotConnectedError` if mctl MCP was configured but never settles on
     "connected".
  2. `run_all._safe_run_incident_responder()` must NOT swallow that
     specific exception the way it swallows transient SDK/budget errors —
     it has to `sys.exit(MCP_NOT_CONNECTED_EXIT_CODE)` so Argo's
     assert-attempt gate sees a real failure instead of a false green.

The responder's own agent logic (prompt building, incident processing) is
agent-driven (see agents/_incident-responder/CLAUDE.md) and not unit-tested
here.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from claude_agent_sdk import ClaudeSDKClient
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from orchestrator import mcp_guard, run_all
from orchestrator import run_incident_responder as rir
from orchestrator.mcp_guard import McpNotConnectedError
from orchestrator.options import build_incident_responder_options


class _FakeClient:
    def __init__(self, *, statuses, messages, status_error=None, options=None):
        # `statuses` is a list of {"mcpServers": [...]} dicts consumed in
        # order, one per get_mcp_status() call; the last entry repeats once
        # exhausted (so a "never connects" test can just supply one status
        # and let the poll loop hit it every tick until timeout).
        self._statuses = list(statuses)
        self._messages = messages
        self._status_error = status_error
        self.queried_prompt = None
        self.status_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get_mcp_status(self):
        self.status_calls += 1
        if self._status_error is not None:
            raise self._status_error
        if len(self._statuses) > 1:
            return self._statuses.pop(0)
        return self._statuses[0]

    async def query(self, prompt):
        self.queried_prompt = prompt

    async def receive_response(self):
        for message in self._messages:
            yield message


def _fake_client_factory(*, statuses, messages=(), status_error=None):
    def _factory(*, options):
        return _FakeClient(
            statuses=statuses, messages=messages, status_error=status_error,
            options=options,
        )
    return _factory


def _stub_build_options(monkeypatch, *, mcp_servers):
    """Bypass the real build_incident_responder_options() (which reads the
    real MCTL_TOKEN env var) with a stand-in exposing just the .mcp_servers
    attribute run_incident_responder() actually reads."""
    monkeypatch.setattr(
        rir, "build_incident_responder_options",
        lambda **kwargs: types.SimpleNamespace(mcp_servers=mcp_servers),
    )


def _shrink_poll_window(monkeypatch):
    """Tests that exercise the timeout path would otherwise take
    MCP_CONNECT_POLL_TIMEOUT_S (5s) each — shrink it so the suite stays fast.
    Lives in orchestrator.mcp_guard now (shared across all 5 modes), not rir."""
    monkeypatch.setattr(mcp_guard, "MCP_CONNECT_POLL_TIMEOUT_S", 0.05)
    monkeypatch.setattr(mcp_guard, "MCP_CONNECT_POLL_INTERVAL_S", 0.01)


# ---------------------------------------------------------------------------
# run_incident_responder — MCP status guard
# ---------------------------------------------------------------------------
def test_raises_when_mctl_never_connects(monkeypatch):
    _shrink_poll_window(monkeypatch)
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(
            statuses=[{"mcpServers": [{"name": "mctl", "status": "pending"}]}]
        ),
    )
    with pytest.raises(McpNotConnectedError):
        anyio.run(rir.run_incident_responder)


def test_raises_immediately_on_terminal_failure_status(monkeypatch):
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(
            statuses=[{"mcpServers": [
                {"name": "mctl", "status": "failed", "error": "handshake refused"}
            ]}]
        ),
    )
    with pytest.raises(McpNotConnectedError, match="handshake refused"):
        anyio.run(rir.run_incident_responder)


def test_raises_when_mctl_missing_from_status_list(monkeypatch):
    """The server never showing up in mcpServers at all is the same failure
    as an explicit non-connected status — must not be treated as fine."""
    _shrink_poll_window(monkeypatch)
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(statuses=[{"mcpServers": []}]),
    )
    with pytest.raises(McpNotConnectedError):
        anyio.run(rir.run_incident_responder)


def test_raises_when_status_check_itself_errors(monkeypatch):
    """get_mcp_status() failing outright (SDK control-request timeout,
    malformed response, ...) means zero real work happened too — it must
    surface as McpNotConnectedError, not fall through to run_all's generic
    swallow-everything branch and recreate the false-green bug."""
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(statuses=[], status_error=RuntimeError("control request timed out")),
    )
    with pytest.raises(McpNotConnectedError, match="control request timed out"):
        anyio.run(rir.run_incident_responder)


def test_raises_when_status_response_is_malformed(monkeypatch):
    """Codex P1 on the first version of this fix: response *parsing* (dict
    indexing), not just the get_mcp_status() await itself, has to be inside
    the try/except — a status payload missing 'mcpServers' would otherwise
    raise a raw KeyError that isn't McpNotConnectedError, falls through
    run_all's generic swallow, and recreates the false-green bug."""
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(statuses=[{"unexpected_shape": True}]),
    )
    with pytest.raises(McpNotConnectedError, match="KeyError"):
        anyio.run(rir.run_incident_responder)


def test_recovers_after_transient_pending_status(monkeypatch):
    """Regression for the race Codex and claude[bot] both flagged: a status
    read immediately after connect can legitimately observe 'pending' on a
    server that connects moments later. The poll loop must NOT treat that
    as a permanent failure — only a terminal status or a full timeout."""
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(statuses=[
            {"mcpServers": [{"name": "mctl", "status": "pending"}]},
            {"mcpServers": [{"name": "mctl", "status": "pending"}]},
            {"mcpServers": [{"name": "mctl", "status": "connected"}]},
        ]),
    )
    anyio.run(rir.run_incident_responder)  # must not raise


def test_does_not_raise_when_mctl_connected(monkeypatch):
    _stub_build_options(monkeypatch, mcp_servers={"mctl": {}})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        _fake_client_factory(
            statuses=[{"mcpServers": [{"name": "mctl", "status": "connected"}]}]
        ),
    )
    anyio.run(rir.run_incident_responder)  # must not raise


def test_skips_check_when_mcp_not_configured(monkeypatch):
    """MCTL_TOKEN unset is the documented degrade-gracefully / local-dev
    path (mctl_mcp_config's own docstring) — it must not be conflated with
    a real connectivity failure."""
    _stub_build_options(monkeypatch, mcp_servers={})
    monkeypatch.setattr(
        rir, "ClaudeSDKClient",
        # Would fail the check if it were evaluated — proves the guard is
        # actually skipped, not just coincidentally passing.
        _fake_client_factory(statuses=[{"mcpServers": []}]),
    )
    anyio.run(rir.run_incident_responder)  # must not raise


# ---------------------------------------------------------------------------
# run_all._safe_run_incident_responder — exit-code wiring
# ---------------------------------------------------------------------------
def test_safe_run_exits_nonzero_on_mcp_not_connected(monkeypatch):
    async def _raise():
        raise McpNotConnectedError("mctl MCP server status=pending")

    monkeypatch.setattr(run_all, "run_incident_responder", _raise)
    with pytest.raises(SystemExit) as exc_info:
        anyio.run(run_all._safe_run_incident_responder)
    assert exc_info.value.code == run_all.MCP_NOT_CONNECTED_EXIT_CODE


def test_safe_run_propagates_system_exit(monkeypatch):
    """A missing agent directory is the one place run_incident_responder raises
    SystemExit. It means the run can do no work at all, so it must fail the step
    rather than be swallowed into exit 0 — the same reason McpNotConnectedError
    exits non-zero above."""
    async def _raise():
        raise SystemExit("Incident responder agent dir not found: /nope")

    monkeypatch.setattr(run_all, "run_incident_responder", _raise)
    with pytest.raises(SystemExit):
        anyio.run(run_all._safe_run_incident_responder)


def test_safe_run_still_swallows_unrelated_exceptions(monkeypatch):
    """Existing behavior for transient SDK/budget/network failures must be
    unchanged — only McpNotConnectedError gets the non-zero exit."""
    async def _raise():
        raise RuntimeError("transient blip")

    monkeypatch.setattr(run_all, "run_incident_responder", _raise)
    anyio.run(run_all._safe_run_incident_responder)  # must not raise


def test_responder_has_no_shell():
    """The responder reads attacker-influenced text (alert summaries, service
    logs). With a shell attached, a successful prompt injection is remote code
    execution on the orchestrator; without one the worst case is a bad
    proposal. See mctlhq/mctl-agents#183."""
    opts = build_incident_responder_options(
        agent_dir=Path("/tmp/agent"),
        model="claude-sonnet-4-5",
        state_dir=Path("/tmp/state"),
    )

    assert "Bash" not in opts.allowed_tools
    assert "Read" in opts.allowed_tools
    assert "Write" in opts.tools


def test_responder_session_is_built_without_the_shell(monkeypatch):
    """Leaving Bash out of `allowed_tools` does not remove it: the CLI keeps it
    in the session and runs the commands its permission mode approves. Only the
    `--tools` list removes a tool, so pin the command the CLI actually gets, and
    that the mctl MCP tools are still permitted (mctlhq/mctl-gitops#1980)."""
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    cmd = _responder_command(Path("/tmp/state"))

    assert cmd[cmd.index("--tools") + 1] == "Read,Write,Glob"
    assert "mcp__mctl__*" in cmd[cmd.index("--allowedTools") + 1].split(",")


def _responder_command(state_dir):
    # cli_path only skips the binary lookup; no process is started.
    opts = build_incident_responder_options(
        agent_dir=Path("/tmp/agent"),
        model="claude-sonnet-4-5",
        state_dir=state_dir,
    )
    transport = SubprocessCLITransport(prompt="x", options=dataclasses.replace(opts, cli_path="claude"))
    # SDK 0.2.190 sends `--flag=value` as one argument, earlier ones sent two.
    # Split it, so that a check for a missing flag cannot pass on the format.
    split = []
    for arg in transport._build_command():
        split.extend(arg.split("=", 1) if arg.startswith("--") else [arg])
    return split


def test_responder_can_write_only_its_state_dir(monkeypatch):
    """Without the shell, Write is the only way to the proposals. acceptEdits
    approves a write inside the working directories, so state_dir is added and
    nothing wider is. Write itself is not pre-approved: in --allowedTools it is
    granted for every path, /app and the rest of the gitops checkout included,
    and --add-dir then limits nothing (mctlhq/mctl-gitops#1980)."""
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    cmd = _responder_command(Path("/workdir/mctl-gitops/platform-gitops/agents-state"))
    added = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--add-dir"]
    assert added == ["/workdir/mctl-gitops/platform-gitops/agents-state"]
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert cmd[cmd.index("--allowedTools") + 1].split(",") == ["Read", "Glob", "mcp__mctl__*"]


def test_responder_project_settings_grant_nothing():
    """`setting_sources=["project"]` reads settings from cwd. One that allows
    Write there would approve every path, so none may ship with the agent."""
    agent_dir = Path(__file__).parents[1] / "agents/_incident-responder"
    assert [p.name for p in agent_dir.iterdir()] == ["CLAUDE.md"]


def _scripted_messages_api(calls, results):
    """A loopback Messages API: each turn asks for the next Write in `calls`."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
            done = 0
            for message in body.get("messages", []):
                for part in message["content"] if isinstance(message["content"], list) else []:
                    if part.get("type") == "tool_result":
                        results[part["tool_use_id"]] = bool(part.get("is_error"))
                        done += 1
            if body.get("tools") and done < len(calls):
                block = {"type": "tool_use", "id": f"toolu_{done}", "name": "Write", "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(calls[done])}
                stop = "tool_use"
            else:
                block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "done"}, "end_turn"
            usage = {"input_tokens": 1, "output_tokens": 1}
            message = {
                "id": f"msg_{done}", "type": "message", "role": "assistant", "model": body.get("model", ""),
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage,
            }
            events = [
                {"type": "message_start", "message": message},
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": usage},
                {"type": "message_stop"},
            ]
            data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_real_cli_confines_writes_to_the_working_directories(monkeypatch, tmp_path):
    """The other tests read the options; this one asks the bundled CLI itself,
    with the agent's project settings loaded and no network beyond loopback.

    A write next to the orchestrator would run as code in the pod that holds
    the mctl-api credential. Neither may the session write settings that would
    grant it more."""
    state_dir = tmp_path / "checkout/platform-gitops/agents-state"
    agent_dir = tmp_path / "app/agents/_incident-responder"
    (tmp_path / "app/orchestrator").mkdir(parents=True)
    (tmp_path / "home").mkdir()
    state_dir.mkdir(parents=True)
    shutil.copytree(Path(__file__).parents[1] / "agents/_incident-responder", agent_dir)
    allowed = state_dir / "mctl-api/proposals/incident-1/requirements.md"
    denied = [
        tmp_path / "app/orchestrator/late_import.py",
        state_dir.parent / "services.yaml",
        agent_dir / ".claude/settings.json",
        agent_dir / "CLAUDE.md",
        agent_dir / "notes.md",
    ]
    instructions = (agent_dir / "CLAUDE.md").read_text()
    results: dict[str, bool] = {}
    calls = [{"file_path": str(p), "content": "x\n"} for p in [allowed, *denied]]
    server = _scripted_messages_api(calls, results)
    try:
        # Nothing from the host may route the session elsewhere: no provider
        # switch, no other endpoint or credential, no token.
        for name in list(os.environ):
            if name.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_", "VERTEX_", "CLOUD_ML_")):
                monkeypatch.delenv(name)
        monkeypatch.delenv("MCTL_TOKEN", raising=False)
        monkeypatch.delenv("INCIDENT_STATE_DIR", raising=False)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "stub-not-a-key")
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home/.claude"))
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        options = build_incident_responder_options(agent_dir, "claude-sonnet-5-5", state_dir)

        async def run():
            with anyio.fail_after(90):
                async with ClaudeSDKClient(options=options) as client:
                    await client.query("write the files")
                    async for _ in client.receive_response():
                        pass

        anyio.run(run)
    finally:
        server.shutdown()
        server.server_close()

    # Every call must have been answered: a missing answer is not a refusal.
    assert results == {f"toolu_{i}": i > 0 for i in range(len(calls))}
    assert allowed.read_text() == "x\n"
    assert (agent_dir / "CLAUDE.md").read_text() == instructions
    assert not [p for p in denied if p.exists() and p.name != "CLAUDE.md"]


def test_an_inherited_state_dir_is_not_kept_without_one(monkeypatch, tmp_path):
    monkeypatch.setenv("INCIDENT_STATE_DIR", "/somewhere/else")
    options = build_incident_responder_options(agent_dir=tmp_path, model="m", state_dir=None)
    # What the CLI child gets, merged as the SDK merges it: `env` over the
    # inherited environment, so a key missing from `env` would survive.
    child_env = {**os.environ, **options.env}
    assert child_env["INCIDENT_STATE_DIR"] == ""
    assert options.add_dirs == []
    with_dir = build_incident_responder_options(agent_dir=tmp_path, model="m", state_dir=tmp_path / "s")
    assert with_dir.env["INCIDENT_STATE_DIR"] == str(tmp_path / "s")


def test_responder_without_a_state_dir_adds_no_directory(monkeypatch):
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    assert "--add-dir" not in _responder_command(None)


def test_prompt_supplies_what_the_shell_used_to():
    """Removing Bash only works if the two things it was used for arrive some
    other way: the current time, and a slug that needs no hashing."""
    prompt = rir._build_prompt(Path("/tmp/state"), 30)

    # A concrete timestamp, not an instruction to go and compute one.
    assert "python3 -c" not in prompt
    assert "Use Bash" not in prompt
    assert re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", prompt), prompt[:400]

    # Slug from the tail of the ID, since argo-* IDs share a long common prefix.
    assert "LAST 8 alphanumeric" in prompt
    assert "SHA-1" not in prompt


