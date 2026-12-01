import pytest
from claimiq.extraction.contracts import (
    DocumentFormat,
    ExtractedSegment,
    ExtractionMethod,
    ExtractionResult,
)
from pydantic import ValidationError


def test_combined_text():

    result = ExtractionResult(
        document_format=DocumentFormat.PDF,
        page_count=2,
        segments=[
            ExtractedSegment(
                segment_number=1,
                page_number=1,
                text="First page",
                method=ExtractionMethod.NATIVE,
            ),
            ExtractedSegment(
                segment_number=2,
                page_number=2,
                text="Second page",
                method=ExtractionMethod.OCR,
            ),
        ],
    )

    assert result.full_text == "First page\n\nSecond page"


def test_ocr_detection():

    result = ExtractionResult(
        document_format=DocumentFormat.IMAGE,
        segments=[
            ExtractedSegment(
                segment_number=1,
                text="Hospital bill",
                method=ExtractionMethod.OCR,
            )
        ],
    )

    assert result.used_ocr is True


def test_native_extraction_does_not_use_ocr():

    result = ExtractionResult(
        document_format=DocumentFormat.TXT,
        segments=[
            ExtractedSegment(
                segment_number=1,
                text="Policy terms",
                method=ExtractionMethod.NATIVE,
            )
        ],
    )

    assert result.used_ocr is False


def test_empty_extraction_result():

    result = ExtractionResult(document_format=DocumentFormat.TXT)

    assert result.full_text == ""
    assert result.has_text is False


def test_invalid_page_number():

    with pytest.raises(ValidationError):
        ExtractedSegment(
            segment_number=1,
            page_number=0,
            text="Invalid page",
            method=ExtractionMethod.NATIVE,
        )


def test_invalid_segment_number():

    with pytest.raises(ValidationError):
        ExtractedSegment(
            segment_number=0,
            text="Invalid segment",
            method=ExtractionMethod.NATIVE,
        )
