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
