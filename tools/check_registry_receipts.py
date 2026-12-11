#!/usr/bin/env python3
"""Report release tags whose agent-registry publication nobody recorded.

The release path (`.github/workflows/release-please.yml`) leaves
`agent-registry-receipt.json` on the GitHub Release it published, written by
`tools/publish_agent_release.py`. A hand-cut hotfix tag never reaches that
step, so it has a GitHub Release (or none) but no record. This check turns
such a tag red. It is read-only and uses the standard library only.

A record means "the publisher's POSTs were accepted". It does NOT show that a
version is active, that an existing row matches the source, or that any run
uses the image. A GitHub Release alone is never evidence. See
docs/runbooks/agent-registry-publication.md.

Verdicts, one per checked tag:

  reported          the record is complete and matches the tag (green)
  acknowledged      a reviewed entry in registry-ack.json covers tag + SHA (green)
  pending           a bot-authored release under 60 minutes old (green)
  no_record         no release, or a release without the record
  row_unverified    a version POST returned 409 and was not compared
  record_mismatch   the record disagrees with the tag, or is not trustworthy
  unrecognised_tag  the tag name is not X.Y.Z
  unobserved        something could not be read; never green, never no_record

Exit 0: no red tag. Exit 1: a red tag. Exit 2: anything unobserved (outranks 1).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
ACK_PATH = REPO_ROOT / ".github" / "release" / "registry-ack.json"
ASSET_NAME = "agent-registry-receipt.json"
RECEIPT_SCHEMA = "mctl-agents/agent-registry-receipt/v1"
ENVIRONMENT = "production"
UPLOADER = "github-actions[bot]"
RELEASE_BOT = "mctl-agents[bot]"
PENDING_WINDOW = timedelta(minutes=60)
API = "https://api.github.com"
TIMEOUT_S = 30
MAX_PAGES = 200
MANIFEST_PREFIX = "agents/_manifests/"

REPORTED = "reported"
ACKNOWLEDGED = "acknowledged"
PENDING = "pending"
NO_RECORD = "no_record"
ROW_UNVERIFIED = "row_unverified"
RECORD_MISMATCH = "record_mismatch"
UNRECOGNISED_TAG = "unrecognised_tag"
UNOBSERVED = "unobserved"
GREEN = frozenset({REPORTED, ACKNOWLEDGED, PENDING})

NOT_VERIFIED = (
    "Not verified by this check: whether any version is active (effective resolve), "
    "whether an existing registry row matches the source, and which image any run executes."
)

_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_PREFIX = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_RECORD_KEYS = ("schema", "tag", "git_sha", "environment", "run_url", "actor", "resolve_verified", "agents")

Opener = Callable[..., Any]


class Unobserved(RuntimeError):
    """Something could not be read. Never turned into a verdict of absence."""


def _version(text: str) -> tuple[int, int, int]:
    m = _SEMVER.fullmatch(text)
    if not m:
        raise Unobserved(f"not an X.Y.Z version: {text!r}")
    return (int(m[1]), int(m[2]), int(m[3]))


def _git(*args: str, cwd: Path) -> str:
    try:
        result = subprocess.run(  # noqa: S603 — fixed argv from PATH, no shell
            ["git", *args],  # noqa: S607 — git from PATH
            cwd=cwd,
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
    except (subprocess.CalledProcessError, OSError, UnicodeError) as exc:
        raise Unobserved(f"git {' '.join(args[:2])} failed: {exc.__class__.__name__}") from exc
    # git exits 0 when it drops an unreadable ref from a listing.
    if "warning: ignoring" in result.stderr:
        raise Unobserved(f"git {' '.join(args[:2])} skipped an unreadable ref")
    return result.stdout


def load_ack(path: Path) -> tuple[tuple[int, int, int], str, dict[str, dict[str, str]]]:
    """(floor, floor text, acknowledgements by tag). Anything off is Unobserved."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise Unobserved(f"ack file unreadable: {exc.__class__.__name__}") from exc
    if not isinstance(data, dict) or set(data) != {"floor", "acknowledged"}:
        raise Unobserved("ack file: top-level keys must be exactly floor and acknowledged")
    floor = data["floor"]
    if not isinstance(floor, str):
        raise Unobserved("ack file: floor must be a string")
    floor_v = _version(floor)
    entries = data["acknowledged"]
    if not isinstance(entries, list):
        raise Unobserved("ack file: acknowledged must be a list")
    acks: dict[str, dict[str, str]] = {}
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"tag", "sha", "reason", "approved_by"}
            or not all(isinstance(v, str) for v in entry.values())
        ):
            raise Unobserved("ack file: malformed acknowledged entry")
        if entry["tag"] in acks:
            raise Unobserved(f"ack file: duplicate tag {entry['tag']}")
        acks[entry["tag"]] = entry
    return floor_v, floor, acks


