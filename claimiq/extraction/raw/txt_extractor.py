from pathlib import Path

from claimiq.core.exceptions import (
    EmptyDocumentError,
    ExtractionError,
)
from claimiq.extraction.contracts import (
    DocumentFormat,
    ExtractedSegment,
    ExtractionMethod,
    ExtractionResult,
)
from claimiq.extraction.raw.base import BaseExtractor


class TXTExtractor(BaseExtractor):
    def extract(
        self,
        file_path: Path,
    ) -> ExtractionResult:

        try:
            text = file_path.read_text(encoding="utf-8-sig").strip()

        except (OSError, UnicodeError) as exc:
            raise ExtractionError("Unable to read text document") from exc

        if not text:
            raise EmptyDocumentError("Text document is empty")

        return ExtractionResult(
            document_format=DocumentFormat.TXT,
            segments=[
                ExtractedSegment(
                    segment_number=1,
                    text=text,
                    method=ExtractionMethod.NATIVE,
                )
            ],
        )
