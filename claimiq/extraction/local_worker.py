"""Private subprocess entry point for native parsing and OCR."""

import json
import re
import sys
from itertools import islice
from pathlib import Path
from zipfile import ZipFile

import pdfplumber
from pdfminer.pdfpage import PDFPage
from PIL import Image
from pydantic import ValidationError

from claimiq.core.config import Settings
from claimiq.core.exceptions import EmptyDocumentError, ErrorCode, ExtractionError
from claimiq.extraction.contracts import ExtractedSegment
from claimiq.extraction.ingestion import Segment, SourceUnit
from claimiq.extraction.local import (
    LOCAL_PROVIDER,
    MAX_IMAGE_PIXELS,
    MAX_LOCAL_OUTPUT_BYTES,
    LocalResult,
    canonical_bytes,
    layout_for,
    unit_bytes,
)
from claimiq.extraction.raw.docx_extractor import DOCXExtractor
from claimiq.extraction.raw.pdf_extractor import PDFExtractor
from claimiq.extraction.router import ExtractionRouter
from claimiq.extraction.types import (
    MAX_CONTENT_BYTES,
    MAX_UNIT_BYTES,
    MAX_UNITS,
    Method,
    Origin,
    SourceLayout,
    UnitState,
)

_SAFE_TEXT_BREAK = re.compile(r"(?<=[^\W\d_])\s+(?=[^\W\d_])")


def _bounded_text(text: str, method: Method) -> list[Segment]:
    segments = []
    while len(text) > 32_768:
        breaks = list(_SAFE_TEXT_BREAK.finditer(text, 0, 32_769))
        if not breaks:
            raise ValueError("Local text cannot be split at a safe segment boundary.")
        end = breaks[-1].end()
        segments.append(Segment(text=text[:end], method=method))
        text = text[end:]
    if text:
        segments.append(Segment(text=text, method=method))
    return segments


def _build_unit(
    key: str,
    number: int | None,
    segments: list[ExtractedSegment],
    warnings: tuple[str, ...],
    *,
    blank: bool = False,
    partial: bool = False,
) -> SourceUnit:
    identity = {"key": key, "position": number or 1, "page_number": number}
    try:
        available = []
        for segment in segments:
            if segment.table:
                available.append(
                    Segment(table=segment.table, method=Method(segment.method))
                )
                continue
            if len(segment.text) > MAX_UNIT_BYTES:
                raise ValueError("Local segment exceeds the source unit budget.")
            available.extend(_bounded_text(segment.text, Method(segment.method)))
        state = (
            UnitState.EXTRACTED
            if available
            else (UnitState.BLANK if blank else UnitState.UNREADABLE)
        )
        unit = SourceUnit(
            **identity,
            state=state,
            segments=tuple(available),
            warnings=warnings,
            content_limited=bool(available and partial),
        )
        if len(unit_bytes(unit, Origin.LOCAL, LOCAL_PROVIDER)) <= MAX_UNIT_BYTES:
            return unit
    except (ValidationError, ValueError):
        pass
    return SourceUnit(
        **identity, state=UnitState.UNREADABLE, warnings=(*warnings, "LOCAL_UNIT_LIMIT")
    )


def _pdf(path: Path, settings: Settings, probe: bool) -> LocalResult:
    with pdfplumber.open(path) as pdf:
        count = sum(1 for _ in islice(PDFPage.create_pages(pdf.doc), MAX_UNITS + 1))
        if count > MAX_UNITS:
            return LocalResult(warnings=("LOCAL_PAGE_LIMIT",))
        if count == 0:
            return LocalResult(warnings=("LOCAL_NO_PDF_PAGES",))
        if probe:
            return LocalResult(unit_count=count)
        extractor = PDFExtractor(settings)
        units = []
        size = 0
        for page in pdf.pages:
            number = page.page_number
            try:
                segments, warnings, blank, partial = extractor.read_managed_page(page)
            except Exception:
                segments, warnings, blank, partial = (
                    [],
                    ["LOCAL_PAGE_READ_FAILED"],
                    False,
                    False,
                )
            finally:
                page.close()
            unit = _build_unit(
                f"page:{number}",
                number,
                segments,
                tuple(warnings),
                blank=blank,
                partial=partial,
            )
            size += len(unit_bytes(unit, Origin.LOCAL, LOCAL_PROVIDER))
            if size > MAX_CONTENT_BYTES:
                return LocalResult(
                    unit_count=count,
                    units=tuple(units),
                    warnings=("LOCAL_CONTENT_LIMIT",),
                )
            units.append(unit)
        return LocalResult(unit_count=count, units=tuple(units))


