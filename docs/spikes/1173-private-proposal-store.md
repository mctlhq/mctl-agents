# Spike 1173: ProposalStore for private proposals and leak-channel audit

Refs mctlhq/mctl-agents#1173 (retry issue: mctlhq/mctl-agents#1178; parent spike mctlhq/mctl-agents#1169,
owner decision D4 of mctlhq/mctl-agents#1174). Delivered as a docs-only change, like
`docs/spikes/1169-forgejo-source-provider.md`. This report was produced by reading code and gitops desired
state only. No live probe was made and no private source was used. No live-probe status is
recorded anywhere in it. Revised after an independent review of the first head (REJECT): the pins, the
matrix, the decision, the oracles and the estimates below are re-derived, not patched.

## 1. Decision

| Field | Value |
|---|---|
| proposal_store_decision | MCTL_API_STORE |

The first draft of this report held `FORGEJO_PRIVATE_REPO` as a hypothesis. Re-derived from the evidence, the
comparison in section 4 is close, and it tips to `MCTL_API_STORE`. Confidence: moderate. The deciding facts
are statically confirmed (read from code and YAML, not run):

1. The digest does not need git. `content_digest_of` (A:orchestrator/proposal_state.py:191) is a pure
   function: SHA-256 over four named files, each framed by name and length, a missing file framed as `-`
   (`PROPOSAL_DIGEST_FILES`, line 167). It is already implemented twice (Python and the approve CWFT shell,
   pinned by shared vectors, comment above line 167) and mctl-api already carries a pure Go port of another
   Python contract with shared vectors (P:internal/reviewreceipts/types.go:1-5, `vectors_test.go`). A third
   port is incremental work, not a new kind of risk. What git gives the Forgejo option is one resolved
   commit for the four reads (A:orchestrator/temporal/activities/proposals.py:289-330); a content row
   written in one transaction would give the same consistency (an expectation, not yet shown).
2. The flip and the grant could be one atomic step in `MCTL_API_STORE`; this is NOT_RUN, an expectation and
   not an established advantage. Existing grants are rows with an
   `artifact_hash` digest (P:internal/workitems/action_approvals.go:259) changed under a row lock
   (P:internal/workitems/action_approvals.go:838, `FOR UPDATE`; transactions at
   P:internal/workitems/store.go:270). With a git store the flip is a second writer (the approve CWFT,
   G:argo-workflows/cluster-templates/cwft-mctl-agents-approve.yaml:12-15,29) and a grant that can drift from it. What the code read does show: a grant row is changed under a row lock.
   That one transaction can also cover a new content version and the grant is not shown by it, is not built
   and not tested (NOT_RUN).
