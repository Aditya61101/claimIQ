"""Fixture-only timing wrappers around the installed server's actual call path."""

import atexit
import functools
import json
import sys
from contextvars import ContextVar
from pathlib import Path
from time import perf_counter

from claimiq.evaluation.checkpoints import Execution
from claimiq.evaluation.reimbursement import (
    artifacts,
    assembly,
    progression,
    receipts,
    workflow,
)
from claimiq.mcp.server import Tool, main
from claimiq.services import evaluation
from claimiq.services.evaluation import EvaluationService

ACTIVE = ContextVar("active_measurements", default=None)
OBSERVED = []


def watch(label, fn):
    @functools.wraps(fn)
    def measured(*args, **kwargs):
        events = ACTIVE.get()
        if events is None:
            return fn(*args, **kwargs)
        started = perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            ms = (perf_counter() - started) * 1000
            events.setdefault(label, []).append(round(ms, 3))

    return measured


def run(log):
    original = Tool.call

    def tool_call(self, workspace, arguments):
        events = {}
        token = ACTIVE.set(events)
        started = perf_counter()
        try:
            return original(self, workspace, arguments)
        finally:
            ACTIVE.reset(token)
            OBSERVED.append(
                {
                    "tool": self.metadata.name,
                    "section": arguments.get("section"),
                    "events": events,
                    "server_ms": round((perf_counter() - started) * 1000, 3),
                }
            )

    Tool.call = tool_call
    for name in (
        "compile_plan",
        "_execute_validated",
        "_verify_validated_trace",
        "_project_result",
    ):
        setattr(progression, name, watch(name, getattr(progression, name)))
    progression.final_audit = watch("final_audit", progression.final_audit)
    workflow.final_audit = progression.final_audit
    EvaluationService._reimbursement_result = watch(
        "stored_audit_verification", EvaluationService._reimbursement_result
    )
    receipts._retrieve = watch("retrieval_and_slice_admission", receipts._retrieve)
    for target in (evaluation, artifacts, progression, receipts, workflow):
        target.digest = watch("artifact_digest", target.digest)
    evaluation._load = watch("journal_load_and_validation", evaluation._load)
    evaluation._serialize_snapshot = watch(
        "snapshot_serialization", evaluation._serialize_snapshot
    )
    assembly.freeze_managed = watch("frozen_input_assembly", assembly.freeze_managed)
    assembly._policies = watch("frozen_policy_and_ledger", assembly._policies)
    for name in ("registered", "read_documents", "document_facts"):
        setattr(
            assembly.ClaimSources,
            name,
            watch(f"claim_sources_{name}", getattr(assembly.ClaimSources, name)),
        )
    Execution.__init__ = watch("checkpoint_initialization", Execution.__init__)
    Execution.bootstrap = watch("checkpoint_bootstrap", Execution.bootstrap)
    workflow.Workflow.before_prepare = staticmethod(
        watch("prepare_evidence", workflow.Workflow.before_prepare)
    )
    workflow.prepare = watch("graph_prepare", workflow.prepare)
    EvaluationService._synchronize = watch(
        "task_or_result_projection", EvaluationService._synchronize
    )
    original_match = artifacts.ResultProofs.matches

    def record_cache(self, *args):
        hit = original_match(self, *args)
        if (events := ACTIVE.get()) is not None:
            events["proof_hit"] = [int(hit)]
            events["proof_memory_bytes"] = [self.retained_bytes()]
        return hit

    artifacts.ResultProofs.matches = record_cache
    original_bytes = progression.artifact_bytes

    def measured_bytes(value):
        encoded = original_bytes(value)
        events = ACTIVE.get()
        if events is not None and isinstance(value, dict) and "calculations" in value:
            events.setdefault("audit_candidate_bytes", []).append(len(encoded))
        return encoded

    progression.artifact_bytes = measured_bytes
    atexit.register(
        lambda: Path(log).write_text(json.dumps(OBSERVED) + "\n", encoding="utf-8")
    )
    main()


if __name__ == "__main__":
    run(sys.argv[1])
