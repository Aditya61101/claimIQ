"""Measure compact JSON-RPC tool envelopes from official SDK stdio workflows."""

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from claimiq.extraction.structured import StructuredSubmission
from claimiq.mcp.extraction_contracts import ExtractionId
from claimiq.mcp.server import _input_schema, _without_titles
from pydantic import TypeAdapter

from fixtures.phase4.generate import (
    BILL_PAGES,
    LINES_PER_PAGE,
    bill_lines,
    generate_wording,
    materialize,
)
from test_mcp import client, ok
from test_mcp_extractions import bill_facts, logical, pdf_unit, setup


class EagerSubmission(ExtractionId, StructuredSubmission):
    """Counterfactual tool with all P0 models in its published input schema."""


def byte_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


class Measure:
    def __init__(self, conn):
        self.conn = conn
        self.calls = []

    async def call(self, name, **arguments):
        result = await self.conn.call_tool(name, arguments)
        assert not result.is_error, result.structured_content
        body = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        seq = len(self.calls) + 1
        request = byte_size(
            {
                "jsonrpc": "2.0",
                "id": seq,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        response = byte_size({"jsonrpc": "2.0", "id": seq, "result": body})
        mirror = byte_size(body) - byte_size(
            {key: value for key, value in body.items() if key != "content"}
        )
        self.calls.append((request, response, mirror))
        return result.structured_content

    def totals(self):
        return {
            "calls": len(self.calls),
            "request_bytes": sum(request for request, _, _ in self.calls),
            "response_bytes": sum(response for _, response, _ in self.calls),
            "largest": max(
                max(request, response) for request, response, _ in self.calls
            ),
            "text_mirror_bytes": sum(mirror for _, _, mirror in self.calls),
        }


async def import_(run, target, owner, name, kind):
    return await run.call(
        "import_document",
        target=target,
        target_id=owner,
        filename=name,
        document={"display_name": name, "document_type": kind},
    )


async def start(run, doc):
    result = await run.call("start_document_extraction", revision_id=doc["revision_id"])
    return result["extraction_id"]


async def finalize(run, key):
    return await run.call(
        "update_document_extraction", extraction_id=key, action="finalize"
    )


async def schema_and_currency(run, kind):
    await run.call("get_extraction_schema", document_type=kind)
    await run.call("get_currency", code="INR")


def cite(anchor, field, quote):
    return {
        "anchor": {
            "unit_id": anchor["unit_id"],
            "segment_id": anchor["segment_ids"][0],
        },
        "field_path": field,
        "quote": quote,
    }


async def small_bill(conn, inbox, claim):
    run = Measure(conn)
    path = inbox / "hospital-bill.txt"
    doc = await import_(run, "claim", claim, path.name, "HOSPITAL_BILL")
    key = await start(run, doc)
    await schema_and_currency(run, "HOSPITAL_BILL")
    raw = await run.call(
        "submit_extraction_raw",
        extraction_id=key,
        batch=logical(path.read_text(encoding="utf-8")),
    )
    await run.call(
        "submit_extraction_facts",
        extraction_id=key,
        facts=bill_facts(),
        evidence=[
            cite(
                raw["submitted"][0],
                "/reported_gross_minor",
                "Reported gross INR 2000.00",
            )
        ],
    )
    assert (await finalize(run, key))["state"] == "FINALIZED"
    readback = Measure(conn)
    await readback.call("get_extraction_raw", extraction_id=key, position=1)
    await readback.call("get_extraction_facts", extraction_id=key, view="full")
    return run.totals(), readback.totals()


def multi_page(number):
    lines = bill_lines(number)
    if number == BILL_PAGES:
        lines.append("Gross equals the sum of all listed charges: INR 12726.00")
    return pdf_unit(number, "\n".join(lines))


async def send_pages(run, key, numbers):
    receipt = await run.call(
        "submit_extraction_raw",
        extraction_id=key,
        batch={
            "units": [multi_page(number) for number in numbers],
        },
    )
    return receipt["submitted"]


async def submit_large_bill(run, key, maps):
    facts = {
        **bill_facts(),
        "invoice_number": "DEMO-ML",
        "reported_gross_minor": 1_272_600,
        "reported_paid_minor": None,
        "line_items": [],
    }
    evidence = []
    for mapping in maps:
        for line in bill_lines(mapping["position"]):
            index = len(facts["line_items"]) + 1
            description = line.split(" | ")[0]
            facts["line_items"].append(
                {
                    "line_id": f"service-{index}",
                    "original_description": description,
                    "reported_amount_minor": 10_000 + index * 10,
                }
            )
            evidence.append(
                cite(mapping, f"/line_items/{index - 1}/reported_amount_minor", line)
            )
    evidence.append(cite(maps[-1], "/reported_gross_minor", "INR 12726.00"))
    assert len(facts["line_items"]) == BILL_PAGES * LINES_PER_PAGE
    reply = await run.call(
        "submit_extraction_facts", extraction_id=key, facts=facts, evidence=evidence
    )
    assert reply["derived_line_sum_minor"] == 1_272_600
    assert (await finalize(run, key))["state"] == "FINALIZED"


async def large_bill(conn, claim):
    run = Measure(conn)
    doc = await import_(
        run, "claim", claim, "hospital-bill-multipage.pdf", "HOSPITAL_BILL"
    )
    key = await start(run, doc)
    await schema_and_currency(run, "HOSPITAL_BILL")
    maps = await send_pages(run, key, range(1, 4)) + await send_pages(
        run, key, range(4, 7)
    )
    await submit_large_bill(run, key, maps)
    readback = Measure(conn)
    await readback.call("get_extraction_raw", extraction_id=key, page={"limit": 6})
    await readback.call("get_extraction_facts", extraction_id=key, view="full")
    return key, run.totals(), readback.totals()


async def schedule(conn, policy):
    run = Measure(conn)
    if policy is None:
        destination = await run.call("prepare_document_inbox")
        path = Path(destination["inbox_path"]) / "policy-schedule.txt"
        doc = await run.call(
            "import_unassociated_document",
            filename=path.name,
            sha256=sha256(path.read_bytes()).hexdigest(),
            category="policy",
            document={"display_name": path.name, "document_type": "POLICY_SCHEDULE"},
        )
    else:
        doc = await import_(
            run, "policy_version", policy, "policy-schedule.txt", "POLICY_SCHEDULE"
        )
    key = await start(run, doc)
    await run.call("update_document_extraction", extraction_id=key, action="local")
    await schema_and_currency(run, "POLICY_SCHEDULE")
    (unit,) = (await run.call("get_extraction_raw", extraction_id=key, position=1))[
        "units"
    ]
    mapping = {"unit_id": unit["id"], "segment_ids": [unit["segments"][0]["id"]]}
    facts = {
        "document_type": "POLICY_SCHEDULE",
        "schema_version": 1,
        "insurer_name": "Sample Mutual",
        "policy_number": "DEMO-POL-10",
        "policyholder_name": "Morgan Sample",
        "coverage_start_date": "2026-01-01",
        "coverage_end_date_exclusive": "2027-01-01",
        "currency_code": "INR",
        "reported_sum_insured_minor": 50_000_000,
    }
    await run.call(
        "submit_extraction_facts",
        extraction_id=key,
        facts=facts,
        evidence=[cite(mapping, "/reported_sum_insured_minor", "INR 500000.00")],
    )
    assert (await finalize(run, key))["indexing_ready"]
    return run.totals()


async def wording(conn, policy):
    run = Measure(conn)
    doc = await import_(
        run, "policy_version", policy, "policy-wording.pdf", "POLICY_WORDING"
    )
    key = await start(run, doc)
    await run.call("update_document_extraction", extraction_id=key, action="local")
    await run.call("get_extraction_raw", extraction_id=key, position=1)
    assert (await finalize(run, key))["indexing_ready"]
    readback = Measure(conn)
    cursor = 0
    while cursor is not None:
        cursor = (
            await readback.call(
                "get_extraction_raw",
                extraction_id=key,
                page={"limit": 8, "offset": cursor},
            )
        )["next_offset"]
    return run.totals(), readback.totals()


async def discovery(conn):
    result = (await conn.list_tools()).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    current = result["tools"]
    eager = []
    for tool in current:
        if tool["name"] == "get_extraction_schema":
            continue
        if tool["name"] == "submit_extraction_facts":
            tool = {
                **tool,
                "inputSchema": _without_titles(
                    _input_schema(TypeAdapter(EagerSubmission))
                ),
            }
        eager.append(tool)
    return {
        "tools": len(current),
        "phase3_bytes": byte_size({"tools": current[:28]}),
        "all_bytes": byte_size(result),
        "eager_alternative_bytes": byte_size({"tools": eager}),
        "largest_tool_bytes": max(byte_size(tool) for tool in current),
        "extraction_tools_bytes": byte_size({"tools": current[28:]}),
    }


async def measure(root):
    output = {}
    async with client(root) as conn:
        inbox, claim, policy = await setup(conn, root)
        materialize(inbox)
        generate_wording(inbox / "policy-wording.pdf", pages=48)
        output["discovery"] = await discovery(conn)
        output["small_bill"], output["small_unused_readbacks"] = await small_bill(
            conn, inbox, claim
        )
        key, output["large_bill"], output["large_unused_readbacks"] = await large_bill(
            conn, claim
        )
        output["schedule"] = await schedule(conn, policy)
        output["unassociated_schedule"] = await schedule(conn, None)
        output["wording"], output["wording_full_readback"] = await wording(conn, policy)
        correction = await ok(conn, "reprocess_document_extraction", extraction_id=key)
        await send_pages(Measure(conn), correction["extraction_id"], range(1, 4))
    async with client(root) as conn:
        run = Measure(conn)
        (found,) = (await run.call("list_document_extractions", unfinished_only=True))[
            "items"
        ]
        key = found["extraction_id"]
        assert key == correction["extraction_id"]
        await run.call("get_document_extraction", extraction_id=key)
        await schema_and_currency(run, "HOSPITAL_BILL")
        prior = await run.call(
            "get_extraction_raw", extraction_id=key, view="anchors", page={"limit": 3}
        )
        maps = prior["anchors"] + await send_pages(run, key, range(4, 7))
        await submit_large_bill(run, key, maps)
        output["resumed_bill"] = run.totals()
    return output


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(asyncio.run(measure(Path(directory))), indent=2))
