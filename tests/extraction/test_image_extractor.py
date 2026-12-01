from unittest.mock import Mock

import pytest
from claimiq.core.exceptions import (
    EmptyDocumentError,
    ExtractionError,
    OCRUnavailableError,
)
from claimiq.extraction.contracts import (
    DocumentFormat,
    ExtractionMethod,
)
from claimiq.extraction.raw.image_extractor import ImageExtractor
from claimiq.extraction.raw.ocr import TesseractOCR
from PIL import Image


@pytest.fixture
def image_path(tmp_path):

    path = tmp_path / "hospital_bill.png"

    Image.new(
        "RGB",
        (800, 600),
        "white",
    ).save(path)

    return path


def test_image_extraction(image_path):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.return_value = "Hospital bill amount: 15000"

    result = ImageExtractor(ocr=ocr).extract(image_path)

    assert result.document_format == DocumentFormat.IMAGE
    assert result.used_ocr is True
    assert result.full_text == "Hospital bill amount: 15000"
    assert result.segments[0].method == ExtractionMethod.OCR

    ocr.extract_text.assert_called_once()


def test_empty_ocr_result(image_path):

    ocr = Mock(spec=TesseractOCR)
    ocr.extract_text.return_value = ""

    with pytest.raises(EmptyDocumentError):
        ImageExtractor(ocr).extract(image_path)


def test_ocr_unavailable(image_path):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.side_effect = OCRUnavailableError("Tesseract unavailable")

    with pytest.raises(OCRUnavailableError):
        ImageExtractor(ocr).extract(image_path)


def test_corrupted_image(tmp_path):

    path = tmp_path / "invalid.png"

    path.write_bytes(b"invalid image")

    ocr = Mock(spec=TesseractOCR)

    with pytest.raises(ExtractionError):
        ImageExtractor(ocr).extract(path)

    ocr.extract_text.assert_not_called()


def test_unicode_file_path(tmp_path):

    path = tmp_path / "चिकित्सा बिल.png"

    Image.new(
        "RGB",
        (800, 600),
        "white",
    ).save(path)

    ocr = Mock(spec=TesseractOCR)
    ocr.extract_text.return_value = "Hospital bill"

    result = ImageExtractor(ocr).extract(path)

    assert result.full_text == "Hospital bill"
