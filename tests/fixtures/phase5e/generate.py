"""Render searchable Stage 5F attachments with synthetic source text only."""

import argparse
from pathlib import Path
from shutil import copyfile
from textwrap import wrap

from reportlab.pdfgen import canvas

SOURCE = Path(__file__).with_name("source")


def render(path: Path, source: Path) -> None:
    pdf = canvas.Canvas(str(path), invariant=1)
    lines = [
        line
        for paragraph in source.read_text(encoding="utf-8").splitlines()
        for line in (wrap(paragraph, width=88) if paragraph else [""])
    ]
    for start in range(0, len(lines), 37):
        page = pdf.beginText(54, 784)
        page.textLines(lines[start : start + 37])
        pdf.drawText(page)
        pdf.showPage()
    pdf.save()


def materialize(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for name in ("wording", "schedule", "endorsement"):
        render(destination / f"{name}.pdf", SOURCE / f"{name}.txt")
    copyfile(SOURCE / "rider-placeholder.txt", destination / "rider-placeholder.txt")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    materialize(parser.parse_args().destination)
