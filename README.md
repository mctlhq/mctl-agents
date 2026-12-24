# mctl-agents

Multi-agent system for the mctl platform. Each service has its own owner
agent, which:
- reads sources (changelogs, GitHub releases, CVEs, metrics from the mctl MCP)
- drops findings into `inbox/`
- writes up top proposals in `proposals/<slug>/{requirements,design,tasks}.md`

A mentor agent aggregates proposals and produces a weekly digest.

## Structure

```
agents/
├── mctl-web/                  # one agent = one service
│   ├── CLAUDE.md              # agent role and boundaries
│   ├── .claude/
│   │   ├── skills/            # reusable skills
│   │   └── agents/            # sub-agents (researcher, analyst, spec-writer)
│   ├── context/               # architecture, ADRs, current version
│   ├── inbox/                 # raw researcher findings
│   └── proposals/             # finalized spec-driven proposals
├── _mentor/                   # platform mentor
│   ├── CLAUDE.md
│   └── digest/                # weekly digests
config/
└── settings.py                # SERVICES, mctl MCP URL
orchestrator/
├── auth.py                    # OAuth OR API key
├── run_service_agent.py       # run a service agent
├── run_mentor.py              # run the mentor
└── run_all.py                 # run everything in parallel + mentor
```

## Auth: two modes

The code works the same way with either an OAuth token (your Claude Pro/Max
subscription) or an API key (Console billing). The choice is automatic:

- if `CLAUDE_CODE_OAUTH_TOKEN` is set, it's used (personal use, prototyping)
- otherwise `ANTHROPIC_API_KEY` is used (production)

Get an OAuth token:
```bash
npm install -g @anthropic-ai/claude-code
claude setup-token   # opens a browser, gives you sk-ant-oat01-...
```

## Running it

```bash
uv sync            # installs from uv.lock, including the dev group (pytest)
cp .env.example .env
# edit .env: set either CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY,
# plus MCTL_TOKEN for access to https://api.mctl.ai/mcp

# `uv sync` creates .venv but doesn't put it on PATH — `uv run` (or
# `source .venv/bin/activate`) is what actually uses the locked interpreter.

# one agent
uv run python -m orchestrator.run_service_agent mctl-web

# mentor
uv run python -m orchestrator.run_mentor

# everything, all at once
uv run python -m orchestrator.run_all

# issue-driven: turn a GitHub issue into a proposal
uv run python -m orchestrator.run_issue_investigator \
    --issue-url https://github.com/mctlhq/mctl-telegram/issues/123
```

## Architecture

The proactive R&D pipeline runs in three tiers. Each tier is a
deterministic Python module under `orchestrator/` that delegates
language-y judgement to a Claude sub-agent prompt. Status is tracked
on disk in `platform-gitops/agents-state/<svc>/proposals/<slug>/.status.yaml`,
which the workflows commit back to gitops `main` so the whole pipeline
is observable from `git log`.

```
researcher / analyst / spec-writer  (Tier 1: per-service rotation)
        |                                  run_issue_investigator.py
        |                              (issue-driven entry, on demand)
        |                                          |
        v                                          v
   proposals/<slug>/{requirements,design,tasks}.md  (status: proposed)
        |  (approve: DevLoop-сигнал / mctl-agents-approve → status: accepted)
        v
   run_implementer.py  (Tier 2)  -->  feat/agents-<slug> + open PR
        |                              status: implemented, pr: <url>
        v
   run_shepherd.py  (Tier 3)  -->  drives the PR to merge
                                   status: merged | rejected | review-stuck
```

### Issue-driven entry — investigator

The proactive Tier 1 rotation is not the only way a proposal is born.
`orchestrator/run_issue_investigator.py` takes a **GitHub issue** (a
human-filed feature request) and converts it into the same
`proposals/<slug>/` triplet:

1. Parses `--issue-url`, reads the issue via `gh issue view`.
2. Derives a deterministic slug `issue-<N>-<kebab-title>` and an
   idempotency guard: a proposal already past `proposed` is left alone.
3. Clones the target repo read-only so the agent can ground the design
   in real code, then runs the investigator sub-agent prompt.
4. Writes `.status.yaml` with `status: proposed` plus a `source` block
   linking back to the issue, and comments the proposal link on the issue.

The proposal then follows the normal path: a human approves it (the
DevLoopWorkflow's `approve()` signal submits the `mctl-agents-approve`
CWFT, which commits the `proposed → accepted` flip to gitops; outside a
DevLoop the same operation can be run directly), Tier 2 implements it,
and the PR carries `Closes <repo>#<N>`
(read from the `source` block) so the issue auto-closes on merge. A spike
issue, or one the implementer cannot classify, gets `Refs <repo>#<N>`
instead, so the owner records the verdict before closing it (#763).
Triggered on demand — by the `mctl_trigger_issue` MCP tool or an operator
submitting the `mctl-agents-investigate` workflow.

#### Directive comments

A comment can trigger an investigation without an operator running the
`mctl_trigger_issue` dispatch by hand (mctlhq/mctl-agents#417, #799):

```
@MCTL investigate
@MCTL reinvestigate
```

The `agents:intake` label starts a loop only when the newest `labeled` event
for it is by an account with `write`, `maintain` or `admin` permission on the
repository, or by a bot listed in `MCTL_INTAKE_TRUSTED_BOTS` (default
`mctl-agents[bot],github-actions[bot]`). An issue form applies its labels for
any author, so the label alone does not say who asked. A label from anyone
else is removed and the issue is not dispatched; the verified account is
recorded in the loop's start memo (`requested_via: label`).

`investigate` starts the issue's `DevLoopWorkflow` (the same start the
`agents:intake` label uses, with the commenter recorded as requester) on an
issue that has no proposal and no running or completed loop. It also works on
a fresh issue: besides the issues of existing proposals, the scan lists each
`SERVICES` repository's recent issue comments (lookback
`MCTL_DIRECTIVE_LOOKBACK_HOURS`, default 72; `MCTL_DIRECTIVE_FRESH_ISSUES_ENABLED=false`
turns this pass off). Investigations started this way run one at a time: at
most one per tick, and while any running loop is investigating the comment is
answered with a refusal asking to comment `@MCTL investigate` again once it
finishes. An issue that already has a proposal or loop gets a reply pointing
to `@MCTL reinvestigate`. `reinvestigate` rewrites an existing proposal:

