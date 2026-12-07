"""Validated revenue analysis through the mandatory MCP gateway."""

import asyncio
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
import sqlglot
from sqlglot import exp
from pydantic import BaseModel, ConfigDict, Field

from rev.business_context import data_contract, load_context
from rev.sql_policy import QueryPolicy, QueryRejected
from rev.observability import trace_headers

# Qualified local MCP0.6.1 contract. Internal deployments must qualify their own limits.
DATABASE_TIMEOUT_SECONDS = 10
MCP_ATTEMPT_TIMEOUT_SECONDS = 12
QUERY_TIMEOUT_SECONDS = 40
MCP_MAX_ATTEMPTS = 3
RESULT_RESERVE_SECONDS = 2


class ReportingPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start: str = Field(description="Inclusive ISO reporting date YYYY-MM-DD")
    end_exclusive: str = Field(description="Exclusive ISO reporting date YYYY-MM-DD")


class ResultColumn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    label: str = Field(min_length=1, max_length=80)
    kind: str = Field(pattern=r"^(text|date|decimal|integer)$")
    unit: str = Field(default="", pattern=r"^(|KES|percent|count)$")


class AnalysisPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sql: str = Field(min_length=1, max_length=20000, description="One Doris SELECT, optionally with CTEs/windows; approved table only. Every output must have an explicit alias matching columns.")
    periods: list[ReportingPeriod] = Field(min_length=1, max_length=4)
    columns: list[ResultColumn] = Field(min_length=1, max_length=12)


