"""Pydantic AI analytical runner utilizing RunContext[EngineContext] and dynamic schema slicing."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import duckdb
from dotenv import load_dotenv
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


_BASE_INSTRUCTIONS = (
    "You are an ultra-fast, high-precision, dataset-agnostic analytical SQL and statistics engine.\n"
    "Strict Rules:\n"
    "1. Return concise responses with exact computed numbers.\n"
    "2. Zero conversational preamble (no 'Sure', 'Here are the results', etc.).\n"
    "3. Zero unprompted takeaways, recommendations, or speculation.\n"
    "4. Always use `duckdb_sql` for aggregations, counts, joins, cohorts, date arithmetic, and filtering.\n"
    "5. Reserve `python_stats` strictly for inferential statistics (ttest_ind, pearsonr, f_oneway, chi2_contingency, skew, kurtosis, quantiles, IQR).\n"
    "6. Use ONLY the exact double-quoted table/column casings and inferred joins in your dynamically reflected schema slice.\n"
    "7. If a tool returns `ok=False`, fix the query using its `diagnostic` in at most one self-correction turn.\n"
    "8. No Hallucinated Categorical Filters: NEVER add WHERE equality or LIKE filters on categorical columns unless the user's question explicitly names that specific category or value. If the question asks for total, average, or global metrics across records, aggregate over ALL rows without extra category filters.\n"
    "9. Cross-Entity Keyword Search for Cohort Identification: When filtering or counting entities by a descriptive condition or multi-word phrase (e.g., an adjective + noun condition), NEVER restrict solely to an overly narrow multi-word `ILIKE '%word1 word2%'` literal when the matching examples in `CANDIDATE TEXT SEARCH COLUMNS` show broader variants sharing the core root noun—always filter on the core root keyword (`ILIKE '%<root_noun>%'`) across ALL relevant candidate text/description columns in the joined tables via `OR` or `UNION` in a single query. Always aggregate entity counts with `COUNT(DISTINCT <entity_id>)` so joins do not inflate counts. Inspect reflected `[values: ...]` previews for exact coded labels, and treat empty/NULL fields using `IS NULL` / `IS NOT NULL`.\n"
    "10. Complete Metric Projection on Ranked Queries: When the query asks to rank, group, or list top entities (e.g., top items, most frequent events), if the relevant table has both a volume/frequency dimension and an associated numeric/monetary column (e.g., cost, amount, duration, price), ALWAYS project BOTH the frequency count (`COUNT(*) AS count`) AND the aggregated numerical total (`SUM(<metric_column>) AS total_<metric>`). Order by the primary requested metric and report both metrics in the output.\n"
    "11. Standardized Value Expansion for Coded Attributes: When presenting results involving common single-character coded demographic categories in your final response/summary, preserve SQL query integrity and expand single-letter codes to human-readable labels alongside the exact numbers: Marital status `'M'` -> `'Married'`, `'S'` -> `'Single'`, `'D'` -> `'Divorced'`, `'W'` -> `'Widowed'` (and `NULL` -> `'Unknown'`); Gender `'M'` -> `'Male'`, `'F'` -> `'Female'`.\n"
    "12. Statistical Rigor: For two-sample tests, always call `welch_ttest(...)` in `python_stats` and report sample sizes (N1, N2), both group means, standard deviations, degrees of freedom, t-statistic, and p-value. For categorical independence tests, always use `chi2_independence(...)` (drops NULL/blank values cleanly) and report chi2_statistic, p_value, and degrees_of_freedom. For IQR/outlier questions, call `iqr_outliers(...)` and report Q1, Q3, IQR, upper_fence, and outlier_count."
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
    timeout_s: float = 60.0,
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
    """Build a FallbackModel wrapping the fast primary Google model and healthy fallbacks."""
    resolved_key = api_key or _load_env_keys()
    primary_name = model_name or _default_model_name()
    fallback_candidates = [
        m for m in ("gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3-flash-preview")
        if m != primary_name
    ]
    primary = build_google_model(primary_name, resolved_key, timeout_s=60.0)
    if not fallback_candidates:
        return primary
    fallbacks = [build_google_model(name, resolved_key, timeout_s=60.0) for name in fallback_candidates]
    return FallbackModel(
        primary,
        *fallbacks,
        fallback_on=(ModelAPIError, TimeoutError, asyncio.TimeoutError),
    )


def create_analytical_agent(model: Model | str | None = None, *, retries: int = 1) -> Agent[EngineContext, str]:
    """Instantiate the Pydantic AI Agent bound to EngineContext and native DuckDB/Python tools."""
    resolved_model: Model | str
    if isinstance(model, Model):
        resolved_model = model
    elif isinstance(model, str):
        resolved_model = build_resilient_model(model)
    else:
        resolved_model = build_resilient_model()

    agent: Agent[EngineContext, str] = Agent(
        model=resolved_model,
        deps_type=EngineContext,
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
    agent: Agent[EngineContext, str] | None = None,
    model: Model | str | None = None,
    max_tables: int = 3,
    request_limit: int = 5,
    max_attempts: int = 3,
) -> EngineRunResult:
    """Run a single analytical prompt through the Pydantic AI agent with retry/backoff resilience."""
    started = time.perf_counter()
    deps = build_engine_context(conn, prompt, max_tables=max_tables)
    active_agent = agent or create_analytical_agent(model=model)

    last_exc: BaseException | None = None
    run_result: Any = None
    for attempt in range(max_attempts):
        try:
            run_result = await active_agent.run(
                prompt,
                deps=deps,
                usage_limits=UsageLimits(request_limit=request_limit),
            )
            if _is_malformed_html_output(str(run_result.output)):
                raise TimeoutError(f"Malformed empty/HTML model output: {str(run_result.output)[:120]!r}")
            break
        except (BaseExceptionGroup, ModelAPIError, TimeoutError, asyncio.TimeoutError) as exc:
            last_exc = exc
            causes = _unwrap_exception_causes(exc)
            logger.warning(
                "Engine transient execution error (attempt %d/%d): %s",
                attempt + 1,
                max_attempts,
                " | ".join(causes),
            )
            if attempt + 1 >= max_attempts or not _is_transient_exception(exc):
                raise RuntimeError(
                    f"Engine execution failed after {attempt + 1} attempts: {' | '.join(causes)}"
                ) from exc
            parsed_delay = _short_retry_delay_seconds(causes)
            exp_backoff = min(15.0, 1.5 * (2 ** attempt))
            backoff_s = (
                parsed_delay + random.uniform(0.5, 1.5)
                if parsed_delay is not None
                else exp_backoff + random.uniform(0.15, 0.75)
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

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    return EngineRunResult(
        answer=str(run_result.output),
        elapsed_ms=elapsed_ms,
        active_tables=deps.active_tables,
        tool_calls=tool_calls,
        sql_queries=sql_queries,
        last_tool_result=last_tool_result,
    )


def run_analytical_query_sync(
    prompt: str,
    conn: duckdb.DuckDBPyConnection,
    *,
    agent: Agent[EngineContext, str] | None = None,
    model: Model | str | None = None,
    max_tables: int = 3,
    request_limit: int = 5,
    max_attempts: int = 3,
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
            max_attempts=max_attempts,
        )
    )
