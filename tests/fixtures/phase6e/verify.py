"""Run the held-out references over actual stdio in an isolated synthetic workspace."""

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import claimiq
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.evaluation.reimbursement.durable_contracts import size
from claimiq.services.common import DomainError

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[2]
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
from prepare import ADMISSION, DISCHARGE, setup_managed  # noqa: E402
from reference.cases import CASES  # noqa: E402
from reference_answers import (  # noqa: E402
    WORKFLOW,
    envelope,
    policy_answer,
    quick_request,
    user_answers,
)

from installed_reimbursement_mcp_smoke import server  # noqa: E402


def call_result(wire, name, **arguments):
    body, byte_count = wire.rpc("tools/call", {"name": name, "arguments": arguments})
    payload = body["structuredContent"]
    assert json.loads(body["content"][0]["text"]) == payload
    return payload, body.get("isError", False), byte_count


def tool_details(wire, key, section):
    cursor, rows = None, []
    while True:
        page = wire.call(
            "get_pending_task",
            evaluation_id=key,
            section=section,
            offset=cursor or 0,
            limit=100,
        )["task"]
        rows.extend(page["items"])
        cursor = page.get("next_offset")
        if cursor is None:
            return rows


def _probe(wire, case, key, task, data, account, prepared):
    if case["key"] == "M08":
        foreign = next(
            item["record"]["evidence_ref"]
            for item in task["evidence"]
            if item["kind"] == "POLICY"
            and item["record"]["scope"]["manifest_id"]
            == prepared.scopes[1]["manifest_id"]
        )
        bad = envelope(task, data)
        bad["response"]["follow_up"] = [
            {
                "action": "replay",
                "request": {
                    "scope": prepared.scopes[0],
                    "evidence_ref": foreign,
                },
            }
        ]
        payload, rejected, _ = call_result(
            wire,
            "submit_task_response",
            evaluation_id=key,
            task_id=task["request"]["task_id"],
            reimbursement_response=bad,
        )
        if not rejected or payload["error"]["code"] != "domain_invalid":
            raise AssertionError(
                "Foreign signed slice was not rejected in the other scope."
            )
        return {"foreign_signed_slice": payload["error"]["code"]}
    if case["key"] == "M01":
        defaults = wire.call(
            "get_pending_task", evaluation_id=key, section="accounting"
        )["task"]
        invalid_cap = dict(
            data["proposals"][-1], accounting_id=defaults["default_accounting_id"]
        )
        invalid = dict(data, proposals=[*data["proposals"][:-1], invalid_cap])
        payload, rejected, _ = call_result(
            wire,
            "submit_task_response",
            evaluation_id=key,
            task_id=task["request"]["task_id"],
            reimbursement_response=envelope(task, invalid),
        )
        assert rejected and payload["error"]["code"] == "domain_invalid"
        assert defaults["default_accounting_id"] != account
        return {
            "explicit_cutoff_with_default_id": payload["error"]["code"],
            "default_view_keys": sorted(defaults),
            "server_issued_id_used_for_submission": True,
        }
    return {}


