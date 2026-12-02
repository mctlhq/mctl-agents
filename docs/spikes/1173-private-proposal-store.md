# Spike 1173: ProposalStore for private proposals and leak-channel audit

Refs mctlhq/mctl-agents#1173 (retry issue: mctlhq/mctl-agents#1178; parent spike mctlhq/mctl-agents#1169,
owner decision D4 of mctlhq/mctl-agents#1174). Delivered as a docs-only change, like
`docs/spikes/1169-forgejo-source-provider.md`. This report was produced by reading code and gitops desired
state only. No live probe was made and no private source was used. No live-probe status is
recorded anywhere in it.

## 1. Decision

| Field | Value |
|---|---|
| proposal_store_decision | FORGEJO_PRIVATE_REPO |

Deciding facts:

1. The approval contract is file- and git-shaped: `content_digest_of` (`orchestrator/proposal_state.py:191`)
   hashes four named files (`PROPOSAL_DIGEST_FILES`, line 167) read at one resolved commit by
   `read_proposal_content_digest` (`orchestrator/temporal/activities/proposals.py:289`). A private git
   repository keeps that contract unchanged; only the reader's remote changes. `MCTL_API_STORE` must
   re-prove byte equality of the digest and rewrite every file-based reader.
2. The readers already fail closed: only 404 means absent, every other failure raises
   `ProposalListingError` (`proposals.py:54,331`). A private-store reader can reuse the same rule.
3. A private Forgejo repository adds no trust boundary beyond the one F0 already needs (an agent must reach
   `git.mctl.ai` to read bound source at all). `MCTL_API_STORE` would put private-derived text into the
   multi-tenant control-plane database, whose retention for this data class was not read (NOT_RUN).
   `HYBRID_OPAQUE_REFERENCE` leaves a public record whose digest can be confirmed by guessing for short
   content, and whose existence and timing are visible.
4. The write side can use a credential that is never mounted in the Temporal worker, matching the
   existing rule in the approve CWFT (`cwft-mctl-agents-approve.yaml:12-13`).

Residual risks of the chosen option (see section 4): a second reconcile enumerator is needed; Forgejo
availability is a hard dependency of bound runs (an outage parks them `unknown`); the decide page must show
digest and link only, or it needs a read credential (not read, NOT_RUN); the write bot needs its own mutex.
The fallback is `MCTL_API_STORE` if Forgejo availability is judged unacceptable.

This is a recommendation for a separate owner GO on the first slice (S1). It does not authorize
implementation.

## 2. Method and pins

| Repository | Full commit SHA | How read |
|---|---|---|
| mctlhq/mctl-agents `main` | `006b95b9eb273f30e992b335f84ffaae2f4c328a` | local clean clone, `git rev-parse HEAD` |
| mctlhq/mctl-gitops `main` | `c071dff96c0c47a75e5ea8bd6854a0b24d723049` | read-only local worktree, `platform-gitops/` |
| mctlhq/mctl-api `main` | NOT_RUN (not readable in this run) | no checkout available |
| mctlhq/.github `main` | NOT_RUN (not readable in this run) | no checkout available |

All `file:line` citations are at the first two SHAs. The draft in the proposal was written at an earlier
pin; the citations below were re-verified at these pins (for example `GRANT_FRESHNESS_PATCH` is at
`dev_loop.py:373`, `SUPERSEDE_REASON` at `dev_loop.py:382`, `build_slug` at
`run_issue_investigator.py:463`, `_pr_title_and_body` at `run_implementer.py:3798`). Any claim that
depends on mctl-api, mctlhq/.github or the state of mctlhq/mctl-api#218, mctlhq/mctl-gitops#2543,
mctlhq/mctl-gitops#2159, mctlhq/.github#426 or mctlhq/.github#414 is NOT_RUN.

Writer greps (over `orchestrator/**/*.py`, matching lines, `grep -rF --include='*.py'`):

| Pattern | Matches |
|---|---|
| `"gh",` | 42 |
| `post_issue_comment` | 8 |
| `print(` | 512 (58 in `run_issue_investigator.py`) |
| `ApplicationError(` | 40 |
| `update_status_file` | 13 |
| `policy_checkpoint` | 173 |
| `set_attributes` | 13 |

