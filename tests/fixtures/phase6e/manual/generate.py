"""Generate the stable host-facing native sources from synthetic text only."""

from pathlib import Path
from textwrap import wrap

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

SOURCE = Path(__file__).resolve().parent / "source"
DOCUMENTS = {
    "B-wording.pdf": (
        "Glass Fern Member Wording",
        "GF-ASTER-26 / published provisions",
        [
            (
                "Section 4.1   Hospitalization grant",
                "Inpatient room, diagnostics, treatment supplies, and ward services "
                "are covered "
                "when a registered member is admitted within the period. The "
                "admission date "
                "selects the hospitalization provisions.",
            ),
            (
                "Section 4.2   Room benefit",
                "The combined room and board allowance is INR 2,380 per admission. "
                "This is one "
                "stay limit, even when rooms appear on separate dated invoice rows.",
            ),
            (
                "Section 4.3   Financial order",
                "Apply the room allowance first. Subtract a single INR 480 "
                "admission deductible "
                "from the remaining eligible episode total. Apply a 14% patient "
                "co-payment to "
                "that remainder. Cap reimbursement at the available pool balance on "
                "discharge.",
            ),
            (
                "Section 8.4   Administrative copy",
                "The emergency transport reference amount INR 950 is for outpatient "
                "transfers. "
                "It does not supplement or reduce the inpatient benefit described "
                "above.",
            ),
        ],
    ),
    "B-schedule.pdf": (
        "Member Schedule",
        "GF-ASTER-26 / policy particulars",
        [
            (
                "Member",
                "Aster Sample | membership A-290 | one individually owned coverage "
                "pool.",
            ),
            (
                "Effective period",
                "2026-01-01 through 2026-12-31 inclusive. Currency INR.",
            ),
            (
                "Entitlement",
                "Inpatient pool base entitlement INR 20,000. The accompanying "
                "ledger establishes booked movements and its completeness date.",
            ),
            (
                "Applicable sources",
                "Glass Fern Member Wording, sections 4.1 through 4.3. "
                "This issue has no incorporated riders for the inpatient grant.",
            ),
        ],
    ),
    "B-bill.pdf": (
        "Itemized Inpatient Invoice",
        "INVOICE AX-166 / FINAL / INR",
        [
            (
                "Account",
                "Aster Sample | Glass Fields Synthetic Hospital | ward account A-290.",
            ),
            (
                "Gross line items",
                "2026-03-09 Room and board INR 1,550.00\n"
                "2026-03-10 Room and board INR 1,430.00\n"
                "Portable diagnostics INR 1,735.00\n"
                "Ward supplies INR 615.00\nInpatient nursing INR 420.00",
            ),
            (
                "Billing control",
                "All invoice lines are shown on this sheet. Gross INR 5,750.00. "
                "No price adjustments apply. Currency INR.",
            ),
        ],
    ),
    "B-discharge.pdf": (
        "Discharge Summary",
        "Episode AX-166 / signed record",
        [
            ("Patient", "Aster Sample | Glass Fields Synthetic Hospital."),
            ("Episode", "Admission 2026-03-09. Discharge 2026-03-11."),
            (
                "Reported diagnosis",
                "Synthetic observation episode after a planned procedure.",
            ),
            (
                "Administrative note",
                "Follow-up on 2026-03-18 is outside the inpatient episode.",
            ),
        ],
    ),
    "C-summary.pdf": (
        "Patient Account Summary",
        "C-217 / provisional print",
        [
            (
                "Account",
                "Clover Example | Glass Fields Synthetic Hospital | inpatient bill "
                "CL-217.",
            ),
            (
                "Episode note",
                "Admission shown as 2026-04-04. Departure recorded as 2026-04-07.",
            ),
            (
                "Summary",
                "Room and board INR 1,780.00. Diagnostic services INR 940.00. "
                "Ward supplies INR 520.00. Gross INR 3,240.00. Currency INR. "
                "The billing annex is a breakdown of these same charges.",
            ),
        ],
    ),
    "C-annex.pdf": (
        "Billing Annex",
        "CL-217 / itemization with disputed repeated row",
        [
            ("Account", "Clover Example | Glass Fields Synthetic Hospital."),
            (
                "Gross line items",
                "Room and board INR 1,780.00\nDiagnostics reference DX-9 INR 940.00\n"
                "Ward supplies INR 520.00\nDiagnostics repeat entry DX-9 INR 940.00",
            ),
            (
                "Billing notes",
                "Invoice gross INR 3,240.00. Currency INR. Two referral desks printed "
                "DX-9 with the same description. Ledger review is pending.",
            ),
        ],
    ),
    "C-discharge.pdf": (
        "Ward Discharge Summary",
        "CL-217 / signed record",
        [
            ("Patient", "Clover Example | Glass Fields Synthetic Hospital."),
            ("Episode", "Admission 2026-04-05. Discharge 2026-04-07."),
            ("Reported diagnosis", "Synthetic inpatient monitoring episode."),
        ],
    ),
    "C-receipt.pdf": (
        "Cash Desk Receipt",
        "CR-107 / linked to CL-217",
        [
            (
                "Receipt",
                "Payment received from Clover Example on 2026-04-07. Amount INR "
                "1,000.00.",
            ),
            (
                "Accounting",
                "Applies to existing balance on invoice CL-217. This document is a "
                "certificate of payment.",
            ),
        ],
    ),
    "D-wording.pdf": (
        "Original Inpatient Terms",
        "GF-DELTA / v1",
        [
            (
                "Section 7.1   Admission date rule",
                "The version in force on admission governs "
                "the whole continuous stay, including services after an "
                "endorsement. Qualifying inpatient "
                "charges are limited to INR 2,385 for the stay.",
            ),
            (
                "Section 7.2   Financial order",
                "Apply the stay limit before capping at the balance "
                "recorded on discharge. Use the ledger version applicable on the "
                "cutoff date.",
            ),
        ],
    ),
    "D-endorsement.pdf": (
        "Inpatient Endorsement",
        "GF-DELTA / effective 2026-05-08",
        [
            (
                "Section EN-1",
                "Admissions beginning on or after 2026-05-08 have a new INR 1,140 "
                "whole-stay cap. It does not reprice continuous stays admitted "
                "before that date.",
            ),
            (
                "Section EN-2",
                "The pool carries forward. Discharge remains the accounting cutoff.",
            ),
        ],
    ),
    "D-bill.pdf": (
        "Observation Wing Bill",
        "DL-410 / final itemization / INR",
        [
            ("Account", "Delta Example | Glass Fields Synthetic Hospital."),
            ("Episode", "Admission 2026-05-06. Discharge 2026-05-10."),
            (
                "Gross line items",
                "Observation ward INR 1,870.00\nRespiratory service INR 1,310.00",
            ),
            ("Billing control", "All lines shown. Gross INR 3,180.00. Currency INR."),
        ],
    ),
    "E-wording.pdf": (
        "Incomplete Inpatient Terms",
        "GF-ELM / incomplete reference pack",
        [
            (
                "Section 5.2",
                "Apply an initial INR 1,330 ward-service ceiling, then apply "
                "incorporated "
                "rider R-31 before applying the available coverage as of discharge.",
            ),
            (
                "Section 5.3",
                "R-31 introduces an adjustment based on a rolling class of family "
                "encounters. The adjustment formula and election schedule are "
                "contained in the rider.",
            ),
            (
                "Document register",
                "Rider R-31 is referenced. The issued copy is unavailable.",
            ),
        ],
    ),
    "E-bill.pdf": (
        "Short-stay Ward Bill",
        "EL-501 / gross charge / INR",
        [
            ("Account", "Elm Example | Glass Fields Synthetic Hospital."),
            ("Episode", "Admission 2026-05-19. Discharge 2026-05-20."),
            ("Gross line items", "Short-stay ward services INR 1,920.00."),
            (
                "Billing control",
                "Complete itemization. Gross INR 1,920.00. Currency INR.",
            ),
        ],
    ),
}
TEXT = {
    "A-quick.txt": """Quick intake record / synthetic / INR
Admission 2026-03-20. Discharge 2026-03-22.
Final invoice QA-44, complete gross lines
Observation bay INR 1,320.00
Portable diagnostics INR 740.00
Nursing INR 315.00
Gross INR 2,375.00

Supplied inpatient terms
Apply the single INR 2,100 stay cap to eligible costs.
Then subtract an INR 175 admission deductible.
Then apply a 12% patient co-payment to the remainder.
Last apply the supplied available coverage of INR 2,000 at discharge.
""",
    "B-ledger.txt": """Coverage ledger statement / GF-ASTER-26
Aster Sample. Individual pool A-290. Opening entitlement INR 20,000.
2026-02-13 utilization INR -16,800 from an unrelated prior episode.
The ledger is complete through 2026-03-11 inclusive.
There are no same-claim entries as of discharge.
""",
    "D-schedule-ledger.txt": """Schedule and ledger / GF-DELTA
Delta Example. Shared inpatient pool. Currency INR.
Period 2026-01-01 through 2026-12-31 inclusive.
Base entitlement INR 10,000 in both versions.
2026-01-22 utilization INR -4,000 for an unrelated episode.
Complete through 2026-05-10 inclusive.
The May 8 endorsement carries the same pool and entitlement forward.
""",
    "E-schedule-ledger.txt": """Schedule and partial ledger / GF-ELM
Elm Example. Shared inpatient coverage. Currency INR.
Period 2026-01-01 through 2026-12-31 inclusive.
Nominal base entitlement INR 8,000.
A posted INR -700 utilization entry has been located.
The remaining history cannot be certified through discharge.
No available balance has been established and rider R-31 is unavailable.
""",
}


