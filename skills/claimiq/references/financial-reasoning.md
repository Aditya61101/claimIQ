# Evidence-backed financial reasoning

## Findings before proposals

Use the active `assess_policy` response schema. Establish hospitalization, treatment and eligible expenses where source evidence supports them. Add classification, rules, exclusions, exceptions, waiting periods and precedence as applicable. Tie each finding to permitted targets and admitted evidence. Established findings need explicit conclusions and evidence. Retain conflicts and unsupported rule forms with the applicable typed status and supporting details.

Resolve `applicability` and the operative grant, exclusion, exception, endorsement, rider and schedule material relevant to the case. Record missing documents or terms as gaps. Assess `FINANCIAL_COMPLETENESS` separately for the supported scope. Mechanically valid `proposals` do not establish eligibility, complete contractual material or complete financial terms. Make affirmative findings only where the underlying evidence supports them.

## Supported proposal types

| Type | Evidence and scope |
| --- | --- |
| `EXCLUDE` | Identify the affected expense and affirmative exclusion, with the relevant exception resolved for that scope. |
| `MONEY_LIMIT` | Identify the limit's scope and occurrence. Establish remaining allowance where prior use matters. |
| `UNIT_LIMIT` | Establish the rate and supported quantities. Keep dated day or night buckets separate and support service quantities with reconciled lines. |
| `DEDUCTIBLE` | Establish amount, named base, and per-claim, per-episode or static remaining occurrence. |
| `COPAY` | Establish the patient share, or the exact complement of the insurer share. Support the group or expressly contracted line basis. |
| `PROPORTIONATE_REDUCTION` | Establish allowed and billed room rates and the related charges in the same dated unit bucket. |
| `AVAILABLE_COVERAGE_CAP` | Identify a frozen accounting observation, pool, and complete eligible cohort. Repeated references to the same balance are one cap. |

Use `task.request.expense_group` only for its server-defined group, or page `expenses` for actual individual targets. Use the schema's named bases and occurrence bindings. A dependency on a prior operation's output supplies data, while overlapping operations need evidence of contractual order. Supply `precedence` where supported and preserve unresolved ordering otherwise. Preserve support for rounding scope and allocation basis. A reporting allocation alone cannot establish line balances for later line-dependent terms. Leave unsupported rules and unresolved dependencies visible rather than approximating them with a different operation.

## Accounting identity

For an explicit frozen cutoff, call `get_pending_task` with `section: "accounting"`, the evaluation ID and `accounting_preview`. Set its `task_id` to the active policy task, `scope` to the matching exact elected version and manifest, and `selection` to the typed `cutoff`, `version_id`, admitted `evidence`, and supported `same_claim_basis` where applicable. The available bases are `UNRESOLVED` and `AS_RECORDED`. Inspect availability and issues. Submit the returned `task.selection` in the policy response's `accounting` field and `task.observation.id` as the cap proposal's `accounting_id`. The server revalidates the selection on submission. Preview grants no contractual authority.

The compact decision_task supplies default_accounting_id for the frozen default identity without an extra accounting call. The accounting projection without a preview provides that same identity and calendar windows when needed. In QUICK, any scenario coverage value needs the exact scoped user authorization. Never pair the default identity with a different explicit selection or compute an ID yourself.

Present the persisted result and the applicable trace from ClaimIQ. Distinguish a determinate amount, an authorized conditional amount, a named partial calculation checkpoint and an undetermined result. Keep the submitted declaration, reconciled expense subtotal, claim-wide reconciled total and assessed reimbursement separate.
