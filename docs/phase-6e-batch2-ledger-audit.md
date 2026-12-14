# Batch 2: coverage ledger boundary review

## Existing guarantees

CoverageService writes use ServiceContext.operation(write=True), which starts
BEGIN IMMEDIATE before reading the ledger or checking domain invariants.
The coverage transaction model is append-only through the service: utilization
is negative, restoration is positive, reversals negate the exact original and
a unique reversal reference prevents reversing an original twice. The service
checks period dates, member/pool ownership, settlement linkage, and document
revision ownership. Balance reads retain unknown and negative balances rather
than treating them as zero. Reimbursement runs freeze the ledger and do not
post movements as a side effect of an estimate.

## First correction: explicit exact retry contract

Previously an external reference collision always failed, including an
identical retry following a lost response. Repeating the same economic event
with a different reference could post another entry. For a host-facing ledger
mutation this is an important failure mode.

CoverageService.record and reverse now accept opt-in retry_existing and
expected_currency keyword arguments. The retry path requires an external
reference and an exact period currency. In the existing serialized write
transaction, the service finds at most two matching rows scoped by pool,
source type and external reference. Only one row with identical normalized
movement fields and reversal linkage may be returned. Mismatched or ambiguous
references fail without a write. Exact historical receipt retrieval does not
reapply the original business operation. New movements still undergo the
existing evidence, date, sign and ownership checks. The original default
duplicate-conflict behavior is preserved for existing callers.

This is service-level idempotency for callers reusing a stable reference,
not an automatic duplicate detector across different references or sources.
It does not add a database unique index or change historical rows. Writers
bypassing the service are outside the guarantee. The regression suite covers
missing identity/currency, wrong currency, changed payloads, legacy duplicate
rejection, exact posting/reversal retry, and simultaneous duplicate requests.

## Remaining design work before MCP writes

Do not expose the existing set_history method as an unrestricted host action.
History completeness is a consequential user assertion, not a conclusion
established by reading one uploaded ledger. The current mutable fields do not
record the basis of the assertion or protect against stale review. Design a
bounded review of the exact pool, cutoff, ledger contents and authority before
adding a completeness mutation. Preserve unknown status when the basis is
missing. Decide how changes to recorded movements affect prior completeness
attestations and how those attestations are frozen into evaluations.

Read-only pool/movement inspection, bounded responses, explicit user approval,
stable operation identities, currency and source ownership checks, and
separate posting/reversal/completeness actions are required at the MCP boundary.
The synthetic sharing gate remains mandatory. Never infer a settlement or
automatically post the evaluated claim.

This commit deliberately does not add MCP tools, migrations or change the
history-completeness interpretation. CI must verify the service changes before
expanding the public interface.

## Second step: read-only history review (service foundation)

`CoverageService.review_history(pool_id, cutoff)` binds a review to the
exact pool identity and current history fields, period dates and currency,
cutoff, and all normalized recorded movements effective on or before that
cutoff. The versioned SHA-256 fingerprint uses canonical JSON frames ordered
by transaction ID, not a balance alone. A posting/reversal pair with zero net
effect still changes the digest. Movements outside the cutoff and exact
movement retries do not change the review. The service streams movements
within a consistent read transaction and returns a fixed-size summary
rather than returning every movement. Existing paginated inspection is
separate. An unrepresentable monetary total fails closed.

This digest is neither evidence of missing movements nor a credential or
authorization. It does not certify that the reviewed contents are accurate or
complete. Review results are not yet durable, and no mutation or MCP tool
accepts them in this commit.

### Proposed durable attestation boundary (next implementation step)

- Require a specific pool/currency/cutoff, expected review digest, a stable
  operation identity, explicit user confirmation and a recorded basis for
  completeness (user assertion or validated source evidence). A document
  upload or model inference alone must never establish completeness.
- Recompute the review under the same serialized write transaction as the
  attestation insert; reject stale reviews without changing the ledger or
  history. Persist immutable provenance and receipts; exact retries return
  the prior receipt, while conflicting reuse fails. Add a durable revision
  or current-attestation identity to the review binding to prevent ABA
  changes to mutable history state from silently reusing authorization.
- New movement or reversal effective on or before an attested cutoff
  invalidates the live assertion in the same transaction; later movements
  and exact retries do not. Preserve the historical attestation and require
  a fresh review before reassertion. No automatic completeness extension.
- Freeze the attestation identity, digest, basis and relevant cutoff into
  newly created evaluations; do not rewrite older frozen snapshots or
  receipts. Preserve legacy service compatibility during migration and
  distinguish unverified legacy completeness from reviewed assertions.
  Define the migration and financial-consumer treatment explicitly before
  enabling any host-facing write. No implicit settlement or evaluation-side
  ledger mutation.
- Keep the public read and mutation contracts separate and sharing-gated.
  Approval and source validation must be enforced by the mutation path,
  not merely described in skill instructions.

