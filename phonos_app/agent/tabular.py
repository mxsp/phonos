"""Small CSV engine for Copilot: parse, filter, sort, select and aggregate.

Pure Python, no pandas.  Used by ``table_query`` and ``make_chart`` on CSV
artifacts and workspace CSV files.  Inputs are size-limited so one call cannot
tie up a worker.
"""

from __future__ import annotations

import csv
import io
import math
import statistics

MAX_ROWS = 100_000
MAX_COLUMNS = 200
MAX_CELL = 2000

OPS = ("=", "!=", ">", ">=", "<", "<=", "contains", "not_contains", "startswith", "in", "empty", "not_empty")
AGGREGATES = ("count", "sum", "mean", "median", "min", "max", "std", "distinct")


class TableError(Exception):
    pass


def parse_csv(text: str) -> tuple[list[str], list[list[str]]]:
    """Return ``(headers, rows)``; tab-separated input is detected from the first line."""
    text = str(text or "").lstrip("\ufeff")
    lines = text.splitlines()
    first = next((line for line in lines if line.strip()), "")
    if not first:
        raise TableError("The table is empty.")
    delimiter = "\t" if first.count("\t") > first.count(",") else (";" if first.count(";") > first.count(",") else ",")
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    headers: list[str] = []
    rows: list[list[str]] = []
    for raw in reader:
        if not raw or not any(cell.strip() for cell in raw):
            continue
        if not headers:
            seen: dict[str, int] = {}
            for index, cell in enumerate(raw[:MAX_COLUMNS]):
                name = " ".join(cell.split())[:80] or f"col_{index + 1}"
                if name in seen:
                    seen[name] += 1
                    name = f"{name}_{seen[name]}"
                else:
                    seen[name] = 1
                headers.append(name)
            continue
        row = [cell[:MAX_CELL] for cell in raw[:len(headers)]]
        row += [""] * (len(headers) - len(row))
        rows.append(row)
        if len(rows) >= MAX_ROWS:
            break
    if not headers:
        raise TableError("The table has no header row.")
    return headers, rows


def to_csv(headers: list[str], rows: list[list]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if v is None else (fmt_number(v) if isinstance(v, float) else v) for v in row])
    return out.getvalue()


def number(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(float(value)) else None
    text = str(value if value is not None else "").strip().replace("\u2212", "-")
    if not text:
        return None
    if text.endswith("%"):
        text = text[:-1]
    try:
        result = float(text)
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def fmt_number(value: float) -> str:
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.6g}"


def column_index(headers: list[str], name) -> int:
    wanted = str(name or "").strip()
    if wanted in headers:
        return headers.index(wanted)
    lowered = [h.lower() for h in headers]
    if wanted.lower() in lowered:
        return lowered.index(wanted.lower())
    raise TableError(f"Unknown column '{wanted[:60]}'. Columns: {', '.join(headers[:40])}")


def _matches(cell: str, op: str, value) -> bool:
    if op == "empty":
        return not str(cell).strip()
    if op == "not_empty":
        return bool(str(cell).strip())
    if op == "in":
        options = value if isinstance(value, list) else [v.strip() for v in str(value or "").split(",")]
        return str(cell).strip().lower() in {str(v).strip().lower() for v in options}
    if op in ("contains", "not_contains", "startswith"):
        hay, needle = str(cell).lower(), str(value if value is not None else "").lower()
        if op == "startswith":
            return hay.startswith(needle)
        return (needle in hay) == (op == "contains")
    left, right = number(cell), number(value)
    if left is not None and right is not None:
        a, b = left, right
    else:
        a, b = str(cell).strip().lower(), str(value if value is not None else "").strip().lower()
    if op == "=":
        return a == b
    if op == "!=":
        return a != b
    if left is None and right is not None:
        return False  # a blank or text cell never passes a numeric comparison
    return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[op]


def _aggregate(op: str, cells: list[str]) -> float | int | str | None:
    if op == "count":
        return len(cells)
    if op == "distinct":
        return len({str(c).strip() for c in cells if str(c).strip()})
    values = [v for v in (number(c) for c in cells) if v is not None]
    if not values:
        return None
    if op == "sum":
        return sum(values)
    if op == "mean":
        return sum(values) / len(values)
    if op == "median":
        return statistics.median(values)
    if op == "min":
        return min(values)
    if op == "max":
        return max(values)
    if op == "std":
        return statistics.stdev(values) if len(values) > 1 else 0.0
    raise TableError(f"Unknown aggregate '{op}'. Use one of: {', '.join(AGGREGATES)}.")


