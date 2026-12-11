"""Dynamic DuckDB catalog introspection, join inference, and optional semantic spec loading."""

from __future__ import annotations

import importlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import duckdb


UNIVERSAL_DIALECT_RULES: Dict[str, str] = {
    "null_handling": "Empty CSV fields load as SQL NULL; always use `IS NULL` / `IS NOT NULL` instead of comparing non-text or nullable columns to `''`.",
    "duckdb_strftime_arg_order": "DuckDB uses `STRFTIME(timestamp_col, '%Y')` (timestamp expression first, format string second).",
    "identifier_casing": "Always double-quote table or column identifiers with exact casing shown in the reflected schema contract.",
    "literal_casing": "Check low-cardinality sample values shown in the reflected schema for exact literal casing, or use case-insensitive `ILIKE` for keyword text matching.",
}


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    duckdb_type: str
    nullable: bool = True
    description: str = ""
    sample_values: Tuple[str, ...] = ()


@dataclass(frozen=True)
class TableSchema:
    name: str
    primary_key: str | None
    columns: Tuple[ColumnSpec, ...]
    row_count: int = 0
    notes: str = ""

    @property
    def column_names(self) -> Tuple[str, ...]:
        return tuple(col.name for col in self.columns)

    def format_contract(self, *, include_samples: bool = True) -> str:
        col_parts: list[str] = []
        for col in self.columns:
            part = f'"{col.name}" ({col.duckdb_type})'
            if include_samples and col.sample_values:
                preview = ", ".join(repr(v) for v in col.sample_values[:12])
                part += f" (sample values: {preview})"
            if col.description:
                part += f" — {col.description}"
            col_parts.append(part)
        cols_text = "; ".join(col_parts)
        pk = f' | PK: "{self.primary_key}"' if self.primary_key else ""
        rows_info = f" | Rows: {self.row_count}" if self.row_count else ""
        note = f"\n  Notes: {self.notes}" if self.notes else ""
        return f"- Table `{self.name}`{pk}{rows_info}\n  Columns: {cols_text}{note}"


@dataclass(frozen=True)
class DatabaseCatalog:
    tables: Dict[str, TableSchema]
    inferred_joins: Dict[str, str]
    dialect_rules: Dict[str, str] = field(default_factory=lambda: dict(UNIVERSAL_DIALECT_RULES))
    metric_definitions: Dict[str, str] = field(default_factory=dict)
    dictionary_tables: Tuple[str, ...] = ()


def _singularize(name: str) -> str:
    low = name.lower().strip()
    if len(low) > 4 and low.endswith("ies"):
        return low[:-3] + "y"
    if len(low) > 3 and low.endswith("sses"):
        return low[:-2]
    if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
        return low[:-1]
    return low


def _is_text_type(duckdb_type: str) -> bool:
    up = duckdb_type.upper()
    return any(tok in up for tok in ("VARCHAR", "TEXT", "CHAR", "STRING"))


def _type_family(duckdb_type: str) -> str:
    up = duckdb_type.upper()
    if _is_text_type(up) or "UUID" in up:
        return "text"
    if any(tok in up for tok in ("INT", "DECIMAL", "NUMERIC", "DOUBLE", "FLOAT", "REAL", "HUGEINT")):
        return "numeric"
    if any(tok in up for tok in ("DATE", "TIME", "TIMESTAMP")):
        return "temporal"
    if "BOOL" in up:
        return "boolean"
    return up.lower()


def _infer_primary_key(table_name: str, columns: Sequence[ColumnSpec]) -> str | None:
    sing = _singularize(table_name)
    tlow = table_name.lower()
    col_map = {c.name.lower(): c.name for c in columns}
    for candidate in ("id", f"{sing}_id", f"{tlow}_id", f"{sing}id", f"{tlow}id"):
        if candidate in col_map:
            return col_map[candidate]
    for col in columns:
        if col.name.lower().endswith("_pk") or (not col.nullable and col.name.lower().endswith("_id")):
            return col.name
    return None


