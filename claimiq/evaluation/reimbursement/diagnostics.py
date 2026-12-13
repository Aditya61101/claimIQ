"""Safe, structured diagnostics for reimbursement response validation.

These exceptions carry only developer-authored guidance. Never put evidence text,
caller identifiers or arbitrary exception messages in a public diagnostic.
"""

from pydantic import ValidationError


class RuleViolation(ValueError):
    def __init__(self, category: str, path: str, expected: str) -> None:
        super().__init__(expected)
        self.category = category
        self.path = path
        self.expected = expected

    def detail(self, prefix: str = "") -> dict[str, str]:
        path = ".".join(part for part in (prefix, self.path) if part)
        return {
            "path": path or "$",
            "category": self.category,
            "expected": self.expected,
        }


class NestedValidation(ValueError):
    """Retain the exact trusted schema for a deferred Pydantic error."""

    def __init__(self, error: ValidationError, schema: dict, path: str) -> None:
        super().__init__("Invalid reimbursement response structure.")
        self.error = error
        self.schema = schema
        self.path = path
