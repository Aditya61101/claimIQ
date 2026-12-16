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
oversized worker results and OCR output rejection. CI remains pending.
