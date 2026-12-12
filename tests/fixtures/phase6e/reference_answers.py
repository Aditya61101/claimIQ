"""Bind authored semantic answers to the identifiers emitted by actual tools."""

from prepare import ADMISSION, DISCHARGE, amount, money

WORKFLOW = "hospitalization_reimbursement@1"


def quick_request(case):
    invoices, charges, adjustments = [], [], []
    source = [f"Admission {ADMISSION}. Discharge {DISCHARGE}."]
    for bill in case["bills"]:
        key = bill["id"]
        gross = bill.get("gross", sum(row[2] for row in bill["lines"]))
        invoices.append(
            dict(
                id=key,
                source_id=f"source-{key}",
                currency_code="INR",
                evidence=["bill"],
                totals={"gross": gross * 100},
                line_basis="GROSS",
                aggregate_basis="GROSS",
                line_coverage=bill.get("coverage", "COMPLETE"),
                kind=bill.get("kind", "INVOICE"),
                invoice_number=bill.get("number"),
                issuer=bill.get("issuer"),
                patient_key=bill.get("patient"),
                content_digest=bill.get("digest"),
            )
        )
        source.append(f"Invoice {bill.get('number') or key}: gross {amount(gross)}.")
        if bill.get("patient"):
            source.append(
                f"Patient token {bill['patient']} issued by {bill['issuer']}."
            )
        for code, description, cost in bill["lines"]:
            day = case.get("dates", {}).get(code)
            charges.append(
                dict(
                    id=f"{key}-{code}",
                    invoice_id=key,
                    line_id=code,
                    description=description,
                    amount=money(cost),
                    evidence=["bill"],
                    service_date=day,
                    unit="NIGHT" if day else None,
                    quantity=1 if day else None,
                    category="ROOM_AND_BOARD"
                    if code in {"n1", "n2", "room"}
                    else "PROCEDURE",
                )
            )
            source.append(f"{code} {description} {amount(cost)}.")
    if adj := case.get("adjustment"):
        line = adj.get("line")
        adjustments.append(
            dict(
                id="credit",
                event_key="price-credit",
                invoice_id=adj["invoice"],
                kind="CREDIT",
                amount=money(adj["rupees"]),
                basis=adj["basis"],
                target_line=f"{adj['invoice']}-{line}" if line else None,
                evidence=["bill"],
            )
        )
        source.append(f"Credit {amount(adj['rupees'])}.")
    dates = [("admit", "ADMISSION", ADMISSION), ("discharge", "DISCHARGE", DISCHARGE)]
    if case.get("conflict") == "ADMISSION":
        dates.append(("alternate", "ADMISSION", "2026-07-07"))
        source.append("Ward log reports admission 2026-07-07.")
    return dict(
        mode="QUICK",
        currency_code="INR",
        invoices=invoices,
        charges=charges,
        relationships=[
            {"kind": kind, "source": left, "target": right, "evidence": ["bill"]}
            for kind, left, right in case.get("links", ())
        ],
        adjustments=adjustments,
        evidence=[
            {
                "id": "bill",
                "source_id": "admission-bundle",
                "role": "EXPENSE",
                "text": "\n".join(source),
            },
            {
                "id": "grant",
                "source_id": "terms-supplied",
                "role": "POLICY",
                "text": case["clause"],
            },
            {
                "id": "balance",
                "source_id": "coverage-supplied",
                "role": "COVERAGE",
                "text": (
                    f"Available {amount(case.get('balance', 5000))} on {DISCHARGE}."
                ),
            },
        ],
        facts=[
            {
                "id": key,
                "field": field,
                "value": value,
                "authority": "USER",
                "evidence": ["bill"],
            }
            for key, field, value in dates
        ],
        coverage={
            "asserted_available": money(case.get("balance", 5000)),
            "cutoff": DISCHARGE,
            "evidence": ["balance"],
        },
    )


def envelope(task, data):
    request = task["request"]
    bound = {
        field: request[field]
        for field in (
            "task_id",
            "assessment_id",
            "task_type",
            "task_version",
            "inputs_digest",
        )
    }
    return {
        "workflow": WORKFLOW,
        "interrupt_id": task["interrupt_id"],
        "sequence": task["step"],
        "kind": task["kind"],
        "user_confirmed": task["kind"] == "USER_INPUT",
        "response": {
            "data": {**bound, "request_digest": task["request_digest"], **data}
        },
    }


def user_answers(case, questions):
    result = []
    for question in questions:
        key = question["id"]
        authority = case.get("authorize", "both")
        allowed = key == "authorize-quick-policy" and authority in {"both", "policy"}
        allowed |= key == "authorize-quick-balance" and authority == "both"
        row = {"question_id": key, "kind": "SKIP"}
        if allowed:
            row.update(
                kind="SCENARIO",
                condition="Owner authorizes the supplied synthetic basis.",
            )
        result.append(row)
    return result


