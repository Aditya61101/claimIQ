import re
from pathlib import Path

import pdfplumber

from claimiq.core.config import Settings, get_settings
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
from claimiq.extraction.raw.ocr import TesseractOCR


class PDFExtractor(BaseExtractor):
    def __init__(
        self,
        settings: Settings | None = None,
        ocr: TesseractOCR | None = None,
    ) -> None:

        self.settings = settings if settings is not None else get_settings()

        self.ocr = ocr if ocr is not None else TesseractOCR(self.settings)

    @staticmethod
    def _normalize_text(text: str) -> str:

        return (
            re.sub(
                r"\s+",
                " ",
                text,
            )
            .strip()
            .casefold()
        )

    @staticmethod
    def _needs_ocr(
        page,
        native_text: str,
    ) -> bool:

        return not native_text.strip() or bool(page.images)

    def _extract_page(
        self,
        page,
        page_number: int,
        segments: list[ExtractedSegment],
        warnings: list[str],
    ) -> None:

        native_text = (page.extract_text() or "").strip()

        if native_text:
            segments.append(
                ExtractedSegment(
                    segment_number=len(segments) + 1,
                    page_number=page_number,
                    text=native_text,
                    method=ExtractionMethod.NATIVE,
                )
            )

        if not self._needs_ocr(
            page,
            native_text,
        ):
            return

        try:
            # Bound rendering resolution before rasterizing.
            longest_side_points = max(
                page.width,
                page.height,
            )

            bounded_dpi = min(
                self.settings.pdf_render_dpi,
                max(
                    1,
                    int(
                        self.settings.ocr_max_image_dimension * 72 / longest_side_points
                    ),
                ),
            )

            rendered = page.to_image(
                resolution=bounded_dpi,
            )

            image = rendered.original

            try:
                ocr_text = self.ocr.extract_text(image).strip()
            finally:
                image.close()

        except ExtractionError as exc:
            warnings.append(f"Page {page_number}: OCR failed ({type(exc).__name__}).")

            return

        except (OSError, ValueError) as exc:
            warnings.append(
                f"Page {page_number}: Unable to render page ({type(exc).__name__})."
            )

            return

        if not ocr_text:
            if not native_text:
                warnings.append(f"Page {page_number}: No text extracted.")

            return

        normalized_native = self._normalize_text(native_text)

        normalized_ocr = self._normalize_text(ocr_text)

        # Avoid storing an identical or contained OCR result.
        if normalized_native and normalized_ocr in normalized_native:
            return

        if native_text:
            warnings.append(
                f"Page {page_number}: Native and OCR content "
                "may overlap. Review before using as evidence."
            )

        segments.append(
            ExtractedSegment(
                segment_number=len(segments) + 1,
                page_number=page_number,
                text=ocr_text,
                method=ExtractionMethod.OCR,
            )
        )

    def extract(
        self,
        file_path: Path,
    ) -> ExtractionResult:

        segments: list[ExtractedSegment] = []
        warnings: list[str] = []

        try:
            with pdfplumber.open(file_path) as pdf:
                page_count = len(pdf.pages)

                if page_count == 0:
                    raise EmptyDocumentError("PDF contains no pages")

                for page_number, page in enumerate(
                    pdf.pages,
                    start=1,
                ):
                    try:
                        self._extract_page(
                            page=page,
                            page_number=page_number,
                            segments=segments,
                            warnings=warnings,
                        )

                    finally:
                        # Release cached page layout information.
                        page.close()

        except ExtractionError:
            raise

        except Exception as exc:
            raise ExtractionError("Unable to extract PDF document") from exc

        result = ExtractionResult(
            document_format=DocumentFormat.PDF,
            page_count=page_count,
            segments=segments,
            warnings=warnings,
        )

        if not result.has_text:
            if warnings:
                raise ExtractionError("PDF contains no readable text after extraction")

            raise EmptyDocumentError("PDF contains no extractable content")

        return result

    def read_managed_page(
        self, page
    ) -> tuple[list[ExtractedSegment], list[str], bool, bool]:
        """Return content, warnings, verified blank status, and partial status."""
        segments: list[ExtractedSegment] = []
        warnings: list[str] = []
        if max(page.width, page.height) > 10_000 or min(page.width, page.height) <= 0:
            raise ExtractionError("PDF page dimensions exceed the rendering limit")
        if not page.objects and not page.annots:
            return segments, warnings, True, False
        self._extract_page(page, page.page_number, segments, warnings)
        partial = bool(
            segments
            and page.images
            and any("failed" in warning or "Unable" in warning for warning in warnings)
        )
        return segments, warnings, False, partial
