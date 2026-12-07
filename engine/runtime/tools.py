"""Typed EngineContext and native duckdb_sql / python_stats tools for Pydantic AI."""

from __future__ import annotations

import contextlib
import io
import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
import scipy
import scipy.stats as stats
from pydantic import BaseModel, Field
from pydantic_ai import RunContext

from .verification import (
    _explain_diagnostic,
    validate_read_only_sql,
    verify_and_execute_sql,
)


@dataclass
class EngineContext:
    duckdb_conn: duckdb.DuckDBPyConnection
    active_tables: List[str]
    schema_slice: str
    verified_joins: Dict[str, str]
    kpi_rules: Dict[str, str]


class SqlExecutionRequest(BaseModel):
    sql: str = Field(..., description="Read-only DuckDB SELECT or WITH query")


class SqlExecutionResult(BaseModel):
    ok: bool
    stage: str
    sql: str
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    execution_time_ms: float = 0.0
    error: Optional[str] = None
    diagnostic: Optional[str] = None


class PythonStatsRequest(BaseModel):
    sql: str = Field(..., description="Read-only DuckDB SELECT query to extract input DataFrame `df`")
    code: str = Field(
        ...,
        description="Python snippet using `df`, `pd`, `np`, and `scipy.stats as stats`. Assign `result` or `print()`.",
    )


class PythonStatsResult(BaseModel):
    ok: bool
    sql: str
    stdout: str = ""
    result: Any = None
    row_count: int = 0
    execution_time_ms: float = 0.0
    error: Optional[str] = None
    diagnostic: Optional[str] = None


class WelchTTestPayload(BaseModel):
    group1_label: str
    group2_label: str
    n1: int
    n2: int
    group1_mean: float
    group2_mean: float
    group1_std: float
    group2_std: float
    df: float
    t_statistic: float
    p_value: float
    significant_at_alpha_0_05: bool


class ChiSquarePayload(BaseModel):
    chi2_statistic: float
    p_value: float
    degrees_of_freedom: int
    n_observations: int
    dropped_missing: int
    contingency_shape: Tuple[int, int]
    significant_at_alpha_0_05: bool


class IqrOutliersPayload(BaseModel):
    n_observations: int
    q1: float
    median: float
    q3: float
    iqr: float
    lower_fence: float
    upper_fence: float
    outlier_count: int


def _to_json_safe(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _to_json_safe(value.model_dump())
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(v) for v in value]
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        f = float(value)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if value is None or isinstance(value, str):
        return value
    return str(value)


def execute_sql(conn: duckdb.DuckDBPyConnection, sql: str, *, max_rows: int = 200) -> SqlExecutionResult:
    """Validate via DuckDB EXPLAIN, execute in-process, and enforce semantic invariants."""
    ver = verify_and_execute_sql(conn, sql, max_rows=max_rows)
    return SqlExecutionResult(
        ok=ver.ok,
        stage=ver.stage,
        sql=ver.sql,
        columns=ver.columns,
        rows=ver.rows,
        row_count=ver.row_count,
        execution_time_ms=ver.execution_time_ms,
        error=ver.error,
        diagnostic=ver.diagnostic,
    )


def _welch_ttest_helper(
    group1: Any,
    group2: Any,
    group1_name: str = "group1",
    group2_name: str = "group2",
) -> Dict[str, Any]:
    """Run Welch's two-sample t-test returning N1, N2, means, stds, df, t_statistic, and p_value."""
    arr1 = pd.Series(group1).dropna().astype(float).to_numpy()
    arr2 = pd.Series(group2).dropna().astype(float).to_numpy()
    n1, n2 = int(len(arr1)), int(len(arr2))
    if n1 < 2 or n2 < 2:
        raise ValueError(f"Welch's t-test requires >= 2 observations per group (got n1={n1}, n2={n2}).")
    m1 = float(np.mean(arr1))
    m2 = float(np.mean(arr2))
    s1 = float(np.std(arr1, ddof=1))
    s2 = float(np.std(arr2, ddof=1))
    v1 = s1 * s1
    v2 = s2 * s2
    t_stat, p_val = stats.ttest_ind(arr1, arr2, equal_var=False)
    num = (v1 / n1 + v2 / n2) ** 2
    den = ((v1 / n1) ** 2) / (n1 - 1) + ((v2 / n2) ** 2) / (n2 - 1)
    df_val = float(num / den) if den > 0 else float(n1 + n2 - 2)
    payload = WelchTTestPayload(
        group1_label=str(group1_name),
        group2_label=str(group2_name),
        n1=n1,
        n2=n2,
        group1_mean=round(m1, 4),
        group2_mean=round(m2, 4),
        group1_std=round(s1, 4),
        group2_std=round(s2, 4),
        df=round(df_val, 4),
        t_statistic=round(float(t_stat), 4),
        p_value=float(p_val),
        significant_at_alpha_0_05=bool(float(p_val) < 0.05),
    ).model_dump()
    if group1_name and group1_name != "group1":
        payload[f"{group1_name}_mean"] = payload["group1_mean"]
    if group2_name and group2_name != "group2":
        payload[f"{group2_name}_mean"] = payload["group2_mean"]
    return payload


