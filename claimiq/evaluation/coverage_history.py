"""Freeze reviewed history provenance without changing historical snapshots."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.evaluation.contracts import FrozenHistoryReceipt, HistoryProvenance
from claimiq.models import (
    CoverageHistoryAttestation,
    CoverageHistoryRevision,
    CoveragePool,
    PolicyPeriod,
)
from claimiq.services.common import invalid


def freeze_history_provenance(
    session: Session, pools: dict[UUID, tuple[CoveragePool, PolicyPeriod]]
) -> dict[UUID, HistoryProvenance]:
    if not pools:
        return {}
    active = {
        state.coverage_pool_id: (state.active_attestation_id, receipt)
        for state, receipt in session.execute(
            select(CoverageHistoryRevision, CoverageHistoryAttestation)
            .outerjoin(
                CoverageHistoryAttestation,
                CoverageHistoryAttestation.id
                == CoverageHistoryRevision.active_attestation_id,
            )
            .where(CoverageHistoryRevision.coverage_pool_id.in_(pools))
        )
    }
    result = {}
    for pool_id, (pool, period) in pools.items():
        active_id, receipt = active.get(pool_id, (None, None))
        if active_id is None:
            kind = "UNATTESTED"
            if pool.history_status == "COMPLETE":
                kind = "LEGACY_UNVERIFIED"
            result[pool_id] = HistoryProvenance(kind=kind)
            continue
        if (
            receipt is None
            or receipt.coverage_pool_id != pool_id
            or receipt.currency_code != period.currency_code
            or pool.history_status != "COMPLETE"
            or pool.history_as_of_date != receipt.cutoff
            or not period.start_date <= receipt.cutoff < period.end_date_exclusive
        ):
            raise invalid("Active coverage history receipt is inconsistent.")
        result[pool_id] = HistoryProvenance(
            kind="USER_ATTESTED",
            receipt=FrozenHistoryReceipt.model_validate(receipt, from_attributes=True),
        )
    return result
