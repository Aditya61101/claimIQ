# Batch 5: MCP experience and Skill V1

## Entry and scope

Batch 4 implementation closed on 3c34e65 (CI run 49973613802,
success). Its production dependency/security blocker is still open.
This batch improves host interaction, schema discovery, response
binding, diagnostics, recovery and the source Skill V1. It does not
change financial semantics, the database schema, calculator and workflow
versions, or accepted snapshot/task/result/audit formats.

## Compact host contracts

The MCP catalogue still has 48 tools. Existing names, request forms,
read sections and original fully bound submissions are supported.

- The new reimbursement_start_schema describes the actual outer
  reimbursement field rather than the normalized internal request.
  decision_schema exposes only the active task's semantic data,
  without the original submission and wrapper roots. The separate
  follow_up_schema provides the advanced policy retrieval
  actions only when needed. Discriminators are required even where an
  individual model has a default. Schema pages are bounded, with
  complete definition roots and explicit next offsets.
- decision_task preserves current evidence, targets, questions, task
  identity and scopes, omitting fields used solely for durable
  binding. Policy tasks return default_accounting_id; it is an
  identifier for the default frozen observation, not an affirmative
  coverage finding. For an explicit cutoff, still use the accounting
  preview and returned selection/observation ID.
- The optional guard task_id rejects stale paged reads. Status and
  projection are constructed from one coherent journal read and
  verified replay instead of independently loading and replaying the
  same pending task. The guard is not authorization for a different
  task or a way to bypass evidence admission.
- submit_task_response accepts exactly one of the original demo
  response, fully bound reimbursement_response or compact_response.
  The compact binder uses the addressed task occurrence under the
  existing execution lock. It derives immutable identity, workflow,
  kind, sequence, interrupt and digests from that occurrence; server
  fields in semantic data are rejected rather than silently replaced.
  It never confers user confirmation. The full expanded Submission
  enters the same strict typed, semantic, accounting, locator,
  financial-structure and checkpoint validation path. The expanded
  envelope retains its 128 KiB budget.
- Optional validate_only verifies the candidate answer without
  recording acceptance, writing retrieval receipts, changing
  evaluation status or invoking workflow progress. It returns
  validated_no_changes, not a completion receipt. An identical
  previously accepted answer can be checked without resuming it.
  A corrupt checkpoint reports recovery required without recording
  the diagnostic status during preflight; actual submit/resume
  retains normal recovery behavior. Preflight is advisory, acquires
  the normal execution guard, can perform bounded reads, and does not
  reserve evidence or a task. The applying submission revalidates.
- Rejected compact answers report semantic field paths under
  compact_response.data or the appropriate compact field. Wrong
  task/run IDs, invalid user authority, incompatible scope/locator,
  altered retries and stale pages cannot silently advance the run.
  Preserve exact accepted replies across transport interruptions.

Canonical durable responses from full and compact inputs have the
same accepted digest for an identical semantic answer on an addressed
task. No historical journal or database migration is needed. Hosts
must obtain actual user confirmation; the server can validate the
declared confirmation flag and task kind but cannot authenticate a
human's response.

## Skill V1

The source skill at skills/claimiq/SKILL.md has version 1.0.0
(independent of Python package 0.1.0). It retains progressive
disclosure references covering authorized workspace setup, domain
management, document extraction, policy preparation and retrieval,
claim reconciliation, financial interpretation, and lifecycle/recovery.
It now prefers compact response contracts, exact task guards, schema
reuse for the same task type/version during a session, next-step-driven
progress, scoped questions, optional preflight and selective evidence
reads. Worked synthetic QUICK, MANAGED and document/policy paths are
included. Legacy contract instructions remain for older servers.

The source archive includes the entire skill directory and its
references; the wheel remains the runtime, not a host skill installer.
Phase 9 distributable host integration remains separate. The
skill instructs host agents not to use actual patient data or arbitrary
untrusted inputs on this build because the unresolved orjson advisories
remain a release blocker.

## Controlled protocol traffic comparison

Run the benchmark against the installed package, from outside the
repository, with the development/test fixtures available:

```
<installed-python> <source>/tests/fixtures/phase6e/measure_host_contract.py --samples 3
```

Each observation uses a fresh designated synthetic workspace, 300
expense lines, a scenario user task and a policy reasoning task with
the same proposals and final conditional INR 35.00 outcome (3500
minor units). The legacy and compact forms run against the same new
engine; both use limit 100 and byte-bounded schema pages. Cold reads
the start and both task schemas; warm assumes those schemas are already
known. Initialization and discovery are excluded. Preflight is
optional and is not included. These are measured request and response
JSON-RPC bytes (including the text/structured response mirror, excluding
line delimiters) and call counts, not tokenizer output or a live host
model's token usage.

| Workload | Legacy calls | Compact calls | Legacy wire bytes | Compact wire bytes |
| --- | ---: | ---: | ---: | ---: |
| Cold contract reads | 11 | 9 | 270,296 | 204,491 |
| Warm known contracts | 7 | 6 | 111,067 | 107,321 |

Three samples per path yielded 24.3% less total cold wire traffic and
3.4% less warm traffic. Cold schema wire traffic alone was 159,223
versus 97,166 bytes (39.0% reduction; four vs three calls). Warm
traffic remains dominated by the identical typed start inputs and
the evidence projection. The eliminated default-accounting read is one
round trip in both modes. The regression suite verifies one journal
load and replay per pending projection. This benchmark evaluates
controlled transport workload, not semantic reasoning or agent
retry rates. Local elapsed times were collected under concurrent test
load and are not claimed as a production latency result.

## Verification and remaining acceptance

The new compact contract tests exercise schema assembly and required
discriminators, cache isolation, three task families, compact/full
canonical retry equivalence, exact task guards, invalid evidence and
user authority, preflight success/failure without accepted response or
retrieval receipt mutations, corrupt-checkpoint diagnostics,
interruption after response acceptance, managed signed-locator replay,
invalid manifest selection and expanded payload budgets. A regression
checks the single load-and-replay read path. Installed MANAGED
reimbursement smoke uses compact preflight and submission with an
explicit frozen accounting selection. The legacy QUICK 300-line
installed smoke remains unchanged.

The local full regression run passed 601 tests with seven SQLite
WAL-fix-dependent skips. The final nine-case compact regression suite
passed, including three tests added after the full run was collected
(604 passing across the two inventories, seven skipped). Ruff lint,
format and Git whitespace checks passed. The lock remains unchanged;
wheel and source builds, installed dependency compatibility, and all
five isolated installed-wheel smoke programs passed. The installed
reimbursement discovery catalogue was 129,534 structured bytes, below
the existing 134,891-byte ceiling. The 32-case installed synthetic
reference comparison reported no regressions and unchanged domain
state; Q19 and M11 retain the earlier reconciled-net discrepancies
(30/32 on that dimension, 32/32 on other measured dimensions).
Cross-platform CI passed for the closing implementation checkpoint (c42d8fa, run 49977232430).

Manual Tests A–F with a fresh host agent using Skill V1, final
release/production security readiness and the separate multi-pool
coverage architecture milestone have not been completed. The
four unresolved orjson advisories recorded in the Batch 4 audit
remain unsuppressed. CI success is not security acceptance, and
scripted/benchmark answers are not live agent interpretation evidence.
