"""Verify the standalone 1,000-expense ceiling through the pure calculator."""

import json
import sys
from pathlib import Path

from claimiq.evaluation.reimbursement.calculator import calculate, verify_trace
from claimiq.evaluation.reimbursement.plan import compile_plan

# Reuse the established pure engine fixture only for this diagnostic.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from test_financial_engine import cap, fixture, policy_for  # noqa: E402


def main():
    frozen, claim, ids = fixture(*(1650 + 17 * (i % 31) for i in range(1000)))
    policy = policy_for(frozen, claim, ids, operations=(cap(ids),), balance=689921)
    plan = compile_plan(frozen, claim, policy)
    trace = calculate(plan)
    verify_trace(plan, trace)
    assert len(plan.expenses) == len(trace.steps[0].allocations) == 1000
    assert trace.mathematical_total.amount_minor == 689921
    print(
        json.dumps(
            {
                "expenses": 1000,
                "operations": len(trace.steps),
                "allocation_rows": 1000,
                "cap_minor": 689921,
                "financial_replay": "VERIFIED",
            }
        )
    )


if __name__ == "__main__":
    main()
