"""Deterministic, source-preserving claim and invoice reconciliation."""

from collections import defaultdict
from datetime import date
from itertools import combinations

from claimiq.domain.money import Money
from claimiq.extraction.structured import ExpenseCategory, LineCoverage

from .contracts import (
    DATE_FIELDS,
    EPISODE,
    Adjustment,
    AdjustmentBasisDecision,
    ChargeObservation,
    DerivedEvidence,
    Episode,
    Expense,
    FactObservation,
    InapplicableFact,
    InvoiceBasisDecision,
    InvoiceCluster,
    InvoiceObservation,
    Issue,
    MoneyValue,
    NormalizedObservation,
    ReconciledClaimV1,
    ReconciliationDecision,
    ReimbursementInputsV1,
    Relationship,
    ResolvedFact,
    ServiceAttribution,
    UserEvidence,
    stable_id,
    unique,
)


def fact_id(subject: str, field: str) -> str:
    return stable_id("fact", subject, field)


def normalize(item: FactObservation) -> NormalizedObservation:
    value = item.value
    if item.field in DATE_FIELDS or item.field in {"PATIENT_ID", "HOSPITAL_ID"}:
        normalized = value.strip()
    else:
        normalized = " ".join(value.casefold().split())
    return NormalizedObservation(reported=item, normalized=normalized)


def _fact_findings(inputs, clarifications, inapplicable):
    observations = tuple(
        sorted(
            (normalize(item) for item in (*inputs.facts, *clarifications)),
            key=lambda item: item.reported.id,
        )
    )
    groups = defaultdict(list)
    for observation in observations:
        item = observation.reported
        groups[item.subject, item.field].append(observation)
    for field in ("ADMISSION", "DISCHARGE", "PATIENT_ID", "HOSPITAL_ID"):
        groups.setdefault((EPISODE, field), [])
    for invoice in inputs.invoices:
        field = "PAYMENT_DATE" if invoice.kind == "RECEIPT" else "INVOICE_DATE"
        groups.setdefault((invoice.id, field), [])
    facts, issues = [], []
    for (subject, field), items in sorted(groups.items()):
        identifier = fact_id(subject, field)
        candidates = tuple(item.reported.id for item in items)
        dependency = (
            ("benefit-trigger", "coverage")
            if field in DATE_FIELDS
            else ("episode-identity",)
        )
        affected = (subject, *dependency)
        if (decision := inapplicable.pop(identifier, None)) is not None:
            if items or field in {
                "ADMISSION",
                "DISCHARGE",
                "PATIENT_ID",
                "HOSPITAL_ID",
            }:
                raise ValueError(
                    "Inapplicability conflicts with a required or observed fact."
                )
            facts.append(
                ResolvedFact(
                    id=identifier,
                    subject=subject,
                    field=field,
                    state="NOT_APPLICABLE",
                    candidates=candidates,
                    affects=affected,
                    rule="evidenced-inapplicability@1",
                    resolution_evidence=decision.evidence,
                )
            )
            continue
        confirmed = [
            item for item in items if item.reported.confirmation == "CLARIFIED"
        ]
        compared = confirmed or items
        values = {(item.normalized, item.reported.issuer) for item in compared}
        selected = compared[0] if len(values) == 1 else None
        state = "RESOLVED" if selected else "CONFLICTED" if items else "MISSING"
        if selected and (
            field in {"PATIENT_NAME", "HOSPITAL_NAME"}
            or field in {"PATIENT_ID", "HOSPITAL_ID"}
            and not selected.reported.issuer
        ):
            state = "PROVISIONAL"
        if state == "CONFLICTED":
            issues.append(
                Issue(
                    code="FACT_CONFLICT",
                    affects=(identifier, *affected),
                    clarification=f"Resolve competing observations for {field}.",
                )
            )
        rule = (
            ("explicit-clarification@1" if confirmed else "exact-normalization@1")
            if selected
            else ("competing-values@1" if items else "absent@1")
        )
        facts.append(
            ResolvedFact(
                id=identifier,
                subject=subject,
                field=field,
                state=state,
                candidates=candidates,
                selected=selected.reported.id if selected else None,
                value=selected.normalized if selected else None,
                rejected=tuple(
                    item.reported.id
                    for item in items
                    if selected
                    and (item.normalized, item.reported.issuer)
                    != (selected.normalized, selected.reported.issuer)
                ),
                rule=rule,
                affects=affected,
                clarification_id=selected.reported.id
                if selected and confirmed
                else None,
            )
        )
    if inapplicable:
        raise ValueError("Inapplicability refers to an unknown fact.")
    episode_facts = {item.field: item for item in facts if item.subject == EPISODE}
    days = {
        field: date.fromisoformat(episode_facts[field].value)
        if episode_facts[field].state == "RESOLVED" and episode_facts[field].value
        else None
        for field in ("ADMISSION", "DISCHARGE")
    }
    if (
        days["ADMISSION"]
        and days["DISCHARGE"]
        and days["ADMISSION"] > days["DISCHARGE"]
    ):
        issues.append(
            Issue(
                code="INVALID_STAY_ORDER",
                affects=(EPISODE, "benefit-trigger", "coverage"),
            )
        )
        days = dict.fromkeys(days)
    return (
        observations,
        tuple(facts),
        Episode(
            admission=days["ADMISSION"],
            discharge=days["DISCHARGE"],
            patient_identity=episode_facts["PATIENT_ID"].state,
            hospital_identity=episode_facts["HOSPITAL_ID"].state,
        ),
        issues,
    )


