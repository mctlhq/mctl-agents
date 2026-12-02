# Spike 1169: SCM-agnostic DevLoop with Forgejo (git.mctl.ai) as private source provider

Status: F0 (planning only). Issue: mctlhq/mctl-agents#1169 (owner GO 2026-12-01, planning only).
Proposal: `platform-gitops/agents-state/mctl-agents/proposals/issue-1169-spike-devloop-scm-agnostic-devloop-forge/`.

Revised 2026-12-02: corrections (what #426 is, the egress proxy stage, private proposals, limits of
the checks) and the owner decisions of that day are in section 11. Where section 11 and an earlier
section differ, section 11 wins.

This document is the only deliverable of slice F0. It adds no code, test, workflow, Forgejo
configuration, credential, runner or deployment. F1-F4 are not authorized by this slice; each needs
its own owner GO and its own proposal.

## 1. Decision

| Field | Value |
|---|---|
| decision | SOURCE_BINDING_FIRST |

The other candidate outcomes (FULL_FORGEJO_PROVIDER, DEFER_PRIVATE_GITHUB) are discussed in section
9 and were not chosen. F1 is not authorized by this slice.

Summary of reasoning:

1. Every module assumes "issue repo == target repo == gitops service == `mctlhq/<name>` on
   github.com" (section 3). Splitting issue identity from source identity is needed in every
   option except DEFER_PRIVATE_GITHUB and can be done without changing GitHub-only IDs.
2. No trusted CI producer exists on Forgejo in the checked configuration (Actions disabled, no
   runner, webhooks unused). Full PR/CI/review/merge on Forgejo is net-new work.
3. `ci_checks.py`, `run_shepherd.py`, `pr_merge.py` and `pr_state.py` carry the bulk of GitHub
   check-run, GraphQL and `--match-head-commit` semantics. Porting them is the cost of FULL_FORGEJO_PROVIDER.

Blockers and unknowns (all unresolved by this slice):

- Private code and AI providers. The earlier wording "#426 model-data decision" was inaccurate:
  mctlhq/.github#426 is the External Connector Governance epic (first case: Google Workspace) and
  contains no decision about private source. Owner decision 2026-12-02: repositories are classified
  and each AI provider's access is granted per class under a versioned policy, **default deny for
  private code**. Mechanism not designed; #426 W4 and mctlhq/.github#414 are candidates. F1 on real
  private code is gated on it (section 11).
- Egress enforcement for agent pods: the checked-in configuration has no provider allowlist and no
  enforcing policy (section 11); live state is NOT_RUN. Until pod-level enforcement is shown, this
  control cannot be counted for F1b, and "approved providers only" is a declaration.
- Agent-to-Forgejo network path: `allow-forgejo-http` does not admit agent namespaces (CONFIGURED).
  Owner decision 2026-12-02: the preferred path is in-cluster; a minimal NetworkPolicy proposal and a
  verification plan are in mctlhq/mctl-agents#1174. Live reachability is NOT_RUN.
- Branch protection, required status contexts, commit status and merge-with-expected-head semantics
  on Forgejo 15.0.9 have not been verified live (NOT_RUN).
- Source-binding store: owner decision 2026-12-02, mctl-api owns the immutable binding. Schema and
  API are not designed; nothing is implemented.
- Private proposal storage is a dependency of F1, not a detail (section 11): proposals for a bound
  source must not land in public gitops, and today they are written and read there. Research:
  mctlhq/mctl-agents#1173.
- Whether F1 alone is useful for mctlhq/.github#451 (investigation only vs PRs on Forgejo).

Choices recorded:

- Repo: one private synthetic repository on git.mctl.ai, with no real product code and a
  single-repo bot team.
- CI (for F2): Argo Workflows CI plus the Forgejo commit status API, with reconciled polling; no
  Forgejo Actions or runner, no webhooks.
- Next smallest slice: F1, investigator read-only (separate GO required).

## 2. Method and pinned sources

| Source | Pin | How read |
|---|---|---|
| mctlhq/mctl-agents | `435535859b68c8bebdb29634304023ccf2856c42` (main at implementation time) | local clone, `grep` and file reads |
| mctlhq/mctl-api | `6655fe204903aa05ebf74a99b83889161240c3c5` | `gh api` contents, read-only |
| mctlhq/.github | `3818e531a2a733b11f5f12f3c3b39ce2d1e7a228` | `gh api` contents, read-only |
| mctlhq/mctl-gitops | `005bced3dbfa4c1c9cd722f04678cf68c64708a8` | read-only worktree plus `gh api` |

The issue and the design name mctl-agents SHA `9316cad7`. Main has since moved to the SHA above.
Line numbers in this document are at the SHA above and may differ from those cited in the design.
No live system (Forgejo, cluster, mctl MCP tools) was contacted in this run. Everything about live
behaviour is therefore NOT_RUN, never "absent".

State of dependencies, read via `gh api` on 2026-12-02: mctl-agents#986, #905, #906, #907 and
mctlhq/.github#281 are all `open`.

## 3. Seam inventory

### 3.1 mctl-agents: grep-derived call sites

Command: `grep -rnE '"gh",|api\.github\.com|graphql|f"mctlhq/' orchestrator --include=*.py`
at the pinned SHA. Match count: **87**. Row count in the table below: **87**. No mismatch, but a
matching count is not claimed as proof of completeness: the regex misses sites that build commands
another way (for example `gh` passed through a helper such as `_run_gh`, or hosts taken from
configuration). Section 3.2 lists seams found by reading the modules the task named. Test files
were not part of the inventory. Some matches are docstrings or log text and are marked as such.

