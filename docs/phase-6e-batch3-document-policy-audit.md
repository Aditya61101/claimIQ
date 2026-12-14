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
