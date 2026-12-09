"""Generic CSV table profiling and cited-range comparison.

Domain-free core: any local CSV (metrics, inventory, measurements) can be
profiled without uploading it, and numeric columns can be compared against
caller-supplied ranges. Every range must carry a source citation; columns
without a cited range are reported as unverified and never recommended on.
Malformed input fails loudly instead of inventing numbers.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, Dict, List, Mapping, Union


def _rows(source: Union[str, Path]) -> List[Dict[str, str]]:
    text = Path(source).read_text(encoding="utf-8-sig") if isinstance(source, Path) \
        or (isinstance(source, str) and "\n" not in source and Path(source).exists()) else str(source)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or not any((f or "").strip() for f in reader.fieldnames):
        raise ValueError("CSV has no header row")
    rows = []
    for line_no, row in enumerate(reader, start=2):
        if None in row or any(v is None for v in row.values()):
            raise ValueError(f"Malformed CSV row at line {line_no}: field count mismatch")
        if any(str(v).strip() for v in row.values()):
            rows.append({str(k).strip(): str(v).strip() for k, v in row.items()})
    if not rows:
        raise ValueError("CSV has a header but no data rows")
    return rows


def profile_csv(source: Union[str, Path], *, sample_rows: int = 3) -> Dict[str, Any]:
    rows = _rows(source)
    columns = list(rows[0].keys())
    profile: Dict[str, Any] = {}
    for col in columns:
        values = [r[col] for r in rows]
        numeric: List[float] = []
        for v in values:
            try:
                numeric.append(float(v.replace(",", ".")))
            except ValueError:
                pass
        entry: Dict[str, Any] = {
            "non_empty": sum(1 for v in values if v),
            "empty": sum(1 for v in values if not v),
            "numeric_count": len(numeric),
        }
        if numeric:
            entry.update(min=min(numeric), max=max(numeric),
                         mean=round(sum(numeric) / len(numeric), 6))
        profile[col] = entry
    return {"rows": len(rows), "columns": columns, "profile": profile,
            "sample": rows[:max(0, sample_rows)]}


def compare_csv_to_ranges(
    source: Union[str, Path],
    ranges: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    """Compare the first data row's numeric columns to cited ranges.

    ranges: {column: {"min": float, "max": float, "source": str}}.
    A range without a source is rejected; a column without a range is
    returned as unverified with no recommendation.
    """
    rows = _rows(source)
    row = rows[0]
    results: List[Dict[str, Any]] = []
    for col, raw in row.items():
        spec = ranges.get(col)
        if spec is None:
            results.append({"column": col, "value": raw, "status": "unverified",
                            "source": None, "recommendation": None})
            continue
        source_cite = str(spec.get("source") or "").strip()
        if not source_cite:
            raise ValueError(f"Range for '{col}' has no source citation")
        try:
            value = float(raw.replace(",", "."))
            low, high = float(spec["min"]), float(spec["max"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Non-numeric value or range for '{col}': {raw!r}") from exc
        status = "below" if value < low else "above" if value > high else "within"
        results.append({"column": col, "value": value, "min": low, "max": high,
                        "status": status, "source": source_cite,
                        "recommendation": None if status == "within" else
                        f"{col} is {status} the cited range [{low}, {high}] ({source_cite})"})
    return {"compared_row": row, "results": results,
            "unverified_columns": [r["column"] for r in results if r["status"] == "unverified"]}


__all__ = ["profile_csv", "compare_csv_to_ranges"]