def _infer_joins(tables: Mapping[str, TableSchema]) -> Dict[str, str]:
    """Infer foreign-key join candidates dynamically from primary-key and column naming conventions."""
    joins: Dict[str, str] = {}
    table_names = sorted(tables.keys())
    for left_name in table_names:
        left_schema = tables[left_name]
        for right_name in table_names:
            if left_name == right_name:
                continue
            right_schema = tables[right_name]
            right_pk = right_schema.primary_key
            if not right_pk:
                continue
            right_pk_col = next((c for c in right_schema.columns if c.name == right_pk), None)
            if right_pk_col is None:
                continue

            r_low = right_name.lower()
            r_sing = _singularize(r_low)
            r_pk_low = right_pk.lower()
            expected_fk_names = {
                r_sing,
                r_low,
                f"{r_sing}_id",
                f"{r_low}_id",
                f"{r_sing}id",
                f"{r_low}id",
            }
            if r_pk_low != "id":
                expected_fk_names.add(r_pk_low)

            for col in left_schema.columns:
                c_low = col.name.lower()
                if col.name == left_schema.primary_key or c_low == "id":
                    continue
                if c_low in expected_fk_names and _type_family(col.duckdb_type) == _type_family(right_pk_col.duckdb_type):
                    edge_key = f"{left_name}->{right_name}"
                    if edge_key not in joins:
                        joins[edge_key] = f'"{left_name}"."{col.name}" = "{right_name}"."{right_pk}"'
                    break
    return joins


def _fetch_low_cardinality_samples(
    conn: duckdb.DuckDBPyConnection,
    table_name: str,
    columns: Sequence[Tuple[str, str, bool]],
    *,
    max_distinct: int = 15,
) -> Dict[str, Tuple[str, ...]]:
    """Use DuckDB SUMMARIZE to discover low-cardinality text categories without hardcoding."""
    quoted_table = '"' + table_name.replace('"', '""') + '"'
    approx_map: Dict[str, int] = {}
    try:
        summary_rows = conn.execute(f"SUMMARIZE {quoted_table}").fetchall()
        desc_cols = [d[0] for d in (conn.description or ())]
        name_idx = desc_cols.index("column_name") if "column_name" in desc_cols else 0
        uniq_idx = desc_cols.index("approx_unique") if "approx_unique" in desc_cols else 3
        for row in summary_rows:
            cname = str(row[name_idx])
            try:
                approx_map[cname] = int(row[uniq_idx]) if row[uniq_idx] is not None else 999999
            except (TypeError, ValueError):
                approx_map[cname] = 999999
    except duckdb.Error:
        approx_map = {}

    samples: Dict[str, Tuple[str, ...]] = {}
    for col_name, col_type, _nullable in columns:
        if not _is_text_type(col_type):
            continue
        low_col = col_name.lower()
        if low_col == "id" or low_col.endswith("_id") or "uuid" in low_col:
            continue
        approx_uniq = approx_map.get(col_name)
        if approx_uniq is not None and (approx_uniq <= 0 or approx_uniq > max_distinct):
            continue
        quoted_col = '"' + col_name.replace('"', '""') + '"'
        try:
            if approx_uniq is None:
                cnt_row = conn.execute(f"SELECT COUNT(DISTINCT {quoted_col}) FROM {quoted_table}").fetchone()
                distinct_cnt = int(cnt_row[0]) if cnt_row else 999999
                if distinct_cnt <= 0 or distinct_cnt > max_distinct:
                    continue
            distinct_rows = conn.execute(
                f"SELECT DISTINCT {quoted_col} FROM {quoted_table} "
                f"WHERE {quoted_col} IS NOT NULL ORDER BY 1 LIMIT {max_distinct}"
            ).fetchall()
            values = tuple(str(r[0]) for r in distinct_rows if r[0] is not None and str(r[0]).strip())
            if 0 < len(values) <= max_distinct:
                # Avoid leaking long free-form strings or ID-like UUID values as category enums.
                if all(len(v) <= 64 and not re.fullmatch(r"[0-9a-fA-F-]{32,36}", v) for v in values):
                    samples[col_name] = values
        except duckdb.Error:
            continue
    return samples


