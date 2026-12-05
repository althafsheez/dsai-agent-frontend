from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from pathlib import PurePosixPath
from threading import RLock
from typing import Any

from ..engine.ingestion import sanitize_table_name
from ..runtime.diagnostics import HTTP_ERRORS, diagnostic, http_status, is_timeout, upstream_request_id

PYTHON_ERRORS = {
    "ModuleNotFoundError": "Python could not import a required module",
    "ImportError": "Python could not import a required module",
    "FileNotFoundError": "Python could not find a requested file",
    "KeyError": "Python could not find a requested column or key",
    "SyntaxError": "Python code contains a syntax error",
    "NameError": "Python referenced an undefined name",
    "TypeError": "Python received a value of an incompatible type",
    "ValueError": "Python received an invalid value",
    "ZeroDivisionError": "Python attempted to divide by zero",
    "PermissionError": "Python was denied access to a resource",
}

SANDBOX_PACKAGES = {"duckdb": "2.0.1", "reportlab": "4.4.10"}


def _failure(code: str, category: str, message: str, stage: str, **metadata: Any) -> dict[str, Any]:
    return {"success": False, "error": message, "diagnostic": diagnostic("E2B", code, category, message, stage, **metadata)}


def _service_failure(exc: Exception, stage: str) -> dict[str, Any]:
    status = http_status(exc)
    if is_timeout(exc):
        category, message = "timeout", "Sandbox operation timed out"
    elif status:
        category, message = HTTP_ERRORS.get(status, ("service_error", "Sandbox request failed"))
    else:
        category, message = "execution", "Sandbox operation failed"
    return _failure(
        f"e2b_http_{status}" if status else f"e2b_{category}", category, message, stage,
        retryable=category == "timeout" or status == 429 or bool(status and status >= 500),
        http_status=status, request_id=upstream_request_id(exc), retry_attempts=0,
        development={"Exception type": type(exc).__name__},
    )


logger = logging.getLogger("agentic.performance")


class SandboxUnavailable(RuntimeError):
    pass


