# Synthetic workflow examples

These are call shapes, not commands to run without a user request. IDs in angle brackets are placeholders: copy actual server IDs. Never use real or untrusted documents with this build, invent evidence, or submit a user-confirmed answer from these examples.

## QUICK assessment of a synthetic declaration

1. After authorized setup and currency lookup, read `reimbursement_start_schema`. If the user has declared INR 1,000 but has not supplied evidence of actual covered charges, preserve the declaration separately:

```json
{
  "workflow": "hospitalization_reimbursement@1",
  "operation_key": "synthetic-demo-declaration-1",
  "reimbursement": {
    "mode": "QUICK",
    "currency_code": "INR",
    "declared": {"amount_minor": 100000, "currency_code": "INR"}
  }
}
```

2. Follow the returned next step. Read `decision_task` then the applicable `decision_schema`. An unsupported policy finding is unresolved, not an invented exclusion or payout. For example, submitting a genuine lack of supported policy findings for an active REASONING policy task:

```json
{
  "evaluation_id": "<evaluation UUID>",
  "task_id": "<current policy task UUID>",
  "compact_response": {
    "data": {"findings": [], "proposals": []},
    "user_confirmed": false
  }
}
```

Include affirmative evidence-backed findings and explicit typed blockers when available; an empty answer is not a shortcut around review. If the server requests USER_INPUT, obtain the user's actual answer or authorized skip. For a genuinely authorized skip:

```json
{
  "evaluation_id": "<evaluation UUID>",
  "task_id": "<current user task UUID>",
  "compact_response": {
    "user_confirmed": true,
    "data": {"answers": [{"kind": "SKIP", "question_id": "<actual question ID>"}]}
  }
}
```

Only use an authorized skip for the exact question(s) the user is skipping. A typed SCENARIO answer needs a genuine, scoped condition, not implied consent. Read the final summary and supporting issues rather than assuming the declaration equals the assessed amount.

## MANAGED assessment

After resolving the authorized registered claim and source revision context, use the requested claim ID and exact authorized evidence selections. Minimal call shape:

```json
{
  "workflow": "hospitalization_reimbursement@1",
  "operation_key": "synthetic-managed-assessment-1",
  "reimbursement": {"mode": "MANAGED", "claim_id": "<claim UUID>"}
}
```

If required, clarify competing frozen manifests using the actual question. Read `decision_task`, relevant expenses and accounting preview with the exact scope/evidence. A default accounting identity does not establish known remaining coverage. Submit policy findings, proposals and order only against admitted evidence and permitted targets. A confirmed accounting selection uses the returned observation ID and exact returned selection. Do not edit domain history to force a determinate result.

## Document and policy research

For independent intake: status → authorized inbox staging → import_unassociated_document with hash → start extraction → read targeted anchors → submit typed facts when applicable → finalize → associate only if authorized. Full policy preparation also requires indexing readiness.

For a published policy: search_policies → inspect periods, versions and manifests → choose exact scope → bounded evidence search or clause lookup → targeted full chunk read/expand → replay original locator if needed. Cite material operative wording and report gaps; no hit does not prove a clause is absent. For an assessment use the elected frozen scope and task-admitted evidence, not arbitrary current policy text.

For persistence recovery after a transport failure, inspect prior records and accepted receipts before repeating mutations. Follow only the current task and the exact original accepted response when recovering an interrupted evaluation.