Status legend: IMPLEMENTED = code read; CONFIGURED = gitops desired state read; NOT_RUN = not observed
(never read as absent, safe or unused). P? = can private-derived content reach the channel under today's
code if a bound run existed (Y / N / ?). A Y row is not a leak today, because no bound run exists; it is a
channel a bound run would reach unchanged.

## 3. Leak-channel matrix

Concrete store names, endpoints, buckets and namespaces are withheld: "needs private appendix".

| # | Channel | Writer | Reader | Storage / visibility | Retention | Redaction today | P? | Status | Evidence |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Proposal triplet and `proposed-content.md` | investigator, investigate CWFT | everyone | git, public GitOps | permanent | none | Y | IMPLEMENTED | `run_issue_investigator.py:1402`; `proposal_state.py:167`; `proposals.py:48` |
| 2 | `.status.yaml` (reasons, failure text, refusal) | investigator, approve CWFT, implementer, shepherd, reconcile | everyone | git, public | permanent | none on free text (reason capped at 600 chars) | ? | IMPLEMENTED | `proposal_state.py`; `run_implementer.py:412` |
| 3 | `human-input/request.json` | investigator | worker, issue author | git, public | permanent | none | Y | IMPLEMENTED | `activities/human_input.py:14,58` |
| 4 | Issue comments (proposal link, supersede, implementer notes, reconcile markers) | investigator, worker, implementer | public | GitHub issue | permanent | policy checkpoint records body as digest only; body not screened | Y | IMPLEMENTED | `run_issue_investigator.py:1409`; `dev_loop.py:2594`; `activities/issue_state.py:114` |
| 5 | Issue title and body | issue author | public | GitHub | permanent | none | ? (author-controlled; slug source) | IMPLEMENTED | `run_issue_investigator.py:463` |
| 6 | Branch `feat/agents-<slug>` | implementer | target repo readers | git ref | until deleted | none | N (slug only, derived from public title) | IMPLEMENTED | `run_implementer.py:1987` |
| 7 | PR title, body, diff, comments; commit messages | implementer, shepherd | target repo readers | target host | permanent | none | Y (diff is source) | IMPLEMENTED | `run_implementer.py:3798` |
| 8a | Review bot comments: gate that reads them | shepherd | shepherd | in-memory | run | none | Y if a bound diff reaches GitHub | IMPLEMENTED | `run_shepherd.py:157` |
| 8b | Review bot comments: the bots themselves | Claude and Codex review bots | PR readers | GitHub PR | permanent | none | Y if a bound diff reaches GitHub | NOT_RUN | `run_shepherd.py:157` (installation not read) |
| 9 | Argo workflow parameters | mctl-api submit | cluster admins, Argo UI | Argo CR, archive (needs private appendix) | 86400 s for investigate/implement/approve CRs, 259200 s for shepherd/reconcile; archive NOT_RUN | none | ? (service, slug, repo) | CONFIGURED | `cwft-mctl-agents-investigate.yaml:59`; `cwft-mctl-agents-shepherd.yaml:88`; `activities/argo.py` |
| 10 | CWFT step logs (stdout, stderr, `gh` and `git` errors) | investigator, implementer, shepherd | platform admins | Argo log archive (needs private appendix) | NOT_RUN | not applied to stdout | Y | IMPLEMENTED | 512 `print(` matches; 58 in `run_issue_investigator.py` |
| 11 | Worker logs and log aggregation | Temporal worker | platform admins | log aggregation (needs private appendix) | NOT_RUN | none on error text | ? (URLs in `ProposalListingError`) | IMPLEMENTED | `proposals.py:96,129,184,265` |
| 12 | Temporal history (inputs, results, errors, memo) | worker | platform admins, Temporal UI | Temporal persistence (needs private appendix) | NOT_RUN | token kept out; no content screen | ? | IMPLEMENTED | `delegated_approval.py` header; 40 `ApplicationError(` matches |
| 13 | Traces | worker, agents | platform admins | tracing backend (needs private appendix) | NOT_RUN | key denylist, length cap, credential shapes | ? (short ids pass) | CONFIGURED | worker values `MCTL_TRACE_WORKFLOW_TYPES` line 138, `MCTL_TRACE_ARGO_PARAM` line 142, `otel:` line 264; `tracing_sdk.py`; `redaction.py`; 13 `set_attributes` matches |
| 14 | Model-usage records | `usage_ledger` | platform admins | mctl-api ledger | NOT_RUN | counts only | N (but `target_repo` names a repository) | IMPLEMENTED | `usage_ledger.py` header |
| 15a | Decide notification: message text | `decide_notify` | chat members | Telegram, third party | third party | no proposal text; ids checked | N | IMPLEMENTED | `activities/decide_notify.py` header |
| 15b | Decide notification: enablement in production and the `cd`/`xd` digests in the button URL | `decide_notify` | chat members, third party | Telegram | third party | none | ? (content digest leaves the platform) | NOT_RUN | no `DEVLOOP_NOTIFY_TELEGRAM_*` key in worker values means "not set in that file", not "disabled" |
| 16 | Work items, intents, executions, requests | mctl-api via `work_context/client.py` | tenant members | mctl-api DB | NOT_RUN | secret-shape refusal on intents | ? (free text) | IMPLEMENTED | `orchestrator/work_context/client.py` |
| 17 | ContextSnapshots | investigator | tenant members | mctl-api | NOT_RUN | hashes only; locator and selector bounded to 2048 chars | ? (locator may name a private path) | IMPLEMENTED | `context_snapshot.py:104-108` |
| 18 | Evidence envelopes | `evidence_producer` | platform admins | mctl-api | NOT_RUN | shape screen | ? | IMPLEMENTED | `evidence_producer.py`; `execution_evidence.py`; `redaction.py` |
| 19 | Review receipts and spike reports | reviewers, `review_receipts.py` | admins, public | mctl-api and public repo | permanent | none | Y (a report about a private run) | IMPLEMENTED | `review_receipts.py` header |
| 20 | Grants and decision contexts | mctl-api | admins, decide page | mctl-api DB | NOT_RUN | n/a | digest only | NOT_RUN | `delegated_approval.py`; mctl-api not read |
| 21 | Decide page rendering | mctl-api | owner | mctl-api web | n/a | NOT_RUN | ? | NOT_RUN | not read |
| 22a | Temporary clone and prior-state directories | CWFT pods | pod | ephemeral volume | pod lifetime | cleanup on exit | Y | IMPLEMENTED | `run_issue_investigator.py:1189`; `run_implementer.py:5717` |
| 22b | Work volume claim | Argo | pod | PVC | garbage-collected on completion (investigate, approve) | n/a | Y | CONFIGURED | `cwft-mctl-agents-investigate.yaml:65`; `cwft-mctl-agents-approve.yaml:53` |
| 23 | Argo input/output artifacts (implementer handoff) | implement CWFT | fallback step | artifact repository (needs private appendix) | NOT_RUN | none | Y if enabled | NOT_RUN | `run_implementer.py:5717` |
| 24 | Model provider requests and responses (agent runs, shepherd normalize) | agent SDK in CWFT pods | Anthropic | provider | NOT_RUN | none (the prompt is the content) | Y | IMPLEMENTED | `config/model-policy.yaml`; `tracing.agent_run` |
| 25 | Review bots' provider calls | GitHub Apps | Anthropic, OpenAI | provider | NOT_RUN | none | Y if a bound diff reaches GitHub | NOT_RUN | `run_shepherd.py:157` |
| 26 | Handoff files between lead, Codex and slots | operators and agents outside this repo | operators | unknown | unknown | unknown | ? | NOT_RUN | not in any repository read |
| 27 | Policy checkpoint records | `policy_checkpoint` | platform admins | mctl-api, evidence | NOT_RUN | body as digest only | N for body; service and slug appear | IMPLEMENTED | `run_issue_investigator.py:1464-1468`; 173 `policy_checkpoint` matches |
| 28 | Approve CWFT gitops commit (flip) | approve CWFT, shared deploy key | everyone | git, public | permanent | none | ? (status text, approver id) | CONFIGURED | `cwft-mctl-agents-approve.yaml:15,29,103` |

