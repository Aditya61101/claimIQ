# Batch 4: security and engineering quality audit

## Entry checkpoint

Batch 3 closed on 7d1a159 (CI run 49839847437). This batch covers
security, privacy, filesystem safety, resource limits, performance,
concurrency, scalability, maintainability and packaging. Financial
semantics, accepted digests and the database schema are not expanded.

## First correction: workspace-owned file boundaries

The MCP synthetic workspace already checks the main directories and
SQLite/log paths, but direct application and service use did not
consistently enforce equivalent checks. Workspace initialization now
rejects redirected non-document directories before creating directories.
Managed leaf lookup rejects non-regular, reparse-point and multiply
linked files; verification checks file identity before reading and
bounds the hash read by the expected revision size. Verify that the
opened file and current path still match before accepting its digest.

SQLite preflights the database and sidecars at initialization, new
connection creation and service transaction entry. Read-only migration
inspection checks the same paths. Log startup and rollover check all
rotation destinations. Evaluation locks check their directory and leaf
and validate the acquired handle; checkpoint opens check their sidecars.

These are defensive preflight and identity checks, not a sandbox
against an adversary with concurrent write access to the workspace.
The operating system's ownership, permissions and trusted local
execution boundary remain prerequisites. Direct caller-selected source
paths still support symlinked parent directories as documented.
Regression fixtures cover hard-linked managed files, database sidecars,
log destinations and evaluation locks, redirected temporary directories,
and replacement by identical bytes during verification.

CI is pending. Resource budgets, MCP input handling, concurrency and
performance, maintainability and packaging remain separate checkpoints.

## Second correction: bounded tool arguments and extraction admission

The filesystem correction passed on f727886 (CI run 49846358256).
All MCP tools now have an encoded argument ceiling, with the existing
per-tool limits unchanged and a 2 MiB default for legacy tools. Bound
JSON nesting and scalar sizes before encoding, then enforce the actual
encoded byte count while encoding. Preserve compact/ASCII wire behavior
and reimbursement-specific budget diagnostics. Reject non-finite numbers,
invalid Unicode and unsupported values without exposing caller content.
Output serialization failures are translated into safe public errors.

Managed parsing admits at most two concurrent local worker processes per
application process, including source snapshots. A busy result contains
no accepted units and is retryable. Reject redirected temporary storage
before snapshot creation. The worker checks its serialized output budget
before publishing; the parent retains its existing output validation.
OCR stderr is discarded, and invalid Unicode or oversized OCR text is
rejected rather than propagated as private diagnostic content.

The process limit is local to one Python process, not a machine-wide
scheduler. These changes do not impose an OS memory sandbox, do not cap
an already-buffered transport frame, and do not cap native subprocess
output while it is being captured. Those limitations remain open. Tests
cover byte boundaries, nesting, invalid scalars, worker saturation,
oversized worker results and OCR output rejection. The formatting-only
follow-up d9510b5 passed CI run 49871694071 on both platforms and the
installed-wheel checks.

## Third correction: connection contention and repeated schema validation

SQLite lock waits were already bounded and translated to a retryable
database-busy result. SQLAlchemy pool checkout previously had a separate
30-second default wait and reported exhaustion as a generic persistence
error. Checkout now waits at most five seconds and pool exhaustion uses
the same safe, retryable database-busy code. The checkout and SQLite lock
timeouts are separate; this is not a five-second end-to-end deadline.
Regression tests exercise an actually saturated pool, safe diagnostics
and successful subsequent checkout.

Schema validation still checks the actual SQLite revision, table/index
definitions and applicable FTS classes inside every service transaction.
Only immutable installed-package expectations (revision history and
expected schema statements) are reused. A process restart is required
after replacing the installed migration package; no workspace schema
state or validation result is cached. Both full and relational-only
validation reject live index drift after warming these caches.

In a local synthetic microbenchmark of 200 empty service transactions
per mode, using the same Python environment and locked dependencies,
median full validation went from 2.563 ms to 0.754 ms; relational-only
validation went from 2.444 ms to 0.642 ms. This isolates transaction and
schema-validation overhead, not end-to-end evaluation performance.
Query-level scaling and dependency/packaging checks remain open.

Local validation: locked dependencies, Ruff lint and formatting, 114
focused tests and the full suite (581 passed, seven skipped because the
local SQLite runtime lacks the WAL-reset fix). The cross-platform and
installed-package CI run 49969878191 passed on bba6d35.

## Final engineering checkpoint: native resources, transport and scaling

- Managed workers and OCR use one shared bounded subprocess runner. It
  concurrently supplies stdin and drains stdout, checks output before
  appending bytes, discards stderr, and terminates/reaps the direct child
  on exhaustion or timeout. The existing per-unit, worker-result and
  timeout budgets are unchanged.
