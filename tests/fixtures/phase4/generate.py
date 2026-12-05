"""Materialize searchable synthetic PDFs in a caller-selected directory."""

import argparse
from pathlib import Path
from shutil import copyfile

from reportlab.pdfgen import canvas

BILL_PAGES = 6
LINES_PER_PAGE = 20
WORDING_PAGES = 12


def bill_lines(page: int) -> list[str]:
    first = (page - 1) * LINES_PER_PAGE + 1
    return [
        f"Service {index:03d} | INR {100 + index // 10}.{(index % 10) * 10:02d}"
        for index in range(first, first + LINES_PER_PAGE)
    ]


def generate_bill(path: Path) -> None:
    pdf = canvas.Canvas(str(path), invariant=1)
    for page in range(1, BILL_PAGES + 1):
        text = pdf.beginText(64, 760)
        text.textLine(f"SYNTHETIC ITEMIZED BILL - Page {page} of {BILL_PAGES}")
        text.textLine("Northbank Demo Hospital | Morgan Sample | Invoice DEMO-ML")
        text.textLines(bill_lines(page))
        if page == BILL_PAGES:
            text.textLine("Gross equals the sum of all listed charges: INR 12726.00")
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()


def generate_wording(path: Path, *, pages: int = WORDING_PAGES) -> None:
    sections = (
        (
            "1.1 Source and status",
            "This synthetic wording accompanies schedule DEMO-POL-10.",
            "The schedule names the covered members and benefit period.",
            "Read Section 2 before interpreting references to an admission.",
        ),
        (
            "2.1 Definitions",
            "Admission means a recorded inpatient stay at a demo hospital.",
            "The calendar day outside the term is the exclusive end date.",
            "Observation is described in Section 3 and exceptions in Section 4.",
        ),
        (
            "3.1 General clause",
            "The training example includes ward accommodation during admission.",
            "The training example treats outpatient observation separately.",
            "Use Section 4 to review the sample exceptions.",
        ),
        (
            "4.1 Exceptions",
            "A transport receipt alone does not establish an inpatient stay.",
            "The sample exception refers to the definition in Section 2.",
            "Disputed dates are reviewed against the source schedule.",
        ),
        (
            "5.1 References",
            "Use the schedule for the named members and term.",
            "Use Section 2 for definitions and Section 4 for exceptions.",
            "Keep exact clause references when reporting source evidence.",
        ),
    )
    pdf = canvas.Canvas(str(path), invariant=1)
    for page in range(1, pages + 1):
        text = pdf.beginText(64, 760)
        text.textLine(f"SYNTHETIC POLICY WORDING - Page {page} of {pages}")
        for subsection, clause in enumerate(sections, 1):
            text.textLine(f"Supplement {page}.{subsection}")
            text.textLines(clause)
            text.textLine("")
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()


def materialize(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for source in (Path(__file__).parent / "source").glob("*.txt"):
        copyfile(source, destination / source.name)
    generate_wording(destination / "policy-wording.pdf")
    generate_bill(destination / "hospital-bill-multipage.pdf")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    materialize(parser.parse_args().destination)
