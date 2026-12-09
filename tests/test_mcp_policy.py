import asyncio
import json
import os
import runpy
import signal
from datetime import date
from uuid import uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.models import Policy
from claimiq.services.contracts import PeriodInput, PolicyInput
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

from installed_policy_mcp_smoke import (
    FIXTURES,
    INSPECT,
    PREPARE,
    Run,
    intake,
    proposal,
    scenario,
)
from installed_policy_refinement_smoke import scenario as refinement_scenario
from test_mcp import client


def test_policy_workflows_over_stdio(tmp_path):
    print(json.dumps(asyncio.run(scenario(tmp_path)), indent=2))


def test_policy_refinements_over_stdio(tmp_path):
    print(json.dumps(asyncio.run(refinement_scenario(tmp_path)), indent=2))


def test_policy_period_discovery_over_stdio(tmp_path):
    async def exercise():
        run = Run()
        root = tmp_path / "workspace"
        async with client(root) as conn:
            run.client = conn
            await run.call("initialize_workspace")
            with create_application(Settings(data_dir=root)) as app:
                policies = app.services.policies

                def period(year):
                    return PeriodInput(
                        start_date=date(year, 1, 1),
                        end_date_exclusive=date(year + 1, 1, 1),
                        currency_code="INR",
                    )

                def register(label):
                    return policies.register(
                        PolicyInput(
                            display_name=label,
                            insurer_name="Synthetic insurer",
                            period=period(2026),
                        )
                    )

                registration = register("First policy")
                renewals = [
                    policies.renew(registration.policy.id, period(year))
                    for year in (2027, 2028)
                ]
                other = register("Other policy")
                policies.archive(registration.policy.id)
                # Registration creates a period, but the schema allows empty policies.
                with app.database.transaction() as session:
                    empty = Policy(display_name="Empty policy", insurer_name="Sample")
                    session.add(empty)
                    session.flush()
                    empty_id = str(empty.id)

            inspection = next(
                tool for tool in (await conn.list_tools()).tools if tool.name == INSPECT
            )
            policy_id = str(registration.policy.id)
            args = {"action": "policy_periods", "policy_id": policy_id}
            assert inspection.annotations.read_only_hint
            validator = Draft202012Validator(
                inspection.input_schema, format_checker=FormatChecker()
            )
            validator.validate(args)
            result_schema = (
                await run.call(INSPECT, action="contract", name="inspect_result")
            )["json_schema"]
            expected = [
                record.period.model_dump(mode="json")
                for record in (registration, *renewals)
            ]
            full = await run.call(INSPECT, **args)
            Draft202012Validator(result_schema).validate(full)
            assert full == {"items": expected, "next_offset": None}
            first = await run.call(INSPECT, **args, limit=2)
            assert first == {"items": expected[:2], "next_offset": 2}
            assert await run.call(
                INSPECT, **args, limit=2, offset=first["next_offset"]
            ) == {"items": expected[2:], "next_offset": None}
            for query in ({**args, "offset": 3}, {**args, "policy_id": empty_id}):
                assert await run.call(INSPECT, **query) == {
                    "items": [],
                    "next_offset": None,
                }
            assert (
                await run.call(INSPECT, **{**args, "policy_id": str(other.policy.id)})
            )["items"] == [other.period.model_dump(mode="json")]
            missing_id = str(uuid4())
            missing = await run.call(
                INSPECT, **{**args, "policy_id": missing_id}, error="not_found"
            )
            assert missing_id not in json.dumps(missing)
            for bad in (
                {"policy_id": "DO_NOT_ECHO"},
                {"period_id": policy_id},
                {"limit": 13},
                {"limit": "1"},
                {"offset": -1},
                {"offset": True},
            ):
                with pytest.raises(ValidationError):
                    validator.validate({**args, **bad})
                error = await run.call(
                    INSPECT, **{**args, **bad}, error="domain_invalid"
                )
                assert "DO_NOT_ECHO" not in json.dumps(error)

    asyncio.run(exercise())


