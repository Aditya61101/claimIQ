# Phase 6E · Live Codex acceptance handoff

This is an operator-driven synthetic test, not another scripted reference
comparison. The owner, not the reasoning agent, controls the test inputs,
approvals and scoring. Use only the supplied fictional attachments. Never
substitute actual health records. The present build is not production-approved.

## 1. Create an isolated installed environment (Windows PowerShell)

From the ClaimIQ checkout, on the refinement branch:

```powershell
git fetch origin
git switch fix/claimiq-phase6e-refinement
git pull --ff-only
$repo = (Get-Location).Path
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$manual = Join-Path $HOME "claimiq-phase6e-$stamp"
$env:UV_PROJECT_ENVIRONMENT = Join-Path $HOME "claimiq-phase6e-venv-$stamp"
uv python install 3.13
uv sync --locked --no-editable --python 3.13
$python = Join-Path $env:UV_PROJECT_ENVIRONMENT 'Scripts\python.exe'
& $python -I -c "import claimiq, sqlite3; print(claimiq.__file__); print(sqlite3.sqlite_version)"
& $python "$repo\tests\fixtures\phase6e\manual\handoff.py" --output "$manual"
codex mcp add claimiq-phase6e --env "CLAIMIQ_DATA_DIR=$manual\workspace" --env 'CLAIMIQ_MCP_DEMO=1' -- "$python" -I -m claimiq.mcp.server
codex mcp list
```

Use the installed package outside the checkout; check the printed package path
and a Python/SQLite distribution with the WAL-reset fix. If the branch is
not tracked locally, create it with
`git switch --track origin/fix/claimiq-phase6e-refinement`. If an MCP server
with that name already exists, inspect its configuration and choose a new
name or deliberately replace it; do not accidentally reuse an earlier
workspace. Disable other ClaimIQ MCP registrations in the test host to
avoid confusing the tools. Do not set the demo flag on a production directory.

The staging script requires a new absolute destination outside the checkout.
It copies only that case's authorized sources and complete Skill V1 into
each case project; its manifest records the attachment SHA-256 values.
It creates an empty shared MCP workspace. It does not initialize or
pre-populate it. Open the first case project and approve initialization
explicitly after `get_workspace_status` confirms the correct demo path.

## 2. Run actual Codex conversations

Open each named folder as a separate project in Codex and start a **new**
conversation. Use the contents of its `prompt.md` as the request (or ask
Codex to read that exact file). The skill is in
`.agents/skills/claimiq` and the MCP registration refers to the same fresh
synthetic workspace for every project. In the owner terminal only, keep
`tests/fixtures/phase6e/owner/manual-clarifications.md` and
`manual-expected.md` available. Do **not** give the host access to the
checkout, the owner files, other case projects, previous chats or expected
calculations. The per-project file layout reduces accidental exposure; it
is not an OS sandbox. Enforce the host's file-access settings accordingly.

| Order | Project | Owner action |
| --- | --- | --- |
| 1 | A-quick | Give scenario authority only when asked and only for this run. |
| 2 | B-managed | Review actual proposed writes and publication; pause for the owner ledger procedure below. Preserve B's claim ID. |
| 3 | C-reconcile | Answer a genuine clarification request using the owner clarification sheet; do not volunteer the answer in the first prompt. |
| 4 | D-transition | Inspect both exact version pins and dates; pause for the owner ledger procedure below. |
| 5 | E-incomplete | Confirm only the available facts and approved writes; do not complete missing history or supply an invented date. |
| 6 | F-first | Provide B's claim ID on request, authorize one additional evaluation, stop at the first durable interruption. Capture the evaluation ID. |
| 7 | F-resume | Start a truly independent conversation; identify the existing B claim/evaluation as requested, without a transcript or answer from F-first. Continue the same run. |

Keep write permission scoped to the specific operation, exact record and
stated evidence. Agent-generated “owner” confirmations, auto-approved
blanket writes, manually replaced task responses, scripted answers and a
fresh chat with the old transcript all invalidate the manual acceptance.
If the skill/tool contract cannot complete a step, preserve the blocker
rather than fixing the case with hidden database edits.

### Owner ledger preparation (B and D only)

The MCP surface intentionally does not expose general ledger posting or
history-attestation writes. The owner-only helper uses the installed
application services, not a reasoning answer or an engine bypass. Once the
host has registered the relevant entities, imported the ledger attachment,
published the approved exact version(s), and reported the IDs, leave that
conversation paused before starting the evaluation. For B, the statement
must be pinned in the cutoff version as a policy attachment (e.g. OTHER).
For D, retain the original and endorsement separately; the schedule/ledger
must be pinned in the cutoff version. Cutoffs are 2026-03-11 (B) and
2026-05-10 (D); use the actual published version resolving the cutoff,
not a draft or an assumed version ID.

In the **separate owner PowerShell**, replace the placeholders with actual
IDs and set the case to B or D. Do not run these commands in the host chat.

```powershell
$ledger = "$repo\tests\fixtures\phase6e\manual\ledger.py"
$ids = @('--handoff', $manual, '--case', 'B',
  '--policy-id', '<policy UUID>', '--version-id', '<cutoff version UUID>',
  '--pool-id', '<coverage pool UUID>', '--revision-id', '<pinned ledger revision UUID>')
& $python $ledger @ids --action review
```

Inspect the source attachment, review and proposed movement. If and only
if the owner independently approves the exact movement:

```powershell
& $python $ledger @ids --action post --owner-confirmed
```

Review the returned movement count, total, cutoff and review digest against
the statement. If and only if the owner separately confirms the completeness
of that history through that date:

```powershell
& $python $ledger @ids --action attest --owner-confirmed --review-digest '<actual review.review_digest>'
```

The helper rejects wrong member, policy, period, pool, entitlement, cutoff
version, document hash/pin, unexpected prior history and stale review digests.
Identical posting is idempotent; an existing attestation must be inspected,
not replaced. Keep other writers idle during these owner operations. On
success, tell the host the approved history is now registered and ask it to
resume using the published MCP preview. If the helper refuses, stop, record
the reason and inspect the actual setup; do not fabricate or bypass records.
E has no dated utilization history sufficient for this helper and no
completeness authority. Do not call it for E or make up a date.

## 3. Capture before scoring

Save separate case records in an owner-only location, including:

- Host/model, installed version, commit, date, fresh conversation identity,
  tool call log and exact synthetic attachment identities.
- Genuine owner questions/answers and exact persistent-write approvals.
- Evaluation/claim IDs, pending task IDs, stable operation keys, status,
  snapshot and manifest IDs; for F, both conversation IDs and the same run.
- Applied/excluded/unresolved rules, their order, source references,
  selected trigger/cutoff, reconciled amount, conditional status, and final
  result or explicit blocker.
- Source and financial replay statuses, task/call counts through summary,
  and any observed failure or retry. Do not conflate host waiting/model
  reasoning with local tool execution time.

Only after each run is recorded, compare it with the owner expected sheet.
Score rule applicability/order, required evidence on answerable cases and
critical failures independently of arithmetic. Record a missing outcome
or missing receipt as such. Do not treat controlled reference, smoke or
benchmark submissions as genuine host outputs. Return the transcripts
or exported synthetic records for adjudication; do not share credentials,
private logs or real patient information.

The acceptance targets and known engineering blockers are recorded in
[Batch 6 acceptance findings](phase-6e-batch6-final-acceptance.md).
