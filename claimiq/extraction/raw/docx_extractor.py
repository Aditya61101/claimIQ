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
from claimiq.extraction.types import MAX_UNIT_BYTES


class DOCXExtractor(BaseExtractor):
    @staticmethod
    def _table_rows(table: Table, *, bounded: bool) -> list[list[str]]:
        rows: list[list[str]] = []
        if bounded and len(table.columns) > 32:
            raise ExtractionError("DOCX table exceeds the column limit")
        for row in table.rows:
            cells = [cell.text for cell in row.cells]
            if not bounded:
                cells = [text.strip().replace("\n", " ") for text in cells]
            if bounded or any(cells):
                rows.append(cells)
            if bounded and (
                len(rows) > 128
                or len(cells) > 32
                or any(len(text) > 4096 for text in cells)
            ):
                raise ExtractionError("DOCX table exceeds content limits")
        return rows

    def extract(
        self,
        file_path: Path,
        *,
        bounded: bool = False,
    ) -> ExtractionResult:

        try:
            document = Document(file_path)

            segments = []
            characters = 0

            for block in document.iter_inner_content():
                table = None
                if isinstance(block, Paragraph):
                    text = block.text.strip()

                elif isinstance(block, Table):
                    rows = self._table_rows(block, bounded=bounded)
                    if bounded and not any(
                        cell.strip() for row in rows for cell in row
                    ):
                        continue
                    text = "\n".join(" | ".join(row) for row in rows)
                    if bounded:
                        table = rows

                else:
                    continue

                if not text.strip():
                    continue
                characters += len(text) * (2 if table else 1)
                if bounded and (characters > MAX_UNIT_BYTES or len(segments) >= 128):
                    raise ExtractionError("DOCX body exceeds content limits")

                segments.append(
                    ExtractedSegment(
                        segment_number=len(segments) + 1,
                        text=text,
                        method=ExtractionMethod.NATIVE,
                        table=table,
                    )
                )

        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError("Unable to extract DOCX document") from exc

        result = ExtractionResult(
            document_format=DocumentFormat.DOCX,
            segments=segments,
        )

        if not result.has_text:
            raise EmptyDocumentError("DOCX document contains no extractable text")

        return result
