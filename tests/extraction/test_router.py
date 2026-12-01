import pytest
from claimiq.core.config import Settings
from claimiq.core.exceptions import (
    EmptyDocumentError,
    ExtractionError,
    UnsupportedDocumentError,
)
from claimiq.extraction import (
    DocumentFormat,
    ExtractionRouter,
)


@pytest.fixture
def router(tmp_path):

    return ExtractionRouter(Settings(data_dir=tmp_path))


def test_supported_extensions(router):

    assert set(router.supported_extensions) == {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".docx",
        ".txt",
    }


def test_route_text_file(
    router,
    tmp_path,
):

    path = tmp_path / "policy.txt"

    path.write_text(
        "Policy conditions",
        encoding="utf-8",
    )

    result = router.extract(path)

    assert result.document_format == DocumentFormat.TXT


def test_uppercase_extension(
    router,
    tmp_path,
):

    path = tmp_path / "policy.TXT"

    path.write_text(
        "Policy conditions",
        encoding="utf-8",
    )

    result = router.extract(path)

    assert result.document_format == DocumentFormat.TXT


def test_string_path(
    router,
    tmp_path,
):

    path = tmp_path / "policy.txt"

    path.write_text(
        "Policy conditions",
        encoding="utf-8",
    )

    result = router.extract(str(path))

    assert result.has_text


def test_unsupported_format(
    router,
    tmp_path,
):

    path = tmp_path / "policy.xlsx"

    path.write_bytes(b"sample")

    with pytest.raises(UnsupportedDocumentError):
        router.extract(path)


def test_missing_file(
    router,
    tmp_path,
):

    with pytest.raises(ExtractionError):
        router.extract(tmp_path / "missing.pdf")


def test_directory_rejected(
    router,
    tmp_path,
):

    with pytest.raises(ExtractionError):
        router.extract(tmp_path)


def test_empty_file(
    router,
    tmp_path,
):

    path = tmp_path / "empty.txt"

    path.write_text(
        "",
        encoding="utf-8",
    )

    with pytest.raises(EmptyDocumentError):
        router.extract(path)
