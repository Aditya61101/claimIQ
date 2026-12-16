# Batch 3: document and policy intelligence audit

## Scope and entry checkpoint

Batch 2 is closed against the controlled regression baseline at abb9e7c.
Batch 3 reviews raw extraction, structured fact evidence, immutable
document and generation identities, policy manifests, indexing, lexical
and exact-clause retrieval, contextual expansion and historical replay.
Retain the host's responsibility for semantic interpretation. Exact
source reconstruction is not a guarantee of semantic correctness.

## First correction: structured extraction integrity on read and retry

The extraction service originally compared the stored submission digest
on an exact retry but did not reconstruct the persisted facts and evidence
before returning them. Managed evaluation assembly reads through the same
facts_result boundary, so drift in accepted facts, citation fields or
confirmation could be frozen into a new evaluation.

Reconstruct the original structured submission with ordered evidence,
check the contract identity and payload digest, and revalidate anchored
citations against their exact extraction-owned unit and segment. Check
the verification classification against source origin. The exact retry
path uses the same check, including receipt-only retries. The input
contract, schema and digest format are unchanged. The original accepted
facts and completed evaluation snapshots are not rewritten.

Six failure-injection cases cover changed facts, quotes, confirmation,
verification labels, source content and evidence sequence. These checks
are not authentication against a party capable of rewriting the entire
workspace, and do not establish the clinical or contractual meaning of
a matching quote. Full raw-unit integrity, generation and manifest
boundaries, index/query quality, and host-facing evidence handling remain
separate audit steps.

CI is required before accepting this first correction.

## Second correction: raw source integrity and retained versions

The first structured-extraction correction passed CI on 85039aa
(run 49315933905).

Accepted raw units store a canonical payload digest and byte count.
Previously full and targeted content reads reconstructed the unit without
checking either value; exact raw retries compared only the incoming
digest to the stored receipt, and successor versions copied the receipt
even if its source had changed.

Reconstruct the complete unit with the original submission schema before
returning a full or targeted view, acknowledging a retry, finalizing
content or copying retained units. Verify segment order, ownership,
payload length and digest. Targeted views are filtered after verification,
and keep their existing identifiers and pagination behavior. Policy
generation source loading already uses the full-unit read boundary.
Successors may still reprocess from the original managed file without
retaining a damaged unit.

Five failure-injection cases cover changed text, origin, byte count,
segment order and missing segment. Each checks the failed operations
leave the original version unchanged and that a clean successor can
still be opened. No new schema or digest format is introduced.

This is a bounded source-unit check, not a full workspace integrity scan.
Direct evaluation raw locators and historical policy evidence reads use
specialized paths and require separate review. CI remains the acceptance
gate.

## Third correction: evidence source receipts at evaluation boundaries

Raw extraction verification passed on 2e371cc (CI run 49343143866).
Structured evidence acceptance and reconstruction now verify the complete
cited source unit, rather than checking only its quoted segment. Managed
reimbursement raw locators also verify the unit receipt before projecting
a slice or cell. A per-assembly cache avoids repeatedly hashing a unit
when multiple fields refer to it in the same read transaction. Existing
snapshot replay is unchanged. Added regression coverage for a corrupted
unit receipt with otherwise unchanged quoted text and for a raw locator
on a non-structured supporting document. This does not certify the meaning
of an extraction assertion. Unresolved fact projection and policy evidence
reconstruction remain subsequent audit steps.

### Third correction follow-up

CI on fdf87e9 exposed two missed callers of the raw source helper in
receipt admission and historical source verification. The verification
cache is now optional; absence always triggers source verification.
Both receipt paths supply a fresh cache scoped to their own read
transaction. No verification is skipped across transactions. Existing
managed workflow and installed-package tests exercise these paths.

The receipt admission and replay follow-up passed on 30c9205 (CI run
49714825554), including both OS test suites and installed-package checks.

## Fourth correction: derived facts, policy evidence and finalized partitions

Reconstruct structured review issues and line-sum derivation from the
accepted submission before returning facts or an exact retry. Derived
metadata is not part of the original submission digest and must not be
trusted merely because that digest matches.

Policy evidence batches now verify the complete units that own cited
segments, including source labels, before producing search previews,
clause candidates, contextual expansion, full reads or replay. Verification
is grouped by extraction, and only the selected segments are retained in
the evidence batch. The original locator and chunk digest formats are
unchanged. Missing segments and inconsistent ownership fail closed.