def _check_cycles(edges):
    parents = defaultdict(set)
    for child, parent in edges:
        parents[child].add(parent)
    pending = set(parents)
    while pending:
        ready = {node for node in pending if not parents[node] & pending}
        if not ready:
            raise ValueError("Cyclic expense relationships.")
        pending -= ready


def _validate_relationships(invoices, charges, adjustments, relationships, evidence):
    parties = invoices | charges | adjustments
    for item in relationships:
        if item.source == item.target or {item.source, item.target} - parties.keys():
            raise ValueError("Invalid relationship endpoints.")
        if set(item.evidence) - evidence.keys():
            raise ValueError("Invalid relationship evidence.")
        source, target = parties[item.source], parties[item.target]
        charge_pair = isinstance(source, ChargeObservation) and isinstance(
            target, ChargeObservation
        )
        invoice_pair = isinstance(source, InvoiceObservation) and isinstance(
            target, InvoiceObservation
        )
        match item.kind:
            case "DUPLICATE_OF" | "POSSIBLE_DUPLICATE" | "DISTINCT" | "SUPERSEDES":
                valid = charge_pair or invoice_pair
                if valid and invoice_pair:
                    valid = source.kind == target.kind
            case "ITEMIZES":
                valid = (
                    invoice_pair
                    and source.kind == "ITEMIZATION"
                    and target.kind == "INVOICE"
                )
            case "INCLUDED_IN":
                valid = isinstance(source, ChargeObservation) and isinstance(
                    target, InvoiceObservation
                )
                valid = valid and target.kind == "INVOICE"
            case "ADJUSTS":
                valid = (
                    isinstance(source, Adjustment)
                    or isinstance(source, InvoiceObservation)
                    and source.kind == "CREDIT_NOTE"
                ) and isinstance(target, InvoiceObservation | ChargeObservation)
            case "PAYS":
                valid = (
                    isinstance(source, InvoiceObservation)
                    and source.kind == "RECEIPT"
                    or isinstance(source, Adjustment)
                    and source.basis == "PAYMENT"
                ) and isinstance(target, InvoiceObservation | ChargeObservation)
        if not valid:
            raise ValueError("Invalid relationship direction or record kind.")
        left = (
            source
            if isinstance(source, InvoiceObservation)
            else invoices[source.invoice_id]
        )
        right = (
            target
            if isinstance(target, InvoiceObservation)
            else invoices[target.invoice_id]
        )
        if (
            left.currency_code != right.currency_code
            or left.episode_id != right.episode_id
        ):
            raise ValueError("Relationship crosses currency or episode boundaries.")
        if (
            left.patient_key
            and right.patient_key
            and left.patient_key != right.patient_key
        ):
            raise ValueError("Relationship crosses established patient identities.")
    _check_cycles(
        (item.source, item.target)
        for item in relationships
        if item.kind in {"SUPERSEDES", "INCLUDED_IN", "ITEMIZES", "DUPLICATE_OF"}
    )


