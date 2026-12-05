from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from ..engine.duckdb_engine import DuckDBEngine, validate_read_only_sql
from ..engine.ingestion import sanitize_table_name
from ..engine.python_worker import WarmPythonWorkerPool
from ..execution.e2b import E2BSandboxPool, SandboxUnavailable
from ..runtime.contracts import ToolContext, ToolHost
from .registry import ToolDefinition, ToolHandler, ToolRegistry


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


logger = logging.getLogger("agentic.performance")
_UNAVAILABLE_INPUT = "An input resource is missing or unavailable in this chat. Choose an authorized resource from the file inventory."
_TABULAR_EXTS = frozenset({".csv", ".tsv", ".parquet"})


@dataclass
class RunInputs:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    paths: dict[str, str] = field(default_factory=dict)
    closed: bool = False
    uploaded: int = 0
    bytes_uploaded: int = 0
    staging_ms: float = 0


def _resolve_selection(context: ToolContext, resource_ids: list[str]) -> tuple[dict[str, Any], ...]:
    inventory = {file["resource_id"]: file for file in context.input_resources}
    if any(resource_id not in inventory for resource_id in resource_ids):
        raise ValueError(_UNAVAILABLE_INPUT)
    return tuple(inventory[resource_id] for resource_id in dict.fromkeys(resource_ids))


def _python_inputs(arguments: dict[str, Any], context: ToolContext) -> tuple[dict[str, Any], ...]:
    resource_ids = arguments.get("resource_ids", [])
    if not isinstance(resource_ids, list) or any(not isinstance(item, str) or not item for item in resource_ids):
        raise ValueError("resource_ids must be a list of resource IDs from the file inventory.")
    return _resolve_selection(context, resource_ids)


def _file_inputs(arguments: dict[str, Any], context: ToolContext) -> tuple[dict[str, Any], ...]:
    path = arguments.get("path")
    resource_id = arguments.get("resource_id")
    if resource_id is not None:
        if not isinstance(resource_id, str) or not resource_id:
            raise ValueError(_UNAVAILABLE_INPUT)
        files = _resolve_selection(context, [resource_id])
        if path is not None and E2BSandboxPool.safe_input_path(str(path)) != files[0]["path"]:
            raise ValueError("Use resource_id alone, or use the matching sandbox path from the inventory.")
        return files
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Provide resource_id or a sandbox path.")
    safe = E2BSandboxPool.safe_input_path(path)
    if PurePosixPath(safe).is_relative_to("/home/user/inputs") or PurePosixPath(safe).is_relative_to("/workspace/data"):
        files = tuple(
            file for file in context.input_resources
            if file.get("path") == safe or file.get("sandbox_mount_path") == safe
        )
        if len(files) != 1:
            raise ValueError(_UNAVAILABLE_INPUT)
        return files
    return ()


def _lookup_sql(arguments: dict[str, Any]) -> str:
    return validate_read_only_sql(str(arguments.get("sql", "")))


def _is_tabular_resource(file_meta: dict[str, Any]) -> bool:
    name = str(file_meta.get("name", ""))
    ext = Path(name).suffix.lower()
    return ext in _TABULAR_EXTS or (file_meta.get("resource_type") == "dataset" and ext not in {".xlsx", ".xls"})


def _lookup_inputs(arguments: dict[str, Any], context: ToolContext) -> tuple[dict[str, Any], ...]:
    _lookup_sql(arguments)
    if arguments.get("resource_id") is not None or arguments.get("path") is not None:
        return _file_inputs(arguments, context)
    # Multi-table SQL mode: authorize all tabular datasets in the chat/workspace inventory.
    return tuple(file for file in context.input_resources if _is_tabular_resource(file))


def _selected_path(arguments: dict[str, Any], context: ToolContext) -> str:
    if context.input_resources:
        return str(context.input_resources[0]["path"])
    return E2BSandboxPool.safe_input_path(str(arguments["path"]))