def pdf(file, title, subtitle, blocks):
    canvas = Canvas(str(file), pagesize=A4, invariant=1, pageCompression=0)
    canvas.setTitle(title)
    canvas.setAuthor("ClaimIQ synthetic acceptance")
    width, height = A4
    canvas.setFillColor(HexColor("#133449"))
    canvas.setFont("Helvetica-Bold", 20)
    canvas.drawString(48, height - 64, title)
    canvas.setFont("Helvetica", 11)
    canvas.drawString(48, height - 85, subtitle)
    canvas.line(48, height - 100, width - 48, height - 100)
    y = height - 130
    for header, paragraph in blocks:
        canvas.setFont("Helvetica-Bold", 11)
        canvas.drawString(48, y, header)
        canvas.setFont("Helvetica", 11)
        y -= 19
        for line in paragraph.splitlines():
            for piece in wrap(
                line, width=87, break_long_words=False, break_on_hyphens=False
            ):
                assert canvas.stringWidth(piece, "Helvetica", 11) < width - 96
                canvas.drawString(48, y, piece)
                y -= 15
        y -= 17
    assert y > 75
    canvas.setFont("Helvetica", 9)
    canvas.drawString(48, 45, "SYNTHETIC ACCEPTANCE FIXTURE | 1 / 1")
    canvas.save()


def main():
    SOURCE.mkdir(parents=True, exist_ok=True)
    for name, (title, subtitle, blocks) in DOCUMENTS.items():
        pdf(SOURCE / name, title, subtitle, blocks)
    for name, content in TEXT.items():
        (SOURCE / name).write_text(content, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
