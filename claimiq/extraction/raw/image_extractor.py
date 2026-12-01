from pathlib import Path

from PIL import Image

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


class ImageExtractor(BaseExtractor):
    def __init__(
        self,
        ocr: TesseractOCR | None = None,
    ) -> None:

        self.ocr = ocr if ocr is not None else TesseractOCR()

    def extract(
        self,
        file_path: Path,
    ) -> ExtractionResult:

        try:
            with Image.open(file_path) as image:
                image.load()

                text = self.ocr.extract_text(image)

        except ExtractionError:
            raise

        except (
            OSError,
            ValueError,
            Image.DecompressionBombError,
        ) as exc:
            raise ExtractionError("Unable to process image document") from exc

        if not text.strip():
            raise EmptyDocumentError("OCR produced no extractable text")

        return ExtractionResult(
            document_format=DocumentFormat.IMAGE,
            segments=[
                ExtractedSegment(
                    segment_number=1,
                    text=text.strip(),
                    method=ExtractionMethod.OCR,
                )
            ],
        )
