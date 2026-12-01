from unittest.mock import Mock

import pytest
from claimiq.core.config import Settings
from claimiq.core.exceptions import (
    ExtractionError,
    OCRTimeoutError,
)
from claimiq.extraction.contracts import (
    DocumentFormat,
    ExtractionMethod,
)
from claimiq.extraction.raw.ocr import TesseractOCR
from claimiq.extraction.raw.pdf_extractor import PDFExtractor
from PIL import Image
from reportlab.pdfgen import canvas


@pytest.fixture
def settings(tmp_path):

    return Settings(data_dir=tmp_path)


@pytest.fixture
def native_pdf(tmp_path):

    path = tmp_path / "policy.pdf"

    pdf = canvas.Canvas(str(path))

    pdf.drawString(
        50,
        750,
        "Health Insurance Policy",
    )

    pdf.showPage()

    pdf.drawString(
        50,
        750,
        "Room rent limit: INR 5000 per day",
    )

    pdf.save()

    return path


@pytest.fixture
def scanned_pdf(tmp_path):

    image_path = tmp_path / "scan.png"

    Image.new(
        "RGB",
        (800, 600),
        "white",
    ).save(image_path)

    path = tmp_path / "scanned.pdf"

    pdf = canvas.Canvas(str(path))

    pdf.drawImage(
        str(image_path),
        50,
        200,
        width=400,
        height=300,
    )

    pdf.save()

    return path


@pytest.fixture
def mixed_pdf(tmp_path):

    image_path = tmp_path / "scan.png"

    Image.new(
        "RGB",
        (800, 600),
        "white",
    ).save(image_path)

    path = tmp_path / "mixed.pdf"

    pdf = canvas.Canvas(str(path))

    pdf.drawString(
        50,
        750,
        "Policy schedule",
    )

    pdf.drawImage(
        str(image_path),
        50,
        200,
        width=400,
        height=300,
    )

    pdf.save()

    return path


def test_native_pdf_extraction(
    native_pdf,
    settings,
):

    ocr = Mock(spec=TesseractOCR)

    result = PDFExtractor(
        settings,
        ocr,
    ).extract(native_pdf)

    assert result.document_format == DocumentFormat.PDF
    assert result.page_count == 2
    assert result.used_ocr is False
    assert len(result.segments) == 2

    assert result.segments[0].page_number == 1
    assert result.segments[1].page_number == 2

    assert "Health Insurance Policy" in result.full_text
    assert "INR 5000 per day" in result.full_text

    ocr.extract_text.assert_not_called()


def test_scanned_pdf_extraction(
    scanned_pdf,
    settings,
):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.return_value = "Scanned policy document"

    result = PDFExtractor(
        settings,
        ocr,
    ).extract(scanned_pdf)

    assert result.page_count == 1
    assert result.used_ocr is True

    assert result.segments[0].method == ExtractionMethod.OCR

    assert result.segments[0].page_number == 1

    ocr.extract_text.assert_called_once()


def test_mixed_pdf_preserves_both_sources(
    mixed_pdf,
    settings,
):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.return_value = "Additional scanned policy conditions"

    result = PDFExtractor(
        settings,
        ocr,
    ).extract(mixed_pdf)

    assert len(result.segments) == 2

    assert result.segments[0].method == ExtractionMethod.NATIVE
    assert result.segments[1].method == ExtractionMethod.OCR

    assert result.segments[0].page_number == 1
    assert result.segments[1].page_number == 1

    assert result.warnings


def test_duplicate_ocr_text(
    mixed_pdf,
    settings,
):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.return_value = "Policy schedule"

    result = PDFExtractor(
        settings,
        ocr,
    ).extract(mixed_pdf)

    assert len(result.segments) == 1
    assert result.full_text == "Policy schedule"


def test_ocr_failure_preserves_native_text(
    mixed_pdf,
    settings,
):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.side_effect = OCRTimeoutError("OCR timed out")

    result = PDFExtractor(
        settings,
        ocr,
    ).extract(mixed_pdf)

    assert result.full_text == "Policy schedule"
    assert result.warnings

    assert "OCRTimeoutError" in result.warnings[0]


def test_unreadable_scanned_pdf(
    scanned_pdf,
    settings,
):

    ocr = Mock(spec=TesseractOCR)

    ocr.extract_text.side_effect = OCRTimeoutError("OCR timed out")

    with pytest.raises(ExtractionError):
        PDFExtractor(
            settings,
            ocr,
        ).extract(scanned_pdf)


def test_corrupted_pdf(
    tmp_path,
    settings,
):

    path = tmp_path / "invalid.pdf"

    path.write_bytes(b"Not a valid PDF")

    ocr = Mock(spec=TesseractOCR)

    with pytest.raises(ExtractionError):
        PDFExtractor(
            settings,
            ocr,
        ).extract(path)