def _invoice_context(invoice):
    if invoice.issuer and invoice.invoice_number and invoice.patient_key:
        return invoice.issuer, invoice.invoice_number, invoice.patient_key
    return None


def _source_key(invoice, charge):
    return (
        invoice.revision_id or invoice.source_id,
        invoice.extraction_id,
        charge.line_id,
    )


def _invoice_links(invoices, charges, explicit):
    """Find identity from exact sources and established invoice context."""
    links = list(explicit)
    declared = {frozenset((item.source, item.target)) for item in explicit}
    for left, right in combinations(invoices.values(), 2):
        if left.kind != "INVOICE" or right.kind != "INVOICE":
            continue
        if (
            left.revision_id is not None
            and left.revision_id == right.revision_id
            and left.extraction_id == right.extraction_id
            or left.content_digest
            and left.content_digest == right.content_digest
            and _invoice_context(left)
            and _invoice_context(left) == _invoice_context(right)
        ):
            kind = "DUPLICATE_OF"
        elif (
            (
                left.invoice_number
                and left.invoice_number == right.invoice_number
                and (not left.issuer or not right.issuer or left.issuer == right.issuer)
            )
            or left.content_digest
            and left.content_digest == right.content_digest
        ):
            kind = "POSSIBLE_DUPLICATE"
        else:
            continue
        if kind == "DUPLICATE_OF" or frozenset((left.id, right.id)) not in declared:
            links.append(
                Relationship(
                    kind=kind,
                    source=right.id,
                    target=left.id,
                    evidence=(left.evidence[0], right.evidence[0]),
                )
            )
    invoice_alias = _aliases(links)
    sources = {}
    for line in charges.values():
        invoice = invoices[line.invoice_id]
        keys = [_source_key(invoice, line)]
        if invoice.content_digest and _invoice_context(invoice):
            keys.append(
                (invoice_alias(invoice.id), invoice.content_digest, line.line_id)
            )
        for key in keys:
            previous = sources.setdefault(key, line)
            if previous != line:
                links.append(
                    Relationship(
                        kind="DUPLICATE_OF",
                        source=line.id,
                        target=previous.id,
                        evidence=(line.evidence[0], previous.evidence[0]),
                    )
                )
    return tuple(sorted(links, key=lambda item: (item.kind, item.source, item.target)))


def _sum(amounts, currency):
    # Sum integers before constructing Money so iteration order cannot cause overflow.
    return Money(sum(amounts), currency).amount_minor


def _money(amount, currency):
    return MoneyValue(
        amount_minor=Money(amount, currency).amount_minor, currency_code=currency
    )


def _group_items(items, alias):
    groups = defaultdict(list)
    for item in items:
        groups[alias(item.id)].append(item)
    return groups


def _aliases(links):
    parent = {}

    def root(key):
        while key in parent:
            key = parent[key]
        return key

    for item in links:
        if item.kind == "DUPLICATE_OF":
            low, high = sorted((root(item.source), root(item.target)))
            if low != high:
                parent[high] = low
    return root


def _line_signature(line):
    return (line.amount, line.service_date, line.quantity, line.unit, line.category)


def _merge_totals(invoices):
    totals = {}
    for field in type(invoices[0].totals).model_fields:
        values = {
            value
            for invoice in invoices
            if (value := getattr(invoice.totals, field)) is not None
        }
        if len(values) > 1:
            raise ValueError("CONFLICTING_INVOICE_TOTALS")
        totals[field] = next(iter(values), None)
    return totals


