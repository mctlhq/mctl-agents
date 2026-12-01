# DevLoop: on-demand refresh of a parked approval grant

Tracker: mctl-agents#1154. Code: `orchestrator/temporal/workflows/dev_loop.py`.

A canonical DevLoop parked at its approval gate re-reads the proposal digest
hourly. `refresh_approval.v1` makes one such loop run that check now. It decides
nothing, writes no `.status.yaml` and never starts a workflow.

## Operator command

```
python -m orchestrator.temporal.cli refresh-approval <workflow_id> --by <who> --reason <text> [--id <update id>]
```

| Exit | Meaning |
|---|---|
| 0 | `unchanged` or `superseded` |
| 1 | `not_applicable` (refused or answered), or an error such as not found |
| 3 | `pending`: no answer within 60 s (connecting included), a failed connection, or an RPC status that says nothing (`ABORTED`, `CANCELLED`, `DEADLINE_EXCEEDED`, `INTERNAL`, `RESOURCE_EXHAUSTED`, `UNAVAILABLE`, `UNKNOWN`). Retry with the same id |
| 4 | `unknown`: the digest could not be read. Never treat it as `unchanged` |

## Caller contract

The Update takes one `RefreshRequest{requested_by, reason}` and returns
`RefreshOutcome{refresh_id, outcome, reason, old_ref, new_ref, bound_digest,
current_digest, checked_at}`. `requested_by` is audit only, never authority.
The last 8 outcomes are readable through the `approval_refresh_state` query.

The worker logs every resolved refresh once as
`GRANT_REFRESH requested_by=... refresh_id=... outcome=... outcome_reason=...`
(and its acceptance as `GRANT_REFRESH_ACCEPTED`). Control characters are
removed from every caller-supplied string before it is logged.

Outcomes:

| Outcome | Meaning |
|---|---|
| `unchanged` | the digest still matches the bound grant |
| `superseded` | the grant was replaced; `old_ref` and `new_ref` name both. Reason `grant_replaced` when the hourly tick or a transition replaced it |
| `unknown` | the digest could not be read; the refresh changed nothing |
| `not_applicable` | accepted, then overtaken: `already_decided`, `abandoned` or `park_ended` |

Refusals come from the validator as `ApplicationError` of type
`RefreshNotApplicable` with the reason in `details[0]`. A refused Update writes
no history event. In validator order:

| Reason | Meaning |
|---|---|
| `disabled` | `DEVLOOP_REFRESH_ENABLED` is neither unset nor `true` |
| `invalid_request` | `requested_by` over 128 or `reason` over 512 characters, update id over 128, encoded request over 8192 bytes, or not a request object |
| `abandoned` | an operator ended the loop |
| `freshness_not_enabled` | not a canonical loop, or no `grant-freshness` approval park has started in it (this includes a loop still investigating) |
| `not_parked` | not in an approval park that can serve a refresh |
| `in_flight` | another refresh is pending |
| `already_decided` | the grant was decided |
| `no_bound_grant` | no requested grant with a digest right now; retryable |
| `budget_exhausted` | 24 accepted refreshes in this run |
| `supersede_budget` | the remaining supersedes are reserved for the hourly tick |
| `rate_limited` | the last accepted refresh is younger than 5 minutes |

Transport:

- Client deadline elapsed, or the server gave no answer: `pending`, never a
  refusal. The Update may still run.
  A repeated id that was accepted returns the original result, also after the
  run closed.
- Closed run with a new id: NOT_FOUND, "workflow execution already completed"
  (map to `not_applicable/terminal`).
- Unknown id: NOT_FOUND, "workflow not found for ID".
- Worker without the handler: the Update fails with "Update handler for
  'refresh_approval.v1' expected but not found" (map to
  `not_applicable/unsupported_worker`).
- Send it only to an existing workflow (`get_workflow_handle`). Never use
  `UpdateWithStart` or `SignalWithStart`.

The planned mctl-api endpoint is human-admin only (plus a later service
identity). This Temporal deployment has no client authorizer, so that
restriction applies to the HTTP path only.

## Rollback

An older worker cannot replay an open run that accepted a refresh, whatever
stage that run is in: its workflow task fails with `TMPRL1100`, it cannot be
queried and it ignores `abandon`.

Before any release, revert the pull request. After a release:

1. Set `DEVLOOP_REFRESH_ENABLED=false` in the `env` block of
   `platform-gitops/services/admins/mctl-agents-worker/values.yaml` (reviewed
   gitops pull request) and confirm the new pod serves it. The image stays. New
   refreshes are refused and write nothing; the hourly check keeps working.
2. List the blocking runs in namespace `mctl-agents`:

   ```
   temporal workflow list --namespace mctl-agents \
     --query "WorkflowType = 'DevLoopWorkflow' AND ExecutionStatus = 'Running' AND TemporalChangeVersion = 'grant-refresh-on-demand'"
   ```

   A run that continued-as-new after the Update no longer matches and does not
   block. A failed or partial listing means unknown, never empty.
3. For each run, wait until it closes or continues-as-new, or send `abandon`
   and wait until its status is closed. This must finish before the image
   changes. Do not use `terminate`: it skips the merge watch's ownership
   release.
4. Repeat the listing until it succeeds and is empty twice (visibility is
   eventually consistent). Only then roll the image back.
5. If a blocking run cannot be closed, do not roll back; fix forward.
