"""Vectorized ingestion layer: automatic Snappy Parquet conversion and immutable header normalization."""

from __future__ import annotations

import csv
import io
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence

import duckdb

from agentic.context.contracts.schema_contract import normalize_column_name


TABULAR_TEXT_EXTENSIONS = frozenset({".csv", ".tsv", ".txt"})
PARQUET_EXTENSIONS = frozenset({".parquet"})
INGESTIBLE_EXTENSIONS = TABULAR_TEXT_EXTENSIONS | PARQUET_EXTENSIONS


def sanitize_table_name(filename: str) -> str:
    """Convert an uploaded filename into a clean, SQL-safe lowercase table identifier."""
    stem = Path(filename).stem.strip().lower()
    cleaned = re.sub(r"[^a-z0-9_]+", "_", stem)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return "dataset"
    if cleaned[0].isdigit():
        return f"t_{cleaned}"
    return cleaned


def _dedupe(name: str, used: set[str]) -> str:
    candidate = name
    suffix = 2
    while candidate in used:
        candidate = f"{name}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


@dataclass(frozen=True)
class HeaderNormalizationResult:
    """Immutable column normalization output preserving original display names."""

    display_names: tuple[str, ...]
    clean_names: tuple[str, ...]
    normalized_names: tuple[str, ...]
    alias_map: Mapping[str, str]
    display_map: Mapping[str, str]

    def resolve(self, candidate: str) -> str | None:
        """Resolve any casing, whitespace, display, or snake_case variant to the exact Parquet column."""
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

    def to_metadata(self) -> dict[str, Any]:
        return {
            "display_columns": list(self.display_names),
            "clean_columns": list(self.clean_names),
            "normalized_columns": list(self.normalized_names),
            "column_alias_map": dict(self.alias_map),
            "display_name_map": dict(self.display_map),
        }


def normalize_headers(raw_headers: Sequence[str], *, use_snake_case: bool = False) -> HeaderNormalizationResult:
    """
    Strip extra whitespace, build an immutable alias map (including lowercase/snake_case),
    and preserve original display names in metadata.
    """
    display_names: list[str] = []
    clean_names: list[str] = []
    normalized_names: list[str] = []
    used_clean: set[str] = set()
    used_clean_lower: set[str] = set()
    used_norm: set[str] = set()
    alias_dict: dict[str, str] = {}
    display_dict: dict[str, str] = {}

    for index, raw in enumerate(raw_headers, start=1):
        display = str(raw) if raw is not None else ""
        stripped = re.sub(r"\s+", " ", display).strip() or f"column_{index}"
        norm = _dedupe(normalize_column_name(stripped, index), used_norm)

        if use_snake_case:
            clean = norm
        else:
            # Preserve exact case for Schema Contracts (e.g. Id, PATIENT, PAYER), deduplicating case-insensitively.
            candidate = stripped
            suffix = 2
            while candidate.lower() in used_clean_lower:
                candidate = f"{stripped}_{suffix}"
                suffix += 1
            used_clean.add(candidate)
            used_clean_lower.add(candidate.lower())
            clean = candidate

        display_names.append(display)
        clean_names.append(clean)
        normalized_names.append(norm)
        display_dict[clean] = display.strip() or clean

        # Populate immutable alias lookup from every safe key variant -> exact Parquet column name.
        for key in (clean, clean.lower(), stripped, stripped.lower(), norm, display):
            if key and key not in alias_dict:
                alias_dict[key] = clean

    return HeaderNormalizationResult(
        display_names=tuple(display_names),
        clean_names=tuple(clean_names),
        normalized_names=tuple(normalized_names),
        alias_map=MappingProxyType(alias_dict),
        display_map=MappingProxyType(display_dict),
    )


