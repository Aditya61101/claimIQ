from sqlalchemy import CHAR, Boolean, CheckConstraint, SmallInteger, String, true
from sqlalchemy.orm import Mapped, mapped_column

from claimiq.core.database import Base
from claimiq.domain.money import MAX_CURRENCY_PRECISION
from claimiq.models.common import integer_check, text_length


class Currency(Base):
    __tablename__ = "currencies"
    __table_args__ = (
        CheckConstraint(
            "code GLOB '[A-Z][A-Z][A-Z]' AND length(code) = 3 "
            "AND instr(code, char(0)) = 0",
            name="code_format",
        ),
        text_length("name", 100, nonblank=True),
        integer_check(
            "minor_unit", f"minor_unit BETWEEN 0 AND {MAX_CURRENCY_PRECISION}"
        ),
    )

    code: Mapped[str] = mapped_column(CHAR(3), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    minor_unit: Mapped[int] = mapped_column(SmallInteger)
    is_active: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="is_active"),
        default=True,
        server_default=true(),
    )
