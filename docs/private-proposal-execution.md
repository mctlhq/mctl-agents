# S3 private proposal execution

This draft implements the control and job interfaces for [the private store
study](spikes/1173-private-proposal-store.md), especially O1, O3, O8 and O9.
No real jobs are admitted. The replay test runs the job dispatcher in process
with synthetic authorization and S2 responses. It cannot certify pod isolation.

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

## Execution credentials

Use the existing projected ServiceAccount token exchange inside the trusted
job controller. Supply run_store with an explicit expected scope and a callback
returning the current RunToken. Retain it only in memory. Never use the static
MCTL_TOKEN path. The transport checks execution, scope, row ID shape, expiry
and grant absence before connecting. Implement scope cannot send writes.
S2 verifies the actual bearer and remains authoritative on each request.
The operator policy must explicitly allow the issued token row ID, including
after rotation. Do not exchange a new token for each HTTP call.

A separate private template must be explicitly recognized by the API's
AgentRunBinder and must require an execution. The current public templates
have commit and artifact steps and cannot serve as a private fallback.
Keep token lifecycle management, revocation and authenticated job dispatch
behind the integration gate.

## Job dispatcher

Supply InvestigationDispatcher with the trusted namespace, workflow ID, immutable
job UID and a fresh mode 0700 control directory on the private execution volume.
Keep that directory outside producer access and separate from the output path.
Every command must reauthorize the exact Temporal run, including successors,
against the admitted job. Only the isolated handler may obtain the S2 store.
The shared worker must use an authenticated metadata transport.

One investigation job handles one proposal intent. The source, intent and
attempt files hold only SHA-256 fingerprints. Exclusive creation arbitrates
concurrent processes. An incomplete record parks the job. The first publish
records its attempt before sending. Even a crash before the POST consumes it.
An early reconcile also closes the write path. All later deliveries can only
read the current head. A process restart reuses the directory. If the pod or
control directory is lost, stop and recover from the protected workflow intent
and S2 under separate authorization. Never reconstruct write permission from
an empty volume. This is a per-job guarantee and relies on the admission
authority to prevent replacement jobs for an unresolved intent.

## Authenticated metadata channel

RemoteInvestigation opens a fresh socket for one command. Its dial callback
must select a fixed endpoint from the admitted job and enforce a connect
timeout. Pass the accepted socket to serve_once with the job's dispatcher.
Both sides require TLS 1.3, verify the peer certificate and check the exact
leaf DER before processing a frame. Provision distinct short-lived keys for
each side of each job through a trusted channel. Keep both keys inaccessible
to the producer. Peer certificates and routing come from trusted admission.
Never accept them from a command. A certificate authenticates a peer.
The dispatcher must still authorize each run and check revocation.

The fixed 121-byte request carries a versioned route fingerprint, Temporal
run UUID, operation, source digest, base version and content digest. The
64-byte response binds one digest to the request hash. The client constructs
a typed result only after checking the hash. No exception payload, credential
or arbitrary document field crosses the channel. A disconnect, timeout or
invalid reply parks the operation. Reconcile an uncertain publish with its
original intent. Never retry it through a replacement job.

The replay fixture uses ephemeral certificates and local sockets. Production
still needs endpoint discovery from admission, key provisioning and rotation,
a bounded listener, a trusted run resolver and a tested recovery procedure.
No listener or worker registration is enabled by importing this module.

## Integration gate and rollback

Keep worker registration and private admission off until the authenticated dispatcher transport,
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
