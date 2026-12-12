from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CHAR,
    JSON,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from claimiq.core.database import Base
from claimiq.evaluation.types import (
    EvaluationMode,
    EvaluationStatus,
    TaskKind,
    TaskStatus,
)
from claimiq.models.common import (
    CreatedAt,
    UTCDateTime,
    UUIDPrimaryKey,
    enum_column,
    integer_check,
    text_length,
    utc_now,
)


def _digest_check(column: str) -> CheckConstraint:
    return CheckConstraint(
        f"length({column}) = 64 AND {column} NOT GLOB '*[^0-9a-f]*' "
        f"AND instr({column}, char(0)) = 0",
        name=f"{column}_format",
    )


class EvaluationRun(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "evaluation_runs"
    __table_args__ = (
        text_length("workflow_type", 100, nonblank=True),
        text_length("engine_version", 50, nonblank=True),
        text_length("error_code", 100, nonblank=True),
        integer_check("workflow_version", "workflow_version > 0"),
        integer_check(
            "result_schema_version", "result_schema_version > 0", nullable=True
        ),
        CheckConstraint("(mode = 'QUICK') = (claim_id IS NULL)", name="mode_claim"),
        CheckConstraint(
            "(result_payload IS NULL) = (result_schema_version IS NULL) "
            "AND (status = 'COMPLETED') = (result_payload IS NOT NULL) "
            "AND (result_payload IS NULL OR json_type(result_payload) = 'object')",
            name="result_pair",
        ),
        CheckConstraint(
            "(status IN ('COMPLETED', 'FAILED', 'CANCELLED')) "
            "= (finished_at IS NOT NULL) "
            "AND (status NOT IN ('RUNNING', 'AWAITING_REASONING', "
            "'AWAITING_USER_INPUT', 'COMPLETED') OR started_at IS NOT NULL) "
            "AND (status <> 'CREATED' OR started_at IS NULL) "
            "AND (started_at IS NULL OR started_at >= created_at) "
            "AND (finished_at IS NULL OR "
            "finished_at >= coalesce(started_at, created_at)) "
            "AND updated_at >= coalesce(finished_at, started_at, created_at)",
            name="lifecycle_times",
        ),
        CheckConstraint(
            "(status IN ('FAILED', 'RECOVERY_REQUIRED')) = (error_code IS NOT NULL)",
            name="error_status",
        ),
        Index("ix_evaluation_runs_claim_created", "claim_id", "created_at"),
        Index("ix_evaluation_runs_status_updated", "status", "updated_at"),
        Index("ix_evaluation_runs_created_id", "created_at", "id"),
    )

    claim_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("claims.id", ondelete="RESTRICT")
    )
    mode: Mapped[EvaluationMode] = mapped_column(enum_column(EvaluationMode, "mode"))
    status: Mapped[EvaluationStatus] = mapped_column(
        enum_column(EvaluationStatus, "status")
    )
    workflow_type: Mapped[str] = mapped_column(String(100))
    workflow_version: Mapped[int]
    engine_version: Mapped[str] = mapped_column(String(50))
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    result_schema_version: Mapped[int | None]
    error_code: Mapped[str | None] = mapped_column(String(100))
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utc_now, onupdate=utc_now, sort_order=1
    )

    snapshot: Mapped["EvaluationSnapshot"] = relationship(
        lazy="raise",
        back_populates="evaluation",
        passive_deletes="all",
    )
    tasks: Mapped[list["ReasoningTask"]] = relationship(
        lazy="raise",
        back_populates="evaluation",
        passive_deletes="all",
    )


class EvaluationSnapshot(CreatedAt, Base):
    __tablename__ = "evaluation_snapshots"
    __table_args__ = (
        integer_check("schema_version", "schema_version > 0"),
        _digest_check("payload_sha256"),
        CheckConstraint("json_type(payload) = 'object'", name="object_payload"),
    )

    evaluation_id: Mapped[UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    schema_version: Mapped[int]
    payload: Mapped[dict[str, Any]] = mapped_column(JSON(none_as_null=True))
    payload_sha256: Mapped[str] = mapped_column(CHAR(64))

    evaluation: Mapped[EvaluationRun] = relationship(
        lazy="raise", back_populates="snapshot"
    )


class ReasoningTask(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "reasoning_tasks"
    __table_args__ = (
        UniqueConstraint("evaluation_id", "sequence_number"),
        UniqueConstraint("evaluation_id", "interrupt_id"),
        integer_check("sequence_number", "sequence_number > 0"),
        integer_check("task_version", "task_version > 0"),
        text_length("task_type", 100, nonblank=True),
        text_length("interrupt_id", 200, nonblank=True),
        _digest_check("response_sha256"),
        CheckConstraint("json_type(request_payload) = 'object'", name="object_request"),
        CheckConstraint(
            "(response_payload IS NULL) = (response_sha256 IS NULL) "
            "AND (response_payload IS NULL) = (accepted_at IS NULL) "
            "AND (response_payload IS NULL OR json_type(response_payload) = 'object') "
            "AND (status <> 'PENDING' OR accepted_at IS NULL) "
            "AND (status NOT IN ('RESPONSE_ACCEPTED', 'APPLIED') "
            "OR accepted_at IS NOT NULL) "
            "AND (status = 'APPLIED') = (applied_at IS NOT NULL) "
            "AND (accepted_at IS NULL OR accepted_at >= created_at) "
            "AND (applied_at IS NULL OR applied_at >= accepted_at)",
            name="response_lifecycle",
        ),
        Index(
            "uq_reasoning_tasks_unresolved",
            "evaluation_id",
            unique=True,
            sqlite_where=text("status IN ('PENDING', 'RESPONSE_ACCEPTED')"),
        ),
    )

    evaluation_id: Mapped[UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT")
    )
    sequence_number: Mapped[int]
    task_type: Mapped[str] = mapped_column(String(100))
    task_version: Mapped[int]
    task_kind: Mapped[TaskKind] = mapped_column(enum_column(TaskKind, "task_kind"))
    status: Mapped[TaskStatus] = mapped_column(enum_column(TaskStatus, "status"))
    interrupt_id: Mapped[str] = mapped_column(Text)
    request_payload: Mapped[dict[str, Any]] = mapped_column(JSON(none_as_null=True))
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    response_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    evaluation: Mapped[EvaluationRun] = relationship(
        lazy="raise", back_populates="tasks"
    )


class EvaluationEvidenceBatch(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "evaluation_evidence_batches"
    __table_args__ = (
        UniqueConstraint("evaluation_id", "batch_key"),
        text_length("batch_key", 160, nonblank=True),
        integer_check("schema_version", "schema_version = 1"),
        _digest_check("input_sha256"),
        _digest_check("payload_sha256"),
        CheckConstraint("json_type(payload) = 'object'", name="object_payload"),
    )

    evaluation_id: Mapped[UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT")
    )
    batch_key: Mapped[str] = mapped_column(String(160))
    schema_version: Mapped[int]
    input_sha256: Mapped[str] = mapped_column(CHAR(64))
    payload_sha256: Mapped[str] = mapped_column(CHAR(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON(none_as_null=True))