Channel classes required by the issue are all covered. Not found by the extra greps: any additional
public writer beyond rows 1-7 and 28 (all `gh` call sites in `orchestrator/` write issues, PRs, comments
or contents of the target or gitops repository). Gitops CWFT files read for rows 9, 22, 23, 28: investigate,
implement, approve, shepherd, reconcile. The reconcile CWFT reads `.status.yaml` over the GitHub API and
holds no private-store reader today.

Retention facts (task 3): the CWFT `ttlStrategy` values above are the only retention numbers read. The
Argo log archive, artifact repository, Temporal persistence and UI access, log aggregation, tracing
backend and Forgejo backup schedule were not read at their configuration source: all NOT_RUN.

## 4. ProposalStore comparison

Interface (illustrative, not created by this issue): a `ProposalStore` protocol selected only by the
binding record, never by issue text, labels or comments. `GitHubGitopsStore` wraps today's functions
unchanged; `ForgejoPrivateStore` is new. Methods: `find_slug`, `read_status`,
`read_content_digest -> (digest, commit)`, `read_human_input`, `write_proposal`, `flip_status`.

| Criterion | (a) FORGEJO_PRIVATE_REPO | (b) MCTL_API_STORE | (c) HYBRID_OPAQUE_REFERENCE |
|---|---|---|---|
| Digest-bound approval | same `content_digest_of`, four files at one private commit; only the reader changes | server-side digest must equal `content_digest_of` byte for byte | public digest must match private content; two reads |
| Decide page | digest and link, or a read-only credential (not read) | native | as the private half |
| Supersede and freshness (`check_grant_freshness`, `delegated_approval.py:200`; `GRANT_FRESHNESS_PATCH`, `SUPERSEDE_REASON`) | logic unchanged; the reader is swapped. Unreadable digest stays `UNAVAILABLE` | unchanged; reader is an API call | stub and content may diverge, so `unknown` |
| Implementer and shepherd reads (`run_implementer.py:247`, `run_shepherd.py`, `activities/gitops_state.py`) | CWFT clones the private repo; state-dir semantics kept | new API reader; file paths change | as (a) or (b) plus the stub |
| Flip writer (approve CWFT) | approve CWFT with a single-repository write bot and its own mutex, not the shared gitops deploy key | mctl-api, atomic with the grant | two writes |
| Reconcile sweep | second enumerator, or loop-owned reconcile for bound proposals | API enumerator | public sweep sees a stub: leaks existence and timing |
| Recovery | git history; backup schedule NOT_RUN here | DB backups (not read) | both |
| Rollback | stop selecting the store; bound runs park `unknown`; archive the repo | disable endpoint; content stays in the DB | both |
| Added leak surface | none public; same host as the source | private content in a multi-tenant control-plane DB | guess-and-confirm of a public digest unless keyed; existence and timing |
| GitHub byte-identity | kept | kept | kept |
| Effort (estimated) | 10-15 days, 3 repos | 15-22 days, mctl-api heavy | 16-24 days |

