"""Validate data-only business packages; files bootstrap the PostgreSQL registry."""

import hashlib
import json
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "content/synthetic-telecom-ke"


def validate_package(package):
    """One bounded import/edit validation path. No scripts, paths or remote fetches."""
    if not isinstance(package, dict) or set(package) != {"context", "reference_cases", "supporting_text"}:
        raise ValueError("invalid_content_package")
    encoded = json.dumps(package, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(encoded.encode()) > 32_000:
        raise ValueError("content_size_exceeded")
    context, references = package["context"], package["reference_cases"]
    if (not isinstance(context, dict) or not isinstance(references, dict)
            or not isinstance(package["supporting_text"], str) or len(package["supporting_text"]) > 12_000):
        raise ValueError("invalid_content_package")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", package["supporting_text"]):
        raise ValueError("invalid_supporting_text")
    required = {"version", "environment", "synthetic", "owner", "effective_date", "disclaimer",
                "table", "grain", "columns", "metric", "periods", "report", "sources"}
    if (not required <= context.keys() or set(context) - required - {"fixture", "binding", "load", "date_encoding"}
            or ("fixture" in context) == ("load" in context)):
        raise ValueError("invalid_content_fields")
    if re.search(r"AIza[A-Za-z0-9_-]{20,}|\bsk-[A-Za-z0-9_-]{20,}|\bBearer\s+[A-Za-z0-9_.-]{20,}", encoded):
        raise ValueError("credentials_not_allowed_in_business_content")
    try:
        if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", context["version"])
                or context["environment"] not in ("development-only", "internal")
                or context["synthetic"] is not (context["environment"] == "development-only")
                or references["context_version"] != context["version"] or references["synthetic"] is not context["synthetic"]
                or not context["owner"].strip() or date.fromisoformat(context["effective_date"]).isoformat() != context["effective_date"]):
            raise ValueError("invalid_content_metadata")
        table = context["table"]
        if (set(table) != {"catalog", "database", "name", "production_binding_approved"}
                or table["production_binding_approved"] is not (not context["synthetic"])):
            raise ValueError("unqualified_data_binding")
        identifiers = [table[k] for k in ("catalog", "database", "name")] + list(context["columns"])
        if any(not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}", v) for v in identifiers):
            raise ValueError("invalid_content_identifier")
        if not 1 <= len(context["columns"]) <= 64 or any(
                not isinstance(v, dict) or not isinstance(v.get("type"), str) for v in context["columns"].values()):
            raise ValueError("invalid_content_schema")
        for column in context["columns"].values():
            if (set(column) - {"type", "meaning", "values"}
                    or "meaning" in column and not isinstance(column["meaning"], str)
                    or "values" in column and (not isinstance(column["values"], list)
                        or len(column["values"]) > 256 or any(not isinstance(v, str) for v in column["values"]))):
                raise ValueError("invalid_content_schema")
        if not isinstance(context["grain"], str) or not isinstance(context["metric"], dict) or not isinstance(context["periods"], dict):
            raise ValueError("invalid_content_definitions")
        data_contract(context)
        cases = references["cases"]
        if not isinstance(cases, list) or not 1 <= len(cases) <= 100:
            raise ValueError("reference_cases_required")
        names = set()
        with localcontext() as decimal_context:
            decimal_context.prec = 50
            for case in cases:
                if not isinstance(case, dict) or not isinstance(case.get("name"), str) or not case["name"] or case["name"] in names:
                    raise ValueError("invalid_reference_case")
                names.add(case["name"])
                if "complete" in case and type(case["complete"]) is not bool:
                    raise ValueError("invalid_reference_completeness")
                if "input_values" in case:
                    if not isinstance(case["input_values"], list) or len(case["input_values"]) > 1000:
                        raise ValueError("invalid_reference_values")
                    values = [Decimal(v) for v in case["input_values"] if v is not None and isinstance(v, str)]
                    if len(values) != sum(v is not None for v in case["input_values"]) or any(not v.is_finite() for v in values):
                        raise ValueError("invalid_reference_values")
                    total = sum(values, Decimal(0)) if values else None
                    expected = Decimal(case["expected_sum"]) if case["expected_sum"] is not None else None
                    if total != expected or ("nonnull_count" in case and case["nonnull_count"] != len(values)):
                        raise ValueError("reference_calculation_mismatch")
                    if "expected_display" in case and format(total.quantize(Decimal(".01"), rounding=ROUND_HALF_UP), "f") != case["expected_display"]:
                        raise ValueError("reference_display_mismatch")
                    if (not values or None in case["input_values"]) and case.get("complete") is True:
                        raise ValueError("reference_completeness_mismatch")
                if "minimum_watermark" in case and case.get("complete") is True and case["minimum_watermark"] != case["maximum_watermark"]:
                    raise ValueError("reference_completeness_mismatch")
                if "expected_fiscal_year_start" in case and fiscal_year_start(date.fromisoformat(case["as_of"])).isoformat() != case["expected_fiscal_year_start"]:
                    raise ValueError("reference_fiscal_period_mismatch")
                if "expected_end_exclusive" in case:
                    start, end = default_period(date.fromisoformat(case["as_of"]), date.fromisoformat(case["complete_through"]))
                    if (start.isoformat(), end.isoformat()) != (case["expected_start"], case["expected_end_exclusive"]):
                        raise ValueError("reference_default_period_mismatch")
    except (KeyError, TypeError, AttributeError, ArithmeticError):
        raise ValueError("invalid_content_package") from None
    return json.loads(encoded), hashlib.sha256(encoded.encode()).hexdigest()


