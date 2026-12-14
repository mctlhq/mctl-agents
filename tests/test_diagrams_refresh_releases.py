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
# Like `gh api`, it applies --jq to each page and reads past the first page
# only with --paginate. A file in STUB_DIR replaces a default body.
_STUB_GH = """#!/usr/bin/env bash
url="$2"
shift 2
paginate= filter=
while [ $# -gt 0 ]; do
  case "$1" in
    --paginate) paginate=1 ;;
    --jq) filter="$2"; shift ;;
  esac
  shift
done
echo "$url" >> "$STUB_DIR/urls"
fail() { echo "gh: stub error (HTTP $1)" >&2; exit 1; }
case "$url" in *mctl-docs*) [ "$GH_TOKEN" = docs-token ] || fail 404 ;; esac
if [ -n "${FAIL_AT:-}" ] && [[ "$url" == *"$FAIL_AT"* ]]; then fail "$FAIL_CODE"; fi
emit() { if [ -n "$filter" ]; then jq -r "$filter" <<< "$1"; else printf '%s\\n' "$1"; fi; }
serve() {  # name, default first page
  if [ -f "$STUB_DIR/$1.1" ]; then emit "$(cat "$STUB_DIR/$1.1")"; else emit "$2"; fi
  n=2
  while [ -n "$paginate" ] && [ -f "$STUB_DIR/$1.$n" ]; do
    emit "$(cat "$STUB_DIR/$1.$n")"; n=$((n + 1))
  done
}
case "$url" in
  */commits*) emit '[]' ;;
  */releases/latest) serve latest '{"tag_name":"1.1.0","published_at":"2026-01-02T00:00:00Z"}' ;;
  */releases\\?*) serve releases '[
    {"tag_name":"1.1.0","published_at":"2026-01-02T00:00:00Z","draft":false,"prerelease":false},
    {"tag_name":"1.0.0","published_at":"2026-01-01T00:00:00Z","draft":false,"prerelease":false}]' ;;
  */compare/*) serve compare '{"files":[{"filename":"docs/a.md"}]}' ;;
  *) fail 500 ;;
esac
"""


def _release(tag: str, day: int, **flags: bool) -> dict[str, object]:
    return {
        "tag_name": tag,
        "published_at": f"2026-01-{day:02d}T00:00:00Z",
        "draft": False,
        "prerelease": False,
        **flags,
    }


def _page(tmp_path: Path, name: str, body: object) -> None:
    (tmp_path / name).write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")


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
            "STUB_DIR": str(tmp_path),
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


def _docs_entry(tmp_path: Path) -> dict[str, object]:
    result = _collect(tmp_path, WATCHED_REPOS="mctl-docs")
    assert result.returncode == 0, result.stderr
    (entry,) = json.loads((tmp_path / "releases.json").read_text(encoding="utf-8"))
    return entry


def _urls(tmp_path: Path, part: str) -> list[str]:
    return [u for u in (tmp_path / "urls").read_text(encoding="utf-8").splitlines() if part in u]


def test_previous_release_skips_newer_prereleases_and_drafts(tmp_path: Path) -> None:
    _page(
        tmp_path,
        "releases.1",
        [
            _release("2.0.0-rc1", 3, prerelease=True),
            _release("1.1.0", 2),
            _release("1.1.0-rc1", 1, prerelease=True),
            {**_release("1.0.9", 1, draft=True), "published_at": None},
        ],
    )
    _page(tmp_path, "releases.2", [_release("1.0.0", 1)])
    assert _docs_entry(tmp_path)["previous_tag"] == "1.0.0"


def test_first_release_has_no_previous_one(tmp_path: Path) -> None:
    _page(tmp_path, "releases.1", [_release("1.1.0", 2)])
    entry = _docs_entry(tmp_path)
    assert (entry["previous_tag"], entry["changed_paths"], entry["paths_incomplete"]) == ("", [], False)
    assert _urls(tmp_path, "/compare/") == []


@pytest.mark.parametrize("body", [[], [_release("1.0.0", 1)], ""])
def test_release_list_without_the_latest_release_fails_the_step(tmp_path: Path, body: object) -> None:
    _page(tmp_path, "releases.1", body)
    assert _collect(tmp_path).returncode != 0


def test_empty_latest_release_body_fails_the_step(tmp_path: Path) -> None:
    _page(tmp_path, "latest.1", "")
    assert _collect(tmp_path).returncode != 0


def test_compare_of_many_commits_reads_files_from_the_first_page(tmp_path: Path) -> None:
    _page(tmp_path, "compare.1", {"files": [{"filename": "docs/a.md"}]})
    _page(tmp_path, "compare.2", {"commits": []})
    entry = _docs_entry(tmp_path)
    assert (entry["changed_paths"], entry["paths_incomplete"]) == (["docs/a.md"], False)


@pytest.mark.parametrize("body", ["", {}, {"files": None}])
def test_compare_without_a_file_list_fails_the_step(tmp_path: Path, body: object) -> None:
    _page(tmp_path, "compare.1", body)
    assert _collect(tmp_path).returncode != 0


@pytest.mark.parametrize(
    "names",
    [
        [f"f{i}" for i in range(201)],
        [f"f{i}" for i in range(300)],
        ["docs/a.md", "bad name"],
    ],
)
def test_left_out_paths_are_flagged(tmp_path: Path, names: list[str]) -> None:
    _page(tmp_path, "compare.1", {"files": [{"filename": n} for n in names]})
    assert _docs_entry(tmp_path)["paths_incomplete"] is True


def test_tags_are_url_encoded_in_the_compare_url(tmp_path: Path) -> None:
    _page(tmp_path, "latest.1", _release("v2.0#rc1", 2))
    _page(tmp_path, "releases.1", [_release("v2.0#rc1", 2), _release("rel/1?%", 1)])
    entry = _docs_entry(tmp_path)
    assert (entry["tag"], entry["previous_tag"]) == ("v2.0#rc1", "rel/1?%")
    assert _urls(tmp_path, "/compare/") == ["repos/mctlhq/mctl-docs/compare/rel%2F1%3F%25...v2.0%23rc1"]