3. Fewer new authorities. Agent pods already write to mctl-api (A:orchestrator/work_context/client.py,
   matrix row 16) and the scoped-token work (mctlhq/mctl-api#218) is the candidate for per-execution
   credentials. The Forgejo option adds a write bot, its team, a dedicated mutex and a network admission
   entry for the approve, reconcile and, later, implement and shepherd pods. The network plan in
   mctlhq/mctl-agents#1174 admits only the investigate step, read-only, and says the other agent workflows
   must not get that access. A Forgejo ProposalStore contradicts that plan unless the owner widens it.
4. The owner must be able to read what is approved. The decide page shows ids, target, risk and expiry and
   compares digests; it renders no proposal text (P:internal/api/handlers_devloop_decide.go:560-611,
   comparison at line 578). For a private store the owner needs a
   reading path under the same sign-in: an extension of an existing MFA-gated handler (same file, lines 123
   and 540-546) for `MCTL_API_STORE`; a separate Forgejo identity for the owner for `FORGEJO_PRIVATE_REPO`
   (not read, NOT_RUN). Neither option has a finished integration; this is the same new work, cheaper to
   attach to the existing page.
5. `HYBRID_OPAQUE_REFERENCE` leaves a public record whose digest can be confirmed by guessing for short
   content, and whose existence and timing are visible, and it needs two writes.

The strongest case for `FORGEJO_PRIVATE_REPO`, which this report does not dismiss: the existing readers
and CWFTs are file- and git-shaped, so the code change to existing readers is smaller; git history gives
versions and diffs for free (a content store needs an immutable versions table); a single-repository team
is a narrower access list than a shared database; estimated effort is lower (section 10). These are real,
and they are why the call is close. They do not outweigh facts 2 to 4.

Residual risks of the chosen option (`MCTL_API_STORE`):

- Private-derived text would sit in the control-plane database. Its retention, backup and per-tenant
  access for this data class were not read (NOT_RUN). A retention sweep pattern exists for intent text
  (P:internal/workitems/store.go:67) but none exists for proposal content.
- A new write and read endpoint on a service with a public surface: authorization, size limits and safe
  rendering of proposal text on the owner page are new attack surface.
- Every file-based reader and the commit-and-push steps of the investigate and implement CWFTs must be
  replaced for bound runs. The investigate and implement CWFTs hand proposal and status files to the
  commit step through an object-store artifact (matrix row 23), which would carry bound content unless
  changed.
- The binding store (D2 of mctlhq/mctl-agents#1174) is not started; the content store depends on it.
- No git history or diff view unless versions are stored explicitly.
- Estimated effort exceeds the placeholder in mctlhq/mctl-agents#1174 (section 10).
- mctl-api availability is a hard dependency of bound runs; it already is one for grants, so this is not
  new, but a content outage now also parks bound runs `unknown`.

Facts that would flip the decision to `FORGEJO_PRIVATE_REPO`:

1. A review of control-plane database retention, backup and tenancy shows that private-derived text cannot
   be swept or isolated to the standard the Forgejo repository ACL gives (currently NOT_RUN).
2. The owner decides that bound proposals must be reviewed as git diffs by a person with their own Forgejo
   identity, or widens the network plan to admit the approve, reconcile and later pods (G5 verified).
3. The re-estimate of S2 and S3 in section 10 grows so that the gap to the Forgejo option exceeds what the
   owner accepts.
4. A reading of the Forgejo availability and backup posture (NOT_RUN) shows it is at least as reliable as
   mctl-api for this purpose.
5. The digest port or the single-transaction flip turns out infeasible when S2 is attempted.

This is a recommendation for a separate owner GO on the first slice (S1). It does not authorize
implementation, F1, a pilot, any Forgejo, credential, network or cluster change, or a schema migration.

## 2. Method and pins

Four repositories were pinned at the time of this revision and read-only, by a clean clone at the full SHA.

| Repository | Full commit SHA | How read |
|---|---|---|
| mctlhq/mctl-agents `main` | `006b95b9eb273f30e992b335f84ffaae2f4c328a` | read-only clone, checked out at the SHA |
| mctlhq/mctl-gitops `main` | `ef3575883af1b05e7b635304dd95cd4de64c5707` | read-only clone, checked out at the SHA, `platform-gitops/` |
| mctlhq/mctl-api `main` | `6655fe204903aa05ebf74a99b83889161240c3c5` | read-only clone, checked out at the SHA |
| mctlhq/.github `main` | `090b8ffc75b58db778cbfb38dbca5195e894ac31` | read-only clone, checked out at the SHA |

Citation notation: `A:` = mctlhq/mctl-agents@006b95b9..., `G:` = mctlhq/mctl-gitops@ef357588... (paths
relative to `platform-gitops/`), `P:` = mctlhq/mctl-api@6655fe20..., `D:` = mctlhq/.github@090b8ffc.... So
`A:orchestrator/proposal_state.py:191` means mctlhq/mctl-agents@006b95b9eb273f30e992b335f84ffaae2f4c328a
file `orchestrator/proposal_state.py` line 191. Every citation was re-resolved at its pin in this revision.
The first draft used an earlier gitops pin; the cited gitops lines were checked again at the new one and
did not move. Corrections made: the issue-comment call is at A:orchestrator/temporal/workflows/dev_loop.py:2587-2591
(line 2594 is its error handler); the 404-means-absent rule of the proposal reader is at
A:orchestrator/temporal/activities/proposals.py:331-339 (line 54 only declares the exception).
Any claim that depends on the state of mctlhq/mctl-api#218, mctlhq/mctl-gitops#2543,
mctlhq/mctl-gitops#2159, mctlhq/.github#426 or mctlhq/.github#414 is NOT_RUN.

Writer greps (over `orchestrator/**/*.py` at the agents pin, `grep -rF --include='*.py'`, matching lines):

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
(never read as absent, safe or unused). The status describes the evidence for the row's reachability and
storage claim; a Retention cell names its own source. P? = can private-derived content reach the channel
under today's code if a bound run existed (Y / N / ?). A Y row is not a leak today, because no bound run
exists; it is a channel a bound run would reach unchanged. Obs = which side was read: `client` = producer
code or desired state; `server` = server-side storage or access code; `none`. A server property that was
not read (storage location, access, retention) is NOT_RUN in its own cell, whatever the client code does.

## 3. Leak-channel matrix

Concrete store names, endpoints, buckets, key names and namespaces are withheld: "needs private appendix".
Fine detail about which exact paths or filters are missing, where it does not change the comparison of
options, is also left to that appendix; the matrix keeps the channel class, the status and the conclusion.

| # | Channel | Writer | Reader | Storage / visibility | Retention | Redaction today | P? | Obs | Status | Evidence |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Proposal triplet and `proposed-content.md` | investigator, investigate CWFT | everyone | git, public GitOps | permanent | none | Y | client | IMPLEMENTED | A:orchestrator/proposal_state.py:167; A:orchestrator/temporal/activities/proposals.py:48 |
| 2 | `.status.yaml` (reasons, failure text, refusal) | investigator, approve CWFT, implementer, shepherd, reconcile | everyone | git, public | permanent | partial: reason and recommendation length-capped, free text not screened | ? | client | IMPLEMENTED | A:orchestrator/run_implementer.py:412,437 |
| 3 | `human-input/request.json` | investigator | worker, issue author | git, public | permanent | none | Y | client | IMPLEMENTED | A:orchestrator/temporal/activities/human_input.py:14 |
| 4 | Issue comments (proposal link, supersede, implementer notes, reconcile markers) | investigator, worker, implementer | public | GitHub issue | permanent | body recorded as digest in the policy checkpoint; body not screened | Y | client | IMPLEMENTED | A:orchestrator/run_issue_investigator.py:1409; A:orchestrator/temporal/workflows/dev_loop.py:2587-2591; A:orchestrator/temporal/activities/issue_state.py:114 |
| 5 | Issue title and body | issue author | public | GitHub | permanent | none | ? (author-controlled; feeds the slug) | client | IMPLEMENTED | A:orchestrator/run_issue_investigator.py:463 |
| 6 | Branch `feat/agents-<slug>` | implementer | target repo readers | git ref | until deleted | none | N while the title is public; Y if the title were private-derived | client | IMPLEMENTED | A:orchestrator/run_implementer.py:1987 |
| 7 | PR title, body, diff, comments; commit messages | implementer, shepherd | target repo readers | target host | permanent | none; the body links the public proposal directory | Y (diff is source) | client | IMPLEMENTED | A:orchestrator/run_implementer.py:3798-3813 |
| 8a | Review bot comments: the gate that reads them | shepherd | shepherd | in-memory | run | none | Y if a bound diff reaches GitHub | client | IMPLEMENTED | A:orchestrator/run_shepherd.py:157 |
| 8b | Review bot comments: the bots themselves | Claude and Codex review bots | PR readers | GitHub PR | permanent | none | Y if a bound diff reaches GitHub | client | NOT_RUN | A:orchestrator/run_shepherd.py:157 names the bots; installation per repository not read |
| 9 | Argo workflow parameters | mctl-api submit | cluster admins, Argo UI | Argo CR and workflow archive (needs private appendix) | CR 86400 s (investigate, implement, approve), 259200 s (shepherd, reconcile); workflow archive 7 days in desired state | none | ? (service, slug, repo) | client | CONFIGURED | G:argo-workflows/cluster-templates/cwft-mctl-agents-investigate.yaml:59; G:argo-workflows/cluster-templates/cwft-mctl-agents-shepherd.yaml:88; G:bootstrap/templates/core-infra/argo-workflows.yaml:125 |
| 10 | CWFT step logs (stdout, stderr, `gh` and `git` errors) | investigator, implementer, shepherd | NOT_RUN (access not read) | Argo log archive in third-party object storage (needs private appendix) | NOT_RUN (a 30-day bucket lifecycle appears only in a YAML comment, not observed) | not applied to stdout | Y | client | IMPLEMENTED | 512 `print(` matches, 58 in `run_issue_investigator.py`; archive switch G:bootstrap/templates/core-infra/argo-workflows.yaml:205 |
| 11 | Worker logs and log aggregation | Temporal worker | NOT_RUN (access not read) | log aggregation (needs private appendix) | 14 days in a log-store config read; that worker logs flow to it NOT_RUN | none on error text | ? (URLs in `ProposalListingError`) | client | IMPLEMENTED | A:orchestrator/temporal/activities/proposals.py:96,129,184,265; G:bootstrap/templates/observability/loki.yaml:94,133 |
| 12 | Temporal history (inputs, results, errors, memo) | worker | NOT_RUN (access not read) | Temporal persistence (needs private appendix) | NOT_RUN (no retention value found; absence of a setting is not a value) | token kept out; no content screen | ? | client | IMPLEMENTED | header of A:orchestrator/temporal/activities/delegated_approval.py; 40 `ApplicationError(` matches |
| 13 | Traces | worker, agents | NOT_RUN (access not read) | tracing backend (needs private appendix) | 14 days in a tracing-backend config read; worker-to-backend mapping NOT_RUN | partial (needs private appendix) | ? (short ids pass) | client | CONFIGURED | G:bootstrap/values.yaml:140; A:orchestrator/tracing_sdk.py; A:orchestrator/redaction.py; 13 `set_attributes` matches |
| 14 | Model-usage records | `usage_ledger` | NOT_RUN (access not read) | mctl-api ledger (server side not read) | NOT_RUN | counts only | N (but `target_repo` names a repository) | client | IMPLEMENTED | A:orchestrator/usage_ledger.py:1-12 |
| 15a | Decide notification: message text | `decide_notify` | chat members | Telegram, third party | third party | no proposal text; ids checked | N | client | IMPLEMENTED | A:orchestrator/temporal/activities/decide_notify.py:3-30 |
| 15b | Decide notification: the context and content digests in the button URL | `decide_notify` | chat members, third party | Telegram | third party | none | ? (content digest leaves the platform) | client | IMPLEMENTED | A:orchestrator/temporal/activities/decide_notify.py:3-9,129 |
| 15c | Decide notification: whether it is enabled in production | worker configuration | n/a | n/a | n/a | n/a | ? | none | NOT_RUN | a key not present in the worker values read means "not set in that file", not "disabled"; enablement keys: needs private appendix |
| 16 | Work items, intents, executions, requests | mctl-api via the agents' work-context client | NOT_RUN (access handlers not read) | mctl-api DB | text column nullable for a retention sweep; sweep schedule and age NOT_RUN; access control NOT_RUN | intent text capped at 8 KiB; secret-shape refusal | ? (free text) | client+server | IMPLEMENTED | A:orchestrator/work_context/client.py; P:internal/workitems/store.go:67; P:internal/workitems/types.go:97; P:internal/workitems/inputs.go:331 |
| 17 | ContextSnapshots | investigator | NOT_RUN (access handlers not read) | mctl-api (storage and access NOT_RUN) | NOT_RUN | hashes only; locator and selector bounded (client side) | ? (locator may name a private path) | client | IMPLEMENTED | A:orchestrator/context_snapshot.py:104-108 (P:internal/workitems/snapshots.go:38 is only a size limit and proves neither storage nor access) |
| 18 | Evidence envelopes | `evidence_producer` | NOT_RUN (server path not read) | mctl-api (server side not read) | NOT_RUN | shape screen | ? | client | IMPLEMENTED | A:orchestrator/evidence_producer.py; A:orchestrator/execution_evidence.py; A:orchestrator/redaction.py |
| 19a | Spike reports in the public repository | reviewers, implementer | public | public repository | permanent | none | Y (a report about a private run) | client | IMPLEMENTED | A:docs/spikes/1169-forgejo-source-provider.md (the F0 report, same kind of public document) |
| 19b | Review receipts, server-side durable store | mctl-api | admins | not located (the Go package is a pure port without I/O; the agents module says durable storage is mctl-api's) | NOT_RUN | n/a | ? | client+server | NOT_RUN | A:orchestrator/review_receipts.py:1-8; P:internal/reviewreceipts/types.go:1-5 |
| 20 | Grants and decision contexts | mctl-api | admins, decide page | mctl-api DB | NOT_RUN | content bound by digest in `artifact_hash`; target and reason are bounded free-text fields | N for content; ? for target and reason | server | IMPLEMENTED | P:internal/workitems/action_approvals.go:86-88,259 |
| 21 | Decide page rendering | mctl-api | owner | mctl-api web | n/a | no proposal text rendered; MFA required | N | server | IMPLEMENTED | P:internal/api/handlers_devloop_decide.go:123,540-546,560-611 |
| 22a | Temporary clone and prior-state directories | CWFT pods | pod | ephemeral volume | pod lifetime | cleanup on exit | Y | client | IMPLEMENTED | A:orchestrator/run_issue_investigator.py:1189; A:orchestrator/run_implementer.py:5717 |
| 22b | Work volume claim | Argo | pod | PVC | garbage-collected on completion (investigate, approve); none for implement and reconcile | n/a | Y | client | CONFIGURED | G:argo-workflows/cluster-templates/cwft-mctl-agents-investigate.yaml:65-66; G:argo-workflows/cluster-templates/cwft-mctl-agents-approve.yaml:53-54 |
| 23 | Argo artifacts handing proposal and status files to the commit step | investigate and implement CWFTs | commit step | object-store artifact repository (needs private appendix) | NOT_RUN (see row 10) | none | Y | client | CONFIGURED | G:argo-workflows/cluster-templates/cwft-mctl-agents-investigate.yaml:328-329,367-368; G:argo-workflows/cluster-templates/cwft-mctl-agents-implement.yaml:353-354,373-374 |
| 24 | Model provider requests and responses (agent runs, shepherd normalize) | agent SDK in CWFT pods | Anthropic | provider | NOT_RUN | none (the prompt is the content) | Y | client | IMPLEMENTED | `config/model-policy.yaml`; `tracing.agent_run` |
| 25 | Review bots' provider calls | GitHub Apps | Anthropic, OpenAI | provider | NOT_RUN | none | Y if a bound diff reaches GitHub | client | NOT_RUN | A:orchestrator/run_shepherd.py:157; installation not read |
| 26 | Handoff files between lead, Codex and slots | operators and agents outside this repo | operators | unknown | unknown | unknown | ? | none | NOT_RUN | not in any repository read |
| 27 | Policy checkpoint records | `policy_checkpoint` | NOT_RUN (access not read) | mctl-api, evidence (server side not read) | NOT_RUN | body as digest only | N for body; service and slug appear | client | IMPLEMENTED | A:orchestrator/run_issue_investigator.py:1464-1468; 173 `policy_checkpoint` matches |
| 28 | Approve CWFT gitops commit (flip) | approve CWFT, shared deploy key | everyone | git, public | permanent | none | ? (status text, approver id) | client | CONFIGURED | G:argo-workflows/cluster-templates/cwft-mctl-agents-approve.yaml:15,29,103 |
| 29a | CI and workflow logs on a GitHub-hosted target | GitHub-hosted workflows, including the reusable review workflow | repo readers | GitHub Actions | NOT_RUN | none | Y if a bound diff is pushed to a GitHub-hosted repository | client | IMPLEMENTED | D:.github/workflows/claude-review.yml:772,1244 (checkout and model action over PR code) |
| 29b | CI logs on the Forgejo side | not defined | n/a | n/a | n/a | n/a | ? | none | NOT_RUN | Forgejo-side CI is deferred in the F0 report (section 9); nothing read, absence not claimed |
| 30a | CI dependency caches on GitHub | workflow setup step | repo workflows | GitHub cache | NOT_RUN | n/a | ? (cache of package downloads by setting; whether any step caches source-derived data NOT_RUN) | client | IMPLEMENTED | A:.github/workflows/pr-validation.yml:197 |
| 30b | Build and test caches, layers and package caches of agent pods for a bound repository | CWFT pods | pods | not traced | NOT_RUN | n/a | ? | none | NOT_RUN | not traced at the pins; absence of a cache is not claimed |
| 31 | Investigator and implementer reports (final summaries, remaining-item notes, refusal text) | investigator, implementer | everyone via `.status.yaml`; admins via step logs and provider | git (public), Argo logs, provider | as rows 2, 10, 24 | partial: caps on reason, recommendation and summaries; full model output is not screened | Y | client | IMPLEMENTED | A:orchestrator/run_implementer.py:410-412,437,504; no separate report file found by a name search for `report`, which is not proof of absence |

Channel classes required by the issue are all covered. Writer greps found no additional public writer
beyond rows 1-7, 28 and 31 (all `gh` call sites in `orchestrator/` write issues, PRs, comments or contents
of the target or gitops repository). Gitops CWFT files read for rows 9, 22, 23, 28: investigate,
implement, approve, shepherd, reconcile. The reconcile CWFT reads `.status.yaml` over the GitHub API and
holds no private-store reader today.

Retention facts (task 3): numbers read from desired state are the CWFT `ttlStrategy` values (row 9), the
workflow archive TTL (7 days, row 9), a log-store retention (14 days, row 11) and a tracing-backend
retention (14 days, row 13). For the log-store and tracing numbers, that the worker or the CWFT pods write
into those backends was not traced, so they bound a possible retention and do not confirm one. The Argo
log archive and artifact repository lifecycle appears only in a comment, Temporal persistence and UI
access, mctl-api table retention and the Forgejo backup schedule were not read at a configuration source:
all NOT_RUN. Detail of the object-store and endpoint settings: needs private appendix.

Server-side reading: the decide handler, grant rows and work-item and snapshot code of mctl-api were read at
its pin (rows 16, 20, 21; row 17 only for a size limit). Their access control, tenancy isolation and retention schedule were not, so
those properties are NOT_RUN. The evidence handlers were not read, so the evidence reading in task 2 of the proposal stayed NOT_RUN. Rows 14, 18, 19b and 27 describe a server store only by what the agents'
client code says; the server property is NOT_RUN.

## 4. ProposalStore comparison

Interface (illustrative, not created by this issue): a `ProposalStore` protocol selected only by the
binding record, never by issue text, labels or comments. `GitHubGitopsStore` wraps today's functions
unchanged. Methods: `find_slug`, `read_status`, `read_content_digest -> (digest, version)`,
`read_human_input`, `write_proposal`, `flip_status`. `MctlApiStore` and `ForgejoPrivateStore` are the
candidate new implementations.

| Criterion | (a) FORGEJO_PRIVATE_REPO | (b) MCTL_API_STORE | (c) HYBRID_OPAQUE_REFERENCE |
|---|---|---|---|
| Digest-bound approval | same `content_digest_of` over four files at one private commit | the same function ported and checked by shared vectors; content and grant in one transaction is an expectation, NOT_RUN | public digest must match private content; two reads |
| Owner reading path at the decide step | owner needs a Forgejo identity (not read, NOT_RUN) | extend the MFA-gated handler; proposal text is not rendered today | as the private half |
| Supersede and freshness (`check_grant_freshness`, A:orchestrator/temporal/activities/delegated_approval.py:200; `GRANT_FRESHNESS_PATCH` A:orchestrator/temporal/workflows/dev_loop.py:373, `SUPERSEDE_REASON` line 382) | logic unchanged; reader swapped; unreadable digest stays unavailable | logic unchanged; reader is an API call; an immutable versions table is needed | stub and content may diverge, so `unknown` |
| Implementer and shepherd reads (A:orchestrator/run_implementer.py:247, A:orchestrator/run_shepherd.py, A:orchestrator/temporal/activities/gitops_state.py) | CWFT clones the private repo; state-dir semantics kept | new API reader; file paths change | as (a) or (b) plus the stub |
| Flip writer | approve CWFT with a single-repository write bot and its own mutex; a second writer next to the grant | mctl-api; atomic with the grant is an expectation, NOT_RUN | two writes |
| Reconcile sweep | second enumerator, or loop-owned reconcile for bound proposals | API enumerator | public sweep sees a stub: leaks existence and timing |
| New credentials and network | write bot, read bot, network admission for approve, reconcile, later implement and shepherd (conflicts with the #1174 plan, which admits investigate only) | per-execution token for the agents (candidate mctlhq/mctl-api#218); no new network path | both |
| Availability | new hard dependency on Forgejo for bound runs; posture NOT_RUN | mctl-api, already a hard dependency for grants | both |
| Recovery | git history; backup schedule NOT_RUN | DB backups, versions table; not read | both |
| Rollback | stop selecting the store; bound runs park `unknown`; archive the repo | disable endpoint; content stays in the DB unless swept | both |
| Leak surface added | content in a separate repository on the same host as the source; new credentials | private content in the shared control-plane DB; retention and tenancy NOT_RUN; new endpoint | guess-and-confirm of a public digest unless keyed; existence and timing |
| GitHub byte-identity | kept | kept | kept |
| Effort (estimated, incremental to existing F1a items, section 10) | 10-16 days, 3 repos | 14-23 days, mctl-api heavy | 16-24 days (rough, earlier figure) |

Why `MCTL_API_STORE`: on the integrity criteria (number of new authorities, no network
widening, an owner reading path that already has MFA) it is ahead; a possible atomic flip with the grant is an
expectation that is NOT_RUN and is not counted as a deciding advantage; on reuse of existing readers, history
and effort the Forgejo option is ahead. The report weights integrity above effort because the gates in
mctlhq/mctl-agents#1174 are about leakage and approval binding, and states the effort cost openly in
section 10. Option-dependent oracles O1, O2 and O6 below are written for `MCTL_API_STORE`. For
`FORGEJO_PRIVATE_REPO` they would read: O1 no bound content in public GitOps; O2 the guard refuses a bound
write whose resolved host and repository equal the public GitOps repository; O6 no digest of a bound
proposal on a public or third-party surface.

## 5. Fail-closed semantics

- The store kind is selected once at loop start from the binding and recorded in loop state. An issue
  without a binding uses `GitHubGitopsStore`, unchanged.
- The private store raises a typed `StoreUnknown` on: transport error, timeout, any non-2xx other than a
  confirmed absence, missing configuration (no store endpoint, credential or binding-to-store mapping),
  a refused write (4xx, a conflict, a size refusal, 5xx on a write or a flip), and a malformed body.
- Absence of a specific version has one criterion, used here and in T-fc-2d: "absent" requires both (1) a
  typed absence response for that exact version, distinct from an authorization denial, and (2) access to
  the store confirmed in the same operation (the same credential can read the binding's entry). A 404 or
  any other answer that lacks either is `StoreUnknown`. A private store may answer 404 for a caller that lost access, so the public rule of
  A:orchestrator/temporal/activities/proposals.py:331-339 (any 404 is absent) must not be reused as is.
- The write path takes its remote only from the store object. A guard refuses any bound write whose
  resolved store equals `GITOPS_REPO` (A:orchestrator/temporal/activities/proposals.py:48) or the public
  GitHub host.
- A binding revoked, removed or unreadable after start is treated as bound and parks the loop `unknown`
  (F0 oracle 25). It never falls back to the public store.

Test specifications (next slice writes them; none exists). Each is accepted only when it is red with the
guard removed and green with it present:

- T-fc-1: a bound run whose store configuration resolves to public GitOps is refused before any write.
- T-fc-2a: a store transport error, timeout or 5xx during read, write, digest or flip parks `unknown`,
  posts no comment and makes no public write.
- T-fc-2b: missing store configuration (no endpoint, no credential, no binding-to-store mapping) parks
  `unknown`; no fallback to the public store.
- T-fc-2c: a refused write or flip (4xx, conflict, size refusal) parks `unknown`; no partial public write,
  no comment, no digest computed from a partial set of files.
- T-fc-2d: an untyped 404 (or any other untyped answer) for a known version parks `unknown`. A typed absence
  response for that exact version without confirmed store access also parks `unknown`. Only a typed absence
  response for that version together with confirmed store access in the same operation is "absent".
- T-fc-3: an unbound run equals golden vectors for proposal path, slug, digest, workflow id, comment
  text, PR title and body, and the flip CWFT input.

## 6. Identity and authority

| Role | Identity (class) | Scope | Where used |
|---|---|---|---|
| Write | per-execution token issued for one execution (candidate mctlhq/mctl-api#218), content write only | the bound issue's proposal versions | investigate step and approve step; never reachable from PR-controlled code |
| Read | per-execution token, read only | the bound issue's proposal versions | investigate, implement, shepherd pods; owner reading page under the owner's own sign-in |
| Flip | mctl-api itself; a design option: one transaction with the grant, feasibility NOT_RUN (not built or tested) | the grant and its content version | decide handler |

If the Forgejo option were chosen instead, two bots would replace this: a read bot in a read-only team and a
separate write bot in a single-repository write team, the latter never mounted in the Temporal worker
(the same rule as G:argo-workflows/cluster-templates/cwft-mctl-agents-approve.yaml:12-13). The shared gitops deploy key and its bypass
(mctlhq/mctl-gitops#2543) must not be extended to any private store. State of mctlhq/mctl-api#218 and
mctlhq/mctl-gitops#2543: NOT_RUN (not read). Credential names: needs private appendix.

## 7. Provider data handling

| Path | Provider | Control today | Gate |
|---|---|---|---|
| Investigator, implementer, shepherd agent runs | Anthropic | `config/model-policy.yaml` selects models, not data classes | D1 of mctlhq/mctl-agents#1174 (classification and per-provider policy, default deny); egress enforcement mctlhq/mctl-gitops#2159 (state NOT_RUN); mctlhq/.github#426 W4 is a candidate mechanism |
| Shepherd review-findings normalize | Anthropic | same | same |
| Claude review bot on GitHub PRs | Anthropic via GitHub App | installation not read (NOT_RUN) | D1 is the required condition; mctlhq/.github#414 is a candidate mechanism |
| Codex review bot | OpenAI via GitHub App | installation not read (NOT_RUN) | same |
| Operator Codex handoffs | OpenAI | unknown (NOT_RUN) | D1 |

Rule carried from F0 (oracle 22): without an approved provider-policy entry for the repository class and
provider, no private-derived content is sent to any provider. This report does not decide D1.

## 8. Threat model

| Threat | Matrix rows | Control (option b) | Oracle |
|---|---|---|---|
| Bound proposal written to public gitops | 1, 2, 3, 28 | binding-selected store; public-remote guard | O1, O2 |
| Fallback to the public store on outage or misconfiguration | 1, 20 | `StoreUnknown`, park `unknown` | O3 |
| Comment, title, branch or PR body reveals private path or content | 4, 5, 6, 7, 8a, 8b, 31 | templated text with an opaque binding id only | O4 |
| Error text carries private names into logs or Temporal | 10, 11, 12 | error text names store kind and binding id only | O5 |
| Digest on a public or third-party surface enables content confirmation | 15b, 20 | no digest on public or third-party surfaces, or keyed | O6 |
| Private content to a provider without an approved, current policy | 24, 25, 26, 29a | provider-policy gate (D1) | O7 |
| Write credential reaches worker or PR code; bound content in pod volumes or artifacts | 22a, 22b, 23, 30b | per-execution credential only in CWFT steps; artifact path changed for bound runs | O8 |
| Binding revoked, removed or unreadable mid-run | all | treated as bound; park `unknown` | O9 |
| Rollback deletes evidence | store | archive; tombstone binding | O10 |
| Slug or title (author-controlled) leaks into path, branch, PR title | 5, 6, 7 | treat title as public; opaque slug for bound runs | O4, O11 |
| Telemetry, usage and snapshot metadata name a private path | 13, 14, 16, 17, 18, 27 | locator and attribute policy | O5 |

## 9. Acceptance oracles (future implementation; none executed)

- O1 (rows 1, 2, 3, 28): a bound run writes nothing under public `agents-state/`; the public GitOps diff for that issue is empty, and no public API response returns bound content.
- O2 (rows 1, 2, 28): a bound run whose store resolves to public GitOps is refused before any write; the store write endpoint refuses a request whose binding is missing.
- O3 (rows 1, 2, 20, 28): a transport error, timeout, 5xx, missing store configuration, refused write or flip, or a 404 with unconfirmed store access during read, write, digest or flip parks `unknown`; no comment; public store untouched; no digest computed from a partial read.
- O4 (rows 4, 5, 6, 7, 8a, 8b, 31): every issue comment, PR title, PR body, commit message and branch name of a bound run matches a fixed template (opaque binding id, workflow id, closed-vocabulary status); none is derived from the issue title or from private-derived text.
- O5 (rows 10, 11, 12, 13, 14, 16, 17, 18, 27): logs, Temporal failures, traces and records of a bound run contain no private name or path (checked with a synthetic canary string).
- O6 (rows 15a, 15b, 20): no content digest of a bound proposal appears on a public surface or third-party notification, and the store never returns a digest or content to an unauthenticated caller.
- O7 (rows 24, 25, 26, 29a): a model call over private-derived content proceeds only if a currently approved, non-stale provider-policy entry exists for the repository class and the provider (D1 of mctlhq/mctl-agents#1174); an unknown, stale or unreadable policy is refused and the run parks `unknown`. Checked at admission and again in the agent.
- O8 (rows 22a, 22b, 23, 30b): the rendered worker pod spec mounts no private-store write credential; the bound run may use one isolated, per-execution working volume that is deleted at completion and is not mounted by any other pod; no bound content is exported to a shared or persistent volume, a shared cache, an object-store artifact or a hand-off between steps (the permitted workspace is separated from the forbidden export).
- O9 (all rows): a binding revoked, removed or unreadable after start leads to `unknown`, never the GitHub default (F0 oracle 25).
- O10 (rows 2, 19a): rollback archives; evidence is not deleted.
- O11: for an unbound issue, path, slug, digest, comment body, PR title and body, and workflow id equal golden vectors, and the existing GitHub DevLoop regression suite passes unchanged.

## 10. Estimate and decomposition

All numbers are estimated, in engineering days, by reading code; none was measured. Slices are for the
chosen option (`MCTL_API_STORE`).

| Slice | Scope | Repos | Estimate | Counted in #1174 F1a | Owner gate | Rollback |
|---|---|---|---|---|---|---|
| S0 | this report | mctl-agents (docs) | 2-3 | no, outside F1a | n/a | revert the docs PR |
| S1 (smallest next) | `ProposalStore` protocol, `GitHubGitopsStore` byte-identical wrapper, golden vectors, T-fc-1 and T-fc-3 | mctl-agents | 3-4 | placeholder | separate owner GO; no D1, no network, no schema | revert; no runtime change |
| S2 | proposal-content store: immutable versions keyed by binding, write and read API, server-side digest check against shared vectors, authorization, retention hook, atomic with the grant | mctl-api | 5-8 | placeholder; the binding record it needs is F1a row 2 (D2), not counted again | separate owner GO (production schema change, new endpoints); needs the D2 binding record | feature off; migration reverted |
| S3 | `MctlApiStore` reader and writer, CWFT store selection, replacement of the commit step and artifact hand-off for bound runs, reconcile enumerator, fail-closed parks | mctl-agents, mctl-gitops | 4-7 | placeholder | separate owner GO; tested with fakes, no live bound run | stop selecting; bound runs park `unknown` |
| S4 | owner reading page and atomic flip with the grant | mctl-api | 2-4 | placeholder | separate owner GO | feature off |
| S5 | channel remediation: templated comments, titles, branches and PR bodies, error scrubbing, digest omission, locator policy, bound-run artifact path | mctl-agents, mctl-api, mctl-gitops | 4-7 | no: F1b remediation | separate owner GO; the O7 part needs the D1 mechanism (G1) | per-change revert |
| S6 | synthetic end-to-end run on a synthetic private repository (O1-O11) | all | 3-5 | not itemized in F1a | separate owner GO; needs the D1 mechanism implemented and tested (G1), because a bound run calls models | n/a |

Reconciliation with mctlhq/mctl-agents#1174 (F1a 21-35 days, ProposalStore placeholder 8-15):

- S1 to S4 replace the placeholder. Their sum is 14-23 days, so the placeholder understates this option by
  an estimated 6-8 days (14-8 at the low end, 23-15 at the high end), and F1a becomes 27-43 days
  (21-35 minus 8-15 plus 14-23), if S6 is not already covered by the old budget; adding S6 (3-5) gives 30-48 days. Both
  ranges are estimated. The comparison-table figure for (b) is the S1-S4 sum.
- For the Forgejo option the comparison-table figure (10-16) is the same kind of sum: S1 (3-4) plus the
  repository and write team beyond what F1a already counts (2-4), reader and writer (4-6) and the owner
  reading path (1-2). It excludes, as unestimated, any extra network admission and verification for the new
  pod roles (approve, reconcile, later implement and shepherd) that #1174's investigate-only budget does not
  cover; option (b) has no such item, so the comparison is not symmetric until that is estimated. Its read-only team and network admission are already in F1a row "In-cluster
  NetworkPolicy, read-only bot team, token, verification" (2-3) and are not counted again; the first draft
  of this report counted its S2 and S4 inside a 10-15 figure that did not match its own slice sum (11-17).
- Binding work (mctl-api binding table and API, F1a row 2, 4-6 days) is not repeated in any slice here.
- S5 is part of the F1b remediation that #1174 leaves unestimated. S6 is not itemized in F1a: either it
  is absorbed in the owner-run probes allowance or it adds 3-5 days; this report does not resolve that.
- S0 to S6 total (S0, S5 and S6 included): 23-38 days.

Dependencies: S1 -> S3 -> S6; S2 -> S3; S2 needs the D2 binding record; S4 needs S2; S5 after S1.

Gating (proposed here; the owner confirms or changes it). This report grants none of it:
every slice needs its own owner GO (G6 of mctlhq/mctl-agents#1174), and no F1 GO exists. D1 (the policy
mechanism with a default-deny negative test, G1) gates S6 and the O7 part of S5, and every use of real
private code; it does not gate S1 to S4, which are preparation and run no bound run. F0 requires
default-deny provider policy (F0 oracle 22) and #1174 keeps it inside F1a (its first row), so no bound run,
synthetic included, may start before G1: S1 to S4 end with code and fake-store tests; the first bound run
is S6. Real private code needs all of
G1 to G6. If a Forgejo store were chosen, its S2 would create a repository, teams and a network admission
entry: that needs its own owner GO, the verification plan of #1174 (G5) with each mutating step approved
separately, and a decision that widens the investigate-only network plan.

Ownership: mctl-agents (store, guards, templates), mctl-api (content store, owner page, bindings),
mctl-gitops (CWFTs).

Statically confirmed facts (read from code and YAML, not measured at run time): the digest file list,
reader and writer sites cited, worker image tag 1.117.5 (worker values file, image tag line 45; path needs private appendix),
the CWFT `ttlStrategy` values, the workflow archive TTL.

## 11. Blockers and unknowns

- Blocked: S2 to S6 each need a separate owner GO; S6 and the O7 part of S5 also need the D1 mechanism;
  nothing here is an F1 GO.
- NOT_RUN: control-plane database retention, backup and per-tenant access for proposal content; the Forgejo
  availability and backup posture; whether the owner has a Forgejo identity (relevant only to the flip case).
- NOT_RUN: state of mctlhq/mctl-api#218, mctlhq/mctl-gitops#2543, mctlhq/mctl-gitops#2159,
  mctlhq/.github#426 W4, mctlhq/.github#414.
- NOT_RUN: retention of the Argo log archive, artifact repository, Temporal history and the mapping of the
  worker and pods to the log and tracing backends (needs private appendix where it names a store).
- NOT_RUN: Telegram notifier enablement in production; location and retention of lead, Codex and slot
  handoff files (needs an owner statement); Forgejo-side CI; build and test caches of agent pods.
- NOT_RUN: single-transaction atomicity of a content row and a grant row, and the third digest port; both
  are plausible from the code read and untested.
- Open design questions: reconcile of bound proposals; how the artifact hand-off between CWFT steps avoids
  carrying bound content; whether the bound issue's title is public (this report treats it as public and
  author-controlled, since it feeds the slug, branch and PR title).

## 12. Sanitization check

Content rule: no addresses, no host names other than `git.mctl.ai`, no tailnet names, no private
repository, tenant or principal names, no secret names or values, no log excerpts. Repositories are cited
as `owner/repo#N` or `owner/repo@SHA:path:line` (with the notation of section 2). The platform tenant is
not named.
Patterns grepped over this file (outside this section's own pattern list): IPv4
(`[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+`), IPv6 (`[0-9A-Fa-f]{1,4}(:[0-9A-Fa-f]{1,4}){3,}`), URL schemes
(`https?://`), host-name shapes (`[a-z0-9-]+\.(ai|com|io|net|org|dev|local|internal|example)`), tailnet
names (`ts\.net`), PEM blocks (`BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE)`), and credential assignments
(`(token|secret|password|passwd|apikey|api_key)[A-Za-z_]*\s*[:=]\s*\S`, case-insensitive), and path
shapes that name a tenant segment (`services/[A-Za-z0-9_-]+/` and `tenants?/[A-Za-z0-9_-]+/`).
The round-2 revision removed the one values path that carried a tenant segment.
Result: 0 hits for every pattern over sections 1-11 (eight patterns, 0 each, credential-assignment pattern 0). `git.mctl.ai` is the only permitted host name and is
named only in this section's content rule. No live-probe status value appears anywhere in the file (grep for the two live status names: 0 hits).
