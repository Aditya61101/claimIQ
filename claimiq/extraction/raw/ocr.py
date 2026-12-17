import re
import shutil
import subprocess
from pathlib import Path

import cv2
from PIL import Image

from claimiq.core.config import Settings, get_settings
from claimiq.core.exceptions import (
    OCRError,
    OCRTimeoutError,
    OCRUnavailableError,
)
from claimiq.core.subprocesses import OutputLimitError, run_bounded
from claimiq.extraction.raw.image_preprocessing import (
    preprocess_image_for_ocr,
)
from claimiq.extraction.types import MAX_UNIT_BYTES


class TesseractOCR:
    """Shared local OCR engine for images and PDF pages."""

    def __init__(
        self,
        settings: Settings | None = None,
    ) -> None:

        self.settings = settings if settings is not None else get_settings()

    def _resolve_executable(self) -> str:

        if self.settings.tesseract_cmd:
            path = Path(self.settings.tesseract_cmd).expanduser()

            if not path.is_absolute() or not path.is_file():
                raise OCRUnavailableError("Configured Tesseract executable is invalid")

            return str(path)

        executable = shutil.which("tesseract")

        if executable is None:
            raise OCRUnavailableError(
                "Tesseract OCR is not installed or available in PATH"
            )

        return executable

    def extract_text(
        self,
        image: Image.Image,
    ) -> str:

        executable = self._resolve_executable()

        language = self.settings.ocr_language

        if not re.fullmatch(
            r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*",
            language,
        ):
            raise OCRError("Invalid OCR language configuration")

        processed = preprocess_image_for_ocr(
            image=image,
            max_dimension=(self.settings.ocr_max_image_dimension),
        )

        success, encoded = cv2.imencode(
            ".png",
            processed,
        )

        if not success:
            raise OCRError("Unable to encode image for OCR")

        command = [
            executable,
            "stdin",
            "stdout",
            "-l",
            language,
            "--psm",
            "3",
        ]

        try:
            result = run_bounded(
                command,
                input=encoded.tobytes(),
                timeout=self.settings.ocr_timeout_seconds,
                output_limit=MAX_UNIT_BYTES,
            )

        except subprocess.TimeoutExpired as exc:
            raise OCRTimeoutError("OCR processing exceeded its timeout") from exc

        except OutputLimitError as exc:
            raise OCRError("OCR output exceeds the source unit limit") from exc

        except FileNotFoundError as exc:
            raise OCRUnavailableError(
                "Tesseract executable could not be found"
            ) from exc

        except OSError as exc:
            raise OCRError("Unable to execute Tesseract OCR") from exc

        if result.returncode != 0:
            raise OCRError(f"Tesseract failed with exit code {result.returncode}")

        if len(result.stdout) > MAX_UNIT_BYTES:
            raise OCRError("OCR output exceeds the source unit limit")
        try:
            return result.stdout.decode("utf-8", errors="strict").strip()
        except UnicodeError as exc:
            raise OCRError("OCR output is not valid Unicode") from exc