def _expense(group, kind, gross, net, currency, evidence, line=None, adjustment_ids=()):
    return Expense(
        id=stable_id("expense", group, kind, line.id if line else ""),
        invoice_id=group,
        charge_ids=(line.id,) if line else (),
        kind=kind,
        category=line.category if line else ExpenseCategory.UNKNOWN,
        gross=_money(gross, currency) if gross is not None else None,
        net=_money(net, currency),
        adjustments=adjustment_ids,
        service_date=line.service_date if line else None,
        quantity=line.quantity if line else None,
        unit=line.unit if line else None,
        evidence=evidence,
    )


def _account_invoice(group, copies, detail_lines, adjustments, currency):
    totals = _merge_totals(copies)
    root = copies[0]
    coverage = {item.line_coverage for item in copies} - {LineCoverage.UNKNOWN}
    bases = {item.line_basis for item in copies} - {"UNKNOWN"}
    aggregate = {item.aggregate_basis for item in copies} - {"UNKNOWN"}
    if max(len(coverage), len(bases), len(aggregate)) > 1:
        raise ValueError("CONFLICTING_INVOICE_BASIS")
    coverage = next(iter(coverage), LineCoverage.UNKNOWN)
    basis = next(iter(bases), "UNKNOWN")
    aggregate = next(iter(aggregate), "UNKNOWN")
    if any(line.amount is None for line in detail_lines):
        raise ValueError("MISSING_LINE_AMOUNT")
    price_events = {}
    for event in adjustments:
        if event.basis == "PAYMENT":
            continue
        previous = price_events.setdefault(event.event_key, event)
        if (previous.kind, previous.amount, previous.basis, previous.target_line) != (
            event.kind,
            event.amount,
            event.basis,
            event.target_line,
        ):
            raise ValueError("CONFLICTING_ADJUSTMENT")
    events = tuple(price_events.values())
    if any(event.basis == "UNKNOWN" for event in events):
        raise ValueError("ADJUSTMENT_BASIS_UNRESOLVED")
    gross, net = totals["gross"], totals["net"]
    if (
        gross is None
        and basis != "GROSS"
        and any(event.basis == "GROSS_TO_NET" for event in events)
    ):
        raise ValueError("ADJUSTMENT_GROSS_BASIS_MISSING")
    total = gross if basis == "GROSS" else net if basis == "NET" else None
    line_sum = _sum((line.amount.amount_minor for line in detail_lines), currency)
    if (
        detail_lines
        and coverage == LineCoverage.COMPLETE
        and basis != "UNKNOWN"
        and total is None
    ):
        total = line_sum
        if basis == "GROSS":
            gross = line_sum
        else:
            net = line_sum
    if detail_lines and (
        total is None
        or coverage == LineCoverage.UNKNOWN
        or line_sum > total
        or coverage == LineCoverage.COMPLETE
        and line_sum != total
    ):
        raise ValueError("UNRESOLVED_ITEMIZATION")
    if (
        basis == "NET"
        and any(event.basis == "GROSS_TO_NET" for event in events)
        and detail_lines
    ):
        raise ValueError("ADJUSTMENT_BASIS_UNRESOLVED")
    if (
        basis == "GROSS"
        and any(event.basis == "INCLUDED_IN_LINE_NET" for event in events)
        and detail_lines
    ):
        raise ValueError("ADJUSTMENT_BASIS_UNRESOLVED")
    delta = _sum((event.amount.amount_minor for event in events), currency)
    if gross is not None and (detail_lines or aggregate == "GROSS" or events):
        expected = (Money(gross, currency) + Money(delta, currency)).amount_minor
        if expected < 0 or net is not None and net != expected:
            raise ValueError("CONFLICTING_GROSS_AND_NET")
        net = expected
    if totals["billed"] is not None and aggregate in {"GROSS", "NET"}:
        stated_basis = gross if aggregate == "GROSS" else net
        if stated_basis is not None and totals["billed"] != stated_basis:
            raise ValueError("CONFLICTING_BILLED_TOTAL")
    if not detail_lines:
        if aggregate == "UNKNOWN" or net is None:
            raise ValueError("AGGREGATE_BASIS_UNRESOLVED")
        return (
            [
                _expense(
                    group,
                    "AGGREGATE",
                    gross,
                    net,
                    currency,
                    root.evidence,
                    adjustment_ids=tuple(event.id for event in events),
                )
            ],
            gross,
            net,
            (),
        )
    by_line = defaultdict(list)
    for event in events:
        by_line[event.target_line].append(event)
    if by_line.keys() - {line.id for line in detail_lines} - {None}:
        raise ValueError("ADJUSTMENT_TARGET_UNRESOLVED")
    expenses = []
    for line in detail_lines:
        value = line.amount.amount_minor
        line_delta = _sum(
            (event.amount.amount_minor for event in by_line[line.id]), currency
        )
        line_net = (
            (Money(value, currency) + Money(line_delta, currency)).amount_minor
            if basis == "GROSS"
            else value
        )
        if line_net < 0:
            raise ValueError("NEGATIVE_NET_CHARGE")
        expenses.append(
            _expense(
                group,
                "LINE",
                value if basis == "GROSS" else None,
                line_net,
                currency,
                line.evidence,
                line=line,
                adjustment_ids=tuple(event.id for event in by_line[line.id]),
            )
        )
    if total > line_sum:
        residual = (Money(total, currency) - Money(line_sum, currency)).amount_minor
        expenses.append(
            _expense(
                group,
                "RESIDUAL",
                residual if basis == "GROSS" else None,
                residual,
                currency,
                root.evidence,
            )
        )
    unallocated = tuple(event.id for event in by_line[None]) if basis == "GROSS" else ()
    if unallocated and any(event.amount.amount_minor for event in by_line[None]):
        # Keep the established invoice total and withhold the line nets.
        return [], gross, net, unallocated
    if net is None:
        net = _sum((item.net.amount_minor for item in expenses), currency)
    return expenses, gross, net, unallocated


