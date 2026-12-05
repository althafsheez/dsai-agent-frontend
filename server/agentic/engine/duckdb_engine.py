"""Thread-safe, persistent in-process DuckDB engine backed by Snappy Parquet views."""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Optional, Tuple

import duckdb

from agentic.context.contracts.schema_contract import (
    ISO_TIMESTAMP_RE,
    ColumnContract,
    SchemaContract,
    TableContract,
    build_schema_contract,
)
from agentic.engine.ingestion import (
    HeaderNormalizationResult,
    convert_file_to_parquet,
    normalize_column_name,
    normalize_headers,
    sanitize_table_name,
)


_READ_ONLY_HEAD = re.compile(r"^\s*(?:select|with)\b", re.IGNORECASE)
_MUTATING_SQL = re.compile(
    r"\b(?:insert|update|delete|drop|alter|attach|detach|copy|install|load|pragma|call|create|replace|truncate|merge|grant|revoke|vacuum)\b",
    re.IGNORECASE,
)


def validate_read_only_sql(sql: str) -> str:
    """Validate that a SQL statement is a single read-only SELECT or WITH CTE query."""
    cleaned = str(sql or "").strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise ValueError("SQL query cannot be empty.")
    if ";" in cleaned:
        raise ValueError("Only one read-only SELECT query is allowed.")
    if not _READ_ONLY_HEAD.match(cleaned) or _MUTATING_SQL.search(cleaned):
        raise ValueError("Only one read-only SELECT query is allowed.")
    return cleaned


