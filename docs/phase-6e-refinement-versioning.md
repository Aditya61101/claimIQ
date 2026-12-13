# Frozen calculator semantics during refinement

The reimbursement workflow and stored result schema remain at version 1. The
existing calculator_version field in each immutable snapshot selects the
financial interpretation profile. New runs select version 2; version 1 snapshots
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

Regression coverage constructs both versions, checks their distinct results and
reopens the workspace with the current default to verify the original audit.
This is a compatibility regression using the preserved v1 path, not a claim
that a historical production database has been migrated or tested. Changes to
blocker placement, incomplete scenarios, rounding or the arithmetic algorithm
require their own review and version-aware tests.

CI verification is required before accepting this change.