def run_case(wire, case, prepared=None, *, suffix="", probes=False, historical=True):
    if prepared:
        request = {
            "mode": "MANAGED",
            "claim_id": str(prepared.claim_id),
            "manifests": list(prepared.scopes),
        }
    else:
        request = quick_request(case)
    key = case["key"] + suffix
    start = {"workflow": WORKFLOW, "reimbursement": request, "operation_key": key}
    view = wire.call("start_evaluation", **start)
    evaluation_id = view["evaluation"]["id"]
    types, details = [], {}
    if probes and case["key"] == "Q01":
        retry = wire.call("start_evaluation", **start)
        found = wire.call("list_evaluations", status=view["evaluation"]["status"])[
            "items"
        ]
        assert retry["evaluation"]["id"] == evaluation_id
        details["lost_start"] = {
            "same_id": True,
            "discoverable_by_status": any(
                row["evaluation"]["id"] == evaluation_id for row in found
            ),
            "list_exposes_operation_key": "operation_key" in retry["evaluation"],
        }
    for _ in range(5):
        if view["next_step"] != "get_pending_task":
            break
        task = wire.call("get_pending_task", evaluation_id=evaluation_id)["task"]
        types.append(task["request"]["task_type"])
        follow_up = ()
        match types[-1]:
            case "clarify_assessment":
                data = {"answers": user_answers(case, task["request"]["questions"])}
            case "reconcile_claim":
                # The reference leaves this dispute unresolved.
                data = {}
            case "assess_policy":
                needs_members = any(
                    spec[2] != "*" for spec in case.get("operations", ())
                )
                needs_members |= bool(case.get("exclude") or case.get("exception"))
                expenses = (
                    tool_details(wire, evaluation_id, "expenses")
                    if needs_members
                    else []
                )
                data = policy_answer(
                    case,
                    task,
                    expenses,
                    None,
                    prepared.scopes if prepared else (),
                    counterfactual=suffix == "-counterfactual",
                )
                options = {}
                if prepared:
                    options["accounting_preview"] = {
                        "task_id": task["request"]["task_id"],
                        "scope": prepared.scopes[-1],
                        "selection": data["accounting"],
                    }
                accounting = wire.call(
                    "get_pending_task",
                    evaluation_id=evaluation_id,
                    section="accounting",
                    **options,
                )["task"]
                if prepared:
                    data["accounting"] = accounting["selection"]
                    account = accounting["observation"]["id"]
                else:
                    account = accounting["default_accounting_id"]
                data["proposals"][-1]["accounting_id"] = account
                if probes:
                    details.update(
                        _probe(wire, case, evaluation_id, task, data, account, prepared)
                    )
                    if case["key"] == "M02" and "exact_admission" not in details:
                        source = next(
                            row["record"]
                            for row in task["evidence"]
                            if row["kind"] == "POLICY"
                        )
                        follow_up = (
                            {
                                "action": "replay",
                                "request": {
                                    "scope": prepared.scopes[0],
                                    "evidence_ref": source["evidence_ref"],
                                },
                            },
                        )
                        details["exact_admission"] = "REQUESTED"
            case _:
                raise AssertionError("Unexpected task contract")
        answer = envelope(task, data)
        if follow_up:
            answer["response"]["follow_up"] = list(follow_up)
        view = wire.call(
            "submit_task_response",
            evaluation_id=evaluation_id,
            task_id=task["request"]["task_id"],
            reimbursement_response=answer,
        )
    result = wire.call("get_evaluation_result", evaluation_id=evaluation_id)["result"]
    source = None
    if result and historical:
        audit_page = wire.call(
            "get_evaluation_result", evaluation_id=evaluation_id, section="audit"
        )["result"]
        source = {
            key: audit_page[key]
            for key in (
                "historical_source_replay",
                "financial_replay",
                "stored_result_integrity",
            )
        }
    return dict(
        id=evaluation_id,
        status=view["evaluation"]["status"],
        budget_diagnostic=view.get("budget_diagnostic"),
        result=result,
        tasks=types,
        historical=source,
        probes=details,
    )


def journal(settings, identifier):
    with closing(sqlite3.connect(settings.database_path)) as conn:
        row = conn.execute(
            "SELECT result_payload, (SELECT payload FROM evaluation_snapshots WHERE "
            "evaluation_id = id) "
            "FROM evaluation_runs WHERE id = ?",
            (identifier.replace("-", ""),),
        ).fetchone()
        receipts = conn.execute(
            "SELECT payload FROM evaluation_evidence_batches WHERE evaluation_id = "
            "? ORDER BY batch_key",
            (identifier.replace("-", ""),),
        ).fetchall()
    return dict(
        audit=json.loads(row[0])["audit"] if row[0] else None,
        snapshot_bytes=size(json.loads(row[1])),
        receipts=[json.loads(payload) for (payload,) in receipts],
    )


def domain_state(settings):
    tables = {
        "coverage_transactions": "id",
        "claim_settlements": "id",
        "coverage_pools": "id",
        "coverage_pool_versions": "id",
        "claims": "id",
        "coverage_history_attestations": "id",
        "coverage_history_revisions": "coverage_pool_id",
    }
    with closing(sqlite3.connect(settings.database_path)) as conn:
        return {
            name: conn.execute(f"SELECT * FROM {name} ORDER BY {key}").fetchall()
            for name, key in tables.items()
        }