def _docx_has_other_content(path: Path) -> bool:
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if (
            len(entries) > 1024
            or sum(entry.file_size for entry in entries) > 32 * 1024 * 1024
        ):
            raise ExtractionError("LOCAL_DOCX_CONTAINER_LIMIT")
        # The existing reader extracts main-body paragraphs and tables. Mark
        # packages with other visible parts as potentially incomplete.
        if any(
            entry.filename.startswith(
                (
                    "word/media/",
                    "word/embeddings/",
                    "word/header",
                    "word/footer",
                    "word/footnotes",
                    "word/endnotes",
                    "word/charts/",
                )
            )
            for entry in entries
        ):
            return True
        root = archive.read("word/document.xml")
        return any(
            tag in root
            for tag in (
                b":txbxContent",
                b":altChunk",
                b":sdt",
                b":ins ",
                b":del ",
                b":object",
                b":pict",
                b":drawing",
            )
        )


def _single_unit(path: Path, layout: SourceLayout, settings: Settings) -> LocalResult:
    key = "image" if layout is SourceLayout.IMAGE else "document"
    partial = False
    try:
        if layout is SourceLayout.IMAGE:
            with Image.open(path) as image:
                if (
                    image.width * image.height > MAX_IMAGE_PIXELS
                    or max(image.size) > 8000
                ):
                    raise ExtractionError("LOCAL_IMAGE_PIXEL_LIMIT")
        if path.suffix == ".docx":
            partial = _docx_has_other_content(path)
            result = DOCXExtractor().extract(path, bounded=True)
        else:
            result = ExtractionRouter(settings).extract(path)
        unit = _build_unit(
            key,
            None,
            result.segments,
            ("LOCAL_DOCX_BODY_ONLY",) if partial else (),
            partial=partial,
        )
    except EmptyDocumentError:
        unit = _build_unit(
            key,
            None,
            [],
            ("LOCAL_NO_READABLE_CONTENT",),
            blank=path.suffix == ".txt",
        )
    except ExtractionError as exc:
        code = exc.args[0] if exc.args else None
        warning = (
            code
            if code in {"LOCAL_DOCX_CONTAINER_LIMIT", "LOCAL_IMAGE_PIXEL_LIMIT"}
            else (
                exc.code.value
                if exc.code is not ErrorCode.EXTRACTION_ERROR
                else "LOCAL_UNIT_READ_FAILED"
            )
        )
        unit = _build_unit(key, None, [], (warning,))
    except Exception:
        unit = _build_unit(key, None, [], ("LOCAL_UNIT_READ_FAILED",))
    return LocalResult(unit_count=1, units=(unit,))


def _encode_result(result: LocalResult) -> bytes:
    encoded = canonical_bytes(result.model_dump(mode="json"))
    if len(encoded) > MAX_LOCAL_OUTPUT_BYTES:
        result = LocalResult(warnings=("LOCAL_PROCESS_FAILED",))
        return canonical_bytes(result.model_dump(mode="json"))
    return encoded


def main() -> None:
    request = json.load(sys.stdin.buffer)
    path = Path(request["path"])
    settings = Settings.model_validate(request["settings"])
    settings = settings.model_copy(
        update={
            "ocr_timeout_seconds": min(8, settings.ocr_timeout_seconds),
            "ocr_max_image_dimension": min(4000, settings.ocr_max_image_dimension),
        }
    )
    layout = layout_for(path)
    try:
        result = (
            _pdf(path, settings, request["probe"])
            if layout is SourceLayout.PAGINATED
            else _single_unit(path, layout, settings)
        )
    except Exception:
        result = LocalResult(warnings=("LOCAL_PDF_READ_FAILED",))
    sys.stdout.buffer.write(_encode_result(result))


if __name__ == "__main__":
    main()
