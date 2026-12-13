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