This step intentionally leaves the current `set_history`, balance and
evaluation snapshot semantics unchanged. It is a prerequisite, not a
completed attestation system.

## Third step: additive attestation persistence

Revision `0010_coverage_history` introduces two tables without modifying
legacy rows or existing evaluation snapshots:

- `coverage_history_attestations` stores an immutable service receipt: a
  caller-stable UUID (the future operation identity), pool, currency,
  cutoff, review digest, explicit user-reported basis and creation time.
  The basis is a bounded nonblank statement, not an authenticated identity
  or independently verified insurer document.
- `coverage_history_revisions` stores a per-pool generation UUID and an
  optional active receipt pointer. A composite foreign key prevents a pool
  from pointing to another pool's receipt. Generation changes will prevent
  stale and ABA review reuse; the receipt remains available after
  invalidation.

No existing completeness assertion is converted into a reviewed receipt.
An empty revision table therefore means there is no reviewed attestation.
This is an additive, forward-only migration. The migration inspector
recognizes the new head and still recognizes the preceding schema as
outdated and upgradable. The next service change must bind reviews to the
generation, enforce exact retry and user approval, and rotate the generation
on relevant writes. The receipt table has no public write API yet; immutability
is a service contract, not protection against arbitrary SQL writers.

## Fourth step: transactional user-reported attestations

The service now accepts a stable operation UUID, exact currency and cutoff,
review digest, nonblank bounded basis and explicit confirmation. It
recomputes the v2 review under BEGIN IMMEDIATE before inserting a new
receipt. Review v2 includes the current generation and active receipt ID
so legacy history changes cannot silently reuse an old review after an ABA
transition. Pre-v2 review tokens must be regenerated. Exact retry of a
confirmed request returns the immutable receipt without reactivating it.
Conflicting reuse of an operation UUID fails.

A new movement or reversal within the active receipt cutoff atomically
clears the active pointer, rotates the generation and marks the live
history UNKNOWN. Later movements and exact movement retries do not
invalidate that receipt. Invalidation is conservative for the entire
assertion, even when only a portion of its history changed.

Legacy set_history remains callable and retains its status semantics, but
any use clears reviewed provenance and rotates the generation. Legacy
completeness is therefore not a reviewed attestation. A reviewed receipt
is explicitly user-reported; confirmation is a service input, not proof
of the caller's real-world authority. No host mutation is exposed and
existing snapshots still lack reviewed provenance. The next step is to
freeze the receipt into evaluation inputs and distinguish legacy assertions
in financial consumers before exposing a sharing-gated MCP action.

## Pre-push regression checklist

The 0010 migration exposed missed checks in earlier commits. For every
future schema change, check the exact ORM/SQL schema match, migration
inspector branches, installed-wheel SQL resources and metadata counts,
all current-head assertions, and historical fixtures that synthesize old
schemas by dropping newer tables. Drop dependent tables before referenced
tables; retain strict drift rejection. For every Python change run Ruff
format and lint plus relevant tests before push when the environment
permits. Do not report unavailable checks as successful.

## Fifth step: freeze attestation provenance

Both the demonstration workflow and managed reimbursement assembly now
freeze the same typed history provenance per pool in their existing read
transaction. The source is USER_ATTESTED (including the immutable receipt),
LEGACY_UNVERIFIED (a legacy COMPLETE flag without a receipt), or UNATTESTED.
Active receipts must match the exact pool, currency, cutoff and live history
status. Inconsistent active state is rejected. The receipt contains only
user-reported basis, not verified insurer authority.

The optional provenance field is omitted on serialization when absent.
Previously persisted snapshots and audit inputs therefore retain their
original canonical bytes and digests; they are not backfilled from current
state. Newly assembled snapshots explicitly record provenance. Historical
receipts stay frozen even after subsequent ledger changes invalidate the
live attestation.

This step does not change accounting availability or legacy calculator
behavior. The next step is to apply a conservative reviewed-history policy
for newly assembled managed evaluations while preserving replay semantics
for historical inputs. No host write tools or migrations are introduced.

## Sixth step: enforce reviewed completeness in new evaluations

New managed reimbursement inputs with LEGACY_UNVERIFIED provenance can
still expose their recorded balance, but cannot establish availability.
The accounting blocker is COVERAGE_HISTORY_UNVERIFIED. Incomplete or
expired history retains its existing blocker. Explicit authorized supplied
coverage scenarios can still proceed under their existing rules, without
converting the legacy assertion into established coverage. New
demonstration snapshots likewise require reviewed provenance for their
complete-through-business-date flag.

Absence of provenance in an old snapshot keeps historical accounting
semantics and exact replay. Present provenance is validated against the
frozen pool, currency, status and cutoff. No historical result is rewritten.
Synthetic fixtures that require established availability now attest after
posting their intended movements. The regression matrix retains a
legacy-unverified case and exercises old-format accounting and re-review
after invalidation. Direct legacy balance/setter compatibility remains
unchanged; the reviewed requirement applies to newly frozen evaluations.