def select_tags(tags: list[str], floor: tuple[int, int, int]) -> list[str]:
    checked = []
    for tag in sorted(tags):
        if _SEMVER.fullmatch(tag):
            if _version(tag) > floor:
                checked.append(tag)
        elif tag[:1].isdigit():
            m = _PREFIX.match(tag)
            if m and (int(m[1]), int(m[2]), int(m[3])) < floor:
                continue
            checked.append(tag)
    return checked


def _get(url: str, token: str, accept: str, opener: Opener) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept})  # noqa: S310 — https GitHub API
    if token:
        # Unredirected: the token must never reach a storage redirect target.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with opener(request, timeout=TIMEOUT_S) as response:
            body = response.read()
    except Exception as exc:
        raise Unobserved(f"GET {url.split('?')[0]} failed: {exc.__class__.__name__}") from exc
    return bytes(body)


def list_releases(repo: str, token: str, opener: Opener) -> dict[str, dict[str, Any]]:
    """Every non-draft release by tag. A failure on ANY page is Unobserved:
    only a completely read listing can establish absence."""
    releases: dict[str, dict[str, Any]] = {}
    for page in range(1, MAX_PAGES + 1):
        body = _get(
            f"{API}/repos/{repo}/releases?per_page=100&page={page}",
            token,
            "application/vnd.github+json",
            opener,
        )
        try:
            items = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise Unobserved("release listing is not JSON") from exc
        if not isinstance(items, list):
            raise Unobserved("release listing is not a list")
        if not items:
            return releases
        for item in items:
            # A skipped entry would shorten the listing and read as absence.
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("tag_name"), str)
                or not isinstance(item.get("draft"), bool)
            ):
                raise Unobserved("release listing has a malformed entry")
            if not item["draft"]:
                releases.setdefault(item["tag_name"], item)
    raise Unobserved("release listing exceeded the page cap")


def _login(obj: Any) -> str | None:
    return obj.get("login") if isinstance(obj, dict) and isinstance(obj.get("login"), str) else None


def _is_pending(release: dict[str, Any], now: datetime) -> bool:
    author = _login(release.get("author"))
    if author is None:
        raise Unobserved("release author not readable")
    if author != RELEASE_BOT:
        return False
    stamp = release.get("published_at")
    if not isinstance(stamp, str):
        raise Unobserved("release published_at not readable")
    try:
        published = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise Unobserved("release published_at is not a timestamp") from exc
    if published.utcoffset() is None:
        raise Unobserved("release published_at has no timezone")
    return timedelta(0) <= now - published < PENDING_WINDOW


def judge_record(record: Any, tag: str, sha: str, manifests: set[str]) -> tuple[str, str]:
    if not isinstance(record, dict) or any(k not in record for k in _RECORD_KEYS):
        return RECORD_MISMATCH, "record has an unknown shape or misses a field"
    if record["schema"] != RECEIPT_SCHEMA:
        return RECORD_MISMATCH, f"unknown record schema {record['schema']!r}"
    if record["tag"] != tag:
        return RECORD_MISMATCH, f"record names tag {record['tag']!r}"
    if record["git_sha"] != sha:
        return RECORD_MISMATCH, "record git_sha is not the tag's current commit"
    if record["environment"] != ENVIRONMENT:
        return RECORD_MISMATCH, f"record environment is {record['environment']!r}"
    agents = record["agents"]
    if not isinstance(agents, dict) or set(agents) != manifests:
        return RECORD_MISMATCH, "record agent set differs from the manifests in the tag"
    unverified = []
    notes = []
    for name in sorted(agents):
        entry = agents[name]
        if not isinstance(entry, dict):
            return RECORD_MISMATCH, f"{name}: malformed entry"
        state, row = entry.get("state"), entry.get("row")
        if state not in ("promoted", "refused_unbound"):
            return RECORD_MISMATCH, f"{name}: state {state!r} is not promoted"
        if state == "refused_unbound":
            notes.append(f"{name} deliberately unbound (UNBOUND_AGENTS)")
        if row == "preexisting_unverified":
            unverified.append(name)
        elif row != "created":
            return RECORD_MISMATCH, f"{name}: row {row!r} is not created"
    if unverified:
        return ROW_UNVERIFIED, f"existing row not compared (HTTP 409): {', '.join(unverified)}"
    return REPORTED, "; ".join(notes) or "all agents recorded as promoted"