def prepare_analysis(plan: AnalysisPlan, *, execution_deadline: float | None = None, content=None):
    """Resolve generated SQL against the real schema and bound every physical scan.

    A single statement returns the result and common-load evidence. Numeric values
    become text IN DORIS before MCP0.6.1 can lose Decimal precision.
    """
    context, version = (content["package"]["context"], content["version"]) if content is not None else load_context()
    binding, load = data_contract(context)
    encoded_dates = context.get("date_encoding", "date") == "yyyymmdd"
    day_column, amount_column, mark_column = binding["date"], binding["amount"], binding["watermark"]
    deadline = min(execution_deadline if execution_deadline is not None else time.time() + QUERY_TIMEOUT_SECONDS,
                   time.time() + QUERY_TIMEOUT_SECONDS)
    expiry_epoch = deadline - DATABASE_TIMEOUT_SECONDS - RESULT_RESERVE_SECONDS
    expires = datetime.fromtimestamp(expiry_epoch,
                                     tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    expiry_test = f"UNIX_TIMESTAMP(NOW(6)) < {expiry_epoch:.6f}"
    table = context["table"]
    policy = QueryPolicy(table["catalog"], table["database"], table["name"],
                         {name: value["type"] for name, value in context["columns"].items()})
    tree = sqlglot.parse_one(policy.validate(plan.sql), read="doris")
    if any(i.name.casefold().startswith("__ra_") for i in tree.find_all(exp.Identifier)):
        raise QueryRejected("Reserved execution identifiers are not permitted")
    if any(tree.find_all(exp.Round)):
        raise QueryRejected("Return unrounded numeric values; rounding is applied only for display")
    for cast in tree.find_all(exp.Cast):
        target_type = cast.to
        if target_type.this == exp.DataType.Type.DECIMAL:
            parameters = target_type.expressions
            if (len(parameters) < 2 or int(parameters[0].this.name) < 30
                    or int(parameters[1].this.name) < 7):
                raise QueryRejected("Preserve at least DECIMAL(30,7); rounding is applied only for display")
    names = [c.name for c in plan.columns]
    # MCP0.6.1 phone-masks any result name containing "mobile", including money.
    # Numeric fields use an app-owned wire schema; business names are restored only
    # after typed validation. Text keeps its name and upstream masking policy.
    wire_names = [f"__ra_value_{i}" if c.kind in ("decimal", "integer") else c.name
                  for i, c in enumerate(plan.columns)]
    if len(set(names)) != len(names) or tree.named_selects != names:
        raise QueryRejected("Output aliases must uniquely match the declared result columns in order")
    ordering = []
    for ordered in tree.args.get("order", exp.Order()).expressions:
        key = ordered.this
        if isinstance(key, exp.Literal) and key.is_int and 1 <= int(key.this) <= len(names):
            name = names[int(key.this)-1]
        elif isinstance(key, exp.Column) and key.name in names:
            name = key.name
        else:
            raise QueryRejected("ORDER BY must reference declared output aliases")
        column = next(c for c in plan.columns if c.name == name)
        datatype = {"decimal": "DECIMAL(38,7)", "integer": "BIGINT", "date": "DATE"}.get(column.kind)
        value = f"CAST(a.{name} AS {datatype})" if datatype else f"a.{name}"
        ordering.append(value + (" DESC" if ordered.args.get("desc") else " ASC")
                        + (" NULLS FIRST" if ordered.args.get("nulls_first") else " NULLS LAST"))
    for node in tree.find_all(exp.Coalesce):
        if any(isinstance(v, exp.Sum) or isinstance(v, exp.Column) and v.name == amount_column for v in node.walk()):
            raise QueryRejected("Missing financial values must not be coalesced to zero")
    periods, days, clauses = [], set(), []
    for period in plan.periods:
        start, end = date.fromisoformat(period.start), date.fromisoformat(period.end_exclusive)
        if (start.isoformat(), end.isoformat()) != (period.start, period.end_exclusive) or not 1 <= (end-start).days <= 366:
            raise QueryRejected("Reporting periods must be canonical and contain 1–366 days")
        days.update(start + timedelta(days=i) for i in range((end-start).days))
        periods.append({"start": period.start, "end_exclusive": period.end_exclusive})
        lower, upper = ((f'{start.year:04d}{start.month:02d}{start.day:02d}',
                         f'{end.year:04d}{end.month:02d}{end.day:02d}') if encoded_dates else (
            f"CAST('{start}' AS DATE)", f"CAST('{end}' AS DATE)"))
        clauses.append(f"({day_column} >= {lower} AND {day_column} < {upper})")
    if len(days) > 366:
        raise QueryRejected("One query may cover at most 366 distinct reporting days")
    target = (table["catalog"].casefold(), table["database"].casefold(), table["name"].casefold())
    for source in list(tree.find_all(exp.Table)):
        if (source.catalog.casefold(), source.db.casefold(), source.name.casefold()) == target:
            alias = source.alias or source.name
            source.replace(exp.Table(this=exp.to_identifier("__ra_source"),
                                     alias=exp.TableAlias(this=exp.to_identifier(alias))))
    original_with = tree.args.get("with_")
    if original_with and original_with.args.get("recursive"):
        raise QueryRejected("Recursive queries are not allowed")
    ctes = [c.sql(dialect="doris") for c in original_with.expressions] if original_with else []
    tree.set("with_", None)
    projection = [f"CASE WHEN LENGTH(CAST({name} AS STRING))=8 THEN "
                  f"CAST(STR_TO_DATE(CAST({name} AS STRING), '%Y%m%d') AS DATE) ELSE NULL END AS {name}"
                  if encoded_dates and name == day_column else name for name in context['columns']]
    source_sql = (f"SELECT {', '.join(projection)} FROM {table['catalog']}.{table['database']}.{table['name']} "
                  + "WHERE (" + " OR ".join(clauses) + ") AND " + expiry_test)
    date_quality = f", COUNT(*)-COUNT({day_column}) AS __ra_bad_dates" if encoded_dates else ""
    ctes = [f"__ra_source AS ({source_sql})", *ctes,
            f"__ra_answer AS ({tree.sql(dialect='doris')})",
            f"__ra_quality AS (SELECT COUNT(*) AS __ra_rows, COUNT({amount_column}) AS __ra_nonnull, "
            f"MIN({mark_column}) AS __ra_min, MAX({mark_column}) AS __ra_max{date_quality} FROM __ra_source)"]
    casts = []
    for column in plan.columns:
        value = f"__ra_answer.{column.name}"
        if column.kind == "decimal":
            value = f"CAST({value} AS DECIMAL(38,7))"
        casts.append(f"CAST({value} AS STRING) AS {column.name}")
    final = ("WITH " + ", ".join(ctes) + " SELECT "
             + ", ".join(f"a.{name} AS {wire}" for name, wire in zip(names, wire_names, strict=True))
             + f", CASE WHEN {expiry_test} THEN 0 ELSE 1 END AS __ra_expired"
             + ", a.__ra_present, q.__ra_rows, q.__ra_nonnull, CAST(q.__ra_min AS STRING) AS __ra_min, "
             "CAST(q.__ra_max AS STRING) AS __ra_max" + (", q.__ra_bad_dates" if encoded_dates else "")
             + " FROM __ra_quality q LEFT JOIN (SELECT "
             + ", ".join(casts) + ", 1 AS __ra_present FROM __ra_answer LIMIT 501) a ON 1=1"
             + (" ORDER BY " + ", ".join(ordering) if ordering else "") + " LIMIT 501")
    return {"sql": policy.validate(final), "generated_sql": plan.sql, "context_version": version,
            "periods": periods, "expected_source_rows": len(days)*load["rows_per_day"] if load["mode"] == "snapshot" else None,
            "synthetic": context["synthetic"], "columns": [c.model_dump() for c in plan.columns],
            "wire_columns": wire_names,
            "date_encoding": context.get("date_encoding", "date"),
            "load_contract": load,
            "executor_limits": {"source_expires_at_utc": expires, "database_timeout_seconds": DATABASE_TIMEOUT_SECONDS,
                "mcp_attempt_timeout_seconds": MCP_ATTEMPT_TIMEOUT_SECONDS, "mcp_max_attempts": MCP_MAX_ATTEMPTS}}


async def execute_analysis(prepared, *, gateway_url, server_id, api_key, timeout_seconds=40,ca_bundle=None):
    raw = await call_query(prepared["sql"], max_rows=501, gateway_url=gateway_url,
                           server_id=server_id, api_key=api_key, timeout_seconds=timeout_seconds,ca_bundle=ca_bundle)
    fixture = prepared["load_contract"]
    columns = prepared["columns"]
    names = [c["name"] for c in columns]
    wire_names = prepared["wire_columns"]
    metadata = {"__ra_rows", "__ra_nonnull", "__ra_min", "__ra_max", "__ra_present", "__ra_expired"}
    if prepared.get("date_encoding") == "yyyymmdd":
        metadata.add("__ra_bad_dates")
    try:
        if not raw or len(raw) > 500:
            raise ValueError("Analysis exceeded its row budget")
        evidence = {k: raw[0][k] for k in metadata if k != "__ra_present"}
        if "__ra_bad_dates" in evidence:
            if type(evidence["__ra_bad_dates"]) is not int or evidence["__ra_bad_dates"] < 0:
                raise ValueError("Invalid date quality evidence")
            if evidence["__ra_bad_dates"]:
                raise ReportFailure("invalid_reporting_date", uncertain=False)
        if type(evidence["__ra_expired"]) is not int or evidence["__ra_expired"] not in (0, 1):
            raise ValueError("Invalid deadline evidence")
        if evidence["__ra_expired"]:
            raise ReportFailure("query_expired", uncertain=True)
        if type(evidence["__ra_rows"]) is not int or type(evidence["__ra_nonnull"]) is not int:
            raise ValueError("Invalid load evidence")
        if not 0 <= evidence["__ra_nonnull"] <= evidence["__ra_rows"] <= 2**63-1:
            raise ValueError("Invalid load counts")
        rows = []
        for row in raw:
            if set(row) != set(wire_names) | metadata or any(row[k] != evidence[k] for k in evidence):
                raise ValueError("Inconsistent result schema/load evidence")
            if row["__ra_present"] is None:
                if len(raw) != 1 or any(row[name] is not None for name in wire_names):
                    raise ValueError("Invalid empty result")
                continue
            if row["__ra_present"] != 1:
                raise ValueError("Invalid result marker")
            values = []
            for col, wire in zip(columns, wire_names, strict=True):
                value = row[wire]
                if value is not None:
                    if not isinstance(value, str) or len(value) > 2000:
                        raise ValueError("Expected bounded text transport")
                    if col["kind"] == "decimal" and not re.fullmatch(r"-?[0-9]{1,31}(?:\.[0-9]{1,7})?", value):
                        raise ValueError("Exact decimal text required")
                    if col["kind"] == "integer":
                        if not re.fullmatch(r"-?[0-9]{1,19}", value) or not -(2**63) <= int(value) < 2**63:
                            raise ValueError("Bounded integer required")
                        value = int(value)
                    if col["kind"] == "date" and date.fromisoformat(value).isoformat() != value:
                        raise ValueError("Canonical date required")
                values.append(value)
            rows.append(values)
        expected_mark = datetime.fromisoformat(fixture["watermark"]) if fixture["mode"] == "snapshot" else None
        marks = [datetime.fromisoformat(evidence[k]) if evidence[k] is not None else None for k in ("__ra_min", "__ra_max")]
        in_fixture = fixture["mode"] == "snapshot" and all(fixture["start"] <= p["start"] and p["end_exclusive"] <=
                         (date.fromisoformat(fixture["complete_through"])+timedelta(days=1)).isoformat() for p in prepared["periods"])
        complete = (in_fixture and marks == [expected_mark, expected_mark]
            and evidence["__ra_rows"] == prepared["expected_source_rows"] == evidence["__ra_nonnull"])
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ReportFailure("invalid_analysis_result", uncertain=True) from None
    periods = prepared["periods"]
    period_label = "; ".join(f"{p['start']} through {(date.fromisoformat(p['end_exclusive'])-timedelta(days=1)).isoformat()}" for p in periods)
    return {"columns": names, "column_types": [c["kind"] for c in columns],
        "column_labels": [c["label"] for c in columns], "column_units": [c["unit"] for c in columns],
        "rows": rows, "complete": complete, "context_version": prepared["context_version"],
        "watermark": marks[1].isoformat() if marks[0] == marks[1] and marks[1] else None,
        "currency": "KES", "period": period_label, "synthetic": prepared["synthetic"],
        "quality": {"observed_rows": evidence["__ra_rows"], "expected_rows": prepared["expected_source_rows"],
                    "missing_values": evidence["__ra_rows"] - evidence["__ra_nonnull"],
                    "coherent_watermark": marks[0] is not None and marks[0] == marks[1]},
        "report_context": {"sql": prepared["generated_sql"], "periods": periods, "columns": columns},
        "execution_evidence": {**prepared, "load_evidence": evidence, "mcp_release": "0.6.1"}, "analysis": True}


class ReportFailure(RuntimeError):
    """Public code only. Uncertain execution must never cause an automatic rerun."""

    def __init__(self, code: str, *, uncertain: bool, retry_count: int | None = None):
        super().__init__(code)
        self.code, self.uncertain = code, uncertain
        self.retry_count = retry_count if type(retry_count) is int and 0 <= retry_count < MCP_MAX_ATTEMPTS else None


async def call_query(sql: str, *, max_rows: int, gateway_url: str, server_id: str,
                     api_key: str, timeout_seconds: int = 40,ca_bundle=None):
    """One bounded gateway call, without client retries. SQL must already be policy validated."""
    if not isinstance(sql, str) or type(max_rows) is not int or not 1 <= max_rows <= 1001:
        raise ValueError("Validated SQL and bounded row count required")
    url = urlsplit(gateway_url)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username
            or url.password or url.path not in ("", "/") or url.query or url.fragment
            or (url.scheme == "http" and url.hostname not in ("127.0.0.1", "localhost", "::1"))):
        raise ValueError("A trusted HTTPS gateway or development loopback URL is required")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("Invalid gateway port")
    if (not isinstance(server_id, str) or not server_id or len(server_id) > 200 or not server_id.isascii()
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-." for c in server_id)
            or not isinstance(api_key, str) or len(api_key) < 20 or any(c.isspace() for c in api_key)
            or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120):
        raise ValueError("Configured gateway identity and bounded timeout required")
    if timeout_seconds < QUERY_TIMEOUT_SECONDS:
        raise ReportFailure("query_budget_too_short", uncertain=False)
    body = {"server_id": server_id, "name": "exec_query", "arguments": {
        "sql": sql, "max_rows": max_rows, "timeout": MCP_ATTEMPT_TIMEOUT_SECONDS}}
    try:
        import ssl
        verify = ssl.create_default_context(cafile=str(ca_bundle)) if ca_bundle is not None else True
        async with asyncio.timeout(timeout_seconds), httpx.AsyncClient(verify=verify,
                timeout=httpx.Timeout(timeout_seconds, connect=3, write=3, pool=3),
                follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST", gateway_url.rstrip("/") + "/mcp-rest/tools/call",
                    headers={"Authorization": "Bearer " + api_key, "Accept-Encoding": "identity",**trace_headers()},
                    json=body) as response:
                if response.status_code != 200:
                    raise ReportFailure("gateway_rejected" if response.status_code in (401, 403)
                                        else "gateway_unavailable",
                                        uncertain=response.status_code not in (401, 403))
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ReportFailure("unexpected_result_encoding", uncertain=True)
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16_384):
                    data.extend(chunk)
                    if len(data) > 512_000:
                        raise ReportFailure("result_size_exceeded", uncertain=True)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise ReportFailure("gateway_unreachable", uncertain=False) from None
    except (TimeoutError, httpx.RequestError):
        raise ReportFailure("execution_uncertain", uncertain=True) from None

    def reject_constant(_value):
        raise ValueError("Non-finite JSON number")

    try:
        envelope = json.loads(data, parse_float=Decimal, parse_constant=reject_constant)
        if envelope.get("isError"):
            raise ReportFailure("mcp_execution_failed", uncertain=True)
        content = envelope["content"]
        if len(content) != 1 or content[0]["type"] != "text":
            raise ValueError("Unexpected MCP result contract")
        result = json.loads(content[0]["text"], parse_float=Decimal, parse_constant=reject_constant)
        if result.get("success") is not True:
            retry_count = (result.get("metadata") or {}).get("retry_count")
            # A later denial cannot establish what happened to an earlier attempt.
            known_rejection = (type(retry_count) is int and retry_count == 0
                               and result.get("error_type") in ("security_violation", "permission_denied"))
            raise ReportFailure("query_rejected" if known_rejection else "execution_uncertain",
                                uncertain=not known_rejection,
                                retry_count=retry_count)
        rows = result["data"]
        if (not isinstance(rows, list) or len(rows) > max_rows or type(result["row_count"]) is not int
                or result["row_count"] != len(rows) or any(not isinstance(r, dict) for r in rows)):
            raise ValueError("Result overflow or invalid row count")
    except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation):
        raise ReportFailure("invalid_result", uncertain=True) from None
    return rows
