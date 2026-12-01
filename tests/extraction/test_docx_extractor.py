import pytest
from claimiq.core.exceptions import (
    EmptyDocumentError,
    ExtractionError,
)
from claimiq.extraction.contracts import DocumentFormat
from claimiq.extraction.raw.docx_extractor import (
    DOCXExtractor,
)
from docx import Document


def test_extract_paragraphs(tmp_path):

    file_path = tmp_path / "policy.docx"

    document = Document()

    document.add_paragraph("Health Insurance Policy")
    document.add_paragraph("Sum insured: ₹5,00,000")

    document.save(file_path)

    result = DOCXExtractor().extract(file_path)

    assert result.document_format == DocumentFormat.DOCX

    assert len(result.segments) == 2

    assert result.full_text == "Health Insurance Policy\n\nSum insured: ₹5,00,000"


def test_extract_table(tmp_path):

    file_path = tmp_path / "policy.docx"

    document = Document()

    table = document.add_table(rows=2, cols=2)

    table.cell(0, 0).text = "Benefit"
    table.cell(0, 1).text = "Limit"

    table.cell(1, 0).text = "Room rent"
    table.cell(1, 1).text = "₹5,000"

    document.save(file_path)

    result = DOCXExtractor().extract(file_path)

    assert result.full_text == "Benefit | Limit\nRoom rent | ₹5,000"


def test_preserve_document_order(tmp_path):

    file_path = tmp_path / "policy.docx"

    document = Document()

    document.add_paragraph("Before table")

    table = document.add_table(rows=1, cols=2)

    table.cell(0, 0).text = "Co-payment"
    table.cell(0, 1).text = "10%"

    document.add_paragraph("After table")

    document.save(file_path)

    result = DOCXExtractor().extract(file_path)

    assert len(result.segments) == 3

    assert result.segments[0].text == "Before table"

    assert result.segments[1].text == "Co-payment | 10%"

    assert result.segments[2].text == "After table"


def test_docx_does_not_invent_page_numbers(tmp_path):

    file_path = tmp_path / "policy.docx"

    document = Document()

    document.add_paragraph("Policy conditions")

    document.save(file_path)

    result = DOCXExtractor().extract(file_path)

    assert result.page_count is None

    assert all(segment.page_number is None for segment in result.segments)


def test_empty_docx(tmp_path):

    file_path = tmp_path / "empty.docx"

    Document().save(file_path)

    with pytest.raises(EmptyDocumentError):
        DOCXExtractor().extract(file_path)


def test_corrupted_docx(tmp_path):

    file_path = tmp_path / "corrupted.docx"

    file_path.write_text(
        "This is not a DOCX file",
        encoding="utf-8",
    )

    with pytest.raises(ExtractionError):
        DOCXExtractor().extract(file_path)