def load_semantic_spec(spec_path: str | Path) -> Dict[str, Any]:
    """Load an optional external JSON or YAML semantic catalog specification."""
    path = Path(spec_path)
    if not path.is_file():
        raise FileNotFoundError(f"Semantic spec file not found: {path}")
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            yaml_mod = importlib.import_module("yaml")
            data = yaml_mod.safe_load(raw_text)
        except ModuleNotFoundError as exc:
            raise RuntimeError("PyYAML is required to load YAML semantic specs.") from exc
    else:
        data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Semantic spec must be a JSON/YAML object: {path}")
    return data


_DICT_TABLE_COL_NAMES = frozenset({"table", "table_name", "entity", "dataset", "relation"})
_DICT_FIELD_COL_NAMES = frozenset({"field", "field_name", "column", "column_name", "col", "attribute", "attr"})
_DICT_DESC_COL_NAMES = frozenset({"description", "definition", "meaning", "notes", "comment", "doc", "summary"})


def _discover_dictionary_metadata(
    conn: duckdb.DuckDBPyConnection,
    raw_meta: Mapping[str, Tuple[int, List[Tuple[str, str, bool]]]],
) -> Tuple[Tuple[str, ...], Dict[str, str], Dict[Tuple[str, str], str], Dict[str, str]]:
    """
    Auto-detect any small metadata/data-dictionary table dynamically by inspecting column roles
    (field/column + description/definition, plus optional table column) and matching its entries
    against reflected catalog tables/columns. Returns:
    (dictionary_table_names, table_notes, {(table_low, col_low): desc}, {col_low: desc}).
    """
    all_table_lows = {t.lower() for t in raw_meta}
    all_col_lows = {
        c_name.lower()
        for _cnt, cols in raw_meta.values()
        for c_name, _ctype, _null in cols
    }

    dict_tables: list[str] = []
    table_notes: Dict[str, str] = {}
    scoped_col_descs: Dict[Tuple[str, str], str] = {}
    global_col_descs: Dict[str, str] = {}

    for tname, (row_count, cols) in raw_meta.items():
        if row_count <= 0 or row_count > 500:
            continue
        text_cols = [cname for cname, ctype, _null in cols if _is_text_type(ctype)]
        if len(text_cols) < 2:
            continue

        field_col = next((c for c in text_cols if c.lower() in _DICT_FIELD_COL_NAMES), None)
        desc_col = next((c for c in text_cols if c.lower() in _DICT_DESC_COL_NAMES), None)
        table_col = next((c for c in text_cols if c.lower() in _DICT_TABLE_COL_NAMES), None)
        if not field_col or not desc_col or field_col == desc_col:
            continue

        q_table = '"' + tname.replace('"', '""') + '"'
        q_field = '"' + field_col.replace('"', '""') + '"'
        q_desc = '"' + desc_col.replace('"', '""') + '"'
        try:
            if table_col:
                q_tcol = '"' + table_col.replace('"', '""') + '"'
                rows = conn.execute(f"SELECT {q_tcol}, {q_field}, {q_desc} FROM {q_table}").fetchall()
            else:
                rows = [(None, r[0], r[1]) for r in conn.execute(f"SELECT {q_field}, {q_desc} FROM {q_table}").fetchall()]
        except duckdb.Error:
            continue

        matched_entries = 0
        temp_notes: Dict[str, str] = {}
        temp_scoped: Dict[Tuple[str, str], str] = {}
        temp_global: Dict[str, str] = {}

        for raw_t, raw_f, raw_d in rows:
            desc_val = str(raw_d).strip() if raw_d is not None else ""
            if not desc_val:
                continue
            t_low = str(raw_t).strip().lower() if raw_t is not None else ""
            f_low = str(raw_f).strip().lower() if raw_f is not None else ""
            if t_low and not f_low and t_low in all_table_lows:
                temp_notes[t_low] = desc_val
                matched_entries += 1
            elif f_low and f_low in all_col_lows:
                if t_low and t_low in all_table_lows:
                    temp_scoped[(t_low, f_low)] = desc_val
                else:
                    temp_global[f_low] = desc_val
                matched_entries += 1

        if matched_entries > 0:
            dict_tables.append(tname)
            table_notes.update(temp_notes)
            scoped_col_descs.update(temp_scoped)
            global_col_descs.update(temp_global)

    return tuple(dict_tables), table_notes, scoped_col_descs, global_col_descs


