from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from claimiq.core.database import Base
from claimiq.models.common import UpdatedAt, UUIDPrimaryKey, text_length

if TYPE_CHECKING:
    from claimiq.models.claim import Claim
    from claimiq.models.policy import Policy


class Person(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "persons"
    __table_args__ = (text_length("full_name", 255, nonblank=True),)

    full_name: Mapped[str] = mapped_column(String(255))
    date_of_birth: Mapped[date | None]

    policies: Mapped[list[Policy]] = relationship(
        back_populates="policyholder", lazy="raise", passive_deletes="all"
    )
    claims: Mapped[list[Claim]] = relationship(
        back_populates="person", lazy="raise", passive_deletes="all"
    )
