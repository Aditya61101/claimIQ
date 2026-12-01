import numpy as np
from claimiq.extraction.raw.image_preprocessing import (
    preprocess_image_for_ocr,
)
from PIL import Image


def test_grayscale_output():

    image = Image.new(
        "RGB",
        (800, 600),
        "white",
    )

    result = preprocess_image_for_ocr(image)

    assert result.ndim == 2
    assert result.dtype == np.uint8


def test_small_image_is_enlarged():

    image = Image.new(
        "RGB",
        (400, 200),
        "white",
    )

    result = preprocess_image_for_ocr(image)

    assert result.shape == (800, 1600)


def test_large_image_is_bounded():

    image = Image.new(
        "RGB",
        (5000, 2500),
        "white",
    )

    result = preprocess_image_for_ocr(
        image,
        max_dimension=2000,
    )

    assert result.shape == (1000, 2000)


def test_transparent_image_background():

    image = Image.new(
        "RGBA",
        (800, 800),
        (0, 0, 0, 0),
    )

    result = preprocess_image_for_ocr(image)

    assert result[0, 0] == 255


def test_aspect_ratio_preserved():

    image = Image.new(
        "RGB",
        (1000, 500),
        "white",
    )

    result = preprocess_image_for_ocr(image)

    height, width = result.shape

    assert width / height == 2