The evidence did not rank another option higher than (a), so the hypothesis stands. Option-dependent
oracles O1, O2 and O6 below are written for (a). For (b) they would read: O1 no bound content in public
GitOps and none in any public API response; O2 the API write endpoint refuses a request whose bound
binding is missing; O6 the stored digest is never returned to a public surface.

## 5. Fail-closed semantics

- The store kind is selected once at loop start from the binding and recorded in loop state. An issue
  without a binding uses `GitHubGitopsStore`, unchanged.
- The private store raises a typed `StoreUnknown` on transport errors and non-2xx. 404 means "absent"
  only for a path at a resolved commit (mirrors `_read_file_at`, `proposals.py:331`). A 404 caused by lost
  access is not proof of absence.
- The write path takes its remote only from the store object. A guard refuses any bound write whose
  resolved host and repository equal `GITOPS_REPO` (`proposals.py:48`) or the public GitHub host.
- A binding revoked, removed or unreadable after start is treated as bound and parks the loop `unknown`
  (consistent with F0 oracle 25). It never falls back to the public store.

Test specifications (next slice writes them; none exists):

- T-fc-1: a bound run whose store configuration resolves to public GitOps is refused before any write.
- T-fc-2: a store transport error parks `unknown`, posts no comment and makes no public write.
- T-fc-3: an unbound run equals golden vectors for proposal path, slug, digest, workflow id, comment
  text, PR title and body, and the flip CWFT input.

