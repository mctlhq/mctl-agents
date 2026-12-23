"""Owner queue: one digest of what waits for the operator (mctlhq/mctl-agents#907).

Notification only. It reads the agents-state tree and GitHub (GraphQL queries,
no mutation) and sends one Telegram message. It approves, merges, signals and
writes nothing.

Two lists, oldest first: proposals in `proposed` whose source issue is still
open, and open green agent PRs for a person to review or merge. The baseline
behind it is mctlhq/mctl-gitops#3444: waiting for a person, not agent work,
dominates DevLoop latency.

A list that could not be read is printed as UNKNOWN, a list read only in part
as INCOMPLETE, never as empty, and the exit code is 1 for both. Exit 0 means
both lists were read in full and the digest was delivered (or printed with
--dry-run).

Telegram settings are the decide notification's (`decide_notify`): the same
operator, the same chat, no new credential.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from config.settings import agent_state_root
from orchestrator.credential_files import read_credential
from orchestrator.github_token import refresh_github_token
from orchestrator.proc import run_capturing
from orchestrator.scout.telegram import TelegramError, send_message

TOKEN_CREDENTIAL = "DEVLOOP_NOTIFY_TELEGRAM_BOT_TOKEN"  # noqa: S105 - a credential name, not a value
CHAT_ENV = "DEVLOOP_NOTIFY_TELEGRAM_CHAT_ID"

#: How long a DevLoop waits for an approval before it ends
#: (`approval wait expired`). The clock here starts at the status file's
#: `updated_at`, so the figure shown is an estimate.
APPROVAL_WINDOW = timedelta(days=7)
MAX_ITEMS = 10
TELEGRAM_LIMIT = 4096
GH_TIMEOUT_SECONDS = 60
_ISSUE_BATCH = 50
_MAX_PR_PAGES = 10

#: Every proposal status seen in 90 days of agents-state history (2026-12-22):
#: exactly these seven, plus the two the code leaves on disk on some paths
#: (`in-progress`, `error`). Anything else (a typo, trailing whitespace, a status
#: added later) could be a pending proposal in disguise, so it is reported as
#: unreadable and the run exits 1 until it is added here. Failing loudly is
#: deliberate.
_KNOWN_STATUSES = frozenset(
    {
        "proposed", "accepted", "implemented", "merged", "rejected", "needs-triage", "review-stuck",
        "in-progress", "error",
    }
)
#: GraphQL `Int` is signed 32-bit.
_MAX_ISSUE_NUMBER = 2**31 - 1
_ISSUE_URL_RE = re.compile(
    r"https://github\.com/(mctlhq)/([A-Za-z0-9_.-]{1,100})/issues/([1-9][0-9]{0,9})"
)

PR_QUERY = """query($cursor: String) {
  search(query: "org:mctlhq is:pr is:open draft:false author:app/mctl-agents", type: ISSUE, first: 50, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number url createdAt isDraft mergeable reviewDecision
      repository { nameWithOwner }
      commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
    } }
  }
}"""

GraphQL = Callable[[str, dict[str, str]], dict[str, Any]]


class QueueReadError(RuntimeError):
    pass


@dataclass(frozen=True)
class Approval:
    url: str
    label: str
    since: datetime


@dataclass(frozen=True)
class ReadyPR:
    url: str
    label: str
    since: datetime
    review_required: bool = False


@dataclass
class Approvals:
    open_items: list[Approval] = field(default_factory=list)
    #: status files that could not be parsed or lack a usable issue or date
    unreadable: int = 0
    #: GitHub does not return the source issue or its repository. A repository
    #: the token cannot see looks the same as a deleted one, so this is a gap
    #: in the read, never a reason to skip the proposal.
    unresolved: int = 0
    #: proposals whose issue state was never fetched (a later batch failed)
    unchecked: int = 0
    #: proposals in an archived repository: nobody can act on them, not a gap
    archived: int = 0

    @property
    def complete(self) -> bool:
        return not (self.unreadable or self.unresolved or self.unchecked)


@dataclass
class PullRequests:
    ready: list[ReadyPR] = field(default_factory=list)
    changes_requested: int = 0
    not_green: int = 0
    #: green, but GitHub has not computed mergeability yet
    mergeability_pending: int = 0
    #: False when a later page failed: what was read is a lower bound
    complete: bool = True


def gh_graphql(query: str, variables: dict[str, str]) -> dict[str, Any]:
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        cmd += ["-f", f"{name}={value}"]
    try:
        # gh exits non-zero on any GraphQL error, partial data included.
        proc = run_capturing(cmd, check=False, timeout=GH_TIMEOUT_SECONDS)
        payload = json.loads(proc.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:  # "not read", never "empty"
        raise QueueReadError(f"gh api graphql failed: {type(exc).__name__}: {str(exc)[:300]}") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    errors = payload.get("errors", []) if isinstance(payload, dict) else []
    # A NOT_FOUND on an issue alias (`i<n>`) is counted by the caller as an
    # unresolved source issue; every other error voids the read.
    blocking = [
        str(e.get("type"))
        for e in errors
        if e.get("type") != "NOT_FOUND" or not re.fullmatch(r"i[0-9]+", str((e.get("path") or [""])[0]))
    ]
    if not isinstance(data, dict) or blocking or (proc.returncode and not errors):
        raise QueueReadError(f"gh api graphql failed: exit {proc.returncode}, errors {blocking[:3]}")
    return data


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    try:
        parsed + APPROVAL_WINDOW  # a date at the end of time cannot be windowed
    except OverflowError:
        return None
    return parsed


def _open_dir(name: str, dir_fd: int) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)


def _is_symlink(name: str, dir_fd: int) -> bool:
    return stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode)


class _UniqueKeyLoader(yaml.SafeLoader):
    """safe_load keeps the last of a repeated key without a word, so a file with
    `status: proposed` followed by `status: merged` would drop out of the digest
    unseen. Here it is a ValueError, which the caller counts as unreadable."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise ValueError(f"duplicate key {key!r}")
            seen.add(key)
        return super().construct_mapping(node, deep)