class E2BSandboxPool:
    """One isolated E2B Code Interpreter sandbox per active run, with optional warm pool and /workspace/data mounts."""

    def __init__(self, api_key: str | None, timeout_seconds: int = 300, warm_pool_size: int = 0):
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._warm_pool_size = max(0, warm_pool_size)
        self._sandboxes: dict[str, Any] = {}
        self._warm_standby: list[Any] = []
        self._prepared_packages: dict[str, set[str]] = {}
        self._output_hashes: dict[str, dict[str, str]] = {}
        self._run_contracts: dict[str, Any] = {}
        self._run_mounts: dict[str, dict[str, str]] = {}
        self._lock = RLock()

    @staticmethod
    def _safe_path(path: str, *, writable: bool = False) -> str:
        raw = str(path or "").strip()
        if writable:
            root = PurePosixPath("/home/user/outputs")
            candidate = PurePosixPath(raw) if raw.startswith("/") else root / (raw or ".")
            allowed_roots = (root,)
        else:
            home_root = PurePosixPath("/home/user")
            workspace_root = PurePosixPath("/workspace/data")
            candidate = PurePosixPath(raw) if raw.startswith("/") else home_root / (raw or ".")
            allowed_roots = (home_root, workspace_root)
        if candidate.is_absolute():
            candidate = PurePosixPath("/") / candidate.relative_to("/")
        if not candidate.is_absolute() or not any(
            candidate == allowed or allowed in candidate.parents for allowed in allowed_roots
        ):
            raise ValueError("Path is outside the allowed sandbox directory.")
        if any(part.startswith(".") for part in candidate.parts):
            raise ValueError("Hidden paths are not accessible.")
        return str(candidate)

    @classmethod
    def safe_input_path(cls, path: str) -> str:
        """Resolve a dataset path without allowing access outside the sandbox."""
        return cls._safe_path(path)

    @staticmethod
    def workspace_data_path(filename: str) -> str:
        """Standardized predictable Parquet mount path inside the sandbox."""
        return f"/workspace/data/{sanitize_table_name(filename)}.parquet"

    def register_run_context(self, run_id: str, *, schema_contract: Any = None, mounts: dict[str, str] | None = None) -> None:
        with self._lock:
            if schema_contract is not None:
                self._run_contracts[run_id] = schema_contract
            if mounts:
                self._run_mounts.setdefault(run_id, {}).update(mounts)

    def _create_sandbox_sync(self) -> Any:
        try:
            from e2b_code_interpreter import Sandbox
        except ImportError as exc:
            raise SandboxUnavailable("E2B Code Interpreter is not installed.") from exc
        sandbox = None
        try:
            started = time.perf_counter()
            sandbox = Sandbox.create(timeout=self._timeout_seconds, api_key=self._api_key)
            logger.info("e2b_sandbox_init duration_ms=%.1f", (time.perf_counter() - started) * 1000)
            # E2B returns False when these standard directories already exist.
            sandbox.files.make_dir("/home/user/outputs")
            sandbox.files.make_dir("/home/user/inputs")
            try:
                sandbox.files.make_dir("/workspace/data")
            except Exception:
                pass
            return sandbox
        except Exception as exc:
            if sandbox is not None:
                try:
                    sandbox.kill()
                except Exception:
                    pass
            raise SandboxUnavailable("Could not start the E2B sandbox.") from exc

    async def prewarm(self, count: int | None = None) -> int:
        """Pre-warm standby sandboxes in the background to eliminate cold-start latency."""
        if not self._api_key:
            return 0
        target = self._warm_pool_size if count is None else max(0, count)
        created = 0
        while True:
            with self._lock:
                if len(self._warm_standby) >= target:
                    break
            sandbox = await asyncio.to_thread(self._create_sandbox_sync)
            with self._lock:
                if len(self._warm_standby) < target:
                    self._warm_standby.append(sandbox)
                    created += 1
                else:
                    try:
                        sandbox.kill()
                    except Exception:
                        pass
                    break
        return created

    def _start_sync(self, run_id: str) -> Any:
        if not self._api_key:
            raise SandboxUnavailable("E2B_API_KEY is not configured.")
        with self._lock:
            sandbox = self._sandboxes.get(run_id)
            if sandbox is None:
                if self._warm_standby:
                    sandbox = self._warm_standby.pop(0)
                    logger.info("e2b_warm_pool_hit remaining=%d", len(self._warm_standby))
                else:
                    sandbox = self._create_sandbox_sync()
                self._sandboxes[run_id] = sandbox
                self._output_hashes[run_id] = {}
            return sandbox

    def _self_correct_code(self, run_id: str, code: str, kind: str, error_value: str) -> str | None:
        """Attempt deterministic self-correction for KeyError and FileNotFoundError before reporting to planner."""
        with self._lock:
            contract = self._run_contracts.get(run_id)
            mounts = dict(self._run_mounts.get(run_id, {}))

        if kind == "KeyError" and contract is not None:
            key_match = re.search(r"['\"]([^'\"]+)['\"]", str(error_value or ""))
            missing = key_match.group(1) if key_match else str(error_value or "").strip("'\" ")
            if missing:
                for table in getattr(contract, "tables", ()):
                    resolved = table.resolve_column(missing)
                    if resolved and resolved != missing:
                        patched = code.replace(f"'{missing}'", f"'{resolved}'").replace(f'"{missing}"', f'"{resolved}"')
                        if patched != code:
                            return patched

        if kind == "FileNotFoundError" and mounts:
            path_match = re.search(r"['\"]([^'\"]+)['\"]", str(error_value or ""))
            missing_path = path_match.group(1) if path_match else ""
            stem = PurePosixPath(missing_path).stem.lower() if missing_path else ""
            for mount_path in mounts:
                if stem and PurePosixPath(mount_path).stem.lower() == stem:
                    patched = code.replace(missing_path, mount_path)
                    if mount_path.endswith(".parquet") and not missing_path.lower().endswith(".parquet"):
                        patched = patched.replace("read_csv(", "read_parquet(")
                    if patched != code:
                        return patched
        return None

    async def execute(self, run_id: str, code: str, timeout_seconds: int) -> dict[str, Any]:
        if not isinstance(code, str) or not code.strip():
            return _failure("e2b_missing_code", "invalid_request", "Python code cannot be empty", "python_execution")
        if not self._api_key:
            return _failure("e2b_not_configured", "configuration", "E2B is not configured", "sandbox_startup")
        bounded_timeout = max(1, min(timeout_seconds, 60))
        try:
            sandbox = await self._start(run_id)
        except SandboxUnavailable as exc:
            return _service_failure(exc.__cause__ or exc, "sandbox_startup")

        def run() -> dict[str, Any]:
            stage = "python_execution"
            try:
                self._prepare_packages(run_id, sandbox, code)
                execution = sandbox.run_code(code, timeout=bounded_timeout)
                execution_error = getattr(execution, "error", None)
                if execution_error:
                    kind = getattr(execution_error, "name", "")
                    if kind in {"KeyError", "FileNotFoundError"}:
                        patched = self._self_correct_code(
                            run_id, code, kind, str(getattr(execution_error, "value", "") or "")
                        )
                        if patched is not None:
                            execution = sandbox.run_code(patched, timeout=bounded_timeout)
                            execution_error = getattr(execution, "error", None)
                stage = "output_collection"
                generated = self._scan_outputs_sync(run_id, sandbox)
                if execution_error:
                    kind = getattr(execution_error, "name", "")
                    message = PYTHON_ERRORS.get(kind, "Python execution failed")
                    failure = _failure(
                        "e2b_python_failed", "python_execution", message, "python_execution",
                        retry_attempts=0, development={"Python exception": kind} if kind in PYTHON_ERRORS else None,
                    )
                    # Give the agent a safe exception name for input staging recovery.
                    if kind in PYTHON_ERRORS:
                        failure["error"] = f"{kind}: {message}."
                    return {**failure, "generated_files": generated}
                logs = getattr(execution, "logs", None)
                stdout_items = getattr(logs, "stdout", []) or []
                stderr_items = getattr(logs, "stderr", []) or []
                return {
                    "success": True,
                    "stdout": "".join(str(getattr(item, "line", item)) for item in stdout_items)[:4000],
                    "stderr": "".join(str(getattr(item, "line", item)) for item in stderr_items)[:1000],
                    "error": None,
                    "generated_files": generated,
                }
            except Exception as exc:
                # Keep the run sandbox alive so staged inputs and prior state
                # remain available to the next tool call. Cleanup happens once
                # at the end of the run; restarting here silently loses files.
                return _service_failure(exc, stage)

        return await asyncio.to_thread(run)

    def _prepare_packages(self, run_id: str, sandbox: Any, code: str) -> None:
        """Prepare only the allowlisted packages the code uses."""
        prepared = self._prepared_packages.setdefault(run_id, set())
        for package, version in SANDBOX_PACKAGES.items():
            if package not in code or package in prepared:
                continue
            started = time.perf_counter()
            try:
                sandbox.commands.run(
                    f"python -c 'import {package}' || python -m pip install --disable-pip-version-check {package}=={version}",
                    timeout=120,
                )
                prepared.add(package)
            finally:
                logger.info("e2b_dependency_prep duration_ms=%.1f", (time.perf_counter() - started) * 1000)

    def _scan_outputs_sync(self, run_id: str, sandbox: Any) -> list[dict[str, Any]]:
        generated: list[dict[str, Any]] = []
        known = self._output_hashes.get(run_id, {})
        for entry in sandbox.files.list("/home/user/outputs"):
            entry_type_value = getattr(entry, "type", None)
            entry_type = str(getattr(entry_type_value, "value", entry_type_value)).lower()
            if entry_type != "file":
                continue
            entry_path = getattr(entry, "path", None)
            if not entry_path:
                continue
            path = self._safe_path(str(entry_path), writable=True)
            content = sandbox.files.read(path, format="bytes")
            digest = hashlib.sha256(content).hexdigest()
            if known.get(path) == digest:
                continue
            generated.append({"path": path, "name": PurePosixPath(path).name, "size_bytes": len(content), "sha256": digest})
        return generated

    def acknowledge_output(self, run_id: str, path: str, digest: str) -> None:
        """Mark an output as synced only after its durable resource commit succeeds."""
        with self._lock:
            self._output_hashes.setdefault(run_id, {})[path] = digest

    async def list_files(self, run_id: str, directory: str) -> dict[str, Any]:
        try:
            safe = self._safe_path(directory)
            sandbox = await self._start(run_id)
            entries = await asyncio.to_thread(sandbox.files.list, safe)
            return {"directory": safe, "files": sorted(str(entry.name) for entry in entries if not str(entry.name).startswith("."))}
        except ValueError as exc:
            return {"error": str(exc)}
        except SandboxUnavailable as exc:
            return _service_failure(exc.__cause__ or exc, "sandbox_startup")

    async def read_text(self, run_id: str, path: str) -> dict[str, Any]:
        try:
            safe = self._safe_path(path)
            sandbox = await self._start(run_id)
            content = await asyncio.to_thread(sandbox.files.read, safe)
            text = str(content)
            return {"path": safe, "content": text[:12_000], "truncated": len(text) > 12_000}
        except ValueError as exc:
            return {"error": str(exc)}
        except SandboxUnavailable as exc:
            return _service_failure(exc.__cause__ or exc, "sandbox_startup")
        except Exception as exc:
            return _service_failure(exc, "file_read")

    async def write_text(self, run_id: str, path: str, content: str) -> dict[str, Any]:
        try:
            safe = self._safe_path(path, writable=True)
            if len(content.encode("utf-8")) > 1_000_000:
                return {"error": "Text output exceeds the 1 MB limit."}
            sandbox = await self._start(run_id)
            await asyncio.to_thread(sandbox.files.write, safe, content)
            return {"success": True, "path": safe, "bytes_written": len(content.encode("utf-8"))}
        except ValueError as exc:
            return {"error": str(exc)}
        except SandboxUnavailable as exc:
            return _service_failure(exc.__cause__ or exc, "sandbox_startup")
        except Exception as exc:
            return _service_failure(exc, "file_write")

    async def read_output_bytes(self, run_id: str, path: str) -> bytes:
        safe = self._safe_path(path, writable=True)
        sandbox = await self._start(run_id)
        return await asyncio.to_thread(sandbox.files.read, safe, format="bytes")

    async def collect_outputs(self, run_id: str) -> list[dict[str, Any]]:
        """Discover unacknowledged output files without executing more code."""
        sandbox = await self._start(run_id)
        return await asyncio.to_thread(self._scan_outputs_sync, run_id, sandbox)

    @staticmethod
    def input_path(filename: str) -> str:
        safe_name = "".join(character for character in filename if character.isalnum() or character in "._-")[:160] or "input.bin"
        return f"/home/user/inputs/{safe_name}"

    async def upload_input(self, run_id: str, filename: str, content: bytes) -> str:
        path = self.input_path(filename)
        def upload() -> None:
            sandbox = self._start_sync(run_id)
            started = time.perf_counter()
            try:
                sandbox.files.write(path, content)
            except Exception as exc:
                raise SandboxUnavailable("Could not upload a requested file to the sandbox.") from exc
            finally:
                logger.info("e2b_input_upload bytes=%d duration_ms=%.1f", len(content), (time.perf_counter() - started) * 1000)

        await self._finish_on_cancel(upload)
        return path

    async def _start(self, run_id: str) -> Any:
        return await self._finish_on_cancel(self._start_sync, run_id)

    @staticmethod
    async def _finish_on_cancel(operation, *args):
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Let the in-flight startup or upload finish before closing the sandbox.
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def upload_workspace_parquet(self, run_id: str, table_name: str, parquet_bytes: bytes) -> str:
        """Mount a Snappy Parquet file at the standardized `/workspace/data/<table_name>.parquet` path."""
        path = self.workspace_data_path(table_name)

        def upload() -> None:
            sandbox = self._start_sync(run_id)
            started = time.perf_counter()
            try:
                try:
                    sandbox.files.make_dir("/workspace/data")
                except Exception:
                    pass
                sandbox.files.write(path, parquet_bytes)
                with self._lock:
                    self._run_mounts.setdefault(run_id, {})[path] = path
            except Exception as exc:
                raise SandboxUnavailable("Could not upload Parquet dataset to /workspace/data/.") from exc
            finally:
                logger.info("e2b_workspace_parquet_upload bytes=%d duration_ms=%.1f", len(parquet_bytes), (time.perf_counter() - started) * 1000)

        await self._finish_on_cancel(upload)
        return path

    def _close_sync(self, run_id: str) -> None:
        with self._lock:
            sandbox = self._sandboxes.pop(run_id, None)
            self._output_hashes.pop(run_id, None)
            self._prepared_packages.pop(run_id, None)
            self._run_contracts.pop(run_id, None)
            self._run_mounts.pop(run_id, None)
        if sandbox is not None:
            try:
                sandbox.kill()
            except Exception:
                pass

    async def close(self, run_id: str) -> None:
        await asyncio.to_thread(self._close_sync, run_id)
