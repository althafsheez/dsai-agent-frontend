"""Pre-execution DuckDB EXPLAIN compilation gate and semantic invariant checks."""

from __future__ import annotations

import re
import time
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

import duckdb
from pydantic import BaseModel, Field


_READ_ONLY_START = re.compile(r"^\s*(?:select|with)\b", re.IGNORECASE)
_MUTATING_KEYWORDS = re.compile(
    r"\b(?:insert|update|delete|drop|alter|attach|detach|copy|install|load|pragma|call|create|replace|truncate|merge|grant|revoke|vacuum)\b",
    re.IGNORECASE,
)
_WHERE_CLAUSE = re.compile(r"\bWHERE\b", re.IGNORECASE)
_NON_NEGATIVE_AMOUNT_COL_RE = re.compile(
    r"(?:^|_)(?:cost|price|fee|charge|revenue|spend|coverage|payment|balance|claim)(?:s|$|_)",
    re.IGNORECASE,
)


class VerificationResult(BaseModel):
    ok: bool
    stage: Literal["read_only_guard", "compile_explain", "execution", "semantic_invariant", "passed"]
    sql: str
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    execution_time_ms: float = 0.0
    error_type: Optional[str] = None
    error: Optional[str] = None
    diagnostic: Optional[str] = None


def validate_read_only_sql(sql: str) -> str:
    """Ensure SQL is a single read-only SELECT or WITH CTE query."""
    cleaned = str(sql or "").strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise ValueError("SQL query cannot be empty.")
    if ";" in cleaned:
        raise ValueError("Only a single SQL statement is allowed.")
    if not _READ_ONLY_START.match(cleaned) or _MUTATING_KEYWORDS.search(cleaned):
        raise ValueError("Only read-only SELECT or WITH queries are permitted.")
    return cleaned


def _serialize_value(val: Any) -> Any:
    if isinstance(val, Decimal):
        return float(val)
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if isinstance(val, (int, float, str, bool)) or val is None:
        return val
    return str(val)


def _explain_diagnostic(exc: Exception) -> str:
    msg = str(exc)
    if ('""' in msg) and ("Could not convert string" in msg or "invalid date field format" in msg or "Conversion Error" in msg):
        return (
            "DuckDB Conversion Error on empty string '': empty CSV cells are SQL NULL. "
            "Use `IS NULL` / `IS NOT NULL` instead of `= ''` or `!= ''` on DATE, TIMESTAMP, or numeric columns."
        )
    if "Binder Error" in msg:
        return (
            "DuckDB Binder Error: verify exact table names, double-quoted column casings, "
            "and inferred joins from the reflected schema slice."
        )
    if "strftime" in msg.lower():
        return "DuckDB STRFTIME takes `(timestamp_value, '%Y')` with the column first and format string second."
    return f"DuckDB compilation failed during EXPLAIN: {msg}"


def verify_and_execute_sql(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    *,
    max_rows: int = 200,
    enforce_where_nonempty: bool = True,
) -> VerificationResult:
    """
    Programmatic Verification Gate:
    1. Read-only SQL guard
    2. Pre-execution DuckDB EXPLAIN compilation check
    3. In-memory DuckDB execution
    4. Semantic invariant checks (WHERE non-empty result + non-negative financial values)
    """
    started = time.perf_counter()

    # 1. Read-only guard
    try:
        clean_sql = validate_read_only_sql(sql)
    except ValueError as exc:
        return VerificationResult(
            ok=False,
            stage="read_only_guard",
            sql=str(sql or ""),
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error_type="ReadOnlyViolation",
            error=str(exc),
            diagnostic="Submit a single read-only SELECT or WITH query.",
        )

    # 2. Compilation Check: EXPLAIN <sql>
    try:
        conn.execute(f"EXPLAIN {clean_sql}")
    except duckdb.Error as exc:
        return VerificationResult(
            ok=False,
            stage="compile_explain",
            sql=clean_sql,
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error_type=type(exc).__name__,
            error=str(exc),
            diagnostic=_explain_diagnostic(exc),
        )

    # 3. Execution Check
    try:
        cursor = conn.execute(clean_sql)
        description = cursor.description or ()
        columns = [desc[0] for desc in description]
        fetched = cursor.fetchmany(max_rows)
        rows = [
            {col: _serialize_value(val) for col, val in zip(columns, row)}
            for row in fetched
        ]
    except duckdb.Error as exc:
        return VerificationResult(
            ok=False,
            stage="execution",
            sql=clean_sql,
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error_type=type(exc).__name__,
            error=str(exc),
            diagnostic=_explain_diagnostic(exc),
        )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)

    # 4a. Semantic Invariant: WHERE clause should not silently return 0 rows (case-sensitivity trap).
    if enforce_where_nonempty and _WHERE_CLAUSE.search(clean_sql) and len(rows) == 0:
        return VerificationResult(
            ok=False,
            stage="semantic_invariant",
            sql=clean_sql,
            columns=columns,
            rows=rows,
            row_count=0,
            execution_time_ms=elapsed_ms,
            error_type="EmptyWhereResultError",
            error="Query containing a WHERE clause returned 0 rows.",
            diagnostic=(
                "Zero rows matched the WHERE filter. Check literal string casing against the "
                "reflected categorical values in the schema slice, use case-insensitive ILIKE "
                "for partial text filters, or query COUNT(*) if verifying zero matching rows."
            ),
        )

    # 4b. Semantic Invariant: Financial/amount columns must not return negative values unexpectedly.
    for row in rows:
        for col, val in row.items():
            if _NON_NEGATIVE_AMOUNT_COL_RE.search(col) and isinstance(val, (int, float)) and not isinstance(val, bool):
                if val < 0:
                    return VerificationResult(
                        ok=False,
                        stage="semantic_invariant",
                        sql=clean_sql,
                        columns=columns,
                        rows=rows,
                        row_count=len(rows),
                        execution_time_ms=elapsed_ms,
                        error_type="NegativeFinancialValueError",
                        error=f"Financial column '{col}' returned a negative value ({val}).",
                        diagnostic=f"Financial column '{col}' cannot be negative; check arithmetic sign or filter logic.",
                    )

    return VerificationResult(
        ok=True,
        stage="passed",
        sql=clean_sql,
        columns=columns,
        rows=rows,
        row_count=len(rows),
        execution_time_ms=elapsed_ms,
    )