def _load_status_at(slug_fd: int) -> dict[str, Any] | None:
    """The status mapping of an opened proposal directory, None when there is
    no `.status.yaml` entry at all. Any other failure raises: a dangling
    symlink or a denied lookup is a file that cannot be read, not an absent one."""
    try:
        os.lstat(".status.yaml", dir_fd=slug_fd)
    except FileNotFoundError:
        return None
    # O_NONBLOCK: opening a FIFO with no writer would otherwise wait forever and
    # the digest would never go out. Only a regular file is a status file.
    file_fd = os.open(".status.yaml", os.O_RDONLY | os.O_NONBLOCK, dir_fd=slug_fd)
    try:
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise ValueError("status file is not a regular file")
    except BaseException:
        os.close(file_fd)
        raise
    with os.fdopen(file_fd, "r", encoding="utf-8") as stream:
        data = yaml.load(stream, Loader=_UniqueKeyLoader) or {}  # noqa: S506 (SafeLoader subclass)
    if not isinstance(data, dict):
        raise ValueError(f"expected a mapping, got {type(data).__name__}")
    return data


def _ingest(data: dict[str, Any], out: Approvals) -> None:
    if not isinstance(data.get("status"), str) or data["status"] not in _KNOWN_STATUSES:
        out.unreadable += 1
        return
    if data["status"] != "proposed":
        return
    source = data.get("source")
    url = str(source.get("url", "")) if isinstance(source, dict) else ""
    match = _ISSUE_URL_RE.fullmatch(url)
    since = _parse_time(data.get("updated_at"))
    if not match or since is None or int(match[3]) > _MAX_ISSUE_NUMBER:
        out.unreadable += 1
        return
    out.open_items.append(Approval(url, f"{match[2]}#{match[3]}", since))


