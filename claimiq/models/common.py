from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Enum, Uuid
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """Persist UTC and restore tzinfo when SQLite returns a naive datetime."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("Event timestamps must include a timezone")
        utc_value = value.astimezone(UTC)
        return utc_value.replace(tzinfo=None) if dialect.name == "sqlite" else utc_value

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        return (
            value.replace(tzinfo=UTC)
            if value.utcoffset() is None
            else value.astimezone(UTC)
        )


def utc_now() -> datetime:
    return datetime.now(UTC)


class UUIDPrimaryKey:
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)


class CreatedAt:
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class UpdatedAt(CreatedAt):
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utc_now, onupdate=utc_now
    )


def enum_column[E: StrEnum](enum_class: type[E], name: str) -> Enum:
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )


def text_length(column: str, limit: int, *, nonblank: bool = False) -> CheckConstraint:
    # SQLite trim defaults to ASCII space only. Include Unicode whitespace.
    whitespace = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,"
    whitespace += "8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
    condition = f"length({column}) <= {limit} AND instr({column}, char(0)) = 0"
    if nonblank:
        condition += f" AND length(trim({column}, {whitespace})) > 0"
    return CheckConstraint(condition, name=f"{column}_length")


def integer_check(
    column: str, condition: str, *, nullable: bool = False
) -> CheckConstraint:
    predicate = f"(typeof({column}) = 'integer' AND {condition})"
    if nullable:
        predicate = f"{column} IS NULL OR {predicate}"
    return CheckConstraint(predicate, name=f"{column}_range")
