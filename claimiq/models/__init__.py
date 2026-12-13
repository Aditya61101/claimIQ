"""Register all ORM metadata without opening a database."""

from claimiq.models.claim import Claim, ClaimSettlement
from claimiq.models.coverage import (
    CoverageHistoryAttestation,
    CoverageHistoryRevision,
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
from claimiq.models.policy_context import (
    PolicyRefinementWindow,
    PrintedClauseAnchor,
    PrintedClauseKey,
)
from claimiq.models.policy_intelligence import (
    PolicyChunk,
    PolicyChunkGeneration,
    PolicyChunkReceipt,
    PolicyChunkSpan,
)
from claimiq.models.policy_retrieval import (
    PolicyChunkIndexState,
    PolicyIndexCatalog,
    PolicyRetrievalManifest,
    PolicyRetrievalManifestEntry,
)

__all__ = [
    "Claim",
    "ClaimDocument",
    "ClaimSettlement",
    "CoverageHistoryAttestation",
    "CoverageHistoryRevision",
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
    "PolicyChunk",
    "PolicyChunkGeneration",
    "PolicyChunkIndexState",
    "PolicyChunkReceipt",
    "PolicyChunkSpan",
    "PolicyDocument",
    "PolicyIndexCatalog",
    "PolicyRetrievalManifest",
    "PolicyRetrievalManifestEntry",
    "PolicyRefinementWindow",
    "PrintedClauseKey",
    "PrintedClauseAnchor",
    "PolicyMember",
    "PolicyPeriod",
    "PolicyVersion",
    "ReasoningTask",
    "StructuredExtraction",
]