def _scan_proposals(proposals_fd: int, out: Approvals) -> None:
    """Every entry is opened relative to the directory descriptor that listed
    it, so a rename of a path after the listing cannot send a lookup to a
    different directory. An entry that vanished in between is a failed read."""
    for slug in sorted(os.listdir(proposals_fd)):
        try:
            slug_fd = _open_dir(slug, proposals_fd)
        except NotADirectoryError:
            # A plain file is not a proposal; a symlink to one is a broken entry.
            try:
                broken = _is_symlink(slug, proposals_fd)
            except OSError:
                broken = True
            if broken:
                out.unreadable += 1
            continue
        except OSError:
            out.unreadable += 1
            continue
        try:
            data = _load_status_at(slug_fd)
        except (OSError, ValueError, yaml.YAMLError):
            out.unreadable += 1
            continue
        finally:
            os.close(slug_fd)
        # A proposal directory without a status file is not a pending approval:
        # the tree holds many, and nothing can wait on one.
        if data is not None:
            _ingest(data, out)


def read_proposed(state_root: Path) -> Approvals:
    """Every `proposed` status file under `state_root`, before the issue check.
    The walk is anchored to open directory descriptors from the root down; a
    directory it may not list or a service it cannot open is a failed read."""
    out = Approvals()
    where = str(state_root)
    try:
        root_fd = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for service in sorted(os.listdir(root_fd)):
                where = service
                try:
                    service_fd = _open_dir(service, root_fd)
                except NotADirectoryError:
                    if _is_symlink(service, root_fd):
                        raise
                    continue
                try:
                    try:
                        os.lstat("proposals", dir_fd=service_fd)
                    except FileNotFoundError:
                        continue
                    # The entry exists, so failing to open or list it is a failed read.
                    proposals_fd = _open_dir("proposals", service_fd)
                    try:
                        _scan_proposals(proposals_fd, out)
                    finally:
                        os.close(proposals_fd)
                finally:
                    os.close(service_fd)
        finally:
            os.close(root_fd)
    except OSError as exc:
        raise QueueReadError(f"state directory not readable: {type(exc).__name__}: {exc.filename or where}") from None
    return out


def keep_open_issues(approvals: Approvals, graphql: GraphQL) -> Approvals:
    """Drop proposals whose source issue is closed: nobody waits on those.
    If a later batch fails, the earlier ones stand and the rest is counted as
    unchecked, so the list is INCOMPLETE instead of lost."""
    states: dict[str, str] = {}
    unresolved = unchecked = archived = 0
    items = approvals.open_items
    for start in range(0, len(items), _ISSUE_BATCH):
        batch = items[start:start + _ISSUE_BATCH]
        parts = []
        for index, item in enumerate(batch):
            # The URL already matched _ISSUE_URL_RE: owner, repo and number are safe.
            owner, repo, number = item.url.removeprefix("https://github.com/").replace("/issues/", "/").split("/")
            parts.append(
                f'i{index}: repository(owner: "{owner}", name: "{repo}") '
                f"{{ isArchived issue(number: {number}) {{ state }} }}"
            )
        try:
            data = graphql("query { " + " ".join(parts) + " }", {})
            found: dict[str, str] = {}
            missing = batch_archived = 0
            for index, item in enumerate(batch):
                node = data.get(f"i{index}")
                if node is None:  # deleted or merely invisible to this token
                    missing += 1
                    continue
                if not isinstance(node.get("isArchived"), bool):
                    raise QueueReadError(f"unexpected archive flag for {item.label}")
                if node["isArchived"]:
                    batch_archived += 1
                    continue
                issue = node.get("issue")
                if not issue:
                    missing += 1
                elif issue.get("state") in ("OPEN", "CLOSED"):
                    found[item.url] = issue["state"]
                else:
                    raise QueueReadError(f"unexpected issue state for {item.label}")
        except (QueueReadError, KeyError, TypeError, AttributeError):
            if not states and not archived:
                raise
            unchecked = len(items) - start
            break
        states.update(found)
        unresolved += missing
        archived += batch_archived
    # Every proposal sitting in an archived repository says nothing about
    # whether GitHub is readable, so that alone is not an empty read.
    if items and not states and not archived:
        raise QueueReadError("no source issue could be read")
    live = [i for i in items if states.get(i.url) == "OPEN"]
    return Approvals(live, approvals.unreadable, unresolved, unchecked, archived)