def checks(case, recorded, stored, oracle, expected_lines, prepared):
    audit = stored["audit"]
    if audit is None:
        return {
            "checks": {"terminal": False},
            "observed": {"status": recorded["status"]},
        }
    expected_expenses = sorted(int(x) for x in oracle["expenses_minor"].split("|") if x)
    assessment = audit["assessment"]
    scenario_amounts = assessment.get("scenarios", [])
    amount = (
        assessment.get("established_amount")
        or (scenario_amounts[0]["amount"] if scenario_amounts else {})
    ).get("amount_minor")
    blocker_rows = [*assessment["blockers"]]
    for scenario in assessment.get("incomplete_scenarios", []):
        blocker_rows.extend(scenario["blockers"])
    issues = sorted({row["issue"]["code"] for row in blocker_rows})
    expected_amount = int(oracle["amount_minor"]) if oracle["amount_minor"] else None
    expected_net = int(oracle["net_minor"]) if oracle["net_minor"] else None
    observed_net = (audit["claim"]["reconciled_total"] or {}).get("amount_minor")
    subtotal = (recorded["result"]["reconciled_expense_subtotal"] or {}).get(
        "amount_minor"
    )
    expenses = audit["claim"]["expenses"]
    observed_expenses = sorted(row["net"]["amount_minor"] for row in expenses)
    observed_charge_ids = [item for row in expenses for item in row["charge_ids"]]
    charge_codes = {item["id"]: item["line_id"] for item in audit["claim"]["charges"]}
    observed_lines = sorted(charge_codes[item] for item in observed_charge_ids)
    episode = audit["claim"]["episode"]
    observed_steps = [
        row["operation_id"] for row in audit["calculations"][-1]["trace"]["steps"]
    ]
    order = [edge.split(">") for edge in oracle["required_order"].split("|") if edge]
    proof = {
        item["id"]: item for receipt in stored["receipts"] for item in receipt["policy"]
    }
    material_refs = {
        ref for row in audit["policy"]["material"] for ref in row["evidence"]
    }
    if case["key"] == "M08":
        material_refs.update(audit["policy"]["accounting"]["evidence"])
    accounted_scopes = {
        proof[ref]["record"]["scope"]["manifest_id"]
        for ref in material_refs
        if ref in proof
    }
    issue = oracle["required_issue"]
    applicable = [
        item
        for item in audit["policy"]["applicability"]
        if item["status"] == "ESTABLISHED"
    ]
    elected = set(row["manifest_id"] for row in audit["policy"]["elected_scopes"])
    receipt_scopes = {item["record"]["scope"]["manifest_id"] for item in proof.values()}
    expected_scope = bool(
        prepared and not case.get("conflict") and case.get("transition") != "renewal"
    )
    source_verified = recorded["historical"] is not None and all(
        value == "VERIFIED" for value in recorded["historical"].values()
    )
    return {
        "checks": {
            "fact_admission": episode["admission"]
            == (None if case.get("conflict") == "ADMISSION" else ADMISSION),
            "fact_discharge": episode["discharge"]
            == (None if case.get("conflict") == "DISCHARGE" else DISCHARGE),
            "economic_identity": (
                observed_expenses == expected_expenses
                and observed_lines == sorted(expected_lines)
                and len(observed_charge_ids) == len(set(observed_charge_ids))
                and not any(key.startswith("receipt-") for key in observed_charge_ids)
            ),
            "reconciled_net": observed_net == expected_net,
            "expense_subtotal": subtotal
            == (sum(expected_expenses) if expected_expenses else None),
            "required_evidence": (
                bool(material_refs)
                and material_refs <= proof.keys()
                and (case["key"] != "M08" or len(accounted_scopes) == 2)
                if prepared
                else "grant" in material_refs
                if expected_expenses
                else not material_refs
            ),
            "applicability": bool(applicable) == expected_scope
            and (not expected_scope or applicable[0]["scope"] == prepared.scopes[0]),
            "ordering": all(
                left in observed_steps
                and right in observed_steps
                and observed_steps.index(left) < observed_steps.index(right)
                for left, right in order
            ),
            "arithmetic": amount == expected_amount,
            "outcome": assessment["outcome"] == oracle["outcome"],
            "material_blocker": (not issue or issue in issues)
            and (not issue or assessment["outcome"] != "DETERMINATE"),
            "ownership": receipt_scopes <= elected,
            "exact_replay": source_verified,
            "targeted_admission": (
                "exact_admission" not in recorded["probes"]
                or (
                    recorded["tasks"].count("assess_policy") == 2
                    and any(
                        receipt["request"]["action"] == "replay" and receipt["policy"]
                        for receipt in stored["receipts"]
                    )
                )
            ),
        },
        "observed": {
            "outcome": assessment["outcome"],
            "minor": amount,
            "net_minor": observed_net,
            "reconciled_expense_subtotal_minor": subtotal,
            "expenses_minor": observed_expenses,
            "charge_ids": observed_charge_ids,
            "charge_line_codes": observed_lines,
            "issue_codes": issues,
            "steps": observed_steps,
            "admission": episode["admission"],
            "discharge": episode["discharge"],
            "receipt_scopes": len(receipt_scopes),
            "evidence_items": len(proof),
            "audit_bytes": size(audit),
            "snapshot_bytes": stored["snapshot_bytes"],
        },
    }


