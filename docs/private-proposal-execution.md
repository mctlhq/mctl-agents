# S3 private proposal execution

This draft implements the control and job interfaces for [the private store
study](spikes/1173-private-proposal-store.md), especially O1, O3, O8 and O9.
No real jobs are admitted. The replay test uses an in-process dispatcher
with synthetic credentials and S2 responses. It cannot certify pod isolation.

## Bound investigation

1. Authorize namespace, workflow, run, work item, execution, binding and
   investigate scope using a durable admission record. Require independent
   authorization of any successor run against that same execution. Unknown
   state parks the loop. Never derive public eligibility from a failed lookup.
2. A trusted controller inside one investigation job owns the S2 run token.
   Keep it out of the worker, producer, checkout, arguments and logs. Create
   private_output on a fresh per-execution volume. Give the producer only
   the output subdirectory. Stop it and all its writers before reading.
   Support requirements.md, design.md, tasks.md and optional proposed-content.md.
   Reject extra entries, links, non-regular files and totals over 256 KiB.
3. Issue pin once. Carry its result through workflow history. Dispatch prepare
   against the same job and record its returned write intent before publish.
   The job rechecks authorization and hashes the staged bytes again before
   writing directly to S2. Never invoke the public commit step. Never use
   shared volumes, caches or Argo artifacts to carry the proposal.
4. Schedule publish once. On timeout or ambiguous delivery, use reconcile
   with the original intent. Do not start another publication. A matching
   pending head can resume review. Missing, changed or decided heads require
   separate resolution. Delete the workspace on every exit and configure
   automatic volume removal on pod termination.
5. A separately authorized implementer reads the accepted head directly from
   S2 in its own job using implement scope and the original proposal reference.
   A different execution, changed digest, revocation or unknown decision
   stops the job. Never send bytes back to the control worker.

## Integration gate and rollback

Keep worker registration and private admission off until the actual dispatcher,
protected token delivery, provider policy, private checkout, rendered pod specs
and mixed public/private end-to-end tests are independently verified. The
dispatcher must authenticate and validate job replies before deserialization,
omit provider diagnostics and restrict messages to the metadata contract.
Verify that no shared worker has access to either volume or token. If the
job disappears, park and retain the private intent for authorized recovery.
Disable admission first on rollback. Preserve S2 evidence and tombstones.

Run the focused suite with the repository's locked test environment.

```sh
python -m pytest -q tests/test_private_*.py
```
