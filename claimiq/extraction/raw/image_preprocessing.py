import cv2
import numpy as np
from PIL import Image, ImageOps


def preprocess_image_for_ocr(
    image: Image.Image,
    max_dimension: int = 4000,
) -> np.ndarray:
    """Prepare an image for local OCR."""

    # Correct orientation using EXIF metadata.
    image = ImageOps.exif_transpose(image)

    # Flatten transparent images against a white background.
    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
        rgba = image.convert("RGBA")

        background = Image.new(
            "RGBA",
            rgba.size,
            "white",
        )

        image = Image.alpha_composite(
            background,
            rgba,
        ).convert("RGB")

    # Convert to grayscale.
    gray = np.array(image.convert("L"))

    height, width = gray.shape
    longest_side = max(height, width)

    # Enlarge small images or reduce oversized images.
    target_dimension = min(
        max_dimension,
        max(longest_side, 1600),
    )

    if target_dimension != longest_side:
        scale = target_dimension / longest_side

        target_width = max(1, round(width * scale))
        target_height = max(1, round(height * scale))

        interpolation = cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA

        gray = cv2.resize(
            gray,
            (target_width, target_height),
            interpolation=interpolation,
        )

    # Contrast normalization.
    gray = (
        cv2.normalize(
            gray,
            None,
            alpha=0,
            beta=255,
            norm_type=cv2.NORM_MINMAX,
        )
        if gray.min() != gray.max()
        else gray
    )

    # Reduce image noise.
    gray = cv2.GaussianBlur(
        gray,
        (3, 3),
        0,
    )

    return gray
