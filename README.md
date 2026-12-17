# ClaimIQ

ClaimIQ is a local-first Python engine for recording health insurance policies, coverage history, claims, and reported settlements. It includes managed document storage, versioned extraction, scoped policy evidence retrieval, and resumable LangGraph demonstrations. Its local stdio MCP server exposes 48 tools for synthetic workspaces.

## Development setup

Install Python 3.13 or later and uv. From the repository root, run:

```powershell
uv sync --locked
uv run --locked pytest -q -W error::sqlalchemy.exc.SAWarning -W error::sqlalchemy.exc.SADeprecationWarning
uv run ruff check .
uv run ruff format --check .
uv build
uv pip check
git diff --check
```

Build output is written to `dist/`. Install the wheel into an active virtual environment with `uv pip install dist/claimiq-0.1.0-py3-none-any.whl`.

Policy indexing requires FTS5 in Python's SQLite runtime. Use a build with the SQLite WAL-reset fix. The recorded Windows baseline used CPython 3.13.15 and SQLite 3.53.1 and passed **403 tests**, with **4 filesystem-permission skips**. [Engineering audit](docs/phase-6e-batch4-security-engineering-audit.md) · [MCP and Skill V1 audit](docs/phase-6e-batch5-mcp-skill-audit.md)

For image OCR and scanned PDF pages, install the Tesseract executable and the required language data through your operating system. Verify it with `tesseract --version` and `tesseract --list-langs`. Put the executable on PATH or set `CLAIMIQ_TESSERACT_CMD` to its executable path. The OCR language defaults to `eng` and can be set with `CLAIMIQ_OCR_LANGUAGE`. Native TXT and DOCX extraction can run without Tesseract.

## Local MCP demonstrations

From the repository, point the server at a dedicated empty directory containing synthetic data only. After installation, `claimiq serve` provides the same stdio entry point.

```powershell
$env:CLAIMIQ_DATA_DIR = Join-Path $env:TEMP 'claimiq-synthetic-demo'
$env:CLAIMIQ_MCP_DEMO = '1'
uv run python -m claimiq.mcp.server
```

Use an MCP client to call `get_workspace_status`, then `initialize_workspace` to apply migrations explicitly. Use `get_currency` with `{"code":"INR"}` to read precision before entering money in integer minor units. For a QUICK demo, call `start_evaluation` with `request` set to `{"mode":"QUICK","currency_code":"INR","evidence":[]}`. Retrieve each task with `get_pending_task` and submit `UNKNOWN` with the published task type and version. Use task-scoped frozen excerpts for any established result. `get_evaluation_result` returns the completed demonstration. To import a synthetic document, place it directly in the workspace's `inbox` and select its filename in `import_document`.

The following command registers the source checkout with Codex. Run it from the repository root.

```powershell
$projectPath = (Get-Location).Path
codex mcp add claimiq --env "CLAIMIQ_DATA_DIR=$env:CLAIMIQ_DATA_DIR" --env 'CLAIMIQ_MCP_DEMO=1' -- uv run --project "$projectPath" python -m claimiq.mcp.server
```

### Host reimbursement workflow and Skill V1

The previous QUICK example is a legacy clause demonstration. For persisted reimbursement, explicitly select `hospitalization_reimbursement@1` and use `reimbursement` rather than `request`.

1. Read `get_pending_task` with `section: "reimbursement_start_schema"` and follow `next_offset`.
2. Call `start_evaluation` with that workflow, the typed QUICK or MANAGED inputs and a stable `operation_key`.
3. Follow `next_step`. Read `decision_task`, then `decision_schema` for its task type/version. Guard paged reads with the returned `task_id`; use `limit: 100` and follow each continuation. Read additional evidence, economic expense or accounting projections only when needed.
4. Submit `submit_task_response` with the actual evaluation and task IDs and `compact_response: {"data": {...}, "user_confirmed": false}`. Supply only semantic fields; the server binds the durable task metadata. User-input tasks require the user's genuine answer or authorized skip and explicit `user_confirmed: true`. An optional outer `validate_only: true` checks the answer without accepting it or advancing the run.
5. Follow the result's next step. Read the completed summary and supporting issues/trace as needed. Identical retries are safe; a stale answer must not be redirected to a new task. The legacy full reimbursement envelope remains supported.

