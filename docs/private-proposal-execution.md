# S3 private proposal execution

This draft implements the control and job interfaces for [the private store
study](spikes/1173-private-proposal-store.md), especially O1, O3, O8 and O9.
No real jobs are admitted. The replay test runs the job dispatcher in process
with synthetic authorization and S2 responses. It cannot certify pod isolation.

The mixed test starts three local Temporal workflows for a public, bound
and unresolved issue. The test intentionally sends each to both adapters.
Only a confirmed public binding can reach the mocked GitHub listing. Only
the authorized private workflow can obtain its source fingerprint. The test
requires both operations to overlap, then replays the three histories and
checks that no new I/O occurred. Its injected decisions, job identity and
stores are fixtures. The test does not register a production worker or
prove isolation of a real provider, process, filesystem or network.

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

The transport retains the granted role. The implementation handoff refuses
an investigator store before retrieving files, including after an approval.
An implementer store rejects unpublished content, investigation commands
and publication attempts. The API separately enforces its token rules.
Investigator access to its own version history does not authorize an
implementation handoff.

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
attempt files hold only SHA-256 fingerprints. Use a local volume supporting exclusive
creation, advisory file locks, Unix modes and sync. The first publish or
reconcile locks the intent, changes its mode from 0600 to 0400 and syncs
it before allocating the attempt file. A read-only intent without a complete
attempt parks the job, even after space becomes available. Never reset the
mode or copy the records to a fresh volume. An authorized reconciliation closes
the intent even on a source I/O failure. A mismatched source seal does
not consume a different job’s intent. Every such decision holds an exclusive
lock on the control directory, so parking cannot slip between another
delivery's check and its attempt record. If opening, reading or sealing the
intent fails, the handler attempts to persist a separate parked marker.
It never creates a missing attempt on behalf of a consumed intent. If marker creation fails, the
handler removes owner write access from the existing control directory
and syncs it. Never change that mode back. If none of these operations
can persist state, or an authorized reconcile cannot open the control
directory at all, the handler raises JobRetirementRequired, refuses every later
command and lets that error escape serve_once without sending a reply. The
launcher must catch it and retire the job. A failed volume cannot provide
durable exclusion, and a restarted handler cannot know about the failure. A duplicate that sees an incomplete record parks
without sending. The first publish syncs its attempt file and the containing
directory before sending. A sync failure parks the job. An attempt visible
after a crash cannot be sent again, even if the first POST never left.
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
a bounded listener, a durable grant source and a tested recovery procedure.
No listener or worker registration is enabled by importing this module.

## Temporal run admission

Keep TemporalRunAuthority on a trusted service with an authenticated client
for the approved namespace. Supply an independent lookup keyed by the
namespace, workflow, immutable job identity and exact run ID. Pin the first
run from the trusted launcher, workflow type, task queue and source fingerprint
at admission. The fingerprint covers the issue, item, execution, binding and
source revision. Never build a grant from the incoming request. Persist one
live grant per investigation and replace it explicitly for each approved
successor. Revoke it when the job or binding is retired.

Every command checks that grant, describes the current running workflow
without a caller-selected run ID, and reads the grant again. For a successor,
the authority walks the prior close events from the pinned first run and
rechecks the current run. Each edge must be a Continue-As-New with an earlier
workflow-task completion ID and the approved workflow type and queue. The
local Temporal 1.32.3 replay returned an unspecified initiator for an SDK
continuation. Accept that form with the same checks as a workflow initiator.
Reject retries, cron, failures, cycles, unknown initiators and incomplete
history. Park after 16 hops or three seconds. Do not cache a successful check.
Keep close events and their payloads inside the trusted service.

InvestigationAccess gets a fresh decision before loading the job-local store
and checks its source fingerprint. Only an authenticated response bound to
this request may supply that decision.

RemoteAuthority opens a fresh TLS 1.3 connection per decision. Provision a
separate pair of pinned leaf certificates for each job and authority route.
Never reuse the worker channel or expose either private key to the producer.
The job sends an 80-byte query containing a domain-separated route hash,
the run UUID and a fresh 32-byte nonce. AdmissionServer uses its configured
route and runs the Temporal check on the client event loop. Serve connections
on a separate bounded thread pool. The 64-byte reply contains the SHA-256
of that query and the sealed source fingerprint. Failure closes the connection
without a reply. The job receives no Temporal credentials or history.

The local replay exercises both TLS exchanges on socket pairs with a real
Temporal server and simulated grant replacement.

