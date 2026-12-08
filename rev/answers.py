"""Ground model-written answers in owned, saved result cells; never generate figures."""

import json
import re
from decimal import Decimal, ROUND_HALF_UP, localcontext

MAX_ANALYSES = 3
REFERENCE = re.compile(r"\{\{(?:(previous):)?([1-3]):([0-9]{1,3}):([a-z][a-z0-9_]{0,47})\}\}")


def saved_results(row):
    return [*row["context"].get("prior_results", []), *([row["result"]] if row["result"] else [])]


def chart_spec(result, measure=None):
    """Chart saved observations only; never aggregate, truncate or mix units."""
    types, names, rows = result["column_types"], result["columns"], result["rows"]
    dimensions = [i for i, kind in enumerate(types) if kind in ("date", "text")]
    measures = [i for i, kind in enumerate(types) if kind in ("decimal", "integer")]
    observed = result.get("execution_evidence", {}).get("load_contract", {}).get("mode") == "observed"
    if (not result["complete"] and not observed) or len(dimensions) != 1 or not measures or not 2 <= len(rows) <= 100:
        raise ValueError("chart_unavailable")
    x, y = dimensions[0], measures[0] if measure is None else measure
    if y not in measures or len({r[x] for r in rows}) != len(rows):
        raise ValueError("chart_unavailable")
    if any(r[x] is None or r[y] is None or not Decimal(str(r[y])).is_finite() for r in rows):
        raise ValueError("chart_unavailable")
    kind = "line" if types[x] == "date" else "bar"
    if kind == "bar" and len(rows) > 30:
        raise ValueError("chart_unavailable")
    labels = result.get("column_labels", names)
    units = result.get("column_units", [""] * len(names))
    points = [{"label": str(row[x]), "value": str(row[y])} for row in rows]
    return {"kind": kind, "points": sorted(points, key=lambda p: p["label"]) if kind == "line" else points,
            "label": labels[y], "dimension": labels[x], "unit": units[y], "period": result["period"],
            "watermark": result["watermark"], "complete": result["complete"]}


def result_view(result, number):
    """Bound model context without truncating the actual saved result or chart."""
    view = {k: result[k] for k in ("columns", "column_types", "rows", "period", "complete", "watermark")}
    view.update(number=number, column_units=result.get("column_units", []), total_rows=len(result["rows"]))
    view["rows"] = result["rows"][:60]
    while view["rows"] and len(json.dumps(view, ensure_ascii=False).encode()) > 16_000:
        view["rows"] = view["rows"][:-1]
    view["preview_only"] = len(view["rows"]) != len(result["rows"])
    return view


def format_cell(result, row_index, column):
    try:
        index = result["columns"].index(column)
        value = result["rows"][row_index][index]
        kind = result["column_types"][index]
        units = result.get("column_units", [""] * len(result["columns"]))
        unit = units[index]
    except (ValueError, IndexError, KeyError, TypeError):
        raise ValueError("invalid_answer_reference") from None
    if value is None:
        return "not defined" if unit == "percent" else "not available"
    if kind == "decimal":
        if not isinstance(value, str):
            raise ValueError("exact_answer_value_required")
        with localcontext() as context:
            context.prec = 50
            number = Decimal(value)
            if not number.is_finite():
                raise ValueError("exact_answer_value_required")
            display = number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return ("KES " if unit == "KES" else "") + f"{display:,.2f}" + ("%" if unit == "percent" else "")
    return str(value)


def bind_answer(body, current, previous=(), *, follow_up=None):
    """The model supplies prose and cell references; the app supplies every figure.

    This validates value provenance, not every semantic assertion in model prose.
    Business correctness still requires approved definitions and independent cases.
    """
    if not isinstance(body, str) or not body.strip() or len(body) > 6000:
        raise ValueError("invalid_answer_text")
    remaining = REFERENCE.sub("", body)
    if any(marker in remaining for marker in ("{{", "}}")) or re.search(r"\d", remaining):
        raise ValueError("answer_figures_require_saved_cell_references")
    used_previous = False

    def replace(match):
        nonlocal used_previous
        source = previous if match[1] else current
        index = int(match[2]) - 1
        if index >= len(source):
            raise ValueError("invalid_answer_reference")
        used_previous |= bool(match[1])
        return format_cell(source[index], int(match[3]), match[4])

    text = REFERENCE.sub(replace, body).strip()
    evidence = [*current, *(previous if used_previous else [])]
    if not current and used_previous:
        text += "\nBased on saved results; no new database query."
    if evidence:
        if any(not result["complete"] for result in evidence):
            text += "\nIncomplete or unverified data: observed values, not a complete total."
        if len({result["watermark"] for result in evidence}) > 1:
            text += "\nThese analyses have different load watermarks; they are not a verified common snapshot."
        text += "\nReporting periods: " + "; ".join(dict.fromkeys(r["period"] for r in evidence)) + "."
        text += "\nData loaded: " + "; ".join(dict.fromkeys(r["watermark"] or "unavailable" for r in evidence)) + " (Africa/Nairobi)."
    if follow_up:
        if (not isinstance(follow_up, str) or len(follow_up) > 300 or "\n" in follow_up
                or not follow_up.endswith("?") or "{{" in follow_up):
            raise ValueError("invalid_follow_up_question")
        text += "\nNext question: " + follow_up
    return text
