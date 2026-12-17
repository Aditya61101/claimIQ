import subprocess
from unittest.mock import Mock

import pytest
from claimiq.core.config import Settings
from claimiq.core.exceptions import (
    OCRError,
    OCRTimeoutError,
    OCRUnavailableError,
)
from claimiq.extraction.raw.ocr import TesseractOCR
from PIL import Image


@pytest.fixture
def ocr(tmp_path):

    settings = Settings(
        data_dir=tmp_path,
        ocr_timeout_seconds=10,
    )

    return TesseractOCR(settings)


@pytest.fixture
def image():

    return Image.new(
        "RGB",
        (1000, 800),
        "white",
    )


def test_missing_tesseract(
    ocr,
    image,
    monkeypatch,
):

    monkeypatch.setattr(
        "shutil.which",
        lambda _: None,
    )

    with pytest.raises(OCRUnavailableError):
        ocr.extract_text(image)


def test_successful_ocr(
    ocr,
    image,
    monkeypatch,
):

    monkeypatch.setattr(
        "shutil.which",
        lambda _: "tesseract",
    )

    runner = Mock(
        return_value=subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="Bill amount: ₹15000".encode(),
            stderr=b"",
        )
    )

    monkeypatch.setattr(
        "claimiq.extraction.raw.ocr.run_bounded",
        runner,
    )

    result = ocr.extract_text(image)

    assert result == "Bill amount: ₹15000"

    kwargs = runner.call_args.kwargs

    assert kwargs["timeout"] == 10
    assert kwargs["output_limit"] == 128 * 1024
    assert isinstance(kwargs["input"], bytes)


def test_ocr_timeout(
    ocr,
    image,
    monkeypatch,
):

    monkeypatch.setattr(
        "shutil.which",
        lambda _: "tesseract",
    )

    runner = Mock(
        side_effect=subprocess.TimeoutExpired(
            cmd="tesseract",
            timeout=10,
        )
    )

    monkeypatch.setattr(
        "claimiq.extraction.raw.ocr.run_bounded",
        runner,
    )

    with pytest.raises(OCRTimeoutError):
        ocr.extract_text(image)


def test_ocr_failure(
    ocr,
    image,
    monkeypatch,
):

    monkeypatch.setattr(
        "shutil.which",
        lambda _: "tesseract",
    )

    runner = Mock(
        return_value=subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=b"",
            stderr=b"OCR failed",
        )
    )

    monkeypatch.setattr(
        "claimiq.extraction.raw.ocr.run_bounded",
        runner,
    )

    with pytest.raises(OCRError):
        ocr.extract_text(image)


@pytest.mark.parametrize("output", [b"x" * (128 * 1024 + 1), b"\xff"])
def test_ocr_rejects_oversized_or_invalid_output(ocr, image, monkeypatch, output):
    monkeypatch.setattr("shutil.which", lambda _: "tesseract")
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=output))
    monkeypatch.setattr("claimiq.extraction.raw.ocr.run_bounded", runner)
    with pytest.raises(OCRError):
        ocr.extract_text(image)
    assert runner.call_args.kwargs["output_limit"] == 128 * 1024
