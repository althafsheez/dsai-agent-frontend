"""Deterministic Schema Contract definitions, FK join inference, and SQL casing repair."""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence


def normalize_column_name(column: str, fallback_index: int = 1) -> str:
    """Normalize a raw column header into clean lowercase snake_case."""
    stripped = re.sub(r"\s+", " ", str(column or "")).strip()
    if not stripped:
        return f"column_{fallback_index}"
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stripped)
    snake = re.sub(r"[^a-zA-Z0-9_]+", "_", snake).lower()
    snake = re.sub(r"_+", "_", snake).strip("_")
    if not snake:
        return f"column_{fallback_index}"
    if snake[0].isdigit():
        return f"col_{snake}"
    return snake


ISO_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)

SQL_RESERVED_WORDS = frozenset({
    "ALL", "ANALYSE", "ANALYZE", "AND", "ANY", "ARRAY", "AS", "ASC", "ASYMMETRIC",
    "BOTH", "CASE", "CAST", "CHECK", "COLLATE", "COLUMN", "CONSTRAINT", "CREATE",
    "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "DATE", "DEFAULT",
    "DEFERRABLE", "DESC", "DISTINCT", "DO", "ELSE", "END", "EXCEPT", "FALSE",
    "FETCH", "FOR", "FOREIGN", "FROM", "GRANT", "GROUP", "HAVING", "IN",
    "INITIALLY", "INTERSECT", "INTO", "IS", "LEADING", "LIMIT", "LOCALTIME",
    "LOCALTIMESTAMP", "NEW", "NOT", "NULL", "OFF", "OFFSET", "OLD", "ON",
    "ONLY", "OR", "ORDER", "PLACING", "PRIMARY", "REFERENCES", "RETURNING",
    "SELECT", "SESSION_USER", "SOME", "START", "STOP", "SYMMETRIC", "TABLE",
    "THEN", "TIME", "TIMESTAMP", "TO", "TRAILING", "TRUE", "UNION", "UNIQUE",
    "USER", "USING", "VALUE", "VALUES", "VARIADIC", "WHEN", "WHERE", "WINDOW",
    "WITH", "YEAR", "MONTH", "DAY",
})


def _singular(table_name: str) -> str:
    lowered = table_name.strip().lower()
    if lowered.endswith("ies") and len(lowered) > 4:
        return lowered[:-3] + "y"
    if lowered.endswith("s") and not lowered.endswith("ss") and len(lowered) > 2:
        return lowered[:-1]
    return lowered


@dataclass(frozen=True)
class ColumnContract:
    """Exact column metadata used to prevent LLM key-casing hallucinations."""

    name: str
    normalized_name: str
    display_name: str
    duckdb_type: str
    is_key_candidate: bool = False
    is_iso_timestamp: bool = False

    def format_for_prompt(self) -> str:
        flags: list[str] = [self.duckdb_type]
        if self.is_iso_timestamp:
            flags.append(f'ISO-8601 string -> TRY_CAST("{self.name}" AS TIMESTAMP)')
        return f'"{self.name}" ({", ".join(flags)})'


@dataclass(frozen=True)
class JoinPath:
    """Pre-verified relational join path between two registered tables."""

    left_table: str
    left_column: str
    right_table: str
    right_column: str
    confidence: float = 0.99
    reason: str = "foreign_key_to_primary_key"

    @property
    def display(self) -> str:
        return f"{self.left_table}.{self.left_column} = {self.right_table}.{self.right_column}"

    @property
    def sql_expression(self) -> str:
        return f'{self.left_table}."{self.left_column}" = {self.right_table}."{self.right_column}"'


@dataclass(frozen=True)
class TableContract:
    """Typed contract for a single Parquet-backed DuckDB view."""

    table_name: str
    original_filename: str
    parquet_path: str
    sandbox_mount_path: str
    columns: tuple[ColumnContract, ...]
    alias_map: Mapping[str, str]
    row_count: int | None = None
    resource_id: str | None = None

    def resolve_column(self, candidate: str) -> str | None:
        if candidate in self.alias_map:
            return self.alias_map[candidate]
        stripped = str(candidate or "").strip()
        if stripped in self.alias_map:
            return self.alias_map[stripped]
        lowered = stripped.lower()
        if lowered in self.alias_map:
            return self.alias_map[lowered]
        snake = normalize_column_name(stripped)
        return self.alias_map.get(snake)

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_name": self.table_name,
            "original_filename": self.original_filename,
            "sandbox_mount_path": self.sandbox_mount_path,
            "resource_id": self.resource_id,
            "row_count": self.row_count,
            "columns": [
                {
                    "name": col.name,
                    "normalized_name": col.normalized_name,
                    "display_name": col.display_name,
                    "type": col.duckdb_type,
                    "is_iso_timestamp": col.is_iso_timestamp,
                }
                for col in self.columns
            ],
        }


