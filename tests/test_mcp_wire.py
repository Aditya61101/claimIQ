import json

import pytest
from claimiq.mcp import server
from claimiq.mcp.wire import MAX_JSON_DEPTH, WireLimit, encode_arguments
from pydantic import TypeAdapter

from mcp import types


@pytest.mark.parametrize("ascii_only", [False, True])
@pytest.mark.parametrize("compact", [False, True])
def test_wire_encoding_preserves_existing_size_semantics(ascii_only, compact):
    data = {"text": "Café ₹ 🩺", "values": [1, True, None]}
    expected = json.dumps(
        data,
        ensure_ascii=ascii_only,
        separators=(",", ":") if compact else None,
    )
    size = len(expected.encode("utf-8"))
    encoded = encode_arguments(data, size, ascii_only=ascii_only, compact=compact)
    assert encoded == expected
    with pytest.raises(WireLimit):
        encode_arguments(data, size - 1, ascii_only=ascii_only, compact=compact)


def test_wire_limits_reject_large_scalars_and_deep_input():
    with pytest.raises(WireLimit):
        encode_arguments({"text": "x" * 1024}, 32, ascii_only=True, compact=True)
    nested = {}
    for _ in range(MAX_JSON_DEPTH + 1):
        nested = {"child": nested}
    with pytest.raises(ValueError):
        encode_arguments(nested, 4096, ascii_only=True, compact=True)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "\ud800"])
def test_wire_rejects_invalid_json_values(value):
    with pytest.raises(ValueError):
        encode_arguments({"value": value}, 1024, ascii_only=True, compact=True)


def test_legacy_tool_result_ceiling_is_safe(monkeypatch):
    monkeypatch.setattr(server, "DEFAULT_RESULT_BYTES", 64)
    payload = {"text": "private" * 100}
    entry = server.Tool(
        metadata=types.Tool(name="legacy", input_schema={"type": "object"}),
        arguments=TypeAdapter(dict),
        output=TypeAdapter(dict[str, str]),
        handler=lambda *_: payload,
        input_limit=None,
        output_limit=None,
        validation_schema={},
        error_actions={},
    )
    result = entry.call(None, {})
    assert result.is_error
    assert "policy_query_limit" in str(result)
    assert "private" not in str(result)
