"""Issue-poller — central scan that turns `agents:intake`-labelled issues
into Temporal DevLoopWorkflow runs.

This is the phase-5 cutover of the phase-2 issue-driven trigger: where
``run_issue_investigator`` used to handle ONE issue synchronously and this
poller used to call it in-process for every labelled issue, the poller's job
now shrinks to discovery + dispatch. The actual investigate/approve/
implement pipeline — including the account-2 OAuth rate-limit fallback —
lives inside ``DevLoopWorkflow`` and the Argo CWFTs it submits (see
``orchestrator/temporal/workflows/dev_loop.py``); this module never spends
SDK budget itself, only a cheap Temporal `start_workflow` RPC per issue.

Pipeline for one poll cycle:
    1. `gh search issues` — list open `mctlhq` issues labelled the configured
       label (default `agents:intake`).
    2. For each issue, in turn:
       a. Skip (label left in place) if the repo is not a known service —
          a misconfiguration the operator should see.
       a0. Refuse the issue if the label was not added by a maintainer: the
          newest `labeled` event for the label must be by an account with
          write, maintain or admin permission on the repo, or by one of the
          trusted bots (``INTAKE_TRUSTED_BOTS_ENV``). An issue form's
          ``labels:`` is applied for any author, so the label alone says
          nothing about who asked. A refused issue loses the label (it is not
          a request) and is not counted as a failure; an actor that cannot be
          read keeps the label and counts as a failure, retried next cycle.
       a'. Skip (label left in place) if the issue is blocked (#290): it
          carries ``agents:blocked``, or its body declares ``Depends on`` /
          ``Blocked by`` references that are still open, cannot be read, or
          cannot be parsed. A blocked issue is a normal "not now", logged
          distinctly from a misconfiguration, is not counted as a failure and
          does not consume the ``--max-issues`` budget.
       b. Start (or attach to) that issue's DevLoopWorkflow. Temporal's own
          workflow-ID dedup (`dev-loop-{owner}-{repo}-{issue}`,
          ALLOW_DUPLICATE_FAILED_ONLY + USE_EXISTING) makes a repeated start
          against an already-RUNNING workflow a true no-op; a prior SUCCEEDED
          run for the same issue is treated as "already handled" (see
          ``WorkflowAlreadyStartedError`` handling below), not a failure. A
          prior FAILED run starts fresh, so a re-added label is the retry
          affordance after the cause is fixed.
       c. Remove the label so the next cycle does not re-scan an issue
          already handed off to the pipeline.
       d. On error, leave the label so the next cycle retries.

Per-issue failures never fail the whole poll: they are logged and the label
is kept for retry. The process exits non-zero only on a global failure —
broken `gh` auth (crashes before the per-issue loop even starts), or a
cycle with dispatchable issues where connecting to the Temporal frontend
itself fails (checked once up front, not per issue) — so the CronWorkflow
surfaces a genuine outage but stays green on the normal "one bad issue"
case.

A cycle dispatches at most ``--max-issues`` issues (default
``DEFAULT_MAX_ISSUES``) — starting a workflow is cheap, but this keeps a
mass-label event from fanning out into an uncapped run of Argo submissions in
one tick. Any issues beyond the cap keep their label and are picked up by a
later cycle. Pass ``--max-issues 0`` to disable the cap.

Auth:
    GITHUB_TOKEN from env (gh CLI honors it) — needs `repo` read on the
    target repos, plus `issues: write` for the label removal.
    TEMPORAL_ADDRESS / TEMPORAL_NAMESPACE from env — see
    orchestrator/temporal/start.py.

Usage:
    python -m orchestrator.run_issue_poller
    python -m orchestrator.run_issue_poller --label agents:intake --dry-run
    python -m orchestrator.run_issue_poller --max-issues 3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

from temporalio.exceptions import WorkflowAlreadyStartedError

from config.settings import SERVICES
from orchestrator import policy_checkpoint
from orchestrator.run_issue_investigator import IssueRef, _run, try_parse_issue_url
from orchestrator.temporal.start import connect, start_dev_loop_workflow, workflow_id_for

# `gh search` returns at most this many rows per call. A poll cycle with more
# labelled issues than this is well outside normal operation, but warn rather
# than silently drop the overflow.
_SEARCH_LIMIT = 100

# Issues carrying this label are picked up by the poller. An operator adds it
# to a feature-request issue to hand it to the pipeline; the poller removes it
# once the issue has been handed off to a DevLoopWorkflow.
DEFAULT_LABEL = "agents:intake"

# A cycle dispatches at most this many issues per tick. Issues beyond the cap
# keep their label and are handled by a later cycle. `--max-issues 0`
# disables the cap.
DEFAULT_MAX_ISSUES = 5


# Repository permissions whose holder may hand an issue to the pipeline with
# the intake label. Mirrors directives.PRIVILEGED_ASSOCIATIONS for the comment
# path: a paid SDK run starts only on a maintainer's word.
INTAKE_PERMISSIONS = frozenset({"admin", "maintain", "write"})

# Bot accounts whose label is trusted without a permission lookup (GitHub has
# no collaborator permission for an App's bot user). Comma-separated logins;
# the default covers the pipeline itself and repository workflows such as
# mctl-academy's source-drift job.
INTAKE_TRUSTED_BOTS_ENV = "MCTL_INTAKE_TRUSTED_BOTS"
DEFAULT_INTAKE_TRUSTED_BOTS = "mctl-agents[bot],github-actions[bot]"


@dataclass(frozen=True)
class LabelActor:
    """Who added the intake label, and whether that account may.

    ``trusted`` None means unknown (the events or the permission could not be
    read): the issue keeps its label and is retried. False is a verdict."""

    login: str
    trusted: bool | None
    reason: str


def _trusted_bots() -> frozenset[str]:
    raw = os.environ.get(INTAKE_TRUSTED_BOTS_ENV)
    if raw is None:
        raw = DEFAULT_INTAKE_TRUSTED_BOTS
    return frozenset(b.strip().lower() for b in raw.split(",") if b.strip())


def label_actor_verdict(ref: IssueRef, label: str) -> LabelActor:
    """Find who added ``label`` most recently and check their permission.

    Reads the issue's events (`labeled` carries the actor) and then the
    actor's collaborator permission on the issue's repo. Every read failure
    is an unknown, never a pass: fail closed."""
    try:
        proc = _run([
            "gh", "api", "--paginate",
            f"repos/{ref.full_repo}/issues/{ref.number}/events?per_page=100",
            "--jq", '.[] | select(.event == "labeled") | {label: .label.name, login: .actor.login, type: .actor.type}',
        ])
    except Exception as e:  # noqa: BLE001 - surfaced as unknown, label kept
        return LabelActor("", None, f"could not read issue events: {e}")
    last: dict | None = None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return LabelActor("", None, "issue events answered with invalid JSON")
        if isinstance(row, dict) and row.get("label") == label:
            last = row
    if last is None:
        return LabelActor("", None, f"no '{label}' labeled event found")
    login = str(last.get("login") or "")
    if not login:
        return LabelActor("", False, f"'{label}' was added by an unknown account")
    if str(last.get("type") or "") == "Bot":
        if login.lower() in _trusted_bots():
            return LabelActor(login, True, "trusted bot")
        return LabelActor(login, False, f"bot {login} is not in {INTAKE_TRUSTED_BOTS_ENV}")
    try:
        perm = _run([
            "gh", "api", f"repos/{ref.full_repo}/collaborators/{login}/permission", "--jq", ".permission",
        ], check=False)
    except Exception as e:  # noqa: BLE001 - surfaced as unknown, label kept
        return LabelActor(login, None, f"could not read {login}'s permission: {e}")
    if perm.returncode != 0:
        if "HTTP 404" in (perm.stderr or ""):
            # GitHub's answer for an account that is not a collaborator.
            return LabelActor(login, False, f"{login} is not a collaborator")
        # Anything else (auth, rate limit, outage) says nothing about the
        # account: unknown, label kept.
        return LabelActor(login, None, f"could not read {login}'s permission (exit {perm.returncode})")
    permission = (perm.stdout or "").strip().strip('"')
    if permission in INTAKE_PERMISSIONS:
        return LabelActor(login, True, f"{permission} permission")
    return LabelActor(login, False, f"{login} has '{permission or 'none'}' permission")


# An operator parks an issue with this label without losing its place in the
# queue: `agents:intake` stays, the poller just does not dispatch it (#290).
BLOCKED_LABEL = "agents:blocked"

# A declaration is any line containing one of these phrases. The rest of the
# line is searched for references.
_DECLARATION_RE = re.compile(r"\b(?:depends\s+on|blocked\s+by)\b(?P<rest>[^\n]*)", re.IGNORECASE)
# Reference forms, most specific first: full URL, owner/repo#N, bare #N.
_REF_RE = re.compile(
    r"https://github\.com/(?P<uo>[\w.-]+)/(?P<ur>[\w.-]+)/(?:issues|pull)/(?P<un>\d+)"
    r"|(?P<so>[\w.-]+)/(?P<sr>[\w.-]+)#(?P<sn>\d+)"
    r"|(?<![\w/])#(?P<n>\d+)"
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# A declaration that opens its line (optionally behind a list marker, heading
# hashes or bold markers) is a real declaration; the same phrase mid-sentence
# ("the pod is blocked by NetworkPolicy") is prose unless it names a ref.
_ANCHORED_PREFIX_RE = re.compile(r"^\s*(?:[-*+>]\s*|#{1,6}\s+)*(?:\*\*|__)?\s*$")
_NEGATED_PREFIX_RE = re.compile(r"\b(?:not|no\s+longer|never)\s+\Z", re.IGNORECASE)
_HEADING_LINE_RE = re.compile(r"^\s{0,3}#{1,6}\s")
# An explicit "no dependencies" value after the phrase: "Depends on: none",
# "Blocked by: N/A", "Depends on: -". Only honoured on an anchored
# declaration, and only the whole remainder of the line may be the marker.
_EMPTY_VALUE_RE = re.compile(
    r"^[\s:*_]*(?:none|n/a|na|nothing|no|-|\u2014|\u2013)[\s.*_]*$", re.IGNORECASE
)
# "Depends on:" with nothing after the colon on the line.
_COLON_ONLY_RE = re.compile(r"^[\s*_]*:[\s*_]*$")


@dataclass
class PollResult:
    started: int
    failures: int


def search_labeled_issues(label: str) -> list[IssueRef]:
    """Open `mctlhq` issues carrying ``label``.

    `gh search issues` can also surface pull requests (GitHub conflates the
    two in its search API); anything whose URL is not an `/issues/` URL — or
    is not under the `mctlhq` org — is dropped by ``parse_issue_url``.
    """
    proc = _run([
        "gh", "search", "issues",
        "--owner", "mctlhq",
        "--label", label,
        "--state", "open",
        "--limit", str(_SEARCH_LIMIT),
        "--json", "url",
    ])
    rows = json.loads(proc.stdout or "[]")
    if len(rows) >= _SEARCH_LIMIT:
        # The search is capped — any labelled issues beyond the cap are not
        # seen this cycle. They are picked up once the backlog drains below
        # the cap, but an operator should know the cap was hit.
        print(
            f"WARN: `gh search` returned the {_SEARCH_LIMIT}-row cap — there "
            f"may be more issues labelled '{label}' than handled this cycle."
        )
    refs: list[IssueRef] = []
    seen: set[str] = set()
    for row in rows:
        url = (row.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        ref = try_parse_issue_url(url)
        if ref is None:
            # A PR URL (/pull/…) or an issue outside the mctlhq org — not
            # ours to act on.
            continue
        refs.append(ref)
    return refs


def _add_ref(refs: list[tuple[str, str, int]], m: re.Match, owner: str, repo: str) -> None:
    if m.group("un"):
        ref = (m.group("uo"), m.group("ur"), int(m.group("un")))
    elif m.group("sn"):
        ref = (m.group("so"), m.group("sr"), int(m.group("sn")))
    else:
        ref = (owner, repo, int(m.group("n")))
    if ref not in refs:
        refs.append(ref)


def parse_dependencies(body: str, owner: str, repo: str) -> tuple[list[tuple[str, str, int]], list[str]]:
    """Dependencies declared in an issue body (#290).

    Returns ``(refs, unparseable)``: ``refs`` are ``(owner, repo, number)``
    triples; ``unparseable`` holds every declaration line (``Depends on`` /
    ``Blocked by``) that yielded no reference at all.

    The choice for unparseable declarations is deliberate: they BLOCK. A
    declaration we cannot resolve ("depends on the auth rework") could hide a
    real dependency, and dispatching anyway is the exact fan-out this gate
    exists to prevent, whereas holding one issue is visible in the poll log
    and fixed by rewording the line or adding a concrete `#N`. HTML comments
    are dropped first so issue templates ("<!-- Depends on #N -->") do not
    block forever; code fences are not stripped. An explicit empty value on
    an anchored declaration ("Depends on: none", "Blocked by: N/A", "-",
    or a bare colon followed by a blank/heading) means "no dependencies".
    """
    body = _HTML_COMMENT_RE.sub("", body or "")
    refs: list[tuple[str, str, int]] = []
    unparseable: list[str] = []
    for decl in _DECLARATION_RE.finditer(body):
        line_start = body.rfind("\n", 0, decl.start()) + 1
        prefix = body[line_start:decl.start()]
        if _NEGATED_PREFIX_RE.search(prefix):
            continue  # "Not blocked by #3 anymore" declares nothing
        anchored = bool(_ANCHORED_PREFIX_RE.fullmatch(prefix))
        found = False
        for m in _REF_RE.finditer(decl.group("rest")):
            found = True
            _add_ref(refs, m, owner, repo)
        if not found and anchored and _EMPTY_VALUE_RE.fullmatch(decl.group("rest")):
            continue  # "Depends on: none" affirmatively declares no dependencies
        colon_empty = bool(_COLON_ONLY_RE.fullmatch(decl.group("rest")))
        if not found and anchored:
            # "Blocked by:" / "## Depends on" followed by a list or a
            # paragraph: scan after the declaration line, skipping blank
            # lines, up to the next blank line or heading.
            tail = body[decl.end():].split("\n")[1:]
            while tail and not tail[0].strip():
                tail.pop(0)
            if colon_empty and (not tail or _HEADING_LINE_RE.match(tail[0])):
                continue  # "Depends on:" then nothing / next heading: none declared
            for line in tail:
                if not line.strip() or _HEADING_LINE_RE.match(line):
                    break
                for m in _REF_RE.finditer(line):
                    found = True
                    _add_ref(refs, m, owner, repo)
        if not found and anchored:
            unparseable.append(decl.group(0).strip())
    return refs, unparseable


def dependency_block_reason(ref: IssueRef) -> str | None:
    """Why ``ref`` must not be dispatched now, or None when it is free (#290).

    Order: the explicit ``agents:blocked`` label first (no parsing), then
    declared dependencies. Anything that cannot be observed -- the issue
    itself, or a referenced issue -- blocks: "could not read" is never read
    as "no dependency". Raises nothing; every failure becomes a reason.
    """
    try:
        proc = _run(["gh", "issue", "view", ref.url, "--json", "labels,body"])
        data = json.loads(proc.stdout or "")
        labels = {(lb or {}).get("name") for lb in data["labels"]}
        body = data["body"] or ""
    except Exception as e:  # noqa: BLE001 - unreadable issue is blocked, not free
        return f"could not read the issue to check dependencies ({e})"
    if BLOCKED_LABEL in labels:
        return f"carries the '{BLOCKED_LABEL}' label"
    refs, unparseable = parse_dependencies(body, ref.owner, ref.repo)
    if unparseable:
        return f"declares a dependency it does not name as an issue ({unparseable[0]!r})"
    for owner, repo, number in refs:
        if (owner, repo, number) == (ref.owner, ref.repo, ref.number):
            continue
        try:
            dep = json.loads(_run(["gh", "api", f"repos/{owner}/{repo}/issues/{number}"]).stdout or "")
            state = dep["state"]
        except Exception as e:  # noqa: BLE001
            return f"dependency {owner}/{repo}#{number} could not be read ({e})"
        if state != "closed":
            return f"depends on {owner}/{repo}#{number} which is {state}"
    return None


def remove_label(issue_url: str, label: str) -> None:
    """Drop ``label`` from the issue so the next poll cycle skips it.

    The policy checkpoint (#197) decides first: on refusal
    `policy_checkpoint.PolicyRefused` is raised and `gh` never runs."""
    policy_checkpoint.require(policy_checkpoint.checkpoint(
        policy_checkpoint.GITHUB_ISSUE_LABEL, "remove", issue_url, {"label": label},
        metadata={"label": label},
    ))
    _run(["gh", "issue", "edit", issue_url, "--remove-label", label])


async def poll(
    label: str = DEFAULT_LABEL,
    dry_run: bool = False,
    max_issues: int = DEFAULT_MAX_ISSUES,
) -> PollResult:
    """Run one poll cycle. Returns how many issues were started vs failed.

    At most ``max_issues`` *known-service* issues are dispatched per cycle
    (``max_issues <= 0`` disables the cap). Any beyond the cap keep their label
    and are picked up by a later cycle.
    """
    refs = search_labeled_issues(label)
    if not refs:
        print(f"No open issues labelled '{label}' — nothing to do.")
        return PollResult(started=0, failures=0)

    # The --max-issues cap bounds the number of Argo submissions a single
    # tick can fan out into. Apply it only to known-service issues: a
    # non-service issue never reaches start_dev_loop_workflow (it is
    # reported and its label kept for the operator), so capping the raw
    # search result would let a wall of mislabelled non-service issues starve
    # a valid one out of every cycle.
    service_refs = [r for r in refs if r.repo in SERVICES]
    other_refs = [r for r in refs if r.repo not in SERVICES]

    # Actor gate, before the dependency gate and the cap, so an issue no
    # maintainer asked for neither consumes the budget nor costs a body read.
    actors: dict[str, str] = {}
    unknown_actor = 0
    trusted_refs: list[IssueRef] = []
    for r in service_refs:
        verdict = label_actor_verdict(r, label)
        if verdict.trusted:
            actors[r.url] = verdict.login
            trusted_refs.append(r)
            continue
        if verdict.trusted is None:
            unknown_actor += 1
            print(f"FAIL: {r.full_repo}#{r.number} label actor unknown ({verdict.reason}) — '{label}' kept for retry.")
            continue
        print(f"REFUSED: {r.full_repo}#{r.number} {verdict.reason} — not dispatched.")
        if dry_run:
            print(f"[dry-run] would remove '{label}'")
            continue
        try:
            remove_label(r.url, label)
            print(f"  removed '{label}' label")
        except Exception as e:  # noqa: BLE001 - the refusal stands either way
            print(f"WARN: could not remove '{label}' from a refused issue: {e}")
    service_refs = trusted_refs

    # Dependency gate (#290), BEFORE the cap so blocked issues do not consume
    # the budget and a blocked head of the queue cannot starve the rest. A
    # blocked issue keeps its label and is retried on a later cycle.
    blocked: list[tuple[IssueRef, str]] = []
    ready: list[IssueRef] = []
    for r in service_refs:
        reason = dependency_block_reason(r)
        if reason:
            blocked.append((r, reason))
        else:
            ready.append(r)
    service_refs = ready
    for r, reason in blocked:
        print(f"BLOCKED: {r.full_repo}#{r.number} {reason} — '{label}' kept, not dispatched this cycle.")

    if max_issues > 0 and len(service_refs) > max_issues:
        # The dropped issues keep their label (they are never passed to
        # start_dev_loop_workflow / remove_label below), so the next cycle
        # picks them up.
        print(
            f"WARN: {len(service_refs)} dispatchable issue(s) labelled "
            f"'{label}' found — capping this cycle at --max-issues={max_issues}; "
            f"the remaining {len(service_refs) - max_issues} keep their label "
            f"for the next cycle."
        )
        service_refs = service_refs[:max_issues]

    # Non-service issues first so a misconfiguration surfaces at the top of
    # the log, then the capped dispatchable issues.
    refs = other_refs + service_refs
    print(f"Found {len(refs)} issue(s) labelled '{label}':")
    for ref in refs:
        print(f"  - {ref.full_repo}#{ref.number}")

    # Connect once per cycle, not once per issue — reused across every
    # start_dev_loop_workflow call below. Checked up front, before the
    # per-issue loop, so a Temporal-frontend outage is a genuine GLOBAL
    # failure (raises SystemExit, non-zero exit) rather than N identical
    # per-issue soft failures that would leave the CronWorkflow green.
    # Skipped entirely for dry-run (side-effect-free preview) and when there
    # is nothing dispatchable this cycle (no point requiring connectivity).
    client = None
    if not dry_run and service_refs:
        try:
            client = await connect()
        except Exception as e:
            raise SystemExit(f"Could not connect to Temporal — {e}") from e

    started = 0
    failures = unknown_actor
    for ref in refs:
        print(f"\n=== {ref.full_repo}#{ref.number} ===")

        known_service = ref.repo in SERVICES

        # dry-run is a side-effect-free preview: it neither starts a
        # workflow nor relabels.
        if dry_run:
            if known_service:
                wf_id = workflow_id_for(ref.url)
                print(f"[dry-run] would start/attach {wf_id} and remove '{label}'")
            else:
                print(
                    f"[dry-run] would skip — {ref.repo} is not a known "
                    f"service (config/settings.py SERVICES)"
                )
            continue

        if not known_service:
            # A label on a repo the pipeline can't build. Leave the label so
            # the operator notices, rather than silently dropping the request.
            print(
                f"WARN: {ref.repo} is not a known service "
                f"(config/settings.py SERVICES) — skipping, label kept."
            )
            failures += 1
            continue

        try:
            handle = await start_dev_loop_workflow(ref.url, client=client, label_actor=actors.get(ref.url))
        except WorkflowAlreadyStartedError:
            # A prior DevLoopWorkflow for this issue already ran to
            # SUCCESSFUL completion (ALLOW_DUPLICATE_FAILED_ONLY rejects
            # id-reuse only against a run that succeeded) — this issue has
            # been handled by the pipeline once; a re-added label is not a
            # new request. Not a failure: drop the label like any other
            # handled issue. A failed run does NOT land here: it restarts,
            # which is how an operator retries after fixing the cause.
            print(f"OK (already handled): {workflow_id_for(ref.url)} already ran to completion")
        except Exception as e:  # noqa: BLE001 — surfaced as a per-issue failure, label kept for retry
            print(f"FAIL: could not start workflow for {ref.url}: {e} — label kept for retry")
            failures += 1
            continue
        else:
            print(f"OK: started/attached {handle.id} (run_id={handle.result_run_id})")
            started += 1

        try:
            remove_label(ref.url, label)
            print(f"  removed '{label}' label")
        except policy_checkpoint.PolicyRefused as e:
            # The checkpoint refused the label removal (#197): the label stays,
            # so, as with a failed write below, the next cycle re-dispatches
            # (a no-op against the running workflow). Counted as a failure so
            # the refusal is visible rather than silently repeated.
            print(f"FAIL: workflow started but '{label}' label removal was refused: {e}")
            failures += 1
        except subprocess.CalledProcessError as e:
            # The workflow IS started, but the label is still on the issue —
            # so the next cycle re-dispatches it (harmless no-op via
            # id_conflict_policy=USE_EXISTING while it's running, but noisy,
            # and once it succeeds ALLOW_DUPLICATE_FAILED_ONLY turns every
            # subsequent cycle into a logged failure). Count it as a failure so a broken
            # label-write permission surfaces instead of silently repeating.
            print(
                f"FAIL: workflow started but '{label}' label removal failed "
                f"({e.stderr or e}) — fix the token's label-write permission "
                f"or the next cycle repeats."
            )
            failures += 1

    return PollResult(started=started, failures=failures)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Issue-poller — start a DevLoopWorkflow for every `agents:intake`-labelled issue"
    )
    ap.add_argument(
        "--label",
        default=DEFAULT_LABEL,
        help=f"Issue label to scan for (default: {DEFAULT_LABEL})",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="List matching issues only; don't start workflows or relabel",
    )
    ap.add_argument(
        "--max-issues",
        type=int,
        default=DEFAULT_MAX_ISSUES,
        help=(
            f"Max issues to dispatch per cycle (default: {DEFAULT_MAX_ISSUES}; "
            "0 disables the cap). Bounds how many Argo submissions a single "
            "tick can fan out into; capped-out issues keep their label and "
            "are handled by a later cycle."
        ),
    )
    args = ap.parse_args()
    if args.max_issues < 0:
        ap.error("--max-issues must be >= 0 (use 0 to disable the cap)")

    result = asyncio.run(poll(
        label=args.label,
        dry_run=args.dry_run,
        max_issues=args.max_issues,
    ))

    print("\n=== Poll summary ===")
    print(f"  {result.started} issue(s) started.")
    if result.failures:
        # Per-issue failures are expected and retryable (the label is kept).
        # Surface the count but exit 0 so the CronWorkflow does not flap on a
        # single malformed issue or a broken label-write permission on one
        # issue.
        print(f"  {result.failures} issue(s) failed — labels kept, will retry next cycle.")
    else:
        print("  all matching issues handled.")

    sys.exit(0)


if __name__ == "__main__":
    main()