def test_policy_workspace_sharing_fails_closed(tmp_path):
    async def exercise():
        async with client(tmp_path, demo=False) as conn:
            for tool in (INSPECT, PREPARE):
                result = await conn.call_tool(tool, {"private": "DO_NOT_ECHO"})
                assert result.is_error
                assert (
                    result.structured_content["error"]["code"] == "configuration_error"
                )
                assert "DO_NOT_ECHO" not in result.content[0].text

    asyncio.run(exercise())


def test_policy_worker_cancellation_and_lost_reply_recover_over_stdio(tmp_path):
    root = tmp_path / "workspace"
    paused, release = tmp_path / "paused", tmp_path / "release"
    committed, pid = tmp_path / "committed", tmp_path / "pid"
    code = f"""
import os
import time
from pathlib import Path
from claimiq.mcp.server import main
from claimiq.services import policy_intelligence as prep

Path({str(pid)!r}).write_text(str(os.getpid()))
original_prepare = prep.prepare
original_submit = prep.PolicyIntelligenceService.submit

def pause_local(*args, **kwargs):
    if not kwargs:
        Path({str(paused)!r}).touch()
        deadline = time.monotonic() + 30
        while not Path({str(release)!r}).is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError("Local preparation test did not release")
            time.sleep(0.05)
    return original_prepare(*args, **kwargs)

def lose_reply(self, generation_id, batch):
    result = original_submit(self, generation_id, batch)
    Path({str(committed)!r}).touch()
    time.sleep(30)
    return result

prep.prepare = pause_local
prep.PolicyIntelligenceService.submit = lose_reply
main()
"""

    async def wait(marker):
        async with asyncio.timeout(15):
            while not marker.is_file():
                await asyncio.sleep(0.05)

    async def exercise():
        run = Run()
        async with client(root, code=code, mode="legacy") as conn:
            run.client = conn
            await run.call("initialize_workspace")
            await run.call("prepare_document_inbox")
            inbox = root / "inbox"
            runpy.run_path(str(FIXTURES))["materialize"](inbox)
            _, extraction = await intake(run, inbox, "wording.pdf", "POLICY_WORDING")
            local = asyncio.create_task(
                conn.call_tool(
                    PREPARE,
                    {
                        "action": "start",
                        "strategy": "LOCAL",
                        "extraction_id": extraction,
                        "operation_key": "paused-local",
                    },
                )
            )
            try:
                await wait(paused)
                work = await run.call(
                    INSPECT,
                    action="generations",
                    extraction_id=extraction,
                    unfinished_only=True,
                )
                local_id = work["items"][0]["id"]
                local.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await local
                assert (
                    await run.call(PREPARE, action="cancel", generation_id=local_id)
                )["state"] == "CANCELLED"
            finally:
                release.touch()

            host = await run.call(
                PREPARE,
                action="start",
                strategy="HOST",
                extraction_id=extraction,
                operation_key="lost-reply",
            )
            batch = {
                "action": "submit",
                "generation_id": host["id"],
                "batch_key": "first",
                "expected_edit_revision": 0,
                "chunks": [proposal(host["next_block"])],
            }
            late = asyncio.create_task(conn.call_tool(PREPARE, batch))
            try:
                await wait(committed)
                accepted = await run.call(
                    INSPECT,
                    action="receipt",
                    generation_id=host["id"],
                    batch_key="first",
                )
            finally:
                late.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await late
                os.kill(int(pid.read_text()), signal.SIGTERM)

        async with client(root) as conn:
            run.client = conn
            cancelled = await run.call(
                INSPECT, action="generation", generation_id=local_id
            )
            assert cancelled["state"] == "CANCELLED" and cancelled["chunk_count"] == 0
            status = await run.call(
                INSPECT, action="generation", generation_id=host["id"]
            )
            assert (
                status["edit_revision"] == 1
                and status["next_block"] == accepted["next_block"]
            )
            assert await run.call(PREPARE, **batch) == accepted
            assert (
                await run.call(INSPECT, action="receipts", generation_id=host["id"])
            )["items"] == [accepted]

    asyncio.run(exercise())
