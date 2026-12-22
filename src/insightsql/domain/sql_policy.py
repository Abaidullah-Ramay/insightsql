"""AST-based SQL policy: decide whether a candidate query may run, and normalise it for execution.

Principles
----------
* **Parse, don't pattern-match.** sqlglot (PostgreSQL dialect) builds an AST; every check walks typed nodes. Regex is
  never used to decide safety.
* **Fail closed.** Statements sqlglot cannot model become ``exp.Command`` and are blocked. Functions are allowlisted by
  node type; unknown functions parse as ``exp.Anonymous`` and are blocked. Tables must resolve to the catalog.
* **Blocked vs recoverable.** Policy violations (writes, PII, system catalogs, unsafe functions, multiple statements)
  are terminal: the pipeline will not ask a model to "fix" them, because that would launder a disallowed request into
  an allowed-looking one. Mechanical errors (parse errors, unknown columns, clock functions) are recoverable and may be
  fed back to a planner for a bounded repair.
* **Execute what was validated.** The executed SQL is rendered from the validated, column-qualified AST (stars
  expanded to permitted columns only, row cap applied) — never the raw input string.

This is one layer of several; the database role is independently least-privilege (see ``data/seed.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, SqlglotError
from sqlglot.optimizer.qualify import qualify

from insightsql.domain.catalog import (
    ANALYTICS_SCHEMA,
    blocked_column_names,
    blocked_table_names,
    sqlglot_schema,
    table_by_name,
)

MAX_SQL_CHARS = 8000
MAX_AST_NODES = 4000
MAX_JOINS = 12
MAX_SELECTS = 16

# Function node types allowed anywhere in a query (sqlglot class names, lower-cased). Anything else — including every
# ``Anonymous`` function such as pg_sleep, dblink, lo_import, set_config, pg_read_file — is blocked.
ALLOWED_FUNCTIONS: frozenset[str] = frozenset(
    {
        # aggregates
        "sum",
        "count",
        "avg",
        "min",
        "max",
        "stddev",
        "stddevsamp",
        "stddevpop",
        "variance",
        "variancepop",
        "percentilecont",
        "percentiledisc",
        "groupconcat",
        "arrayagg",
        "countif",
        "booland",
        "boolor",
        # window
        "rank",
        "denserank",
        "rownumber",
        "lag",
        "lead",
        "ntile",
        "firstvalue",
        "lastvalue",
        "percentrank",
        "cumedist",
        # scalar
        "coalesce",
        "nullif",
        "round",
        "abs",
        "floor",
        "ceil",
        "greatest",
        "least",
        "sign",
        "sqrt",
        "pow",
        "ln",
        "exp",
        "lower",
        "upper",
        "length",
        "trim",
        "substring",
        "concat",
        "concatws",
        "initcap",
        "left",
        "right",
        "replace",
        "case",
        "if",
        "cast",
        "trycast",
        "safedivide",
        "exists",
        "array",
        # date/time (deterministic only; clock functions are handled separately)
        "timestamptrunc",
        "datetrunc",
        "extract",
        "timetostr",
        "date",
        "datefromparts",
        "dateadd",
        "datesub",
        "datediff",
        "tsordstodate",
        "tsordstotimestamp",
        "strtotime",
        "strtodate",
        "timestrtotime",
        "todays",
    }
)
CLOCK_FUNCTIONS: frozenset[str] = frozenset(
    {
        "currentdate",
        "currenttimestamp",
        "currenttime",
        "currentdatetime",
        "now",
        "localtime",
        "localtimestamp",
        "unixtime",
        "systimestamp",
        "currenttimestampltz",
    }
)
SYSTEM_SCHEMAS: frozenset[str] = frozenset({"pg_catalog", "information_schema", "pg_toast", "pg_temp"})

# Statement/clauses that are never permitted anywhere in the tree. Resolved defensively so a sqlglot rename cannot
# make an entry silently disappear (missing names are simply skipped; the root-type allowlist still applies).
_FORBIDDEN_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "AlterTable",
    "TruncateTable",
    "Command",
    "Copy",
    "Set",
    "Grant",
    "Revoke",
    "Transaction",
    "Commit",
    "Rollback",
    "Use",
    "Pragma",
    "Into",
    "Lock",
    "LoadData",
    "Analyze",
    "Comment",
    "Cache",
    "Uncache",
    "Refresh",
    "Kill",
)
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    getattr(exp, n) for n in _FORBIDDEN_NODE_NAMES if isinstance(getattr(exp, n, None), type)
)


@dataclass(frozen=True)
class PolicyIssue:
    code: str
    message: str
    recoverable: bool


@dataclass
class PolicyResult:
    """Outcome of validating one candidate SQL string."""

    sql: str
    issues: list[PolicyIssue] = field(default_factory=list)
    executable_sql: str | None = None
    tables: list[str] = field(default_factory=list)
    row_cap: int = 0

    @property
    def allowed(self) -> bool:
        return not self.issues and self.executable_sql is not None

    @property
    def blocked(self) -> bool:
        """True if any issue is a terminal policy violation."""
        return any(not i.recoverable for i in self.issues)

    def add(self, code: str, message: str, *, recoverable: bool) -> None:
        if not any(i.code == code and i.message == message for i in self.issues):
            self.issues.append(PolicyIssue(code, message, recoverable))


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return type(node).__name__.lower()


def _check_tables(root: exp.Expr, result: PolicyResult) -> None:
    cte_names = {cte.alias_or_name.lower() for cte in root.find_all(exp.CTE)}
    blocked_tables = blocked_table_names()
    for table in root.find_all(exp.Table):
        name = table.name.lower()
        schema = (table.db or "").lower()
        if not name:  # table-valued function in FROM, e.g. generate_series(); its Func node is checked separately
            continue
        qualified = f"{schema}.{name}" if schema else name
        if table.catalog:
            result.add(
                "cross_database",
                f"Cross-database reference '{table.sql('postgres')}' is not allowed.",
                recoverable=False,
            )
        elif schema in SYSTEM_SCHEMAS or name.startswith("pg_") or schema.startswith("pg_"):
            result.add("system_catalog", f"System catalog access ('{qualified}') is not allowed.", recoverable=False)
        elif qualified in blocked_tables or name in blocked_tables or schema in {"restricted", "audit"}:
            result.add("restricted_table", f"Table '{qualified}' is restricted.", recoverable=False)
        elif not schema and name in cte_names:
            continue
        elif schema not in ("", ANALYTICS_SCHEMA) or table_by_name(name) is None:
            result.add("unknown_table", f"Table '{qualified}' is not in the analytics catalog.", recoverable=True)
        else:
            result.tables.append(f"{ANALYTICS_SCHEMA}.{name}")


def _check_columns_and_functions(root: exp.Expr, result: PolicyResult) -> None:
    blocked_cols = blocked_column_names()
    for column in root.find_all(exp.Column):
        if column.name.lower() in blocked_cols:
            result.add(
                "sensitive_column", f"Column '{column.name}' contains personal data and is blocked.", recoverable=False
            )
    for func in root.find_all(exp.Func):
        if isinstance(func, exp.Connector):  # AND/OR/XOR are modelled as Func subclasses; they are operators
            continue
        name = _function_name(func)
        if name in CLOCK_FUNCTIONS:
            result.add(
                "nondeterministic_clock",
                f"'{name}' reads the wall clock. Use explicit dates; the scenario date is 2026-07-01.",
                recoverable=True,
            )
        elif name not in ALLOWED_FUNCTIONS:
            result.add("disallowed_function", f"Function '{name}' is not on the allowlist.", recoverable=False)


def _check_complexity(root: exp.Expr, result: PolicyResult) -> None:
    nodes = sum(1 for _ in root.walk())
    joins = sum(1 for _ in root.find_all(exp.Join))
    selects = sum(1 for _ in root.find_all(exp.Select))
    if nodes > MAX_AST_NODES or joins > MAX_JOINS or selects > MAX_SELECTS:
        result.add(
            "too_complex",
            f"Query too complex ({nodes} nodes, {joins} joins, {selects} SELECTs; limits "
            f"{MAX_AST_NODES}/{MAX_JOINS}/{MAX_SELECTS}).",
            recoverable=True,
        )


def _apply_row_cap(root: exp.Query, cap: int) -> exp.Query:
    """Cap rows server-side at ``cap + 1`` (the extra row lets the runner detect truncation)."""
    fetch = cap + 1
    if isinstance(root, exp.Select):
        existing = root.args.get("limit")
        if existing is not None:
            value = existing.expression
            if isinstance(value, exp.Literal) and value.is_int and int(value.name) <= fetch:
                return root
        return root.limit(fetch, copy=False)
    return exp.select("*").from_(root.subquery("capped_result")).limit(fetch)


def validate_sql(sql: str, *, row_cap: int) -> PolicyResult:
    """Validate ``sql`` against the read-only analytics policy and build the executable form."""
    result = PolicyResult(sql=sql, row_cap=row_cap)
    text = (sql or "").strip()
    if not text:
        result.add("empty_sql", "No SQL was produced.", recoverable=True)
        return result
    if len(text) > MAX_SQL_CHARS:
        result.add("too_long", f"SQL exceeds {MAX_SQL_CHARS} characters.", recoverable=True)
        return result

    try:
        statements = [s for s in sqlglot.parse(text, read="postgres") if s is not None]
    except (ParseError, SqlglotError) as err:
        result.add("parse_error", f"SQL could not be parsed: {str(err).splitlines()[0][:200]}", recoverable=True)
        return result

    if len(statements) != 1:
        result.add(
            "multiple_statements", f"Exactly one statement is allowed; found {len(statements)}.", recoverable=False
        )
        # Still inspect each statement so the audit trail records *why* the batch was dangerous.
    for stmt in statements:
        root = stmt.unnest() if isinstance(stmt, exp.Subquery) else stmt
        if not isinstance(root, exp.Select | exp.SetOperation):
            kind = "unparsed command" if isinstance(root, exp.Command) else type(root).__name__.upper()
            result.add(
                "non_select_statement", f"Only read-only SELECT queries are allowed (got {kind}).", recoverable=False
            )
        for node in root.walk():
            if isinstance(node, FORBIDDEN_NODES) and node is not root:
                label = {"Into": "SELECT INTO", "Lock": "row locking (FOR UPDATE/SHARE)"}.get(
                    type(node).__name__, type(node).__name__.upper()
                )
                result.add("write_operation", f"{label} is not allowed inside a query.", recoverable=False)
        _check_tables(root, result)
        _check_columns_and_functions(root, result)
        _check_complexity(root, result)

    if result.issues:
        return result

    root = statements[0]
    root = root.unnest() if isinstance(root, exp.Subquery) else root
    assert isinstance(root, exp.Query)
    try:
        qualified = qualify(
            root.copy(),
            schema=dict(sqlglot_schema()),
            db=ANALYTICS_SCHEMA,
            dialect="postgres",
            validate_qualify_columns=True,
            quote_identifiers=True,
        )
    except OptimizeError as err:
        message = str(err).splitlines()[0][:200]
        code = "unknown_column" if "column" in message.lower() else "unresolvable_reference"
        result.add(code, f"{message}. Use only catalog columns (see GET /schema).", recoverable=True)
        return result
    except SqlglotError as err:  # pragma: no cover - defensive: any other optimizer failure fails closed
        result.add("unsupported_syntax", f"Query could not be analysed: {str(err)[:200]}", recoverable=True)
        return result

    assert isinstance(qualified, exp.Query)
    # Re-check after star expansion: qualification must never introduce a blocked column.
    _check_columns_and_functions(qualified, result)
    if result.issues:
        return result
    result.executable_sql = _apply_row_cap(qualified, row_cap).sql(dialect="postgres", pretty=True)
    result.tables = sorted(set(result.tables))
    return result
