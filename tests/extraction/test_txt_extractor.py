import pytest
from claimiq.core.exceptions import (
    EmptyDocumentError,
    ExtractionError,
)
from claimiq.extraction.contracts import (
    DocumentFormat,
    ExtractionMethod,
)
from claimiq.extraction.raw.txt_extractor import (
    TXTExtractor,
)


def test_extract_text(tmp_path):

    file_path = tmp_path / "policy.txt"

    file_path.write_text(
        "Room rent is limited to ₹5,000 per day.",
        encoding="utf-8",
    )

    result = TXTExtractor().extract(file_path)

    assert result.document_format == DocumentFormat.TXT

    assert result.full_text == "Room rent is limited to ₹5,000 per day."

    assert len(result.segments) == 1

    assert result.segments[0].method == ExtractionMethod.NATIVE

    assert result.segments[0].page_number is None


def test_utf8_bom(tmp_path):

    file_path = tmp_path / "policy.txt"

    file_path.write_text(
        "Insurance policy",
        encoding="utf-8-sig",
    )

    result = TXTExtractor().extract(file_path)

    assert result.full_text == "Insurance policy"


def test_empty_text_file(tmp_path):

    file_path = tmp_path / "empty.txt"

    file_path.write_text(
        "   \n\n",
        encoding="utf-8",
    )

    with pytest.raises(EmptyDocumentError):
        TXTExtractor().extract(file_path)


def test_invalid_text_encoding(tmp_path):

    file_path = tmp_path / "invalid.txt"

    file_path.write_bytes(b"\xff\xfe\xfd")

    with pytest.raises(ExtractionError):
        TXTExtractor().extract(file_path)


def test_missing_text_file(tmp_path):

    with pytest.raises(ExtractionError):
        TXTExtractor().extract(tmp_path / "nonexistent.txt")
