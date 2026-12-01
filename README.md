# ClaimIQ

ClaimIQ is a local-first Python engine under development for health insurance claim assessment. Phase 1 provides configuration, managed document storage, source-aware extraction, SQLite transactions, and an explicit application lifecycle. The intended architecture keeps these components in a standalone modular monolith that future adapters and workflows can call.

## Development setup

Install Python 3.13 or later and uv. From the repository root, run:

```powershell
uv sync --locked
uv run pytest -v
uv run ruff check .
uv run ruff format --check .
uv build
```

Build output is written to `dist/`. Install the wheel into an active virtual environment with `uv pip install dist/claimiq-0.1.0-py3-none-any.whl`.

For image OCR and scanned PDF pages, install the Tesseract executable and the required language data through your operating system. Verify it with `tesseract --version` and `tesseract --list-langs`. Put the executable on PATH or set `CLAIMIQ_TESSERACT_CMD` to its executable path. The OCR language defaults to `eng` and can be set with `CLAIMIQ_OCR_LANGUAGE`. Native TXT and DOCX extraction can run without Tesseract.

## Local storage and extraction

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

Mixed-PDF and OCR accuracy vary with document quality. The import size cap bounds copied bytes. Extraction has no comprehensive document resource budget. Filesystem operations and SQLite transactions have separate lifecycles, and the workspace is assumed to be controlled by the application user.

Planned work includes domain models and assessment services, MCP and Agent Skills interfaces, persistent workflows, and policy retrieval. These capabilities are not part of Phase 1.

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

Alembic creates the 15 domain tables and seeds an offline currency snapshot. Starting the application alone leaves schema creation to an explicit upgrade. See the [migration guide](docs/database-migrations.md) for compatibility checks, backup guidance, and installed-package use.