## Seventh step: schema and migration registry audit

The inspector previously repeated revision membership lists for every
additive migration. A missed membership entry could mark a valid schema
incompatible. The ordered schema-stage registry now determines cumulative
relational definitions and the FTS requirement from one revision level.
The currency seed remains data-only. The inspector still compares the
exact expected table set and required SQL definitions, including FTS
virtual/shadow types for full inspection; relational-only replay retains
its existing FTS exclusion. There is no new schema revision or relaxed
drift check.

The migration matrix builds each supported predecessor using Alembic,
verifies OUTDATED, and upgrades to the current head. Existing installed
wheel and historical data-preservation tests remain in place. Future
schema revisions must extend the registry and migration matrix in addition
to the earlier pre-push checklist.

## Eighth step: domain-service and transactional audit

Reviewed claim updates and period association, policy publication/correction,
settlement correction, document association/replacement and coverage posting.
All service writes use the serialized transaction boundary; document imports
and replacements use compensating file cleanup after an ambiguous commit.
Policy corrections intentionally remain possible after a posting: the
original receipt is preserved and reversals may refer to its historical
ownership, rather than rewriting the ledger. Existing tests exercise these
boundaries, including competing writers, evidence ownership and corrections.

Added regression tests for an attestation operation reused in another pool,
failure after the receipt and generation are flushed, failure after both the
movement and invalidation are flushed, and a competing attestation/backdated
posting. The race must end with no active complete assertion regardless of
which operation wins. A failed transaction must leave both the ledger and
the reviewed state unchanged. No database migration is required.

## Ninth step: evaluation persistence and recovery audit

Reviewed the per-run execution lock, checkpoint bootstrap/observe/drive
boundaries, response acceptance journal, run-owned evidence receipts and
exact replay. Existing regression tests cover interrupted bootstrap, accepted
responses, cancellation, process death, missing checkpoints and corrupt
persisted artifacts. Start operation-key retries previously validated the
stored digest but did not require the schema version and canonical
round-trip checks used by normal evaluation loading. Both paths now use the
same snapshot validator; invalid persisted input during a retry reports
recovery required rather than a caller input error. The retry continues to
return the original run without executing it again. Added tests for wrong
digest, unsupported schema version, noncanonical rehashed payload and an
invalid rehashed payload. This is integrity checking, not authentication
against an adversary who can rewrite the whole workspace.

Final Batch 2 acceptance still requires green CI and the Phase 6E synthetic
reference harness. No host-facing mutations have been introduced.

## Batch 2 acceptance checkpoint

The branch at 051ca48 passed GitHub Actions run 49128977019: Windows
(535 tests), Ubuntu, lint, formatting and installed-wheel/MCP checks.
The cross-pool isolation fixture now uses an individual pool alongside a
shared pool, consistent with the schema's ownership constraints.

The independent 32-case synthetic reference harness is now a CI
installed-package regression gate. It retains the owner's arithmetic and
fact expectations unchanged and compares per-case check coverage and
failures against the committed refined-controlled report. It rejects
missing cases, new failures and changes to domain state, including both
attestation tables. The report remains an artifact even on failure.
Q19 and M11 previously disagreed on reconciled_net when dates conflict:
the known expense subtotal is retained, but the final reconciled total
is unresolved. These existing discrepancies are not silently reclassified
as passing. M10's mechanically accepted incorrect interpretation remains
a separate host-semantic limitation; replay is not semantic certification.
Fresh CI reference results are required before closing this checkpoint.

## Deferred extension: multi-fund coverage

Current uniqueness indexes allow one shared pool per period and one
individual pool per person per period. PolicyMember selects one
versioned entitlement. This is a deliberately narrow managed-accounting
model, not a universal insurance architecture. Additional independent
funds cannot be represented by increasing the primary sum insured or
treating sublimits as separate additive coverage.

Before Phase 6E final acceptance, design a dedicated multi-pool milestone:
stable pool identities within each period, independent versioned
entitlements, many-to-many membership assignments and evidence-backed
benefit funding and priority rules. Preserve per-pool movements,
attestations, historical membership, and frozen evaluation replay.
Distinguish independent funds from overlapping sublimits and conditional
restoration. Never aggregate balances merely because a member can access
multiple funds. Require explicit contractual selection, allocation and
double-counting safeguards; unsupported funding structures remain
unresolved. Introduce a migration and version-aware calculation contract
only after these semantics and acceptance cases are specified. Do not
remove either existing uniqueness index in isolation.

This extension is a separate architecture milestone, not a claim that
Batch 2 already supports multiple independent shared pools. No host
coverage mutation or new schema is introduced by the acceptance gate.

The acceptance gate passed on abb9e7c (CI run 49129889185).
Batch 2 is closed against the existing controlled regression baseline;
the known semantic and reconciliation limitations remain open for final
Phase 6E acceptance.
