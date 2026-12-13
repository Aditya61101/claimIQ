"""Public read-only application boundary for Phase 6B."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from claimiq.models import Currency

if TYPE_CHECKING:
    from claimiq.policy_intelligence.retrieval_contracts import (
        PolicyEvidence,
        PublishedScope,
        QueryBatchResult,
        SearchQueries,
    )
    from claimiq.services.common import ServiceContext
    from claimiq.services.policy_retrieval import PolicyRetrievalService

    from .assessment import PolicyAssessmentV1, Response, TaskRequest
    from .contracts import (
        ManagedInput,
        PublishedEvidence,
        QuickInput,
        ReconciledClaimV1,
        ReimbursementInputsV1,
    )


class ReimbursementService:
    def __init__(
        self, context: ServiceContext, retrieval: PolicyRetrievalService
    ) -> None:
        self._context = context
        self._retrieval = retrieval

    def assemble_quick(self, request: QuickInput) -> ReimbursementInputsV1:
        from .assembly import assemble_quick

        return assemble_quick(self._context, request)

    def assemble_managed(self, request: ManagedInput) -> ReimbursementInputsV1:
        from .assembly import assemble_managed
        from .evidence import validate_frozen_evidence

        inputs = assemble_managed(self._context, request)
        validate_frozen_evidence(inputs)
        return inputs

    def search(
        self,
        inputs: ReimbursementInputsV1,
        request: SearchQueries,
        *,
        selections: tuple[PublishedScope, ...] = (),
    ) -> QueryBatchResult:
        from .evidence import search_policy

        return search_policy(self._retrieval, inputs, request, selections=selections)

    def collect_evidence(
        self,
        inputs: ReimbursementInputsV1,
        records: tuple[PolicyEvidence, ...],
        *,
        selections: tuple[PublishedScope, ...] = (),
    ) -> tuple[PublishedEvidence, ...]:
        from .evidence import collect_policy_evidence

        return collect_policy_evidence(
            self._retrieval, inputs, records, selections=selections
        )

    def _currency_codes(self) -> frozenset[str]:
        with self._context.operation(include_fts=False) as session:
            return frozenset(session.scalars(select(Currency.code)))

    def validate_response(
        self,
        inputs: ReimbursementInputsV1,
        claim: ReconciledClaimV1,
        request: TaskRequest,
        submitted: object,
        *,
        records: tuple[PolicyEvidence, ...] = (),
        calculator_version: int = 1,
    ) -> Response:
        from .assessment import validate_response

        evidence = self.collect_evidence(
            inputs, records, selections=request.selected_scopes
        )
        return validate_response(
            inputs,
            claim,
            request,
            submitted,
            policy_evidence=evidence,
            registered_currency_codes=self._currency_codes(),
            calculator_version=calculator_version,
        )

    def assess_policy(
        self,
        inputs: ReimbursementInputsV1,
        claim: ReconciledClaimV1,
        *,
        request: TaskRequest | None = None,
        submitted: object = None,
        records: tuple[PolicyEvidence, ...] = (),
        calculator_version: int = 1,
    ) -> PolicyAssessmentV1:
        from .assessment import assess_policy

        evidence = self.collect_evidence(
            inputs, records, selections=request.selected_scopes if request else ()
        )
        return assess_policy(
            inputs,
            claim,
            request=request,
            submitted=submitted,
            policy_evidence=evidence,
            registered_currency_codes=self._currency_codes(),
            calculator_version=calculator_version,
        )
