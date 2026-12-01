class ClaimIQError(Exception):
    """Base exception for ClaimIQ application errors."""


class ExtractionError(ClaimIQError):
    """Document content could not be extracted."""


class UnsupportedDocumentError(ExtractionError):
    """The document format is not supported."""


class EmptyDocumentError(ExtractionError):
    """The document contains no extractable content."""


class OCRUnavailableError(ExtractionError):
    """The local OCR engine is unavailable."""


class OCRError(ExtractionError):
    """OCR execution failed."""


class OCRTimeoutError(OCRError):
    """OCR execution exceeded its configured timeout."""
