# Phase 6E · Batch 6 closing engineering refinement

This is the engineering follow-up to
[the original Batch 6 acceptance measurements](phase-6e-batch6-final-acceptance.md).
The preceding checkpoint, `cc4ec53017e86ff30528e880d97e3cdfd9fbf54b`,
passed [cross-platform CI](https://github.com/Aditya61101/claimIQ/actions/runs/49980230598).
This checkpoint does not represent actual Codex acceptance, production
security approval, or an expanded supported capacity.

## Correctness: independent expense ledger and eligibility

The independent oracle for Q19 and M11 expects an established reconciled
economic net of 46,800 and 159,500 INR minor units, respectively.
Previously the generated episode admission/discharge FACT_CONFLICT issue
also suppressed a fully reconciled bill total, even when invoice identity,
itemization, amounts and allocation were supportable. The independent
expense subtotal was correct. The contractual trigger and available
reimbursement were not established.

The new immutable snapshot calculator profile 3 corrects only that
economic completeness gate. Both dates remain unresolved, their material
FACT_CONFLICT issues remain in the plan, and no unconditional reimbursement
is permitted. A conflicting patient or hospital identity, inconsistent stay
order, invoice ambiguity, missing/negative amounts, unresolved adjustments
and other existing ledger blockers retain their previous behavior. The
expected reference files are unchanged. Existing profile 1 and 2 snapshots,
operation-key retries, checkpoint continuations and audits retain their
original semantics; the stored workflow, financial/rounding, result and
database schema versions are unchanged. See the
[versioning contract](phase-6e-refinement-versioning.md).

## Optimization without weakening integrity

- During frozen claim assembly, index accepted structured fields and anchors
  once per document instead of repeatedly serializing that document.
  During evidence validation, index exact facts and anchor records once
  per revision. Ownership, complete anchor equality, field paths, values
  and raw binding checks remain mandatory.
- Skip monetary-token decoding for tokens not wholly contained in the
  exact cited quote. The original full-segment tokenization, sign,
  currency, formatting and precision validation remains unchanged.
  Reuse at most 128 ORM source rows within a read transaction; do not
  retain raw rows across transactions. Full accepted source-unit
  verification remains in place.
- Reconcile once for each exact immutable projection input, observation
  and reconciliation decision set, with the frozen calculator profile
  included in the key. Operation-local replay reuse requires the exact freshly checked
  frozen snapshot, receipt digests, consumed journal prefix and count.
  The unconsumed task and its accepted response are verified separately. It never bypasses
  checkpoint identity, interrupt/continuation, consumption, response,
  scope, request or final marker verification.
- Within one locked drive, compare the complete raw stored snapshot and
  receipt JSON text read from SQLite, alongside the exact identities,
  versions and checksums. Only exact previously verified bytes from that
  same operation reuse typed objects. On any changed byte or metadata,
  reparse, verify canonical digests, validate source bindings and recheck
  limits. The receipt proof retains only the current bounded run's
  receipts; it is never a persistent or cross-session cache. Start
  retries, independent result reads and fresh processes reverify afresh.
- Compile and validate each immutable financial plan once, execute it
  twice to independently replay/verify the trace, then derive the result
  from those exact verified artifacts rather than recompiling and
  revalidating the same plan and calculations repeatedly. The separate public result verification API still
  recompiles/replays. Persist the exact serialized audit that matches
  the verified terminal graph marker. On a first result read, replay
  the durable journal and independently compute the full typed audit,
  then require exact canonical SHA-256 equality to the freshly hashed
  stored audit. A rehashed type change (such as true vs 1) is rejected.
  Repeated reads use the existing bounded 16-entry fingerprint cache
  only after verifying the persisted artifacts.
- Canonical UTF-8 serialization and SHA-256 format are unchanged.
  Byte counts and hashes share one encoding where applicable. Initial
  snapshot, receipt, final audit and public page limits are unchanged.
  No dependencies, schema migrations, reduced proof replay, capacity
  expansion or new exposed tools are introduced.

## Verification

The final local regression suite completed with **630 passed, 7 skipped**
and zero failures with SQLAlchemy warnings promoted to errors. All seven
skips require a SQLite runtime with the WAL-reset fix (local runtime:
3.46.1); they are not counted as passes. All five installed-wheel/MCP
smoke checks passed. Ruff lint and formatting, offline lock consistency,
installed dependency consistency and diff whitespace checks passed.
Cross-platform CI is required on the new checkpoint before manual tests.

### Controlled installed reference cases

Run the unchanged independent reference cases against the installed wheel:

```text
<installed-python> <source>/tests/fixtures/phase6e/verify.py --output <report.json> --check-regressions --require-all
```

All 32 cases passed all 14 checked dimensions (448/448 individual checks);
there were zero regression or acceptance failures, and the domain state
remained unchanged. Q19 now reports reconciled net 46,800 minor units
and M11 reports 159,500 minor units. Both remain UNDETERMINED with null
unconditional reimbursement and FACT_CONFLICT. The CI reference job now
requires all dimensions, instead of accepting only non-regression against
the historical baseline. See the
[observed reference summary](../tests/fixtures/phase6e/observed/batch6-correctness-reference-summary.json).

### Installed MCP performance

Reproduced on CPython 3.13.5 / SQLite 3.46.1 using the same managed 300-line,
four-document, two-scope, 1,600-chunk benchmark as the original Batch 6.
Three cold and 30 warm observations, actual stdio, deterministic policy
responses; no LLM or ingestion time included.

| Tool / diagnostic | Original warm p95 (ms) | New cold p95 (ms) | New warm p95 (ms) |
| --- | ---: | ---: | ---: |
| Start | 1,428.97 | 736.59 | 714.00 |
| Pending task | 193.59 | 95.41 | 359.71 |
| Accounting preview | 373.39 | 149.83 | 366.28 |
| Submission | 3,109.96 | 834.02 | 918.17 |
| First result summary (independent verification) | 1,539.17 | 804.91 | 871.37 |
| Repeated summary (proof hit) | 472.36 | 192.41 | 538.35 |
| Allocation pages | 257.25 | 368.42 | 470.99 |
| Sum of five core calls (diagnostic) | 6,203.86 | 2,503.68 | 2,582.15 |

**PASS:** all measured individual tool p95s in both cohorts are below
1,000 ms. Some secondary read timings increased; they remain under the
target. All 33 runs completed, each with one reasoning task and five
evaluation calls through first summary. Largest structured pending page
20,170 bytes; allocation page 31,368 bytes; snapshot 798,131 bytes;
audit 3,601,945 bytes. The domain was unchanged. No timing samples were
excluded. See the
[observed performance summary](../tests/fixtures/phase6e/observed/batch6-correctness-performance-summary.json)
for per-run measurements and profiling statistics.

| Expense lines | Observed end-to-end capacity |
| ---: | --- |
| 300 | 33/33 completed |
| 325 | Completed; 3,912,475-byte audit |
| 350 | Explicit final audit budget failure (4 MiB) |
| 800, 1000 | Explicit initial snapshot budget rejection (2 MiB) |

These are workload-specific probes, not blanket capacity promises. The
separate installed pure calculator verified 1,000 expenses and 1,000
allocation rows under one global cap of 689,921 minor units.

### Remaining acceptance gates

Actual fresh Codex host cases A–F, including a separate continuation for
F, remain unrun. The owner-controlled
[manual handoff](phase-6e-batch6-manual-handoff.md) remains authoritative.
Do not expose controlled reference answers or owner-only scoring files
to the host during acceptance. Controlled reference and performance
passes do not establish the behavior of a live model.

The locked dependency graph is unchanged. Fresh Python 3.13 Linux and
Windows no-dev audits each covered 76 packages and reported four
unsuppressed orjson 3.13.0 advisories (PYSEC-2026-4403 through 4406),
with no fixed versions. They block production security acceptance;
use only trusted fictional inputs until fixed versions are available.
The deferred multi-pool architecture is unchanged.
