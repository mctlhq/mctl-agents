"""tools/check_registry_receipts.py: every tag above the floor needs a
publication record (mctlhq/mctl-agents#1150, slice 1). Real git repository in
a temp dir, fake GitHub through the injectable opener; no network."""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, _REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


chk = _load("check_registry_receipts_mod", "tools/check_registry_receipts.py")
pub = _load("publish_agent_release_for_check", "tools/publish_agent_release.py")

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
AGENTS = ("alpha", "beta")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    for agent in AGENTS:
        (path / "agents/_manifests" / agent).mkdir(parents=True)
        (path / "agents/_manifests" / agent / "agent.yaml").write_text("x: 1\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return path


def _tag(repo: Path, name: str) -> str:
    _git(repo, "tag", name)
    return _git(repo, "rev-list", "-n", "1", name)


def _ack(tmp_path: Path, floor: str = "1.117.5", entries: list[dict] | None = None) -> Path:
    path = tmp_path / "ack.json"
    path.write_text(json.dumps({"floor": floor, "acknowledged": entries or []}))
    return path


def _record(tag: str, sha: str, **over: Any) -> dict:
    """The record the real writer produces for a full successful run."""
    import os

    outcomes = [
        pub.Outcome(a, pub.PROMOTED, "ok", row=pub.ROW_CREATED, prompt_hash="sha256:" + "0" * 64)
        for a in AGENTS
    ]
    path = Path(os.environ.get("TMPDIR", "/tmp")) / f"rec-{tag}.json"
    os.environ[pub.RECEIPT_ENV] = str(path)
    try:
        pub._write_receipt(tag, sha, outcomes)
    finally:
        del os.environ[pub.RECEIPT_ENV]
    record = json.loads(path.read_text())
    path.unlink()
    record.update(over)
    return record


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Github:
    def __init__(self, releases: list[dict], assets: dict[str, Any] | None = None):
        self.releases = releases
        self.assets = assets or {}
        self.requests: list[Any] = []
        self.fail_pages: set[int] = set()
        self.listing_override: Any = None
        self.fail_asset = False

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        url = request.full_url
        if "/releases?" in url:
            page = int(url.rsplit("page=", 1)[1])
            if page in self.fail_pages:
                raise OSError("boom")
            if self.listing_override is not None:
                return _Resp(json.dumps(self.listing_override).encode())
            return _Resp(json.dumps(self.releases if page == 1 else []).encode())
        if self.fail_asset:
            raise OSError("boom")
        body = self.assets[url]
        return _Resp(body if isinstance(body, bytes) else json.dumps(body).encode())


def _release(tag: str, *, asset: bool = True, uploader: str = "github-actions[bot]",
             author: str = "someone", age_min: int = 600) -> dict:
    return {
        "tag_name": tag,
        "draft": False,
        "author": {"login": author},
        "published_at": (NOW - timedelta(minutes=age_min)).isoformat().replace("+00:00", "Z"),
        "assets": [
            {"name": chk.ASSET_NAME, "uploader": {"login": uploader}, "url": f"https://api.github.com/a/{tag}"}
        ] if asset else [],
    }


def _run(repo, tmp_path, gh, *, ack: Path | None = None, capsys=None) -> tuple[int, str]:
    buf = io.StringIO()
    code = chk.run(
        repo="o/r", token="tok",  # noqa: S106
        repo_dir=repo, ack_path=ack or _ack(tmp_path), opener=gh, now=NOW, out=buf
    )
    return code, buf.getvalue()


@pytest.fixture
def tagged(repo):
    _tag(repo, "1.117.5")
    return repo


def test_a_matching_record_is_reported_and_the_request_never_leaks_the_token(tagged, tmp_path):
    sha = _tag(tagged, "1.118.0")
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": _record("1.118.0", sha)})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 0, out
    assert "1.118.0 reported" in out
    assert "Not verified by this check" in out
    asset_req = next(r for r in gh.requests if "/a/" in r.full_url)
    assert asset_req.get_header("Accept") == "application/octet-stream"
    assert "Authorization" in asset_req.unredirected_hdrs
    assert "Authorization" not in asset_req.headers


@pytest.mark.parametrize(
    "mutate,expected",
    [
        (lambda r: r.update(schema="other/v9"), "record_mismatch"),
        (lambda r: r.pop("actor"), "record_mismatch"),
        (lambda r: r.update(git_sha="0" * 40), "record_mismatch"),
        (lambda r: r.update(environment="staging"), "record_mismatch"),
        (lambda r: r.update(tag="9.9.9"), "record_mismatch"),
        (lambda r: r["agents"].pop("beta"), "record_mismatch"),
        (lambda r: r["agents"]["beta"].update(state="refused"), "record_mismatch"),
        (lambda r: r["agents"]["beta"].update(row=None), "record_mismatch"),
        (lambda r: r["agents"]["beta"].update(row="preexisting_unverified"), "row_unverified"),
    ],
)
def test_each_record_mutation_is_red(tagged, tmp_path, mutate, expected):
    sha = _tag(tagged, "1.118.0")
    record = _record("1.118.0", sha)
    mutate(record)
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": record})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 1
    assert f"1.118.0 {expected}" in out


def test_refused_unbound_is_green_and_printed_as_such(tagged, tmp_path):
    sha = _tag(tagged, "1.118.0")
    record = _record("1.118.0", sha)
    record["agents"]["beta"]["state"] = "refused_unbound"
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": record})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 0
    assert "beta deliberately unbound" in out


def test_a_moved_tag_is_red(tagged, tmp_path):
    old = _tag(tagged, "1.118.0")
    (tagged / "f").write_text("1")
    _git(tagged, "add", "-A")
    _git(tagged, "commit", "-qm", "two")
    _git(tagged, "tag", "-f", "1.118.0")
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": _record("1.118.0", old)})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 1 and "1.118.0 record_mismatch" in out


def test_no_release_and_no_asset_and_wrong_uploader_are_red(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    _tag(tagged, "1.118.1")
    _tag(tagged, "1.118.2")
    sha = _git(tagged, "rev-list", "-n", "1", "1.118.2")
    gh = _Github(
        [_release("1.118.1", asset=False), _release("1.118.2", uploader="mallory")],
        {"https://api.github.com/a/1.118.2": _record("1.118.2", sha)},
    )
    code, out = _run(tagged, tmp_path, gh)
    assert code == 1
    assert "1.118.0 no_record" in out
    assert "1.118.1 no_record" in out
    assert "1.118.2 record_mismatch" in out


def test_unrecognised_names_are_red_and_below_floor_prefix_is_skipped(tagged, tmp_path):
    for name in ("1.117.6-rc1", "1.0.0-rc1", "2024", "1.117.5-hotfix"):
        _tag(tagged, name)
    code, out = _run(tagged, tmp_path, _Github([]))
    assert code == 1
    assert "1.117.6-rc1 unrecognised_tag" in out
    assert "2024 unrecognised_tag" in out
    assert "1.117.5-hotfix unrecognised_tag" in out
    assert "1.0.0-rc1" not in out


def test_incident_replay_hand_cut_tag_with_a_human_release_is_no_record(repo, tmp_path):
    _tag(repo, "1.117.4")
    _tag(repo, "1.117.5")
    gh = _Github([_release("1.117.5", asset=False, author="human")])
    code, out = _run(repo, tmp_path, gh, ack=_ack(tmp_path, floor="1.117.4"))
    assert code == 1
    assert "1.117.5 no_record" in out


def test_floor_comparison_is_numeric(tagged, tmp_path):
    _tag(tagged, "1.117.10")
    code, out = _run(tagged, tmp_path, _Github([]))
    assert code == 1 and "1.117.10 no_record" in out


def test_pending_only_for_a_young_bot_release(tagged, tmp_path):
    for t in ("1.118.0", "1.118.1", "1.118.2"):
        _tag(tagged, t)
    gh = _Github([
        _release("1.118.0", asset=False, author="mctl-agents[bot]", age_min=10),
        _release("1.118.1", asset=False, author="mctl-agents[bot]", age_min=61),
        _release("1.118.2", asset=False, author="human", age_min=10),
    ])
    code, out = _run(tagged, tmp_path, gh)
    assert "1.118.0 pending" in out
    assert "1.118.1 no_record" in out
    assert "1.118.2 no_record" in out
    assert code == 1


def test_ack_needs_matching_tag_sha_reason_and_approver(tagged, tmp_path):
    sha = _tag(tagged, "1.118.0")
    good = {"tag": "1.118.0", "sha": sha, "reason": "checked", "approved_by": "owner"}
    code, out = _run(tagged, tmp_path, _Github([]), ack=_ack(tmp_path, entries=[good]))
    assert code == 0 and "1.118.0 acknowledged" in out
    for bad in ({"sha": "0" * 40}, {"reason": ""}, {"approved_by": " "}):
        code, out = _run(tagged, tmp_path, _Github([]), ack=_ack(tmp_path, entries=[{**good, **bad}]))
        assert code == 1 and "1.118.0 no_record" in out


def test_a_row_unverified_record_exits_one(tagged, tmp_path):
    sha = _tag(tagged, "1.118.0")
    record = _record("1.118.0", sha)
    record["agents"]["alpha"]["row"] = "preexisting_unverified"
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": record})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 1 and "row_unverified" in out


# ---------------------------------------------------------------------------
# unobserved: exit 2, never reported, never no_record
# ---------------------------------------------------------------------------
def test_a_complete_empty_listing_is_no_record(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    code, out = _run(tagged, tmp_path, _Github([]))
    assert code == 1 and "no_record" in out and "unobserved" not in out


def test_first_page_error_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    gh = _Github([])
    gh.fail_pages = {1}
    code, out = _run(tagged, tmp_path, gh)
    assert code == 2 and "unobserved" in out and "no_record" not in out and "reported" not in out


def test_a_later_page_error_after_good_pages_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    gh = _Github([_release("1.118.9")])
    gh.fail_pages = {2}
    code, out = _run(tagged, tmp_path, gh)
    assert code == 2 and "no_record" not in out


def test_a_non_list_listing_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    gh = _Github([])
    gh.listing_override = {"message": "rate limited"}
    code, _ = _run(tagged, tmp_path, gh)
    assert code == 2


def test_asset_download_error_and_malformed_asset_are_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": b"{not json"})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 2 and "1.118.0 unobserved" in out
    gh = _Github([_release("1.118.0")])
    gh.fail_asset = True
    code, out = _run(tagged, tmp_path, gh)
    assert code == 2 and "1.118.0 unobserved" in out


def test_empty_manifest_list_is_unobserved(tagged, tmp_path):
    _git(tagged, "rm", "-rq", "agents")
    _git(tagged, "commit", "-qm", "rm")
    sha = _tag(tagged, "1.118.0")
    # A record that WOULD match an empty manifest set: only the guard is in the way.
    record = _record("1.118.0", sha, agents={})
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": record})
    code, out = _run(tagged, tmp_path, gh)
    assert code == 2 and "1.118.0 unobserved" in out
    assert "no agent manifests" in out


def test_git_failure_is_unobserved(tmp_path):
    empty = tmp_path / "notrepo"
    empty.mkdir()
    code, out = _run(empty, tmp_path, _Github([]))
    assert code == 2 and "unobserved" in out


@pytest.mark.parametrize(
    "content",
    ["{nope", '{"floor": "1.117.5"}', '{"floor": "x", "acknowledged": []}',
     '{"floor": "1.117.5", "acknowledged": [], "extra": 1}',
     '{"floor": "1.117.5", "acknowledged": [{"tag": "1.1.1"}]}',
     json.dumps({"floor": "1.117.5", "acknowledged": [
         {"tag": "1.2.3", "sha": "a", "reason": "r", "approved_by": "o"}] * 2})],
)
def test_a_malformed_ack_file_is_unobserved(tagged, tmp_path, content):
    path = tmp_path / "bad.json"
    path.write_text(content)
    code, _ = _run(tagged, tmp_path, _Github([]), ack=path)
    assert code == 2


def test_a_missing_floor_tag_is_unobserved(repo, tmp_path):
    sha = _tag(repo, "1.118.0")
    # A fully valid record: without the floor guard this run would be green.
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": _record("1.118.0", sha)})
    code, out = _run(repo, tmp_path, gh)
    assert code == 2 and "reported" not in out
    assert "git rev-parse --verify failed" in out


def _assert_unobserved(code: int, out: str, reason: str) -> None:
    assert code == 2, out
    assert reason in out
    for verdict in ("no_record", "pending", "reported", "record_mismatch"):
        assert verdict not in out


@pytest.mark.parametrize(
    "item",
    [
        None,
        "1.118.0",
        {"message": "x"},
        {"draft": False},
        {"tag_name": None, "draft": False},
        {"tag_name": 5, "draft": False},
        {"tag_name": "1.118.0"},
        {"tag_name": "1.118.0", "draft": None},
        {"tag_name": "1.118.0", "draft": "false"},
        {"tag_name": None, "draft": True},
    ],
)
def test_a_malformed_listing_entry_is_unobserved(tagged, tmp_path, item):
    _tag(tagged, "1.118.0")
    code, out = _run(tagged, tmp_path, _Github([item]))
    _assert_unobserved(code, out, "release listing has a malformed entry")


def test_a_draft_release_is_skipped(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    code, out = _run(tagged, tmp_path, _Github([{**_release("1.118.0"), "draft": True}]))
    assert code == 1 and "1.118.0 no_record: no GitHub Release" in out


@pytest.mark.parametrize("assets", [None, {}, "x"])
def test_unreadable_release_assets_are_unobserved(tagged, tmp_path, assets):
    _tag(tagged, "1.118.0")
    release = {**_release("1.118.0"), "assets": assets}
    code, out = _run(tagged, tmp_path, _Github([release]))
    _assert_unobserved(code, out, "release assets not readable")


def test_a_release_without_an_assets_key_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    release = _release("1.118.0")
    del release["assets"]
    code, out = _run(tagged, tmp_path, _Github([release]))
    _assert_unobserved(code, out, "release assets not readable")


@pytest.mark.parametrize("entry", [None, "x", {"garbage": 1}, {"name": None}, {"name": 5}])
@pytest.mark.parametrize("with_record", [False, True])
def test_a_malformed_asset_entry_is_unobserved(tagged, tmp_path, entry, with_record):
    """Even on a young bot release (otherwise pending, green), and even when a
    good record sits before the bad entry."""
    sha = _tag(tagged, "1.118.0")
    release = _release("1.118.0", asset=with_record, author="mctl-agents[bot]", age_min=5)
    release["assets"].append(entry)
    gh = _Github([release], {"https://api.github.com/a/1.118.0": _record("1.118.0", sha)})
    code, out = _run(tagged, tmp_path, gh)
    _assert_unobserved(code, out, "release has a malformed asset entry")


@pytest.mark.parametrize("uploader", [None, "github-actions[bot]", {}, {"login": None}])
def test_an_unreadable_uploader_is_unobserved(tagged, tmp_path, uploader):
    _tag(tagged, "1.118.0")
    release = _release("1.118.0")
    release["assets"][0]["uploader"] = uploader
    code, out = _run(tagged, tmp_path, _Github([release]))
    _assert_unobserved(code, out, "asset uploader not readable")


def test_a_missing_uploader_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    release = _release("1.118.0")
    del release["assets"][0]["uploader"]
    code, out = _run(tagged, tmp_path, _Github([release]))
    _assert_unobserved(code, out, "asset uploader not readable")


@pytest.mark.parametrize("author", [None, "mctl-agents[bot]", {}, {"login": 5}])
def test_an_unreadable_author_without_a_record_is_unobserved(tagged, tmp_path, author):
    _tag(tagged, "1.118.0")
    release = {**_release("1.118.0", asset=False, age_min=5), "author": author}
    code, out = _run(tagged, tmp_path, _Github([release]))
    _assert_unobserved(code, out, "release author not readable")


@pytest.mark.parametrize(
    "stamp,reason",
    [
        (None, "release published_at not readable"),
        (1764590400, "release published_at not readable"),
        ("", "release published_at is not a timestamp"),
        ("yesterday", "release published_at is not a timestamp"),
        ("2026-12-01T11:55:00", "release published_at has no timezone"),
        ("2026-12-01", "release published_at has no timezone"),
    ],
)
def test_a_bad_published_at_on_a_bot_release_is_unobserved(tagged, tmp_path, stamp, reason):
    _tag(tagged, "1.118.0")
    release = {**_release("1.118.0", asset=False, author="mctl-agents[bot]"), "published_at": stamp}
    code, out = _run(tagged, tmp_path, _Github([release]))
    _assert_unobserved(code, out, reason)


_TOO_DEEP = "[" * 100_000 + "]" * 100_000


def test_a_too_deeply_nested_record_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    gh = _Github([_release("1.118.0")], {"https://api.github.com/a/1.118.0": _TOO_DEEP.encode()})
    code, out = _run(tagged, tmp_path, gh)
    _assert_unobserved(code, out, "record is not valid JSON")


def test_a_too_deeply_nested_listing_is_unobserved(tagged, tmp_path):
    _tag(tagged, "1.118.0")

    def opener(request, timeout=None):
        return _Resp(_TOO_DEEP.encode())

    code, out = _run(tagged, tmp_path, opener)
    _assert_unobserved(code, out, "release listing is not JSON")


def test_a_too_deeply_nested_ack_file_is_unobserved(tagged, tmp_path):
    path = tmp_path / "deep.json"
    path.write_text(_TOO_DEEP)
    code, out = _run(tagged, tmp_path, _Github([]), ack=path)
    _assert_unobserved(code, out, "ack file unreadable: RecursionError")


def test_a_ref_git_skips_is_unobserved_not_a_shorter_tag_list(tagged, tmp_path):
    """`git tag --list` exits 0 and leaves a broken ref out."""
    (tagged / ".git/refs/tags/1.118.0").write_text("garbage\n")
    code, out = _run(tagged, tmp_path, _Github([]))
    _assert_unobserved(code, out, "git tag --list skipped an unreadable ref")


def test_undecodable_git_output_is_unobserved(tagged, tmp_path):
    def git_bytes(*args: str, data: bytes) -> bytes:
        return subprocess.run(
            ["git", *args], cwd=tagged, input=data, capture_output=True, check=True
        ).stdout.strip()

    blob = git_bytes("hash-object", "-w", "--stdin", data=b"x")
    # Through the index only: not every filesystem accepts a non-UTF-8 name.
    git_bytes("update-index", "--index-info", data=b"100644 " + blob + b"\tbad-\xff\n")
    _git(tagged, "commit", "-qm", "non-utf8 path")
    _tag(tagged, "1.118.0")
    code, out = _run(tagged, tmp_path, _Github([]))
    assert code == 2, out
    assert "1.118.0 unobserved: git ls-tree -r failed: UnicodeDecodeError" in out


def test_unobserved_outranks_red_and_both_are_printed(tagged, tmp_path):
    _tag(tagged, "1.118.0")
    _tag(tagged, "1.118.1")
    gh = _Github(
        [_release("1.118.0", asset=False), _release("1.118.1")],
        {"https://api.github.com/a/1.118.1": b"garbage"},
    )
    code, out = _run(tagged, tmp_path, gh)
    assert code == 2
    assert "1.118.0 no_record" in out and "1.118.1 unobserved" in out


def test_the_shipped_ack_file_parses_and_holds_only_the_reviewed_entries():
    floor, text, acks = chk.load_ack(_REPO_ROOT / ".github/release/registry-ack.json")
    assert text == "1.117.5" and floor == (1, 117, 5)
    assert {tag: ack["sha"] for tag, ack in acks.items()} == {
        "1.117.6": "a57c49ba7621fc31eec531c784478ae0c088ef90",
        "1.117.7": "3057153df44ce81e44462eb75bd997338ea6405a",
    }


# ---------------------------------------------------------------------------
# Workflow structure and runbook
# ---------------------------------------------------------------------------
def test_the_check_workflow_is_read_only_and_main_only():
    text = (_REPO_ROOT / ".github/workflows/agent-registry-publication.yml").read_text()
    doc = yaml.safe_load(text)
    triggers = doc[True]  # `on` parses as the boolean key
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert doc["permissions"] == {"contents": "read"}
    job = doc["jobs"]["check"]
    assert job["if"] == "${{ github.ref == 'refs/heads/main' }}"
    assert "permissions" not in job
    checkout = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
    for banned in ("id-token", "vault", "MCTL_TOKEN", "api.mctl.ai"):
        assert banned.lower() not in text.lower()
    notify = next(s for s in job["steps"] if "Telegram" in s.get("name", ""))
    assert "failure()" in notify["if"] and "cancelled()" in notify["if"]


def test_the_runbook_covers_the_required_topics():
    text = (_REPO_ROOT / "docs/runbooks/agent-registry-publication.md").read_text()
    for verdict in ("reported", "acknowledged", "pending", "no_record", "row_unverified",
                    "record_mismatch", "unrecognised_tag", "unobserved"):
        assert f"`{verdict}`" in text
    for needle in ("Why hotfix tags skipped", "What slice 1 does not detect", "Rollback",
                   "Deployed image", "Published version", "Active binding", "Executed DevLoop image",
                   "1.118.0", "mctl_rollback_agent"):
        assert needle in text
    repin = (_REPO_ROOT / "docs/runbooks/agent-yaml-binding-repin.md").read_text()
    assert "agent-registry-publication.md" in repin