[Skill V1](skills/claimiq/SKILL.md) provides host instructions and progressive references for workspace setup, domain management, extraction, policy evidence, claim assessment, and recovery. Copy the entire `skills/claimiq` directory into your host's configured skill location if needed, and register the MCP server separately. The skill is included in the source archive; the Python wheel does not install host skills. See the [worked examples](skills/claimiq/references/examples.md). This is a synthetic-only local skill, not the deferred Phase 9 distribution.

An existing nonempty workspace needs its original synthetic marker to be accepted. The marker records the operator's designation and cannot classify data or establish medical-data consent. A cloud-backed host can transmit tool inputs and results to its model provider. The local server runs no model and serves stdio only. The current locked dependency audit has unresolved upstream advisories; do not use this build with real patient documents or untrusted inputs. See the [security and engineering audit](docs/phase-6e-batch4-security-engineering-audit.md).

## Local storage and extraction

Use `prepare_document_inbox` to find the staging directory, copy an authorized synthetic attachment, then call `import_unassociated_document` with its SHA-256. Extraction can finish before a claim or policy version exists. Use `associate_document` only when the user requests a claim link or an exact draft policy pin. [Document and policy audit](docs/phase-6e-batch3-document-policy-audit.md).

Use `list_documents` to find exact revisions and `list_document_extractions` to recover drafts. Prefer local parsing for policy wording and host extraction for complex claim documents. `get_extraction_schema` returns a selected facts schema and evidence examples. Cite current-version segment IDs from receipts or targeted reads. [Document and policy audit](docs/phase-6e-batch3-document-policy-audit.md).

ClaimIQ defaults to the operating system's per-user application data directory. Override it with an absolute `CLAIMIQ_DATA_DIR` or an explicit `Settings(data_dir=...)`. Startup creates the workspace directories, opens the application log, and initializes SQLite in WAL mode. Callers own schema creation. Managed imports default to a 50 MiB limit through `CLAIMIQ_MAX_FILE_SIZE_BYTES`, and `CLAIMIQ_LOG_LEVEL` defaults to `INFO`.

This example creates a synthetic document and runs the installed engine in a temporary workspace:

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.storage.local import DocumentCategory

with TemporaryDirectory() as scratch:
    root = Path(scratch).resolve()
    source = root / "example.txt"
    source.write_text("Synthetic claim document.", encoding="utf-8")
    settings = Settings(data_dir=root / "workspace")
    with create_application(settings=settings) as app:
        category = DocumentCategory.CLAIM
        imported = app.storage.import_file(source, category)
        managed_path = app.storage.lookup(category, imported.storage_id)
        result = app.extraction_router.extract(managed_path)
        print(result.full_text)