Index construction and refinement composition share a finalized partition
check: exact source catalog, generation digest, block and chunk counts,
canonical spans and span count. In particular, replacing a damaged parent
window cannot silently discard the corruption and produce a new finalized
child. Tests inject inconsistent derived metadata, source-unit byte count,
parent generation identity and catalog identity. Existing replay and
index regression cases remain in place.

No schema or financial rule changes are included. The unresolved fact
projection semantics still require separate review. FTS ranking and
manifest boundaries require further audit; a valid partition is not a
semantic review of coverage or an authenticated document signature.

### Fourth correction follow-up

CI on 8b50834 passed formatting and the installed-package checks, but
both OS test suites reported the same two failed fixtures (551 passed).
The fault-injection ORM updates automatically advanced updated_at on
finalized generations, conflicting with their closed_at lifecycle check.
The fixtures now use targeted SQL updates to corrupt only the intended
digest, retaining valid lifecycle timestamps and every database constraint.
The original rejection assertions and production validation are unchanged.

## Fifth correction: unresolved facts and manifest inventory

The corrected fault-injection fixtures passed on f39a3fb (CI run
49719032003). Both operating systems and the installed reference gate
are green.

Managed assembly previously retained populated fields even when the
accepted structured submission explicitly marked them unresolved. Skip
such identity and date observations, exclude unresolved dates from
period discovery and unresolved currencies from currency inference.
A populated unresolved invoice identity, financial amount, line or
adjustment, or line coverage/basis now withholds that invoice's financial
projection with BILL_FACT_UNRESOLVED. Other known invoices can contribute
a subtotal but not a final reconciled total. Raw source and structured
assertions are retained in the frozen document inventory; no accepted
extraction is modified. This conservative rule does not infer alternative
amounts or automatically resolve ambiguous facts. Existing frozen inputs
are not rewritten; only new assemblies emit the new issue.

Direct manifest reads now also compare entries against the exact published
pin inventory. A correctly rehashed but incomplete manifest cannot be
returned as valid. No locator digest or manifest format changes are made.
Regression tests cover populated unresolved amounts, coverage, invoice
identity and patient name, and a rehashed missing pin.

## Sixth correction: ranked projections and contextual clause candidates

CI on 33d6613 (run 49723460808) passed both OS suites, installed-package
checks and the controlled reference gate.

Use the same projection builder for index construction and for validating
ranked candidates before returning evidence. A returned FTS row whose body,
source labels or host terms no longer agree with canonical evidence fails
closed. This bounded candidate check does not certify that the index has
no missing matches, nor that corpus-wide ranking is unaffected by unrelated
corruption. The separate verify/rebuild operation remains necessary.

Exact clause lookup now uses inherited chunk headings when a printed
clause has no explicit section path, consistent with the returned heading
metadata. Context expansion verifies all bounded reference candidates,
including ambiguous candidates and targets deferred by the output limit.
Neither semantic interpretation nor a broader completeness guarantee is
inferred from matching labels.

Regression cases cover false FTS matches, inherited section lookup and
corrupt deferred reference targets. Existing locator formats and financial
contracts are unchanged. Final CI and reference acceptance remain pending.

## Batch 3 acceptance checkpoint

Implementation accepted at 84a0989, GitHub Actions run 49725322290.
Both Windows and Ubuntu reported 562 passing tests. Ruff lint and format,
installed wheel and MCP smoke tests, and the independent 32-case
controlled reference regression gate all passed. The reference report
was uploaded as artifact 16966266382. The gate checks per-case check
coverage, new failures and unchanged domain state against the existing
Batch 2 baseline. The observed discrepancies remain Q19 and M11
(reconciled_net); 30 cases passed their complete reference checks.
Neither owner expectations nor the regression baseline were modified.

All nine implementation audit areas and the final regression checkpoint
are closed for Batch 3. Existing schema and accepted digest formats
remain unchanged. This acceptance does not certify host semantic
interpretation (including the known M10 counterfactual), full-corpus
retrieval completeness, or independent cryptographic authenticity
against coordinated workspace modification. FTS verification/rebuild
remains a separate operational check. The Q19/M11 discrepancies and
multi-pool extension remain open for Phase 6E final acceptance.

Local execution was unavailable during these corrections; the recorded
CI run is the runtime acceptance evidence. The subsequent documentation
closure changes no production code or test expectations. Batch 4 security
and engineering quality work is not started by this checkpoint.
