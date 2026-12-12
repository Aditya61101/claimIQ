from enum import StrEnum
from typing import TypedDict


class ErrorCode(StrEnum):
    EVALUATION_EXECUTION_ERROR = "evaluation_execution_error"
    EVALUATION_RECOVERY_REQUIRED = "evaluation_recovery_required"
    EVALUATION_SNAPSHOT_BUDGET = "evaluation_snapshot_budget"
    EVALUATION_AUDIT_BUDGET = "evaluation_audit_budget"
    EVALUATION_ARTIFACT_LIMIT = "evaluation_artifact_limit"
    DOMAIN_INVALID = "domain_invalid"
    NOT_FOUND = "not_found"
    DOMAIN_CONFLICT = "domain_conflict"
    DATABASE_BUSY = "database_busy"
    PERSISTENCE_ERROR = "persistence_error"
    AMOUNT_OUT_OF_RANGE = "amount_out_of_range"
    APPLICATION_ERROR = "application_error"
    CONFIGURATION_ERROR = "configuration_error"
    INITIALIZATION_ERROR = "initialization_error"
    MIGRATION_ERROR = "migration_error"
    INCOMPATIBLE_SCHEMA = "incompatible_schema"
    STORAGE_ERROR = "storage_error"
    INVALID_SOURCE = "invalid_source"
    SOURCE_CHECKSUM_MISMATCH = "source_checksum_mismatch"
    FILE_TOO_LARGE = "file_too_large"
    INVALID_STORAGE_REFERENCE = "invalid_storage_reference"
    MANAGED_FILE_NOT_FOUND = "managed_file_not_found"
    MANAGED_FILE_CHANGED = "managed_file_changed"
    EXTRACTION_ERROR = "extraction_error"
    UNSUPPORTED_DOCUMENT = "unsupported_document"
    EMPTY_DOCUMENT = "empty_document"
    OCR_UNAVAILABLE = "ocr_unavailable"
    OCR_ERROR = "ocr_error"
    OCR_TIMEOUT = "ocr_timeout"
    POLICY_CHUNK_LIMIT = "policy_chunk_limit"
    FTS5_REQUIRED = "fts5_required"
    POLICY_INDEX_UNAVAILABLE = "policy_index_unavailable"
    POLICY_QUERY_LIMIT = "policy_query_limit"


_STORAGE_MESSAGES = {
    ErrorCode.STORAGE_ERROR: "ClaimIQ could not complete the storage operation.",
    ErrorCode.INVALID_SOURCE: "Select an existing regular file.",
    ErrorCode.SOURCE_CHECKSUM_MISMATCH: "The staged file has a different SHA-256.",
    ErrorCode.FILE_TOO_LARGE: "The file exceeds the configured storage size limit.",
    ErrorCode.INVALID_STORAGE_REFERENCE: "The managed file reference is invalid.",
    ErrorCode.MANAGED_FILE_NOT_FOUND: "The managed file was not found.",
    ErrorCode.MANAGED_FILE_CHANGED: "The managed file does not match its revision.",
}