def _read_page(search: Any, out: PullRequests) -> None:
    if not isinstance(search["nodes"], list):
        raise QueueReadError("unexpected pull request page")
    for node in search["nodes"]:
        commits = node["commits"]["nodes"]
        if not isinstance(commits, list):
            raise QueueReadError("unexpected commit list on a pull request")
        rollup = commits[-1]["commit"]["statusCheckRollup"] if commits else None
        if rollup is not None and not (isinstance(rollup, dict) and isinstance(rollup.get("state"), str)):
            raise QueueReadError("unexpected check rollup on a pull request")
        # A head with no checks is not known to be green.
        if rollup is None or rollup["state"] != "SUCCESS" or node["mergeable"] == "CONFLICTING":
            out.not_green += 1
            continue
        if node["mergeable"] != "MERGEABLE":
            out.mergeability_pending += 1
            continue
        if node["reviewDecision"] == "CHANGES_REQUESTED":
            out.changes_requested += 1
            continue
        created = _parse_time(node["createdAt"])
        if created is None:
            raise QueueReadError("pull request without a creation time")
        repo = node["repository"]["nameWithOwner"].split("/", 1)[-1]
        needs_review = node["reviewDecision"] == "REVIEW_REQUIRED"
        out.ready.append(ReadyPR(node["url"], f"{repo}#{node['number']}", created, needs_review))


def read_pull_requests(graphql: GraphQL) -> PullRequests:
    """All pages, or, if a later page fails, the pages before it marked
    incomplete. A failure on the first page is a failed read."""
    out = PullRequests()
    cursor = ""
    pages = 0
    try:
        for _ in range(_MAX_PR_PAGES):
            search = graphql(PR_QUERY, {"cursor": cursor} if cursor else {})["search"]
            page = PullRequests()
            _read_page(search, page)
            has_next = search["pageInfo"]["hasNextPage"]
            if not isinstance(has_next, bool):
                raise QueueReadError("unexpected pagination state")
            cursor = search["pageInfo"]["endCursor"] if has_next else ""
            if has_next and not isinstance(cursor, str):
                raise QueueReadError("unexpected pagination cursor")
            out.ready += page.ready
            out.changes_requested += page.changes_requested
            out.not_green += page.not_green
            out.mergeability_pending += page.mergeability_pending
            pages += 1
            if not has_next:
                break
        else:
            raise QueueReadError("more open agent PRs than the digest can page through")
    except (QueueReadError, KeyError, TypeError, AttributeError):
        if not pages:
            raise
        out.complete = False
    out.ready.sort(key=lambda p: p.since)
    return out