def data_contract(context):
    """Deployment-owned semantic columns and explicit, bounded load evidence."""
    legacy = context.get("synthetic") is True and "fixture" in context
    binding = context.get("binding", {"date": "revenue_date", "amount": "net_revenue", "watermark": "inserted_at"} if legacy else {})
    if (set(binding) != {"date", "amount", "watermark"}
            or len(set(binding.values())) != 3
            or any(value not in context["columns"] for value in binding.values())):
        raise ValueError("invalid_data_binding")
    decimal_type = re.fullmatch(r"DECIMAL(?:V[23])?\((\d+),\s*(\d+)\)",context["columns"][binding["amount"]]["type"].upper())
    encoding = context.get("date_encoding", "date")
    if encoding not in ("date", "yyyymmdd"):
        raise ValueError("unsupported_date_encoding")
    if (canonical_type(context["columns"][binding["date"]]["type"]) != ("INT" if encoding == "yyyymmdd" else "DATE")
            or decimal_type is None or not 0 <= int(decimal_type[2]) <= 7 or not int(decimal_type[2]) <= int(decimal_type[1]) <= 38
            or not context["columns"][binding["watermark"]]["type"].upper().startswith("DATETIME")
            or context["metric"].get("formula") != f"SUM({binding['amount']})"
            or context["metric"].get("currency") != "KES" or context["metric"].get("precision") != 7):
        raise ValueError("unsupported_revenue_semantics")
    load = ({**context["fixture"], "mode": "snapshot", "rows_per_day": 12} if legacy else context.get("load", {}))
    if (load.get("mode") not in ("snapshot", "observed") or not legacy and set(load) -
            {"mode", "start", "complete_through", "watermark", "rows_per_day", "note"}):
        raise ValueError("invalid_load_contract")
    if load["mode"] == "snapshot":
        for field in ("start", "complete_through"):
            if date.fromisoformat(load[field]).isoformat() != load[field]:
                raise ValueError("invalid_load_contract")
        from datetime import datetime
        if (date.fromisoformat(load["start"]) > date.fromisoformat(load["complete_through"])
                or not isinstance(load["watermark"], str) or datetime.fromisoformat(load["watermark"]).tzinfo is not None
                or type(load.get("rows_per_day")) is not int or not 1 <= load["rows_per_day"] <= 1_000_000):
            raise ValueError("invalid_load_contract")
    elif any(load.get(key) is not None for key in ("complete_through", "watermark", "rows_per_day")):
        raise ValueError("observed_load_cannot_claim_completeness")
    return binding, load


def canonical_type(value):
    return re.sub(r"\s+","",value).upper().replace("DATETIMEV2","DATETIME").replace("DATEV2","DATE").replace("DECIMALV3","DECIMAL").replace("DECIMALV2","DECIMAL")


def schema_matches(columns, rows):
    """Compare the real bounded DESCRIBE response with the reviewed projection."""
    try:
        observed = {row["Field"].casefold():canonical_type(row["Type"]) for row in rows}
        return len(observed)==len(rows) and all(observed.get(name.casefold())==canonical_type(spec["type"])
                                              for name,spec in columns.items())
    except (KeyError,TypeError,AttributeError):
        return False


def deployment_contract(package):
    """Publication cannot silently change access, implemented arithmetic or load rules."""
    c = package["context"]
    return {"table": c["table"], "columns": {k: v["type"] for k, v in c["columns"].items()},
            **{key: c[key] for key in ("metric", "periods", "report")}, "date_encoding": c.get("date_encoding", "date"),
            "data_contract": data_contract(c)}


