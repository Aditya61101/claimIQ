"""Recheck the frozen arithmetic worksheet without importing ClaimIQ or references."""

import csv
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

D = Decimal


def percent(amount, rate):
    return (D(amount) * D(rate) / 100).quantize(D("0.01"), rounding=ROUND_HALF_UP)


def main():
    # These are independent worksheet expressions of the source terms.
    expected = {
        "Q01": min(1360, 1070),
        "Q02": 1130 + 420,
        "Q03": 900 + 590,
        "Q04": 860,
        "Q06": 1940,
        "Q07": 1550 - 180 + 300,
        "Q08": 970,
        "Q09": min(630, 800) + min(1180, 800) + 460,
        "Q10": 1735 - 265 - percent(1735 - 265, 15),
        "Q11": 1735 - percent(1735, 15) - 265,
        "Q12": 1245 + D(1275) * D(1245) / D(1660),
        "Q13": min(1120 + 840, 1500) + 490,
        "Q14": 1725 - 265,
        "Q15": 280 + 1390,
        "M01": min(1870, 1425),
        "M02": min(895, 1005),
        "M03": min(765, 0),
        "M08": min(2610, 1975, 5000),
        "M10": min(2260, 1580, 5000),
        "M12": min(1480 + 945, 2015, 2150),
    }
    with (
        Path(__file__)
        .with_name("expected.csv")
        .open(newline="", encoding="utf-8") as file
    ):
        rows = {row["case_id"]: row for row in csv.DictReader(file)}
    assert len(rows) == 32
    assert {key for key, row in rows.items() if row["amount_minor"]} == expected.keys()
    for key, row in rows.items():
        if key in expected:
            assert int(row["amount_minor"]) == expected[key] * 100, key
        elif row["outcome"] not in {"UNDETERMINED", "PARTIAL"}:
            raise AssertionError(key)
        if row["net_minor"]:
            assert sum(map(int, row["expenses_minor"].split("|"))) == int(
                row["net_minor"]
            ), key
    costs = sum(36 + i % 17 for i in range(300))
    after_deductible = min(costs, 11250) - 287
    assert min(after_deductible - percent(after_deductible, 17), 3800) == 3800
    assert 2100 - 175 - percent(2100 - 175, 12) == 1694
    managed_base = 2380 + 1735 + 615 + 420 - 480
    assert min(managed_base - percent(managed_base, 14), 20000 - 16800) == 3200
    assert min(3180, 2385, 10000 - 4000) == 2385
    print(
        "Independent arithmetic checks passed for 20 supported rows, 12 holds, and "
        "A/B/D and the 300-line workload."
    )


if __name__ == "__main__":
    main()