class DuckDBEngine:
    """
    Thread-safe in-process DuckDB query engine for sub-20ms analytical queries
    over Snappy-compressed Parquet views and zero-copy DataFrame/Arrow hand-offs.
    """

    def __init__(self, database: str = ":memory:", cache_dir: str | None = None):
        self.conn = duckdb.connect(database=database)
        try:
            self.conn.execute("SET enable_object_cache=true")
        except Exception:
            pass
        self._lock = threading.RLock()
        self._cache_dir = Path(cache_dir) if cache_dir else Path(tempfile.mkdtemp(prefix="dsai_duckdb_"))
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._tables: Dict[str, TableContract] = {}
        self._contract: SchemaContract = SchemaContract(tables=(), join_paths=())

    def _refresh_contract(self) -> SchemaContract:
        # Exclude legacy 'dataset' alias when distinct named tables are also registered unless it is the only table.
        named_tables = [t for name, t in self._tables.items() if name != "dataset"]
        tables = named_tables if named_tables else list(self._tables.values())
        self._contract = build_schema_contract(tables)
        return self._contract

    def get_schema_contract(self) -> SchemaContract:
        with self._lock:
            return self._contract

    def list_tables(self) -> List[str]:
        with self._lock:
            return sorted(self._tables.keys())

    def _inspect_view(
        self,
        table_name: str,
        parquet_path: str,
        original_filename: str,
        headers: HeaderNormalizationResult | None = None,
        resource_id: str | None = None,
        sandbox_mount_path: str | None = None,
    ) -> TableContract:
        desc = self.conn.execute(f'DESCRIBE "{table_name}"').fetchall()
        row_count_row = self.conn.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()
        row_count = int(row_count_row[0]) if row_count_row else 0

        raw_cols = [str(row[0]) for row in desc]
        resolved_headers = headers or normalize_headers(raw_cols)
        columns: list[ColumnContract] = []

        # Sample up to 5 rows once to detect ISO-8601 timestamp strings stored as VARCHAR.
        varchar_indices = [idx for idx, row in enumerate(desc) if str(row[1]).upper() in {"VARCHAR", "TEXT", "STRING"}]
        iso_cols: set[str] = set()
        if varchar_indices and row_count > 0:
            col_select = ", ".join(f'"{desc[idx][0]}"' for idx in varchar_indices)
            samples = self.conn.execute(f'SELECT {col_select} FROM "{table_name}" LIMIT 10').fetchall()
            for pos, idx in enumerate(varchar_indices):
                col_name = str(desc[idx][0])
                values = [str(row[pos]).strip() for row in samples if row[pos] is not None and str(row[pos]).strip()]
                if values and all(ISO_TIMESTAMP_RE.match(val) for val in values):
                    iso_cols.add(col_name)

        for row in desc:
            col_name = str(row[0])
            col_type = str(row[1])
            norm_name = normalize_column_name(col_name)
            display_name = resolved_headers.display_map.get(col_name, col_name)
            is_key = norm_name == "id" or norm_name.endswith("_id") or col_name in {"PATIENT", "ENCOUNTER", "PAYER", "ORGANIZATION"}
            columns.append(
                ColumnContract(
                    name=col_name,
                    normalized_name=norm_name,
                    display_name=display_name,
                    duckdb_type=col_type,
                    is_key_candidate=is_key,
                    is_iso_timestamp=col_name in iso_cols,
                )
            )

        clean_mount = sandbox_mount_path or f"/workspace/data/{sanitize_table_name(original_filename)}.parquet"
        return TableContract(
            table_name=table_name,
            original_filename=original_filename,
            parquet_path=parquet_path,
            sandbox_mount_path=clean_mount,
            columns=tuple(columns),
            alias_map=MappingProxyType(dict(resolved_headers.alias_map)),
            row_count=row_count,
            resource_id=resource_id,
        )

    def register_parquet_view(
        self,
        parquet_path: str,
        table_name: str,
        *,
        original_filename: str | None = None,
        headers: HeaderNormalizationResult | None = None,
        resource_id: str | None = None,
        sandbox_mount_path: str | None = None,
    ) -> Dict[str, Any]:
        """Register a Snappy Parquet file as a clean DuckDB view without loading raw CSV."""
        start = time.perf_counter()
        norm_path = str(parquet_path).replace("\\", "/")
        escaped_path = norm_path.replace("'", "''")
        clean_name = table_name if table_name == "dataset" else sanitize_table_name(table_name)
        try:
            with self._lock:
                self.conn.execute(
                    f'CREATE OR REPLACE VIEW "{clean_name}" AS SELECT * FROM read_parquet(\'{escaped_path}\')'
                )
                contract = self._inspect_view(
                    clean_name,
                    parquet_path=norm_path,
                    original_filename=original_filename or Path(parquet_path).name,
                    headers=headers,
                    resource_id=resource_id,
                    sandbox_mount_path=sandbox_mount_path,
                )
                self._tables[clean_name] = contract
                self._refresh_contract()
            elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
            return {
                "table_name": clean_name,
                "parquet_path": norm_path,
                "sandbox_mount_path": contract.sandbox_mount_path,
                "row_count": contract.row_count,
                "schema": [
                    {"column_name": c.name, "column_type": c.duckdb_type, "normalized_name": c.normalized_name}
                    for c in contract.columns
                ],
                "execution_time_ms": elapsed_ms,
                "error": None,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
            return {
                "table_name": clean_name,
                "parquet_path": norm_path,
                "schema": [],
                "execution_time_ms": elapsed_ms,
                "error": str(exc),
            }

    def register_dataset(
        self,
        file_path: str,
        table_name: str | None = "dataset",
        *,
        resource_id: str | None = None,
        use_snake_case: bool = False,
        alias_table_name: str | None = None,
    ) -> Dict[str, Any]:
        """
        Convert a local CSV/TSV/TXT file to Snappy-compressed Parquet (or reuse Parquet)
        and auto-register it as a clean DuckDB view (`CREATE OR REPLACE VIEW ... AS SELECT * FROM read_parquet(...)`).
        """
        start = time.perf_counter()
        src = Path(file_path)
        clean_name = table_name if table_name else sanitize_table_name(src.name)
        ext = src.suffix.lower()

        try:
            if ext == ".parquet":
                headers = None
                parquet_path = str(src)
                res = self.register_parquet_view(
                    parquet_path,
                    clean_name,
                    original_filename=src.name,
                    headers=headers,
                    resource_id=resource_id,
                )
            else:
                target_parquet = str(self._cache_dir / f"{sanitize_table_name(src.name)}.parquet")
                with self._lock:
                    ingested = convert_file_to_parquet(
                        file_path,
                        target_parquet,
                        table_name=sanitize_table_name(src.name),
                        use_snake_case=use_snake_case,
                        conn=self.conn,
                    )
                if not ingested.is_tabular or ingested.error:
                    elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
                    return {
                        "table_name": clean_name,
                        "file_path": file_path,
                        "schema": [],
                        "execution_time_ms": elapsed_ms,
                        "error": ingested.error or "Dataset is not tabular.",
                    }
                parquet_path = ingested.parquet_path
                res = self.register_parquet_view(
                    parquet_path,
                    clean_name,
                    original_filename=src.name,
                    headers=ingested.headers,
                    resource_id=resource_id,
                )

            if alias_table_name and alias_table_name != clean_name and res.get("error") is None:
                self.register_parquet_view(
                    parquet_path,
                    alias_table_name,
                    original_filename=src.name,
                    headers=res_headers if 'res_headers' in locals() else None,
                    resource_id=resource_id,
                )

            res["file_path"] = file_path
            res["execution_time_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return res
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
            return {
                "table_name": clean_name,
                "file_path": file_path,
                "schema": [],
                "execution_time_ms": elapsed_ms,
                "error": str(exc),
            }

    def register_datasets(
        self,
        sources: Iterable[str | Tuple[str, str]],
        *,
        use_snake_case: bool = False,
    ) -> List[Dict[str, Any]]:
        """Batch-register multiple datasets (e.g., 6-table Synthea schema) into clean DuckDB views."""
        results: List[Dict[str, Any]] = []
        for item in sources:
            if isinstance(item, tuple):
                table_name, path = item
            else:
                path = item
                table_name = sanitize_table_name(Path(path).name)
            results.append(self.register_dataset(path, table_name=table_name, use_snake_case=use_snake_case))
        return results

    def get_schema(self, table_name: str = "dataset") -> List[Dict[str, str]]:
        """Retrieve column names and data types for a registered table or view."""
        with self._lock:
            try:
                cursor = self.conn.execute(f'DESCRIBE "{table_name}"')
                cols = cursor.fetchall()
                return [{"column_name": row[0], "column_type": str(row[1])} for row in cols]
            except Exception:
                return []

    def _prepare_sql(self, sql: str, *, read_only: bool = True) -> Tuple[str, List[str]]:
        cleaned = validate_read_only_sql(sql) if read_only else sql.strip()
        if self._contract.tables:
            return self._contract.repair_sql_casings(cleaned)
        return cleaned, []

    def run_query(
        self,
        sql: str,
        max_preview_rows: int = 50,
        *,
        read_only: bool = True,
    ) -> Dict[str, Any]:
        """
        Execute a SQL query against the warm in-process DuckDB session.
        Applies Schema Contract casing verification and returns JSON-serializable rows + timing.
        """
        start = time.perf_counter()
        try:
            prepared_sql, repairs = self._prepare_sql(sql, read_only=read_only)
        except ValueError as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
            return {
                "columns": [],
                "rows": [],
                "row_count": 0,
                "truncated": False,
                "execution_time_ms": elapsed_ms,
                "error": str(exc),
                "repairs": [],
            }

        try:
            with self._lock:
                cursor = self.conn.cursor()
                res = cursor.execute(prepared_sql)
                description = cursor.description
                if description is None:
                    elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
                    return {
                        "columns": [],
                        "rows": [],
                        "row_count": 0,
                        "truncated": False,
                        "execution_time_ms": elapsed_ms,
                        "error": None,
                        "repairs": repairs,
                    }

                columns = [desc[0] for desc in description]
                fetched = res.fetchmany(max_preview_rows + 1)
                truncated = len(fetched) > max_preview_rows
                fetched = fetched[:max_preview_rows]

            serialized_rows: List[Dict[str, Any]] = []
            for row in fetched:
                row_dict: Dict[str, Any] = {}
                for col_name, val in zip(columns, row):
                    if hasattr(val, "isoformat"):
                        row_dict[col_name] = val.isoformat()
                    elif isinstance(val, (int, float, str, bool)) or val is None:
                        row_dict[col_name] = val
                    else:
                        row_dict[col_name] = str(val)
                serialized_rows.append(row_dict)

            elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
            return {
                "columns": columns,
                "rows": serialized_rows,
                "row_count": len(serialized_rows),
                "truncated": truncated,
                "execution_time_ms": elapsed_ms,
                "error": None,
                "repairs": repairs,
                "sql": prepared_sql,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
            return {
                "columns": [],
                "rows": [],
                "row_count": 0,
                "truncated": False,
                "execution_time_ms": elapsed_ms,
                "error": str(exc),
                "repairs": repairs,
                "sql": prepared_sql,
            }

    def query_to_df(self, sql: str, *, read_only: bool = True):
        """Zero-copy fast-path hand-off: execute SQL in DuckDB and return a Pandas DataFrame."""
        prepared_sql, _ = self._prepare_sql(sql, read_only=read_only)
        with self._lock:
            return self.conn.cursor().execute(prepared_sql).df()

    def query_to_arrow(self, sql: str, *, read_only: bool = True):
        """Zero-copy fast-path hand-off: execute SQL in DuckDB and return a PyArrow Table."""
        prepared_sql, _ = self._prepare_sql(sql, read_only=read_only)
        with self._lock:
            return self.conn.cursor().execute(prepared_sql).arrow()

    def close(self) -> None:
        """Close connection to DuckDB."""
        with self._lock:
            try:
                self.conn.close()
            except Exception:
                pass
