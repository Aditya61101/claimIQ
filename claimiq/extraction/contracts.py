from enum import StrEnum

from pydantic import BaseModel, Field


class DocumentFormat(StrEnum):
    PDF = "PDF"
    IMAGE = "IMAGE"
    DOCX = "DOCX"
    TXT = "TXT"


class ExtractionMethod(StrEnum):
    NATIVE = "NATIVE"
    OCR = "OCR"


class ExtractedSegment(BaseModel):
    """A source-aware segment of extracted document content."""

    segment_number: int = Field(ge=1)

    text: str

    method: ExtractionMethod

    page_number: int | None = Field(
        default=None,
        ge=1,
    )
    table: list[list[str]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ExtractionResult(BaseModel):
    """Complete result of a raw document extraction."""

    document_format: DocumentFormat

    segments: list[ExtractedSegment] = Field(default_factory=list)

    page_count: int | None = Field(
        default=None,
        ge=1,
    )

    warnings: list[str] = Field(default_factory=list)

    @property
    def full_text(self) -> str:
        return "\n\n".join(
            segment.text for segment in self.segments if segment.text.strip()
        )

    @property
    def has_text(self) -> bool:
        return bool(self.full_text.strip())

    @property
    def used_ocr(self) -> bool:
        return any(segment.method == ExtractionMethod.OCR for segment in self.segments)
