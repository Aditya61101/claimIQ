# ClaimIQ

ClaimIQ is a local-first Python engine for recording health insurance policies, coverage history, claims, and reported settlements. It includes managed document storage, versioned document extraction, explicit SQLite migrations, and resumable LangGraph demonstrations. The local MCP server exposes domain, demonstration and extraction workflows for synthetic workspaces. Reimbursement assessment and policy retrieval are planned.

## Development setup

Install Python 3.13 or later and uv. From the repository root, run:

```powershell
uv sync --locked
uv run pytest -v
uv run pytest -v -W error::sqlalchemy.exc.SAWarning
uv run ruff check .
uv run ruff format --check .
uv build
uv pip check
git diff --check
```

Build output is written to `dist/`. Install the wheel into an active virtual environment with `uv pip install dist/claimiq-0.1.0-py3-none-any.whl`.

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

An existing nonempty workspace needs its original synthetic marker to be accepted. The marker records the operator's designation and cannot classify data or establish medical-data consent. A cloud-backed host can transmit tool inputs and results to its model provider. The local server runs no model and serves stdio only. See the [MCP tool and restart guide](docs/phase-3-mcp-integration.md), [acceptance evidence](docs/phase-3-verification.md), and [engineering guide](docs/phase-3-engineering-guide.md).

## Local storage and extraction

The local MCP server has 42 tools. A capable local host can use `prepare_document_inbox` to find the staging directory, copy an authorized synthetic attachment, and use `import_unassociated_document` with its SHA-256. Extraction can finish before a claim or policy version exists. Use `associate_document` only when the user requests a claim link or an exact draft policy pin. [MCP workflows and manual acceptance](docs/phase-4-mcp-integration.md)

Use `list_documents` to find exact revisions and `list_document_extractions` to recover drafts. Prefer local parsing for policy wording and host extraction for complex claim documents. `get_extraction_schema` returns a selected facts schema and evidence examples. Cite current-version segment IDs from receipts or targeted reads. [Phase 4 engineering guide](docs/phase-4-engineering-guide.md) · [Verification and retests](docs/phase-4-verification.md)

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

For managed revisions, use `app.services.extractions` to start an extraction, persist bounded local or host-supplied content, attach typed facts and evidence, and finalize or reprocess it. Policy wording can be finalized from raw content. Hospital bills, discharge summaries and policy schedules have versioned fact contracts. The service reports missing or unreadable content, unresolved facts, and how each citation was verified. [Phase 4 document intelligence](docs/phase-4-document-intelligence.md)

Managed local extraction applies file, page, image, content and processing limits. OCR and mixed-PDF quality vary with the source. The low-level router in the example remains available for one-off parsing. Filesystem operations and SQLite transactions have separate lifecycles, and the workspace is assumed to be controlled by the application user.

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

Alembic creates 23 domain, evaluation and extraction tables and seeds an offline currency snapshot. Starting the application alone leaves schema creation to an explicit upgrade. Check schema status and back up an existing workspace before upgrading.

Use `app.services` for business operations, including document imports that need a claim owner or policy revision pin. Integration tests in `tests/` demonstrate policy publication and verification of the installed wheel.