def _age(delta: timedelta) -> str:
    hours = max(0, int(delta.total_seconds() // 3600))
    return f"{hours}h" if hours < 48 else f"{hours // 24}d"


def _link(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'


def render(
    approvals: Approvals | None, prs: PullRequests | None, now: datetime, max_items: int = MAX_ITEMS
) -> str:
    lines = [f"<b>DevLoop: waiting for you</b> ({now:%Y-%m-%d %H:%M} UTC)", ""]

    if approvals is None:
        lines.append("<b>Approvals:</b> UNKNOWN (could not be read)")
    else:
        live: list[tuple[timedelta, Approval]] = []
        expired = 0
        for item in approvals.open_items:
            left = item.since + APPROVAL_WINDOW - now
            if left > timedelta(0):
                live.append((left, item))
            else:
                expired += 1
        live.sort(key=lambda pair: (pair[0], pair[1].label))
        count = str(len(live)) if approvals.complete else f"INCOMPLETE, at least {len(live)}"
        lines.append(f"<b>Approvals inside the 7d window:</b> {count}")
        for left, item in live[:max_items]:
            waited = _age(APPROVAL_WINDOW - left)
            lines.append(f"• {_link(item.url, item.label)} waiting {waited}, expires in ~{_age(left)}")
        if len(live) > max_items:
            lines.append(f"… and {len(live) - max_items} more")
        if expired:
            lines.append(f"Older than the 7d loop window, issue still open: {expired}")
        if approvals.unreadable:
            lines.append(f"Status files not readable: {approvals.unreadable}")
        if approvals.unresolved:
            lines.append(f"Source issue or repository not visible on GitHub: {approvals.unresolved}")
        if approvals.archived:
            lines.append(f"Skipped, repository archived: {approvals.archived}")
        if approvals.unchecked:
            lines.append(f"Source issue state not fetched: {approvals.unchecked}")

    lines.append("")
    if prs is None:
        lines.append("<b>Green agent PRs to review or merge:</b> UNKNOWN (could not be read)")
    else:
        count = str(len(prs.ready)) if prs.complete else f"INCOMPLETE, at least {len(prs.ready)}"
        lines.append(f"<b>Green agent PRs to review or merge:</b> {count}")
        for pr in prs.ready[:max_items]:
            note = ", review required" if pr.review_required else ""
            lines.append(f"• {_link(pr.url, pr.label)} open {_age(now - pr.since)}{note}")
        if len(prs.ready) > max_items:
            lines.append(f"… and {len(prs.ready) - max_items} more")
        if prs.changes_requested:
            lines.append(f"Green but changes requested: {prs.changes_requested}")
        if prs.not_green:
            lines.append(f"Not green or not mergeable: {prs.not_green}")
        if prs.mergeability_pending:
            lines.append(f"Green, mergeability not computed yet: {prs.mergeability_pending}")

    text = "\n".join(lines)
    # Drop list entries, never cut markup in half.
    if len(text) > TELEGRAM_LIMIT and max_items > 1:
        return render(approvals, prs, now, max_items - 1)
    return text


def run(
    dry_run: bool = False,
    *,
    state_root: Path | None = None,
    graphql: GraphQL = gh_graphql,
    now: datetime | None = None,
    send: Callable[..., int] = send_message,
) -> int:
    chat = os.environ.get(CHAT_ENV, "").strip()
    token = read_credential(TOKEN_CREDENTIAL)
    if not dry_run and not (chat and token):
        print(f"owner-queue: {CHAT_ENV} and {TOKEN_CREDENTIAL} are required", file=sys.stderr)
        return 1
    failed = False
    approvals: Approvals | None = None
    prs: PullRequests | None = None
    # The baked-in agents/ tree holds no proposal status, so an unset STATE_DIR
    # would read as an empty queue.
    if state_root is None and os.environ.get("STATE_DIR"):
        state_root = agent_state_root()
    try:
        if state_root is None:
            raise QueueReadError("STATE_DIR is not set")
        approvals = keep_open_issues(read_proposed(state_root), graphql)
        failed = not approvals.complete
    except (QueueReadError, KeyError, TypeError, AttributeError) as exc:
        print(f"owner-queue: approvals: {type(exc).__name__}: {exc}", file=sys.stderr)
        failed = True
    try:
        prs = read_pull_requests(graphql)
        failed = failed or not prs.complete
    except (QueueReadError, KeyError, TypeError, AttributeError) as exc:
        print(f"owner-queue: pull requests: {type(exc).__name__}: {exc}", file=sys.stderr)
        failed = True

    text = render(approvals, prs, now or datetime.now(UTC))
    if dry_run:
        print(text)
    else:
        try:
            send(token, chat, text)
        except TelegramError as exc:
            # TelegramError already masks the token.
            print(f"owner-queue: {exc}", file=sys.stderr)
            return 1
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    refresh_github_token()
    ap = argparse.ArgumentParser(prog="orchestrator.run_owner_queue")
    ap.add_argument("--dry-run", action="store_true", help="print the digest, send nothing")
    return run(ap.parse_args(argv).dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