- The two-worker process-local semaphore remains in place. Two stable,
  identity-checked file locks under the workspace temp directory also
  coordinate cooperating application processes sharing that workspace.
  Lock saturation remains retryable and publishes no accepted units.
  The shared helper now also acquires evaluation locks.
- The CLI limits incoming newline-delimited stdio frames to 16 MiB,
  including the line terminator, before decoding UTF-8 or passing
  anything to the MCP SDK's JSON parser. Oversize or invalid-UTF-8
  frames terminate the connection without echoing the input. The SDK
  still owns protocol handling and stdout diversion; the CLI gives it
  a private input stream and diverts ordinary stdin. Direct/in-process
  callers still have the existing tool argument budgets. A 16 MiB
  default encoded result ceiling now covers legacy tools, and existing
  smaller per-tool output limits and serialization formats are retained.
- Legacy managed snapshots stream ledger rows in batches and bucket each
  movement at its first applicable business date, then use exact Python
  integer prefix sums. This removes repeated full-ledger scans and
  application-side materialization proportional to movement count. The
  money range check remains per requested date; no SQLite SUM or float
  conversion is used.
- Managed reimbursement assembly limits published versions at SQL
  selection to 65 (64 allowed plus a sentinel). Currency-mismatched
  manifest selections use an existence lookup. Published manifest
  resolution validates the stored digest and exact pin inventory once
  and passes the verified digest to assembly. No workspace validation
  result, policy evidence or accepted digest is cached across operations.

The native runner manages direct children, not arbitrary descendant
process trees or native memory consumption. File locks coordinate
cooperating processes in a single workspace, not every workspace on a
machine; OS-level resource isolation, trusted executables and private
workspace permissions remain prerequisites. The input cap limits raw
frame bytes, not total memory or CPU amplification; the result cap
limits the logical encoded result, not all copies made by the SDK for
its compatibility text mirror. These are documented local/synthetic
execution boundaries, not production multi-tenant security controls.

### Scaling measurements

Run `uv run --locked python tests/fixtures/phase6e/measure_ledger_scaling.py`
to repeat the synthetic 20,000-movement, two-pool, 64-date comparison.
On CPython 3.13.5 and SQLite 3.46.1, five warm samples in the same
workspace gave 101.94 ms previous median versus 55.85 ms streamed
median. Tracemalloc peak was 8.09 MiB versus 0.17 MiB. Both methods
returned exactly equal totals. These are Python allocation/transaction
microbenchmarks, not process RSS or full reimbursement latency.

### Dependency and packaging review

The direct imports of pdfminer-six and pydantic-core are now explicit
requirements. The lockfile was regenerated without changing any locked
dependency versions. Source packaging includes the existing audit
documents rather than stale deleted filenames; the README's broken
documentation links were replaced with existing evidence. The built
wheel contains the migration SQL, currency reference data and new
runtime modules, but excludes legacy backend, test and skill trees.
The source archive contains all current audit markdown. Locked sync and
`uv pip check` passed.

On 2026-12-17, `uv audit --locked --no-dev --python-version 3.13
--python-platform linux` and the corresponding Windows audit each
reported four advisories for the transitive orjson 3.13.0 package:
PYSEC-2026-4403 (CVE-2026-111182),
PYSEC-2026-4404 (CVE-2026-111186),
PYSEC-2026-4405 (CVE-2026-111189), and
PYSEC-2026-4406 (CVE-2026-120506). The complete Linux audit
including dev dependencies reported the same four. No fixed versions
were reported. LangGraph SDK requires orjson >=3.11.5, which lies
within the affected range for CVE-2026-120506; a blind downgrade is
not a compatible mitigation. ClaimIQ does not directly import orjson;
installed LangGraph SDK/LangSmith do. Local graph execution disables
LangSmith tracing and MCP middleware is disabled, but these facts do
not establish the dependency is unreachable or safe.

**Release blocker:** keep synthetic-only operation, do not process real
patient documents or untrusted production inputs, and re-audit before
release. Use `uv audit --locked` once an upstream fix or a validated
compatible replacement is available. Do not suppress the findings or
mark the production security gate passed. The Batch 4 implementation
work can be closed after CI; dependency/security acceptance remains
open and is a required final-release gate.

### Verification

Local focused regression tests passed. The five isolated installed
wheel smoke programs passed, and the 32-case synthetic reference
comparison reported zero new regressions with unchanged domain state.
The existing Q19 and M11 reconciliation differences remained visible
(30/32 reconciled-net checks); this is not a claim of full acceptance.
The full local pytest run passed 594 tests with seven WAL-fix-dependent
skips. A final additional currency-mismatch regression passed in the
four-test scaling suite, bringing the validated test inventory to
595 passing and seven skipped. Ruff lint and formatting passed; the
final wheel's runtime files match the isolated smoke-tested wheel.
Cross-platform and installed-package CI passed on commit 3c34e65
(run 49973613802), closing the Batch 4 implementation checkpoint. The
upstream dependency-security release blocker remains open.