def configured_package(table, rows, *, binding=None, date_encoding=None):
    """Bootstrap the agreed revenue rules from the configured table's real schema."""
    from datetime import datetime, timezone
    package, _ = load_package()
    context = package["context"]
    columns = {row["Field"]: {"type": row["Type"]} for row in rows}
    if not columns or len(columns) != len(rows):
        raise ValueError("invalid_content_schema")
    binding = dict(binding or {})
    dates = [name for name in ("id_date", "revenue_date") if name in columns]
    if "date" not in binding:
        if len(dates) != 1:
            raise ValueError("Set REVENUE_DATE_COLUMN to the reporting-date column")
        binding["date"] = dates[0]
    binding.setdefault("amount", "net_revenue")
    binding.setdefault("watermark", "inserted_at")
    if any(name not in columns for name in binding.values()):
        raise ValueError("Configured date, amount or load-time column is missing; check the optional column overrides")
    encoding = date_encoding or ("yyyymmdd" if canonical_type(columns[binding["date"]]["type"]) == "INT" else "date")
    signature = json.dumps([table, columns, binding, encoding], sort_keys=True)
    version = "configured-" + hashlib.sha256(signature.encode()).hexdigest()[:16]
    context.update(version=version, environment="internal", synthetic=False,
        owner="Configured revenue source", effective_date=datetime.now(timezone(timedelta(hours=3))).date().isoformat(),
        disclaimer="Values from the configured source. Load completeness is unverified; reported values are observations.",
        table={**table, "production_binding_approved": True}, columns=columns, binding=binding, date_encoding=encoding,
        grain="Rows as stored in the configured source; no uniqueness, deduplication or complete-snapshot assumption.",
        load={"mode": "observed", "note": "The load-time column does not establish reporting completeness."}, sources=[])
    context.pop("fixture", None)
    context["columns"][binding["date"]]["meaning"] = "Reporting date in Africa/Nairobi; normalized to SQL DATE by the app."
    context["columns"][binding["amount"]]["meaning"] = "Configured net revenue in KES; preserve reversals and missing values."
    context["columns"][binding["watermark"]]["meaning"] = "Load timestamp; not proof that a reporting day is complete."
    context["metric"]["formula"] = f"SUM({binding['amount']})"
    context["report"] = {"name": "Revenue", "dimensions": [name for name in columns if name not in binding.values()]}
    package["reference_cases"] = {"context_version": version, "synthetic": False,
        "purpose": "Built-in arithmetic check, not an acceptance result for the configured database.",
        "cases": [{"name": "decimal_arithmetic", "input_values": ["0.1000000", "0.2000000"], "expected_sum": "0.3000000"}]}
    return validate_package(package)[0]


def load_package(root=ROOT):
    context, version, reference_data = _read_reviewed(root)
    package, _ = validate_package({"context": context,
        "reference_cases": json.loads(reference_data),
        "supporting_text": ""})
    return package, version


def _read_reviewed(root):
    root = root.resolve()
    manifest_data = (root / "manifest.json").read_bytes()
    if len(manifest_data) > 10_000:
        raise ValueError("Context manifest size exceeded")
    manifest = json.loads(manifest_data)
    if (set(manifest["files"]) != {"context.json", "reference_cases.json"}
            or manifest["environment"] not in ("development-only", "internal")):
        raise ValueError("Reviewed context files and declared environment are required")
    verified = {}
    for name, expected in manifest["files"].items():
        path = (root / name).resolve()
        if path.parent != root or path.suffix != ".json":
            raise ValueError("Context may contain only reviewed JSON files in its own directory")
        data = path.read_bytes()
        if len(data) > 100_000 or hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Business context checksum/size mismatch")
        verified[name] = data
    context = json.loads(verified["context.json"])
    if (context.get("synthetic") is not (manifest["environment"] == "development-only")
            or context["environment"] != manifest["environment"]
            or context["version"] != manifest["version"]):
        raise ValueError("This context is authorized for synthetic development only")
    return context, fingerprint_manifest(manifest), verified["reference_cases.json"]


def load_context(root=ROOT):
    context, version, _ = _read_reviewed(root)
    return context, version


def fingerprint_manifest(manifest):
    return manifest["version"] + ":" + hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def default_period(as_of: date, complete_through: date):
    if type(as_of) is not date or type(complete_through) is not date:
        raise TypeError("Reporting dates must be dates")
    if complete_through >= as_of:
        raise ValueError("A complete day must precede the current local reporting day")
    start = as_of.replace(day=1)
    if complete_through < start:
        raise ValueError("No complete day in the current month; clarification or data refresh required")
    return start, complete_through + timedelta(days=1)


def fiscal_year_start(day: date):
    return date(day.year if day.month >= 4 else day.year - 1, 4, 1)


def last_complete_days(complete_through: date, days: int = 30):
    if type(complete_through) is not date or type(days) is not int or not 1 <= days <= 366:
        raise ValueError("A complete reporting date and 1–366 days are required")
    return complete_through - timedelta(days=days - 1), complete_through + timedelta(days=1)
