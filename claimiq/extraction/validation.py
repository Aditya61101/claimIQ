"""Deterministic document checks shared by the extraction application service."""

import re
from collections.abc import Iterator
from decimal import Decimal

from claimiq.domain.money import Money
from claimiq.extraction.ingestion import Issue
from claimiq.extraction.structured import (
    DischargeSummary,
    HospitalBill,
    LineCoverage,
    PolicySchedule,
    StructuredFacts,
)

_CORE_FIELDS = {
    HospitalBill: ("patient_name", "hospital_name", "currency_code"),
    DischargeSummary: (
        "patient_name",
        "hospital_name",
        "admission_date",
        "discharge_date",
        "reported_diagnosis",
    ),
    PolicySchedule: (
        "insurer_name",
        "policy_number",
        "policyholder_name",
        "coverage_start_date",
        "currency_code",
    ),
}

# This intentionally supports decimal points and conventional Western/Indian
# comma grouping. Consume runs before validation so malformed values cannot be
# matched by a shorter suffix or prefix.
_NUMBER_RUN = r"[0-9]+(?:[.,'’\u00a0\u202f][0-9]+|[ \t][0-9]{3}(?![0-9]))*"
_NUMBER = re.compile(
    rf"(?<![\w.,+\-−/%])(?<![0-9]['’ \t])(?:\((?P<accounting>{_NUMBER_RUN})\)|"
    rf"(?P<signed>[+\-−][ \t\u00a0\u202f]*{_NUMBER_RUN})|(?P<plain>{_NUMBER_RUN}))"
    r"(?![\w+\-−/%]|[.,'’\u00a0\u202f][0-9])"
)
_FORMAT = re.compile(
    r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})"
    r"(?:\.[0-9]+)?"
)
_PREFIX_CURRENCY = re.compile(r"(?:\b([A-Z]{3})|([₹€£¥]))[ \t\u00a0\u202f]*$")
_SUFFIX_CURRENCY = re.compile(r"^[ \t\u00a0\u202f]*(?:([A-Z]{3})\b|([₹€£¥]))")
_SYMBOLS = {"₹": {"INR"}, "€": {"EUR"}, "£": {"GBP"}, "¥": {"CNY", "JPY"}}
_EXTERNAL_SIGN = re.compile(
    r"[+\-−(][ \t\u00a0\u202f]*(?:[A-Z]{3}|[₹€£¥$])?[ \t\u00a0\u202f]*$"
)


def at_path(payload: dict, path: str) -> object:
    value: object = payload
    try:
        for key in path.split("/")[1:]:
            if isinstance(value, dict):
                value = value[key]
            elif isinstance(value, list) and key.isascii() and key.isdecimal():
                value = value[int(key)]
            else:
                raise KeyError
    except (IndexError, KeyError) as exc:
        raise ValueError(
            "The field path does not exist in the structured contract."
        ) from exc
    return value


def money_fields(data: dict | list, prefix: str = "") -> Iterator[tuple[str, int]]:
    pairs = data.items() if isinstance(data, dict) else enumerate(data)
    for key, value in pairs:
        path = f"{prefix}/{key}"
        if isinstance(value, (dict, list)) and key != "unresolved":
            yield from money_fields(value, path)
        elif isinstance(key, str) and key.endswith("_minor") and value is not None:
            yield path, value


