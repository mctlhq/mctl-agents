"""The release-collection step of diagrams-refresh: unreadable is not "no release".

The step's script is run as written in the workflow, against a stub `gh`. A
private repository a token cannot see answers 404, the same as a repository
without a release, so the two must be told apart before a repository is
skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "diagrams-refresh.yml"

# mctl-docs answers only to the App token; FAIL_AT/FAIL_CODE break one call.
_STUB_GH = """#!/usr/bin/env bash
url="$2"
fail() { echo "gh: stub error (HTTP $1)" >&2; exit 1; }
case "$url" in *mctl-docs*) [ "$GH_TOKEN" = docs-token ] || fail 404 ;; esac
if [ -n "${FAIL_AT:-}" ] && [[ "$url" == *"$FAIL_AT"* ]]; then fail "$FAIL_CODE"; fi
case "$url" in
  */commits*) echo '[]' ;;
  */releases/latest) echo '{"tag_name":"1.1.0","published_at":"2026-01-02T00:00:00Z"}' ;;
  */releases\\?*) echo 1.0.0 ;;
  */compare/*) echo '["docs/a.md"]' ;;
  *) fail 500 ;;
esac
"""


def _collect(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["detect"]["steps"]
    script = next(s["run"] for s in steps if s.get("name", "").startswith("Collect the latest release"))
    gh = tmp_path / "gh"
    gh.write_text(_STUB_GH, encoding="utf-8")
    gh.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GH_TOKEN": "job-token",
            "DOCS_TOKEN": "docs-token",
            "WATCHED_REPOS": "mctl-api mctl-docs",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


pytestmark = pytest.mark.skipif(not shutil.which("jq"), reason="jq is required")


def _repos(tmp_path: Path) -> list[str]:
    return [e["repo"] for e in json.loads((tmp_path / "releases.json").read_text(encoding="utf-8"))]


def test_private_repository_is_read_with_its_own_token(tmp_path: Path) -> None:
    result = _collect(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _repos(tmp_path) == ["mctlhq/mctl-api", "mctlhq/mctl-docs"]


def test_releases_404_on_a_readable_repository_means_no_release(tmp_path: Path) -> None:
    result = _collect(tmp_path, FAIL_AT="mctl-docs/releases/latest", FAIL_CODE="404")
    assert result.returncode == 0, result.stderr
    assert _repos(tmp_path) == ["mctlhq/mctl-api"]


@pytest.mark.parametrize(
    ("call", "code"),
    [
        ("mctl-docs/commits", "404"),
        ("mctl-docs/releases/latest", "403"),
        ("mctl-docs/releases/latest", "500"),
        ("mctl-docs/releases?", "404"),
        ("mctl-docs/compare/", "404"),
    ],
)
def test_any_other_failed_read_fails_the_step(tmp_path: Path, call: str, code: str) -> None:
    assert _collect(tmp_path, FAIL_AT=call, FAIL_CODE=code).returncode != 0


def test_missing_docs_token_fails_the_step(tmp_path: Path) -> None:
    assert _collect(tmp_path, DOCS_TOKEN="").returncode != 0
