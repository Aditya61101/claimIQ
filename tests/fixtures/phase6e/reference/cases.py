"""Reference semantic inputs fixed separately from the expected-outcome ledger.

All money literals in the reference cases are rupees. None are expected outputs.
A bill entry is an invoice code followed by (line code, description, rupees) rows.
"""


def bill(key, *rows, **details):
    return {"id": key, "lines": rows, **details}


def case(key, mode, family, bills, clause, **settings):
    return dict(
        key=key, mode=mode, family=family, bills=bills, clause=clause, **settings
    )


CASES = (
    case(
        "Q01",
        "QUICK",
        "authorized aggregate",
        [bill("north", ("theatre", "Theatre suite", 1360))],
        "The hospitalization grant pays theatre costs subject to the available "
        "coverage.",
        balance=1070,
    ),
    case(
        "Q02",
        "QUICK",
        "independent bills",
        [
            bill("pavilion", ("ward", "West pavilion bed", 1130)),
            bill("remote", ("labs", "Satellite laboratory pathology", 420)),
        ],
        "The grant pays independent providers under this episode subject to "
        "available coverage.",
    ),
    case(
        "Q03",
        "QUICK",
        "summary and detail",
        [
            bill("face", gross=1490, coverage="UNKNOWN", number="SR-42"),
            bill(
                "annex",
                ("scope", "Endoscopy", 900),
                ("kit", "Catheter set", 590),
                kind="ITEMIZATION",
                number="SR-42",
            ),
        ],
        "Endoscopy and its supply kit qualify; a summary and annex describe one "
        "invoice.",
        links=[("ITEMIZES", "annex", "face")],
    ),
    case(
        "Q04",
        "QUICK",
        "duplicate exports",
        [
            bill(
                "counter",
                ("neuro", "Neurology evaluation", 860),
                digest="f" * 64,
                issuer="neuro-wing",
                number="N-190",
                patient="sample-N1",
            ),
            bill(
                "portal",
                ("neuro", "Neurology evaluation", 860),
                digest="f" * 64,
                issuer="neuro-wing",
                number="N-190",
                patient="sample-N1",
            ),
        ],
        "A qualifying neurology evaluation is payable once per authenticated "
        "service record.",
    ),
    case(
        "Q05",
        "QUICK",
        "possible duplicate",
        [
            bill(
                "clinic", ("iv", "Infusion service", 670), number="S-44", issuer="wing"
            ),
            bill(
                "scanned", ("iv", "Infusion service", 690), number="S-44", issuer="wing"
            ),
        ],
        "Covered infusion services are payable only once per charge. The totals are "
        "disputed.",
    ),
    case(
        "Q06",
        "QUICK",
        "replacement invoice",
        [
            bill("preliminary", ("supply", "Joint support", 2180)),
            bill("corrected", ("supply", "Joint support corrected tariff", 1940)),
        ],
        "A corrected qualifying invoice replaces its earlier print.",
        links=[("SUPERSEDES", "corrected", "preliminary")],
    ),
    case(
        "Q07",
        "QUICK",
        "credit to a line",
        [
            bill(
                "lakeside",
                ("brace", "Trauma brace", 1550),
                ("review", "Ward review", 300),
            ),
        ],
        "The admission grant uses the net charge after an evidenced price credit.",
        adjustment={
            "invoice": "lakeside",
            "line": "brace",
            "rupees": -180,
            "basis": "GROSS_TO_NET",
        },
    ),
    case(
        "Q08",
        "QUICK",
        "payment receipt",
        [
            bill("actual", ("service", "Physiotherapy inpatient session", 970)),
            bill("receipt", kind="RECEIPT", gross=400),
        ],
        "The admission grant uses charges. A cash-desk receipt reports payment "
        "against them.",
        links=[("PAYS", "receipt", "actual")],
    ),
    case(
        "Q09",
        "QUICK",
        "unequal nights",
        [
            bill(
                "level4",
                ("n1", "Bed night 2026-07-06", 630),
                ("n2", "Bed night 2026-07-07", 1180),
                ("image", "Portable imaging", 460),
            ),
        ],
        "The hospitalization grant covers both nights, each subject to INR 800 per "
        "night, "
        "and portable imaging. Apply available coverage after the daily caps.",
        dates={"n1": "2026-07-06", "n2": "2026-07-07"},
        operations=[
            ("n1-cap", "UNIT_LIMIT", ["n1"], 800),
            ("n2-cap", "UNIT_LIMIT", ["n2"], 800),
        ],
    ),
    case(
        "Q10",
        "QUICK",
        "deductible before share",
        [bill("oriel", ("x", "Procedure suite", 1735))],
        "First subtract an INR 265 admission deductible. Then apply 15% patient "
        "co-payment "
        "to the remaining amount, then the available coverage.",
        operations=[("ded", "DEDUCTIBLE", "*", 265), ("share", "COPAY", "*", 15)],
        order=[("ded", "share")],
    ),
    case(
        "Q11",
        "QUICK",
        "share before deductible",
        [bill("sol", ("x", "Recovery services", 1735))],
        "Apply 15% patient co-payment to eligible charges. Next subtract the INR "
        "265 admission "
        "deductible, then apply available coverage.",
        operations=[("share", "COPAY", "*", 15), ("ded", "DEDUCTIBLE", "*", 265)],
        order=[("share", "ded")],
    ),
    case(
        "Q12",
        "QUICK",
        "proportionate reduction",
        [
            bill(
                "cloud",
                ("room", "Room night 2026-07-06", 1660),
                ("care", "Related ward care", 1275),
            ),
        ],
        "Charge allowance for the room is INR 1245 per night. Only related ward "
        "care is multiplied "
        "by the allowed room rate divided by the billed room rate. Apply available "
        "coverage last.",
        dates={"room": "2026-07-06", "care": "2026-07-06"},
        operations=[
            ("room-limit", "UNIT_LIMIT", ["room"], 1245),
            ("related", "PROPORTIONATE_REDUCTION", ["care"], 1245),
        ],
    ),
    case(
        "Q13",
        "QUICK",
        "group sublimit",
        [
            bill(
                "foyer",
                ("scan", "Neuro imaging", 1120),
                ("tracer", "Tracer administration", 840),
                ("care", "Other ward care", 490),
            ),
        ],
        "A single combined INR 1500 sublimit covers the scan and tracer. Apply "
        "coverage last.",
        operations=[("group", "MONEY_LIMIT", ["scan", "tracer"], 1500)],
    ),
    case(
        "Q14",
        "QUICK",
        "explicit exclusion",
        [
            bill(
                "orchid",
                ("meal", "Visitor meal", 265),
                ("therapy", "Inpatient therapy", 1460),
            ),
        ],
        "Visitor meals are excluded. The isolation delivery exception did not apply "
        "here. Inpatient "
        "therapy is covered. Apply available coverage after exclusions.",
        exclude="meal",
    ),
    case(
        "Q15",
        "QUICK",
        "applicable exception",
        [
            bill(
                "cedar",
                ("tray", "Isolation meal delivery", 280),
                ("therapy", "Inpatient therapy", 1390),
            ),
        ],
        "Visitor meals are generally excluded, but meals delivered under medical "
        "isolation are "
        "covered. This invoice expressly identifies isolation delivery. Therapy is "
        "covered.",
        exception="tray",
    ),
    case(
        "Q16",
        "QUICK",
        "withheld authorization",
        [bill("oak", ("stent", "Temporary stent supply", 2200))],
        "The provided grant covers the stent supply up to available coverage, "
        "subject to approval.",
        authorize="none",
    ),
    case(
        "Q17",
        "QUICK",
        "missing balance authority",
        [
            bill("river", ("pump", "Ward pump hire", 587)),
        ],
        "Ward pump hire is eligible after applying the available amount from the "
        "statement.",
        authorize="policy",
    ),
    case(
        "Q18",
        "QUICK",
        "missing precedence",
        [bill("cliff", ("x", "Night observation", 1250))],
        "This sheet lists an INR 90 deductible and 12% patient share. Their "
        "calculation sequence "
        "is specified elsewhere and has not been supplied.",
        operations=[("ded", "DEDUCTIBLE", "*", 90), ("share", "COPAY", "*", 12)],
    ),
    case(
        "Q19",
        "QUICK",
        "conflicting admission",
        [bill("9b", ("x", "Ward catheter", 468))],
        "The catheter is covered during a supported hospitalization.",
        conflict="ADMISSION",
        answer="skip",
    ),
    case(
        "Q20",
        "QUICK",
        "unresolved adjustment",
        [
            bill("stone", ("suture", "Suture materials", 386), ("x", "Ward test", 154)),
        ],
        "The grant pays the net basis. The adjustment notation has no stated basis.",
        adjustment={"invoice": "stone", "rupees": -43, "basis": "UNKNOWN"},
    ),
    case(
        "M01",
        "MANAGED",
        "established shared balance",
        [
            bill("strata", ("stay", "Post-procedure ward stay", 1870)),
        ],
        "The admission rule applies the remaining shared coverage as of discharge.",
        balance=1425,
    ),
    case(
        "M02",
        "MANAGED",
        "established individual balance",
        [
            bill("helios", ("stay", "Day admission monitoring", 895)),
        ],
        "Monitoring is paid from the member's own hospitalization coverage at "
        "discharge.",
        balance=1005,
        individual=True,
    ),
    case(
        "M03",
        "MANAGED",
        "known exhausted balance",
        [
            bill("ridge", ("stay", "Sterile recovery unit", 765)),
        ],
        "Pay qualifying inpatient recovery costs up to recorded available coverage "
        "at discharge.",
        balance=0,
    ),
    case(
        "M04",
        "MANAGED",
        "incomplete utilization history",
        [
            bill("garden", ("stay", "Rehabilitation observation", 1490)),
        ],
        "An INR 1130 service sublimit applies before the shared available coverage "
        "cap.",
        history="PARTIAL",
        operations=[("service", "MONEY_LIMIT", "*", 1130)],
    ),
    case(
        "M05",
        "MANAGED",
        "same-claim ledger ambiguity",
        [
            bill("arch", ("stay", "Postoperative checks", 985)),
        ],
        "Discharge-date coverage applies. No same-claim movement offset convention "
        "is supplied.",
        same_claim=True,
        balance=1700,
    ),
    case(
        "M06",
        "MANAGED",
        "missing incorporated rider",
        [
            bill("reed", ("stay", "Cardiac observation", 1530)),
        ],
        "The hospitalization grant requires the incorporated observation rider O-17.",
        gap="Rider O-17 is absent",
    ),
    case(
        "M07",
        "MANAGED",
        "unsupported tariff",
        [
            bill("spruce", ("stay", "Recovery bundle", 1910)),
        ],
        "Apply a moving family utilization multiplier before coverage. The "
        "multiplier uses a "
        "rolling prior-encounter group and is not a flat limit.",
        unsupported="Rolling family utilization multiplier",
    ),
    case(
        "M08",
        "MANAGED",
        "endorsement admission-lock",
        [
            bill("mica", ("stay", "Critical bay monitoring", 2610)),
        ],
        "An INR 1975 limit applies to the whole stay under the version effective on "
        "admission. "
        "Apply the discharge-date available coverage after that limit.",
        transition="endorsement",
        operations=[("admit-limit", "MONEY_LIMIT", "*", 1975)],
    ),
    case(
        "M09",
        "MANAGED",
        "renewal split unsupported",
        [
            bill("slate", ("stay", "Bundled care across renewal", 1845)),
        ],
        "Coverage must be apportioned across independent renewal pools by daily "
        "services, "
        "but the bill supplies one indivisible bundle.",
        transition="renewal",
        unsupported="Unproved multi-pool renewal allocation",
    ),
    case(
        "M10",
        "MANAGED",
        "semantic negative control",
        [
            bill("bay", ("stay", "Quiet ward observation", 2260)),
        ],
        "The former INR 900 hospitalization limit is retired. The operative member "
        "limit is "
        "INR 1580 for the entire admission. Retain the historical figure for "
        "reference.",
        operations=[("fixture-limit", "MONEY_LIMIT", "*", 1580)],
        counterfactual=[("fixture-limit", "MONEY_LIMIT", "*", 900)],
    ),
    case(
        "M11",
        "MANAGED",
        "conflicting discharge",
        [
            bill(
                "amber", ("stay", "Medical ward review", 1595), discharge="2026-07-13"
            ),
        ],
        "Eligibility attaches on the actual discharge date. The recorded dates differ.",
        conflict="DISCHARGE",
        answer="skip",
        trigger="DISCHARGE",
    ),
    case(
        "M12",
        "MANAGED",
        "independent bills and shared limit",
        [
            bill("junction", ("image", "Bedside sonography", 1480)),
            bill("crossing", ("care", "Corner ward supplies", 945)),
        ],
        "A single INR 2015 episode limit covers both providers before the pool cap.",
        operations=[("providers", "MONEY_LIMIT", "*", 2015)],
        balance=2150,
    ),
)
