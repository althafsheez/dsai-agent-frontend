"""Pydantic AI analytical runner utilizing RunContext[EngineContext] and dynamic schema slicing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import duckdb
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import FallbackExceptionGroup, ModelAPIError
from pydantic_ai.messages import ToolCallPart, ToolReturnPart
from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.usage import UsageLimits

from engine.context.slicer import slice_context
from .tools import EngineContext, duckdb_sql, python_stats

logger = logging.getLogger(__name__)


class AnalyticalResponse(BaseModel):
    summary: str = Field(..., description="Concise answer with exact computed values and expanded human-readable labels.")
    metrics: Dict[str, Any] = Field(default_factory=dict, description="All scalar KPIs, counts, totals, test statistics, and p-values.")
    records: List[Dict[str, Any]] = Field(default_factory=list, description="All projected rows, grouped breakdowns, or ranked records.")


_BASE_INSTRUCTIONS = (
    "You are an ultra-fast, high-precision, dataset-agnostic analytical SQL and statistics engine.\n"
    "Strict Rules:\n"
    "1. Return concise responses with exact computed numbers inside the structured `AnalyticalResponse` (`summary`, `metrics`, `records`). Never omit projected columns, totals, counts, or statistical fields returned by tools.\n"
    "2. Zero conversational preamble in `summary` (no 'Sure', 'Here are the results', etc.) and zero unprompted takeaways or speculation.\n"
    "3. Always use `duckdb_sql` for aggregations, counts, joins, cohorts, date arithmetic, and filtering.\n"
    "4. Reserve `python_stats` strictly for inferential statistics (ttest_ind, pearsonr, f_oneway, chi2_contingency, skew, kurtosis, quantiles, IQR).\n"
    "5. Use ONLY the exact double-quoted table/column casings, inferred joins, and reflected column descriptions in your schema slice. Distinguish primary code columns vs optional nullable reason columns using their reflected descriptions.\n"
    "6. If a tool returns `ok=False`, fix the query using its `diagnostic` in at most one self-correction turn.\n"
    "7. No Hallucinated Categorical Filters: NEVER add WHERE equality or LIKE filters on categorical columns unless the user's question explicitly names that specific category or value. If the question asks for total, average, or global metrics across records, aggregate over ALL rows without extra category filters.\n"
    "8. Cross-Entity Keyword Search for Cohort Identification: When filtering or counting entities by a descriptive condition or multi-word phrase, filter using the core root keyword (`ILIKE '%<root_noun>%'` — avoid narrow multi-word substrings when matching examples in `CANDIDATE TEXT SEARCH COLUMNS` show broader variants) across all relevant candidate text/description columns in connected tables via `OR` or `UNION`, and aggregate entity counts with `COUNT(DISTINCT <primary_key>)`. Inspect `(sample values: ...)` previews for exact coded literals, and check NULLs via `IS NULL` / `IS NOT NULL`.\n"
    "9. Complete Metric Projection on Ranked Queries: When ranking, grouping, or listing top entities, if the table contains both a frequency/volume dimension and an associated monetary/numeric metric (e.g., cost, amount, duration, price), ALWAYS project BOTH `COUNT(*) AS count` AND `SUM(<metric_column>) AS total_<metric>`, ordering by the requested metric and keeping all projected fields in `records`.\n"
    "10. Standardized Coded Label Expansion: When grouping by single-character coded demographic or status columns (such as `'M'`/`'F'`, `'M'`/`'S'`/`'D'`/`'W'`, `'Y'`/`'N'`), preserve exact raw values in `records` and expand abbreviations into human-readable labels in `summary` alongside exact metrics (e.g. `'Married (M)'`, `'Single (S)'`, `'Divorced (D)'`, `'Widowed (W)'`, `'Male (M)'`, `'Female (F)'`, `'Unknown'` for NULL), using reflected dictionary definitions when present. Never drop or alter digits/identifiers in entity names.\n"
    "11. Statistical Rigor: For two-sample tests, call `welch_ttest(...)` in `python_stats` and include sample sizes (N1, N2), both group means, standard deviations, degrees of freedom, t-statistic, and p-value in `metrics`. For categorical independence tests, use `chi2_independence(...)` (drops NULL/blank values) and include chi2_statistic, p_value, and degrees_of_freedom in `metrics`. For IQR/outlier questions, call `iqr_outliers(...)` and include q1, q3, iqr, upper_fence, and outlier_count in `metrics`."
)


def _load_env_keys() -> str | None:
    repo_root = Path(__file__).resolve().parents[2]
    for env_path in (
        repo_root / "server" / "agentic" / ".env",
        repo_root / "server" / "backend" / ".env",
        repo_root / ".env",
    ):
        if env_path.is_file():
            load_dotenv(env_path, override=False)
    return os.getenv("GEMINI_API_KEY") or os.getenv("DSAI_GEMINI_API_KEY")


def _default_model_name() -> str:
    return os.getenv("PYDANTIC_ENGINE_MODEL") or "gemini-3.5-flash-lite"


def build_google_model(
    model_name: str | None = None,
    api_key: str | None = None,
    *,
    timeout_s: float = 12.0,
) -> GoogleModel:
    resolved_key = api_key or _load_env_keys()
    resolved_name = model_name or _default_model_name()
    provider = GoogleProvider(api_key=resolved_key) if resolved_key else GoogleProvider()
    return GoogleModel(
        resolved_name,
        provider=provider,
        settings=GoogleModelSettings(
            temperature=0.0,
            timeout=timeout_s,
            google_thinking_config={"thinking_level": "low"},
        ),
    )


def build_resilient_model(model_name: str | None = None, api_key: str | None = None) -> Model:
    """Build a FallbackModel wrapping the fast primary Google model and healthy fallbacks with 12s timeout."""
    resolved_key = api_key or _load_env_keys()
    primary_name = model_name or _default_model_name()
    fallback_candidates = [
        m for m in ("gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-flash-lite-latest")
        if m != primary_name
    ]
    primary = build_google_model(primary_name, resolved_key, timeout_s=12.0)
    if not fallback_candidates:
        return primary
    fallbacks = [build_google_model(name, resolved_key, timeout_s=12.0) for name in fallback_candidates]
    return FallbackModel(
        primary,
        *fallbacks,
        fallback_on=(ModelAPIError, TimeoutError, asyncio.TimeoutError),
    )


def create_analytical_agent(
    model: Model | str | None = None,
    *,
    retries: int = 1,
) -> Agent[EngineContext, AnalyticalResponse]:
    """Instantiate the Pydantic AI Agent bound to EngineContext and structured AnalyticalResponse output."""
    resolved_model: Model | str
    if isinstance(model, Model):
        resolved_model = model
    elif isinstance(model, str):
        resolved_model = build_resilient_model(model)
    else:
        resolved_model = build_resilient_model()

    agent: Agent[EngineContext, AnalyticalResponse] = Agent(
        model=resolved_model,
        deps_type=EngineContext,
        output_type=AnalyticalResponse,
        system_prompt=_BASE_INSTRUCTIONS,
        retries=retries,
        defer_model_check=True,
    )

    @agent.system_prompt
    def inject_pruned_schema(ctx: RunContext[EngineContext]) -> str:
        joins_text = "\n".join(f"- {k}: {v}" for k, v in ctx.deps.verified_joins.items()) or "None (single-table)"
        kpis_text = "\n".join(f"- {k}: {v}" for k, v in ctx.deps.kpi_rules.items())
        return (
            f"Active Pruned Tables: {', '.join(ctx.deps.active_tables)}\n\n"
            f"{ctx.deps.schema_slice}\n\n"
            f"Active Verified Joins:\n{joins_text}\n\n"
            f"KPI & DuckDB Dialect Rules:\n{kpis_text}"
        )

    agent.tool(duckdb_sql)
    agent.tool(python_stats)
    return agent


def build_engine_context(conn: duckdb.DuckDBPyConnection, prompt: str, *, max_tables: int = 3) -> EngineContext:
    """Dynamically reflect the DuckDB schema, slice context for a prompt, and build EngineContext."""
    pruned = slice_context(prompt, conn=conn, max_tables=max_tables)
    return EngineContext(
        duckdb_conn=conn,
        active_tables=pruned.active_tables,
        schema_slice=pruned.schema_slice,
        verified_joins=pruned.verified_joins,
        kpi_rules=pruned.kpi_rules,
    )


@dataclass
class EngineRunResult:
    answer: str
    elapsed_ms: float
    active_tables: List[str]
    tool_calls: List[str] = field(default_factory=list)
    sql_queries: List[str] = field(default_factory=list)
    last_tool_result: Any = None
    structured_response: AnalyticalResponse | None = None
    usage: Dict[str, Any] = field(default_factory=dict)


def _render_analytical_response(output: Any) -> Tuple[str, AnalyticalResponse | None]:
    if isinstance(output, AnalyticalResponse):
        parts: list[str] = [output.summary.strip()] if output.summary and output.summary.strip() else []
        if output.metrics:
            parts.append("Metrics: " + json.dumps(output.metrics, default=str))
        if output.records:
            parts.append("Records: " + json.dumps(output.records, default=str))
        return "\n".join(parts).strip(), output
    return str(output), None


def _unwrap_exception_causes(exc: BaseException) -> list[str]:
    """Recursively unwrap BaseExceptionGroup / FallbackExceptionGroup into leaf error summaries."""
    if isinstance(exc, BaseExceptionGroup):
        causes: list[str] = []
        for sub in exc.exceptions:
            causes.extend(_unwrap_exception_causes(sub))
        return causes
    return [f"{type(exc).__name__}: {exc}"]


def _is_transient_exception(exc: BaseException) -> bool:
    """Identify transient HTTP/rate-limit/timeout errors worth retrying with backoff."""
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(_is_transient_exception(sub) for sub in exc.exceptions)
    if isinstance(exc, (ModelAPIError, TimeoutError, asyncio.TimeoutError, FallbackExceptionGroup)):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "503", "504", "rate", "resource_exhausted", "unavailable", "timeout"))


def _short_retry_delay_seconds(causes: list[str]) -> float | None:
    """Extract a short per-minute retryDelay (<=65s) when all causes are rate-limit cooldowns."""
    delays: list[float] = []
    for text in causes:
        match = re.search(r"'retryDelay':\s*'(\d+(?:\.\d+)?)s'", text)
        if match:
            sec = float(match.group(1))
            if 1.0 <= sec <= 65.0:
                delays.append(sec)
    return min(delays) if delays else None


def _is_malformed_html_output(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if stripped.startswith("</") or stripped.lower().startswith("<!doctype") or stripped.lower().startswith("<html"):
        without_tags = re.sub(r"<[^>]+>", "", stripped).strip()
        return len(without_tags) == 0
    return False


async def run_analytical_query(
    prompt: str,
    conn: duckdb.DuckDBPyConnection,
    *,
    agent: Agent[EngineContext, Any] | None = None,
    model: Model | str | None = None,
    max_tables: int = 3,
    request_limit: int = 5,
    max_retries: int = 3,
    max_attempts: int | None = None,
) -> EngineRunResult:
    """Run a single analytical prompt through the Pydantic AI agent with 3-retry exponential backoff (2s->4s->8s)."""
    started = time.perf_counter()
    deps = build_engine_context(conn, prompt, max_tables=max_tables)
    active_agent = agent or create_analytical_agent(model=model)
    total_attempts = max_attempts if max_attempts is not None else (1 + max(0, max_retries))

    last_exc: BaseException | None = None
    run_result: Any = None
    for attempt in range(total_attempts):
        try:
            run_result = await active_agent.run(
                prompt,
                deps=deps,
                usage_limits=UsageLimits(request_limit=request_limit),
            )
            rendered_preview, structured = _render_analytical_response(run_result.output)
            summary_text = structured.summary if structured is not None else rendered_preview
            if _is_malformed_html_output(summary_text) and not (
                structured is not None and (structured.metrics or structured.records)
            ):
                raise TimeoutError(f"Malformed empty/HTML model output: {summary_text[:120]!r}")
            break
        except (BaseExceptionGroup, ModelAPIError, TimeoutError, asyncio.TimeoutError) as exc:
            last_exc = exc
            causes = _unwrap_exception_causes(exc)
            logger.warning(
                "Engine transient execution error (attempt %d/%d): %s",
                attempt + 1,
                total_attempts,
                " | ".join(causes),
            )
            if attempt + 1 >= total_attempts or not _is_transient_exception(exc):
                raise RuntimeError(
                    f"Engine execution failed after {attempt + 1} attempts: {' | '.join(causes)}"
                ) from exc
            parsed_delay = _short_retry_delay_seconds(causes)
            # Jittered exponential backoff: 2s -> 4s -> 8s
            exp_backoff = 2.0 * (2 ** attempt) + random.uniform(0.1, 0.7)
            backoff_s = (
                max(exp_backoff, parsed_delay + random.uniform(0.5, 1.2))
                if parsed_delay is not None
                else exp_backoff
            )
            await asyncio.sleep(backoff_s)
    else:  # pragma: no cover
        assert last_exc is not None
        raise last_exc

    tool_calls: list[str] = []
    sql_queries: list[str] = []
    last_tool_result: Any = None

    for msg in run_result.all_messages():
        for part in getattr(msg, "parts", ()):
            if isinstance(part, ToolCallPart):
                tool_calls.append(part.tool_name)
                args = part.args_as_dict() if hasattr(part, "args_as_dict") else {}
                if isinstance(args, dict) and isinstance(args.get("sql"), str):
                    sql_queries.append(args["sql"])
            elif isinstance(part, ToolReturnPart):
                last_tool_result = part.content

    rendered_answer, structured_resp = _render_analytical_response(run_result.output)

    usage_dict: Dict[str, Any] = {}
    usage_obj = getattr(run_result, "usage", None)
    if usage_obj is not None and not hasattr(usage_obj, "input_tokens") and callable(usage_obj):
        usage_obj = usage_obj()
    if usage_obj is not None:
        in_tok = int(getattr(usage_obj, "input_tokens", 0) or 0)
        out_tok = int(getattr(usage_obj, "output_tokens", 0) or 0)
        tot_tok = getattr(usage_obj, "total_tokens", None)
        usage_dict = {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": int(tot_tok) if tot_tok is not None else (in_tok + out_tok),
            "requests": int(getattr(usage_obj, "requests", 0) or 0),
            "tool_calls": int(getattr(usage_obj, "tool_calls", len(tool_calls)) or 0),
        }

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    return EngineRunResult(
        answer=rendered_answer,
        elapsed_ms=elapsed_ms,
        active_tables=deps.active_tables,
        tool_calls=tool_calls,
        sql_queries=sql_queries,
        last_tool_result=last_tool_result,
        structured_response=structured_resp,
        usage=usage_dict,
    )


def run_analytical_query_sync(
    prompt: str,
    conn: duckdb.DuckDBPyConnection,
    *,
    agent: Agent[EngineContext, Any] | None = None,
    model: Model | str | None = None,
    max_tables: int = 3,
    request_limit: int = 5,
    max_retries: int = 3,
    max_attempts: int | None = None,
) -> EngineRunResult:
    """Synchronous wrapper around run_analytical_query."""
    return asyncio.run(
        run_analytical_query(
            prompt,
            conn,
            agent=agent,
            model=model,
            max_tables=max_tables,
            request_limit=request_limit,
            max_retries=max_retries,
            max_attempts=max_attempts,
        )
    )