def inspect_duckdb_catalog(
    conn: duckdb.DuckDBPyConnection,
    *,
    semantic_spec: Mapping[str, Any] | None = None,
    semantic_spec_path: str | Path | None = None,
    sample_categories: bool = True,
    max_distinct_samples: int = 15,
) -> DatabaseCatalog:
    """
    Dynamically reflect tables, columns, datatypes, row counts, categorical values,
    auto-discovered dictionary descriptions, and probable foreign-key joins from DuckDB.
    """
    spec: Dict[str, Any] = dict(semantic_spec or {})
    if semantic_spec_path is not None:
        spec.update(load_semantic_spec(semantic_spec_path))

    spec_tables = spec.get("tables", {}) if isinstance(spec.get("tables"), Mapping) else {}
    spec_joins = spec.get("joins", {}) if isinstance(spec.get("joins"), Mapping) else {}
    spec_metrics = spec.get("metrics", {}) if isinstance(spec.get("metrics"), Mapping) else {}

    table_rows = conn.execute("SHOW TABLES").fetchall()
    table_names = sorted(str(r[0]) for r in table_rows)

    raw_meta: Dict[str, Tuple[int, List[Tuple[str, str, bool]]]] = {}
    for table_name in table_names:
        quoted_table = '"' + table_name.replace('"', '""') + '"'
        desc_rows = conn.execute(f"DESCRIBE {quoted_table}").fetchall()
        raw_cols: list[Tuple[str, str, bool]] = []
        for row in desc_rows:
            col_name = str(row[0])
            col_type = str(row[1])
            nullable = str(row[2]).upper() != "NO" if len(row) > 2 and row[2] is not None else True
            raw_cols.append((col_name, col_type, nullable))
        cnt_res = conn.execute(f"SELECT COUNT(*) FROM {quoted_table}").fetchone()
        row_count = int(cnt_res[0]) if cnt_res else 0
        raw_meta[table_name] = (row_count, raw_cols)

    dict_tables, dict_table_notes, scoped_col_descs, global_col_descs = _discover_dictionary_metadata(conn, raw_meta)

    tables: Dict[str, TableSchema] = {}
    for table_name in table_names:
        row_count, raw_cols = raw_meta[table_name]
        samples = (
            _fetch_low_cardinality_samples(conn, table_name, raw_cols, max_distinct=max_distinct_samples)
            if sample_categories and table_name not in dict_tables
            else {}
        )

        t_meta = spec_tables.get(table_name, {}) if isinstance(spec_tables.get(table_name), Mapping) else {}
        col_descriptions = t_meta.get("columns", {}) if isinstance(t_meta.get("columns"), Mapping) else {}

        def _col_desc(cname: str) -> str:
            explicit = str(col_descriptions.get(cname, "")).strip()
            if explicit:
                return explicit
            return (
                scoped_col_descs.get((table_name.lower(), cname.lower()))
                or global_col_descs.get(cname.lower())
                or ""
            )

        col_specs = tuple(
            ColumnSpec(
                name=cname,
                duckdb_type=ctype,
                nullable=nullable,
                description=_col_desc(cname),
                sample_values=samples.get(cname, ()),
            )
            for cname, ctype, nullable in raw_cols
        )

        explicit_pk = t_meta.get("primary_key") if isinstance(t_meta.get("primary_key"), str) else None
        inferred_pk = explicit_pk or _infer_primary_key(table_name, col_specs)
        table_notes = (
            str(t_meta.get("notes", "")).strip()
            or dict_table_notes.get(table_name.lower(), "")
        )

        tables[table_name] = TableSchema(
            name=table_name,
            primary_key=inferred_pk,
            columns=col_specs,
            row_count=row_count,
            notes=table_notes,
        )

    inferred_joins = _infer_joins(tables)
    for k, v in spec_joins.items():
        if isinstance(k, str) and isinstance(v, str):
            inferred_joins[k] = v

    metrics = {str(k): str(v) for k, v in spec_metrics.items()}
    return DatabaseCatalog(
        tables=tables,
        inferred_joins=inferred_joins,
        dialect_rules=dict(UNIVERSAL_DIALECT_RULES),
        metric_definitions=metrics,
        dictionary_tables=dict_tables,
    )


