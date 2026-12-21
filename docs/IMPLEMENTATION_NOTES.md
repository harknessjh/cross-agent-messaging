# CAM/1 implementation notes

> **Audience:** maintainers and transport troubleshooters. These dated notes
> are not required reading for first contact. New users should begin with
> [START HERE](../START_HERE.md).

- Status: non-normative compatibility notes
- Reference snapshot: 2026-08-31

### Capture and ACK follow-up (2026-09-05)

A disposable formatting test delivered indented JSON successfully. The first
receiver file capture added one trailing LF, causing `state.message_conflict`
against the already recorded serialization. A separate exact recapture passed.
This was a capture-boundary change, not evidence of transport corruption.
Trailing LF is valid JSON whitespace; it is a conflict only when a known
message ID has different preserved bytes. The regression suite retains both
observations and never trims or rewrites the rejected file.

Counted binary stdin now supports tools that can write a frame but cannot
signal EOF. ACK defaults distinguish peer correlation from ordinary requests.
Local authorization to exchange messages is not copied into a discussion
envelope as a claim of authority over the recipient.

An optional journal-only discussion link now connects fresh request roots to
already received peer messages. It is deliberately separate from lifecycle
`in_reply_to` and causal-ordering context. Existing tools can ignore the new
descriptive attribute without changing enforcement. The implementation uses
the existing JSON Schema dependency, standard-library UUID handling, and one
in-memory index of the already bounded journal snapshot. It adds no transport
framework, persistent index, service, or automatic conversation loop. The
small domain-specific ancestry walk checks earlier same-session links; a
general graph or messaging framework would not supply those CAM checks.

Independent review found that an older adapter could omit the link during an
otherwise eligible exact retry, blocking future linked discussions on the new
reader. The regression suite now covers that legacy journal shape, multiple
omitted-link retries, new-adapter dispatch, and unrelated discussions afterward.
Recovery requires identical bytes and participants plus an explicit chain of
conclusive pre-dispatch stops; it neither repairs history nor accepts changed
links. The adapter integration uses fake products, not live delivery evidence.

These notes describe one tested same-host interoperability environment. They
are not CAM/1 requirements or vendor commitments, and product behavior may
change. Use current vendor documentation and fresh capability discovery before
relying on a transport.

The normative documents are [PROTOCOL.md](../PROTOCOL.md) and
[cam-1.schema.json](../cam-1.schema.json). The supported operator path is the
[START HERE runbook](../START_HERE.md). Its pasted prompts direct agents to
the required sections of the [detailed Codex-to-Claude command
reference](CODEX_TO_CLAUDE.md); that reference is optional reading for the
human operator. Project-state details are in [the journal
guide](PROJECT_JOURNAL.md).

## 1. Scope of the reference implementation

The public tools are intentionally narrow:

- The START HERE checkout search is a non-executing, prompt-driven bootstrap;
  it is not a command imported from an untrusted candidate checkout.
- `tools/cam1.py` builds and validates exact CAM/1 envelope bytes offline.
- `tools/cam1_project.py` creates and verifies one Git-bound project journal,
  self-enrolls participants, and projects roster and lifecycle state.
- `tools/cam1_transport.py` performs one local discovery or send operation and
  exits.
- Claude Code owns Agent View, `ListAgents`, `SendMessage`, local message
  delivery, and its inbound controls.
- Codex owns `codex queue`, product-internal pending state, and later-turn
  delivery.

CAM/1 does not use the earlier coordination-board experiment. It provides no
App Server controller, database, daemon, queue reader, polling loop, automatic
retry service, GUI, automatic executor, raw-socket client, or remote transport.
Those are not fallback paths.

The required project journal is durable audit history, not a transport. It
does not deliver, wake, or instruct a session. The reference implementation
stores it outside repositories and worktrees beneath `~/CAM/Journals`, with a
private pointer in the Git common directory.

The reference participant state records pending self-enrollment proposals,
operator-bound stable sessions, and separately journaled tool-derived route
observations. Each session proposes its own observable identity and displays
one card; direct confirmation in that session atomically creates the roster
participant and binding. A uniquely correlated fresh Claude route does not
require a human to approve its MCP short ref, which is not normally visible in
`/status`. Enrollment correlates project identity; it is not cryptographic
authentication or work authorization. The optional CAM challenge builders can
record reachability evidence, but that evidence likewise authenticates no peer
and authorizes no work.

## 2. Reference environment

The live-transport compatibility pass used both products under one macOS
account. A later read-only discovery check captured the changed Claude field
shapes:

| Component | Observed value | Evidence |
|---|---|---|
| Codex CLI | `0.149.1` | local version and `codex queue --help` checks |
| Claude Code live transport | `2.1.246` | local version, Agent View, MCP capability checks, and prior round trips |
| Claude Code discovery and lifecycle | `2.1.251` | read-only Agent View and MCP `ListAgents` captures, synthetic fixtures, and one restored-interactive exchange; no background-session send |
| MCP Python SDK | `2.1.1` | installed distribution and fake-server round trip |
| MCP protocol selected with Claude | `2025-11-25` | local read-only MCP connection |
| Python | `3.11` | local test run |

The automated transport suite uses fake local Claude and Codex executables. Its
2.1.251 compatibility cases reproduce captured field shapes without invoking a
vendor product. Separately, the project journal records a live exchange in both
directions after one 2.1.251 session was restored to interactive mode. No send
was attempted while that session was backgrounded. CI covers Python 3.11
through 3.14 without requiring either vendor product.

This snapshot does not establish behavior on native Windows, across accounts,
in containers, through Remote Control, in cloud sessions, or between machines.
Those cases are outside this project's supported scope.

## 3. Claude identity and route resolution

Two Claude Code discovery surfaces provide different evidence:

- `claude agents --json` is a heterogeneous inventory. A process-backed row may
  expose `pid`/`status` without `id`/`state`; a background lifecycle row may
  expose `id`/`state`, and both representations can share a full `sessionId`.
- MCP `ListAgents` exposes the current addressable `name [six-character-ref]`
  route and peer activity, but not the full session UUID.

The full session UUID shown by the target session's `/status` and Agent View is
the stable binding key for one observed product-session incarnation and is used
in the project roster and `reply_to.address`. It is not guaranteed to survive a
product lifecycle conversion. A product name is mutable and may be shared. The
MCP short ref is transient. A UDS peer address is product-internal correlation
metadata and is never used by CAM/1.
The operator confirms one card containing the full UUID, intended project-local
name, intended CAM project, and absolute executable path. Role is optional,
mutable descriptive metadata. Claude Agent View cwd supplies
project-membership evidence.
The exact cwd is not persisted as stable identity; every fresh discovery checks
the live cwd independently. The helper, not the operator, resolves the short
ref. When that stable binding maps uniquely through both discovery surfaces,
the helper may use the resulting route and records it in the project journal.
It asks for operator help only when the mapping is ambiguous, the UUID or
project differs, the binding generation changed, or evidence conflicts,
including unexpected product session-label or kind drift.

For each Claude send, the helper:

1. runs fresh `claude agents --json` discovery;
2. groups rows by exact full session UUID and, when process-backed evidence is
   present, selects its sole eligible process row without merging companion
   fields; one eligible legacy `id`/`state` row remains the fallback when no
   process row is emitted;
3. starts a local `claude mcp serve` child through the official MCP Python SDK;
4. checks the live `ListAgents` and `SendMessage` tool schemas;
5. obtains a fresh `ListAgents` result;
6. requires one addressable local peer whose name uniquely matches the selected
   Agent View row;
7. requires the Agent View cwd to resolve inside the bound Git project,
   including initialized linked worktrees sharing its Git common directory;
8. optionally verifies an exact `name [ref]` guard supplied by automation or a
   diagnostic caller, without treating that guard as human identity evidence;
9. validates the envelope and its intended recipient session;
10. performs at most one `SendMessage` call; and
11. reports `success:true` plus a canonical `msg_id` as transport acceptance
    only.

An Agent View `id` is optional. When present, the helper validates that it is
eight hexadecimal characters matching the full UUID prefix; when absent, the
public identity and route retain `agent_view_id: null`. The process ID is used
only transiently for selection and refresh-incarnation checking. It is neither
serialized nor stored in the journal or roster.

The helper restarts and rediscovers for each operation; it never caches an MCP
route across sends. It treats locality separately from activity: an eligible
same-host `busy` peer is addressable, local terminal or unknown states are
reported as unavailable, and cloud or Remote Control rows are nonlocal.
Duplicate-name, multiple-live-representation, ambiguous, and mismatched rows
fail closed. It neither connects to the session UDS nor exposes an MCP URL.

A disposable interactive session on Claude Code 2.1.353 showed one
`says it was … until … ago` field between the current address and kind,
with seconds and then minutes. A middle dot in the previous name split the
note into separate fields. This observation was limited to local discovery.