_PUBLIC_MESSAGES = {
    ErrorCode.EVALUATION_EXECUTION_ERROR: "ClaimIQ could not execute the evaluation.",
    ErrorCode.EVALUATION_RECOVERY_REQUIRED: "The evaluation needs checkpoint recovery.",
    ErrorCode.EVALUATION_SNAPSHOT_BUDGET: "The frozen snapshot exceeds its budget.",
    ErrorCode.EVALUATION_AUDIT_BUDGET: "The audit exceeds its publication budget.",
    ErrorCode.EVALUATION_ARTIFACT_LIMIT: "An evaluation artifact exceeds its limit.",
    ErrorCode.DOMAIN_INVALID: "The operation violates a ClaimIQ business rule.",
    ErrorCode.NOT_FOUND: "The requested record was not found.",
    ErrorCode.DOMAIN_CONFLICT: "The operation conflicts with the current record state.",
    ErrorCode.DATABASE_BUSY: "The workspace is busy. Retry the operation.",
    ErrorCode.PERSISTENCE_ERROR: "ClaimIQ could not complete the database operation.",
    ErrorCode.AMOUNT_OUT_OF_RANGE: "The amount is outside the supported range.",
    ErrorCode.MIGRATION_ERROR: "ClaimIQ could not migrate the database.",
    ErrorCode.INCOMPATIBLE_SCHEMA: "The database schema is incompatible with ClaimIQ.",
    ErrorCode.APPLICATION_ERROR: "ClaimIQ could not complete the operation.",
    ErrorCode.CONFIGURATION_ERROR: (
        "ClaimIQ settings could not be loaded. Check the configuration."
    ),
    ErrorCode.INITIALIZATION_ERROR: "ClaimIQ could not start.",
    ErrorCode.EXTRACTION_ERROR: "Document content could not be extracted.",
    ErrorCode.UNSUPPORTED_DOCUMENT: "The document format is not supported.",
    ErrorCode.EMPTY_DOCUMENT: "The document contains no extractable content.",
    ErrorCode.OCR_UNAVAILABLE: "The local OCR engine is unavailable.",
    ErrorCode.OCR_ERROR: "OCR could not process the document.",
    ErrorCode.OCR_TIMEOUT: "OCR processing exceeded its timeout.",
    ErrorCode.POLICY_CHUNK_LIMIT: "Policy chunk preparation exceeded a resource limit.",
    ErrorCode.FTS5_REQUIRED: "Policy retrieval requires a SQLite build with FTS5.",
    ErrorCode.POLICY_INDEX_UNAVAILABLE: "The policy search index is unavailable.",
    ErrorCode.POLICY_QUERY_LIMIT: "Policy retrieval exceeded a resource limit.",
    **_STORAGE_MESSAGES,
}


class PublicError(TypedDict):
    code: str
    message: str


class ClaimIQError(Exception):
    """Base exception for ClaimIQ application errors."""

    code = ErrorCode.APPLICATION_ERROR

    def __init__(self, *args: object) -> None:
        super().__init__(*(args or (self.public_message,)))

    @property
    def public_message(self) -> str:
        return _PUBLIC_MESSAGES[ErrorCode(self.code)]

    def to_public_error(self) -> PublicError:
        """Serialize the fixed public message without diagnostic arguments or causes."""
        code = ErrorCode(self.code)
        return {"code": code.value, "message": _PUBLIC_MESSAGES[code]}


class ConfigurationError(ClaimIQError):
    """Application settings could not be loaded."""

    code = ErrorCode.CONFIGURATION_ERROR


class InitializationError(ClaimIQError):
    """An application resource could not be initialized."""

    code = ErrorCode.INITIALIZATION_ERROR


class MigrationError(ClaimIQError):
    """The database could not be upgraded safely."""

    code = ErrorCode.MIGRATION_ERROR


class IncompatibleSchemaError(MigrationError):
    """The database schema or history is outside the supported upgrade path."""

    code = ErrorCode.INCOMPATIBLE_SCHEMA


class FTS5PrerequisiteError(MigrationError):
    """The SQLite runtime cannot execute the required FTS5 profile."""

    code = ErrorCode.FTS5_REQUIRED


class StorageError(ClaimIQError):
    """A local storage operation failed."""

    def __init__(self, code: ErrorCode = ErrorCode.STORAGE_ERROR) -> None:
        code = ErrorCode(code)
        if code not in _STORAGE_MESSAGES:
            raise ValueError("Expected a storage error code")
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.public_message


class ExtractionError(ClaimIQError):
    """Document content could not be extracted."""

    code = ErrorCode.EXTRACTION_ERROR


class UnsupportedDocumentError(ExtractionError):
    """The document format is not supported."""

    code = ErrorCode.UNSUPPORTED_DOCUMENT


class EmptyDocumentError(ExtractionError):
    """The document contains no extractable content."""

    code = ErrorCode.EMPTY_DOCUMENT


class OCRUnavailableError(ExtractionError):
    """The local OCR engine is unavailable."""

    code = ErrorCode.OCR_UNAVAILABLE


class OCRError(ExtractionError):
    """OCR execution failed."""

    code = ErrorCode.OCR_ERROR


class OCRTimeoutError(OCRError):
    """OCR execution exceeded its configured timeout."""

    code = ErrorCode.OCR_TIMEOUT