def resolve_dataset_dir(
    explicit_dir: str | Path | None = None,
    *,
    exclude_stems: Sequence[str] = (),
) -> Path:
    """Locate a directory containing Parquet or CSV datasets without assuming fixed table names."""
    candidates: list[Path] = []
    if explicit_dir is not None:
        candidates.append(Path(explicit_dir))
    env_dir = os.getenv("DSAI_DATASET_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    repo_root = Path(__file__).resolve().parents[2]
    candidates.extend([
        repo_root / "tests" / "evals",
        repo_root / "tests" / "eval",
        repo_root / "data",
        repo_root / "shared-data",
        Path.home() / "Downloads",
    ])
    excluded = {s.lower() for s in exclude_stems}
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        has_data = any(
            p.is_file()
            and p.suffix.lower() in {".parquet", ".csv"}
            and p.stem.lower() not in excluded
            for p in candidate.iterdir()
        )
        if has_data:
            return candidate
    raise FileNotFoundError(
        "Could not locate a dataset directory containing CSV or Parquet files. "
        "Set DSAI_DATASET_DIR or pass explicit_dir."
    )


def load_directory_into_duckdb(
    conn: duckdb.DuckDBPyConnection,
    data_dir: str | Path | None = None,
    *,
    exclude_stems: Sequence[str] = (),
    materialize: bool = True,
) -> Path:
    """Discover and load all Parquet (preferred) or CSV files in a directory into DuckDB in UTC."""
    try:
        conn.execute("SET TimeZone = 'UTC'")
    except duckdb.Error:
        pass

    base = resolve_dataset_dir(data_dir, exclude_stems=exclude_stems)
    excluded = {s.lower() for s in exclude_stems}
    verb = "TABLE" if materialize else "VIEW"

    discovered: Dict[str, Path] = {}
    for file_path in sorted(base.iterdir()):
        if not file_path.is_file():
            continue
        suffix = file_path.suffix.lower()
        stem = file_path.stem
        if stem.lower() in excluded or suffix not in {".parquet", ".csv"}:
            continue
        # Prefer Parquet over CSV when both exist for the same table stem.
        if stem not in discovered or suffix == ".parquet":
            discovered[stem] = file_path

    for table_name, file_path in sorted(discovered.items()):
        norm = str(file_path).replace("\\", "/").replace("'", "''")
        reader = (
            f"read_parquet('{norm}')"
            if file_path.suffix.lower() == ".parquet"
            else f"read_csv_auto('{norm}', header=true)"
        )
        quoted_table = '"' + table_name.replace('"', '""') + '"'
        conn.execute(f"CREATE OR REPLACE {verb} {quoted_table} AS SELECT * FROM {reader}")
    return base