## 6. Identity and authority

| Role | Identity (class) | Scope | Where used |
|---|---|---|---|
| Read | Forgejo bot in a read-only team | the store repository only | investigate, implement, shepherd CWFT pods; the decide page only if it renders content |
| Write | separate Forgejo bot in a single-repository write team | the store repository only | investigate and approve CWFT steps under a dedicated mutex; never mounted in the Temporal worker |
| Short-lived read | per-execution token | one execution | candidate via mctlhq/mctl-api#218 |

The shared gitops deploy key and its bypass (mctlhq/mctl-gitops#2543) must not be extended to the private
store. State of mctlhq/mctl-api#218 and mctlhq/mctl-gitops#2543: NOT_RUN (not read). Credential names: needs
private appendix.

## 7. Provider data handling

| Path | Provider | Control today | Gate |
|---|---|---|---|
| Investigator, implementer, shepherd agent runs | Anthropic | `config/model-policy.yaml` selects models, not data classes | D1 of mctlhq/mctl-agents#1174; egress enforcement mctlhq/mctl-gitops#2159 (state NOT_RUN); mctlhq/.github#426 W4 is a candidate mechanism |
| Shepherd review-findings normalize | Anthropic | same | same |
| Claude review bot on GitHub PRs | Anthropic via GitHub App | installation not read (NOT_RUN) | D1 is the required condition; mctlhq/.github#414 is a candidate mechanism |
| Codex review bot | OpenAI via GitHub App | installation not read (NOT_RUN) | same |
| Operator Codex handoffs | OpenAI | unknown (NOT_RUN) | D1 |

Rule carried from F0 (oracle 22): without an approved provider-policy entry for the repository class and
provider, no private-derived content is sent to any provider. This report does not decide D1.

## 8. Threat model

| Threat | Matrix rows | Control (option a) | Oracle |
|---|---|---|---|
| Bound proposal written to public gitops | 1, 2, 3, 28 | binding-selected store; public-remote guard | O1, O2 |
| Fallback to the public store on outage | 1, 20 | `StoreUnknown`, park `unknown` | O3 |
| Comment or PR body reveals private path or content | 4, 7, 8a, 8b | templated bodies with an opaque binding id only | O4 |
| Error text carries private names into logs or Temporal | 10, 11, 12 | error text names store kind and binding id only | O5 |
| Public digest enables content confirmation | 15b, 20 | no digest on public or third-party surfaces, or keyed | O6 |
| Private content to a provider without a decision | 24, 25, 26 | provider-policy gate (D1) | O7 |
| Write credential reaches worker or PR code | identity | CWFT-only credential | O8 |
| Binding revoked mid-run | all | treated as bound; park `unknown` | O9 |
| Rollback deletes evidence | store | archive; tombstone binding | O10 |
| Slug or title (author-controlled) leaks into path, branch, PR title | 5, 6, 7 | treat title as public; slug policy for bound runs | O4, O11 |
| Telemetry, usage and snapshot metadata name a private path | 13, 14, 16, 17, 18, 27 | locator and attribute policy | O5 |

## 9. Acceptance oracles (future implementation; none executed)

- O1 (rows 1, 2, 3, 28): a bound run writes nothing under public `agents-state/`; the public GitOps diff for that issue is empty.
- O2 (rows 1, 2, 28): a bound run whose store resolves to public GitOps is refused before any write.
- O3 (rows 1, 20): a Forgejo timeout or 5xx during read, write, digest or flip parks `unknown`; no comment; public store untouched.
- O4 (rows 4, 5, 6, 7, 8a, 8b): every issue comment and PR body of a bound run matches a fixed template (opaque binding id, workflow id, closed-vocabulary status).
- O5 (rows 10, 11, 12, 13, 14, 16, 17, 18, 27): logs, Temporal failures, traces and records of a bound run contain no private name or path (checked with a synthetic canary string).
- O6 (rows 15a, 15b, 20): no content digest of a bound proposal appears on a public surface or third-party notification.
- O7 (rows 24, 25, 26): without a provider-policy entry, a bound run makes no model call over private-derived content.
- O8 (rows 22a, 22b, 23): the rendered worker pod spec mounts no private-store write credential, and artifacts carry no bound content.
- O9 (all rows): a binding revoked after start leads to `unknown`, never the GitHub default.
- O10 (rows 2, 19): rollback archives; evidence is not deleted.
- O11: for an unbound issue, path, slug, digest, comment body, PR title and body, and workflow id equal golden vectors, and the existing GitHub DevLoop regression suite passes unchanged.

## 10. Estimate and decomposition

All numbers are estimated. Nothing was measured except the facts listed after the table.

| Slice | Scope | Repos | Estimate | Rollback |
|---|---|---|---|---|
| S0 | this report | mctl-agents (docs) | 2-3 days | revert the docs PR |
| S1 (smallest next) | `ProposalStore` protocol, `GitHubGitopsStore` wrapping today's readers byte-identically, golden vectors, T-fc-1 and T-fc-3 | mctl-agents | 3-4 days | revert; no runtime change |
| S2 | store repository, read and write bot teams, network admission | mctl-gitops | 2-3 days | remove teams and policy; archive the repo |
| S3 | private store reader and writer, CWFT store selection, fail-closed parks | mctl-agents, mctl-gitops | 4-6 days | stop selecting; bound runs park `unknown` |
| S4 | decide page digest and link for bound grants; binding-to-store field | mctl-api | 2-4 days | feature off |
| S5 | channel remediation: templated comments and PR bodies, error scrubbing, digest omission, locator policy | mctl-agents, mctl-api | 4-7 days | per-change revert |
| S6 | synthetic end-to-end run on a synthetic private repo (O1-O11) | all | 3-5 days | n/a |

Dependencies: S1 -> S3 -> S6; S2 -> S3; S4 needs the mctl-api binding store (D2 of mctlhq/mctl-agents#1174); S5 after S1; S3-S6 gated on D1 (provider policy) and an F1 GO.
Ownership: mctl-agents (store, guards, templates), mctl-gitops (repository, teams, policies, CWFTs),
mctl-api (decide page, bindings).
Measured: digest file list, reader and writer sites cited, worker image tag 1.117.5 (worker values line 45),
CWFT `ttlStrategy` values.

## 11. Blockers and unknowns

- Blocked: any slice beyond S1 needs the D1 provider-policy decision and an F1 GO.
- NOT_RUN: decide page content (assumed digest and link); state of mctlhq/mctl-api#218,
  mctlhq/mctl-gitops#2543, mctlhq/mctl-gitops#2159, mctlhq/.github#426 W4, mctlhq/.github#414.
- NOT_RUN: retention of the Argo log archive, artifact repository, Temporal history, log aggregation and
  tracing backend (needs private appendix where it names a store).
- NOT_RUN: Telegram notifier enablement in production; location and retention of lead, Codex and slot
  handoff files (needs an owner statement).
- Open design question: reconcile of bound proposals: second enumerator or loop-owned reconcile.
- Open question: whether the bound issue's title is public. This report treats it as public and
  author-controlled (it feeds the slug, branch and PR title).
- mctl-api and mctlhq/.github were not read at all (no SHA pinned).

## 12. Sanitization check

Content rule: no addresses, no host names other than `git.mctl.ai`, no tailnet names, no private
repository, tenant or principal names, no secret names or values, no log excerpts. Repositories are cited
as `owner/repo#N`. The platform tenant is not named.
Patterns grepped over this file: IPv4 (`[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+`), IPv6 (hex groups with colons),
URL schemes (`https?://`), and host-name shapes (`[a-z0-9-]+\.(ai|com|io|net|org|dev|ts\.net)`).
Result: zero hits other than `git.mctl.ai`.