posted as the first thing on its own line (mid-line and quoted mentions do
not count) by an author whose association with the repository is `OWNER`,
`MEMBER` or `COLLABORATOR`. `investigate` and `reinvestigate` are the only
supported verbs — every other imperative-looking word gets an explicit "not a recognised
instruction" reply rather than silence. `orchestrator/
run_issue_directive_poller.py` runs as a second pass of the same 15-minute
`IssuePollWorkflow` tick that drives the `agents:intake` label, and always
replies: naming the Argo workflow it started, or explaining exactly why it
did not (no proposal yet, an ambiguous or non-overwritable proposal, an
unauthorized author, or an unrecognised verb). A reply carries a hidden
`<!-- mctl-directive-ack: ... -->` marker so the same comment is never acted
on twice; asking again is a new comment. The comment path never touches
the `agents:intake` label. `reinvestigate` never starts or signals a
`DevLoopWorkflow` — a parked approval gate stays parked, and the human who
later approves it approves the *rewritten* proposal.

### Tier 2 — implementer

`orchestrator/run_implementer.py` turns an `accepted` proposal into a
real PR:

1. Queries GitHub for the deterministic `feat/agents-<slug>` branch and
   canonical PR. An existing open/merged/closed result is projected into
   `.status.yaml`; the model is not called.
2. If no prior result exists, clones the target sibling repo
   (`mctlhq/<svc>`) to a tmp worktree and creates the result branch.
3. Runs the per-service implementer sub-agent
   (`agents/<svc>/.claude/agents/implementer.md`) with `PROPOSAL_DIR`
   pointing at the gitops worktree. The agent reads the spec and
   commits the minimum viable change; it never pushes.
4. The Python wrapper pushes the branch and opens a PR via `gh pr create`.
5. Flips `.status.yaml` to `status: implemented` with the PR URL. Any
   incomplete/no-commit attempt moves to `needs-triage` and is never
   automatically retried — **except** when the SDK's terminal message
   reports the account's OAuth/API-key usage window was already exhausted
   (`is_error=True, api_error_status=429`, mctl-agents#364): that run never
   got a real turn, so it is classified `rate_limited` instead, left
   `status: accepted`, and re-selected automatically once the recorded
   window resets — no operator action needed. The durable
   `rate_limited: {code, account, rate_limit_type, resets_at, since, ...}`
   block is idempotent (an unchanged observation preserves `since`) and is
   cleared on the next transition that already clears `failure`. A batch
   run that ends rate-limited with no success exits `52`
   (`EXIT_RATE_LIMITED`) and prints one stable stderr line naming the
   account, limit type and reset time; the Tier 3 shepherd treats the same
   condition from `--review-feedback` mode as transient and does not charge
   a review attempt. The optional, non-secret `CLAUDE_OAUTH_ACCOUNT` env var
   labels which account a run is using (falls back to deriving
   `primary`/`secondary` from the active token env var, else `"unknown"`);
   it names no credential. See `orchestrator/rate_limit.py`.

The scheduled workflow processes at most one accepted proposal per run.
There is no unfiltered `--force` mode or automatic second-account retry.
An operator retries by reviewing the failure and moving that one proposal
from `needs-triage` back to `accepted`.

`accepted` is swept, not just processed on request: Temporal's
`implement-sweep-mctl-agents-schedule` (every 15 min, mctl-agents#412) reads
every proposal's committed status from gitops `main`, and submits
`mctl-agents-implement` for any `accepted` proposal that carries no `pr:`,
no unexpired `attempt` lease, no `blocked`/`approval-missing` marker, that
carries explicit execution authorization, whose `updated_at` is older than
the stranding grace period (`IMPLEMENT_SWEEP_GRACE_MINUTES`, default 20),
and whose derived DevLoopWorkflow id is not in the currently-running set.

Execution authorization is a separate, fail-closed question from the
write-time `control.requires_human_approval` check, and is deliberately not
layered on it: an absent `control` block correctly means "this record never
asked for approval" to a writer checking its own write, but it must never
mean "approval not required" to something submitting execution on a record
nobody is watching. Only a verified, non-anonymous `approval.approved_by`
authorizes a sweep submit today (`proposal_state.execution_authorization`);
a separately-defined explicit autonomy policy is the reserved second path
and no policy is defined yet. Provenance of who WROTE a record is not
authorization — a writer allowlist was tried and rejected by the 2026-09-19
product decision on mctl-agents#412, and `ProposalStateRef` no longer
carries `updated_by` at all so one cannot be rebuilt. Unauthorized
proposals are quarantined from execution with their specs untouched and
reported on `ImplementSweepResult.unauthorized` for human triage, under two
distinct reasons: `legacy auto-accepted / unreviewed` (never approved — the
69 `incident-*` records that have sat in `accepted` since August) and
`approved with no recorded approver identity` (a real approval whose path
recorded no approver, fixed by re-approving rather than by triage).

**Operational consequence, measured rather than asserted:** a survey of the
379 `.status.yaml` records on `mctl-gitops` `main` (2026-09-20) found 71
proposals in `accepted`. Of those, 69 carry no `approval` block at all — the
`incident-*` records that have sat in `accepted` since August — and 2 carry a
named approver (`mashkovd`, on `mctl-telegram/issue-591` and
`mctl-agents/issue-418`). So the gate quarantines 69 of 71 and lets 2 through;
it is a near-total but not total stop on the existing backlog.

The anonymous-approver reason is therefore latent rather than observed today:
no current record carries `approved_by: unknown`. It is still reachable,
because `dev_loop` submits the approve CWFT with
`"approver": self._approver or "unknown"` and a payload-less approve signal
lands that same value (mctl-gitops#1206) — so it is reported separately, with
re-approval rather than triage as its remedy. Either way nothing is executed
until an approve path records who approved it; every unauthorized candidate is
reported on `ImplementSweepResult.unauthorized` rather than submitted.

The not-in-the-active-DevLoop-set check is what makes the sweep safe beside a
live DevLoop: `mctl_trigger_approve` and the incident responder's direct
`status: accepted` write both flip a proposal to `accepted` with no owner, and
before this the sweep that used to promote it (an Argo cron) had been suspended
since the Temporal migration — so those proposals sat untouched until a human
ran `mctl_trigger_implementer` by hand. Up to `IMPLEMENT_SWEEP_MAX_SUBMITS`
(default 5) proposals are submitted per tick, scoped to `{service, slug}` on
the same admission queue DevLoopWorkflow's own implement step uses. Every
candidate that survives the scan is logged as
`STRANDED service=... slug=... reason=...`, whether it is submitted, over the
per-tick cap, already being swept, over its pre-start retry budget, or of
unknown budget; proposals the scan itself filtered out are reported in
`StrandedScanResult.skipped` instead, and the quarantined ones additionally
on `.unauthorized`.

Two failure scopes, deliberately different. An unknown active-DevLoop set, a
failed stranding scan or a FAILED budget query each skip the WHOLE tick with a
`skipped_reason`, because none of them can be attributed to one candidate. A
budget the activity declined to read for ONE id — its workflow id falls outside
`[A-Za-z0-9._-]`, so it was refused a visibility query and omitted from the
result rather than returned as zero — skips only THAT candidate, and is
reported on `ImplementSweepResult.unknown_budget`. It is kept apart from
`over_budget` because the remedies differ: an exhausted budget clears when the
Temporal retention window rolls, while a malformed slug fails every tick
forever and needs the slug fixed. The budget query itself is chunked at 100
ids, so an unbounded candidate list cannot get the whole filter rejected on a
path that fails closed, and only each id's 12 most recent runs are read. That
last bound is the one that matters operationally: the failure classes the
budget deliberately does not charge touch no `.status.yaml` field, so during an
outage the candidate is re-derived and a new Failed execution minted every
tick — roughly 480 uncounted executions a day, each re-read on every later
tick. Unbounded work to compute a bounded control value wedges itself one way:
once the cost crosses the activity's timeout the tick fails closed, and the
next tick's input is strictly larger. The count is therefore "pre-start losses
among the last 12 runs", which is all the caller's
`>= MAX_SWEEP_PRESTART_ATTEMPTS` comparison can use anyway — a tolerance of
exactly 9 interleaved uncounted runs, not a guarantee. Bounding the per-run
fetches is not on its own enough: rows come back interleaved by recency, so the
listing is also stopped once every id in a chunk is capped, and unconditionally
at a per-chunk ceiling scaled to the chunk's actual size, and every listed row
heartbeats — including the listing phase itself, so a healthy tick that lists
nothing does not silently inherit the heartbeat deadline in place of the
five-minute one. When that ceiling fires, an id whose Failed executions all
sat beyond the rows walked reads back as `0` rather than being omitted — the
one deliberate exception to "an absent count is not a zero count" above,
because omitting here would be starvation: the listing is most-recent-first
over a stably rebuilt candidate list, so an omitted id would never be counted
on any later tick either. Reporting `0` costs one extra submit instead, which
mints the newest row in the chunk and self-corrects the count within a few
ticks.

An `accepted` proposal whose `control.requires_human_approval` is set but
carries no verified `approval.approved_by` is neither retried nor treated
as a plain skip: `mctl-agents-approve` only performs the `proposed ->
accepted` flip, so it is a no-op on a proposal that is already `accepted`,
and this combination can never run by any supported path
(mctl-agents#349). The implementer classifies it `blocked` (code
`approval-missing`), writes a durable `blocked: {code, since, message,
remedy}` block to `.status.yaml` once (idempotent — unchanged runs leave
the file byte-identical), and a batch whose only proposals are blocked
exits `45` instead of `0` so the condition surfaces on the workflow. The
supported recovery is to re-publish the proposal in `proposed` status,
where the approve flip actually records an approver.

The same module also implements `--review-feedback <path>`, used by
the [Tier 3 shepherd](#tier-3--pr-shepherd) to address code review
findings on an existing PR (no new branch, no new PR; pushes a
follow-up commit on the same head ref).

Both the initial push and every follow-up push carry an `ExecutionClaim`
(ADR-010 phase 2, `docs/adr/010-lifecycle-ownership-contract.md`): a
short-lived mutual-exclusion lease checked immediately before `git push`,
with `--force-with-lease=<branch>:<sha>` as the authoritative fence
underneath it. Below `LIFECYCLE_ROLLOUT_MODE=enforce` the claim is advisory
only. Two lease durations are tunable via env:
`LIFECYCLE_CLAIM_LEASE_SECONDS_IMPLEMENT` (default `7800`, i.e. 130
minutes, the `attempt` lease it replaces) for the initial implement
attempt, and `LIFECYCLE_CLAIM_LEASE_SECONDS_REVIEW` for a
review-remediation follow-up. The review value is a *floor* of `1800`
(30 minutes, one `MERGE_POLL_INTERVAL`) under
`IMPLEMENTER_TIMEOUT_CEILING_SECONDS + 2 x IMPLEMENTER_COMMAND_TIMEOUT_SECONDS`
(mctl-agents#423 — the ceiling, not `IMPLEMENTER_TIMEOUT_SECONDS` alone,
since a CI-remediation or mixed follow-up can widen its own envelope up to
the ceiling before its work class is even known), so the lease outlives the
run it guards: with the stock `1800 + 2 x 300` the computed bound of 2400
wins over the 1800 floor, and raising `IMPLEMENTER_TIMEOUT_CEILING_SECONDS`
raises the lease with it. Both variables are lengthen-only: a value below
the computed lease is refused with a log line and the computed one is used,
so an override can widen a claim but never make it expire under its own run.
`.env.example` ships them commented out all the same. See
`docs/adr/011-execution-budget-contract.md` for the full execution-budget
picture this lease sits inside.

#### Service skills

A target repository can declare stable, repository-specific instructions
(test matrix, generated-file rules, security invariants, build constraints)
for a named mctl agent under `.mctl/skills/`:

```text
.mctl/skills/manifest.yaml
.mctl/skills/<skill-id>/SKILL.md
```

`manifest.yaml` binds skill ids to agent names (`spec.bindings.implementer:
[...]`) and names each skill's file (`spec.skills.<id>.path`). Every read
happens against a pinned target-repository SHA — never the mutable
worktree — and is validated against the agent's tool/permission envelope
before injection (see `docs/resolver-pilot-status.md`'s "Service skills"
section for the full contract, and `orchestrator/service_skills.py`'s module
docstring for the implementation). A target repository can gate its own
`.mctl/skills/**` PRs in CI with:

```bash
python -m orchestrator.service_skills --validate <path-to-clone> [--agent NAME]
```

which resolves against that clone's worktree HEAD and prints every
rejection. Disabled by default per-agent (`spec.serviceSkills.enabled` in
`agents/_manifests/<agent>/agent.yaml`) and globally via
`MCTL_SERVICE_SKILLS=off`.

### Tier 3 — PR shepherd

`orchestrator/run_shepherd.py` drives implementer-opened PRs through
code review iterations and merges them once review is clean and CI
is green. The shepherd is the second half of the proactive pipeline
— without it, `implemented` proposals sit forever waiting for a human
to merge.

**Cron cadence.** Once the companion ClusterWorkflowTemplate lands in
`mctl-gitops`, a `CronWorkflow` runs the shepherd every 30 minutes
with `concurrencyPolicy: Forbid`. Until then, run it on demand:

```bash
# All implemented / review-fixing proposals across every service.
python -m orchestrator.run_shepherd

# A specific PR (the typical local one-shot during development).
python -m orchestrator.run_shepherd --service mctl-web --slug wrangler-cve-0933

# Override the per-tick budget.
python -m orchestrator.run_shepherd --budget 2.00

# Discover-only — no SDK calls, no merges.
python -m orchestrator.run_shepherd --dry-run

# GitHub-first projection repair for every service; no SDK or merge.
python -m orchestrator.run_shepherd --reconcile

# One-shot: fix review findings on a steward-owned repo without merging.
python -m orchestrator.run_shepherd \
    --service mctl-telegram --slug issue-481-idempotency-key-scope --fix-only
```

The local one-shot needs the same env as the implementer: a
`GITHUB_TOKEN` with `repo` write scope on `mctlhq/*` (used by `gh
api` and `gh pr merge`) and either `CLAUDE_CODE_OAUTH_TOKEN`
(Pro/Max) or `ANTHROPIC_API_KEY` for the SDK call that summarises
codex findings. See `.env.example` for the full list.

**Per-service ownership modes.** PR lifecycle ownership is split by repo
*and* by stage. `_service_mode(service)` resolves one of three modes:

- **full** (default) — discover, review, fix and merge.
- **fix-only** (`SHEPHERD_FIX_ONLY_SERVICES`, or every proposal in a run
  started with `--fix-only`) — discover, review and push follow-up
  commits, but `decide()` returns `defer-merge` instead of `merge`; merge
  is left to another PR lifecycle (e.g. `mctl-claude-remote`'s
  pr-steward). A service listed in both `SHEPHERD_FIX_ONLY_SERVICES` and
  `SHEPHERD_SKIP_SERVICES` resolves to fix-only (with a `warn:` line),
  so a gitops rollout that adds the new variable before removing the old
  one converges to the intended behaviour.
- **skip** (`SHEPHERD_SKIP_SERVICES`) — discover nothing; the service is
  owned end-to-end by another PR lifecycle.

**Merge-approval gate** (`SHEPHERD_MERGE_APPROVAL_SERVICES`, mctl-agents#519,
[ADR 016](docs/adr/016-shepherd-merge-approval.md)) is orthogonal to the
modes above: a listed service still resolves to full, but when
`MCTL_POLICY_MERGE_APPROVAL=require` is also set the shepherd defers its
merge (`defer-merge`, owner `devloop-workflow`) and `DevLoopWorkflow`'s
merge watch performs it as a human-approved Temporal activity. Both
variables must be set on the shepherd CWFT **and** on the control-queue
worker: set on the shepherd alone, it defers while the worker's activity
answers `merge_gate_disabled`, so nothing merges and the only signal is the
shepherd's `MERGE_GATED` line.

**Agent-definition gate** (mctl-agents#470,
[ADR 016 amendments 1 and 2](docs/adr/016-shepherd-merge-approval.md)) is
keyed on what the PR changes, not on the service, and no variable turns it
off. A PR that changes a path under `agents/` or
`platform-gitops/agent-platform/` — or whose changed paths could not be
read in full (unreadable, or more than 100 files) — is never merged by
automation without a human decision: the merge is decided under its own
policy rule, `github-pr-merge-agent-definition` (`REQUIRE_APPROVAL`), which
blocks while `MCTL_POLICY_APPROVALS` is unset. The shepherd prints one
`MERGE_NEEDS_HUMAN pr=... head=...` line per head, records
`merge_needs_human` / `merge_needs_human_head` in `.status.yaml`, and keeps
returning `defer-merge` without charging anything. To finish such a PR,
review it and merge it by hand; the next tick flips the proposal to
`merged`. `merge_needs_human` says why: `agent-definition` when a protected
path was seen, `changed-paths-truncated` or `changed-paths-unreadable` when
the gate only failed closed. `agents/` is the manifests
(`agents/_manifests/`) and every runtime prompt file a manifest declares as
a `file:` or `glob:` source (`agents/*/CLAUDE.md`,
`agents/*/.claude/agents/*.md`, `agents/*/.claude/skills/**`,
`agents/*/context/**`), so a prompt-only PR waits for a human as well. Not
covered: the `inline:` prompt templates, which live in
`orchestrator/run_*.py` next to the runner code, and a target repository's
own `CLAUDE.md`.

`NEVER_MERGE_SERVICES` (currently `{"mctl-academy"}`) is a code
constant, not an env var: such a service never resolves to full, and
`merge_pr()` independently refuses to merge it — content publication
stays gated on a human CODEOWNER regardless of environment or
`--fix-only`.

**State machine.** Normal mode drives proposals in
`{implemented, review-fixing, in-progress}`. Missing PR URLs are recovered
from GitHub before the decision loop. Reconcile mode additionally repairs
`accepted`, `error`, `review-stuck`, `needs-triage`, and terminal drift without
reviewing, fixing, or merging a PR.

The merge gate is the UNION of two independent blocker sources
(mctlhq/mctl-agents#411): semantic review findings from the gating bots, and
failing REQUIRED checks on the PR's current head, read by
`orchestrator/ci_checks.py::read_required_checks`. A clean review no longer
merges a PR whose required `lint`/typecheck/test check is red.

```python
def decide(pr, codex_review, *, fix_only=False, ci=None):
    if pr.merged:
        return "flip-to-merged", pr.merge_commit
    if pr.closed_unmerged:
        return "flip-to-rejected", pr.close_comment_or_default
    if pr.is_draft or not codex_review.has_responded:
        return "wait", None
    findings = codex_review.findings_p1_p2(at=pr.head_sha)
    checks = ci.actionable if (ci and ci.known) else []
    if findings or checks:
        return "address-review", Blockers(findings, checks)
    if ci and ci.known and ci.infrastructure:
        return "ci-infra", list(ci.infrastructure)
    if ci and not ci.known:
        return "ci-unknown", None
    if ci and ci.known and ci.pending:
        return "wait", None
    if pr.merge_state_status not in {"CLEAN", "HAS_HOOKS", "UNSTABLE"}:
        return "wait", None
    if not pr.checks_green:
        return "wait", None
    return ("defer-merge", None) if fix_only else ("merge", None)
```

Decisions:

- **wait** — codex still reviewing, draft PR, a required check still
  QUEUED/IN_PROGRESS, or merge state blocked. Leave `.status.yaml`
  alone; next tick re-evaluates.
- **address-review** — codex left P1/P2 findings on the current head
  SHA, and/or a required check failed on it in a way classified as
  actionable (see below). Build a JSON bundle via the shepherd
  sub-agent (`agents/_shepherd/shepherd.md`) for the findings, append
  the CI blocker records deterministically (never through the SDK),
  persist the bundle to a temp file, and fork
  `run_implementer.py --review-feedback <path>` so it pushes a
  follow-up commit on the existing branch. Unchanged by fix-only mode
  — this is the stage the shepherd keeps for steward-owned repos.
- **ci-infra** — the only current-head blockers are required checks
  classified as non-actionable infrastructure failures (cancelled,
  timed out, runner lost, ...). Re-runs the failing workflow run(s) via
  `gh run rerun --failed`, bounded per head SHA by
  `SHEPHERD_CI_INFRA_RERUN_MAX` (default 2). Never charges
  `review_attempts` — the proposal is blameless.
- **ci-unknown** — the required-check probe failed (API error,
  malformed response, a truncated contexts page). Fails closed: no
  merge/defer-merge this tick. Tracked on `ci_probe_failures`, cleared
  by any successful probe.
- **merge-state-unknown** — everything else says merge (review clean,
  checks green, settle window passed), but GitHub reports
  `mergeStateStatus` as `UNKNOWN` (mctl-agents#633). Never merges.
  Tracked per head SHA on `merge_unknown_ticks`; after
  `SHEPHERD_MERGE_UNKNOWN_MAX` consecutive ticks (default 4) the
  proposal flips to `review-stuck` with a blameless note, so the loop
  ends instead of waiting silently. Cleared by any tick that reads a
  known state. Not used for fix-only services.
- **merge** — codex clean, no required check failing, merge state
  mergeable, and the service is not fix-only or in
  `NEVER_MERGE_SERVICES`. Calls
  `gh pr merge --merge --delete-branch --match-head-commit <SHA>` so
  a push that lands between review and merge cannot smuggle
  unreviewed code through. On HEAD-SHA mismatch we fall back to
  `wait` and the next tick re-evaluates. A PR that changes agent
  definitions is not merged here: see the agent-definition gate above
  (the tick reports `defer-merge`).
- **defer-merge** — codex clean, no required check failing, merge
  state mergeable, but the service is in fix-only mode: merge is
  owned by another PR lifecycle. Records `merge_owner: pr-steward` in
  `.status.yaml` (via the change-only writer, so repeated ticks
  produce no new gitops commit) and leaves `status` untouched.
  `merge_pr()` is never called.
- **flip-to-merged** — human (or the steward) merged the PR out of
  band. Record `merge_commit` and flip the proposal to terminal
  `merged`; clears `merge_owner` if it was set.
- **flip-to-rejected** — human closed without merging. Flip to
  terminal `rejected` with the close comment in `notes:`; clears
  `merge_owner` if it was set.

**Required-check classification.** `SKIPPED` and `NEUTRAL` are not
blockers at all — GitHub does not gate required-check mergeability on
either, so they are discarded before classification and never reach the
remediation loop (this repo emits skipped required checks routinely). Each
*remaining* failing required check is classified `actionable` or
`infrastructure`: `CANCELLED`, `TIMED_OUT`, `STALE`, `ACTION_REQUIRED` and a
startup failure are always infrastructure; a genuine `FAILURE` with file/line-anchored
annotations (exactly what `mypy`/`ruff` produce) is actionable; a `FAILURE`
with no annotations is infrastructure only if the failure text matches a
known infra signature (runner lost, rate limited, out of disk, ...) —
otherwise it defaults to actionable, because handing the implementer a real
defect it cannot fix costs one of five attempts, while silently filing a
real defect as infrastructure restores the exact silent wedge (#409) this
mechanism exists to remove. A required check that is failing but NOT
required to pass (advisory) never enters the blocker set. Staleness is
enforced at the source: only check/status contexts observed on `pr.head_sha`
itself are ever read.

**Review-attempt cap.** The outer loop tracks `review_attempts:` in
`.status.yaml`. After five consecutive `address-review` ticks without
resolving the current-head blocker set — review findings, failing
required checks, or both — the next tick flips the proposal to
`status: review-stuck` (terminal) instead of forking the implementer
again; the note enumerates what is still unresolved, by reviewer and by
check name. The pure `decide()` function does not see the counter — it
stays trivially testable with hand-built fixtures.

**Bot signals.**

- `claude[bot]` — the primary reviewer. It alone drives
  `has_responded`, anchored to `pr.head_sha` (review with matching
  `commit_id`, line-anchored comment with matching `commit_id`,
  top-level "No P1/P2 findings" comment newer than
  `head_pushed_at`, or `+1` reaction on a `@claude review` trigger
  newer than `head_pushed_at`). Any signal predating the head push
  is ignored. Its P1/P2 findings gate the merge.
- `chatgpt-codex-connector[bot]` (Codex Review) — second **gating**
  signal for findings only (#67): its P1/P2 on the current head
  route to `address-review` exactly like claude's, but its
  presence/absence never drives `has_responded` — the connector's
  trigger is best-effort and does not fire on every push, so a PR
  must never wait on it.
- `copilot-pull-request-reviewer[bot]` — observed only. Findings
  ride along to the per-tick operator log so they are visible
  without gating the merge.

**Tests.** `pytest tests/test_run_shepherd.py` covers every branch
of `decide()`, the head-SHA anchor on stale findings, the
`MAX_REVIEW_ATTEMPTS` outer-loop cap, and end-to-end happy + loop
paths driving `process_one()` against a real `tmp_path` worktree
fixture with the GitHub API + implementer subprocess mocked at the
module boundary.

**Adopted PRs (mctlhq/mctl-agents#334).** A pull request opened by hand — or
by any tool that is not `run_implementer.py` — has no proposal on disk, so
`_discover_refs` cannot see it even when a gating bot leaves a blocking
P1/P2 finding on it. `orchestrator/pr_adoption.py` adds a second, lightweight
durable record beside `proposals/`: a `PRRef` written to
`agents-state/<service>/adopted-prs/pr-<number>/.prref.yaml`, which the
existing `process_one` / `run_implementer --review-feedback` path then
drives exactly like a proposal's PR.

The whole feature is default-off and inert until an operator sets both:

- `SHEPHERD_ADOPT_PRS` (default `false`) — the master switch. `--adopt-prs`
  forces it on for a single local run.
- `SHEPHERD_ADOPT_REPOS` (default empty) — the allowlist of repos eligible
  for adoption. Empty means nothing is adoptable even with the switch on.
- `SHEPHERD_ADOPT_MAX_PRS_PER_TICK` (default `1`) — bound on adoption
  records processed per tick, so the loop stays bounded regardless of how
  many blocking-finding PRs a repo has open.

A candidate PR is adopted only when it is same-repository (never a fork),
its head branch is not the implementer's own `feat/agents-*` prefix, no
proposal already owns it, no live `DevLoopWorkflow` owns it, the service
does not resolve to `SKIP`, and — when the lifecycle ownership rollout is at
least `observe` — the ownership store admits this shepherd. An adoption
record is **always `FIX_ONLY`**: `decide()` can only ever return
`defer-merge` for it, `merge_pr()` is never reached, and adoption therefore
grants remediation, never merge authority (mctlhq/mctl-agents#344).

**Durability caveat.** The shepherd ClusterWorkflowTemplate in `mctl-gitops`
stages only `proposals/**` into its gitops commit today; `adopted-prs/**`
lands separately in `mctlhq/mctl-gitops#1278`. Until that PR merges, every
`.prref.yaml` this feature writes lives only in the pod's gitops worktree
and is discarded at the end of each tick — `review_attempts`,
`harness_failures` and `refusals` reset to zero every run. The shepherd
prints a startup warning naming both facts whenever adoption is enabled.
Do not enable `SHEPHERD_ADOPT_PRS` in production until both PRs are merged.

### Usage-collector

`orchestrator/run_usage_collector.py` is a model-free periodic sweep — not
part of the three-tier pipeline above — that pulls the reviewer stage's
model-usage records into the ledger from inside the cluster
(mctlhq/mctl-agents#506, ADR-012). The reviewer (`claude-review.yml` in
GitHub Actions, mctlhq/.github#126) does not run inside mctl-agents and
cannot post its usage directly: the ingest endpoint's writer credential must
not become a secret in every caller repository. Instead the reviewer
publishes a `model-usage-records` workflow artifact, and this collector:

```bash
# One sweep over every mctlhq/<svc> in config.settings.SERVICES.
python -m orchestrator.run_usage_collector

# Preview only — discovers and downloads, posts nothing, no writer token needed.
python -m orchestrator.run_usage_collector --dry-run

# A one-shot backfill covering the full 90-day artifact retention window.
python -m orchestrator.run_usage_collector --lookback-days 90
```

lists each repository's in-window `model-usage-records` artifacts, downloads
them (bounded, binary-safe), projects each candidate record onto the
ADR-012 field allowlist — dropping any `id`, cost field or unrecognised
key — and POSTs the survivors to mctl-api, chunked to its ingest limits. It
mints no record id (mctl-api derives one from `(session_id, result_uuid,
model_key)` and rejects a supplied one that disagrees) and keeps no cursor:
re-collecting the same artifact is a no-op because the ledger's
insert-or-ignore dedupes on that derived id, which is what makes a widened
`--lookback-days` backfill safe rather than a double count. It issues only
`gh api` `GET` calls — no GitHub write of any kind.

Not yet scheduled: this proposal ships the code and
`docs/operations/usage-collector.md`'s CronWorkflow manifest, but applying
that manifest to `mctl-gitops` is an owner step, not performed here.

### Context evaluation

`orchestrator/context_eval.py` scores a sealed `ContextSnapshot`'s retrieval
quality (mctlhq/mctl-agents#526, ADR 015) — a second, independent
measurement of what the investigator's context assembly (`orchestrator/
context_assembly.py`, the "Context assembly pilot" block above) actually
selected, never of what the model then did with it (#60 stays separate).
Pure and stdlib-only: no network, no filesystem, no clock read, no env
var — every timestamp is a parameter, and it never grants, blocks or
authorizes anything (ADR 009 sec. 5/6, ADR 014).

**Enabling live emission.** Set `ISSUE_INVESTIGATOR_CONTEXT_EVAL=on`
alongside `ISSUE_INVESTIGATOR_CONTEXT_MODE=shadow` (or `on`) — unset or
anything but `on` prints nothing and changes no other investigator output.
One extra line appears right after the existing assembly line:

```
[context] context_assembly={...}
[context] context_eval={...}
```

Evaluation is strictly best-effort: a metric bug can never fail an
investigation that would otherwise have succeeded, in every context mode
including `on` (unlike assembly itself, which propagates a failure in
`on` because a sealed snapshot must never describe a prompt that was not
actually built).

**Reading a `context_eval=` line.** `verdict` is `"evaluated"` or
`"hash-mismatch"` (identity failed; `metrics` is `null` and `mismatch_fields`
names the disagreeing fields — no metrics are computed at all on a
mismatch). `identity` names the strategy, its version, the ranker (when
any), the evaluator's own version, and the strategy version's catalog
identity (mctlhq/mctl-agents#472's `contentHash`/`implementationHash`).
`metrics` holds ADR 015 sec. 2's table: `selected_precision`/
`useful_recall`/`f1` are `null` on a live record (there is no ground truth
in production — labels live only in the fixture corpus), `stale_rate`,
`duplicate_rate`, `noise_rate`, byte/token-estimate counts, and
`coverage_by_kind`. `outcome` is `null` on a live record — the outcome is
not knowable yet.

**Running the replay CLI.** Score an already-sealed snapshot, read-only, no
rerun of the investigation, no writer token:

```bash
# The newest we_-prefixed execution that carries a stored snapshot.
python -m orchestrator.run_context_eval --work-item wi_...

# Exactly one execution.
python -m orchestrator.run_context_eval --work-item wi_... --execution we_...
```

It issues no write of any kind (no seal, no POST, no `.status.yaml` update,
no gitops commit) and prints one `context_eval=<json>` line with
`evidence_kind: "stored-replay"`, `capability_calls: 0` (it describes the
assembly being scored, which ran long ago) and a separate
`replay_store_reads` counting this CLI's own reads. It exits non-zero with a
named reason for an absent work item, a snapshot-less execution, or an
undecodable stored document, and never prints the stored document itself.

**Regenerating the baseline.** `tests/fixtures/context_eval/` holds 7 curated
cases and a committed `baseline.json` scored under both strategies through
the real pipeline. The suite (`tests/test_context_eval.py`) fails on any
metric drift, naming the case, the strategy and the metric. Regenerating is
a deliberate, explicit step — never a side effect of a normal test run or of
CI:

```bash
uv run python -m tests.test_context_eval --regenerate            # every case
uv run python -m tests.test_context_eval --regenerate 02-stale-source
```

**What #472 requires.** mctlhq/mctl-agents#472's production promotion path
(`docs/adr/019-context-strategy-release-contract.md`) reads this module's
`assess_evidence(...)` to decide whether the evidence in front of it is
`fresh`, `missing`, `stale`, `mismatched` or `insufficient-observations` —
never `fresh` for `evidence.kind = "none"`, by construction. The freshness
window (7 days) and minimum observation count (3) are ADR 019's v1
promotion policy constants, exported as `ADR019_V1_FRESHNESS_WINDOW_SECONDS`
/ `ADR019_V1_MIN_CONSECUTIVE_OBSERVATIONS`; there is no environment variable
for either, so changing them is an ADR 019 amendment, never a runtime knob.
`assess_evidence` only reports a status — deciding that `fresh` permits a
production promotion is mctlhq/mctl-agents#528's.

### Context strategy release

`orchestrator/context_release.py` and `tools/context_release.py` (mctlhq/
mctl-agents#472, ADR 019) are the release lifecycle around a context
strategy: publish an immutable, content-pinned version, promote it into a
per-(agent, environment) binding, and roll back to an exact prior revision —
all as reviewed git commits, never a side effect of a metric crossing a
threshold. This section runs the whole ladder end to end with no code
reading: publish -> promote-to-shadow -> soak -> promote-to-production ->
roll back, plus the one-variable break-glass.

**1. Publish a version.** Computes `implementationHash` (a sha256 over the
declared implementation files) and `contentHash` (over the document's own
canonical JSON) from the code in this commit:

```bash
uv run python tools/context_release.py publish --strategy trust-freshness-ranked --version 1.1.0
```

**2. Promote to shadow (the candidate).** `shadow` is evidence-free —
`evidence.kind: none` and a recorded reason are enough, exactly as today:

```bash
uv run python tools/context_release.py promote --agent issue-investigator --environment shadow \
    --strategy trust-freshness-ranked --version 1.1.0 --promoted-by "$(git config user.name)" \
    --reason "candidate for the next soak"
```

**3. Soak — the ONLY source of production evidence.** Run the production
investigator with `CONTEXT_RELEASE_ROLLOUT_MODE=observe` and
`ISSUE_INVESTIGATOR_CONTEXT_EVAL=on`. At `observe`, the shadow binding's
strategy runs as a second, **non-authoritative** pass over the same
candidate list — the default strategy stays authoritative, and the
candidate never reaches the prompt, the sealed `snapshot`, `rendered`, or
the work-item store. Each such investigation prints two
`[context] context_eval=` lines: the authoritative one (`evidence_kind:
"live"`) and one more for the candidate (`evidence_kind:
"observe-candidate"`, its own `execution_ref`, never a borrowed
`store_ref`). **Making the candidate authoritative — a binding at
`enforce`/`only`, or setting `ISSUE_INVESTIGATOR_CONTEXT_STRATEGY` to it —
produces no soak evidence and is itself a production change; it is not a
shortcut to a promotion.** The soak gate requires >= 3 consecutive
`observe-candidate` observations from 3 **distinct** executions of the
exact strategy/version/`contentHash`/`implementationHash` being promoted,
the newest at most 7 days old, with no `hash-mismatch` verdict among them —
`ADR019_V1_MIN_CONSECUTIVE_OBSERVATIONS`/`ADR019_V1_FRESHNESS_WINDOW_SECONDS`
in `orchestrator/context_eval.py`, changed only by amending ADR 019.

**4. Build the evidence file.** Collect the `observe-candidate`
`context_eval=` JSON payloads from the Argo workflow log archive (retries of
one execution count once; three retries of one execution are still one
observation), one per line (a bare JSON array is also accepted):

```bash
# soak-evidence.jsonl: one context_eval= payload per line
```

**5. Inspect the evidence before opening a PR.** `--dry-run` writes
nothing and is also the documented "inspect the evidence" command — no
second subcommand:

```bash
uv run python tools/context_release.py promote --agent issue-investigator --environment production \
    --strategy trust-freshness-ranked --version 1.1.0 --promoted-by "$(git config user.name)" \
    --reason "3 clean observe-mode soak runs" --evidence-kind context-eval \
    --evidence-ref "argo-workflow-logs://issue-investigator/soak-2026-09" \
    --evidence-evaluator-version 1.0.0 --evidence-file soak-evidence.jsonl --dry-run
```

prints `gate: status=... reason_code=... observations=... newest_age_seconds=...
window_seconds=... minimum_observations=...` and writes nothing.

**6. Promote to production.** Drop `--dry-run`; the CLI writes the new
revision, which a human reviews and merges like any other catalog change —
passing the gate authorises a PR, it never performs one. The written
revision's `evidence` block records `kind: context-eval`, `ref`,
`evaluatorVersion`, the newest counted observation's `observedAt`, and the
deduplicated `observations` count, so a reviewer can check the gate's
inputs against mctl-api long after the logs roll off.

**7. Roll back.** Appends a revision restoring an exact prior one — never
infers "one step back":

```bash
uv run python tools/context_release.py rollback --agent issue-investigator --environment production \
    --to-revision <N> --promoted-by "$(git config user.name)" --reason "bad promotion, see incident-XYZ"
```

**8. Break-glass, no deploy.** `CONTEXT_RELEASE_ROLLOUT_MODE=off` (the
default) takes any binding out of the decision path instantly, with no
catalog change and no revert:

```bash
CONTEXT_RELEASE_ROLLOUT_MODE=off
```

**Refusal reasons.**

| `ContextReleaseError.code` | Meaning |
|---|---|
| `evidence-missing` | No `context-eval` evidence declared, or zero `observe-candidate` records supplied. |
| `evidence-mismatch` | Evidence names a different strategy/version/`contentHash`/`implementationHash`, or the supplied `evaluatorVersion` disagrees with the records'. |
| `evidence-stale` | The newest counted observation is older than the 7-day window. |
| `evidence-insufficient` | Fewer than 3 consecutive observations of the promoted identity. |
| `hash-mismatch` | A supplied record for the promoted identity carries `verdict: "hash-mismatch"` — checked before freshness/sufficiency, so it is never hidden behind `evidence-insufficient`. |
| `version-not-promotable` | The version's `spec.lifecycle` is `deprecated` (an existing binding on it still resolves). |
| `version-disabled` | The version's `spec.lifecycle` is `disabled` (refuses to resolve at all). |
| `unknown` | An environment outside `{shadow, production}`, or anything else this module cannot classify. |
