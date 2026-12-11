"""Generalized dynamic schema slicer and BFS join-graph builder over DuckDB catalogs."""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

import duckdb

from .contracts import DatabaseCatalog, inspect_duckdb_catalog


# Structural/generic columns present across many tables; matched only at lower weight
# than domain-specific columns or table names.
_GENERIC_COLUMN_TOKENS = frozenset({
    "id", "code", "name", "description", "type", "status", "created", "updated",
    "start", "stop", "date", "time", "address", "city", "state", "zip", "lat", "lon",
    "table", "field",
})

# Cache catalog metadata per connection + table list signature so live schema changes
# reflect immediately without re-scanning DuckDB on every prompt.
_CATALOG_CACHE: Dict[Tuple[int, Tuple[str, ...]], DatabaseCatalog] = {}


@dataclass(frozen=True)
class PrunedContext:
    active_tables: List[str]
    verified_joins: Dict[str, str]
    kpi_rules: Dict[str, str]
    schema_slice: str


def _singularize(word: str) -> str:
    low = word.lower()
    if len(low) > 4 and low.endswith("ies"):
        return low[:-3] + "y"
    if len(low) > 3 and low.endswith("sses"):
        return low[:-2]
    if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
        return low[:-1]
    return low


def _tokenize(text: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _token_forms(tokens: Sequence[str]) -> Set[str]:
    forms: Set[str] = set()
    for tok in tokens:
        forms.add(tok)
        forms.add(_singularize(tok))
    return forms


def get_cached_catalog(conn: duckdb.DuckDBPyConnection) -> DatabaseCatalog:
    """Inspect or retrieve the cached DatabaseCatalog for a live DuckDB connection."""
    table_names = tuple(sorted(str(r[0]) for r in conn.execute("SHOW TABLES").fetchall()))
    key = (id(conn), table_names)
    cached = _CATALOG_CACHE.get(key)
    if cached is not None:
        return cached
    catalog = inspect_duckdb_catalog(conn)
    if len(_CATALOG_CACHE) > 32:
        _CATALOG_CACHE.clear()
    _CATALOG_CACHE[key] = catalog
    return catalog


def invalidate_catalog_cache(conn: duckdb.DuckDBPyConnection | None = None) -> None:
    """Clear cached schema catalogs (all or for a specific DuckDB connection)."""
    if conn is None:
        _CATALOG_CACHE.clear()
        return
    cid = id(conn)
    for k in [k for k in _CATALOG_CACHE if k[0] == cid]:
        _CATALOG_CACHE.pop(k, None)


def _relevant_joins(active_tables: Sequence[str], all_joins: Dict[str, str]) -> Dict[str, str]:
    active_set = set(active_tables)
    joins: Dict[str, str] = {}
    for edge_key, expr in all_joins.items():
        if "->" not in edge_key:
            continue
        left, right = edge_key.split("->", 1)
        if left in active_set and right in active_set:
            joins[edge_key] = expr
    return joins


def _build_adj(all_joins: Dict[str, str]) -> Dict[str, Set[str]]:
    adj: Dict[str, Set[str]] = {}
    for edge_key in all_joins:
        if "->" not in edge_key:
            continue
        left, right = edge_key.split("->", 1)
        adj.setdefault(left, set()).add(right)
        adj.setdefault(right, set()).add(left)
    return adj


def _shortest_path(adj: Dict[str, Set[str]], src: str, dst: str) -> List[str]:
    if src == dst:
        return [src]
    queue: deque[List[str]] = deque([[src]])
    visited = {src}
    while queue:
        path = queue.popleft()
        node = path[-1]
        for nxt in sorted(adj.get(node, ())):
            if nxt == dst:
                return [*path, nxt]
            if nxt not in visited:
                visited.add(nxt)
                queue.append([*path, nxt])
    return []


def _bridge_disconnected_tables(
    chosen: List[str],
    scores: Dict[str, int],
    all_joins: Dict[str, str],
    max_tables: int,
) -> List[str]:
    """Ensure high-signal selected tables that join indirectly include their connecting bridge table."""
    if len(chosen) < 2 or not all_joins:
        return chosen

    adj = _build_adj(all_joins)
    result = list(chosen)
    anchor = result[0]

    for target in list(result[1:]):
        if target in adj.get(anchor, ()):
            continue
        path = _shortest_path(adj, anchor, target)
        if len(path) <= 2:
            continue
        bridges = [n for n in path[1:-1] if n not in result]
        for bridge in bridges:
            if len(result) < max_tables:
                result.append(bridge)
            else:
                # Replace the lowest-scoring non-anchor, non-target table if it sits outside the path.
                replaceable = [
                    idx for idx in range(len(result) - 1, 0, -1)
                    if result[idx] not in path
                ]
                if replaceable:
                    victim_idx = min(replaceable, key=lambda idx: scores.get(result[idx], 0))
                    result[victim_idx] = bridge
    return list(dict.fromkeys(result))


def _fk_columns_by_table(all_joins: Dict[str, str]) -> Dict[str, Set[str]]:
    """Extract left-side FK column names per table so child tables do not double-score parent nouns."""
    fk_cols: Dict[str, Set[str]] = {}
    for edge_key, expr in all_joins.items():
        if "->" not in edge_key or "=" not in expr:
            continue
        left_table = edge_key.split("->", 1)[0]
        left_side = expr.split("=", 1)[0].strip()
        if "." in left_side:
            col_part = left_side.split(".", 1)[1].strip().strip('"').lower()
            fk_cols.setdefault(left_table, set()).add(col_part)
    return fk_cols


def _score_table(
    prompt_lower: str,
    prompt_norm: str,
    prompt_forms: Set[str],
    table_name: str,
    table_columns: Sequence[Any],
    *,
    all_table_names_lower: Set[str],
    fk_cols: Set[str],
    is_disconnected: bool,
) -> int:
    score = 0
    t_parts = _token_forms(_tokenize(table_name.replace("_", " ")))
    explicit_table_match = bool(t_parts & prompt_forms)
    if explicit_table_match:
        score += 8

    # Disconnected auxiliary tables (e.g. standalone reference/dictionary tables with no joins)
    # should only surface when directly named in the prompt.
    if is_disconnected and not explicit_table_match:
        return 0

    for col in table_columns:
        cname_low = col.name.lower()
        if cname_low in fk_cols:
            continue

        col_tokens = _tokenize(cname_low.replace("_", " "))
        col_forms = _token_forms(col_tokens)

        overlap = col_forms & prompt_forms
        if overlap:
            weight = 2 if overlap.issubset(_GENERIC_COLUMN_TOKENS) else 4
            score += weight
        else:
            # Handle unseparated compound identifiers (e.g. "order" in "ORDERDATE", "segment" in "CUSTOMERSEGMENT").
            for ptok in prompt_forms:
                if len(ptok) >= 4 and ptok not in _GENERIC_COLUMN_TOKENS and ptok in cname_low:
                    score += 3
                    break

        sample_vals = getattr(col, "sample_values", ())
        if sample_vals:
            # Skip metadata columns whose values merely enumerate other database table names.
            sample_lowers = {str(v).lower().strip() for v in sample_vals}
            if len(sample_lowers & all_table_names_lower) >= 2:
                continue

            for sample_val in sample_vals:
                sval_low = sample_val.lower().strip()
                if len(sval_low) <= 1:
                    continue
                normalized_phrase = re.sub(r"[_\s-]+", " ", sval_low).strip()
                matched_exact = (
                    (sval_low and re.search(rf"\b{re.escape(sval_low)}\b", prompt_lower))
                    or (normalized_phrase and re.search(rf"\b{re.escape(normalized_phrase)}\b", prompt_norm))
                )
                if matched_exact:
                    word_cnt = len(normalized_phrase.split())
                    score += 7 + min(8, 3 * (word_cnt - 1))
                    continue
                s_forms = _token_forms(_tokenize(normalized_phrase)) - _GENERIC_COLUMN_TOKENS
                meaningful_sample = {tok for tok in s_forms if len(tok) >= 4}
                if meaningful_sample & prompt_forms:
                    score += 6

    return score


def _candidate_text_columns(
    active_tables: Sequence[str],
    catalog: DatabaseCatalog,
    fk_cols_map: Dict[str, Set[str]],
) -> List[str]:
    """Collect non-key descriptive text columns across active tables for cross-entity keyword search."""
    candidates: list[str] = []
    for tname in active_tables:
        tschema = catalog.tables[tname]
        pk_low = (tschema.primary_key or "").lower()
        fk_set = fk_cols_map.get(tname, set())
        for col in tschema.columns:
            clow = col.name.lower()
            if clow == pk_low or clow in fk_set or clow == "id" or clow.endswith("_id"):
                continue
            ctype_up = col.duckdb_type.upper()
            if any(tok in ctype_up for tok in ("VARCHAR", "TEXT", "CHAR", "STRING")):
                # Prioritize descriptive/free-text columns without low-cardinality sample lists,
                # plus name/title/description/reason/category fields.
                if not col.sample_values or any(
                    hint in clow for hint in ("desc", "reason", "title", "label", "name", "note", "comment", "text")
                ):
                    candidates.append(f'"{tname}"."{col.name}"')
    return candidates


_PROBE_STOPWORDS = frozenset({
    "about", "across", "after", "among", "average", "between", "billed", "claim", "claims",
    "compare", "count", "counts", "distinct", "during", "every", "exist", "filter", "first",
    "group", "grouped", "highest", "having", "least", "lowest", "many", "metric", "metrics",
    "number", "often", "order", "ordered", "overall", "percent", "percentage", "perform",
    "performed", "rank", "ranked", "ranking", "ratio", "record", "records", "share", "shared",
    "since", "stats", "table", "tables", "their", "there", "these", "those", "total", "totals",
    "under", "undergone", "unique", "using", "value", "values", "visits", "where", "which", "whose",
})


def _probe_text_matches(
    conn: duckdb.DuckDBPyConnection | None,
    active_tables: Sequence[str],
    catalog: DatabaseCatalog,
    fk_cols_map: Dict[str, Set[str]],
    prompt_tokens: Sequence[str],
) -> List[str]:
    """
    Dynamically probe free-text columns in DuckDB for prompt content tokens so the model sees
    actual matching variant strings (e.g., synonyms sharing a root noun) without any hardcoding.
    """
    candidate_cols = _candidate_text_columns(active_tables, catalog, fk_cols_map)
    if not candidate_cols:
        return []
    if conn is None:
        return [f"- {c}" for c in candidate_cols]

    skip_tokens = set(_PROBE_STOPWORDS) | _GENERIC_COLUMN_TOKENS
    for tname in catalog.tables:
        skip_tokens.update(_token_forms(_tokenize(tname.replace("_", " "))))
        for col in catalog.tables[tname].columns:
            skip_tokens.update(_token_forms(_tokenize(col.name.replace("_", " "))))

    probe_terms: list[str] = []
    for tok in prompt_tokens:
        low = tok.lower()
        if len(low) >= 5 and low.isalpha() and low not in skip_tokens and low not in probe_terms:
            probe_terms.append(low)
    probe_terms = probe_terms[:4]

    lines: list[str] = []
    for col_ref in candidate_cols:
        table_part, col_part = col_ref.split(".", 1)
        matches_by_term: list[str] = []
        for term in probe_terms:
            safe_term = term.replace("'", "''")
            try:
                rows = conn.execute(
                    f"SELECT DISTINCT {col_part} FROM {table_part} "
                    f"WHERE {col_part} ILIKE '%{safe_term}%' ORDER BY 1 LIMIT 8"
                ).fetchall()
                vals = [str(r[0]) for r in rows if r[0] is not None and str(r[0]).strip()]
                if vals:
                    matches_by_term.append(f"matching '{term}': {vals!r}")
            except duckdb.Error:
                continue
        if matches_by_term:
            lines.append(f"- {col_ref} ({'; '.join(matches_by_term)})")
        else:
            lines.append(f"- {col_ref}")
    return lines


def slice_context(
    prompt: str,
    *,
    conn: duckdb.DuckDBPyConnection | None = None,
    catalog: DatabaseCatalog | None = None,
    max_tables: int = 3,
    include_samples: bool = True,
) -> PrunedContext:
    """
    Dynamically reflect the DuckDB schema (or use provided DatabaseCatalog), match prompt tokens
    against reflected tables, columns, and categorical sample values, and return up to `max_tables`
    relevant tables bridged along inferred foreign-key join paths.
    """
    if catalog is None:
        if conn is None:
            raise ValueError("Either `conn` or `catalog` must be provided to slice_context().")
        catalog = get_cached_catalog(conn)

    if not catalog.tables:
        return PrunedContext(
            active_tables=[],
            verified_joins={},
            kpi_rules=dict(catalog.dialect_rules),
            schema_slice="### REFLECTED SCHEMA CONTRACT\n(No tables found in database.)",
        )

    prompt_lower = prompt.lower()
    prompt_norm = re.sub(r"[_\s-]+", " ", prompt_lower)
    prompt_tokens = _tokenize(prompt)
    prompt_forms = _token_forms(prompt_tokens)
    adj = _build_adj(catalog.inferred_joins)
    fk_cols_map = _fk_columns_by_table(catalog.inferred_joins)
    all_table_names_lower = {t.lower() for t in catalog.tables}
    has_graph = len(catalog.tables) > 1 and len(catalog.inferred_joins) > 0

    dictionary_set = set(catalog.dictionary_tables)
    scores: Dict[str, int] = {
        tname: _score_table(
            prompt_lower,
            prompt_norm,
            prompt_forms,
            tname,
            tschema.columns,
            all_table_names_lower=all_table_names_lower,
            fk_cols=fk_cols_map.get(tname, set()),
            is_disconnected=(
                (tname in dictionary_set)
                or (has_graph and len(adj.get(tname, ())) == 0)
            ),
        )
        for tname, tschema in catalog.tables.items()
    }

    ranked = [
        tname for tname, sc in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        if sc > 0
    ]

    if not ranked:
        # Fallback cleanly using structural graph degree (hub tables) without hardcoding names.
        adj = _build_adj(catalog.inferred_joins)
        ranked = sorted(
            catalog.tables.keys(),
            key=lambda t: (-len(adj.get(t, ())), -catalog.tables[t].row_count, t),
        )

    chosen = ranked[:max_tables]
    chosen = _bridge_disconnected_tables(chosen, scores, catalog.inferred_joins, max_tables=max_tables)

    # If the prompt asks for joining/bridging concepts and we have room under max_tables, keep order clean.
    active_tables = list(dict.fromkeys(chosen))[:max_tables]
    joins = _relevant_joins(active_tables, catalog.inferred_joins)

    rules: Dict[str, str] = dict(catalog.dialect_rules)
    for k, v in catalog.metric_definitions.items():
        rules[k] = v

    lines: list[str] = ["### DYNAMICALLY REFLECTED SCHEMA CONTRACT"]
    for tname in active_tables:
        lines.append(catalog.tables[tname].format_contract(include_samples=include_samples))

    text_search_lines = _probe_text_matches(conn, active_tables, catalog, fk_cols_map, prompt_tokens)
    if text_search_lines:
        lines.append("\n### CANDIDATE TEXT SEARCH COLUMNS (USE ILIKE ACROSS RELEVANT COLUMNS)")
        lines.extend(text_search_lines)

    if joins:
        lines.append("\n### INFERRED JOIN PATHS (USE EXACT QUOTED CASINGS)")
        for expr in joins.values():
            lines.append(f"- {expr}")

    if rules:
        lines.append("\n### DUCKDB DIALECT & METRIC RULES")
        for key, rule in rules.items():
            lines.append(f"- {key}: {rule}")

    return PrunedContext(
        active_tables=active_tables,
        verified_joins=joins,
        kpi_rules=rules,
        schema_slice="\n".join(lines),
    )