Supply ApiGrantLookup to TemporalRunAuthority for a database-backed check.
Provision the fixed API address, exact route and a third independent pair
of pinned leaf certificates for that job outside the workflow. Neither
the producer nor the worker may access the lookup key. Connect only to
ServeSourceGrant in mctlhq/mctl-api#1325. Each lookup uses fresh TLS 1.3
with ALPN `mctl-source-grant/1`, a 16-byte run UUID and 32 random bytes.
Require the request hash and a four-byte big-endian length before reading
at most 8192 bytes of UTF-8 JSON. Reject mismatched routes, runs and
duplicate fields. The wire format has no authenticated negative response.
A closed connection, a truncated frame, a denial and a timeout all raise
StoreUnknown. None can establish absence or authorize a fallback. Do not
cache grants. Bracket the final Temporal observation with matching grant
lookups. That observation is the decision point. A later change can race
delivery, so a decision alone never permits a source read or write. The two-second lookup limit is inside the three-second authority
budget. Listener registration and credential provisioning remain open.

A decision cannot atomically cover a later S2 write. Keep S2 authorization,
revocation and version checks in force, and verify the in-flight revocation
boundary before enabling dispatch.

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

### Stage a pinned source tree inside an isolated job

The trusted staging controller can call private_checkout with a fresh
job-private scratch volume, a live authorization callback, workflow and previously
sealed source fingerprint. The controller must choose the repository reader
from the same trusted binding. Its arguments are the sealed binding
ID, object kind, exact Git ID, remaining byte limit and the absolute
staging deadline. Resolve the target
provider, owner, repository and immutable repository ID from that binding.
Never infer a repository from the issue URL. The issue tracker and the
bound source may be on different providers. Authorize the
repository independently, bound the transport before buffering, and return
raw Git object bytes. Do not pass provider credentials or a Git directory
to the producer. The reader is injected for tests. No production source
provider or worker registration is enabled here.

The controller binds the callback to the exact namespace, workflow, run
and job identity. Resolve the current grant and matching store each time.
A cached store alone cannot detect a withdrawn run grant. Staging checks
the source fingerprint and S2 binding at entry, after each object read
and immediately before yielding the directory. Loss of authority, timeout
or substitution prevents further traversal and discards the staging tree.
A read already in flight can complete. Its result is discarded if the
check fails. The reader still owns transport deadlines and must authorize
the target before each fetch. Recheck before producer startup and during
later actions because staging cannot revoke a directory already mounted.

Pass one absolute deadline, computed with time.monotonic() in the controller,
to private_checkout. Both resolve(deadline) and the provider reader receive
that value on every call. Supply it to run_store for each binding lookup.
Each request has a ten-second limit or the remaining staging time,
whichever is shorter. The store checks the remaining time before acquiring
a token and before name resolution, each TCP connection, the verified TLS
handshake and each response read. Resolution uses at most eight slots per
process. A slow system resolver may finish after the caller returns. It
never receives a credential or opens the connection. Response checks
also cover sockets detached by a Connection close header. A timer
interrupts the connected descriptor at the deadline even inside header or
chunk parsing. The request cancels and joins the timer before returning.
An interrupted response is always discarded, even if the body looks
complete. The API uses no HTTP trailers. A chunked reply must end with
the empty trailer delimiter, and each chunk-size line must be hexadecimal
digits ending in CRLF, with no chunk extension. Recheck this on a Python upgrade because
the transport tightens the CPython 3.12 parser's default behavior.
Token acquisition and all other callbacks must respect the remaining
budget. A monotonic timestamp is local to the controller. Never serialize
it to a different host or reuse the staging budget for proposal publication.

The controller cannot interrupt a blocked callback or filesystem operation.
It discards late results. Enforce an independent job deadline and cleanup on
termination. A walk of N objects makes N + 2 grant lookups and binding reads.
Measure those costs under real transport latency before enabling the worker.
Never retry a failed authorization as an anonymous read.

The directory lasts only for the context lifetime. Staging recomputes Git
object IDs including type and length. Git SHA-1 identifies the pinned
objects. It does not authenticate the provider. Only directories and
regular files are staged. Files lose executable bits. Links, submodules,
ambiguous names, non-ASCII names, case collisions, .git and malformed
entries park the job. Limits are 32 nested levels, 4096 object reads
including the commit, 4 MiB per object and 32 MiB total including metadata.

The volume must be inaccessible to other processes during staging. Mount
the resulting directory read-only, noexec and without device access in
the separate producer. A file mode alone cannot enforce this. Never run
repository hooks, interpret project configuration or install dependencies
during staging. Recheck admission before starting the producer. Stop all
consumers before leaving the context. Require volume removal on job death.
For rollback keep dispatch disabled, discard the scratch volume and retain
the sealed binding. Never substitute a branch head or a public clone.