def reconcile_claim(
    inputs: ReimbursementInputsV1,
    *,
    relationships: tuple[Relationship, ...] = (),
    clarifications: tuple[FactObservation, ...] = (),
    clarification_evidence: tuple[UserEvidence, ...] = (),
    decisions: tuple[ReconciliationDecision, ...] = (),
    calculator_version: int = 1,
) -> ReconciledClaimV1:
    """Reconcile a frozen input envelope and already validated run-local decisions."""
    if calculator_version not in (1, 2, 3):
        raise ValueError("Unsupported calculator version.")
    inapplicable = {
        item.target: item for item in decisions if isinstance(item, InapplicableFact)
    }
    observations, facts, episode, issues = _fact_findings(
        inputs, clarifications, inapplicable
    )
    # A conflict in episode admission/discharge does not by itself
    # invalidate a fully reconciled invoice ledger. Keep the original
    # material issue and unresolved date for policy/financial planning.
    # Only exempt the exact issues generated here, not arbitrary input issues.
    date_conflicts = {
        fact.id
        for fact in facts
        if fact.subject == EPISODE
        and fact.field in {"ADMISSION", "DISCHARGE"}
        and fact.state == "CONFLICTED"
    }
    economic_exemptions = {
        id(issue)
        for issue in issues
        if calculator_version >= 3
        and issue.code == "FACT_CONFLICT"
        and issue.affects[0] in date_conflicts
    }
    issues = [*inputs.issues, *issues]
    invoices = dict(sorted(unique(inputs.invoices, lambda item: item.id).items()))
    charges = dict(sorted(unique(inputs.charges, lambda item: item.id).items()))
    adjustments = dict(sorted(unique(inputs.adjustments, lambda item: item.id).items()))
    evidence = unique((*inputs.evidence, *clarification_evidence), lambda item: item.id)
    for decision in sorted(
        unique(decisions, lambda item: item.target).values(),
        key=lambda item: item.target,
    ):
        if set(decision.evidence) - evidence.keys():
            raise ValueError("A reconciliation decision needs scoped evidence.")
        if isinstance(decision, InapplicableFact):
            continue
        if isinstance(decision, InvoiceBasisDecision):
            invoice = invoices.get(decision.target)
            if invoice is None:
                raise ValueError("Invoice decision has no owned invoice.")
            invoices[invoice.id] = invoice.model_copy(
                update={
                    "line_basis": decision.line_basis,
                    "line_coverage": decision.line_coverage,
                    "aggregate_basis": decision.aggregate_basis,
                }
            )
        elif isinstance(decision, ServiceAttribution):
            line = charges.get(decision.target)
            if line is None or decision.quantity <= 0:
                raise ValueError(
                    "Service attribution needs an owned charge and quantity."
                )
            if decision.unit in {"DAY", "NIGHT"} and decision.quantity != 1:
                raise ValueError(
                    "A dated daily bucket must be one supported charge unit."
                )
            charges[line.id] = line.model_copy(
                update={
                    "service_date": decision.service_date,
                    "quantity": decision.quantity,
                    "unit": decision.unit,
                    "evidence": decision.evidence,
                }
            )
        else:
            assert isinstance(decision, AdjustmentBasisDecision)
            original = adjustments.get(decision.target)
            if (
                original is None
                or original.basis == "PAYMENT"
                or abs(original.amount.amount_minor) != abs(decision.signed_minor)
            ):
                raise ValueError(
                    "Adjustment decision must preserve the reported magnitude."
                )
            adjustments[original.id] = Adjustment(
                id=original.id,
                invoice_id=original.invoice_id,
                event_key=decision.event_key,
                kind=decision.effect,
                basis=decision.basis,
                target_line=decision.target_line,
                amount=_money(decision.signed_minor, original.amount.currency_code),
                evidence=decision.evidence,
            )
    for item in clarifications:
        if item.confirmation != "CLARIFIED" or set(item.evidence) - evidence.keys():
            raise ValueError("Accepted clarifications need scoped evidence.")
    explicit = (*inputs.relationships, *relationships)
    _validate_relationships(invoices, charges, adjustments, explicit, evidence)
    links = _invoice_links(invoices, charges, explicit)
    _validate_relationships(invoices, charges, adjustments, links, evidence)
    alias = _aliases(links)
    for item in links:
        if item.kind == "DISTINCT" and alias(item.source) == alias(item.target):
            raise ValueError(
                "An exact duplicate cannot also be a distinct economic charge."
            )
    superseded = {alias(item.target) for item in links if item.kind == "SUPERSEDES"}
    if any(
        item.kind == "SUPERSEDES" and alias(item.source) == alias(item.target)
        for item in links
    ):
        raise ValueError("A replacement must identify a distinct source.")
    _check_cycles(
        (alias(item.source), alias(item.target))
        for item in links
        if item.kind == "SUPERSEDES"
    )
    contained = {}
    price_targets = {}
    for item in links:
        if item.kind not in {"ITEMIZES", "INCLUDED_IN", "ADJUSTS"}:
            continue
        source, target = alias(item.source), alias(item.target)
        target_map = price_targets if item.kind == "ADJUSTS" else contained
        if target_map.setdefault(source, target) != target:
            raise ValueError("A contained expense or adjustment has multiple targets.")
    _check_cycles(contained.items())
    invoice_groups = _group_items(invoices.values(), alias)
    line_groups = _group_items(charges.values(), alias)
    line_targets = defaultdict(list)
    blocked = {
        affected
        for item in issues
        if item.code in {"NEGATIVE_BILL_LINE", "NEGATIVE_INVOICE_TOTAL"}
        for affected in item.affects
    }
    competing = defaultdict(set)
    for item in links:
        if item.kind == "SUPERSEDES":
            competing[alias(item.target)].add(alias(item.source))
    for replaced, replacements in sorted(competing.items()):
        effective = replacements - superseded
        if len(effective) > 1:
            blocked.update(
                alias(charges[key].invoice_id) if key in charges else key
                for key in effective
            )
            issues.append(
                Issue(code="COMPETING_REPLACEMENTS", affects=(replaced, "expenses"))
            )
    if (
        episode.patient_identity == "CONFLICTED"
        or episode.hospital_identity == "CONFLICTED"
        or any(
            fact.field == "PATIENT_ID" and fact.state == "CONFLICTED" for fact in facts
        )
    ):
        blocked.update(invoice_groups)
    for group, lines in sorted(line_groups.items()):
        active = [item for item in lines if alias(item.invoice_id) not in superseded]
        if group in superseded or not active:
            continue
        line = active[0]
        targets = {
            contained.get(
                group, contained.get(alias(item.invoice_id), alias(item.invoice_id))
            )
            for item in active
        }
        if len(targets) != 1 or len({_line_signature(item) for item in active}) > 1:
            blocked.update(targets)
            issues.append(
                Issue(
                    code="CONFLICTING_CHARGE_ALIAS", affects=tuple(sorted(targets))[:32]
                )
            )
            continue
        line_targets[next(iter(targets))].append(line)
    distinct = {
        frozenset((alias(item.source), alias(item.target)))
        for item in links
        if item.kind == "DISTINCT"
    }
    for item in links:
        if item.kind == "POSSIBLE_DUPLICATE":
            endpoints = [alias(key) for key in (item.source, item.target)]
            if (
                len(set(endpoints)) == 1
                or superseded.intersection(endpoints)
                or frozenset(endpoints) in distinct
            ):
                continue
            groups = {
                alias(charges[key].invoice_id) if key in charges else key
                for key in endpoints
            }
            blocked.update(groups)
            issues.append(
                Issue(
                    code="POSSIBLE_DUPLICATE",
                    affects=tuple(sorted(groups)),
                    evidence=item.evidence,
                    clarification="Confirm whether the charges overlap.",
                )
            )
    by_invoice = defaultdict(list)
    for item in adjustments.values():
        source = alias(item.invoice_id)
        if source in superseded:
            continue
        target = price_targets.get(
            item.id, price_targets.get(source, item.target_line or source)
        )
        target = alias(target)
        if target in superseded:
            continue
        if target in charges:
            line = charges[target]
            parent = alias(line.invoice_id)
            if (
                price_targets.get(item.id) is None
                and price_targets.get(source) is None
                and alias(source) != parent
            ):
                raise ValueError("An adjustment targets a line outside its invoice.")
            by_invoice[contained.get(target, contained.get(parent, parent))].append(
                item.model_copy(update={"target_line": target})
            )
        elif item.target_line is not None and item.target_line not in charges:
            raise ValueError("An adjustment refers to a foreign charge.")
        else:
            by_invoice[contained.get(target, target)].append(item)
    clusters, expenses, derivations = [], [], []
    for group, copies in sorted(invoice_groups.items()):
        kind = copies[0].kind
        members = tuple(item.id for item in copies)
        if (
            group in superseded
            or group in contained
            or kind in {"RECEIPT", "CREDIT_NOTE"}
        ):
            if (
                kind == "CREDIT_NOTE"
                and group not in price_targets
                and all(item.id not in price_targets for item in by_invoice[group])
            ):
                issues.append(
                    Issue(code="UNLINKED_CREDIT_NOTE", affects=(group, "claim"))
                )
            clusters.append(
                InvoiceCluster(
                    id=group, invoice_ids=members, expense_ids=(), state="NON_EXPENSE"
                )
            )
            continue
        currency = copies[0].currency_code
        detail = line_targets[group]
        children = [
            invoice
            for invoice in invoices.values()
            if contained.get(alias(invoice.id)) == group
        ]
        invoice_members = tuple(sorted(set(members) | {item.id for item in children}))
        try:
            if group in blocked or kind == "ITEMIZATION":
                raise ValueError("INVOICE_GROUP_UNRESOLVED")
            current, gross, net, unallocated = _account_invoice(
                group, [*copies, *children], detail, by_invoice[group], currency
            )
        except (ValueError, OverflowError) as exc:
            code = (
                str(exc)
                if isinstance(exc, ValueError)
                else "INVOICE_AMOUNT_OUT_OF_RANGE"
            )
            issues.append(Issue(code=code, affects=(group, "expenses")))
            clusters.append(
                InvoiceCluster(
                    id=group,
                    invoice_ids=invoice_members,
                    expense_ids=(),
                    state="WITHHELD",
                )
            )
            continue
        if unallocated:
            issues.append(
                Issue(code="INVOICE_ALLOCATION_UNRESOLVED", affects=(group, "expenses"))
            )
        for item in current:
            refs = tuple(
                dict.fromkeys(
                    (
                        *item.evidence,
                        *(
                            ref
                            for event in by_invoice[group]
                            if event.id in item.adjustments
                            for ref in event.evidence
                        ),
                        *(
                            line.evidence[0]
                            for line in detail
                            if item.kind == "RESIDUAL"
                        ),
                    )
                )
            )
            if len(refs) > 32:
                # Use a bounded fan-in tree to preserve every source of a residual.
                while len(refs) > 32:
                    nodes = [
                        DerivedEvidence(
                            id=stable_id(
                                "derivation", item.id, *refs[offset : offset + 32]
                            ),
                            rule="accounting-inputs@1",
                            inputs=refs[offset : offset + 32],
                        )
                        for offset in range(0, len(refs), 32)
                    ]
                    derivations.extend(nodes)
                    refs = tuple(node.id for node in nodes)
            node = DerivedEvidence(
                id=stable_id("derivation", item.id),
                rule="invoice-accounting@1",
                inputs=refs,
            )
            derivations.append(node)
            expenses.append(item.model_copy(update={"evidence": (node.id,)}))
        clusters.append(
            InvoiceCluster(
                id=group,
                invoice_ids=invoice_members,
                expense_ids=tuple(item.id for item in current),
                state="RECONCILED",
                gross=_money(gross, currency) if gross is not None else None,
                net=_money(net, currency) if net is not None else None,
                unapportioned_adjustments=unallocated,
            )
        )
    subtotal = total = None
    established = [item.net.amount_minor for item in clusters if item.net is not None]
    if established and inputs.currency_code:
        try:
            subtotal = _money(
                _sum(established, inputs.currency_code), inputs.currency_code
            )
        except OverflowError:
            issues.append(Issue(code="CLAIM_AMOUNT_OUT_OF_RANGE", affects=("claim",)))
        if not any(item.state == "WITHHELD" for item in clusters) and not any(
            id(issue) not in economic_exemptions
            and issue.code
            in {
                "FACT_CONFLICT",
                "UNLINKED_CREDIT_NOTE",
                "INVALID_STAY_ORDER",
                "EXTRACTION_SELECTION_MISSING",
                "STRUCTURED_FACTS_MISSING",
                "BILL_CURRENCY_UNRESOLVED",
                "BILL_FACT_UNRESOLVED",
                "NEGATIVE_BILL_LINE",
                "NEGATIVE_INVOICE_TOTAL",
            }
            for issue in issues
        ):
            total = subtotal
    return ReconciledClaimV1(
        input_digest=inputs.digest,
        currency_code=inputs.currency_code,
        episode=episode,
        observations=observations,
        facts=facts,
        invoices=tuple(invoices.values()),
        clusters=tuple(clusters),
        charges=tuple(charges.values()),
        relationships=links,
        adjustments=tuple(adjustments.values()),
        decisions=tuple(sorted(decisions, key=lambda item: item.target)),
        expenses=tuple(sorted(expenses, key=lambda item: item.id)),
        evidence=tuple(
            sorted((*evidence.values(), *derivations), key=lambda item: item.id)
        ),
        submitted=inputs.declared,
        reconciled_total=total,
        reconciled_subtotal=subtotal,
        issues=tuple(issues),
    )