def policy_answer(
    case, task, expenses, default_accounting, scopes=(), *, counterfactual=False
):
    request = task["request"]
    group = [request["expense_group"]]
    managed = bool(scopes)
    refs = task["evidence"]
    if managed:
        policy = next(
            item["id"]
            for item in refs
            if item["kind"] == "POLICY"
            and item["record"]["scope"]["manifest_id"] == scopes[0]["manifest_id"]
            and any(
                "9.71 Hospitalization coverage" in piece["text"]
                for piece in item["record"]["excerpt"]
            )
        )
        claim = next(item["id"] for item in refs if item["kind"] == "STRUCTURED")
    else:
        claim, policy = "bill", "grant"
    by_line = {
        code: row["id"]
        for row in expenses
        for bill in case["bills"]
        for code, _, _ in bill["lines"]
        if f"{bill['id']}-{code}" in row["charge_ids"]
    }

    def finding(key, subject, targets, applies=True):
        return dict(
            id=key,
            subject=subject,
            targets=targets,
            status="ESTABLISHED",
            evidence=[policy],
            applies=applies,
            conclusion=case["clause"],
        )

    def operation(key, kind, targets):
        return dict(
            id=key,
            obligation=key,
            event="episode",
            basis="CURRENT_ELIGIBLE",
            kind=kind,
            targets=targets,
            claim_evidence=[claim],
            policy_evidence=[policy],
        )

    valid = group
    expenses_excluded = []
    if excluded := case.get("exclude"):
        excluded_id = by_line[excluded]
        valid = [row["id"] for row in expenses if row["id"] != excluded_id]
        expenses_excluded = [excluded_id]
    findings = [
        finding("grant", "HOSPITALIZATION", valid),
        finding("terms", "FINANCIAL_COMPLETENESS", group),
    ]
    materials = [
        dict(
            id="material",
            targets=group,
            state="SATISFIED",
            required=["GRANT"],
            evidence=[policy],
        )
    ]
    if gap := case.get("gap"):
        materials[0].update(state="GAP", required=["GRANT", "RIDER"], missing=[gap])
    if limit := case.get("unsupported"):
        findings.append(
            dict(
                id="unsupported",
                subject="RULE_APPLICABILITY",
                targets=group,
                status="UNSUPPORTED",
                evidence=[policy],
                conclusion=limit,
            )
        )
    if expenses_excluded:
        findings.extend(
            [
                finding("exclusion", "EXCLUSION", expenses_excluded),
                finding("exception", "EXCEPTION", expenses_excluded, applies=False),
            ]
        )
    if exception := case.get("exception"):
        findings.append(finding("exception", "EXCEPTION", [by_line[exception]]))

    applicability, selection = [], None
    if managed and not case.get("conflict") and case.get("transition") != "renewal":
        trigger = case.get("trigger", "ADMISSION")
        applicability.append(
            dict(
                id="trigger",
                status="ESTABLISHED",
                targets=group,
                trigger=trigger,
                day=ADMISSION if trigger == "ADMISSION" else DISCHARGE,
                scope=scopes[0],
                evidence=[policy],
            )
        )
    elif managed:
        applicability.append(
            dict(id="trigger", status="UNKNOWN", targets=group, evidence=[policy])
        )
    if managed:
        ledger_ref = policy
        if case["key"] == "M08":
            ledger_ref = next(
                item["id"]
                for item in refs
                if item["kind"] == "POLICY"
                and item["record"]["scope"]["manifest_id"] == scopes[-1]["manifest_id"]
                and any(
                    "9.72 Hospitalization coverage" in piece["text"]
                    for piece in item["record"]["excerpt"]
                )
            )
        selection = dict(
            cutoff=DISCHARGE,
            version_id=scopes[-1]["policy_version_id"],
            evidence=[ledger_ref],
            same_claim_basis="UNRESOLVED",
        )

    proposals = []
    for key, kind, scope, value in case.get(
        "counterfactual" if counterfactual else "operations", ()
    ):
        targets = group if scope == "*" else [by_line[item] for item in scope]
        spec = operation(key, kind, targets)
        match kind:
            case "COPAY":
                spec["patient_share"] = {"numerator": value, "denominator": 100}
            case "DEDUCTIBLE":
                spec.update(amount=money(value), occurrence="CLAIM")
            case "MONEY_LIMIT":
                spec["amount"] = money(value)
            case "UNIT_LIMIT":
                spec.update(
                    amount=money(value),
                    unit="NIGHT",
                    quantity=1,
                    bucket_date=case["dates"][scope[0]],
                )
            case "PROPORTIONATE_REDUCTION":
                room = next(row for row in expenses if row["id"] == by_line["room"])
                spec.update(
                    room_expense=room["id"],
                    allowed_room_rate=money(value),
                    billed_room_rate=room["net"],
                    unit="NIGHT",
                    bucket_date=case["dates"]["room"],
                )
        proposals.append(spec)
    if expenses_excluded:
        proposals.append(
            operation("exclude", "EXCLUDE", expenses_excluded)
            | {"exception_evidence": [policy]}
        )
    precedence = [
        {"before": left, "after": right, "evidence": [policy]}
        for left, right in case.get("order", ())
    ]
    precedence.extend(
        {"before": row["id"], "after": "cap", "evidence": [policy]} for row in proposals
    )
    proposals.append(
        operation("cap", "AVAILABLE_COVERAGE_CAP", group)
        | {"accounting_id": default_accounting}
    )
    return dict(
        findings=findings,
        applicability=applicability,
        material=materials,
        proposals=proposals,
        precedence=precedence,
        accounting=selection,
    )