def _primary_key_column(table: TableContract) -> ColumnContract | None:
    singular = _singular(table.table_name)
    preferred = (
        "id",
        f"{singular}_id",
        f"{table.table_name}_id",
    )
    by_norm = {col.normalized_name: col for col in table.columns}
    for key in preferred:
        if key in by_norm:
            return by_norm[key]
    return None


def infer_join_paths(tables: Sequence[TableContract]) -> tuple[JoinPath, ...]:
    """Deterministically infer verified relational join paths across registered tables."""
    paths: list[JoinPath] = []
    seen: set[tuple[str, str, str, str]] = set()

    for left in tables:
        for right in tables:
            if left.table_name == right.table_name:
                continue
            pk = _primary_key_column(right)
            right_singular = _singular(right.table_name)
            fk_targets = {
                right_singular,
                right.table_name.lower(),
                f"{right_singular}_id",
                f"{right.table_name.lower()}_id",
            }
            if pk is not None:
                for col in left.columns:
                    if col.normalized_name == "id":
                        continue
                    if col.normalized_name in fk_targets:
                        key = (left.table_name, col.name, right.table_name, pk.name)
                        if key not in seen:
                            seen.add(key)
                            paths.append(
                                JoinPath(
                                    left_table=left.table_name,
                                    left_column=col.name,
                                    right_table=right.table_name,
                                    right_column=pk.name,
                                    confidence=0.99,
                                    reason="foreign_key_to_primary_key",
                                )
                            )

            # Secondary pass: shared explicit `*_id` columns when no PK-targeted join exists.
            if left.table_name < right.table_name:
                right_by_norm = {col.normalized_name: col for col in right.columns}
                for col in left.columns:
                    if col.normalized_name.endswith("_id") and col.normalized_name in right_by_norm:
                        rcol = right_by_norm[col.normalized_name]
                        key = (left.table_name, col.name, right.table_name, rcol.name)
                        reverse_key = (right.table_name, rcol.name, left.table_name, col.name)
                        if key not in seen and reverse_key not in seen:
                            seen.add(key)
                            paths.append(
                                JoinPath(
                                    left_table=left.table_name,
                                    left_column=col.name,
                                    right_table=right.table_name,
                                    right_column=rcol.name,
                                    confidence=0.9,
                                    reason="shared_identifier",
                                )
                            )

    paths.sort(key=lambda item: (item.left_table, item.left_column, item.right_table, item.right_column))
    return tuple(paths)


