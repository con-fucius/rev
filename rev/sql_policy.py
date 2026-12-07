"""Conservative Doris read-query validator. The database remains the final boundary."""

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, ParseError
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.optimizer.qualify import qualify
from sqlglot.errors import OptimizeError


class QueryRejected(ValueError):
    """A query is outside the supported read-only subset."""


@dataclass(frozen=True)
class QueryPolicy:
    catalog: str
    database: str
    table: str
    columns: dict | None = None

    def __post_init__(self) -> None:
        for part in (self.catalog, self.database, self.table):
            if not isinstance(part, str) or not part or not part.replace("_", "a").isalnum() or not part.isascii():
                raise ValueError("A simple fully qualified table name is required")

    def validate(self, sql: str) -> str:
        if (not isinstance(sql, str) or not sql.strip() or len(sql) > 20000
                or any(marker in sql for marker in ("--", "/*", "*/", "#"))):
            raise QueryRejected("Invalid SQL")
        try:
            statements = sqlglot.parse(sql, read="doris", error_level=ErrorLevel.RAISE)
        except (ParseError, ValueError) as exc:
            raise QueryRejected("SQL could not be parsed") from exc
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            raise QueryRejected("Only a single SELECT is allowed")
        tree = statements[0]
        forbidden = (exp.Command, exp.DML, exp.DDL, exp.Into, exp.Lock, exp.TableSample, exp.Union,
                     exp.Intersect, exp.Except, exp.Lateral, exp.Unnest, exp.Parameter, exp.Placeholder)
        if any(isinstance(node, forbidden) for node in tree.walk()):
            raise QueryRejected("Unsupported SQL construct")
        allowed_functions = {"SUM", "COUNT", "AVG", "MIN", "MAX", "COALESCE", "NULLIF", "ROUND",
                             "CAST", "ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD", "ABS",
                             "AND", "OR", "NOT", "CASE", "IF", "DATE_TRUNC", "TIMESTAMP_TRUNC",
                             "DATE_FORMAT", "TIME_TO_STR", "STR_TO_DATE", "STR_TO_TIME", "LENGTH", "YEAR", "MONTH", "DAY", "EXTRACT",
                             "DATE_ADD", "DATE_SUB", "DATEDIFF", "DATE_DIFF", "TIMESTAMP_DIFF", "UNIX_TIMESTAMP", "NOW"}
        for node in tree.walk():
            if isinstance(node, exp.Cast) and node.to.this in (exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE):
                raise QueryRejected("Approximate numeric casts are not permitted for revenue analysis")
            if isinstance(node, exp.Func):
                function = node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name().upper()
                if function not in allowed_functions or isinstance(node.parent, exp.Dot):
                    raise QueryRejected("Function is not approved")
            if isinstance(node, exp.Star) and not isinstance(node.parent, exp.Count):
                raise QueryRejected("Wildcard projection is not allowed")
        scopes = traverse_scope(tree)
        if not scopes:
            raise QueryRejected("Query scope could not be resolved")
        physical_count = 0
        expected = (self.catalog.casefold(), self.database.casefold(), self.table.casefold())
        for scope in scopes:
            for source in scope.sources.values():
                if isinstance(source, Scope):
                    continue
                if not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier):
                    raise QueryRejected("Unsupported table source")
                actual = (source.catalog.casefold(), source.db.casefold(), source.name.casefold())
                if actual != expected:
                    raise QueryRejected("Table is outside the approved scope")
                physical_count += 1
        if not physical_count:
            raise QueryRejected("Approved table is required")
        if self.columns:
            try:
                tree = qualify(tree, dialect="doris", schema={self.catalog: {self.database: {
                    self.table: self.columns}}}, infer_schema=False, quote_identifiers=False, identify=False)
            except (OptimizeError, ValueError) as exc:
                raise QueryRejected("Column references could not be resolved against the approved schema") from exc
        return tree.sql(dialect="doris")
