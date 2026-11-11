"""
Synthetic test/eval fixtures, generated on demand (no binary files and no
real third-party data in the repo).

- `make_churn_csv(path)`: a churn-shaped CSV (customerID, 0/1 SeniorCitizen,
  Yes/No Churn, a 3-value Contract column, MonthlyCharges, TotalCharges with a
  few blank " " cells), loosely modelled on public telco churn datasets.
- `make_superstore_xlsx(path)`: a retail-orders-shaped 2-sheet workbook
  ("Orders" and "Returns") with ID-like columns (Row ID, Order ID, Postal
  Code), a constant Country, 4 regions, 3 categories, Sales and Profit.

Every value comes from a seeded random generator, so the files are identical
on every run. Expected answers are computed from the generated data with
plain pandas in the tests, never hard-coded here.

This file is pinned in eval/MANIFEST.sha256 (the routing and complex-file
evals depend on it).
"""

from __future__ import annotations

import csv
import random
from pathlib import Path

CONTRACTS = ("Month-to-month", "One year", "Two year")
CHURN_P = {"Month-to-month": 0.42, "One year": 0.12, "Two year": 0.03}
PAYMENTS = ("Electronic check", "Mailed check", "Bank transfer", "Credit card")

REGIONS = ("West", "East", "Central", "South")
REGION_WEIGHT = {"West": 1.35, "East": 1.15, "Central": 0.95, "South": 0.8}
CATEGORIES = {
    "Technology": (("Phones", 420.0), ("Machines", 610.0), ("Accessories", 180.0)),
    "Furniture": (("Chairs", 330.0), ("Tables", 520.0), ("Bookcases", 290.0)),
    "Office Supplies": (("Paper", 35.0), ("Binders", 60.0), ("Storage", 140.0)),
}
CITIES = {
    "West": (("Seattle", "Washington", 98101), ("Los Angeles", "California", 90001)),
    "East": (("New York City", "New York", 10001), ("Philadelphia", "Pennsylvania", 19104)),
    "Central": (("Chicago", "Illinois", 60601), ("Houston", "Texas", 77001)),
    "South": (("Atlanta", "Georgia", 30301), ("Miami", "Florida", 33101)),
}


def make_churn_csv(path: str | Path, rows: int = 240, seed: int = 7) -> Path:
    rng = random.Random(seed)
    path = Path(path)
    header = ["customerID", "gender", "SeniorCitizen", "Partner", "tenure", "Contract",
              "PaymentMethod", "MonthlyCharges", "TotalCharges", "Churn"]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for i in range(rows):
            contract = rng.choices(CONTRACTS, weights=(5, 3, 2))[0]
            tenure = 0 if i % 60 == 5 else rng.randint(1, 72)
            monthly = round(rng.uniform(18.0, 118.0), 2)
            total = " " if tenure == 0 else f"{monthly * tenure:.2f}"
            churn = "Yes" if rng.random() < CHURN_P[contract] else "No"
            w.writerow([
                f"{1000 + i:04d}-{rng.choice('ABCDEFGHJK')}{rng.choice('LMNPQRSTUV')}X",
                rng.choice(("Female", "Male")),
                1 if rng.random() < 0.16 else 0,
                rng.choice(("Yes", "No")),
                tenure,
                contract,
                rng.choice(PAYMENTS),
                f"{monthly:.2f}",
                total,
                churn,
            ])
    return path


def make_superstore_xlsx(path: str | Path, rows: int = 320, seed: int = 11) -> Path:
    import pandas as pd

    rng = random.Random(seed)
    path = Path(path)
    orders = []
    order_no = 100000
    row_id = 1
    while row_id <= rows:
        order_no += rng.randint(1, 9)
        region = rng.choice(REGIONS)
        city, state, postal = rng.choice(CITIES[region])
        for _ in range(rng.randint(1, 4)):
            if row_id > rows:
                break
            category = rng.choice(tuple(CATEGORIES))
            sub, base = rng.choice(CATEGORIES[category])
            qty = rng.randint(1, 9)
            sales = round(base * qty * REGION_WEIGHT[region] * rng.uniform(0.4, 1.3), 2)
            discount = rng.choice((0.0, 0.0, 0.1, 0.2))
            orders.append({
                "Row ID": row_id,
                "Order ID": f"CA-2026-{order_no}",
                "Order Date": f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
                "Customer Name": f"Customer {rng.randint(1, 120):03d}",
                "Country": "United States",
                "City": city,
                "State": state,
                "Postal Code": postal,
                "Region": region,
                "Category": category,
                "Sub-Category": sub,
                "Sales": sales,
                "Quantity": qty,
                "Discount": discount,
                "Profit": round(sales * rng.uniform(-0.15, 0.35), 2),
            })
            row_id += 1
    returns = [{"Returned": "Yes", "Order ID": o["Order ID"]}
               for o in orders[:: max(1, len(orders) // 30)]]
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        pd.DataFrame(orders).to_excel(xw, sheet_name="Orders", index=False)
        pd.DataFrame(returns).to_excel(xw, sheet_name="Returns", index=False)
    return path


FIXTURES = {
    "fixture:churn.csv": make_churn_csv,
    "fixture:superstore.xlsx": make_superstore_xlsx,
}


def materialize(name: str, folder: str | Path) -> Path:
    """Write fixture `name` (e.g. "fixture:churn.csv") into `folder`; return its path."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    return FIXTURES[name](folder / name.split(":", 1)[1])
