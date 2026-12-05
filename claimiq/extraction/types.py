from enum import StrEnum

from claimiq.domain.enums import DocumentType

MAX_UNITS = 256
MAX_SEGMENTS = 4096
MAX_UNIT_BYTES = 128 * 1024
MAX_BATCH_BYTES = 512 * 1024
MAX_CONTENT_BYTES = 4 * 1024 * 1024


class ExtractionState(StrEnum):
    DRAFT = "DRAFT"
    INGESTING = "INGESTING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FINALIZED = "FINALIZED"
    CANCELLED = "CANCELLED"


class ContentMode(StrEnum):
    FULL = "FULL"
    EVIDENCE_ONLY = "EVIDENCE_ONLY"


class SourceLayout(StrEnum):
    PAGINATED = "PAGINATED"
    DOCUMENT = "DOCUMENT"
    IMAGE = "IMAGE"
    LOGICAL = "LOGICAL"


class UnitState(StrEnum):
    EXTRACTED = "EXTRACTED"
    BLANK = "BLANK"
    UNREADABLE = "UNREADABLE"
    MISSING = "MISSING"


class Origin(StrEnum):
    LOCAL = "LOCAL"
    HOST = "HOST"
    MANUAL = "MANUAL"


class Method(StrEnum):
    NATIVE = "NATIVE"
    OCR = "OCR"
    TRANSCRIPTION = "TRANSCRIPTION"
    UNSPECIFIED = "UNSPECIFIED"


class ClassificationState(StrEnum):
    UNKNOWN = "UNKNOWN"
    UNSUPPORTED = "UNSUPPORTED"
    COMBINED = "COMBINED"


Classification = DocumentType | ClassificationState


class Verification(StrEnum):
    HOST_REPORTED = "HOST_REPORTED"
    MATCHED_HOST_CONTENT = "MATCHED_HOST_CONTENT"
    MATCHED_LOCAL_TEXT = "MATCHED_LOCAL_TEXT"
    MATCHED_MANUAL_CONTENT = "MATCHED_MANUAL_CONTENT"
