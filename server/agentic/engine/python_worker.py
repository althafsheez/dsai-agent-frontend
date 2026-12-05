"""Persistent warm Python worker pool with zero-copy DuckDB hand-off and self-correcting wrappers."""

from __future__ import annotations

import builtins
import ctypes
import io
import os
import queue
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from agentic.context.contracts.schema_contract import SchemaContract
    from agentic.engine.duckdb_engine import DuckDBEngine


class WarmPythonWorker:
    """
    Persistent local Python execution session with warm state, standardized
    `/workspace/data/*.parquet` path mirroring, zero-copy DuckDB DataFrame hand-off,
    self-correcting KeyError/FileNotFoundError wrapper, and hard timeout protection.
    """

    def __init__(self, default_timeout: float = 3.0):
        self.default_timeout = default_timeout
        self._globals: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._mount_map: Dict[str, str] = {}
        self._schema_contract: Optional[SchemaContract] = None
        self._duckdb_engine: Optional[DuckDBEngine] = None
        self._init_warm_state()

    def _resolve_mount_path(self, raw_path: Any) -> Any:
        if not isinstance(raw_path, (str, os.PathLike)):
            return raw_path
        text = str(raw_path).replace("\\", "/")
        if text in self._mount_map:
            return self._mount_map[text]
        # Match by filename stem if a caller passed an unprefixed or .csv path for a mounted Parquet file.
        stem = Path(text).stem.lower()
        canonical = f"/workspace/data/{stem}.parquet"
        if not os.path.exists(text) and canonical in self._mount_map:
            return self._mount_map[canonical]
        return raw_path

    def _init_warm_state(self) -> None:
        """Pre-populate warm namespace with standard data science libraries and mount-aware readers."""
        warm_code = """
import sys
import math
import json
try:
    import pandas as pd
except ImportError:
    pd = None
try:
    import numpy as np
except ImportError:
    np = None
try:
    import pyarrow as pa
except ImportError:
    pa = None
try:
    import scipy
    import scipy.stats as stats
except ImportError:
    scipy = None
    stats = None
"""
        self._globals = {
            "__name__": "__main__",
            "__builtins__": __builtins__,
        }
        try:
            exec(warm_code, self._globals)
        except Exception:
            pass
        self._install_wrappers()

    def _install_wrappers(self) -> None:
        pd_mod = self._globals.get("pd")
        if pd_mod is not None:
            orig_read_parquet = getattr(pd_mod, "_orig_read_parquet", pd_mod.read_parquet)
            orig_read_csv = getattr(pd_mod, "_orig_read_csv", pd_mod.read_csv)
            pd_mod._orig_read_parquet = orig_read_parquet
            pd_mod._orig_read_csv = orig_read_csv
            worker = self

            def safe_read_parquet(path, *args, **kwargs):
                return orig_read_parquet(worker._resolve_mount_path(path), *args, **kwargs)

            def safe_read_csv(path, *args, **kwargs):
                resolved = worker._resolve_mount_path(path)
                if isinstance(resolved, str) and resolved.lower().endswith(".parquet"):
                    return orig_read_parquet(resolved)
                return orig_read_csv(resolved, *args, **kwargs)

            # Bind wrapped pandas proxy so reads resolve /workspace/data/*.parquet automatically.
            self._globals["read_parquet"] = safe_read_parquet
            self._globals["read_csv"] = safe_read_csv
            pd_mod.read_parquet = safe_read_parquet
            pd_mod.read_csv = safe_read_csv

        self._bind_duckdb_helpers()

    def _bind_duckdb_helpers(self) -> None:
        engine = self._duckdb_engine

        def sql_to_df(sql: str):
            if engine is None:
                raise RuntimeError("No in-process DuckDB engine is attached to this worker.")
            return engine.query_to_df(sql)

        def sql_to_arrow(sql: str):
            if engine is None:
                raise RuntimeError("No in-process DuckDB engine is attached to this worker.")
            return engine.query_to_arrow(sql)

        self._globals["sql_to_df"] = sql_to_df
        self._globals["sql_to_arrow"] = sql_to_arrow
        self._globals["WORKSPACE_MOUNTS"] = dict(self._mount_map)

    def attach_duckdb(self, duckdb_engine: DuckDBEngine) -> None:
        """Bind a warm DuckDBEngine for zero-copy DataFrame/Arrow hand-offs."""
        with self._lock:
            self._duckdb_engine = duckdb_engine
            self._bind_duckdb_helpers()

    def register_mount(self, virtual_path: str, local_path: str) -> None:
        """Mirror a local Parquet file under a standardized mount point (e.g. /workspace/data/<name>.parquet)."""
        with self._lock:
            self._mount_map[virtual_path.replace("\\", "/")] = local_path.replace("\\", "/")
            self._globals["WORKSPACE_MOUNTS"] = dict(self._mount_map)

    def register_schema_contract(self, contract: SchemaContract) -> None:
        """Register all contract tables under `/workspace/data/<table_name>.parquet` and store alias metadata."""
        with self._lock:
            self._schema_contract = contract
            for table in contract.tables:
                if table.parquet_path:
                    self._mount_map[table.sandbox_mount_path] = table.parquet_path.replace("\\", "/")
                    self._mount_map[f"/workspace/data/{table.table_name}.parquet"] = table.parquet_path.replace("\\", "/")
            self._globals["WORKSPACE_MOUNTS"] = dict(self._mount_map)

    def reset(self) -> None:
        """Reset the execution session back to clean warm state while keeping engine/mount bindings."""
        with self._lock:
            self._init_warm_state()

    def _run_once(self, code: str, timeout_val: float) -> Dict[str, Any]:
        start_time = time.perf_counter()
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        worker_thread_id: Optional[int] = None
        thread_id_event = threading.Event()

        orig_stdout = sys.stdout
        orig_stderr = sys.stderr
        captured_exc: list[BaseException] = []

        def _target() -> None:
            nonlocal worker_thread_id
            worker_thread_id = threading.get_ident()
            thread_id_event.set()

            with self._lock:
                sys.stdout = stdout_buf
                sys.stderr = stderr_buf
                try:
                    compiled = compile(code, "<agentic-worker>", "exec")
                    exec(compiled, self._globals)
                except BaseException as exc:
                    captured_exc.append(exc)
                    traceback.print_exc(file=stderr_buf)
                finally:
                    sys.stdout = orig_stdout
                    sys.stderr = orig_stderr

        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(_target)
        thread_id_event.wait(timeout=0.1)

        try:
            future.result(timeout=timeout_val)
            elapsed_ms = round((time.perf_counter() - start_time) * 1000, 3)
            executor.shutdown(wait=False)
            err = stderr_buf.getvalue()
            exc_obj = captured_exc[0] if captured_exc else None
            return {
                "stdout": stdout_buf.getvalue(),
                "stderr": err,
                "execution_time_ms": elapsed_ms,
                "error": err if err.strip() else None,
                "error_type": type(exc_obj).__name__ if exc_obj else None,
                "error_obj": exc_obj,
                "timed_out": False,
            }
        except TimeoutError:
            elapsed_ms = round((time.perf_counter() - start_time) * 1000, 3)
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            if worker_thread_id is not None:
                try:
                    ctypes.pythonapi.PyThreadState_SetAsyncExc(
                        ctypes.c_ulong(worker_thread_id),
                        ctypes.py_object(TimeoutError),
                    )
                except Exception:
                    pass
            executor.shutdown(wait=False, cancel_futures=True)
            return {
                "stdout": stdout_buf.getvalue(),
                "stderr": stderr_buf.getvalue(),
                "execution_time_ms": elapsed_ms,
                "error": f"Execution timed out after {timeout_val} seconds",
                "error_type": "TimeoutError",
                "error_obj": None,
                "timed_out": True,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start_time) * 1000, 3)
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            executor.shutdown(wait=False)
            return {
                "stdout": stdout_buf.getvalue(),
                "stderr": stderr_buf.getvalue(),
                "execution_time_ms": elapsed_ms,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "error_obj": exc,
                "timed_out": False,
            }
        finally:
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr

    def _try_self_correct(self, code: str, exc: BaseException) -> tuple[str | None, str | None]:
        """
        Attempt deterministic self-correction for KeyError and FileNotFoundError
        using active DataFrame columns, SchemaContract aliases, and `/workspace/data` mounts.
        """
        if isinstance(exc, KeyError):
            missing = str(exc.args[0]) if exc.args else str(exc)
            candidate_cols: dict[str, str] = {}
            # 1. Inspect active DataFrames in worker globals.
            for val in self._globals.values():
                cols = getattr(val, "columns", None)
                if cols is not None:
                    for c in cols:
                        cs = str(c)
                        candidate_cols.setdefault(cs.lower(), cs)
                        candidate_cols.setdefault(re.sub(r"[^a-z0-9]+", "_", cs.lower()).strip("_"), cs)
            # 2. Inspect SchemaContract alias maps.
            if self._schema_contract is not None:
                for table in self._schema_contract.tables:
                    resolved = table.resolve_column(missing)
                    if resolved:
                        candidate_cols.setdefault(missing.lower(), resolved)
            target = candidate_cols.get(missing.lower()) or candidate_cols.get(
                re.sub(r"[^a-z0-9]+", "_", missing.lower()).strip("_")
            )
            if target and target != missing:
                patched = code.replace(f"'{missing}'", f"'{target}'").replace(f'"{missing}"', f'"{target}"')
                if patched != code:
                    return patched, f"Auto-corrected column key '{missing}' -> '{target}'"
            available = sorted(set(candidate_cols.values()))
            return None, f"KeyError: Column '{missing}' not found. Available columns: {available}"

        if isinstance(exc, FileNotFoundError):
            missing_file = str(getattr(exc, "filename", "") or exc)
            stem = Path(missing_file).stem.lower()
            for virtual_path in self._mount_map:
                if Path(virtual_path).stem.lower() == stem:
                    patched = code.replace(missing_file, virtual_path)
                    if virtual_path.endswith(".parquet") and not missing_file.lower().endswith(".parquet"):
                        patched = patched.replace("read_csv(", "read_parquet(")
                    if patched != code:
                        return patched, f"Auto-corrected file path '{missing_file}' -> '{virtual_path}'"
            available_mounts = sorted(set(self._mount_map.keys()))
            return None, f"FileNotFoundError: '{missing_file}' not found. Available workspace mounts: {available_mounts}"

        return None, None

    def execute(
        self,
        code: str,
        timeout: Optional[float] = None,
        *,
        sql: Optional[str] = None,
        duckdb_engine: Optional[DuckDBEngine] = None,
    ) -> Dict[str, Any]:
        """
        Execute Python code in the persistent warm session.
        If `sql` is provided, performs a zero-copy DuckDB `.df()` hand-off into `df` first.
        Wraps execution with self-correcting KeyError and FileNotFoundError handling.
        """
        timeout_val = timeout if timeout is not None else self.default_timeout
        engine = duckdb_engine or self._duckdb_engine
        handoff_ms = 0.0

        if sql and engine is not None:
            t_handoff = time.perf_counter()
            try:
                df_result = engine.query_to_df(sql)
                with self._lock:
                    self._globals["df"] = df_result
                handoff_ms = round((time.perf_counter() - t_handoff) * 1000, 3)
            except Exception as exc:
                return {
                    "stdout": "",
                    "stderr": str(exc),
                    "execution_time_ms": round((time.perf_counter() - t_handoff) * 1000, 3),
                    "handoff_time_ms": 0.0,
                    "error": f"SQL hand-off failed: {exc}",
                    "timed_out": False,
                    "self_corrected": False,
                }

        res = self._run_once(code, timeout_val)
        correction_note: str | None = None
        if res.get("error_obj") is not None and not res.get("timed_out"):
            patched_code, note = self._try_self_correct(code, res["error_obj"])
            if patched_code is not None:
                retry_res = self._run_once(patched_code, timeout_val)
                retry_res["self_corrected"] = True
                retry_res["correction_note"] = note
                retry_res["handoff_time_ms"] = handoff_ms
                retry_res.pop("error_obj", None)
                return retry_res
            if note:
                correction_note = note

        res.pop("error_obj", None)
        if correction_note and res.get("error"):
            res["error"] = f"{correction_note}\n{res['error']}"
        res["self_corrected"] = False
        res["correction_note"] = correction_note
        res["handoff_time_ms"] = handoff_ms
        return res


