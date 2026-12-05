"""Wire projections for extraction discovery, submissions and bounded reads."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from claimiq.domain.enums import DocumentType
from claimiq.extraction.ingestion import (
    Coverage,
    Issue,
    Position,
    RawBatch,
    SchemaVersionOne,
    StoredUnit,
    UnitReceipt,
)
from claimiq.extraction.structured import MAX_EVIDENCE, EvidenceInput, EvidenceRecord
from claimiq.extraction.types import Classification, ExtractionState, SourceLayout
from claimiq.mcp.contracts import FileDigest, InboxFilename
from claimiq.services.contracts import DocumentInput, Input, Page, Record
from claimiq.storage.local import DocumentCategory

WireMode = Literal["FULL_CONTENT", "EVIDENCE_ONLY"]
P0Type = Literal["HOSPITAL_BILL", "DISCHARGE_SUMMARY", "POLICY_SCHEDULE"]
FactsState = Literal["NOT_SUPPORTED", "MISSING", "INCOMPLETE", "PRESENT"]
NextStep = Literal[
    "run_local",
    "submit_raw",
    "read_raw",
    "discover_schema",
    "submit_facts",
    "finalize",
    "reprocess",
]


class DiscoveryPage(Page):
    limit: int = Field(default=12, ge=1, le=50, strict=True)


class ResultsPage[T](Record):
    items: list[T]
    next_offset: int | None


class AllDocuments(Input):
    kind: Literal["latest"]


class UnassociatedDocuments(Input):
    kind: Literal["unassociated"]


class ClaimDocuments(Input):
    kind: Literal["claim"]
    claim_id: UUID


class PinnedDocuments(Input):
    kind: Literal["policy_version"]
    policy_version_id: UUID


class RevisionHistory(Input):
    kind: Literal["document"]
    document_id: UUID


class DocumentFingerprint(Input):
    kind: Literal["sha256"]
    sha256: FileDigest


class DocumentList(Input):
    scope: Annotated[
        AllDocuments
        | UnassociatedDocuments
        | ClaimDocuments
        | PinnedDocuments
        | RevisionHistory
        | DocumentFingerprint,
        Field(discriminator="kind"),
    ] = AllDocuments(kind="latest")
    page: DiscoveryPage = DiscoveryPage()


class StagingDestination(Record):
    inbox_path: str = Field(
        description="Use only for copying a user-authorized synthetic file."
    )
    max_file_size_bytes: int


class UnassociatedImport(Input):
    filename: InboxFilename
    sha256: FileDigest = Field(
        description="Lowercase SHA-256 of the original attachment."
    )
    category: DocumentCategory
    document: DocumentInput


class AssociateDocument(Input):
    revision_id: UUID = Field(description="Exact policy pin or latest claim revision.")
    target: Literal["claim", "policy_version"]
    target_id: UUID = Field(description="Editable claim ID or draft policy version ID.")


class ExtractionList(Input):
    revision_id: UUID | None = Field(
        default=None,
        description="Exact revision ID. Omit to search the workspace.",
    )
    unfinished_only: bool = Field(
        default=False, description="Select drafts, ingestion and review."
    )
    page: DiscoveryPage = DiscoveryPage()


class ExtractionId(Input):
    extraction_id: UUID = Field(
        description="From start_document_extraction or list_document_extractions."
    )


class ExtractionOptions(Input):
    mode: WireMode = Field(
        default="FULL_CONTENT",
        description="Account for all units or submit claim excerpts.",
    )
    classification: Classification | None = Field(
        default=None, description="Omit to use the type declared at document import."
    )


class ExtractionStart(ExtractionOptions):
    revision_id: UUID = Field(
        description="Exact revision ID from import_document or list_documents."
    )


class ExtractionUpdate(ExtractionId):
    action: Literal["local", "finalize", "cancel"] = Field(
        description="Parse locally, check finalization, or cancel this version."
    )


class ExtractionReprocess(ExtractionId):
    options: ExtractionOptions | None = Field(
        default=None, description="Omit to inherit the prior contract."
    )
    retain_raw: bool = Field(
        default=False, description="Copy accepted units with new evidence anchor IDs."
    )
    exclude_positions: tuple[Position, ...] = Field(
        default=(),
        max_length=256,
        description="Unit positions to replace when retaining raw content.",
    )


class RawSubmission(ExtractionId):
    batch: RawBatch


class UnitPage(Page):
    limit: int = Field(default=1, ge=1, le=8, strict=True)
    offset: int = Field(default=0, ge=0, le=256, strict=True)


class RawRead(ExtractionId):
    model_config = ConfigDict(
        json_schema_extra={
            "dependentRequired": {"segment_position": ["position"]},
            "allOf": [
                {"not": {"required": ["position", "page"]}},
                {
                    "if": {
                        "required": ["view"],
                        "properties": {"view": {"const": "anchors"}},
                    },
                    "then": {"not": {"required": ["segment_position"]}},
                },
            ],
        }
    )
    page: UnitPage = UnitPage()
    view: Literal["content", "anchors"] = "content"
    position: Position | None = Field(
        default=None, description="Exact submitted source unit position."
    )
    segment_position: Annotated[int, Field(strict=True, ge=1, le=128)] | None = Field(
        default=None, description="Select one segment within position."
    )

    @model_validator(mode="after")
    def check_selector(self) -> Self:
        if {"position", "page"} <= self.model_fields_set or (
            "segment_position" in self.model_fields_set
            and (self.position is None or self.view == "anchors")
        ):
            raise ValueError(
                "Select either a page of units or a position and optional segment."
            )
        return self


class SchemaLookup(Input):
    document_type: P0Type | None = Field(
        default=None, description="Omit to list supported contracts."
    )
    schema_version: SchemaVersionOne = 1


class SchemaKey(Record):
    document_type: P0Type
    schema_version: Literal[1]


class SchemaCatalogue(Record):
    contracts: tuple[SchemaKey, ...]


class FactsSchema(SchemaKey):
    json_schema: dict = Field(
        description="Validate only the facts object against this schema."
    )
    evidence_examples: tuple[dict, ...]
    evidence_hint: str


class FactsEnvelope(Input):
    """Select the facts contract. Fetch its fields with get_extraction_schema."""

    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)
    document_type: P0Type
    schema_version: SchemaVersionOne


class FactsSubmission(ExtractionId):
    facts: FactsEnvelope
    evidence: tuple[EvidenceInput, ...] = Field(
        default=(),
        max_length=MAX_EVIDENCE,
        description="Use raw receipt anchors. See get_extraction_schema for examples.",
    )


class FactsRead(ExtractionId):
    view: Literal["summary", "facts", "evidence", "full"] = "summary"


class ExtractionSummary(Record):
    extraction_id: UUID
    revision_id: UUID
    document_id: UUID
    category: DocumentCategory
    classification: Classification
    version: int
    state: ExtractionState
    mode: WireMode
    layout: SourceLayout
    previous_extraction_id: UUID | None


class MutationAck(Record):
    extraction_id: UUID
    revision_id: UUID
    version: int
    state: ExtractionState
    mode: WireMode
    layout: SourceLayout
    classification: Classification
    submitted_units: int
    unreadable_units: int
    independently_known_units: int | None
    host_claimed_units: int | None
    structured_status: FactsState
    indexing_ready: bool
    issues: tuple[Issue, ...]
    issue_count: int
    next_steps: tuple[NextStep, ...]


class RawAck(MutationAck):
    submitted: tuple[UnitReceipt, ...]


class FactsAck(MutationAck):
    structured_id: UUID
    evidence_counts: dict[str, int]
    derived_line_sum_minor: int | None


class ExtractionDetail(Record):
    extraction: ExtractionSummary
    declared_type: DocumentType
    revision_sha256: str
    raw_schema_version: int
    coverage: Coverage
    structured_status: FactsState
    evidence_counts: dict[str, int]
    issues: tuple[Issue, ...]
    local_warnings: tuple[str, ...]
    next_steps: tuple[NextStep, ...]


class RawContent(Record):
    extraction_id: UUID
    revision_id: UUID
    schema_version: Literal[1]
    units: tuple[StoredUnit, ...]
    next_offset: int | None


class RawAnchors(Record):
    extraction_id: UUID
    revision_id: UUID
    schema_version: Literal[1]
    anchors: tuple[UnitReceipt, ...]
    next_offset: int | None


class FactsView(Record):
    extraction_id: UUID
    structured_id: UUID | None
    issues: tuple[Issue, ...] = ()
    derived_line_sum_minor: int | None = None
    facts: dict | None = None
    evidence: tuple[EvidenceRecord, ...] | None = None
