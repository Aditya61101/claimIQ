"""Bound JSON encoding of tool arguments and results."""

import json
from io import StringIO

DEFAULT_ARGUMENT_BYTES = 2 * 1024 * 1024
DEFAULT_RESULT_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 48


class WireLimit(ValueError):
    """The JSON representation cannot fit its encoded byte budget."""


def encode_arguments(
    arguments: object, limit: int, *, ascii_only: bool, compact: bool
) -> str:
    # First bound depth, scalar sizes and a lower bound on encoded bytes.
    # This prevents the encoder from allocating an arbitrarily large scalar
    # or traversing deeply nested or cyclic Python input.
    remaining = limit

    def visit(value, depth):
        nonlocal remaining
        if depth > MAX_JSON_DEPTH:
            raise ValueError("JSON nesting limit.")
        remaining -= 1
        if remaining < 0:
            raise WireLimit()
        if isinstance(value, str):
            if len(value) > remaining:
                raise WireLimit()
            remaining -= len(value.encode("utf-8"))
            if remaining < 0:
                raise WireLimit()
        elif isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("JSON keys must be strings.")
                visit(key, depth + 1)
                visit(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item, depth + 1)
        elif value is not None and not isinstance(value, (bool, int, float)):
            raise ValueError("Unsupported JSON value.")

    visit(arguments, 0)
    encoder = json.JSONEncoder(
        ensure_ascii=ascii_only,
        allow_nan=False,
        separators=(",", ":") if compact else None,
    )
    with StringIO() as output:
        remaining = limit
        for piece in encoder.iterencode(arguments):
            remaining -= len(piece.encode("utf-8"))
            if remaining < 0:
                raise WireLimit()
            output.write(piece)
        return output.getvalue()