Columns: kind is `pure-git` (host-neutral once a remote URL and credential exist, or an identity
string only) or `host-api` (depends on the host's REST/GraphQL/CLI). Slice is the first slice that
would touch the site. "stays GitHub" means the site serves the GitHub issue tracker, roadmap or
gitops, which stay on GitHub in every option.

| # | file:line | kind | category | slice |
|---|---|---|---|---|
| 1 | `orchestrator/ci_checks.py:340` | host-api | checks | F2 |
| 2 | `orchestrator/ci_checks.py:575` | host-api | checks | F2 |
| 3 | `orchestrator/ci_checks.py:595` | host-api | checks | F2 |
| 4 | `orchestrator/policy_checkpoint.py:389` | pure-git | identity | F2 |
| 5 | `orchestrator/pr_adoption.py:436` | host-api | poll | n/a (docstring) |
| 6 | `orchestrator/pr_adoption.py:440` | host-api | poll | F2 |
| 7 | `orchestrator/pr_adoption.py:760` | pure-git | identity | F2 |
| 8 | `orchestrator/review_receipts.py:261` | host-api | provenance | F3 |
| 9 | `orchestrator/run_implementer.py:1455` | pure-git | identity | F2 |
| 10 | `orchestrator/run_implementer.py:1758` | host-api | PR | F2 |
| 11 | `orchestrator/run_implementer.py:1830` | host-api | PR | F2 |
| 12 | `orchestrator/run_implementer.py:1839` | pure-git | checkout/auth | F2 |
| 13 | `orchestrator/run_implementer.py:3199` | pure-git | identity | F2 |
| 14 | `orchestrator/run_implementer.py:3315` | pure-git | branch | F2 |
| 15 | `orchestrator/run_implementer.py:3878` | pure-git | identity | F2 |
| 16 | `orchestrator/run_implementer.py:3894` | host-api | PR | F2 |
| 17 | `orchestrator/run_implementer.py:3931` | host-api | comment | stays GitHub |
| 18 | `orchestrator/run_implementer.py:3951` | host-api | comment | stays GitHub |
| 19 | `orchestrator/run_implementer.py:3965` | host-api | PR | F2 |
| 20 | `orchestrator/run_implementer.py:3968` | host-api | PR | F2 |
| 21 | `orchestrator/run_implementer.py:4005` | host-api | branch | F2 |
| 22 | `orchestrator/run_implementer.py:4020` | host-api | branch | F2 |
| 23 | `orchestrator/run_implementer.py:4048` | host-api | PR | F2 |
| 24 | `orchestrator/run_implementer.py:4204` | host-api | PR | F2 |
| 25 | `orchestrator/run_implementer.py:4229` | host-api | PR | F2 |
| 26 | `orchestrator/run_implementer.py:4588` | pure-git | branch | F2 |
| 27 | `orchestrator/run_implementer.py:4603` | pure-git | branch | F2 |
| 28 | `orchestrator/run_implementer.py:4647` | host-api | comment | stays GitHub |
| 29 | `orchestrator/run_implementer.py:4674` | host-api | comment | stays GitHub |
| 30 | `orchestrator/run_implementer.py:5224` | pure-git | identity | F2 |
| 31 | `orchestrator/run_implementer.py:5950` | pure-git | provenance | F3 |
| 32 | `orchestrator/run_issue_directive_poller.py:326` | host-api | poll | stays GitHub |
| 33 | `orchestrator/run_issue_directive_poller.py:353` | host-api | poll | stays GitHub |
| 34 | `orchestrator/run_issue_directive_poller.py:522` | host-api | comment | stays GitHub |
| 35 | `orchestrator/run_issue_directive_poller.py:1248` | host-api | poll | stays GitHub |
| 36 | `orchestrator/run_issue_investigator.py:1152` | host-api | comment | stays GitHub (issue read) |
| 37 | `orchestrator/run_issue_investigator.py:1215` | pure-git | checkout/auth | F1 |
| 38 | `orchestrator/run_issue_investigator.py:1469` | host-api | comment | stays GitHub |
| 39 | `orchestrator/run_issue_poller.py:139` | host-api | poll | stays GitHub |
| 40 | `orchestrator/run_issue_poller.py:244` | host-api | poll | F0 (stays GitHub) |
| 41 | `orchestrator/run_issue_poller.py:259` | host-api | poll | F0 (stays GitHub) |
| 42 | `orchestrator/run_issue_poller.py:277` | host-api | poll | F0 (stays GitHub) |
| 43 | `orchestrator/run_shepherd.py:1605` | host-api | PR | F2 |
| 44 | `orchestrator/run_shepherd.py:1627` | host-api | review | F3 |
| 45 | `orchestrator/run_shepherd.py:1660` | host-api | PR | F2 |
| 46 | `orchestrator/run_shepherd.py:1661` | pure-git | identity | F2 |
| 47 | `orchestrator/run_shepherd.py:1705` | host-api | PR | n/a (docstring) |
| 48 | `orchestrator/run_shepherd.py:1838` | host-api | merge | n/a (docstring) |
| 49 | `orchestrator/run_shepherd.py:1848` | host-api | merge | F3 |
| 50 | `orchestrator/run_shepherd.py:1856` | host-api | merge | F3 (log text) |
| 51 | `orchestrator/run_shepherd.py:1998` | host-api | PR | F3 |
| 52 | `orchestrator/run_shepherd.py:2005` | host-api | PR | F3 (log text) |
| 53 | `orchestrator/run_shepherd.py:3340` | pure-git | identity | F2 |
| 54 | `orchestrator/run_shepherd.py:3539` | host-api | comment | F2 |
| 55 | `orchestrator/run_shepherd.py:3717` | host-api | review | F3 |
| 56 | `orchestrator/run_shepherd.py:3743` | host-api | comment | F2 |
| 57 | `orchestrator/run_shepherd.py:3795` | host-api | merge | F3 |
| 58 | `orchestrator/run_shepherd.py:3918` | host-api | checks | F2 |
| 59 | `orchestrator/run_usage_collector.py:182` | host-api | provenance | out of scope (GitHub-only telemetry) |
| 60 | `orchestrator/run_usage_collector.py:196` | host-api | provenance | out of scope (GitHub-only telemetry) |
| 61 | `orchestrator/run_usage_collector.py:289` | host-api | provenance | out of scope (GitHub-only telemetry) |
| 62 | `orchestrator/run_usage_collector.py:669` | pure-git | identity | out of scope |
| 63 | `orchestrator/scout/backlog.py:20` | host-api | poll | out of scope (GitHub-only) |
| 64 | `orchestrator/scout/dedupe.py:34` | host-api | poll | out of scope (GitHub-only) |
| 65 | `orchestrator/security_findings/verification.py:142` | host-api | checks | F2 |
| 66 | `orchestrator/source_issue.py:35` | host-api | identity | F1 |
| 67 | `orchestrator/temporal/activities/argo.py:230` | pure-git | identity | F1 (telemetry attribute only) |
| 68 | `orchestrator/temporal/activities/deploy_state.py:130` | host-api | lifecycle | F4 |
| 69 | `orchestrator/temporal/activities/deploy_state.py:210` | host-api | lifecycle | F4 |
| 70 | `orchestrator/temporal/activities/gitops_state.py:52` | host-api | lifecycle | stays GitHub (gitops) |
| 71 | `orchestrator/temporal/activities/gitops_state.py:296` | host-api | lifecycle | stays GitHub (gitops) |
| 72 | `orchestrator/temporal/activities/gitops_state.py:438` | pure-git | identity | F2 |
| 73 | `orchestrator/temporal/activities/gitops_state.py:475` | host-api | PR | F2 |
| 74 | `orchestrator/temporal/activities/human_input.py:81` | host-api | lifecycle | stays GitHub (gitops) |
| 75 | `orchestrator/temporal/activities/issue_state.py:84` | host-api | comment | stays GitHub (issue tracker) |
| 76 | `orchestrator/temporal/activities/issue_state.py:126` | host-api | comment | stays GitHub (issue tracker) |
| 77 | `orchestrator/temporal/activities/issue_state.py:152` | host-api | comment | stays GitHub (issue tracker) |
| 78 | `orchestrator/temporal/activities/pr_state.py:49` | host-api | PR | F2 |
| 79 | `orchestrator/temporal/activities/pr_state.py:121` | host-api | PR | F2 |
| 80 | `orchestrator/temporal/activities/pr_state.py:166` | pure-git | identity | F2 |
| 81 | `orchestrator/temporal/activities/pr_state.py:179` | host-api | PR | F2 |
| 82 | `orchestrator/temporal/activities/proposals.py:107` | host-api | lifecycle | stays GitHub (gitops) |
| 83 | `orchestrator/temporal/activities/proposals.py:259` | host-api | lifecycle | stays GitHub (gitops) |
| 84 | `orchestrator/temporal/activities/proposals.py:311` | host-api | lifecycle | stays GitHub (gitops) |
| 85 | `orchestrator/temporal/activities/workflow_dispatch.py:38` | host-api | lifecycle | F4 |
| 86 | `orchestrator/temporal/closed_loop.py:27` | host-api | lifecycle | stays GitHub |
| 87 | `orchestrator/temporal/workflows/dev_loop.py:5606` | pure-git | identity | F2 |

### 3.2 mctl-agents: seams not found by the grep

| file:line | what | kind | category | slice |
|---|---|---|---|---|
| `orchestrator/temporal/issue_ref.py:12` | `_ISSUE_URL_RE` is `^https://github\.com/mctlhq/...`; `parse_issue_url` hard-codes owner `mctlhq` | pure-git | identity | F1 |
| `orchestrator/temporal/issue_ref.py:30-37` | `workflow_id_for` = `dev-loop-{owner}-{repo}-{n}` | pure-git | identity | F1 (must not change for unbound issues) |
| `orchestrator/temporal/issue_ref.py:61-110` | `request_engine_ref`, `run_engine_ref`, `loop_id_of_engine_ref` | pure-git | identity | F1 (unchanged) |
| `orchestrator/run_issue_investigator.py:347,412-421,3010` | second issue-URL parser (`_ISSUE_URL_RE`, `_parse_issue_url`) | pure-git | identity | F1 |
| `orchestrator/run_issue_investigator.py:224` | `_target_repository_sha` (`git rev-parse`) | pure-git | provenance | F1 |
| `orchestrator/run_issue_investigator.py:1189` | `_clone_repo` (uses `gh repo clone`, see row table for the call line) | pure-git | checkout/auth | F1 |
| `orchestrator/temporal/workflows/dev_loop.py:1514` | `_target_repo(issue)`: issue repo is the target repo and the gitops service key | pure-git | identity | F1 |
| `orchestrator/run_implementer.py:1833` | `_clone_target` | pure-git | checkout/auth | F2 |
| `orchestrator/run_implementer.py:2648` | `_require_push_policy` binds `repo:branch:lease` with no host | pure-git | branch | F2 |
| `orchestrator/run_implementer.py:4545` | `_push_and_open_pr` | host-api | PR | F2 |
| `orchestrator/policy_checkpoint.py:66-80` | action names `github.issue.comment`, `github.git.push`, `github.pull_request.create/merge/comment`, `github.issue.label` | pure-git | identity | F2 (host-neutral alias, old names unchanged) |
| `orchestrator/run_shepherd.py:157` | `GATING_BOTS` | host-api | review | F3 |
| `orchestrator/run_shepherd.py:604,656` | `SHEPHERD_MERGE_APPROVAL_SERVICES`, `NEVER_MERGE_SERVICES` (keyed by service name, no host) | pure-git | merge | F3 |
| `orchestrator/temporal/activities/pr_merge.py:87` | `_sync_merge_pull_request_gated` re-reads the PR snapshot, checks head SHA and policy gate | host-api | merge | F3 |
| `orchestrator/review_receipts.py:374-438` | `ReviewSubject.repository` is `owner/name` with no host; `_REPO_RE` validation | pure-git | provenance | F3 |
| `orchestrator/review_receipts.py:238-275` | spike digest reader (host `api.github.com`; counted in row table) | host-api | provenance | F3 |
| `orchestrator/temporal/activities/proposals.py:48`, `human_input.py:32` | `GITOPS_REPO = "mctlhq/mctl-gitops"` | host-api | lifecycle | stays GitHub |
| `orchestrator/run_issue_poller.py`, `run_issue_directive_poller.py` | work-item, event and directive intake from GitHub issues | host-api | poll | stays GitHub |

Work items, events, receipts, release and recovery consumers, at line level (none carries a host today):

| Consumer | Where (mctl-agents@4355358 unless stated) | What the lines show | Rule for a Forgejo adapter | Kind / category / slice |
|---|---|---|---|---|
| Work item and execution binding | `orchestrator/temporal/activities/execution_requests.py:126-175` | reads the execution request and the work item from mctl-api; binds by `issue_url` equality and by `temporal_workflow_id == engine_ref`; an unreadable answer raises `UNREADABLE` (retry, not a verdict); a definite refusal or a mismatch is `MISMATCH` | keep both keys unchanged for unbound issues (oracle 1); never turn `UNREADABLE` into a verdict | pure-git / identity / F1 |
| Workflow identity keys | `orchestrator/temporal/issue_ref.py:12,30-37,61-110`; `mctl-api@6655fe2:internal/temporalclient/client.go:77,119-125,131` | GitHub-only parser and ID format | byte-identical for unbound issues | pure-git / identity / F1 |
| Event intake: labelled issues | `orchestrator/run_issue_poller.py:131-139` (`gh search issues` under `mctlhq`) and `:155-168` (rows deduplicated by URL; a URL that `try_parse_issue_url` rejects, such as a PR URL or an issue outside `mctlhq`, is skipped), `:268-277` (label removal behind the policy checkpoint) | credential is the process's `gh` login (not read further in F0) | stays GitHub | host-api / poll / stays GitHub |
| Event intake: directives | `orchestrator/run_issue_directive_poller.py:326,353` (`gh api --paginate`), `:522` (issue comment), `:1248` (`gh api graphql`) | same | stays GitHub | host-api / poll / stays GitHub |
| Receipts | `orchestrator/review_receipts.py:238-275,374-438`; mctl-api `types.go:87,101-139`, `gate.go:16-109` | `owner/name` with no host | additive `host`/`repo_id` in F3 only | pure-git / provenance / F3 |
| Release and deploy | `orchestrator/temporal/activities/deploy_state.py:130,210`; `orchestrator/temporal/activities/workflow_dispatch.py:30-60` (constants) and `:142-145` (`_token` raises the retryable `NoGitHubToken` when no token is available, so no unauthenticated request is made); `_find_run` (from line 162) lists `GET /repos/{repo}/actions/workflows/{file}/runs` and `_post_dispatch` (from line 245) does `POST .../dispatches`. NOT_RUN: the dispatch and observe behaviour in `162-223` and `245-260` (retry, timeout, run matching) was not analyzed | GitHub REST | F4 | host-api / lifecycle / F4 |
| Recovery: merge | `orchestrator/temporal/activities/pr_merge.py:106-108` | an unreadable PR snapshot returns `_blocked(CODE_MERGE_PRECONDITION_UNMET)`: merge refused (fails closed in the lines read) | keep: unreadable blocks the merge | host-api / merge / F3 |
| Recovery: PR state | `orchestrator/temporal/activities/pr_state.py:179-190` | a transport error or a non-200, non-404 status raises `ProposalListingError`; **a 404 returns `found=False`**, and the comment there says the token may have lost access | **do not copy.** The Forgejo adapter must not map "404 or lost access" to "PR absent": a non-documented-absence answer is `unknown` (oracles 4, 19) | host-api / PR / F2 |

### 3.3 External seams (repo@SHA:path:line)

| Seam | Citation | Kind | Slice |
|---|---|---|---|
| mctl-api issue URL regex | `mctl-api@6655fe2:internal/temporalclient/client.go:77` | identity | F1 |
| mctl-api `WorkflowIDForIssueURL` -> `dev-loop-mctlhq-%s-%s` | `mctl-api@6655fe2:internal/temporalclient/client.go:119-125` | identity | F1 (byte-identical for unbound issues) |
| mctl-api `RepoForIssueURL` | `mctl-api@6655fe2:internal/temporalclient/client.go:131` | identity | F1 |
| mctl-api DevLoop start/restart by issue URL | `mctl-api@6655fe2:internal/api/handlers_dev_loop.go:116-136` | lifecycle | F1 |
| mctl-api `ReviewSubject` has `Repository`, `BaseSHA`, `HeadSHA` and no host or repo ID | `mctl-api@6655fe2:internal/reviewreceipts/types.go:101-113` | review | F3 (additive `host`/`repo_id`) |
| mctl-api `SubjectBinding` (what a receipt is bound to) | `mctl-api@6655fe2:internal/reviewreceipts/types.go:127-139` | review | F3 |
| mctl-api repository pattern is host-less `owner/name` | `mctl-api@6655fe2:internal/reviewreceipts/types.go:87` (`repoRE`), applied at `parse.go:267` | identity | F3 |
| mctl-api gate: live subject unreadable -> `unknown`; binding differs -> `stale`; none -> `missing` | `mctl-api@6655fe2:internal/reviewreceipts/gate.go:16-21,30-38` | review | F3 (existing semantics must not change) |
| mctl-api gate: author, reviewer and execution overlap checks | `mctl-api@6655fe2:internal/reviewreceipts/gate.go:56-82` | review | F3 |
| mctl-api request payload carries author actors and authoring execution | `mctl-api@6655fe2:internal/reviewreceipts/identity.go:122-132` | review | F3 |
| .github controller input repository and target list | `.github@3818e53:.github/workflows/review-gate-controller.yml:13,59` | review | F3 |
| .github controller talks to `https://api.github.com/` only | `.github@3818e53:.github/scripts/review_gate_controller.py:160` | host-api | F3 (Forgejo needs a separate producer) |
| .github controller publishes the gate as GitHub check-runs (list, PATCH, POST) | `.github@3818e53:.github/scripts/review_gate_controller.py:590,604,607` | host-api | F3 |
| .github controller reads compare base...head, reviews, check-runs, rules and classic branch protection of the default branch | `.github@3818e53:.github/scripts/review_gate_controller.py:669,677-678,805-810` | host-api | F3 |
| Forgejo chart 17.1.7 (Forgejo 15.0.9), single replica | `mctl-gitops@005bced:platform-gitops/bootstrap/templates/data/forgejo.yaml:32-33,36` | config | F1-F4 |
| Forgejo sign-in required, private by default, Actions disabled, 4G owner package cap | `mctl-gitops@005bced:platform-gitops/bootstrap/templates/data/forgejo.yaml:207,210,215-216,227-228` | config | F1, F2, F4 |
| NetworkPolicy: default-deny ingress; `allow-forgejo-http` admits traefik, monitoring, reconcile and restore-drill pods | `mctl-gitops@005bced:platform-gitops/infra-components/data/forgejo/networkpolicy.yaml:6,16-41` | config | F1 (agent ingress must be added) |
| NetworkPolicy: default-deny egress; comment says webhooks and Actions are unused | `mctl-gitops@005bced:platform-gitops/infra-components/data/forgejo/networkpolicy.yaml:52-57,68` | config | F2 |
| Backup: daily volume archive to R2 | `mctl-gitops@005bced:platform-gitops/infra-components/data/forgejo/backup.yaml:1,29` | config | F4 |
| Restore drill: untar and full `git fsck`; no registry metadata or pull-by-digest step | `mctl-gitops@005bced:platform-gitops/infra-components/data/forgejo/restore-drill.yaml:9-11` | config | F4 |
| Reconcile: declarative orgs, teams and repos every 30 minutes | `mctl-gitops@005bced:platform-gitops/infra-components/data/forgejo/reconcile.yaml:1-2` | config | F1, F2 |
| Runbook: Phase 1 is web + git over HTTPS only; backups, restore drill, Cloudflare 100 MB limit | `mctl-gitops@005bced:docs/runbooks/forgejo.md:16,60-92,107-109` | config | F1-F4 |

Controller GitHub Actions and GraphQL call sites (`.github@3818e53:.github/scripts/review_gate_controller.py`; the calls, the routing of each call to an API object and the nearby error handling were read, the policy decisions around them were not):

| Lines | API used | API object and identity | On failure (as read) | Kind / category / slice |
|---|---|---|---|---|
| 933-939 | construction of the clients | `api` = `API(AGY_REVIEW_TOKEN or GITHUB_TOKEN)` (target repo); `dispatch_api` = `API(GITHUB_TOKEN, else the target token)` (source repo); cross-repo reads go through `CrossRepoActionsAPI` (179-201: source token, then target, then public GET on cross-repo 401/403) | `Unknown('missing token')` is raised only when the token is `None` (147-148); when the environment has no token `main` passes `''` and the client then sends the request without an `Authorization` header (935-939) | host-api / review / F3 |
| 354 (`repo`), 565 (`source_repo`) | `GET repos/{repo or source_repo}/actions/runs/{id}/jobs` | the object passed in; routed by path (see 738-767) | `Unknown` is the failure type (class at 67); handling of these two calls not read | host-api / review / F3 |
| 431, 515 | `POST graphql` (`review_trust.unedited_review_ids`) | target `api` | `raise Unknown(...)` when the trust check fails (433, 517) | host-api / review / F3 |
| 481 | `GET repos/{source_repo}/actions/runs/{run_id}` | as routed | not read beyond the call | host-api / review / F3 |
| 511 | review `node_id` is required for the trust check | n/a | `Unknown('Agy APPROVED review missing node_id')` | host-api / review / F3 |
| 688-722 | `GET .../actions/workflows/.../runs` and `.../actions/runs/{id}/jobs`; `verify_claude_pass` with GraphQL through target `api` and `/actions/runs` paths through `actions_api` (713-719) | `actions_api` for Actions paths, target `api` for everything else | a `TrustError` becomes `raise Unknown` (721-722) | host-api / review / F3 |
| 738-767 | `classify_claude_run`: Actions paths through `actions_api`. `find_qualifying_agy_reuse` and `has_terminal_fallback_failure`: Actions paths through `source_actions_api`, everything else through target `api` | as stated | outcomes `OUTCOME_*`; not analyzed further | host-api / review / F3 |
| 826-829, 842, 847, 874-880 | list workflow runs, jobs, `POST .../actions/runs/{id}/cancel`, dispatch `POST` | `dispatch_api` (`GITHUB_TOKEN`, else the target token) | `except Unknown` at 832; a failed cancel is appended to `metrics.errors` (850) | host-api / review / F3 |
| 897-899 | per-PR evaluation result | n/a | `except Unknown`: counted as an `unknown` agy verdict and the error recorded; what the caller does with it next was not read | host-api / review / F3 |

All of these are GitHub Actions and GitHub-App concepts with no Forgejo counterpart in the checked
configuration (Actions disabled). A Forgejo gate is therefore a new producer, not a port.

How these were read: the mctl-api, .github and mctl-gitops files above were downloaded at the
pinned SHAs and the cited line numbers were read from the downloaded copies. Coverage, stated
exactly:

- `internal/reviewreceipts/gate.go` (112 lines) was read in full. Its outcomes: `unknown` when the
  live subject is nil (line 21), `stale` when a binding differs (36), `missing` when none exists
  (38, 54), `unknown` when authoring facts are absent or do not match the live revision (42, 45),
  `not independent` (91), `advisory only` (101) and `unknown` for an unrecognized outcome (109).
- `types.go`, `identity.go` and `parse.go` were read at the cited lines and searched for repository,
  host and SHA fields, not read end to end. No host or repository-ID field was found in them.
- The controller script (979 lines) has this function map: `parse_repo_configs` 113, `API` 145,
  `CrossRepoActionsAPI` 179, `pages` 202, `parse_policy` 234, `parse_pr` 273, `classify_claude_run`
  343, `find_qualifying_agy_reuse` 448, `has_terminal_fallback_failure` 523, `upsert_check_run`
  586, `decide_pr` 638, `evaluate_repo` 787, `main` 925. The GitHub call sites cited above go
  through `API`, `CrossRepoActionsAPI` and `pages`. The call sites inside `classify_claude_run`,
  `find_qualifying_agy_reuse`, `has_terminal_fallback_failure`, `decide_pr` and `evaluate_repo` are
  tabled above. The policy decisions in those functions (which runs qualify, when to dispatch or
  rerun) were not analyzed; they encode GitHub App, Claude-review and agy policy and are read in
  full as the first task of F3.
- Whole-tree check on mctl-agents at `4355358`: `git grep -i forgejo` finds exactly one hit,
  `agents/_scout/sources.yaml` (a scout source list, not a code path).

## 4. Capability matrix

Statuses are exactly one of IMPLEMENTED, CONFIGURED, LIVE_PASS, LIVE_FAIL, NOT_RUN. No row is
LIVE_PASS or LIVE_FAIL because no live observation was made in this slice.

| Capability | Status | Evidence source | Desired-state / historical note | Source limit |
|---|---|---|---|---|
| HTTPS git clone/push | CONFIGURED | `forgejo.yaml`, runbook | runbook: HTTPS only, no SSH | not exercised |
| Private by default, sign-in required | CONFIGURED | `forgejo.yaml` `REQUIRE_SIGNIN_VIEW: true`, `DEFAULT_PRIVATE: private` | | not exercised |
| Scoped bot team per repo | CONFIGURED | runbook `teams[]`, `reconcile.yaml` | reconcile every 30 min (runbook) | run results not observed |
| Agent namespace reaches Forgejo in-cluster (preferred path) | NOT_RUN | `networkpolicy.yaml` `allow-forgejo-http` | admits traefik, monitoring, reconcile and restore-drill pods only | no live probe |
| Agent reaches git.mctl.ai via Cloudflare | NOT_RUN | none | | not observed |
| Forgejo Actions / runner | NOT_RUN | `forgejo.yaml` | `ENABLED: false`; runbook lists Actions as a later phase | live state not observed |
| Webhooks | NOT_RUN | `networkpolicy.yaml` comments | unused by desired state | no live observation |
| Branch protection + required status contexts | NOT_RUN | docs `https://forgejo.org/docs/v15.0/user/repository/protection/` (page header: LTS v15.0.12) and API schema `BranchProtection` in `templates/swagger/v1_json.tmpl` at Forgejo tag `v15.0.9` (commit `19b9b9d216bb`) | docs: rule per branch glob, set under Settings > Branches. Schema fields: `enable_push`, `enable_status_check`, `status_check_contexts`, `apply_to_admins`, `required_approvals`, `dismiss_stale_approvals`, `block_on_outdated_branch`, `require_signed_commits`. The docs page does not describe push disabling, admin bypass or status-check contexts; whether a context counts from any account is not stated anywhere read | read from the schema, not exercised; behaviour NOT_RUN |
| Commit status API (publish/read per context and account) | NOT_RUN | API schema at tag `v15.0.9`: `POST /repos/{owner}/{repo}/statuses/{sha}` (body `context`, `description`, `state`, `target_url`), `GET /repos/{owner}/{repo}/statuses/{sha}`, `GET /repos/{owner}/{repo}/commits/{ref}/statuses`; `CommitStatus` has a `creator` field. Token scopes: `https://forgejo.org/docs/v15.0/user/authentication/token-scope/` (`write:repository` covers write routes; that it covers statuses is an inference, not stated) | `creator` makes the producer account observable, so the producer check stays on our side | read from the schema, not exercised |
| Merge with expected head SHA (`head_commit_id`) / base enforcement | NOT_RUN | API schema at tag `v15.0.9`: `POST /repos/{owner}/{repo}/pulls/{index}/merge`, body `MergePullRequestOption` with `Do`, `MergeCommitID`, `MergeMessageField`, `MergeTitleField`, `delete_branch_after_merge`, `force_merge`, `head_commit_id`, `merge_when_checks_succeed`; responses 200, 404, 405, 409, 413, 423 | `head_commit_id` exists; **no expected-base field exists**. The only candidate for base enforcement is branch protection `block_on_outdated_branch`; unverified. F3 stays NO-GO for governed merge until an atomic guarantee on both the expected head and the expected, approved base SHA is proven live. `block_on_outdated_branch` is a different guarantee (it reacts to a stale branch; it does not bind the merge to a specific approved base SHA) and is not sufficient on its own | read from the schema, not exercised |
| Container registry | CONFIGURED | `forgejo.yaml` packages limit | runbook says ERPact used it and a chunked-upload test passed on 2026-10-04 (runbook statement) | not observed |
| Backup + restore drill (volume + Git) | CONFIGURED | `backup.yaml`, `restore-drill.yaml` | daily; last 2 archives kept (runbook) | run results not observed |
| Registry metadata restore + pull by digest after restore | NOT_RUN | none | the drill covers volume and Git only | |
| Agent workflows routed through the egress proxy (stage A) | CONFIGURED | `mctl-gitops@13169d3a:docs/runbooks/mctl-agents-egress.md` (rollout table), `platform-gitops/infra-components/mctl-platform/mctl-agents-egress-proxy/proxy.yaml`; mctlhq/mctl-gitops#2163 is merged (state read 2026-12-02; the runbook table still lists it as a draft) | the checked-in proxy configuration is observation-only: it has no provider allowlist (port and loopback/link-local restrictions remain) | checked-in configuration only; deployment state, actual traffic and proxy logs not observed |
| Provider allowlist and enforcing egress policy for agent pods (stages B and C) | NOT_RUN | mctlhq/mctl-gitops#2159 is open; its 2026-11-18 comment states that proxy routing is not pod-level enforcement | agent profiles declare `approved-providers-only`; the checked-in configuration contains no enforcing policy | enforcement not observed |
| Model-provider destinations of agent pods | NOT_RUN | the traffic inventory in `mctl-gitops@13169d3a:docs/runbooks/mctl-agents-egress.md` lists the model API host for the investigate, implement, shepherd, run, scout and reconcile workflows | candidate allowlist derived from workflow definitions | not confirmed from logs |
| DevLoop Forgejo support in mctl-agents | NOT_RUN | section 3 inventory and `git grep -i forgejo` at `4355358` | one hit only, `agents/_scout/sources.yaml` (a source list); no Forgejo code path found in the inventoried paths or by that grep | a grep is not proof of absence in generated or dynamic code |
| Forgejo version | CONFIGURED | `forgejo.yaml` chart 17.1.7 / Forgejo 15.0.9 | | installed version not observed |

Sources read for the three Forgejo API rows (2026-12-02): the versioned docs pages named in the
rows, and the Forgejo API schema taken from the source tree at tag `v15.0.9` (commit
`19b9b9d216bbfb501c18514bd1a8c980246ca3f7`, file `templates/swagger/v1_json.tmpl`). The v15.0
documentation has no page for status checks, commit statuses or the merge endpoint; the schema is
therefore the only versioned source for them. Nothing was run against `git.mctl.ai`, so every one of
these rows stays NOT_RUN and no behaviour is claimed.

## 5. Threat model

Oracle numbers refer to the acceptance oracles in section 8.

| Threat | Affected seam | Control | Slice | Oracle | Residual risk |
|---|---|---|---|---|---|
| Provider confusion (same `owner/repo` on two hosts) | `SourceRef`, `ReviewSubject.repository` | `provider` and `host` in every identity; `ReviewSubject` gains host and repo_id (F3) | F1, F3 | 2, 3 | Legacy GitHub records stay host-less by default |
| URL/host override from issue text | issue parser, clone | closed host registry in code `{github.com, git.mctl.ai}`; no host from issue text, labels or comments | F1 | 2 | Registry change needs a code change and review |
| Repo rename/transfer | clone | stable numeric `repo_id` re-read before each clone | F1 | 3 | A race between check and clone |
| Workflow-ID collision / dedup break | `issue_ref.py`, mctl-api | IDs stay issue-keyed; one immutable binding per issue (409 on second) | F1 | 1, 5, 6 | None known; golden vectors guard it |
| Stale or forged receipts | `review_receipts`, gate | receipt bound to repo, head and base SHA; reviewer identity authenticated; unauthenticated receipt refused | F3 | 7, 8, 17 | Depends on mctl-agents#905/#986 landing |
| Reviewer/author overlap | gate | `self_review_refused` | F3 | 9 | Shared human accounts |
| Forged CI status | merge gate | trust only statuses from one producer account on the exact head | F2, F3 | 10, 11, 16 | Bot token compromise |
| Untrusted PR code reaches secrets | build step | build pod has no Vault mount and no Forgejo write token; publish step never runs PR code | F2 | 24 | Not yet exercised |
| Private source leaves boundary | comments, gitops, logs, model calls | opaque `sb_` IDs only in public surfaces; private proposal store; default-deny provider policy per repository class (owner decision 2026-12-02); no mirroring | F1 | 21, 22 | ProposalStore design and leak-channel audit open (mctlhq/mctl-agents#1173); egress enforcement open (mctlhq/mctl-gitops#2159) |
| Provider unavailable / partial data | all provider calls | typed `ProviderUnknown`; step is `unknown`, loop parks; never "absent" or "passed" | F1 | 4, 19, 25 | Single-replica Forgejo is a SPOF |
| Source drift between bind and run | clone | sealed `source_sha`; `source_sha_mismatch` | F1 | 23 | New source needs a new binding |
| Merge bypass or unknown merge outcome | merge | merge must enforce expected head and base; no blind retry; owner MFA is a separate gate | F3 | 8, 18, 19, 20 | If Forgejo cannot enforce atomically, F3 is NO-GO |
| Bot token over-scope | credentials | read-only team for F1; single-repo write team for F2 | F1, F2 | 15 | Reconcile drift |
| Backup/restore gaps (registry) | F4 artifacts | digest pin, signing; restore of metadata is NOT_RUN | F4 | 13 | Only 2 archives, 4G owner cap, single RWO volume |

## 6. Candidate interface and identity model (text only; not wired, no module created)

Identity records (illustrative):

```
IssueRef      = {provider: "github", host: "github.com", owner, repo, repo_id, number}
SourceRef     = {provider: "github"|"forgejo", host, owner, repo, repo_id, base_ref, source_sha}
SourceBinding = {binding_id: "sb_<16hex>", issue: IssueRef, source: SourceRef,
                 tenant, created_by, created_at, content_hash}
```

- `source_sha` is the full 40-hex commit `base_ref` resolved to once, at bind time, and is sealed
  into the binding hash. Afterwards only `source_sha` is used. A clone that cannot produce it is
  refused with `source_sha_mismatch` and the loop parks `unknown`. `repo_id` proves the repository,
  `source_sha` the revision; both are required.
- `host` must be in a closed registry held in code. No free-form URL from issue text.
- One binding per issue, immutable. A second binding is refused (409 `source_binding_exists`).
  A different source needs a new issue.
- With no binding, `SourceRef` derives exactly as today (`github.com/mctlhq/<issue repo>`). This
  applies only to issues that were never bound. "Never bound" and "bound, but the binding is now
  revoked, removed or unreadable" are different states: the second parks `unknown` and must not
  derive the GitHub default, so a rollback tombstones bindings instead of deleting them.
- The binding is owned by mctl-api (final owner open) and referenced by opaque `sb_` id. Public
  surfaces carry only the id.
- Forgejo issue/PR identity is **undefined** and is only needed for FULL_FORGEJO_PROVIDER. It
  would be `{provider, host, repo_id, issue_or_pr_id}` plus head and base SHA for a PR, and must
  be specified before that option can be costed.

Provider interfaces (illustrative signatures):

```python
class SourceProvider(Protocol):            # F1
    name: str
    def resolve(self, ref: SourceRef) -> ResolvedSource: ...   # raises ProviderUnknown
    def clone(self, ref: SourceRef, dest: Path, depth: int, sha: str) -> str: ...
    def credential(self, ref: SourceRef, scope: Literal["read", "write"]) -> Credential: ...

class ChangeProvider(SourceProvider):      # F2
    def push_branch(self, ref, branch, lease: str | None) -> str: ...
    def open_change(self, ref, branch, base_sha, title, body) -> ChangeRef: ...
    def read_change(self, ref, change_id) -> ChangeSnapshot: ...
    def comment(self, ref, change_id, body) -> None: ...

class CheckProvider(Protocol):             # F2/F3
    def required_checks(self, ref, head_sha) -> CIStatus: ...
    def publish_check(self, ref, head_sha, context, state, producer) -> None: ...

class MergeProvider(Protocol):             # F3
    def merge(self, ref, change_id, expected_head_sha, expected_base_sha) -> MergeResult: ...
    # The merge operation itself must enforce expected head AND base atomically. If Forgejo
    # cannot, F3 records NO-GO for governed merge; a re-read before the call is not a substitute.
```

Every method raises a typed `ProviderUnknown` on non-2xx, truncation or timeout and never returns
an empty or default value on failure. The GitHub implementation would wrap the existing functions
without changing behaviour. Policy checkpoint action names would gain a host-neutral alias
(`scm.git.push` with `metadata.host`) while the `github.*` names stay.

### Pinned values that must stay byte-identical (golden vectors for oracle 1)

Read from the code at the pinned mctl-agents SHA; computed with the functions in
`orchestrator/temporal/issue_ref.py`. They are recorded here as data, not as test code. The
example issue is `https://github.com/mctlhq/mctl-agents/issues/1169`.

| Value | Pinned result | F1 change that must keep it unchanged |
|---|---|---|
| `workflow_id_for(issue_url)` | `dev-loop-mctlhq-mctl-agents-1169` | any new parser or provider-aware `IssueRef` |
| `request_engine_ref(wf, "xr_EXAMPLE")` | `dev-loop-mctlhq-mctl-agents-1169#xr_EXAMPLE` | engine-ref helpers |
| `run_engine_ref(wf, "EXAMPLE")` | `dev-loop-mctlhq-mctl-agents-1169#run_EXAMPLE` | engine-ref helpers |
| `loop_id_of_engine_ref(ref)` | splits on first `#`, returns the workflow id | engine-ref helpers |
| Target repo of an unbound issue | issue repo name (`mctl-agents`); remote `mctlhq/<service>` | `_target_repo`, `_clone_target` |
| Policy action names | `github.issue.comment`, `github.git.push`, `github.pull_request.create`, `.merge`, `.comment`, `github.issue.label` | policy checkpoint aliasing |
| mctl-api `WorkflowIDForIssueURL` | `dev-loop-mctlhq-<repo>-<n>` (same format) | mctl-api binding work |
| ADR 025 receipt hashes | `mctl-api@6655fe2:internal/reviewreceipts/testdata/review_receipt_vectors.json` | `ReviewSubject` host/repo_id extension (optional field, GitHub default keeps hashes) |

## 7. Slices, ownership, migration, rollback

Repository ownership: mctl-agents owns provider adapters; mctl-api owns the binding store and its
ingress; mctl-gitops owns NetworkPolicy, bot teams and CI templates; .github owns the review gate
controller.

| Slice | Scope | Repos | Estimate | GO prerequisite | Rollback |
|---|---|---|---|---|---|
| F0 | this document | mctl-agents (docs) | 2-3 days | owner approval of the proposal | revert the docs PR |
| F1 | read-only source binding, Forgejo `SourceProvider.resolve/clone`, investigator only, read-only bot token, scoped NetworkPolicy | mctl-agents, mctl-api, mctl-gitops | F1a (synthetic repository only): 21-35 days; F1b (real private code): not estimated; the earlier 6-9 days did not include a ProposalStore or a provider policy and did not itemize the binding store as its own work (mctlhq/mctl-agents#1174) | owner GO, default-deny provider policy, ProposalStore research result, gitops GO | revoke (tombstone, not delete) the `source_bindings` records and revert the adapter; unbound GitHub issues are unaffected; a run that started with a binding parks `unknown` if its binding is revoked or unreadable and never falls back to the GitHub default |
| F2 | Forgejo branch/PR, Argo CI producer publishing commit statuses | mctl-agents, mctl-api, mctl-gitops | 10-15 days | owner GO | disable the Forgejo provider, remove write team |
| F3 | independent head-bound review, gated merge, `ReviewSubject` host/repo_id | mctl-agents, mctl-api, .github | 10-15 days | owner GO; alignment with #281/#905/#986 | optional field removed; merges on Forgejo disabled |
| F4 | signed immutable artifact, release/rollback, synthetic full-cycle E2E | mctl-gitops, mctl-agents | 8-12 days | owner GO | revert gitops values to the prior digest |

Dependency map: F1 -> F2 -> F3 -> F4 on the identity model. F3 also depends on ADR 025 Tier B
(mctl-api) and on mctl-agents#986/#905/#907/#906, all open at the time of reading. F1 does not
depend on review work.

Migrations: an mctl-api `source_bindings` table (F1) and an additive `host`/`repo_id` extension
to `ReviewSubject` (F3), to be proven with the ADR 025 vectors.

Synthetic E2E fixture (spec only, not created): one private synthetic Forgejo repository on
git.mctl.ai with no real product code, owned by a single-repo bot team (read-only for F1,
write for F2), a single commit-status producer account, and a protected `main`.

## 8. Acceptance oracles (for the future synthetic E2E; not executed here)

1. An issue with no binding gives `workflow_id_for` and engine refs equal to the pinned values in section 6.
2. A binding with host `evil.example` is refused with `source_host_unknown`; no clone.
3. A binding whose repo_id does not match the live repo is refused with `source_repo_id_mismatch`.
4. Forgejo 5xx or timeout: the step is `unknown`, the loop parks, no proposal, no comment.
5. A second binding for the same issue: 409 `source_binding_exists`.
6. Duplicate start or poll: exactly one Temporal run and one PR.
7. Head moved after review: receipt `stale`, merge refused.
8. Base moved: receipt `stale`, merge refused. If the merge cannot enforce the expected base, F3 is NO-GO.
9. Reviewer equals author or implementer execution: `self_review_refused`.
10. A status from a non-producer account with the right context is ignored; the gate is unmet.
11. CI red on the head: merge refused.
12. Direct bot push to protected `main` is rejected by Forgejo (LIVE_PASS/LIVE_FAIL recorded).
13. An artifact digest that differs from the built digest makes the deploy refuse.
14. The existing GitHub DevLoop regression suite passes unchanged.
15. Denied tenant or repo: `source_binding_forbidden`.
16. A required check missing on the exact head: merge refused.
17. A receipt whose reviewer identity or signature cannot be authenticated is refused, never treated as absent or pass.
18. A merge or push that bypasses the gate (direct API call, admin override) is refused or recorded as NO-GO for that slice.
19. A merge call with an unknown outcome (timeout, 5xx) is not retried blindly; recovery re-reads and parks `unknown` if it cannot tell.
20. The owner decision is bound to the proposal/diff digest. Technical verdict, owner MFA approval and merge authorization are three separate gates.
21. Forgejo-sourced proposal, prompt, log or private repo name reaching a public GitHub issue or public gitops is refused; only sanitized summaries and opaque `sb_` IDs are allowed.
22. Forgejo-sourced code, diffs, private reports, prompts or logs sent to a model provider without an approved provider-policy entry for the repository class (default deny) are refused (checked separately from 21).
23. A checkout that cannot produce the sealed `source_sha`, or produces another commit, is refused with `source_sha_mismatch`; the loop parks `unknown`.
24. Build and publish separation (added in this document to give the secrets threat a named oracle; design.md should adopt it). Three separately checked conditions: (a) the build pod spec has no Vault mount and no Forgejo write token (static check of the rendered spec); (b) a build step that attempts to read a secret path or call a Forgejo write endpoint is denied, and the denial is recorded as evidence whether or not the build then fails; (c) publishing happens only in a separate step that never executes PR-controlled code and accepts an artifact digest only from a trusted result of a successful build that is bound to the expected head and to a publish authorization; a missing or mismatching result, head or authorization denies publication, so PR-controlled code cannot initiate a publish.
25. A run that started with a binding, whose binding record is later revoked, removed or unreadable, parks `unknown`; it never derives the GitHub default source (rollback of F1 keeps this distinction).

## 9. Alternatives not chosen

- FULL_FORGEJO_PROVIDER now: doubles the identity surface (issue polling, comments, human input),
  needs a CI producer and branch-protection semantics that are NOT_RUN, about 35-50 days before value.
  The F1 interface is a strict subset, so it stays reachable.
- DEFER_PRIVATE_GITHUB: keep private repos on GitHub with no code change. This is the fallback if
  the provider policy (default deny) names no available provider for private code, or #451 does not need off-GitHub hosting.
- Mirroring the Forgejo repo to private GitHub: rejected by the issue (exports private source).
- Forgejo Actions for CI: deferred; adds a privileged runner and new egress, while Argo already
  provides isolated builds.

## 10. CI and artifact notes (recorded for F2/F4)

- F2 CI: Argo Workflows plus the Forgejo commit status API; reconciled polling by a Temporal
  activity (as in `pr_state.get_pr_state`) instead of webhooks. One bot account in a
  single-repo write team is the only trusted producer; untrusted PR code runs in a pod without
  Vault or Forgejo write credentials, and publishing is a separate step.
- F4 artifacts: Argo build -> Forgejo registry (chunked upload because of Cloudflare's 100 MB
  body limit) -> gitops values pinned by digest -> ArgoCD; signed (cosign) with SBOM attestation.
  Risks: no package pruning, 4G owner cap, 10Gi shared RWO volume, restore of registry metadata
  NOT_RUN.

## 11. Corrections and owner decisions (2026-12-02)

**What #426 is.** mctlhq/.github#426 is the External Connector Governance, Data Sovereignty and
Usage Economics epic. Google Workspace is its first policy case. Its W4 (versioned provider policy
profile: allowed purposes and routes, data classes, retention, processors; unknown or stale policy
fails closed) is a candidate mechanism for the decision below. It contains no decision about
private source code. Sections 1, 5, 7, 8 and 9 were corrected accordingly.

**What was checked about private code.** The DevLoop agent workflows call a model provider API (the
destinations are listed in the egress runbook's traffic inventory, derived from workflow definitions,
not from logs). A spot check on 2026-12-02 found six DevLoop repositories (mctl-api, mctl-agents,
mctl-telegram, mctl-gitops, mctl-portal, mctl-claude-remote) all public. That shows the visibility of
those six repositories only. The issue-URL parser accepts any `mctlhq` repository by URL format and
does not check visibility, and visibility says nothing about content that enters through other
inputs. Whether any private-derived content reaches a model provider today is **not established**;
the full set of inputs and actual transfers is the subject of mctlhq/mctl-agents#1173. A
Forgejo-hosted private repository would be a new, deliberate data class, and the default of this
document, "no" until an owner decision, stands.

**Egress.** Evidence: the checked-in configuration at `mctl-gitops@13169d3a` (desired state; the
deployed state, the actual traffic and any enforcement are NOT_RUN). The agent-egress proxy is
configured for observation and logging, with no provider allowlist. Routing of the agent workflows
through it was merged as mctlhq/mctl-gitops#2163. The hostname allowlist and a default-deny egress
policy for agent pods are not in that configuration; mctlhq/mctl-gitops#2159 is open, and its
2026-11-18 comment says proxy routing is not pod-level enforcement. Agent profiles declare
`approved-providers-only`. Confirmed pod-level enforcement is therefore absent from the evidence
read: this control cannot be counted for F1b, and this document must not be read as saying that
private code is protected from unapproved providers by the network layer. The rollout stages are
tracked in the owning repository.

**Private proposals.** Proposals live in the public GitOps repository (`orchestrator/temporal/activities/proposals.py:48,107,259,311` read at the pin in section 2), and the approval digest is computed over files read from it (`orchestrator/proposal_state.py:167`). For a bound private source `design.md` and `tasks.md` can reveal the source, so they cannot be written there. A ProposalStore (private repository, store in mctl-api, or a public reference plus digest) touches the approval contract, the decide page, the supersede tick, the implementer and shepherd reads and the status flip. The F0 estimate for F1 did not include it; mctlhq/mctl-agents#1174 gives a corrected estimate with this as the dominant uncertainty, and mctlhq/mctl-agents#1173 is the research.

**Limits of the checks behind this document.**

- Everything is static reading at pinned SHAs (mctl-agents `4355358`, mctl-api `6655fe2`, .github
  `3818e53`, mctl-gitops `005bced` for the rows in 3.3 and `13169d3a` for the egress facts above).
  Nothing was run against Forgejo, the cluster, the network path, the egress proxy, its logs or any
  provider. Reachability, enforcement, retention and restore claims are NOT_RUN.
- The Forgejo API facts come from the API schema in the source tree at tag `v15.0.9`, not from a
  running instance. Behaviour (status contexts, merge refusal, branch protection) is unverified.
- Review: two reviewers (a second agent, read-only, six rounds on the original text and one on this
  revision; and the Claude pull-request review) read the same pinned text. Their independence is
  that of the reviewer, not of the evidence. Neither ran live probes against Forgejo, the cluster or
  any provider; the second agent ran local read-only searches and pure-function calls on pinned code.
  The routes by which private data could reach a provider, and the content of provider requests,
  were not examined.
- Estimates are made by reading code and are not measured. The ProposalStore range is a placeholder.
- The consumer and controller inventory is partial and says so in section 3.3.
- The inventory of leak channels for private DevLoop artifacts has not been done
  (mctlhq/mctl-agents#1173).
- Mutable GitHub metadata was read through the API on 2026-12-02: repository visibility and the
  state of issues and pull requests. These are point-in-time observations.

**Owner decisions recorded.** D1 repository classification and per-provider access under a
versioned policy, default deny for private code. D2 mctl-api owns the immutable SCM binding; no
implementation started. D3 the preferred network path is in-cluster. D4 GO_RESEARCH on a
ProposalStore and the leak-channel audit. D5 F1 is re-estimated with its dependencies.
**Not authorized:** GO_IMPLEMENT for F1, any production pilot with real private code before the security gates in
mctlhq/mctl-agents#1174, and any change to Forgejo, credentials, runners or the cluster.