def build_tool_registry(
    sandbox_pool: E2BSandboxPool,
    host: ToolHost,
    *,
    tavily_api_key: str | None,
    python_worker_pool: WarmPythonWorkerPool | None = None,
) -> ToolRegistry:
    staged: dict[str, RunInputs] = defaultdict(RunInputs)
    run_duckdb: dict[str, DuckDBEngine] = {}
    run_table_map: dict[str, dict[str, str]] = {}
    worker_pool = python_worker_pool or WarmPythonWorkerPool(pool_size=2, default_timeout=5.0)

    def _ensure_duckdb_loaded(
        context: ToolContext,
        selected_inputs: tuple[dict[str, Any], ...] | None = None,
    ) -> DuckDBEngine:
        engine = run_duckdb.get(context.run_id)
        table_map = run_table_map.get(context.run_id)
        if engine is None or table_map is None:
            engine = DuckDBEngine()
            table_map = {}
            tabular = tuple(file for file in context.input_resources if _is_tabular_resource(file))
            if selected_inputs:
                seen_ids = {f["resource_id"] for f in tabular}
                tabular = tabular + tuple(f for f in selected_inputs if f["resource_id"] not in seen_ids)

            if tabular:
                ids = tuple(f["resource_id"] for f in tabular)
                local_parquets: dict[str, tuple[str, str]] = {}
                resolve_parquet = getattr(host, "resolve_local_parquet_paths", None)
                if callable(resolve_parquet):
                    local_parquets = resolve_parquet(context, ids)

                missing_ids = tuple(rid for rid in ids if rid not in local_parquets)
                raw_sources = host.resolve_inputs(context, missing_ids) if missing_ids else {}

                used_names: set[str] = set()
                for file_meta in tabular:
                    rid = file_meta["resource_id"]
                    base_name = str(file_meta.get("table_name") or sanitize_table_name(str(file_meta.get("name", "dataset"))))
                    tname = base_name
                    suffix = 2
                    while tname in used_names:
                        tname = f"{base_name}_{suffix}"
                        suffix += 1
                    used_names.add(tname)

                    if rid in local_parquets:
                        orig_name, pq_path = local_parquets[rid]
                        reg = engine.register_parquet_view(
                            pq_path,
                            tname,
                            original_filename=orig_name,
                            resource_id=rid,
                            sandbox_mount_path=f"/workspace/data/{tname}.parquet",
                        )
                    elif rid in raw_sources:
                        src = raw_sources[rid]
                        raw_bytes = src.read_bytes()
                        safe_fname = Path(src.filename).name or f"{tname}.csv"
                        temp_path = os.path.join(str(engine._cache_dir), f"{rid}_{safe_fname}")
                        with open(temp_path, "wb") as fh:
                            fh.write(raw_bytes)
                        reg = engine.register_dataset(temp_path, table_name=tname, resource_id=rid)
                    else:
                        continue

                    if reg.get("error") is None:
                        table_map[rid] = reg["table_name"]

                if len(table_map) == 1:
                    only_rid, only_tname = next(iter(table_map.items()))
                    if only_tname != "dataset":
                        only_contract = engine.get_schema_contract().get_table(only_tname)
                        if only_contract is not None:
                            engine.register_parquet_view(
                                only_contract.parquet_path,
                                "dataset",
                                original_filename=only_contract.original_filename,
                                resource_id=only_rid,
                                sandbox_mount_path=only_contract.sandbox_mount_path,
                            )

            run_duckdb[context.run_id] = engine
            run_table_map[context.run_id] = table_map
            contract = engine.get_schema_contract()
            if contract.tables and hasattr(sandbox_pool, "register_run_context"):
                sandbox_pool.register_run_context(context.run_id, schema_contract=contract)

        # If a specific single resource was selected for `lookup_data(..., resource_id=...)`, alias it as `dataset`.
        if selected_inputs and len(selected_inputs) == 1:
            sel_rid = selected_inputs[0]["resource_id"]
            sel_tname = table_map.get(sel_rid)
            if sel_tname and sel_tname != "dataset":
                sel_contract = engine.get_schema_contract().get_table(sel_tname)
                if sel_contract is not None:
                    engine.register_parquet_view(
                        sel_contract.parquet_path,
                        "dataset",
                        original_filename=sel_contract.original_filename,
                        resource_id=sel_rid,
                        sandbox_mount_path=sel_contract.sandbox_mount_path,
                    )

        return engine

    async def prepare(context: ToolContext) -> dict[str, Any]:
        prepared = await host.prepare(context, sandbox_pool.input_path)
        if any(_is_tabular_resource(f) for f in context.input_resources):
            engine = await asyncio.to_thread(_ensure_duckdb_loaded, context)
            contract = engine.get_schema_contract()
            if contract.tables:
                prepared["schema_contract"] = contract.to_dict()
                prepared["schema_prompt"] = contract.to_prompt_snippet()
        return prepared

    async def cleanup(context: ToolContext) -> None:
        engine = run_duckdb.pop(context.run_id, None)
        run_table_map.pop(context.run_id, None)
        if engine is not None:
            engine.close()

        state = staged.get(context.run_id)
        if state is None:
            await sandbox_pool.close(context.run_id)
            return
        async with state.lock:
            state.closed = True
            try:
                await sandbox_pool.close(context.run_id)
            finally:
                logger.info(
                    "e2b_staging_total uploaded=%d bytes=%d duration_ms=%.1f",
                    state.uploaded, state.bytes_uploaded, state.staging_ms,
                )
                staged.pop(context.run_id, None)

    async def ensure_inputs(context: ToolContext, resource_ids: tuple[str, ...]) -> None:
        state = staged[context.run_id]
        async with state.lock:
            if state.closed:
                raise SandboxUnavailable("The run sandbox is closed.")
            # Python can still read files staged by earlier calls, so recheck those IDs too.
            checked_ids = tuple(dict.fromkeys((*state.paths, *resource_ids)))
            if not checked_ids:
                return
            started = time.perf_counter()
            uploaded = total_bytes = 0
            try:
                sources = host.resolve_inputs(context, checked_ids)
                if any(
                    resource_id not in sources or sandbox_pool.input_path(sources[resource_id].filename) != path
                    for resource_id, path in state.paths.items()
                ):
                    await sandbox_pool.close(context.run_id)
                    state.paths.clear()
                    raise ValueError(_UNAVAILABLE_INPUT)
                expected_paths = {file["resource_id"]: file["path"] for file in context.input_resources}
                if any(
                    resource_id not in sources
                    or sandbox_pool.input_path(sources[resource_id].filename) != expected_paths[resource_id]
                    for resource_id in resource_ids
                ):
                    raise ValueError(_UNAVAILABLE_INPUT)
                local_parquets: dict[str, tuple[str, str]] = {}
                resolve_parquet = getattr(host, "resolve_local_parquet_paths", None)
                if getattr(sandbox_pool, "_api_key", None) and callable(resolve_parquet):
                    local_parquets = resolve_parquet(context, resource_ids)
                for resource_id in resource_ids:
                    if resource_id in state.paths:
                        continue
                    source = sources[resource_id]
                    content = await asyncio.to_thread(source.read_bytes)
                    path = await sandbox_pool.upload_input(context.run_id, source.filename, content)
                    if path != expected_paths[resource_id]:
                        await sandbox_pool.close(context.run_id)
                        state.paths.clear()
                        raise SandboxUnavailable("The uploaded path did not match the file inventory.")
                    # Mirror pre-converted Parquet under standardized /workspace/data/<clean_name>.parquet in real sandboxes.
                    if resource_id in local_parquets and hasattr(sandbox_pool, "upload_workspace_parquet"):
                        orig_name, pq_local_path = local_parquets[resource_id]
                        pq_bytes = await asyncio.to_thread(Path(pq_local_path).read_bytes)
                        await sandbox_pool.upload_workspace_parquet(
                            context.run_id, sanitize_table_name(orig_name), pq_bytes,
                        )
                    state.paths[resource_id] = path
                    uploaded += 1
                    total_bytes += len(content)
            finally:
                duration_ms = (time.perf_counter() - started) * 1000
                state.uploaded += uploaded
                state.bytes_uploaded += total_bytes
                state.staging_ms += duration_ms
                logger.info(
                    "e2b_staging requested=%d uploaded=%d bytes=%d duration_ms=%.1f",
                    len(resource_ids), uploaded, total_bytes, duration_ms,
                )

    def with_inputs(handler: ToolHandler) -> ToolHandler:
        async def execute(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
            ids = tuple(file["resource_id"] for file in context.input_resources)
            try:
                await ensure_inputs(context, ids)
            except (SandboxUnavailable, ValueError) as exc:
                return {"error": str(exc)}
            except OSError:
                return {"error": "Could not stage a requested file. Check that the original file is still available."}
            return await handler(arguments, context)

        return execute

    registry = ToolRegistry(prepare=prepare, cleanup=cleanup)

    async def persist_generated(result: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        resources: list[dict[str, Any]] = []
        registration_failures: list[dict[str, str]] = []
        generated_files = result.get("generated_files", [])
        if not generated_files:
            return result
        for generated in generated_files:
            path = str(generated.get("path", ""))
            name = PurePosixPath(path).name
            extension = PurePosixPath(name).suffix.lower()
            if extension not in {".csv", ".parquet", ".xlsx", ".xls", ".png", ".jpg", ".jpeg", ".pdf", ".txt", ".md", ".json", ".py", ".js", ".ts", ".tsx", ".jsx", ".sql", ".html", ".css", ".yaml", ".yml", ".sh", ".r"}:
                continue
            try:
                content = await sandbox_pool.read_output_bytes(context.run_id, path)
                if len(content) > 25 * 1024 * 1024:
                    registration_failures.append({"path": path, "error": "Output exceeds the 25 MB limit."})
                    continue
                digest = str(generated.get("sha256", ""))
                resource = host.register_output(context, path, name, extension, digest, content)
                sandbox_pool.acknowledge_output(context.run_id, path, digest)
                resources.append(resource)
            except Exception as exc:
                registration_failures.append({"path": path, "error": f"Could not register output: {type(exc).__name__}."})
        return {**result, "resources": resources, "registration_failures": registration_failures}

    async def web_search(arguments: dict[str, Any], _: ToolContext) -> dict[str, Any]:
        query = str(arguments.get("query", "")).strip()
        count = max(1, min(int(arguments.get("num_results", 5)), 10))
        if not query:
            return {"error": "Search query is required."}
        if not tavily_api_key:
            return {"error": "TAVILY_API_KEY is not configured."}
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    "https://api.tavily.com/search",
                    json={"api_key": tavily_api_key, "query": query, "max_results": count},
                )
                response.raise_for_status()
            results = response.json().get("results", [])
            return {"results": [
                {"title": str(item.get("title", ""))[:200], "url": str(item.get("url", ""))[:1000], "snippet": str(item.get("content", ""))[:500]}
                for item in results[:count]
            ]}
        except httpx.TimeoutException:
            return {"error": "Web search timed out.", "retryable": True}
        except httpx.HTTPStatusError as exc:
            return {"error": f"Web search returned HTTP {exc.response.status_code}.", "retryable": exc.response.status_code == 429}
        except Exception:
            return {"error": "Web search failed.", "retryable": False}

    async def execute_python(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        result = await sandbox_pool.execute(
            context.run_id,
            str(arguments.get("code", "")),
            int(arguments.get("timeout_seconds", 30)),
        )
        if "FileNotFoundError" in str(result.get("error") or ""):
            result["error"] += (
                " For a chat or workspace file, retry with its ID in resource_ids "
                "and open `/workspace/data/<table_name>.parquet` or the exact sandbox path from the inventory."
            )
        return await persist_generated(result, context)

    async def run_python_stats(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """In-process Routing Tier 2 execution with zero-copy DuckDB DataFrame hand-off."""
        code = str(arguments.get("code", ""))
        sql = arguments.get("sql")
        timeout = float(max(1, min(int(arguments.get("timeout_seconds", 5)), 15)))
        if not code.strip():
            return {"success": False, "error": "Python code cannot be empty."}
        engine = await asyncio.to_thread(_ensure_duckdb_loaded, context)
        contract = engine.get_schema_contract()
        if sql:
            try:
                sql = validate_read_only_sql(str(sql))
            except ValueError as exc:
                return {"success": False, "error": str(exc)}
        res = await asyncio.to_thread(
            worker_pool.execute,
            code,
            timeout=timeout,
            sql=sql,
            duckdb_engine=engine,
            schema_contract=contract,
        )
        return {
            "success": res.get("error") is None,
            "engine": "python_worker_in_process",
            **res,
        }

    async def list_files(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await sandbox_pool.list_files(context.run_id, str(arguments.get("directory", "/home/user/outputs")))

    async def read_file(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await sandbox_pool.read_text(context.run_id, _selected_path(arguments, context))

    async def write_file(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        result = await sandbox_pool.write_text(context.run_id, str(arguments.get("path", "")), str(arguments.get("content", "")))
        if result.get("success"):
            result = {**result, "generated_files": await sandbox_pool.collect_outputs(context.run_id)}
            return await persist_generated(result, context)
        return result

    async def lookup_data(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """In-process DuckDB analytical SQL query (<20ms) across single or multi-table Parquet views."""
        sql = _lookup_sql(arguments)
        selected = context.input_resources if (arguments.get("resource_id") or arguments.get("path")) else None
        engine = await asyncio.to_thread(_ensure_duckdb_loaded, context, selected)
        result = await asyncio.to_thread(engine.run_query, sql, 50)
        logger.info("duckdb_lookup_data duration_ms=%.3f error=%s", result.get("execution_time_ms", 0), bool(result.get("error")))
        if result.get("error"):
            return {
                "success": False,
                "engine": "duckdb_in_process",
                "error": result["error"],
                "sql": result.get("sql", sql),
                "execution_time_ms": result.get("execution_time_ms", 0),
            }
        return {
            "success": True,
            "engine": "duckdb_in_process",
            "columns": result["columns"],
            "rows": result["rows"],
            "row_count": result["row_count"],
            "truncated": result.get("truncated", False),
            "execution_time_ms": result["execution_time_ms"],
            "repairs": result.get("repairs", []),
            "sql": result.get("sql", sql),
        }

    async def save_memory(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        key = str(arguments.get("key", "")).strip()[:100]
        value = str(arguments.get("value", "")).strip()[:4000]
        if not key or not value:
            return {"error": "Memory key and value are required."}
        return await host.save_memory(context, key, value)

    async def load_memory(_: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return await host.load_memory(context)

    python_schema = _object_schema({
        "code": {"type": "string"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 60},
        "resource_ids": {
            "type": "array", "items": {"type": "string"},
            "description": "IDs of all chat or workspace files this code reads. Omit for code without input files.",
        },
    }, ["code"])
    stats_schema = _object_schema({
        "code": {"type": "string", "description": "Python statistical/ML code using pandas (pd), numpy (np), scipy.stats (stats), or pre-bound `df`."},
        "sql": {"type": "string", "description": "Optional read-only DuckDB SELECT query whose result is loaded zero-copy into `df` before running `code`."},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 15},
    }, ["code"])
    file_properties = {
        "resource_id": {"type": "string", "description": "Authorized resource ID from the inventory."},
        "path": {"type": "string", "description": "Exact inventory path or a path to a file already in this sandbox."},
    }
    definitions = [
        ToolDefinition("web_search", "Search the public web for current information.", _object_schema({"query": {"type": "string"}, "num_results": {"type": "integer", "minimum": 1, "maximum": 10}}, ["query"]), web_search),
        ToolDefinition(
            "execute_python",
            "Execute Python in E2B for generating downloadable charts, CSVs, or PDFs under /home/user/outputs/. Declare input resource IDs and use `/workspace/data/<table_name>.parquet` or listed paths.",
            python_schema, with_inputs(execute_python), _python_inputs,
        ),
        ToolDefinition(
            "run_python_stats",
            "Execute fast in-process Python (scipy.stats, numpy, pandas) for inferential statistics or ML. Pass `sql` for zero-copy DuckDB DataFrame hand-off into `df`.",
            stats_schema, run_python_stats,
        ),
        ToolDefinition(
            "list_files", "List files physically present in the sandbox. The file inventory includes additional authorized files that can be staged by ID.",
            _object_schema({"directory": {"type": "string"}}, []), with_inputs(list_files),
        ),
        ToolDefinition(
            "read_file", "Read bounded UTF-8 text. Supply resource_id or path.",
            _object_schema(file_properties, []), with_inputs(read_file), _file_inputs,
        ),
        ToolDefinition("write_file", "Write a bounded text file under /home/user/outputs/ in the E2B sandbox.", _object_schema({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]), with_inputs(write_file)),
        ToolDefinition(
            "lookup_data",
            "Execute a fast in-process read-only DuckDB SELECT/WITH query (<20ms) across registered Parquet table views or a single dataset (`dataset`). Use for ALL joins, aggregations, filters, date math, and rankings.",
            _object_schema({**file_properties, "sql": {"type": "string"}}, ["sql"]), lookup_data, _lookup_inputs,
        ),
        ToolDefinition(
            "generate_visualization", "Create a chart with Python under /home/user/outputs/. Declare input resource IDs and use their listed paths.",
            python_schema, with_inputs(execute_python), _python_inputs,
        ),
        ToolDefinition("save_memory", "Save a durable user preference or fact by key. Never store secrets.", _object_schema({"key": {"type": "string"}, "value": {"type": "string"}}, ["key", "value"]), save_memory),
        ToolDefinition("load_memory", "Load durable preferences and facts for the current user.", _object_schema({}, []), load_memory),
    ]
    for definition in definitions:
        registry.register(definition)
    return registry
