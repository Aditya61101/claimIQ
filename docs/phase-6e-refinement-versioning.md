# Frozen calculator semantics during refinement

The reimbursement workflow and stored result schema remain at version 1. The
existing calculator_version field in each immutable snapshot selects the
financial interpretation profile. New runs select version 3; version 1 and version 2 snapshots
retain their prior behavior. Operation-key retries resolve the original run
rather than replacing its profile. No migration of historical snapshots,
checkpoints or audits is required.

Version 2 corrects an inconsistent interpretation of the whole-claim targets
claim, episode and expenses. Previously the compiler accepted these labels as
the full expense set while the assessment layer required literal expense IDs.
The resulting artificial RULE_APPLICABILITY_UNRESOLVED and
RULE_MATERIAL_UNRESOLVED issues prevented otherwise supported operations.

The version 2 assessment uses the same expense projection as the compiler.
Service-date triggers still require the actual reconciled dates of every target
expense. A global target does not establish missing dates, eligibility, policy
authority or financial completeness. Evidence-role constraints and exact
published scopes are unchanged. The standalone assessment API keeps its
version 1 default and accepts an explicit calculator_version.

Regression coverage constructs the historical versions, checks their distinct results and
reopens the workspace with the current default to verify the original audit.
This is a compatibility regression using the preserved v1 path, not a claim
that a historical production database has been migrated or tested. Changes to
blocker placement, incomplete scenarios, rounding or the arithmetic algorithm
require their own review and version-aware tests.

## Version 3 · economic reconciliation independent of episode date ambiguity

The version 2 profile unnecessarily withheld an otherwise fully reconciled
claim ledger when the independently observed admission or discharge
dates conflicted (reference Q19 and M11). Version 3 excludes only the
generated episode ADMISSION/DISCHARGE FACT_CONFLICT findings from the
economic-total completeness gate. The findings remain material, the
conflicting dates remain unresolved, and the policy/financial planner must
still withhold reimbursement. No payment, eligibility, coverage or
assumed dates are authorized by a reconciled bill total. Identity conflicts,
inconsistent stay order, incomplete itemization, unresolved adjustments,
and other existing amount/completeness conditions continue to withhold
the total. Version 1 and 2 snapshots preserve the earlier behavior, even
after restart or operation-key retry. The standalone reconciliation
helper defaults to version 1; explicit version 3 selects the new behavior.

Result/schema, exact digest encoding, rounding and financial calculation
semantics remain version 1 (the snapshot calculator profile is version 3).
The checkpoint adds no database migration or dependency changes.

CI verification is required before accepting this change.
