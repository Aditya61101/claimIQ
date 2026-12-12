"""Public, bounded diagnostics for reimbursement artifact limits."""

from claimiq.core.exceptions import ErrorCode
from claimiq.services.common import DomainError

from .durable_contracts import (
    AUDIT_LIMIT,
    MAX_RECEIPTS,
    PAGE_LIMIT,
    RECEIPT_LIMIT,
    RUN_RECEIPT_LIMIT,
    SNAPSHOT_LIMIT,
)


def audit_budget(code):
    if code == ErrorCode.EVALUATION_AUDIT_BUDGET:
        return {"artifact": "final_audit", "limit_bytes": AUDIT_LIMIT}
    return None


def receipt_budget(issue):
    if issue in {"RAW_EVIDENCE_RECEIPT_BUDGET", "EVIDENCE_RECEIPT_BUDGET"}:
        return {"artifact": "evidence_receipt", "limit_bytes": RECEIPT_LIMIT}
    if issue == "EVIDENCE_RUN_BUDGET":
        return {
            "artifact": "run_evidence_receipts",
            "limit_bytes": RUN_RECEIPT_LIMIT,
            "limit_count": MAX_RECEIPTS,
        }
    return None


def exposure_budget():
    return {
        "artifact": "evidence_exposure",
        "limit_bytes": PAGE_LIMIT,
        "limit_count": 32,
    }


class ArtifactLimit(DomainError):
    def __init__(self, artifact, *, limit_bytes=None, limit_count=None) -> None:
        code = {
            "initial_snapshot": ErrorCode.EVALUATION_SNAPSHOT_BUDGET,
            "final_audit": ErrorCode.EVALUATION_AUDIT_BUDGET,
        }.get(artifact, ErrorCode.EVALUATION_ARTIFACT_LIMIT)
        super().__init__(code)
        self.budget = {"artifact": artifact}
        if limit_bytes is not None:
            self.budget["limit_bytes"] = limit_bytes
        if limit_count is not None:
            self.budget["limit_count"] = limit_count


def snapshot_limit():
    return ArtifactLimit("initial_snapshot", limit_bytes=SNAPSHOT_LIMIT)