def check_tag(
    tag: str,
    *,
    repo_dir: Path,
    acks: dict[str, dict[str, str]],
    releases: dict[str, dict[str, Any]] | None,
    token: str,
    opener: Opener,
    now: datetime,
) -> tuple[str, str]:
    try:
        sha = _git("rev-list", "-n", "1", f"refs/tags/{tag}", cwd=repo_dir).strip()
        if not sha:
            raise Unobserved("tag has no commit")
        ack = acks.get(tag)
        if ack and ack["sha"] == sha and ack["reason"].strip() and ack["approved_by"].strip():
            return ACKNOWLEDGED, f"{ack['approved_by']}: {ack['reason']}"
        if not _SEMVER.fullmatch(tag):
            return UNRECOGNISED_TAG, "tag name is not X.Y.Z"
        paths = _git("ls-tree", "-r", "-z", "--name-only", f"refs/tags/{tag}", cwd=repo_dir).split("\0")
        manifests = {
            p[len(MANIFEST_PREFIX):].split("/", 1)[0]
            for p in paths
            if p.startswith(MANIFEST_PREFIX) and p.endswith("/agent.yaml")
        }
        if not manifests:
            raise Unobserved("no agent manifests in the tag's tree")
        if releases is None:
            raise Unobserved("release listing not read")
        release = releases.get(tag)
        if release is None:
            return NO_RECORD, "no GitHub Release for this tag"
        assets = release.get("assets")
        if not isinstance(assets, list):
            raise Unobserved("release assets not readable")
        if not all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in assets):
            raise Unobserved("release has a malformed asset entry")
        asset = next((a for a in assets if a["name"] == ASSET_NAME), None)
        if asset is None:
            if _is_pending(release, now):
                return PENDING, "release by the bot is under 60 minutes old"
            return NO_RECORD, f"release has no {ASSET_NAME}"
        uploader = _login(asset.get("uploader"))
        if uploader is None:
            raise Unobserved("asset uploader not readable")
        if uploader != UPLOADER:
            return RECORD_MISMATCH, f"record not uploaded by {UPLOADER}"
        url = asset.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise Unobserved("asset has no API url")
        body = _get(url, token, "application/octet-stream", opener)
        try:
            record = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise Unobserved("record is not valid JSON") from exc
        return judge_record(record, tag, sha, manifests)
    except Unobserved as exc:
        return UNOBSERVED, str(exc)


def run(
    *,
    repo: str,
    token: str,
    repo_dir: Path = REPO_ROOT,
    ack_path: Path = ACK_PATH,
    opener: Opener | None = None,
    now: datetime | None = None,
    out: Any = None,
) -> int:
    out = out or sys.stdout
    opener = opener or urllib.request.build_opener().open
    now = now or datetime.now(UTC)
    lines: list[str] = []
    try:
        floor_v, floor_text, acks = load_ack(ack_path)
        _git("rev-parse", "--verify", f"refs/tags/{floor_text}", cwd=repo_dir)
        tags = _git("tag", "--list", cwd=repo_dir).split()
    except Unobserved as exc:
        lines.append(f"- (all) {UNOBSERVED}: {exc}")
        return _finish(lines, [UNOBSERVED], out)
    checked = select_tags(tags, floor_v)
    releases: dict[str, dict[str, Any]] | None = None
    listing_error = ""
    if checked:
        try:
            releases = list_releases(repo, token, opener)
        except Unobserved as exc:
            listing_error = str(exc)
    if listing_error:
        lines.append(f"- (release listing) {UNOBSERVED}: {listing_error}")
    verdicts = [UNOBSERVED] if listing_error else []
    for tag in checked:
        verdict, detail = check_tag(
            tag, repo_dir=repo_dir, acks=acks, releases=releases, token=token, opener=opener, now=now
        )
        verdicts.append(verdict)
        lines.append(f"- {tag} {verdict}: {detail}")
    if not checked:
        lines.append(f"(no tag above floor {floor_text} to check)")
    return _finish(lines, verdicts, out)


def _finish(lines: list[str], verdicts: list[str], out: Any) -> int:
    text = "\n".join(["Agent registry publication check", *lines, "", NOT_VERIFIED])
    print(text, file=out)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass
    if UNOBSERVED in verdicts:
        return 2
    if any(v not in GREEN for v in verdicts):
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "mctlhq/mctl-agents"))
    parser.add_argument("--ack-file", type=Path, default=ACK_PATH)
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    return run(repo=args.repo, token=token, ack_path=args.ack_file)


if __name__ == "__main__":
    sys.exit(main())
