from pathlib import Path

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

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


class DOCXExtractor(BaseExtractor):
    @staticmethod
    def _extract_table(table: Table) -> str:

        rows = []

        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]

            if any(cells):
                rows.append(" | ".join(cells))

        return "\n".join(rows)

    def extract(
        self,
        file_path: Path,
    ) -> ExtractionResult:

        try:
            document = Document(file_path)

            segments = []

            for block in document.iter_inner_content():
                if isinstance(block, Paragraph):
                    text = block.text.strip()

                elif isinstance(block, Table):
                    text = self._extract_table(block)

                else:
                    continue

                if not text:
                    continue

                segments.append(
                    ExtractedSegment(
                        segment_number=len(segments) + 1,
                        text=text,
                        method=ExtractionMethod.NATIVE,
                    )
                )

        except Exception as exc:
            raise ExtractionError("Unable to extract DOCX document") from exc

        result = ExtractionResult(
            document_format=DocumentFormat.DOCX,
            segments=segments,
        )

        if not result.has_text:
            raise EmptyDocumentError("DOCX document contains no extractable text")

        return result
