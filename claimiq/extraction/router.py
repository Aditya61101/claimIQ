from pathlib import Path

from claimiq.core.config import Settings, get_settings
from claimiq.core.exceptions import (
    EmptyDocumentError,
    ExtractionError,
    UnsupportedDocumentError,
)
from claimiq.extraction.contracts import ExtractionResult
from claimiq.extraction.raw.base import BaseExtractor
from claimiq.extraction.raw.docx_extractor import DOCXExtractor
from claimiq.extraction.raw.image_extractor import ImageExtractor
from claimiq.extraction.raw.ocr import TesseractOCR
from claimiq.extraction.raw.pdf_extractor import PDFExtractor
from claimiq.extraction.raw.txt_extractor import TXTExtractor


class ExtractionRouter:
    def __init__(
        self,
        settings: Settings | None = None,
    ) -> None:

        self.settings = settings if settings is not None else get_settings()

        ocr = TesseractOCR(self.settings)

        image_extractor = ImageExtractor(ocr)

        self._extractors: dict[str, BaseExtractor] = {
            ".pdf": PDFExtractor(
                settings=self.settings,
                ocr=ocr,
            ),
            ".png": image_extractor,
            ".jpg": image_extractor,
            ".jpeg": image_extractor,
            ".docx": DOCXExtractor(),
            ".txt": TXTExtractor(),
        }

    @property
    def supported_extensions(self) -> tuple[str, ...]:

        return tuple(sorted(self._extractors))

    def extract(
        self,
        file_path: str | Path,
    ) -> ExtractionResult:

        path = Path(file_path).expanduser()

        if not path.is_file():
            raise ExtractionError("Document path does not point to an existing file")

        extension = path.suffix.lower()

        extractor = self._extractors.get(extension)

        if extractor is None:
            raise UnsupportedDocumentError(
                f"Unsupported document extension: {extension}"
            )

        result = extractor.extract(path)

        if not result.has_text:
            raise EmptyDocumentError("Document contains no extractable text")

        return result
