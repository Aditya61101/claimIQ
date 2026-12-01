from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select

from claimiq.domain.money import Money
from claimiq.models import Currency, Person
from claimiq.services.common import ServiceContext, currency, insert, invalid, require
from claimiq.services.contracts import (
    DEFAULT_PAGE,
    CurrencyRecord,
    Page,
    PersonInput,
    PersonRecord,
)


class CurrencyService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    def list(
        self, *, active_only: bool = True, page: Page = DEFAULT_PAGE
    ) -> list[CurrencyRecord]:
        with self._context.operation() as session:
            statement = select(Currency)
            if active_only:
                statement = statement.where(Currency.is_active.is_(True))
            rows = session.scalars(
                statement.order_by(Currency.code).limit(page.limit).offset(page.offset)
            )
            return [CurrencyRecord.model_validate(row) for row in rows]

    def get(self, code: str, *, require_active: bool = False) -> CurrencyRecord:
        with self._context.operation() as session:
            return CurrencyRecord.model_validate(
                currency(session, code, active=require_active)
            )

    def money(
        self,
        amount: Decimal,
        code: str,
        *,
        rounding: str | None = None,
        historical: bool = False,
    ) -> Money:
        with self._context.operation() as session:
            spec = currency(session, code, active=not historical)
            try:
                return Money.from_major(
                    amount, spec.code, spec.minor_unit, rounding=rounding
                )
            except (ValueError, TypeError) as exc:
                raise invalid(
                    "The amount does not match the currency precision."
                ) from exc


class PersonService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    def create(self, data: PersonInput) -> PersonRecord:
        if data.date_of_birth and data.date_of_birth > date.today():
            raise invalid("Date of birth cannot be in the future.")
        with self._context.operation(write=True) as session:
            return PersonRecord.model_validate(
                insert(session, Person(**data.model_dump()))
            )

    def get(self, person_id: UUID) -> PersonRecord:
        with self._context.operation() as session:
            return PersonRecord.model_validate(require(session, Person, person_id))

    def list(
        self, *, query: str | None = None, page: Page = DEFAULT_PAGE
    ) -> list[PersonRecord]:
        with self._context.operation() as session:
            statement = select(Person)
            if query:
                statement = statement.where(
                    Person.full_name.icontains(query, autoescape=True)
                )
            rows = session.scalars(
                statement.order_by(func.lower(Person.full_name), Person.id)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [PersonRecord.model_validate(row) for row in rows]

    def update(self, person_id: UUID, data: PersonInput) -> PersonRecord:
        if data.date_of_birth and data.date_of_birth > date.today():
            raise invalid("Date of birth cannot be in the future.")
        with self._context.operation(write=True) as session:
            row = require(session, Person, person_id)
            row.full_name = data.full_name
            row.date_of_birth = data.date_of_birth
            session.flush()
            return PersonRecord.model_validate(row)
