"""Register all ORM metadata without opening a database."""

from claimiq.models.claim import Claim, ClaimSettlement
from claimiq.models.coverage import (
    CoveragePool,
    CoveragePoolVersion,
    CoverageTransaction,
)
from claimiq.models.currency import Currency
from claimiq.models.document import (
    ClaimDocument,
    Document,
    DocumentRevision,
    PolicyDocument,
)
from claimiq.models.evaluation import EvaluationRun, EvaluationSnapshot, ReasoningTask
from claimiq.models.extraction import (
    DocumentExtraction,
    ExtractedPage,
    ExtractedSegment,
    ExtractionEvidence,
    StructuredExtraction,
)
from claimiq.models.person import Person
from claimiq.models.policy import Policy, PolicyMember, PolicyPeriod, PolicyVersion

__all__ = [
    "Claim",
    "ClaimDocument",
    "ClaimSettlement",
    "CoveragePool",
    "CoveragePoolVersion",
    "CoverageTransaction",
    "Currency",
    "Document",
    "DocumentExtraction",
    "DocumentRevision",
    "EvaluationRun",
    "EvaluationSnapshot",
    "ExtractedPage",
    "ExtractedSegment",
    "ExtractionEvidence",
    "Person",
    "Policy",
    "PolicyDocument",
    "PolicyMember",
    "PolicyPeriod",
    "PolicyVersion",
    "ReasoningTask",
    "StructuredExtraction",
]