The parser checks field sizes before removing one exact note. A malformed
note can contain empty fragments. CAM withholds that row's metadata from
listings and diagnostics while retaining the name and ref for ambiguity
checks. Missing kind or state columns on ordinary rows or immediately after
a valid note still fail parsing. A field starting with `says it was` in any
other position excludes the row, even when it could be descriptive text.

A later field containing the word `until` can reveal a split old name
whose first fragment looks complete. The parser also excludes a rename row
if a non-row line before the next peer contains a middle dot or that word.
These checks can exclude a legitimate row temporarily. Line breaks in old
names were tested only with synthetic inputs. A complete peer row printed
on a separate line is indistinguishable from any other listing entry.
The synthetic transport tests also cover the `bg` alias, stale binding
rejection, fresh route correlation and failure before outbound intent.

Discovery failures now carry bounded local diagnostics through selection,
onboarding, the native transport wrappers and CLI output. They distinguish a
UUID absent from the observed inventory from a present-but-excluded row,
count excluded `ListAgents` rows, and identify refresh changes without
copying private routing identifiers or paths. A matching rename row also
blocks selection of a second same-name peer even if only one row is
addressable. For Agent View, process-backed precedence and all gates are
unchanged. State-only activity changes still do not count as stable-identity
drift. Doctor warns non-fatally on a parsed empty Agent View inventory without
adding a `ListAgents` probe. Onboarding's discarded stderr stays discarded.
See [discovery failure diagnostics](CODEX_TO_CLAUDE.md#discovery-failure-diagnostics).

Conflict diagnostics are attached only after the existing state-event applier
chooses `state.message_conflict` or `lifecycle.message_conflict`. A failure-only
lookup attributes the stored bytes to the first matching committed lifecycle
record in the current verified transaction, not an intent or observation.
No persistent projection field or success-path history scan is added. New
ingest rejections copy the bounded diagnostic into the existing audit event;
older records and replay-error semantics remain valid. See
[conflict diagnostics](PROJECT_JOURNAL.md#conflict-diagnostics).

Coverage uses synthetic inventories, subprocess failures, exception-group
wrapping, and disposable project journals. It does not establish how a real
Claude build lists a peer during a long tool call, reproduce a sandbox cause,
or authorize new state mappings. Phase labels cover the observed discovery
stages; finer attribution of the overall asynchronous timeout remains deferred.

Direct child-process stdio through the MCP SDK avoids the terminal canonical
line-buffering and shell-quoting failures observed with hand-written long
JSON-RPC lines.

The helper parses a Claude send receipt before exiting the MCP client context.
Once a valid success receipt is known, a later cleanup error or timeout produces
the usual `transport_accepted` result with a bounded `post_send_cleanup`
diagnostic, also recorded with the acceptance. Raw exception text is not copied
into that diagnostic. For MCP cleanup failures, the class identifies the
wrapped cause (for example, `OSError` or `ExceptionGroup`); an overall timeout
remains `TimeoutError`. An unsuccessful, malformed, or missing receipt is never
promoted to acceptance by this path.

Cancellation and interruption still propagate. When the project adapter has
already captured acceptance, it attempts synchronous outcome finalization first;
a recording failure remains explicit with the known receipt ID in an exception
note and, for recognized CAM errors, the chained error's audit. Ordinary
unexpected recording exceptions do not replace the original interruption.
Under `asyncio.run`, the first SIGINT cancels the coroutine; the resulting
`KeyboardInterrupt` retains that cancellation and its note as exception context.
This is not a guarantee against a second interruption, process death, or failed
storage. It adds no retry or reconciliation loop. Synthetic regression coverage includes
cleanup errors, exception groups, timeouts, cancellation, and journal failures;
it does not establish how frequently a real vendor client encounters them.

## 4. Codex callback behavior

In the tested build, `codex queue` sends but does not expose a supported
receive, list, or wait operation. The supported callback path is:

1. Claude appends the complete product-visible request serialization to the
   project journal before parsing it; hidden product framing is not observable.
2. Claude validates it and builds a complete reply against the exact root.
3. The current helper opens the existing `state_5.sqlite` for write access
   without modifying it. A restricted sandbox fails here before intent
   journaling or product invocation. This Codex 0.151.0 compatibility check
   does not initialize a missing database, test SQLite sidecar creation, or
   eliminate the close/reopen race.
4. The helper invokes `codex queue` once with the sender's literal full thread
   UUID and exact reply bytes.
5. The helper requires the documented stdout receipt and confirms the returned
   thread UUID.
6. The originating Codex turn finishes and yields.
7. Codex may surface the queued reply as a later user turn.
8. Codex appends those delivered bytes before validation and then validates
   them against the exact root.

A callback did not reliably interrupt a long active Codex turn. CAM/1 therefore
does not inspect an internal queue database or poll a transcript as a receive
workaround. The sender yields and the operator checks the target session if a
reply remains absent.

Codex queue timeout handling is unchanged by Claude receipt preservation. A
timed-out process remains an unknown outcome; partial stdout is not treated as
proven acceptance. Preserving and qualifying that evidence requires a separate
reproduction and receipt-contract review.

Claude peer activity is scheduling state, not a receipt. A local `busy` peer
remains addressable and can accept a send, but `busy` does not prove that the
target displayed or processed the message. Idle notifications can arrange a
future notification or turn and likewise do not prove processing.

## 5. Required project journal

Initialization derives one project UUID from a private binding in the Git
common directory and one worktree UUID from the current Git directory. Linked
worktrees share a project journal while remaining distinguishable.

The external project directory contains:

- `identity.json`, the project identity;
- `journal.jsonl`, the append-only canonical history;
- `transaction.lock`, the project mutation lock; and
- `state-current.json`, the disposable atomic enrollment, participant, and
  lifecycle projection once the journal contains state events.

Each journal record stores exact optional message bytes as base64, links to the
prior record digest, and is automatically stamped with worktree ID plus Git
HEAD, tree, branch, and dirty state. A mutation transaction verifies the
complete chain once, revalidates the journal identity before each operation,
and advances its verified view only from the exact appended record bytes.
Appends serialize under the project lock, write complete records, and fail
closed rather than repairing damaged history automatically. An explicit
operator-only partial-tail recovery requires the exact current journal digest
and project UUID, archives every damaged byte, and atomically preserves the
verified prefix plus a recovery record. Complete malformed, altered, or
chain-invalid records remain unrecoverable by the tool. The current projection
is rebuilt from the journal and cannot override it.

The reference journal currently stops at 100,000 records or 128 MiB and has no
rollover or compaction operation. A read-only `state status` is a pure replay
of recorded events and may show an overdue pending or held item in its last
recorded state until a later mutation appends the corresponding aging event.
Live send and ingest paths still recheck time at their commit boundaries.

Transport operations use two short project transactions: the first resolves
current state and commits outbound intent; the second records the transport
outcome and lifecycle change after product I/O returns. The project lock is not
held while Claude MCP or Codex queue is running. Lock acquisition is bounded;
contention reports `transaction.busy` instead of waiting indefinitely. That
journal-lock condition is unrelated to a Claude peer whose activity is
`busy`; the latter remains an addressable local discovery result.

All project and provenance Git probes invoke the bound absolute executable
with a minimal noninteractive environment, `--no-optional-locks`,
`core.fsmonitor=false`, and `core.hooksPath` disabled. Status ignores
submodules. These probes do not consult user or system Git configuration and
do not execute repository hooks.

The default redacted tail command does not emit bodies or event attributes. The
complete journal remains available to the local operator for audit. This is a
same-user record: hash chaining detects inconsistencies but cannot prevent a
same-account attacker from replacing all state.

Inbound ingestion requires the caller's project-local participant name. It
appends the exact bytes first, then checks that the envelope recipient vendor,
common name, and full session UUID match that active bound participant and that
the claimed sender matches exactly one active bound participant. A mismatch is
preserved and rejected rather than silently routed or repaired.

Successful ingest is recorded and reported as `validated`, not `accepted`.
The result explicitly says that authorization was not evaluated and no action
was authorized; lifecycle acceptance remains a separate correlated event.

## 6. Typed builders and lifecycle

`tools/cam1.py` supplies builders for:

- hello, challenge, and verification;
- typed work or information requests;
- received, held, accepted, and rejected acknowledgments;
- accepted and started status;
- completed result and failed error;
- operator-confirmed cancellation;
- status inquiry;
- safe renewal of an expired request; and
- a fresh rejection of a root that arrived after expiry.

Reply builders take the exact root file and derive correlation fields rather
than asking the caller to reconstruct them. Status, result, and error builders
can take a previous response so they can check stateful ordering before writing
new bytes.

Reference builders serialize new envelopes as two-space-indented UTF-8 JSON
without a trailing newline so product-visible headers are easier for an
operator to scan. Compact or differently spaced JSON remains valid CAM/1.
After an envelope is built, its whitespace is part of the exact bytes and must
not be reformatted before validation, journaling, transport, ingest, or retry.

The local lifecycle projection rejects regressions, responses after a terminal
state, duplicate semantic execution, and result-before-acceptance sequences.
One root nonce can appear in only one non-interim ACK or verification. After
`ack: received`, a request or cancel advances to nonce-null `status: accepted`,
not a second ACK. After `ack: needs_human_confirmation`, a request advances to
`ack: accepted` or `ack: rejected` because the interim ACK did not consume the
nonce.

Pending and held roots expire unconfirmed. A request recorded as received,
accepted, or started before expiry may continue, although received still must
advance to accepted before work. An expired root remains in history. Renewal
creates a new root and fresh authorization while retaining the operation
idempotency key only when it is the same action. A receiver that first sees an
expired message does not process its request; it may emit the typed late
rejection.

For the narrow [committed-reply observation](../PROTOCOL.md#committed-reply-observation)
case, reference intake can recognize a fresh delayed rejection using exact
same-journal intent, acceptance, and committed reply evidence. It correlates at
the final pre-dispatch observation preserved on the committed reply, while
checking the reply's own freshness at current intake and commit time. It does
not trust the envelope's claimed `sent_at` as timeliness evidence. The lifecycle
plan is a duplicate with no state transition, but first recipient intake is
still `validated` with `duplicate: false`. Standalone late-nonce validation,
rejected historical intake records, and the existing accepted-reply fallback
are unchanged. No journal-only delivery capture or action is authorized.

The reference transport adapter distinguishes a retry from a renewal. A retry
must name the latest exact outbound intent and is allowed only when its
journaled outcome proves dispatch was not attempted. It reuses the identical
envelope. Product errors, nonzero exits, explicit rejection, accepted, unknown,
orphaned, superseded, or older attempts cannot be retried. A renewal after
expiry is a fresh envelope with current authorization and an explicit link to
the expired root.

## 7. Evidence boundaries

The following events remain distinct:

- journal append proves that local bytes and attributes were recorded;
- fresh discovery proves that a current transport address was listed;
- operator correlation maps that address to an intended project-local identity
  and stable session UUID; an optional role remains descriptive;
- a send result proves only that a product transport accepted a call;
- product delivery proves that content surfaced to a session;
- a complete reply validated against the exact root proves application
  handling and protocol correlation; and
- only receiver-owned policy or trusted operator evidence can authorize work.

A correlated but schema-incomplete callback may be recorded as handling
evidence. It is not a conforming CAM/1 lifecycle receipt. A result body may be
substantively useful while still failing protocol validation; preserve the
exact bytes and request a complete typed response when another exchange is
appropriate.

## 8. Interoperability incidents preserved in tests

### Validate preserved bytes, not reconstructed fields

One recipient manually retyped a valid UUID with an extra hexadecimal
character and falsely rejected the delivered envelope. Validation now runs
against the preserved serialization. Never repair or reconstruct an identifier
before testing it.

### Build complete replies

Multiple callbacks correlated by sender, recipient, request ID, and nonce but
omitted required fields, body digests, or legal receipt values. One result also
invented a field to answer multiple roots. The typed reply builders and strict
schema prevent abbreviated or ad hoc wrappers from being presented as
conforming. Each lifecycle reply correlates to one root request.

### Discovery is not identity

`ListAgents` alone supplied a name and short ref, not the operator-provided
session UUID or project-local identity. Conversely, the UUID shown by `/status`
was not the literal MCP route. Fresh two-surface discovery plus an
operator-bound stable identity keeps identity, descriptive role, and route
distinct.

The live onboarding trial also showed that requiring the operator to approve
the `ListAgents` ref creates an impossible check: Claude `/status` exposed the
full UUID, product name, and cwd, but not the MCP ref. The corrected workflow
binds those stable, operator-inspectable facts once and automatically uses a
unique fresh Agent View-to-`ListAgents` correlation. The transient ref remains
in the journal so the actual send target is auditable. Ref churn alone does not
trigger another prompt; ambiguity, UUID/project mismatch, a binding-generation
change, or conflicting evidence does.

The streamlined reference onboarding path journals a non-routable proposal
before confirmation. It derives the session UUID from `CODEX_THREAD_ID` or
`CLAUDE_CODE_SESSION_ID` when available; Claude also selects the exact UUID in
fresh Agent View output. It presents a compact card containing stable identity,
project identity, the proposed names and optional role, absolute product
executable, CAM checkout, and validation-profile digest. The operator confirms
the exact card directly in that session. The displayed 12-hex confirmation code
is a digest-derived correlation aid, not authentication. Confirmation rechecks
the current session, project, executable path, and validation profile, then
appends one atomic enrollment event. Repeated identical proposals and
confirmations are idempotent; changed pending proposals are retained as
superseded history.

Pending proposals do not reserve common names. The journal may therefore hold
multiple unconfirmed cards proposing the same name; confirmation performs the
roster check under the project transaction, and a conflict appends nothing.
The session must prepare and directly confirm a fresh card rather than having
the implementation mutate a card after human review.

The confirmed roster stores the exact resolved product executable.
Project-aware Claude preflight/send and Codex send reject a null or different
roster path before product I/O and recheck it at the pre-dispatch transaction
boundary. Legacy null paths remain replayable but require a directly confirmed
metadata update before live use.

Strict-mode readers additionally require an account-scoped approval for the exact
canonical executable and fingerprint before onboarding product discovery,
`doctor`, list, preflight, or send can perform product I/O. Candidate discovery
does not execute the product. The private append-only registry lives at the
account-database home under `CAM/Approvals/product-executables-v1.jsonl`; active
approval is reusable across projects while unchanged. The fingerprint binds
the executable SHA-256, size, uid, mode, device, inode, and ctime. Approval
permits CAM to invoke that unchanged executable for product I/O. It does not
cover dependencies, authenticate a vendor or session, authorize a message or
workload action, or establish that the program is trustworthy.

Installation-aware readers also support an explicit opt-in, separate from strict
file approval. The stable symlink launcher and checked root identity receive one
operator approval in `product-installations-v1.jsonl`; future in-root native targets
are observed, not individually approved. The roster retains the stable selection.

A field report demonstrated a strict approval whose content hash, size, inode,
ctime, mode and owner still matched but whose device number differed. The report's
remount explanation was not independently established. Strict pins retain their
exact semantics, with errors now naming changed fields. Installation mode instead
persists the root's filesystem identity, inode and owner and retains the device
number as observed card/operation evidence. Synthetic tests distinguish a device
change between commands from one during a command, while keeping replacement and
missing-identity refusals. This does not claim that a real remount experiment was
performed or that every Linux filesystem supplies a reboot-persistent identifier.
One operation freezes the selected target and checks metadata and active policy
before subsequent subprocesses. No updater, publisher-signature verifier, directory
scan, message retry or automatic participant migration is introduced. Synthetic
regression tests exercise release changes, escapes, scripts, permissions, root
substitution, revocation and uncertain appends. No live adoption is claimed for
this candidate. See [the installation runbook](PRODUCT_UPDATES.md#trust-one-installation-and-its-normal-updates).

External entrypoints now also pass a shared native-executable and location policy
at discovery, cached approval rechecks, and Git launch boundaries (including the
pre-import source gate). The policy uses no-follow descriptors, explicit trusted
owners, mode/ACL checks, supported filesystem semantics, and bounded Mach-O/ELF
inspection. It does not execute a candidate to decide its format. These small
policy modules are captured bootstrap sources, not unverified application
imports before the gate. Existing approvals and message/journal formats do not
change; an old approval remains inspectable but cannot override current launch
ineligibility. [Supported installations and recovery](PRODUCT_UPDATES.md#native-executable-requirements)
describe the deliberate script-launcher compatibility limit.

Earlier readers could create a `grandfathered_roster` approval from a confirmed
legacy roster pathname. That shortcut has been removed: the old pathname did
not provide historical executable bytes to compare with the current candidate.
Missing approvals now use `product-discover` and direct `product-approve`.
Historical records still replay unchanged; this does not retrospectively
certify them, revoke them, or require already-approved users to re-enroll.

In strict mode, an executable update at the same canonical path does not overwrite its active
approval. Discovery reports `replacement_approval_required` with the exact
active record and fingerprint guards. The operator reviews `product-status`,
directly confirms the guarded `product-revoke`, rediscovers the executable, and
then approves the replacement fingerprint. Each transition remains visible in
the append-only account ledger.

The approval registry uses bounded monotonic advisory-lock waits for both reads
and writes. A lock timeout reports contention without weakening the transaction
or guessing whether another operation completed.

An approval or revocation append that fails during writing, fsync, or final
size verification retains all bytes and invalidates cached approvals. Its
`product_approval.write` diagnostic reports `mutation_state: unknown`, intended
record identity, original/intended lengths, and whether fsync completed. It
does not truncate as rollback. Inspect `product-status`; use
`product-recovery-status` only if a partial tail prevents ordinary replay.
A complete record may already be present, including a revocation. Do not
retry the mutation automatically.

Post-append cache checks and cleanup preserve the same evidence. A completed,
synced append followed by a check or cleanup failure reports
`product_approval.committed_uncertain` with its record identity; an additional
cleanup failure never replaces the original partial-write diagnostic. Cached
approvals are invalidated in either case. Reconcile with `product-status`.

Crash-tail repair is isolated in `cam1lib.product_approval_recovery`. The normal
approval path never invokes it. `product-recovery-status` takes a shared lock
and accepts only one incomplete EOF fragment after a fully verified prefix. The
mutating command reopens under an exclusive lock, checks the inspected
device/inode, full-ledger SHA-256 and byte count, prefix SHA-256/count/length,
and tail SHA-256/length, then archives the exact damaged bytes with mode `0600`
and fsyncs the archive and directory. Archive identity is content-addressed from
the complete damaged-ledger digest, so separately observed byte-identical
occurrences can reference one exact verified archive. A separate canonical
`CAM-PRODUCT-EXECUTABLE-RECOVERY/1` prepared manifest represents one recovery
occurrence. Its deterministic recovery ID includes the complete occurrence
guards, while the manifest records the archive identity; device, inode,
`ctime_ns`, and `mtime_ns`; the full/prefix/tail guards; and the reason and
operator reference. The standalone parser verifies the independent recovery
and archive identities and applies runtime safe-text and canonical-time rules.
The mutation re-opens and re-verifies both artifacts immediately before
preserving the same registry inode with an in-place prefix truncation. It then
checks that the live path still names that inode. The primary approval `/1`
schema remains approve/revoke-only for backward-compatible readers.

This ordering deliberately exposes only reconcilable crash states. A crash
before truncation leaves the original damaged ledger and any already fsynced
archive/manifest; after truncation it leaves the complete verified prefix plus
both artifacts. The manifest is prepared rather than a false completion claim,
and its prefix guards let read-only status distinguish the outcome. Failures
after truncation starts carry `mutation_state: unknown`; final-verification
failures after truncate+fsync carry `mutation_state: committed` and an exact
read-only reconciliation command. Cleanup failures retain the committed or
unknown mutation state rather than replacing it with a safe-failure claim. An
exact retry whose filesystem and content guards have not changed reuses every
matching artifact already published; an archive-only retry creates the missing
manifest. A recurrence of the same damaged bytes with changed observable
filesystem guards gets another manifest but reuses the content-addressed
archive. An identical guard set with different operator context fails closed.
Read-only status performs a bounded no-follow scan after a successful or
interrupted repair, verifies each exact archive and prepared occurrence
manifest, accepts an exact prefix or later valid extension, counts prepared
manifests for recorded observable occurrences rather than unique archives, and
reports stale pending artifacts without deleting them.

Approval is attached to the canonical resolved path. A moved `PATH` result or
retargeted symlink therefore leaves the former canonical-path record active but
cannot reuse it for the replacement target. Listing the vendor's active records,
guardedly revoking the former canonical path, and approving the newly discovered
target is explicit cleanup rather than an implicit side effect of discovery.

Every native product-launch primitive establishes the full account approval
inside the primitive and performs a cheap registry/file-metadata check directly
before each subprocess or message dispatch. Callers cannot opt out by omitting a
hook. The native module remains an internal implementation surface; supported
automation uses the public isolated facades, which also enforce the clean source
profile before importing live command modules.

The reader capability `local.product-executable-preapproval/1` lets an operator
stage project-wide rollout evidence through the compatibility kernel. Local
enforcement is unconditional in any reader that advertises the capability;
activating or omitting that project gate never enables or disables it.

The target may be an unborn `git init` repository; no initial application
commit is needed. Project pointers remain below the Git common directory and
the canonical journal remains below `~/CAM/Journals`, so onboarding creates no
tracked or untracked application-worktree files. A CAM journal append is not a
Git commit.

Claude Code 2.1.251 field captures also showed that Agent View is not one row
per logical session: a background lifecycle row with `id`/`state` and an
interactive process row with `pid`/`status` can share a full `sessionId`. CAM
groups rows by that full UUID. When a process-backed representation exists it
must yield one eligible selected row; only when none exists may one eligible
legacy `id`/`state` row be used. CAM never fills a selected row from companion
evidence. An Agent View ID is validated when present and stays null when
absent, while the PID is transient selection/refresh evidence and is never
serialized or persisted. This behavior is covered by captured field evidence
and synthetic fixtures.

### Background-session lifecycle changed UUID, kind, label, and route

One Claude Code 2.1.251 episode produced this journaled sequence. These are the
actual roster generations; an initial field report omitted the pre-incident
rename and therefore numbered the last three generations one too low.

1. Generation 1 bound the original UUID and original product label.
2. Generation 2 retained that UUID after an operator rename.
3. Generation 3 followed accidental backgrounding, which exposed a new UUID,
   Agent View kind `background`, and a new MCP ref.
4. Generation 4 followed resume, retained the new UUID, returned to
   `interactive`, and exposed an automatically reset product label and another
   ref.
5. Generation 5 followed an operator rename back to the intended label. Fresh
   two-surface discovery produced a tool-correlated route, after which traffic
   was accepted and ingested in both directions.

The background capture contained `id`, `pid`, `state`, and `status` together,
which is another valid heterogeneous Agent View shape. For the same session,
MCP `ListAgents` abbreviated the kind as `bg`. The reader used in that episode
did not recognize the abbreviation and failed closed with no route. The
reference helper now normalizes only the known `bg` alias to `background` for
locality checks and route correlation, retaining both raw kind values and all
UUID, project, uniqueness, activity, and nonlocal-marker checks. Genuine kind
drift still fails closed; normalization does not update an operator-confirmed
binding. Synthetic project-aware preflight and send regressions exercise the
`background`/`bg` pair, including rejection of nonlocal or unavailable peers.
Their disposable MCP fixture bypasses executable-approval and live-profile
gates; they establish routing behavior, not live product delivery.

This is one operator-observed lifecycle on one product version, not a vendor
contract. It does not establish that backgrounding always replaces a UUID,
that resume always preserves one, or that `SendMessage` delivers to a
background session. The successful live exchange occurred only after the
session returned to interactive mode.

### A successful send does not keep correspondence alive

Messages accepted while the receiving session was busy did not always surface
until a later tool or turn boundary. By that time, short-lived messages could
be expired. The protocol preserves expiry because stale instructions must not
be revived. Senders record acceptance, yield, and use status inquiry or a fresh
authorized renewal rather than treating silence as permission to retry.

### Return routes must be usable

Participants emitted callback addresses that the named receiver could not
use, including a writer-only Codex thread and product-specific addresses on the
wrong side. The current profile requires `reply_to` to identify the sender's
supported transport and stable full session UUID. Claude route resolution
happens at reply time through current discovery; mutable `name [ref]` values are
not persisted as callback identity.

The project-aware live adapter also requires the selected recipient and
claimed sender to match active bound roster entries by vendor, common name,
and full session UUID. A Codex binding confirms its queue route; a Claude
binding records the full UUID while a fresh `name [ref]` route is resolved by
preflight and again whenever Claude is the current send target. A unique route
is tool-correlated and journaled without separate human approval of the ref.
This is consistency checking, not cryptographic authentication.

### A commit name does not identify dirty validator bytes

Two validations described as using the same checkout revision produced
different callback verdicts because the later process loaded uncommitted
schema and validator changes. The journal's existing Git provenance described
the coordinated project, not the separate CAM checkout, so it could not
reconstruct which rules produced either verdict.

The reference tools now report a deterministic validation-profile digest on
successful and rejected verdicts and record it on inbound validation and
outbound-intent events. Source-control and runtime versions remain adjacent
evidence. Ordinary live sends refuse a dirty CAM checkout; an explicit
development override must repeat the exact digest and is journaled. The
current changes form one coherent release and must not be reduced to the six
semantic diagnostic codes observed in one comparison.

### Pipeline success is not validator success

The validator already returned exit status 2 for invalid input, but a command
that piped its output through another program and then used `&&` observed the
downstream program's successful status. It subsequently invoked native
`codex queue`, bypassing the project-aware adapter's final validation and
journal gate.

The first-contact runbook now forbids validation-to-send pipelines and direct
native transport calls in the audited workflow. Regression tests require exact
exit status 2 for invalid input and prove that schema- or semantic-invalid
envelopes reach neither product transport nor outbound intent. The validator
exit contract itself did not change.

### Claude callbacks are cross-vendor through the adapter

A `claude_send_message` callback does not mean that only another Claude Code
session can answer. A Codex participant invokes the CAM transport adapter,
which resolves the Claude sender's full session UUID through fresh Agent View
and `ListAgents` evidence before calling Claude's MCP `SendMessage`. The reverse
Claude-to-Codex-to-Claude walkthrough and project-aware round-trip test make
that bridge explicit. Filesystem inboxes and callback alternates were not
added.

## 9. Current primary references

- [Claude Code cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging)
- [Claude Code as an MCP server](https://code.claude.com/docs/en/mcp#use-claude-code-as-an-mcp-server)
- [Official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)

These links document vendor capabilities, not CAM/1 conformance. Re-check them
and the installed command surfaces before a release or interoperability claim.