@dataclass(frozen=True)
class ParquetIngestionResult:
    """Outcome of converting a tabular upload/file to Snappy-compressed Parquet."""

    parquet_path: str
    table_name: str
    row_count: int
    headers: HeaderNormalizationResult
    schema: tuple[dict[str, str], ...]
    conversion_time_ms: float
    is_tabular: bool = True
    parquet_bytes: bytes | None = None
    error: str | None = None


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _is_tabular_txt(content: bytes) -> bool:
    """Heuristic check so unstructured prose .txt files stay plain artifacts."""
    if not content:
        return False
    sample = content[:8192].decode("utf-8-sig", errors="replace")
    lines = [line for line in sample.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    header_line = lines[0]
    for delimiter in (",", "\t", "|", ";"):
        if delimiter in header_line:
            try:
                rows = list(csv.reader(io.StringIO("\n".join(lines[:5])), delimiter=delimiter))
                if len(rows) >= 2 and len(rows[0]) >= 2 and len(rows[1]) == len(rows[0]):
                    return True
            except csv.Error:
                continue
    return False


def convert_file_to_parquet(
    source_path: str,
    dest_parquet_path: str | None = None,
    *,
    table_name: str | None = None,
    use_snake_case: bool = False,
    read_bytes: bool = False,
    conn: duckdb.DuckDBPyConnection | None = None,
) -> ParquetIngestionResult:
    """
    Convert a local CSV, TSV, tabular TXT, or Parquet file into a sanitized
    Snappy-compressed Parquet file with normalized column headers.
    """
    started = time.perf_counter()
    src = Path(source_path)
    ext = src.suffix.lower()
    clean_table = table_name or sanitize_table_name(src.name)

    if not src.exists():
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        empty_headers = normalize_headers(())
        return ParquetIngestionResult(
            parquet_path="",
            table_name=clean_table,
            row_count=0,
            headers=empty_headers,
            schema=(),
            conversion_time_ms=elapsed,
            is_tabular=False,
            error=f"Source file not found: {source_path}",
        )

    if dest_parquet_path is None:
        cache_dir = Path(tempfile.gettempdir()) / "dsai_parquet_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        dest_parquet_path = str(cache_dir / f"{clean_table}.parquet")

    dest = Path(dest_parquet_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    norm_src = str(src).replace("\\", "/")
    norm_dest = str(dest).replace("\\", "/")

    owns_conn = conn is None
    active_conn = conn or duckdb.connect(database=":memory:")
    try:
        if ext == ".parquet":
            reader_expr = f"read_parquet({_quote_literal(norm_src)})"
        elif ext == ".tsv":
            reader_expr = f"read_csv_auto({_quote_literal(norm_src)}, delim='\t', header=true)"
        else:
            # Handle .csv and tabular .txt via DuckDB's vectorized CSV sniffer.
            if ext == ".txt":
                with open(src, "rb") as fh:
                    if not _is_tabular_txt(fh.read(8192)):
                        elapsed = round((time.perf_counter() - started) * 1000, 3)
                        return ParquetIngestionResult(
                            parquet_path="",
                            table_name=clean_table,
                            row_count=0,
                            headers=normalize_headers(()),
                            schema=(),
                            conversion_time_ms=elapsed,
                            is_tabular=False,
                            error="Plain text file is not tabular.",
                        )
            reader_expr = f"read_csv_auto({_quote_literal(norm_src)}, header=true)"

        active_conn.execute(f"CREATE OR REPLACE TEMP VIEW _raw_ingest AS SELECT * FROM {reader_expr}")
        desc = active_conn.execute("DESCRIBE _raw_ingest").fetchall()
        raw_columns = [str(row[0]) for row in desc]
        headers = normalize_headers(raw_columns, use_snake_case=use_snake_case)

        projections = ", ".join(
            f"{_quote_ident(raw)} AS {_quote_ident(clean)}"
            for raw, clean in zip(raw_columns, headers.clean_names, strict=True)
        )
        select_sql = f"SELECT {projections} FROM _raw_ingest" if projections else "SELECT * FROM _raw_ingest"

        # Write atomically via sibling temp path then replace.
        tmp_dest = dest.with_suffix(".parquet.tmp")
        norm_tmp = str(tmp_dest).replace("\\", "/")
        active_conn.execute(f"COPY ({select_sql}) TO {_quote_literal(norm_tmp)} (FORMAT PARQUET, COMPRESSION 'SNAPPY')")
        tmp_dest.replace(dest)

        row_count = int(active_conn.execute(f"SELECT COUNT(*) FROM read_parquet({_quote_literal(norm_dest)})").fetchone()[0])
        parquet_desc = active_conn.execute(f"DESCRIBE SELECT * FROM read_parquet({_quote_literal(norm_dest)})").fetchall()
        schema = tuple({"column_name": str(r[0]), "column_type": str(r[1])} for r in parquet_desc)
        payload = dest.read_bytes() if read_bytes else None
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        return ParquetIngestionResult(
            parquet_path=str(dest),
            table_name=clean_table,
            row_count=row_count,
            headers=headers,
            schema=schema,
            conversion_time_ms=elapsed,
            is_tabular=True,
            parquet_bytes=payload,
        )
    except Exception as exc:
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        return ParquetIngestionResult(
            parquet_path="",
            table_name=clean_table,
            row_count=0,
            headers=normalize_headers(()),
            schema=(),
            conversion_time_ms=elapsed,
            is_tabular=False,
            error=str(exc),
        )
    finally:
        if owns_conn:
            active_conn.close()


def convert_bytes_to_parquet(
    filename: str,
    content: bytes,
    *,
    use_snake_case: bool = False,
) -> ParquetIngestionResult | None:
    """
    Convert uploaded in-memory CSV/TSV/tabular-TXT bytes into Snappy Parquet bytes.
    Returns None when the file is non-tabular or not a convertible text format.
    """
    ext = Path(filename).suffix.lower()
    if ext not in INGESTIBLE_EXTENSIONS:
        return None
    if ext == ".txt" and not _is_tabular_txt(content):
        return None

    with tempfile.TemporaryDirectory(prefix="dsai_ingest_") as tmpdir:
        safe_name = Path(filename).name or "upload.csv"
        src_path = os.path.join(tmpdir, safe_name)
        dest_path = os.path.join(tmpdir, f"{sanitize_table_name(safe_name)}.parquet")
        with open(src_path, "wb") as fh:
            fh.write(content)
        result = convert_file_to_parquet(
            src_path,
            dest_path,
            table_name=sanitize_table_name(safe_name),
            use_snake_case=use_snake_case,
            read_bytes=True,
        )
        if not result.is_tabular or result.error:
            return None
        return result
