import csv
from pathlib import Path

path = Path(__file__).with_name("sample.csv")
with path.open(encoding="utf-8", newline="") as f:
    rows = list(csv.DictReader(f))
print("rows:", len(rows))
print("total_yen:", sum(int(r["amount_yen"]) for r in rows))
print("complete_count:", sum(r["status"] == "complete" for r in rows))
print("complete_total_yen:", sum(int(r["amount_yen"]) for r in rows if r["status"] == "complete"))