def _chi2_independence_helper(series1: Any, series2: Any) -> Dict[str, Any]:
    """Drop NaN, NULL, and blank string pairs before computing contingency table and Chi-Square test."""
    frame = pd.DataFrame({"col1": pd.Series(series1), "col2": pd.Series(series2)})
    total_rows = len(frame)
    for col in ("col1", "col2"):
        frame[col] = frame[col].apply(
            lambda v: np.nan if (pd.isna(v) or (isinstance(v, str) and not v.strip())) else v
        )
    cleaned = frame.dropna()
    table = pd.crosstab(cleaned["col1"], cleaned["col2"])
    chi2_stat, p_val, dof, _ = stats.chi2_contingency(table)
    return ChiSquarePayload(
        chi2_statistic=round(float(chi2_stat), 4),
        p_value=float(p_val),
        degrees_of_freedom=int(dof),
        n_observations=int(len(cleaned)),
        dropped_missing=int(total_rows - len(cleaned)),
        contingency_shape=(int(table.shape[0]), int(table.shape[1])),
        significant_at_alpha_0_05=bool(float(p_val) < 0.05),
    ).model_dump()


def _iqr_outliers_helper(series: Any) -> Dict[str, Any]:
    """Compute quartiles, median, IQR, 1.5*IQR fences, and outlier record count."""
    s = pd.Series(series).dropna().astype(float)
    q1 = float(s.quantile(0.25))
    median = float(s.quantile(0.50))
    q3 = float(s.quantile(0.75))
    iqr = q3 - q1
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    outlier_count = int(((s < lower) | (s > upper)).sum())
    return IqrOutliersPayload(
        n_observations=int(len(s)),
        q1=round(q1, 4),
        median=round(median, 4),
        q3=round(q3, 4),
        iqr=round(iqr, 4),
        lower_fence=round(lower, 4),
        upper_fence=round(upper, 4),
        outlier_count=outlier_count,
    ).model_dump()


def execute_python_stats(conn: duckdb.DuckDBPyConnection, sql: str, code: str) -> PythonStatsResult:
    """
    Validate SQL via DuckDB EXPLAIN, zero-copy materialize `df = conn.execute(sql).df()`,
    and run statistical analysis in an in-process pre-warmed scipy/numpy/pandas namespace.
    """
    started = time.perf_counter()
    try:
        clean_sql = validate_read_only_sql(sql)
    except ValueError as exc:
        return PythonStatsResult(
            ok=False,
            sql=str(sql or ""),
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error=str(exc),
            diagnostic="Submit a single read-only SELECT or WITH query to load `df`.",
        )

    try:
        conn.execute(f"EXPLAIN {clean_sql}")
        df = conn.execute(clean_sql).df()
    except duckdb.Error as exc:
        return PythonStatsResult(
            ok=False,
            sql=clean_sql,
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error=str(exc),
            diagnostic=_explain_diagnostic(exc),
        )

    if re.search(r"\bWHERE\b", clean_sql, re.IGNORECASE) and len(df) == 0:
        return PythonStatsResult(
            ok=False,
            sql=clean_sql,
            row_count=0,
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error="SQL WHERE clause returned 0 rows for statistical test.",
            diagnostic="Check literal string casing against reflected sample values or use ILIKE before running stats.",
        )

    namespace: Dict[str, Any] = {
        "__builtins__": __builtins__,
        "pd": pd,
        "np": np,
        "scipy": scipy,
        "stats": stats,
        "math": math,
        "json": json,
        "df": df,
        "welch_ttest": _welch_ttest_helper,
        "chi2_independence": _chi2_independence_helper,
        "iqr_outliers": _iqr_outliers_helper,
        "result": None,
    }
    stdout_buf = io.StringIO()
    try:
        compiled = compile(code, "<python_stats>", "exec")
        with contextlib.redirect_stdout(stdout_buf):
            exec(compiled, namespace)
    except Exception as exc:
        return PythonStatsResult(
            ok=False,
            sql=clean_sql,
            stdout=stdout_buf.getvalue(),
            row_count=len(df),
            execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
            error=f"{type(exc).__name__}: {exc}",
            diagnostic=f"Available DataFrame columns in `df`: {list(df.columns)}",
        )

    return PythonStatsResult(
        ok=True,
        sql=clean_sql,
        stdout=stdout_buf.getvalue().strip(),
        result=_to_json_safe(namespace.get("result")),
        row_count=len(df),
        execution_time_ms=round((time.perf_counter() - started) * 1000, 3),
    )


def duckdb_sql(ctx: RunContext[EngineContext], sql: str) -> SqlExecutionResult:
    """
    Execute an analytical read-only SQL query in in-process DuckDB with EXPLAIN compilation
    and semantic invariant verification. Use for all aggregations, joins, counts, and date math.
    """
    return execute_sql(ctx.deps.duckdb_conn, sql)


def python_stats(ctx: RunContext[EngineContext], sql: str, code: str) -> PythonStatsResult:
    """
    Execute inferential statistical tests (scipy.stats.ttest_ind, pearsonr, f_oneway, chi2_contingency,
    skew, kurtosis, quantiles/IQR). Provide a DuckDB SELECT `sql` query to materialize `df` zero-copy,
    and `code` that sets `result` (dict) or prints output.
    Pre-loaded helpers (returning structured Pydantic payloads):
    - `welch_ttest(g1, g2, 'label1', 'label2')` -> dict with `n1`, `n2`, `group1_mean`, `group2_mean`, `group1_std`, `group2_std`, `df`, `t_statistic`, `p_value`, `significant_at_alpha_0_05`.
    - `chi2_independence(s1, s2)` -> automatically drops NaN/NULL/blank strings before crosstab; returns `chi2_statistic`, `p_value`, `degrees_of_freedom`, `n_observations`, `dropped_missing`.
    - `iqr_outliers(series)` -> returns `n_observations`, `q1`, `median`, `q3`, `iqr`, `lower_fence`, `upper_fence`, `outlier_count`.
    """
    return execute_python_stats(ctx.deps.duckdb_conn, sql, code)
