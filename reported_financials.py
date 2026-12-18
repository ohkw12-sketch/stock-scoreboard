"""Shared filters derived only from four confirmed reported quarters."""
from __future__ import annotations

from collections.abc import Mapping
import re

import numpy as np
import pandas as pd


QUARTER_ORDER = (3, 4, 1, 2)
SALES_COLUMNS = tuple(f"normalized_sales_q{quarter}" for quarter in QUARTER_ORDER)
OP_COLUMNS = tuple(f"normalized_op_q{quarter}" for quarter in QUARTER_ORDER)


def reported_quarter_series(row: Mapping, *, current_year: int | None = None) -> list[dict]:
    """Read standalone reported quarters by their dated provenance, never labels alone."""
    periods = re.findall(r"(20\d{2})Q([1-4])", str(row.get("normalization_periods") or ""))
    as_of = pd.to_datetime(row.get("normalization_as_of") or row.get("quarter_as_of")
                           or row.get("as_of"), errors="coerce")
    if not periods and pd.notna(as_of) and float(row.get("normalized_quarter_count") or 0) == 4:
        end = pd.Period(as_of, freq="Q")
        periods = [(str(p.year), str(p.quarter)) for p in (end - n for n in (3, 2, 1, 0))]
    result = []
    for year_text, quarter_text in periods:
        year, quarter = int(year_text), int(quarter_text)
        period = pd.Period(f"{year}Q{quarter}", freq="Q")
        if current_year is not None and year != current_year:
            continue
        if pd.notna(as_of) and period.end_time.date() > as_of.date():
            continue
        sales = pd.to_numeric(row.get(f"normalized_sales_q{quarter}"), errors="coerce")
        op = pd.to_numeric(row.get(f"normalized_op_q{quarter}"), errors="coerce")
        if pd.isna(sales) or pd.isna(op) or not np.isfinite(sales) or not np.isfinite(op) or sales <= 0:
            continue
        result.append({"period": str(period), "quarter": quarter, "year": year,
                       "sales": float(sales), "op": float(op), "asOf": str(period.end_time.date())})
    return sorted(result, key=lambda item: item["period"])


def latest_reported_pair(row: Mapping, *, current_year: int) -> tuple[dict | None, dict | None]:
    quarters = reported_quarter_series(row, current_year=current_year)
    latest = quarters[-1] if quarters else None
    previous = quarters[-2] if len(quarters) > 1 else None
    if previous and pd.Period(previous["period"], freq="Q") + 1 != pd.Period(latest["period"], freq="Q"):
        previous = None
    return previous, latest


def add_four_quarter_metrics(frame: pd.DataFrame) -> pd.DataFrame:
    """Add complete-history, average-sales and mean-quarterly-margin columns.

    The margin is the simple mean of the four individual quarterly margins.
    It deliberately differs from TTM operating profit divided by TTM sales.
    """
    data = frame.copy()
    for column in SALES_COLUMNS + OP_COLUMNS:
        if column not in data:
            data[column] = np.nan
        data[column] = pd.to_numeric(data[column], errors="coerce")
    sales = data[list(SALES_COLUMNS)]
    operating_profit = data[list(OP_COLUMNS)].copy()
    operating_profit.columns = sales.columns
    complete = sales.notna().all(axis=1) & operating_profit.notna().all(axis=1) & sales.gt(0).all(axis=1)
    if "normalized_quarter_count" in data:
        reported_count = pd.to_numeric(data["normalized_quarter_count"], errors="coerce")
        complete &= reported_count.eq(4)
    data["reported_four_quarter_complete"] = complete
    data["average_quarterly_sales"] = sales.mean(axis=1).where(complete)
    quarterly_margins = operating_profit.div(sales).mul(100)
    data["average_quarterly_op_margin_pct"] = quarterly_margins.mean(axis=1).where(complete)
    return data


def four_quarter_metrics(row: Mapping) -> dict:
    """Return the same four-quarter metrics for a dict-like record."""
    data = add_four_quarter_metrics(pd.DataFrame([dict(row)]))
    item = data.iloc[0]
    complete = bool(item["reported_four_quarter_complete"])
    return {
        "complete": complete,
        "averageQuarterlySales": (
            float(item["average_quarterly_sales"])
            if complete and pd.notna(item["average_quarterly_sales"]) else None
        ),
        "averageQuarterlyOperatingMarginPct": (
            float(item["average_quarterly_op_margin_pct"])
            if complete and pd.notna(item["average_quarterly_op_margin_pct"]) else None
        ),
    }
