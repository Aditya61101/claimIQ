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
