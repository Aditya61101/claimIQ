# Phase 6E · Batch 6 acceptance findings

## Decision: acceptance remains open

This document records the original Batch 6 baseline; subsequent engineering
measurements and corrections are in
[Batch 6 closing engineering refinement](phase-6e-batch6-correctness-performance.md).
The actual fresh host acceptance remains a separate gate.

This checkpoint provides measured engineering evidence and an executable
[manual host handoff](phase-6e-batch6-manual-handoff.md). It is **not** a
completed Phase 6E or a production release. The preceding Batch 5 checkpoint
(`c42d8fa5227bf880d2665a3555d40c3e4d41bb9a`) passed cross-platform
[CI](https://github.com/Aditya61101/claimIQ/actions/runs/49977232430).
No application runtime code, schema, package requirements, or lockfile
changes are introduced by this checkpoint.

| Acceptance gate | Observed disposition |
| --- | --- |
| Genuine fresh Codex A–F (F includes a separate continuation) | NOT RUN; requires an actual host and owner approvals, without answer leakage. |
| >=90% rule applicability/order and >=85% required evidence on answerable cases | NOT SCORED for the actual host. |
| Zero cross-scope/false replay/silent unsupported rule/unconditional amount with blocker | NOT SCORED for actual host; controlled reference checks are not a substitute. |
| 300-line managed benchmark, <=2 reasoning tasks and <=8 evaluation calls through summary | PASS for controlled workload: all 33 complete, 1 reasoning task, 5 calls. |
| <=32 KiB structured pending/summary pages | PASS in benchmark; largest pending page 20,172 bytes, summary 1,389, accounting 1,602, allocation 31,353. |
| <=1,000 ms local tool p95 | FAIL: start, submission and proof-miss summary exceed the target. |
| 1,000-expense pure calculator | PASS: 1,000 allocations, verified financial replay; not an end-to-end MCP capacity claim. |
| Release dependency security | BLOCKED: four unsuppressed orjson advisories with no fixed release in the fresh audit. |
| Multi-pool architecture | Deferred and unchanged. |

## Controlled installed MCP performance

Run against the installed package, not an editable checkout:

```text
<installed-python> <source>/tests/fixtures/phase6e/performance.py --output <report.json> --capacity 325 350 800 1000
```

The benchmark exercises deterministic, pre-authored policy responses
through actual stdio on CPython 3.13.5 / SQLite 3.46.1. It uses four
documents (within the at-most-eight target), two exact policy scopes,
1,600 indexed chunks, 300 lines, 3 cold and 30 warm observations. Its
MANAGED input uses the full legacy binding with exact accounting selection;
Batch 5 separately measured compact binding traffic. No live LLM, model
token counts, document ingestion or user wait are included. The five calls
are start, pending, explicit accounting preview, submit, first summary.
Subsequent summary/proof-hit and allocation reads are profiled separately.
The discovery catalogue was 48 tools, 129,534 structured/129,568 wire bytes.
Domain state remained unchanged across evaluations. No arbitrary caches
or weakened replay verification were introduced.

| Actual local call | Cold p95 (ms) | Warm p95 (ms) | Gate |
| --- | ---: | ---: | --- |
| start_evaluation | 1,556.39 | 1,428.97 | FAIL |
| get_pending_task | 157.88 | 193.59 | PASS |
| Accounting preview | 378.98 | 373.39 | PASS |
| submit_task_response | 2,513.91 | 3,109.96 | FAIL |
| First result summary (proof miss) | 1,304.65 | 1,539.17 | FAIL |
| Repeated summary (proof hit) | 371.78 | 472.36 | PASS |
| Allocation page | 346.64 | 257.25 | PASS |
| Sum of five core calls, not an individual call | 5,910.86 | 6,203.86 | Diagnostic |

Core-call median sums were 5,647.14 ms cold and 5,987.78 ms warm.
The largest successful 300-line final audit was 3,601,945 bytes; initial
snapshot 798,131 bytes. Individual measurements and the complete
summary statistics (including profiling breakdowns) are in
[observed/batch6-performance-summary.json](../tests/fixtures/phase6e/observed/batch6-performance-summary.json).
The full benchmark emits raw server profiles on reproduction.

The warm profiling identifies graph preparation, assembly/evidence
preparation and journal loading during start; graph preparation and final
audit during submit; and stored-audit verification on first result
(stored-audit verification p95 1,369.67 ms across misses and hits).
These are optimization targets, not reasons to omit integrity work.
Re-measure after optimizing, retaining corruption rejection, durable
retry/replay, exact evidence, bounded payloads and domain isolation.

### End-to-end capacity is not calculator capacity

The separate managed probe retained the same policy/evidence workload
and increased the number of expenses. Results are not universal limits:
different evidence, scopes and rule plans can change artifact size.

| Expense count | Actual managed MCP outcome |
| ---: | --- |
| 300 | 33/33 complete |
| 325 | Completed; audit 3,912,475 bytes, snapshot 871,134 bytes |
| 350 | FAILED with explicit `final_audit` budget diagnostic (4 MiB) |
| 800 | Rejected at start: frozen snapshot exceeds 2 MiB |
| 1000 | Rejected at start: frozen snapshot exceeds 2 MiB |

The installed standalone calculator diagnostic
(`tests/fixtures/phase6e/calculator_capacity.py`) did complete 1,000
expense lines under one global cap: 1,000 allocation rows, 689,921
minor units, and verified financial replay. Do not promise 1,000
end-to-end managed expenses based on that supported calculator input limit. No budget was increased
to force a successful run.

## Dependencies

The fresh locked no-dev audit was run for Python 3.13 on Linux and
Windows. Each resolved 76 packages and returned the same four
`orjson==3.13.0` findings: PYSEC-2026-4403, PYSEC-2026-4404,
PYSEC-2026-4405, PYSEC-2026-4406. The audit reported no fix versions.
See the [Batch 4 security audit](phase-6e-batch4-security-engineering-audit.md)
for the inherited dependency boundary. Do not suppress these findings
as a means of closing the phase. Use only trusted, fictional inputs;
no actual patient documents or untrusted material until the security
gate is resolved. CI green is not release security acceptance.

## Outstanding semantic and verification work

The earlier installed controlled reference baseline reached 32/32 on
measured dimensions except reconciled net (30/32). Q19 and M11 have
UNDETERMINED results with FACT_CONFLICT, null claim-wide totals, and
supported subtotals 46,800 and 159,500 minor units respectively. The
reconciled-net discrepancies remain open, not accepted as equivalent
values. Actual host interpretation of retired or transitioned caps,
including the earlier M10 concern, remains unverified by fresh chats.

The handoff preserves the owner-only clarification and adjudication
files outside the host case projects. B and D obtain factual history
from a source-bound, owner-controlled setup with separate posting
and review-digest approval. E must not invent a utilization date or
attest missing history. F must resume the same evaluation in a new
conversation, not replay a copied answer or create a second run.
The owner helper has automated checks; these are not live host semantic
acceptance. Run manual A–F, score against the original gates, remediate
failures, re-run performance and reference checks, and independently
resolve security before claiming completion.

## Verification at this checkpoint

The local full regression run passed 607 tests with seven
SQLite-WAL-fix-dependent skips. The subsequent final owner-handoff suite
passed all three cases again after adding the pause and no-invented-date
prompt assertions. Ruff lint/format, locked dependency resolution, wheel
and sdist builds, and installed dependency compatibility passed. All
172 files under the wheel's `claimiq/` runtime payload are byte-identical
to Batch 5. The source archive contains Skill V1 and the owner handoff.
All five installed-wheel smoke programs passed. A fresh installed
32-case synthetic reference run with regression checking found no new
regressions and unchanged domain state: 32/32 on thirteen measured
dimensions and 30/32 on reconciled net (Q19 and M11). Cross-platform CI
is required for this checkpoint.
