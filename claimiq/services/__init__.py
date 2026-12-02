"""Application-scoped services backed by operation-scoped database sessions."""

from dataclasses import dataclass
from typing import Self

from claimiq.core.database import Database
from claimiq.services.claim import ClaimService
from claimiq.services.common import ServiceContext
from claimiq.services.coverage import CoverageService
from claimiq.services.document import DocumentService
from claimiq.services.evaluation import EvaluationService
from claimiq.services.policy import PolicyService
from claimiq.services.reference import CurrencyService, PersonService
from claimiq.services.settlement import SettlementService
from claimiq.storage.local import LocalStorage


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

    @classmethod
    def compose(cls, database: Database, storage: LocalStorage) -> Self:
        context = ServiceContext(database)
        return cls(
            currencies=CurrencyService(context),
            people=PersonService(context),
            policies=PolicyService(context),
            coverage=CoverageService(context),
            claims=ClaimService(context),
            settlements=SettlementService(context),
            documents=DocumentService(context, storage),
            evaluations=EvaluationService(context),
        )
