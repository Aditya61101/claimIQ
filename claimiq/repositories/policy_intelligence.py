from collections import defaultdict
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from claimiq.models.policy_context import PrintedClauseAnchor, PrintedClauseKey
from claimiq.models.policy_intelligence import (
    PolicyChunk,
    PolicyChunkGeneration,
    PolicyChunkReceipt,
    PolicyChunkSpan,
)
from claimiq.policy_intelligence.chunking import PreparedChunk
from claimiq.policy_intelligence.contracts import ChunkMetadata, SourceSpan
from claimiq.services.common import invalid


class PolicyChunkRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def by_operation(
        self, extraction_id: UUID, key: str
    ) -> PolicyChunkGeneration | None:
        return self.session.scalar(
            select(PolicyChunkGeneration).where(
                PolicyChunkGeneration.extraction_id == extraction_id,
                PolicyChunkGeneration.operation_key == key,
            )
        )

    def next_sequence(self, extraction_id: UUID) -> int:
        maximum = self.session.scalar(
            select(func.max(PolicyChunkGeneration.sequence)).where(
                PolicyChunkGeneration.extraction_id == extraction_id
            )
        )
        return (maximum or 0) + 1

    @staticmethod
    def chunks(generation_id: UUID) -> Select[tuple[PolicyChunk]]:
        return (
            select(PolicyChunk)
            .where(PolicyChunk.generation_id == generation_id)
            .order_by(PolicyChunk.ordinal)
        )

    def receipt(self, generation_id: UUID, key: str) -> PolicyChunkReceipt | None:
        return self.session.get(PolicyChunkReceipt, (generation_id, key))

    def append(
        self,
        generation: PolicyChunkGeneration,
        chunks: tuple[PreparedChunk, ...],
        *,
        assigned_ids: tuple[UUID | None, ...] | None = None,
    ) -> tuple[UUID, ...]:
        rows = []
        identities = assigned_ids if assigned_ids is not None else (None,) * len(chunks)
        for ordinal, (chunk, chunk_id) in enumerate(
            zip(chunks, identities, strict=True), generation.chunk_count + 1
        ):
            rows.append(
                PolicyChunk(
                    **({"id": chunk_id} if chunk_id is not None else {}),
                    generation_id=generation.id,
                    extraction_id=generation.extraction_id,
                    ordinal=ordinal,
                    first_block=chunk.first,
                    last_block=chunk.last,
                    metadata_payload=chunk.metadata.model_dump(mode="json"),
                    digest=chunk.digest,
                )
            )
        self.session.add_all(rows)
        self.session.flush()
        self.session.add_all(
            PrintedClauseKey(
                chunk_key=row.row_key, label=chunk.metadata.printed_clause.label
            )
            for row, chunk in zip(rows, chunks, strict=True)
            if chunk.metadata.printed_clause is not None
        )
        self.session.add_all(
            PrintedClauseAnchor(
                chunk_key=row.row_key, ordinal=ordinal, label=entry.label
            )
            for row, chunk in zip(rows, chunks, strict=True)
            for ordinal, entry in enumerate(chunk.metadata.printed_clauses, 1)
        )
        self.session.add_all(
            PolicyChunkSpan(
                chunk_key=row.row_key,
                extraction_id=generation.extraction_id,
                ordinal=ordinal,
                **span.model_dump(),
            )
            for row, chunk in zip(rows, chunks, strict=True)
            for ordinal, span in enumerate(chunk.spans, 1)
        )
        generation.chunk_count += len(rows)
        generation.span_count += sum(len(chunk.spans) for chunk in chunks)
        generation.blocks_covered = chunks[-1].last
        return tuple(row.id for row in rows)

    def spans(self, chunk: PolicyChunk) -> tuple[SourceSpan, ...]:
        return tuple(
            SourceSpan.model_validate(row)
            for row in self.session.scalars(
                select(PolicyChunkSpan)
                .where(PolicyChunkSpan.chunk_key == chunk.row_key)
                .order_by(PolicyChunkSpan.ordinal)
            )
        )

    def prepared_chunks(self, generation_id: UUID) -> tuple[PreparedChunk, ...]:
        return tuple(chunk for _, chunk in self.generation_chunks(generation_id))

    def generation_chunks(
        self, generation_id: UUID
    ) -> tuple[tuple[PolicyChunk, PreparedChunk], ...]:
        by_chunk: dict[int, list[SourceSpan]] = defaultdict(list)
        for row in self.session.scalars(
            select(PolicyChunkSpan)
            .join(PolicyChunk, PolicyChunk.row_key == PolicyChunkSpan.chunk_key)
            .where(PolicyChunk.generation_id == generation_id)
            .order_by(PolicyChunkSpan.chunk_key, PolicyChunkSpan.ordinal)
        ):
            by_chunk[row.chunk_key].append(SourceSpan.model_validate(row))
        result = []
        for ordinal, row in enumerate(
            self.session.scalars(self.chunks(generation_id)), 1
        ):
            if ordinal != row.ordinal:
                raise invalid("Stored chunk ordinals are inconsistent.")
            result.append(
                (
                    row,
                    PreparedChunk(
                        first=row.first_block,
                        last=row.last_block,
                        spans=tuple(by_chunk[row.row_key]),
                        metadata=ChunkMetadata.model_validate(row.metadata_payload),
                        digest=row.digest,
                    ),
                )
            )
        return tuple(result)
