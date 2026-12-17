"""Stage only the authorized synthetic case inputs into fresh Codex projects."""

import argparse
import hashlib
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "source"
PROMPTS = HERE / "prompts"
SKILL = HERE.parents[3] / "skills" / "claimiq"
KIND = "claimiq-phase6e-manual-v1"
CASES = {
    "A-quick": ("A-quick.txt",),
    "B-managed": (
        "B-wording.pdf",
        "B-schedule.pdf",
        "B-ledger.txt",
        "B-bill.pdf",
        "B-discharge.pdf",
    ),
    "C-reconcile": (
        "C-summary.pdf",
        "C-annex.pdf",
        "C-receipt.pdf",
        "C-discharge.pdf",
    ),
    "D-transition": (
        "D-wording.pdf",
        "D-endorsement.pdf",
        "D-schedule-ledger.txt",
        "D-bill.pdf",
    ),
    "E-incomplete": ("E-wording.pdf", "E-schedule-ledger.txt", "E-bill.pdf"),
    "F-first": (),
    "F-resume": (),
}


def prompt(case):
    if case.startswith("F-"):
        first, second = (
            (PROMPTS / "F-resume.md")
            .read_text(encoding="utf-8")
            .split("## Fresh conversation", 1)
        )
        content = first if case == "F-first" else "## Fresh conversation" + second
    else:
        content = (PROMPTS / f"{case}.md").read_text(encoding="utf-8")
    if case in {"B-managed", "D-transition"}:
        content += (
            "\nAfter the owner confirms publication and exact evidence pins, "
            "pause before starting the evaluation. Report the policy ID, "
            "published cutoff version ID, coverage pool ID and pinned ledger "
            "document revision ID. The owner must independently prepare and "
            "review the dated reported history in the synthetic workspace; "
            "wait for their confirmation before starting the evaluation. "
            "Do not run owner setup commands yourself.\n"
        )
    elif case == "E-incomplete":
        content += (
            "\nDo not invent a utilization date, completeness confirmation "
            "or missing document; register only what the owner authorizes.\n"
        )
    attachments = ", ".join(f"attachments/{name}" for name in CASES[case])
    attachment_list = attachments or "none; use the identified Test B record"
    return (
        "Use the project ClaimIQ skill ($claimiq) and its connected synthetic MCP "
        "server. Open only the files listed below; do not inspect the engine "
        "checkout, owner scoring materials, or other cases. Obtain real owner "
        "answers and approvals; if required input is missing, stop and report it.\n\n"
        f"{content.rstrip()}\n\n"
        f"Authorized attachments: {attachment_list}.\n"
    )


def stage(destination: Path):
    if not destination.is_absolute():
        raise ValueError(
            "Choose an absolute, new handoff directory outside the checkout."
        )
    destination = destination.resolve()
    if destination.is_relative_to(HERE.parents[3]):
        raise ValueError("Keep agent case projects outside the engine checkout.")
    if destination.exists():
        raise FileExistsError("Use a new directory; never overwrite a previous run.")
    if not (SKILL / "SKILL.md").is_file():
        raise FileNotFoundError("The source Skill V1 directory is missing.")
    # Validate all source files and prompts before creating the new directory.
    planned = {case: prompt(case) for case in CASES}
    for names in CASES.values():
        for name in names:
            if not (SOURCE / name).is_file():
                raise FileNotFoundError(name)
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "workspace").mkdir()  # Empty: MCP must designate it.
    manifest = {"kind": KIND, "cases": {}}
    for case, names in CASES.items():
        project = destination / case
        inbox = project / "attachments"
        inbox.mkdir(parents=True)
        shutil.copytree(SKILL, project / ".agents" / "skills" / "claimiq")
        (project / "prompt.md").write_text(planned[case], encoding="utf-8")
        inventory = {}
        for name in names:
            data = (SOURCE / name).read_bytes()
            (inbox / name).write_bytes(data)
            inventory[name] = hashlib.sha256(data).hexdigest()
        manifest["cases"][case] = inventory
    (destination / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = stage(args.output)
    print(f"Case projects staged in {result}")
    print(f"Shared, empty MCP workspace: {result / 'workspace'}")
    print(
        "Open each case folder in a fresh Codex conversation; "
        "keep the owner terminal separate."
    )


if __name__ == "__main__":
    main()