@dataclass(frozen=True)
class SchemaContract:
    """Immutable multi-table schema contract injected into the planner prompt."""

    tables: tuple[TableContract, ...]
    join_paths: tuple[JoinPath, ...]

    def get_table(self, table_name: str) -> TableContract | None:
        lowered = table_name.strip().lower()
        for table in self.tables:
            if table.table_name.lower() == lowered:
                return table
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tables": [table.to_dict() for table in self.tables],
            "join_paths": [
                {
                    "left_table": jp.left_table,
                    "left_column": jp.left_column,
                    "right_table": jp.right_table,
                    "right_column": jp.right_column,
                    "expression": jp.display,
                    "sql_expression": jp.sql_expression,
                }
                for jp in self.join_paths
            ],
        }

    def to_prompt_snippet(self) -> str:
        """Render an exact, deterministic schema contract for system prompt injection."""
        if not self.tables:
            return ""
        lines: list[str] = [
            "### STRICT SCHEMA CONTRACT (EXACT TABLE NAMES, COLUMN CASINGS & JOIN PATHS)",
            "Registered In-Process DuckDB Views (Parquet-backed):",
        ]
        for table in self.tables:
            row_info = f"{table.row_count} rows, " if table.row_count is not None else ""
            res_info = f"resource_id: {table.resource_id}, " if table.resource_id else ""
            lines.append(
                f"- Table `{table.table_name}` ({row_info}{res_info}mount: `{table.sandbox_mount_path}`):"
            )
            col_list = ", ".join(col.format_for_prompt() for col in table.columns)
            lines.append(f"  Columns: {col_list}")

        if self.join_paths:
            lines.append("")
            lines.append("Pre-Verified Relational Join Paths:")
            for jp in self.join_paths:
                lines.append(f"- `{jp.display}`  (SQL: `{jp.sql_expression}`)")

        lines.extend([
            "",
            "Mandatory SQL & Execution Rules:",
            '1. Use exact column casings declared above (e.g. `patients."Id"`, `encounters."PATIENT"`, `payers."Id"`). Never guess `ID` vs `Id`.',
            '2. Always wrap column names—especially SQL reserved words (`"START"`, `"STOP"`, `"CODE"`, `"VALUE"`, `"ORDER"`, `"GROUP"`, `"DATE"`, `"NAME"`)—and aliases in double quotes `"..."`.',
            '3. For ISO-8601 date/timestamp strings stored as VARCHAR, ALWAYS parse using `TRY_CAST("col" AS TIMESTAMP)` or `TRY_CAST("col" AS DATE)` before `DATE_DIFF`, `EXTRACT`, or date arithmetic.',
            "4. Routing Tier 1 (DuckDB SQL): ALL aggregations (`SUM`, `AVG`, `COUNT`, `MEDIAN`, `QUANTILE`), filters, sorting, top-K, date math (`DATE_DIFF`), window functions, and multi-table joins MUST execute via DuckDB SQL (`lookup_data` / `run_duckdb_sql`).",
            "5. Routing Tier 2 (Python): Reserve Python strictly for inferential statistics (`scipy.stats.ttest_ind`, regressions, Mann-Whitney), ML, or chart/PDF artifact files. Use SQL zero-copy hand-off or mounted `/workspace/data/<table_name>.parquet` rather than re-reading raw CSVs.",
        ])
        return "\n".join(lines)

    def repair_sql_casings(self, sql: str) -> tuple[str, list[str]]:
        """
        Repair mismatched quoted column casings (e.g. `patients.\"ID\"` -> `patients.\"Id\"`
        or standalone `\"ID\"` when unambiguous) against the contract before/on execution.
        """
        if not self.tables or not sql:
            return sql, []

        repairs: list[str] = []
        table_aliases: dict[str, TableContract] = {t.table_name.lower(): t for t in self.tables}

        # Detect simple table aliases in FROM / JOIN clauses (e.g. `FROM encounters e` or `JOIN payers AS p`).
        for match in re.finditer(
            r'(?i)\b(?:FROM|JOIN)\s+"?([a-zA-Z0-9_]+)"?(?:\s+(?:AS\s+)?([a-zA-Z0-9_]+))?',
            sql,
        ):
            tbl = match.group(1).lower()
            alias = (match.group(2) or "").lower()
            if tbl in table_aliases and alias and alias not in {"on", "where", "group", "order", "limit", "inner", "left", "right", "full", "cross", "join", "using"}:
                table_aliases[alias] = table_aliases[tbl]

        def replace_qualified(match: re.Match[str]) -> str:
            qualifier, quoted_col = match.group(1), match.group(2)
            contract = table_aliases.get(qualifier.lower())
            if contract is None:
                return match.group(0)
            if any(col.name == quoted_col for col in contract.columns):
                return match.group(0)
            resolved = contract.resolve_column(quoted_col)
            if resolved and resolved != quoted_col:
                repairs.append(f'{qualifier}."{quoted_col}" -> {qualifier}."{resolved}"')
                return f'{qualifier}."{resolved}"'
            return match.group(0)

        repaired = re.sub(r'\b([a-zA-Z0-9_]+)\."([^"]+)"', replace_qualified, sql)

        # Also check unqualified double-quoted identifiers when they map unambiguously across referenced tables.
        global_lookup: dict[str, set[str]] = {}
        for table in self.tables:
            for col in table.columns:
                global_lookup.setdefault(col.normalized_name, set()).add(col.name)
                global_lookup.setdefault(col.name.lower(), set()).add(col.name)

        def replace_unqualified(match: re.Match[str]) -> str:
            prefix = match.group(1)
            if prefix == ".":
                return match.group(0)
            quoted_col = match.group(2)
            exact_matches = {col.name for t in self.tables for col in t.columns if col.name == quoted_col}
            if exact_matches:
                return match.group(0)
            candidates = global_lookup.get(quoted_col.lower()) or global_lookup.get(normalize_column_name(quoted_col))
            if candidates and len(candidates) == 1:
                resolved = next(iter(candidates))
                if resolved != quoted_col:
                    repairs.append(f'"{quoted_col}" -> "{resolved}"')
                    return f'{prefix}"{resolved}"'
            return match.group(0)

        repaired = re.sub(r'(^|[^.\w])"([^"]+)"', replace_unqualified, repaired)
        return repaired, repairs


def build_schema_contract(
    tables: Sequence[TableContract],
    extra_joins: Sequence[JoinPath] = (),
) -> SchemaContract:
    """Build a deterministic SchemaContract with automatically inferred relational join paths."""
    ordered = tuple(sorted(tables, key=lambda t: t.table_name))
    inferred = list(infer_join_paths(ordered))
    seen = {(j.left_table, j.left_column, j.right_table, j.right_column) for j in inferred}
    for jp in extra_joins:
        key = (jp.left_table, jp.left_column, jp.right_table, jp.right_column)
        if key not in seen:
            seen.add(key)
            inferred.append(jp)
    return SchemaContract(tables=ordered, join_paths=tuple(inferred))
