"""Host-facing validation must preserve a pending task on rejected submissions."""

import asyncio
from copy import deepcopy

from test_mcp import client, error, ok
from test_reimbursement_workflow import assessment, quick, scenario_answer


def test_nested_and_semantic_rejections_preserve_pending_task(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            await ok(conn, "initialize_workspace")
            request = quick()
            run = await ok(
                conn,
                "start_evaluation",
                workflow=request["workflow"],
                reimbursement=request["request"],
            )
            identifier = run["evaluation"]["id"]

            async def pending():
                return (await ok(conn, "get_pending_task", evaluation_id=identifier))[
                    "task"
                ]

            def arguments(task, answer):
                return {
                    "evaluation_id": identifier,
                    "task_id": task["request"]["task_id"],
                    "reimbursement_response": answer,
                }

            task = await pending()
            await ok(
                conn,
                "submit_task_response",
                **arguments(task, scenario_answer(task)),
            )
            task = await pending()
            accounting = await ok(
                conn, "get_pending_task", evaluation_id=identifier, section="accounting"
            )
            valid = assessment(
                task,
                accounting["task"]["default_accounting_id"],
                claim_ref="invoice",
                policy_ref="terms",
            )
            invalid = deepcopy(valid)
            del invalid["response"]["data"]["task_type"]
            result = await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **arguments(task, invalid),
            )
            assert result["details"][0]["category"] == "union_tag_not_found"
            assert await pending() == task

            cases = (
                ("invalid_blocker_placement", "financial_after"),
                ("named_basis_dependency", "depends_on"),
                ("policy_evidence_required", "cohort_evidence[0]"),
                ("financial_finding_policy_required", "findings[0].evidence"),
            )
            for category, suffix in cases:
                invalid = deepcopy(valid)
                data = invalid["response"]["data"]
                if category == "invalid_blocker_placement":
                    data["findings"][1].update(
                        status="UNKNOWN", financial_after=["cap"]
                    )
                    del data["findings"][1]["applies"]
                elif category == "named_basis_dependency":
                    data["proposals"][0].update(
                        basis="NAMED_OUTPUT", basis_operation="another-operation"
                    )
                elif category == "policy_evidence_required":
                    data["proposals"][0].update(
                        cohort_complete=True, cohort_evidence=["invoice"]
                    )
                else:
                    data["findings"][0]["evidence"] = ["invoice"]
                result = await error(
                    conn,
                    "submit_task_response",
                    "domain_invalid",
                    **arguments(task, invalid),
                )
                detail = result["details"][0]
                assert detail["category"] == category
                assert detail["path"].endswith(suffix)
                assert "Synthetic invoice." not in str(result)
                assert await pending() == task

            completed = await ok(conn, "submit_task_response", **arguments(task, valid))
            assert completed["evaluation"]["status"] == "COMPLETED"
            retried = await ok(conn, "submit_task_response", **arguments(task, valid))
            assert retried["evaluation"]["id"] == identifier
            result = await ok(conn, "get_evaluation_result", evaluation_id=identifier)
            assert result["result"]["outcome"] == "CONDITIONAL"

    asyncio.run(scenario())


def test_compiler_structure_rejected_before_acceptance(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            await ok(conn, "initialize_workspace")
            request = quick(2)
            run = await ok(
                conn,
                "start_evaluation",
                workflow=request["workflow"],
                reimbursement=request["request"],
            )
            identifier = run["evaluation"]["id"]

            async def pending():
                return (await ok(conn, "get_pending_task", evaluation_id=identifier))[
                    "task"
                ]

            def arguments(task, answer):
                return {
                    "evaluation_id": identifier,
                    "task_id": task["request"]["task_id"],
                    "reimbursement_response": answer,
                }

            task = await pending()
            await ok(
                conn,
                "submit_task_response",
                **arguments(task, scenario_answer(task)),
            )
            task = await pending()
            accounting = await ok(
                conn, "get_pending_task", evaluation_id=identifier, section="accounting"
            )
            valid = assessment(
                task,
                accounting["task"]["default_accounting_id"],
                claim_ref="invoice",
                policy_ref="terms",
            )
            rows = await ok(
                conn, "get_pending_task", evaluation_id=identifier, section="expenses"
            )
            first, second = [row["id"] for row in rows["task"]["items"]]

            for category in (
                "economic_occurrence_dependency_conflict",
                "named_basis_target_mismatch",
                "classification_expense_target_required",
                "ambiguous_economic_occurrence",
                "conflicting_financial_completeness",
            ):
                invalid = deepcopy(valid)
                data = invalid["response"]["data"]
                cap = data["proposals"][0]
                if category == "economic_occurrence_dependency_conflict":
                    data["proposals"].append(
                        {**cap, "id": "cap-copy", "depends_on": ["cap"]}
                    )
                elif category == "named_basis_target_mismatch":
                    cap["targets"] = [first]
                    data["proposals"].append(
                        {
                            "id": "share",
                            "kind": "COPAY",
                            "obligation": "share",
                            "event": "stay",
                            "targets": [second],
                            "basis": "NAMED_OUTPUT",
                            "basis_operation": "cap",
                            "depends_on": ["cap"],
                            "patient_share": {"numerator": 1, "denominator": 10},
                            "policy_evidence": ["terms"],
                            "claim_evidence": ["invoice"],
                        }
                    )
                elif category == "ambiguous_economic_occurrence":
                    common = {
                        "event": "stay",
                        "targets": cap["targets"],
                        "basis": "CURRENT_ELIGIBLE",
                        "policy_evidence": ["terms"],
                        "claim_evidence": ["invoice"],
                    }
                    data["proposals"].extend(
                        [
                            {
                                **common,
                                "id": "a-deductible",
                                "kind": "DEDUCTIBLE",
                                "obligation": "first-obligation",
                                "occurrence": "CLAIM",
                                "amount": {
                                    "amount_minor": 1001,
                                    "currency_code": "INR",
                                },
                            },
                            {
                                **common,
                                "id": "b-share",
                                "kind": "COPAY",
                                "obligation": "second-obligation",
                                "patient_share": {"numerator": 1, "denominator": 10},
                            },
                            {
                                **common,
                                "id": "c-share",
                                "kind": "COPAY",
                                "obligation": "first-obligation",
                                "patient_share": {"numerator": 1, "denominator": 10},
                            },
                        ]
                    )
                elif category == "conflicting_financial_completeness":
                    data["findings"].append(
                        {
                            "id": "incomplete-terms",
                            "subject": "FINANCIAL_COMPLETENESS",
                            "status": "ESTABLISHED",
                            "targets": ["claim"],
                            "evidence": ["terms"],
                            "applies": False,
                            "conclusion": "The financial terms are incomplete.",
                        }
                    )
                else:
                    data["findings"].append(
                        {
                            "id": "classification",
                            "subject": "CLASSIFICATION",
                            "status": "ESTABLISHED",
                            "targets": ["claim"],
                            "category": "PROCEDURE",
                            "evidence": ["invoice"],
                            "conclusion": "Synthetic service category.",
                        }
                    )
                result = await error(
                    conn,
                    "submit_task_response",
                    "domain_invalid",
                    **arguments(task, invalid),
                )
                assert result["details"][0]["category"] == category
                assert await pending() == task

            completed = await ok(conn, "submit_task_response", **arguments(task, valid))
            assert completed["evaluation"]["status"] == "COMPLETED"
            result = await ok(conn, "get_evaluation_result", evaluation_id=identifier)
            assert result["result"]["outcome"] == "CONDITIONAL"

    asyncio.run(scenario())
