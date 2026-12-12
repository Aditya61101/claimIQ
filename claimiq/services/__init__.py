"""Application-scoped services backed by operation-scoped database sessions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from claimiq.core.database import Database
from claimiq.services.claim import ClaimService
from claimiq.services.common import ServiceContext
from claimiq.services.coverage import CoverageService
from claimiq.services.document import DocumentService
from claimiq.services.policy import PolicyService
from claimiq.services.reference import CurrencyService, PersonService
from claimiq.services.settlement import SettlementService
from claimiq.storage.local import LocalStorage

if TYPE_CHECKING:
    from claimiq.evaluation.reimbursement.service import ReimbursementService
    from claimiq.services.evaluation import EvaluationService
    from claimiq.services.extraction import ExtractionService
    from claimiq.services.policy_intelligence import PolicyIntelligenceService
    from claimiq.services.policy_retrieval import PolicyRetrievalService


@dataclass(frozen=True, slots=True)
class Services:
    currencies: CurrencyService
    people: PersonService
    policies: PolicyService
    coverage: CoverageService
    claims: ClaimService
    settlements: SettlementService
    documents: DocumentService
    evaluations: EvaluationService
    extractions: ExtractionService
    policy_intelligence: PolicyIntelligenceService
    policy_retrieval: PolicyRetrievalService
    reimbursement: ReimbursementService

    @classmethod
    def compose(cls, database: Database, storage: LocalStorage) -> Self:
        from claimiq.evaluation.reimbursement.service import ReimbursementService
        from claimiq.services.evaluation import EvaluationService
        from claimiq.services.extraction import ExtractionService
        from claimiq.services.policy_intelligence import PolicyIntelligenceService
        from claimiq.services.policy_retrieval import PolicyRetrievalService

        context = ServiceContext(database)
        retrieval = PolicyRetrievalService(context)
        return cls(
            currencies=CurrencyService(context),
            people=PersonService(context),
            policies=PolicyService(context),
            coverage=CoverageService(context),
            claims=ClaimService(context),
            settlements=SettlementService(context),
            documents=DocumentService(context, storage),
            evaluations=EvaluationService(context),
            extractions=ExtractionService(context, storage),
            policy_intelligence=PolicyIntelligenceService(context, storage),
            policy_retrieval=retrieval,
            reimbursement=ReimbursementService(context, retrieval),
        )