def check_facts(
    facts: StructuredFacts,
    payload: dict,
    cited: set[str],
) -> tuple[list[Issue], int | None]:
    unresolved = {item.field_path for item in facts.unresolved}
    issues = []
    for item in facts.unresolved:
        value = at_path(payload, item.field_path)
        if item.field_path.split("/")[1] in {
            "document_type",
            "schema_version",
            "unresolved",
        }:
            raise ValueError("Only reported facts can be marked unresolved.")
        if isinstance(value, dict):
            raise ValueError("Use a field within the object for an unresolved fact.")
        issues.append(Issue(code="UNRESOLVED_FACT", field_path=item.field_path))

    required = [{f"/{key}"} for key in _CORE_FIELDS[type(facts)]]
    if isinstance(facts, PolicySchedule):
        required.append({"/coverage_end_date_exclusive", "/reported_coverage_end_date"})
    if isinstance(facts, HospitalBill):
        required.append(
            {
                "/reported_gross_minor",
                "/reported_net_minor",
                "/reported_billed_minor",
                "/reported_payable_minor",
                "/reported_paid_minor",
                "/line_items",
            }
        )
    uncited = False
    for fields in required:
        populated = {
            path for path in fields if at_path(payload, path) not in (None, [])
        }
        if not (populated or fields & unresolved):
            issues.append(
                Issue(
                    code="MISSING_FACT_DECISION", blocking=True, field_path=min(fields)
                )
            )
        if populated and not cited.intersection(populated | unresolved):
            uncited = True

    amounts = dict(money_fields(payload))
    if amounts and not payload.get("currency_code"):
        raise ValueError("Monetary facts require a document currency.")
    if uncited or amounts.keys() - cited - unresolved:
        issues.append(Issue(code="FACTS_WITHOUT_EVIDENCE"))

    if isinstance(facts, PolicySchedule):
        start, end = facts.coverage_start_date, facts.coverage_end_date_exclusive
        if start and end and start >= end:
            issues.append(Issue(code="COVERAGE_DATE_ORDER"))
        reported = facts.reported_coverage_end_date
        if reported and end and facts.reported_end_date_basis != "UNKNOWN":
            difference = 1 if facts.reported_end_date_basis == "INCLUSIVE" else 0
            if end.toordinal() != reported.toordinal() + difference:
                issues.append(Issue(code="COVERAGE_END_DATE_MISMATCH"))
    else:
        start, end = facts.admission_date, facts.discharge_date
        if start and end and start > end:
            issues.append(Issue(code="HOSPITALIZATION_DATE_ORDER"))

    if not isinstance(facts, HospitalBill):
        return issues, None
    if facts.line_item_coverage is not LineCoverage.COMPLETE:
        issues.append(Issue(code="LINE_ITEMS_NOT_COMPLETE", field_path="/line_items"))
    if facts.line_item_coverage is LineCoverage.COMPLETE and not facts.line_items:
        issues.append(
            Issue(code="COMPLETE_LINES_EMPTY", blocking=True, field_path="/line_items")
        )
    line_amounts = [line.reported_amount_minor for line in facts.line_items]
    if (
        not line_amounts
        or None in line_amounts
        or facts.line_item_coverage is not LineCoverage.COMPLETE
    ):
        if facts.line_sum_basis != "UNSPECIFIED":
            issues.append(Issue(code="LINE_RECONCILIATION_UNRESOLVED"))
        return issues, None
    assert facts.currency_code is not None
    line_sum = Money(
        sum(value for value in line_amounts if value is not None), facts.currency_code
    )
    if facts.line_sum_basis == "REPORTED_GROSS":
        if facts.reported_gross_minor is None:
            issues.append(Issue(code="LINE_RECONCILIATION_UNRESOLVED"))
        elif line_sum != Money(facts.reported_gross_minor, facts.currency_code):
            issues.append(
                Issue(code="LINE_GROSS_DISCREPANCY", field_path="/reported_gross_minor")
            )
    return issues, line_sum.amount_minor


def _currency_agrees(
    text: str, token: re.Match, code: str, registered_codes: set[str]
) -> bool:
    prefix = _PREFIX_CURRENCY.search(text[max(0, token.start() - 32) : token.start()])
    suffix = _SUFFIX_CURRENCY.match(text[token.end() : token.end() + 32])
    for marker in (prefix, suffix):
        if marker:
            explicit, symbol = marker.groups()
            if explicit in registered_codes and explicit != code:
                return False
            if symbol and code not in _SYMBOLS[symbol]:
                return False
    return True


def matching_number(
    text: str,
    quote: str,
    expected: Decimal | Money,
    precision: int,
    registered_codes: set[str],
) -> bool:
    for token in _NUMBER.finditer(text):
        # Only tokens entirely contained in an occurrence of the exact
        # quote are candidates. Test that first; parsing unrelated numeric
        # tokens and testing their currencies cannot make them evidence.
        first = max(0, token.end() - len(quote))
        if text.find(quote, first, token.start() + len(quote)) < 0:
            continue
        accounting, signed, plain = token.groups()
        # A detached sign or accounting marker (e.g. "- INR 100") must not
        # make the unsigned suffix usable as evidence.
        if plain and (
            _EXTERNAL_SIGN.search(text[max(0, token.start() - 32) : token.start()])
            or text[token.end() : token.end() + 1] == ")"
        ):
            continue
        number = (accounting or signed or plain).lstrip("+−- \t\u00a0\u202f")
        if len(number) > 40 or not _FORMAT.fullmatch(number):
            continue
        value = Decimal(number.replace(",", ""))
        if accounting or (signed and signed.startswith(("-", "−"))):
            value = value.copy_negate()
        if isinstance(expected, Money):
            if not _currency_agrees(
                text, token, expected.currency_code, registered_codes
            ):
                continue
            try:
                match = (
                    Money.from_major(value, expected.currency_code, precision)
                    == expected
                )
            except (ValueError, OverflowError):
                continue
        else:
            match = value == expected
        if match:
            return True
    return False