```

Supported inputs are PDF, TXT, DOCX, PNG, JPG, and JPEG. Extraction returns content and available source provenance. Managed files and SQLite data stay on the local machine. The engine uses local Tesseract and makes no LLM-provider calls. Files, metadata, and extracted results may contain sensitive information and depend on local access controls. Operational logs contain predefined lifecycle events. Diagnostic exception chains can contain local paths and belong in restricted diagnostics.

For managed revisions, use `app.services.extractions` to start an extraction, persist bounded local or host-supplied content, attach typed facts and evidence, and finalize or reprocess it. Policy wording can be finalized from raw content. Hospital bills, discharge summaries and policy schedules have versioned fact contracts. The service reports missing or unreadable content, unresolved facts, and how each citation was verified. [Document and policy audit](docs/phase-6e-batch3-document-policy-audit.md).

Managed local extraction applies file, page, image, content and processing limits. At most two managed workers run per application process and per cooperating workspace; the CLI rejects input frames over 16 MiB before JSON parsing. Native operators and direct low-level parsing are not sandboxed. OCR and mixed-PDF quality vary with the source. The low-level router in the example remains available for one-off parsing. Filesystem operations and SQLite transactions have separate lifecycles, and the workspace is assumed to be controlled by the application user.

## Policy preparation and evidence retrieval

1. **Prepare and index.** Start with an exact, finalized, indexing-ready extraction. Use `prepare_policy_chunks` with LOCAL for deterministic chunking or HOST to submit bounded, source-addressed groups. Use REFINED to replace selected boundary windows or update annotations while preserving the finalized parent. Build a source-only or enriched SQLite FTS5 index for the finalized generation with `manage_policy_index`.
2. **Select the scope.** Search an exact document revision and generation, explicit draft selections, or a published version with a sealed retrieval manifest. A published manifest records a generation or an explicit gap for every pinned revision. Separate manifests preserve version isolation across endorsements and later reprocessing.
3. **Discover from a policy number.** Call `search_policies`, then use `inspect_policy_retrieval` with `policy_periods`, `policy_versions`, and `manifests` in order. Inspect the exact published scope for pins, readiness, and gaps. This flow works for policies without claims.
4. **Retrieve and replay.** Use lexical search or exact printed-clause lookup, with section narrowing for ambiguous labels. Use `search_many` and `read_chunks` for bounded batches, and contextual expansion for neighbors and one-hop references. Preserve the original signed evidence reference and exact scope programmatically to replay the stored slice after newer versions or generations are added.

Retrieval returns source-backed evidence for interpretation. Zero lexical hits or partial coverage leave contractual absence unestablished. [Document and policy audit](docs/phase-6e-batch3-document-policy-audit.md).

## Initialize the domain schema

In a configured workspace, inspect and then explicitly upgrade through the installed package:

```python
from pathlib import Path

from claimiq.core.config import Settings
from claimiq.core.migrations import MigrationManager

settings = Settings(data_dir=(Path.home() / "ClaimIQ-workspace").resolve())
migrations = MigrationManager(settings)
print(migrations.inspect())
migrations.upgrade_to_head()
```

The packaged Alembic head is `0010_coverage_history`. Explicit upgrades install the domain, evaluation, extraction, and policy retrieval schema and seed the offline currency snapshot. Check schema status and back up an existing workspace before upgrading. [Domain and persistence audit](docs/phase-6e-batch2-ledger-audit.md).

Use `app.services` for business operations, including document imports that need a claim owner or policy revision pin. Integration tests in `tests/` demonstrate policy publication and verification of the installed wheel.

Managed coverage currently models one shared pool per period and one individual pool per person per period, with a single versioned entitlement assignment per member. Newly frozen evaluations require a reviewed, user-confirmed history attestation to establish available coverage. This is not insurer verification. See the [Batch 2 ledger audit and multi-fund extension boundary](docs/phase-6e-batch2-ledger-audit.md).

## Roadmap

- **Phase 5 complete.** Policy preparation, lexical retrieval, version-scoped evidence, and historical replay passed functional acceptance. Three retrieval-quality targets remain open. [Document and policy audit](docs/phase-6e-batch3-document-policy-audit.md).
- **Phase 6 refinement in progress.** Versioned reimbursement workflows, deterministic financial calculations, ledger provenance, document and policy integrity, engineering audits, compact MCP contracts and source Skill V1. [Versioning](docs/phase-6e-refinement-versioning.md) · [Financial audit](docs/phase-6e-batch1-financial-audit.md) · [Engineering audit](docs/phase-6e-batch4-security-engineering-audit.md) · [MCP/Skill V1](docs/phase-6e-batch5-mcp-skill-audit.md). Batch 6 acceptance remains open: [measured findings](docs/phase-6e-batch6-final-acceptance.md) · [correctness and performance refinement](docs/phase-6e-batch6-correctness-performance.md) · [live Codex test handoff](docs/phase-6e-batch6-manual-handoff.md).
- **Deferred.** Production claim evaluation and security controls, semantic vector retrieval, and the Phase 9 distributable agent skill.