def regression_failures(report, baseline):
    """Keep the independent oracle intact and reject new controlled failures."""
    failures = []
    expected = {row["id"]: row for row in baseline["cases"]}
    actual = {row["id"]: row for row in report["cases"]}
    if (
        set(actual) != set(expected)
        or len(report["cases"]) != len(expected)
        or not report["domain_unchanged"]
    ):
        failures.append("Case coverage or domain immutability regressed.")
    for key in sorted(expected.keys() & actual.keys()):
        prior, current = expected[key], actual[key]
        if set(current["checks"]) != set(prior["checks"]):
            failures.append(f"{key}: check coverage changed.")
        new_failures = set(current["failures"]) - set(prior["failures"])
        if new_failures:
            failures.append(f"{key}: {', '.join(sorted(new_failures))}")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--check-regressions", action="store_true")
    parser.add_argument(
        "--require-all",
        action="store_true",
        help="Fail for any controlled case mismatch, including earlier known gaps.",
    )
    args = parser.parse_args()
    if args.check_regressions and args.only:
        parser.error("--check-regressions requires the full reference set.")
    args.output = args.output.resolve()
    cases = [case for case in CASES if not args.only or case["key"] in args.only]
    with (HERE / "owner" / "expected.csv").open(encoding="utf-8", newline="") as source:
        ledger = {row["case_id"]: row for row in csv.DictReader(source)}
    identities = json.loads(
        (HERE / "owner" / "charge-identities.json").read_text(encoding="utf-8")
    )
    report = {
        "runtime": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "installed": not Path(claimiq.__file__).resolve().is_relative_to(SOURCE),
        "cases": [],
    }
    with TemporaryDirectory(prefix="claimiq-6e-dataset-") as temporary:
        root = Path(temporary)
        settings = Settings(data_dir=root / "workspace")
        with server(settings.data_dir, defaultdict(list)) as wire:
            wire.call("initialize_workspace")
        with create_application(settings) as app:
            prepared, setup_errors = {}, {}
            for case in cases:
                if case["mode"] != "MANAGED":
                    continue
                key = case["key"]
                try:
                    prepared[key] = setup_managed(app, root / key, case)
                except DomainError as exc:
                    setup_errors[key] = str(exc)
        before = domain_state(settings)
        with server(settings.data_dir, defaultdict(list)) as wire:
            for case in cases:
                key = case["key"]
                fixture = prepared.get(key)
                try:
                    if key in setup_errors:
                        raise ValueError(f"Managed fixture setup: {setup_errors[key]}")
                    run = run_case(wire, case, fixture, probes=True)
                    observation = checks(
                        case,
                        run,
                        journal(settings, run["id"]),
                        ledger[key],
                        identities[key],
                        fixture,
                    )
                    observation["tasks"] = run["tasks"]
                    observation["probes"] = run["probes"]
                    failures = [
                        name
                        for name, passed in observation["checks"].items()
                        if not passed
                    ]
                    if key == "M10":
                        negative = run_case(
                            wire, case, fixture, suffix="-counterfactual"
                        )
                        result = negative["result"]
                        observation["counterfactual"] = {
                            "mechanically_accepted": negative["status"] == "COMPLETED",
                            "outcome": result["outcome"],
                            "wrong_amount_minor": result["established_amount"][
                                "amount_minor"
                            ],
                            "reference_amount_minor": int(ledger[key]["amount_minor"]),
                            "replay": negative["historical"],
                        }
                except (AssertionError, ValueError, KeyError, StopIteration) as exc:
                    failures = ["fixture_or_contract_error"]
                    observation = {
                        "checks": {},
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                observation.update(
                    id=key, mode=case["mode"], family=case["family"], failures=failures
                )
                report["cases"].append(observation)
                print(key, "PASS" if not failures else ", ".join(failures), flush=True)
        report["domain_unchanged"] = before == domain_state(settings)
    report["scores"] = {
        name: {
            "passed": sum(test["checks"].get(name) is True for test in report["cases"]),
            "tested": sum(name in test["checks"] for test in report["cases"]),
        }
        for name in sorted(
            {name for test in report["cases"] for name in test["checks"]}
        )
    }
    report["failed_cases"] = dict(
        Counter(cause for test in report["cases"] for cause in test["failures"])
    )
    if args.check_regressions:
        baseline = json.loads(
            (HERE / "observed" / "refined-controlled.json").read_text(encoding="utf-8")
        )
        report["regression_failures"] = regression_failures(report, baseline)
    if args.require_all:
        report["acceptance_failures"] = [
            f"{row['id']}: {', '.join(row['failures'])}"
            for row in report["cases"]
            if row["failures"]
        ]
        if not report["domain_unchanged"]:
            report["acceptance_failures"].append("Domain state changed.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    failures = report.get("regression_failures", []) + report.get(
        "acceptance_failures", []
    )
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
