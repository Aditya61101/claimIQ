import pytest
from claimiq.core.exceptions import (
    ClaimIQError,
    ConfigurationError,
    EmptyDocumentError,
    ErrorCode,
    ExtractionError,
    InitializationError,
    OCRError,
    OCRTimeoutError,
    OCRUnavailableError,
    StorageError,
    UnsupportedDocumentError,
)


@pytest.mark.parametrize(
    ("exception_class", "code"),
    [
        (ClaimIQError, "application_error"),
        (ConfigurationError, "configuration_error"),
        (InitializationError, "initialization_error"),
        (ExtractionError, "extraction_error"),
        (UnsupportedDocumentError, "unsupported_document"),
        (EmptyDocumentError, "empty_document"),
        (OCRError, "ocr_error"),
        (OCRTimeoutError, "ocr_timeout"),
        (OCRUnavailableError, "ocr_unavailable"),
    ],
)
def test_public_error_omits_diagnostic_arguments_and_cause(exception_class, code):
    diagnostic = "private diagnostic text"
    with pytest.raises(exception_class) as error:
        try:
            raise OSError("absolute path and patient details")
        except OSError as cause:
            raise exception_class(diagnostic) from cause

    assert str(error.value) == diagnostic
    assert isinstance(error.value.__cause__, OSError)
    with pytest.raises(AttributeError):
        error.value.public_message = diagnostic
    public = error.value.to_public_error()
    assert set(public) == {"code", "message"}
    assert public["code"] == code
    assert public["message"]
    assert diagnostic not in public["message"]
    assert "patient details" not in public["message"]


def test_storage_exception_has_safe_default():
    error = StorageError()
    assert error.to_public_error() == {
        "code": "storage_error",
        "message": "ClaimIQ could not complete the storage operation.",
    }
    assert str(error) == error.to_public_error()["message"]


@pytest.mark.parametrize(
    "code",
    [
        ErrorCode.INVALID_SOURCE,
        ErrorCode.FILE_TOO_LARGE,
        ErrorCode.INVALID_STORAGE_REFERENCE,
        ErrorCode.MANAGED_FILE_NOT_FOUND,
    ],
)
def test_storage_public_errors_use_allowlisted_messages(code, tmp_path):
    diagnostic = str(tmp_path / "private.txt")
    error = StorageError(code)
    error.args = (diagnostic,)
    error.__cause__ = OSError(diagnostic)
    assert error.to_public_error() == {"code": code.value, "message": str(error)}
    assert diagnostic not in str(error)
