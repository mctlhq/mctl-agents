"""The publisher's publication record, promotion reason and token redaction,
and the release workflow wiring around them (mctlhq/mctl-agents#1150, slice 1).

mctl-api is faked at `_request`; no network, no real registry.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "publish_agent_release_record", _REPO_ROOT / "tools" / "publish_agent_release.py"
)
assert _spec and _spec.loader
pub = importlib.util.module_from_spec(_spec)
sys.modules["publish_agent_release_record"] = pub
_spec.loader.exec_module(pub)

_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_TAG = "9.9.9"
_SHA = "ab" * 20
_MANIFEST = b"apiVersion: v1\nmetadata: {name: x, owner: o}\nspec: {prompt: {sources: []}}\n"
_TOKEN = "s3cr3t-publisher-token"


class _Registry:
    def __init__(self, version_status: dict[str, int] | None = None, release_status: int = 201):
        self.version_status = version_status or {}
        self.release_status = release_status
        self.calls: list[tuple[str, str, dict | None]] = []
        self.body = "{}"

    def __call__(self, method: str, path: str, payload: dict | None = None) -> tuple[int, str]:
        self.calls.append((method, path, payload))
        agent = path.split("/")[4] if path.count("/") >= 4 else ""
        if path.endswith("/versions"):
            return self.version_status.get(agent, 201), self.body
        return self.release_status, self.body


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_ACTOR", "GITHUB_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MCTL_TOKEN", _TOKEN)
    receipt = tmp_path / "receipt.json"
    monkeypatch.setenv(pub.RECEIPT_ENV, str(receipt))
    monkeypatch.setattr(pub, "_git", lambda *a: _SHA)
    monkeypatch.setattr(pub, "_read_at_tag", lambda tag, rel: _MANIFEST)
    monkeypatch.setattr(pub, "prompt_hash", lambda *a: "sha256:" + "c" * 64)
    verdicts: dict[str, Any] = {}

    def evaluate(agent, raw, transport=None):
        return verdicts.get(agent) or pub.check_binding_hash.PromotionVerdict(
            agent, pub.check_binding_hash.VERDICT_MATCH, "pinned hash matches"
        )

    monkeypatch.setattr(pub.check_binding_hash, "evaluate_promotion", evaluate)
    monkeypatch.setattr(
        pub,
        "_tree_paths",
        lambda tag: [
            "agents/_manifests/alpha/agent.yaml",
            "agents/_manifests/beta/agent.yaml",
        ],
    )
    stub_yaml = type("Y", (), {"safe_load": staticmethod(lambda raw: {"metadata": {"owner": "o"}})})
    monkeypatch.setattr(pub, "yaml", stub_yaml)
    return receipt, verdicts, monkeypatch


def _main(monkeypatch, registry, *argv: str) -> int:
    monkeypatch.setattr(pub, "_request", registry)
    monkeypatch.setattr(sys, "argv", ["publish_agent_release.py", _TAG, *argv])
    return pub.main()


def test_a_full_successful_run_writes_the_record(env, capsys):
    receipt, _, mp = env
    mp.setenv("GITHUB_ACTOR", "octocat")
    mp.setenv("GITHUB_RUN_ID", "42")
    mp.setenv("GITHUB_REPOSITORY", "mctlhq/mctl-agents")
    mp.setenv("GITHUB_SERVER_URL", "https://github.com")
    assert _main(mp, _Registry()) == 0
    record = json.loads(receipt.read_text())
    assert record["schema"] == pub.RECEIPT_SCHEMA
    assert record["tag"] == _TAG
    assert record["git_sha"] == _SHA
    assert record["environment"] == "production"
    assert record["actor"] == "octocat"
    assert record["run_url"] == "https://github.com/mctlhq/mctl-agents/actions/runs/42"
    assert record["resolve_verified"] is False
    assert record["agents"] == {
        a: {"state": "promoted", "row": "created", "prompt_hash": "sha256:" + "c" * 64}
        for a in ("alpha", "beta")
    }


@pytest.mark.parametrize("argv", [["--dry-run"], ["--agent", "alpha"]])
def test_no_record_for_a_dry_run_or_an_agent_filter(env, argv):
    receipt, _, mp = env
    assert _main(mp, _Registry(), *argv) == 0
    assert not receipt.exists()


def test_no_record_when_the_variable_is_unset(env):
    receipt, _, mp = env
    mp.delenv(pub.RECEIPT_ENV)
    assert _main(mp, _Registry()) == 0
    assert not receipt.exists()


def test_no_record_when_a_bound_agent_fails(env):
    receipt, _, mp = env
    assert _main(mp, _Registry({"beta": 500})) == 1
    assert not receipt.exists()


def test_no_record_when_a_bound_agent_is_refused(env):
    receipt, verdicts, mp = env
    verdicts["beta"] = pub.check_binding_hash.PromotionVerdict(
        "beta", pub.check_binding_hash.VERDICT_MISMATCH, "stale"
    )
    assert _main(mp, _Registry()) == 1
    assert not receipt.exists()


def test_an_unwritable_record_keeps_exit_zero_and_warns(env, capsys):
    receipt, _, mp = env
    mp.setenv(pub.RECEIPT_ENV, str(receipt.parent / "missing-dir" / "r.json"))
    assert _main(mp, _Registry()) == 0
    assert "could not write the publication record" in capsys.readouterr().err


def test_a_409_is_recorded_unverified_and_still_promotes(env, capsys, tmp_path):
    receipt, _, mp = env
    summary = tmp_path / "summary.md"
    mp.setenv("GITHUB_STEP_SUMMARY", str(summary))
    registry = _Registry({"alpha": 409})
    assert _main(mp, registry) == 0
    record = json.loads(receipt.read_text())
    assert record["agents"]["alpha"]["row"] == "preexisting_unverified"
    assert record["agents"]["beta"]["row"] == "created"
    assert [c for c in registry.calls if c[1].endswith("/agents/alpha/releases")]
    assert "existing row not compared" in capsys.readouterr().out
    text = summary.read_text()
    assert "not compared" in text


def test_the_summary_says_resolve_and_running_images_are_not_verified(env, tmp_path):
    _, _, mp = env
    summary = tmp_path / "summary.md"
    mp.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert _main(mp, _Registry()) == 0
    text = summary.read_text()
    assert "effective resolve" in text and "image any run actually executes" in text


def test_an_unbound_refusal_is_recorded_refused_unbound_and_a_409_is_unverified(env):
    receipt, verdicts, mp = env
    mp.setattr(pub, "UNBOUND_AGENTS", frozenset({"beta"}))
    verdicts["beta"] = pub.check_binding_hash.PromotionVerdict(
        "beta", pub.check_binding_hash.VERDICT_MISSING, "no binding"
    )
    assert _main(mp, _Registry({"beta": 409})) == 0
    agents = json.loads(receipt.read_text())["agents"]
    assert agents["beta"]["state"] == "refused_unbound"
    assert agents["beta"]["row"] == "preexisting_unverified"
    assert agents["alpha"]["state"] == "promoted"


def test_the_promotion_reason_names_tag_sha_actor_and_run(env):
    _, _, mp = env
    mp.setenv("GITHUB_ACTOR", "octocat")
    mp.setenv("GITHUB_RUN_ID", "42")
    mp.setenv("GITHUB_REPOSITORY", "mctlhq/mctl-agents")
    mp.setenv("GITHUB_SERVER_URL", "https://github.com")
    registry = _Registry()
    assert _main(mp, registry) == 0
    reason = next(p for _, path, p in registry.calls if path.endswith("/releases"))["reason"]
    for needle in (_TAG, _SHA, "octocat", "https://github.com/mctlhq/mctl-agents/actions/runs/42"):
        assert needle in reason


def test_missing_environment_values_read_unknown(env):
    _, _, mp = env
    for name in ("GITHUB_REPOSITORY", "GITHUB_SERVER_URL"):
        mp.delenv(name, raising=False)
    registry = _Registry()
    assert _main(mp, registry) == 0
    reason = next(p for _, path, p in registry.calls if path.endswith("/releases"))["reason"]
    assert "actor=unknown" in reason and "run=unknown" in reason


def test_a_token_echoed_by_the_server_or_an_exception_is_never_printed(env, capsys, tmp_path):
    receipt, _, mp = env
    summary = tmp_path / "summary.md"
    mp.setenv("GITHUB_STEP_SUMMARY", str(summary))
    mp.setenv("GITHUB_ACTIONS", "true")
    registry = _Registry({"alpha": 500, "beta": 500})
    registry.body = f"bad Authorization: Bearer {_TOKEN} and {_TOKEN}"
    assert _main(mp, registry) == 1
    out = capsys.readouterr()

    def boom(*a, **k):
        raise RuntimeError(f"transport said Bearer abc.def-123 {_TOKEN}")

    mp.setattr(pub, "_request", boom)
    mp.setattr(sys, "argv", ["publish_agent_release.py", _TAG])
    assert pub.main() == 1
    out2 = capsys.readouterr()
    for blob in (out.out, out.err, out2.out, out2.err, summary.read_text()):
        assert _TOKEN not in blob
        assert "abc.def-123" not in blob
    assert not receipt.exists()


def test_redact_removes_bearer_values():
    assert "xyz" not in pub._redact("Authorization: bearer xyz")


# ---------------------------------------------------------------------------
# Release workflow wiring
# ---------------------------------------------------------------------------
def _release_steps() -> list[dict[str, Any]]:
    doc = yaml.safe_load((_WORKFLOWS / "release-please.yml").read_text())
    return doc["jobs"]["release-please"]["steps"]


def _step(name: str) -> dict[str, Any]:
    (step,) = [s for s in _release_steps() if s.get("name") == name]
    return step


def _fake_bin(tmp_path: Path, scripts: dict[str, str]) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in scripts.items():
        path = bin_dir / name
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _run_step(step: dict[str, Any], tmp_path: Path, bin_dir: Path, extra_env: dict[str, str]):
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GITHUB_REPOSITORY": "mctlhq/mctl-agents",
        **extra_env,
    }
    return subprocess.run(
        ["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False, cwd=tmp_path
    )


def test_the_upload_step_uploads_the_record_when_it_exists(tmp_path):
    log = tmp_path / "gh.log"
    bin_dir = _fake_bin(tmp_path, {"gh": f'echo "$@" >> {log}\n'})
    record = tmp_path / "agent-registry-receipt.json"
    record.write_text("{}")
    result = _run_step(
        _step("Upload the agent registry publication record"),
        tmp_path,
        bin_dir,
        {"TAG": "1.2.3", "REGISTRY_RECEIPT_PATH": str(record)},
    )
    assert result.returncode == 0
    assert "release upload 1.2.3 " + str(record) in log.read_text()


def test_the_upload_step_warns_without_failing_when_there_is_no_record(tmp_path):
    log = tmp_path / "gh.log"
    bin_dir = _fake_bin(tmp_path, {"gh": f'echo "$@" >> {log}\n'})
    result = _run_step(
        _step("Upload the agent registry publication record"),
        tmp_path,
        bin_dir,
        {"TAG": "1.2.3", "REGISTRY_RECEIPT_PATH": str(tmp_path / "absent.json")},
    )
    assert result.returncode == 0
    assert "::warning::" in result.stdout
    assert not log.exists()


def test_the_upload_step_is_wired_right_after_the_refresh_step():
    steps = _release_steps()
    names = [s.get("name") for s in steps]
    refresh = _step("Refresh agent registry")
    upload = _step("Upload the agent registry publication record")
    assert names.index(upload["name"]) == names.index(refresh["name"]) + 1
    gate = "${{ steps.release.outputs.release_created == 'true' }}"
    assert refresh["if"] == gate and upload["if"] == gate
    assert upload["continue-on-error"] is True
    path = refresh["env"]["REGISTRY_RECEIPT_PATH"]
    assert path == upload["env"]["REGISTRY_RECEIPT_PATH"]
    assert path.endswith("/agent-registry-receipt.json")
    # The tool is passed no new flag: an older tool must still run.
    assert 'publish_agent_release.py "$TAG"' in refresh["run"]
    assert "--receipt" not in refresh["run"]


def test_the_refresh_step_masks_every_secret_it_obtains(tmp_path):
    bin_dir = _fake_bin(
        tmp_path,
        {
            "curl": (
                'case "$*" in\n'
                '  *audience*) echo \'{"value":"JWT-SECRET"}\' ;;\n'
                '  *jwt/login*) echo \'{"auth":{"client_token":"VAULT-SECRET"}}\' ;;\n'
                '  *) echo \'{"data":{"data":{"token":"PUB-SECRET"}}}\' ;;\n'
                "esac\n"
            ),
            "uv": "exit 0\n",
        },
    )
    result = _run_step(
        _step("Refresh agent registry"),
        tmp_path,
        bin_dir,
        {
            "TAG": "1.2.3",
            "VAULT_ADDR": "https://vault.invalid",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "t",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.invalid/?x=1",
        },
    )
    assert result.returncode == 0, result.stderr
    for secret in ("JWT-SECRET", "VAULT-SECRET", "PUB-SECRET"):
        assert f"::add-mask::{secret}" in result.stdout
    assert result.stdout.index("::add-mask::JWT-SECRET") < result.stdout.index("::add-mask::VAULT-SECRET")
