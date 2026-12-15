import csv
from pathlib import Path

with Path(__file__).with_name("records.csv").open(encoding="utf-8", newline="") as f:
    rows = list(csv.DictReader(f))
accepted = [r for r in rows if r["status"] == "accepted"]
amounts = [int(r["units"]) * int(r["unit_yen"]) for r in accepted]
print("audit-v2")
print("records:", len(rows))
print("accepted_units:", sum(int(r["units"]) for r in accepted))
print("accepted_value_yen:", sum(amounts))
print("weighted_check:", sum((i + 1) * value for i, value in enumerate(amounts)))