class WarmPythonWorkerPool:
    """Thread-safe pool of pre-warmed WarmPythonWorker instances to eliminate spin-up overhead."""

    def __init__(self, pool_size: int = 2, default_timeout: float = 3.0):
        self._pool_size = max(1, pool_size)
        self._default_timeout = default_timeout
        self._pool: queue.LifoQueue[WarmPythonWorker] = queue.LifoQueue(maxsize=self._pool_size)
        for _ in range(self._pool_size):
            self._pool.put(WarmPythonWorker(default_timeout=default_timeout))

    def acquire(self) -> WarmPythonWorker:
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            return WarmPythonWorker(default_timeout=self._default_timeout)

    def release(self, worker: WarmPythonWorker) -> None:
        try:
            self._pool.put_nowait(worker)
        except queue.Full:
            pass

    def execute(
        self,
        code: str,
        *,
        timeout: Optional[float] = None,
        sql: Optional[str] = None,
        duckdb_engine: Optional[DuckDBEngine] = None,
        schema_contract: Optional[SchemaContract] = None,
    ) -> Dict[str, Any]:
        worker = self.acquire()
        try:
            if duckdb_engine is not None:
                worker.attach_duckdb(duckdb_engine)
            if schema_contract is not None:
                worker.register_schema_contract(schema_contract)
            return worker.execute(code, timeout=timeout, sql=sql, duckdb_engine=duckdb_engine)
        finally:
            self.release(worker)