def _sort_key(value):
    num = number(value)
    # Numbers first (by value), then text (alphabetically), blanks last.
    if num is not None:
        return (0, num, "")
    text = str(value if value is not None else "").strip().lower()
    return (1 if text else 2, 0.0, text)


def query(headers: list[str], rows: list[list[str]], *, where=None, select=None, group_by=None,
          aggregates=None, sort=None, limit: int | None = None) -> dict:
    """Run a query; returns ``{"headers", "rows", "matched", "total"}``."""
    filters = []
    for item in where or []:
        if not isinstance(item, dict):
            raise TableError('Each filter must be an object {"column", "op", "value"}.')
        op = str(item.get("op") or "=").strip().lower()
        op = {"==": "=", "eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
              "like": "contains"}.get(op, op)
        if op not in OPS:
            raise TableError(f"Unknown filter op '{op}'. Use one of: {', '.join(OPS)}.")
        filters.append((column_index(headers, item.get("column")), op, item.get("value")))
    matched = [row for row in rows if all(_matches(row[i], op, value) for i, op, value in filters)]

    if group_by or aggregates:
        keys = [column_index(headers, name) for name in (group_by or [])]
        specs = []
        for item in aggregates or [{"op": "count"}]:
            if isinstance(item, str):
                op, _, col = item.partition(":")
                item = {"op": op, "column": col or None}
            op = str(item.get("op") or "count").strip().lower()
            if op not in AGGREGATES:
                raise TableError(f"Unknown aggregate '{op}'. Use one of: {', '.join(AGGREGATES)}.")
            col = item.get("column")
            index = column_index(headers, col) if col else None
            if index is None and op not in ("count",):
                raise TableError(f"Aggregate '{op}' needs a column.")
            name = str(item.get("as") or (f"{op}_{headers[index]}" if index is not None else "count"))[:80]
            specs.append((op, index, name))
        groups: dict[tuple, list[list[str]]] = {}
        for row in matched:
            groups.setdefault(tuple(row[i] for i in keys), []).append(row)
        if not keys and not groups:
            groups[()] = []
        out_headers = [headers[i] for i in keys] + [name for _, _, name in specs]
        out_rows = []
        for key, members in groups.items():
            values = []
            for op, index, _ in specs:
                cells = [m[index] for m in members] if index is not None else [""] * len(members)
                values.append(_aggregate(op, cells))
            out_rows.append(list(key) + values)
    else:
        if select:
            indices = [column_index(headers, name) for name in select]
        else:
            indices = list(range(len(headers)))
        out_headers = [headers[i] for i in indices]
        out_rows = [[row[i] for i in indices] for row in matched]

    for item in reversed(_sort_specs(sort)):
        index = column_index(out_headers, item[0])
        out_rows.sort(key=lambda r, i=index: _sort_key(r[i]), reverse=item[1])
        if item[1]:  # keep blanks last even when descending
            out_rows.sort(key=lambda r, i=index: 1 if r[i] in (None, "") else 0)
    total = len(out_rows)
    if limit is not None:
        out_rows = out_rows[:max(0, int(limit))]
    return {"headers": out_headers, "rows": out_rows, "matched": len(matched), "total": total}


def _sort_specs(sort) -> list[tuple[str, bool]]:
    if not sort:
        return []
    items = sort if isinstance(sort, list) else [sort]
    out = []
    for item in items:
        if isinstance(item, str):
            text = item.strip()
            desc = text.startswith("-")
            name = text.lstrip("-+").strip()
            if text.lower().endswith(" desc"):
                name, desc = text[:-5].strip(), True
            elif text.lower().endswith(" asc"):
                name = text[:-4].strip()
            out.append((name, desc))
        elif isinstance(item, dict):
            out.append((str(item.get("column") or ""), bool(item.get("desc"))))
    return out


def markdown_table(headers: list[str], rows: list[list], *, max_rows: int = 50) -> str:
    def cell(value) -> str:
        if isinstance(value, float):
            value = fmt_number(value)
        return str("" if value is None else value).replace("|", "\\|").replace("\n", " ")[:120]

    lines = ["| " + " | ".join(cell(h) for h in headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows[:max_rows]:
        lines.append("| " + " | ".join(cell(v) for v in row) + " |")
    if len(rows) > max_rows:
        lines.append(f"\n… {len(rows) - max_rows} more row(s).")
    return "\n".join(lines)
