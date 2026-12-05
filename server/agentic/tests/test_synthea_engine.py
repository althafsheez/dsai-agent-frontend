"""Verification and SLA benchmark suite for the refactored DuckDB + Schema Contract data engine."""

from __future__ import annotations

import csv
import os
import random
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic.agent.prompts import SYSTEM_PROMPT, WORKSPACE_SYSTEM_PROMPT
from agentic.agent.react_loop import ReActAgent
from agentic.context.contracts.schema_contract import build_schema_contract
from agentic.engine.duckdb_engine import DuckDBEngine
from agentic.engine.ingestion import (
    convert_bytes_to_parquet,
    convert_file_to_parquet,
    normalize_headers,
    sanitize_table_name,
)
from agentic.engine.python_worker import WarmPythonWorker, WarmPythonWorkerPool
from agentic.execution.e2b import E2BSandboxPool
from agentic.runtime.contracts import InputSource, ToolContext
from agentic.tools.defaults import build_tool_registry


@pytest.fixture(scope="module")
def synthea_dataset_dir():
    """Create a realistic 6-table Synthea healthcare relational dataset with messy headers and ISO-8601 timestamps."""
    rng = random.Random(42)
    with tempfile.TemporaryDirectory(prefix="synthea_6table_") as tmpdir:
        base = Path(tmpdir)

        # 1. payers.csv
        payers = [
            ("payer-1", "Aetna", "Hartford", "CT"),
            ("payer-2", "Blue Cross Blue Shield", "Chicago", "IL"),
            ("payer-3", "Medicare", "Baltimore", "MD"),
            ("payer-4", "Medicaid", "Baltimore", "MD"),
            ("payer-5", "UnitedHealthcare", "Minnetonka", "MN"),
            ("payer-6", "Cigna Health", "Bloomfield", "CT"),
        ]
        with open(base / "payers.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow([" Id ", "NAME", "CITY", "STATE_HEADQUARTERED", "REVENUE"])
            for pid, name, city, state in payers:
                w.writerow([pid, name, city, state, round(rng.uniform(100000, 900000), 2)])

        # 2. organizations.csv
        orgs = [
            ("org-1", "Mass General Hospital", "Boston", "MA"),
            ("org-2", "Brigham and Women's", "Boston", "MA"),
            ("org-3", "Cambridge Health Alliance", "Cambridge", "MA"),
        ]
        with open(base / "organizations.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Id", "NAME", "CITY", "STATE", "UTILIZATION"])
            for oid, name, city, state in orgs:
                w.writerow([oid, name, city, state, rng.randint(500, 5000)])

        # 3. patients.csv (includes extra whitespace in header to verify normalization)
        with open(base / "patients.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow([" Id ", " BIRTHDATE ", "FIRST", "LAST", "GENDER", "STATE", "HEALTHCARE_EXPENSES"])
            for i in range(1, 101):
                gender = "F" if i % 2 == 0 else "M"
                w.writerow([
                    f"pat-{i}",
                    f"{rng.randint(1950, 2005)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
                    f"First{i}",
                    f"Last{i}",
                    gender,
                    "MA",
                    round(rng.uniform(1000.0, 25000.0), 2),
                ])

        # 4. encounters.csv (ISO-8601 strings + reserved words START/STOP/CODE)
        with open(base / "encounters.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow([
                "Id", "START", "STOP", "PATIENT", "ORGANIZATION", "PAYER",
                "ENCOUNTERCLASS", "CODE", "DESCRIPTION", "TOTAL_CLAIM_COST", "PAYER_COVERAGE",
            ])
            for i in range(1, 601):
                pat_idx = rng.randint(1, 100)
                payer_id = payers[rng.randint(0, len(payers) - 1)][0]
                org_id = orgs[rng.randint(0, len(orgs) - 1)][0]
                # Make group F slightly higher mean claim cost for Welch's t-test
                base_cost = 1800.0 if pat_idx % 2 == 0 else 950.0
                claim = round(max(50.0, rng.gauss(base_cost, 320.0)), 2)
                day = rng.randint(1, 20)
                start_iso = f"2024-05-{day:02d}T09:00:00Z"
                stop_iso = f"2024-05-{day + rng.randint(0, 5):02d}T11:30:00Z"
                w.writerow([
                    f"enc-{i}",
                    start_iso,
                    stop_iso,
                    f"pat-{pat_idx}",
                    org_id,
                    payer_id,
                    rng.choice(["inpatient", "ambulatory", "emergency"]),
                    "185349003",
                    "Encounter for check up",
                    claim,
                    round(claim * 0.8, 2),
                ])

        # 5. procedures.csv
        with open(base / "procedures.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST"])
            for i in range(1, 301):
                enc_idx = rng.randint(1, 600)
                pat_idx = rng.randint(1, 100)
                w.writerow([
                    "2024-05-10T10:00:00Z",
                    "2024-05-10T10:45:00Z",
                    f"pat-{pat_idx}",
                    f"enc-{enc_idx}",
                    "430193006",
                    "Medication reconciliation",
                    round(rng.uniform(100.0, 2500.0), 2),
                ])

        # 6. data_dictionary.tsv (tests TSV ingestion as well)
        with open(base / "data_dictionary.tsv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, delimiter="\t")
            w.writerow(["Table", "Field", "Description"])
            w.writerow(["patients", "Id", "Primary key of patient"])
            w.writerow(["encounters", "PAYER", "Foreign key to payers.Id"])
            w.writerow(["encounters", "TOTAL_CLAIM_COST", "Total encounter claim cost in USD"])

        yield {
            "patients": str(base / "patients.csv"),
            "encounters": str(base / "encounters.csv"),
            "procedures": str(base / "procedures.csv"),
            "payers": str(base / "payers.csv"),
            "organizations": str(base / "organizations.csv"),
            "data_dictionary": str(base / "data_dictionary.tsv"),
        }


def test_header_normalization_and_parquet_migration(synthea_dataset_dir, tmp_path):
    """Step 1: Verify CSV/TSV auto-converts to Snappy Parquet with stripped headers & immutable alias map."""
    headers = normalize_headers([" Id ", "  Total Claim Cost  ", "patientId", "BIRTHDATE"])
    assert headers.clean_names == ("Id", "Total Claim Cost", "patientId", "BIRTHDATE")
    assert headers.normalized_names == ("id", "total_claim_cost", "patient_id", "birthdate")
    assert headers.resolve("ID") == "Id"
    assert headers.resolve("total_claim_cost") == "Total Claim Cost"
    assert headers.resolve("patient_id") == "patientId"
    with pytest.raises(TypeError):
        headers.alias_map["new_key"] = "val"  # type: ignore[index]

    for table_name, src_path in synthea_dataset_dir.items():
        dest = str(tmp_path / f"{table_name}.parquet")
        res = convert_file_to_parquet(src_path, dest, table_name=table_name, read_bytes=True)
        assert res.error is None, res.error
        assert res.is_tabular is True
        assert res.parquet_bytes is not None and res.parquet_bytes[:4] == b"PAR1"
        assert res.row_count > 0
        assert res.conversion_time_ms < 1500.0

    # Non-tabular plain text stays non-tabular
    assert convert_bytes_to_parquet("notes.txt", b"Just a plain prose note without columns.") is None
    # Tabular .tsv bytes convert cleanly
    tsv_res = convert_bytes_to_parquet("data.tsv", b"a\tb\n1\t2\n3\t4\n")
    assert tsv_res is not None and tsv_res.row_count == 2


def test_synthea_schema_contract_and_6table_joins(synthea_dataset_dir):
    """Step 2 & Verification 1: 6-table Synthea joins & Schema Contract integrity without casing/key errors."""
    engine = DuckDBEngine()
    try:
        reg_results = engine.register_datasets(list(synthea_dataset_dir.items()))
        assert all(r["error"] is None for r in reg_results), reg_results

        contract = engine.get_schema_contract()
        table_names = {t.table_name for t in contract.tables}
        assert table_names == {"patients", "encounters", "procedures", "payers", "organizations", "data_dictionary"}

        # Verify exact join path inference
        join_displays = {jp.display for jp in contract.join_paths}
        assert "encounters.PATIENT = patients.Id" in join_displays
        assert "encounters.PAYER = payers.Id" in join_displays
        assert "encounters.ORGANIZATION = organizations.Id" in join_displays
        assert "procedures.ENCOUNTER = encounters.Id" in join_displays
        assert "procedures.PATIENT = patients.Id" in join_displays

        # Verify deterministic prompt snippet includes exact casings, ISO-8601 TRY_CAST & SQL guidance
        snippet = contract.to_prompt_snippet()
        assert 'patients' in snippet and '"Id"' in snippet
        assert 'encounters.PAYER = payers.Id' in snippet
        assert 'TIMESTAMP' in snippet
        assert 'TRY_CAST("col" AS TIMESTAMP)' in snippet

        # Verify wrong-cased quoted identifiers auto-repair deterministically (ID -> Id)
        bad_sql = (
            'SELECT p."NAME", SUM(e."TOTAL_CLAIM_COST") AS total_cost '
            'FROM encounters e JOIN payers p ON e."PAYER" = p."ID" '
            'GROUP BY p."NAME" ORDER BY total_cost DESC LIMIT 5'
        )
        t0 = time.perf_counter()
        res = engine.run_query(bad_sql)
        elapsed_s = time.perf_counter() - t0
        assert res["error"] is None, res["error"]
        assert len(res["rows"]) == 5
        assert res["execution_time_ms"] < 50.0
        assert elapsed_s < 1.5

        # Multi-table 5-table relational join + ISO-8601 date math
        join_sql = """
        SELECT
            py."NAME" AS payer_name,
            o."NAME" AS organization_name,
            COUNT(DISTINCT e."Id") AS encounter_count,
            ROUND(AVG(DATE_DIFF('hour', TRY_CAST(e."START" AS TIMESTAMP), TRY_CAST(e."STOP" AS TIMESTAMP))), 2) AS avg_stay_hours,
            ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_claim_cost,
            ROUND(SUM(pr."BASE_COST"), 2) AS total_procedure_cost
        FROM encounters e
        JOIN patients pt ON e."PATIENT" = pt."Id"
        JOIN payers py ON e."PAYER" = py."Id"
        JOIN organizations o ON e."ORGANIZATION" = o."Id"
        LEFT JOIN procedures pr ON pr."ENCOUNTER" = e."Id"
        GROUP BY py."NAME", o."NAME"
        ORDER BY total_claim_cost DESC
        LIMIT 5
        """
        t1 = time.perf_counter()
        join_res = engine.run_query(join_sql)
        # Second warm query hits DuckDB object cache (< 20ms)
        warm_res = engine.run_query(join_sql)
        join_elapsed_s = time.perf_counter() - t1
        assert join_res["error"] is None, join_res["error"]
        assert len(join_res["rows"]) == 5
        assert join_res["execution_time_ms"] < 250.0
        assert warm_res["execution_time_ms"] < 150.0
        assert join_elapsed_s < 2.5
    finally:
        engine.close()


@pytest.mark.asyncio
async def test_zero_e2b_thrashing_on_aggregations(synthea_dataset_dir):
    """Verification 2 & 3: Top-5 insurance payers aggregation executes 100% via in-process DuckDB without E2B."""
    # Configure E2B pool to fail immediately if touched!
    pool = E2BSandboxPool(None)
    pool._start_sync = Mock(side_effect=AssertionError("E2B must not be invoked for SQL aggregations"))  # type: ignore[method-assign]
    pool.execute = Mock(side_effect=AssertionError("E2B.execute must not be called for SQL aggregations"))  # type: ignore[method-assign]
    pool.upload_input = Mock(side_effect=AssertionError("E2B.upload_input must not be called for SQL aggregations"))  # type: ignore[method-assign]

    sources = {
        name: InputSource(os.path.basename(path), lambda p=path: Path(p).read_bytes())
        for name, path in synthea_dataset_dir.items()
    }

    class LocalHost:
        async def prepare(self, context, input_path):
            context.input_resources = tuple(
                {
                    "id": rid,
                    "resource_id": rid,
                    "name": src.filename,
                    "table_name": sanitize_table_name(src.filename),
                    "resource_type": "dataset",
                    "path": input_path(src.filename),
                    "sandbox_mount_path": f"/workspace/data/{sanitize_table_name(src.filename)}.parquet",
                }
                for rid, src in sources.items()
            )
            return {"files": list(context.input_resources)}

        def resolve_inputs(self, context, resource_ids):
            return {rid: sources[rid] for rid in resource_ids if rid in sources}

        def register_output(self, *args, **kwargs):
            return {}

        async def save_memory(self, *args, **kwargs):
            return {}

        async def load_memory(self, *args, **kwargs):
            return {}

    registry = build_tool_registry(pool, LocalHost(), tavily_api_key=None)
    ctx = ToolContext("run-synthea-1", "chat-synthea", "user-you")
    prepared = await registry.prepare(ctx)
    assert "schema_prompt" in prepared
    assert "encounters.PAYER = payers.Id" in prepared["schema_prompt"]

    # 1. Single-table scalar aggregate (< 1.5s)
    t_scalar = time.perf_counter()
    scalar_res = await registry.execute(
        "lookup_data",
        {"sql": 'SELECT COUNT(*) AS total_encounters, ROUND(SUM("TOTAL_CLAIM_COST"), 2) AS total_claims FROM encounters'},
        ctx,
    )
    scalar_elapsed = time.perf_counter() - t_scalar
    assert scalar_res["success"] is True, scalar_res
    assert scalar_res["engine"] == "duckdb_in_process"
    assert scalar_res["rows"][0]["total_encounters"] == 600
    assert scalar_elapsed < 1.5

    # 2. Multi-table relational join: top 5 insurance payers ranked by total claim costs (< 2.5s)
    t_join = time.perf_counter()
    payer_res = await registry.execute(
        "lookup_data",
        {
            "sql": (
                'SELECT p."NAME" AS payer_name, ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_claim_cost '
                'FROM encounters e JOIN payers p ON e."PAYER" = p."Id" '
                'GROUP BY p."NAME" ORDER BY total_claim_cost DESC LIMIT 5'
            )
        },
        ctx,
    )
    join_elapsed = time.perf_counter() - t_join
    assert payer_res["success"] is True, payer_res
    assert len(payer_res["rows"]) == 5
    assert join_elapsed < 2.5

    # 3. Welch's t-test via zero-copy DuckDB -> WarmPythonWorker hand-off (< 3.5s)
    t_ttest = time.perf_counter()
    ttest_res = await registry.execute(
        "run_python_stats",
        {
            "sql": (
                'SELECT pt."GENDER", e."TOTAL_CLAIM_COST" '
                'FROM encounters e JOIN patients pt ON e."PATIENT" = pt."Id"'
            ),
            "code": (
                "g_f = df[df['GENDER'] == 'F']['TOTAL_CLAIM_COST']\n"
                "g_m = df[df['GENDER'] == 'M']['TOTAL_CLAIM_COST']\n"
                "t_stat, p_val = stats.ttest_ind(g_f, g_m, equal_var=False)\n"
                "print(f'T={t_stat:.4f}, P={p_val:.6e}')\n"
            ),
        },
        ctx,
    )
    ttest_elapsed = time.perf_counter() - t_ttest
    assert ttest_res["success"] is True, ttest_res
    assert "T=" in ttest_res["stdout"] and "P=" in ttest_res["stdout"]
    assert ttest_elapsed < 3.5

    pool._start_sync.assert_not_called()
    pool.execute.assert_not_called()
    pool.upload_input.assert_not_called()
    await registry.cleanup(ctx)


def test_python_worker_self_correction_and_workspace_mounts(synthea_dataset_dir):
    """Step 3 & Step 4: Verify zero-copy hand-off, /workspace/data/*.parquet mounts, and KeyError/FileNotFoundError recovery."""
    engine = DuckDBEngine()
    try:
        engine.register_datasets(list(synthea_dataset_dir.items()))
        contract = engine.get_schema_contract()
        pool = WarmPythonWorkerPool(pool_size=2, default_timeout=3.0)

        # Test KeyError self-correction (wrong key 'ID' auto-corrected to 'Id')
        res_key = pool.execute(
            "print('COUNT:', len(df['ID']))",
            sql='SELECT "Id", "NAME" FROM payers',
            duckdb_engine=engine,
            schema_contract=contract,
        )
        assert res_key["error"] is None, res_key
        assert res_key["self_corrected"] is True
        assert "COUNT: 6" in res_key["stdout"]

        # Test FileNotFoundError / standardized `/workspace/data/<clean_name>.parquet` mount resolution
        res_mount = pool.execute(
            "pdf = pd.read_parquet('/workspace/data/patients.parquet')\nprint('PATIENTS:', len(pdf))",
            duckdb_engine=engine,
            schema_contract=contract,
        )
        assert res_mount["error"] is None, res_mount
        assert "PATIENTS: 100" in res_mount["stdout"]

        # Test FileNotFoundError recovery when referencing legacy csv filename
        res_fnf = pool.execute(
            "import os\nwith open('patients.csv', 'rb') as f: pass",
            duckdb_engine=engine,
            schema_contract=contract,
        )
        assert res_fnf["error"] is not None
        assert "/workspace/data/patients.parquet" in res_fnf["error"]
    finally:
        engine.close()


def test_e2b_self_correction_and_workspace_paths():
    """Step 4: Verify E2BSandboxPool allows /workspace/data read-only and self-corrects KeyError/FileNotFoundError."""
    assert E2BSandboxPool._safe_path("/workspace/data/patients.parquet") == "/workspace/data/patients.parquet"
    with pytest.raises(ValueError):
        E2BSandboxPool._safe_path("/workspace/data/patients.parquet", writable=True)

    engine = DuckDBEngine()
    try:
        # Build tiny contract for KeyError repair check
        from agentic.engine.ingestion import normalize_headers
        import tempfile as _tf
        with _tf.TemporaryDirectory() as td:
            p = Path(td) / "payers.csv"
            p.write_text("Id,NAME\n1,Aetna\n", encoding="utf-8")
            engine.register_dataset(str(p), "payers")
            contract = engine.get_schema_contract()

        pool = E2BSandboxPool("test-key")
        pool.register_run_context(
            "run-sc",
            schema_contract=contract,
            mounts={"/workspace/data/payers.parquet": "/workspace/data/payers.parquet"},
        )
        patched_key = pool._self_correct_code("run-sc", "print(df['ID'])", "KeyError", "'ID'")
        assert patched_key == "print(df['Id'])"
        patched_file = pool._self_correct_code(
            "run-sc", "pd.read_csv('/home/user/inputs/payers.csv')", "FileNotFoundError", "'/home/user/inputs/payers.csv'"
        )
        assert patched_file == "pd.read_parquet('/workspace/data/payers.parquet')"
    finally:
        engine.close()


@pytest.mark.asyncio
async def test_react_agent_multi_table_fallback_and_routing(synthea_dataset_dir):
    """Verify ReActAgent registers multi-table Synthea schemas, injects SchemaContract, and honors routing prompts."""
    assert "Routing Tier 1" in SYSTEM_PROMPT and "TRY_CAST" in SYSTEM_PROMPT
    assert "Routing Tier 1" in WORKSPACE_SYSTEM_PROMPT and "TRY_CAST" in WORKSPACE_SYSTEM_PROMPT

    agent = ReActAgent(api_key=None)
    agent.api_key = None  # Force offline fallback check
    events = [evt async for evt in agent.stream_query("Summarize tables", dataset_paths=synthea_dataset_dir)]
    done = next(e for e in events if e["type"] == "done")
    assert "patients" in done["content"]
    assert "encounters" in done["content"]
    assert done["metrics"]["total_time_ms"] < 1500.0


def test_iso8601_varchar_schema_contract_detection(tmp_path):
    """Verify VARCHAR ISO-8601 timestamp columns trigger explicit TRY_CAST guidance in SchemaContract."""
    pq_path = tmp_path / "events.parquet"
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table({
        "Id": ["e1", "e2"],
        "START": ["2024-05-01T09:00:00Z", "2024-05-02T10:30:00Z"],
        "TOTAL_CLAIM_COST": [100.0, 250.0],
    })
    pq.write_table(table, pq_path, compression="snappy")

    engine = DuckDBEngine()
    try:
        reg = engine.register_parquet_view(str(pq_path), "events")
        assert reg["error"] is None
        snippet = engine.get_schema_contract().to_prompt_snippet()
        assert 'TRY_CAST("START" AS TIMESTAMP)' in snippet
    finally:
        engine.close()


@pytest.mark.asyncio
async def test_react_agent_injects_contract_and_routes_sql_and_ttest(synthea_dataset_dir, monkeypatch):
    """Verify ReActAgent injects SchemaContract into Gemini system_instruction and executes SQL + zero-copy Welch's t-test < SLA."""
    from google.genai import types

    captured_configs = []

    class FakeResponseStream:
        def __init__(self, chunks):
            self._iter = iter(chunks)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration:
                raise StopAsyncIteration

        async def aclose(self):
            pass

    def make_chunk(*, text=None, fn_name=None, fn_args=None, call_id=None):
        parts = []
        if fn_name is not None:
            parts.append(types.Part(function_call=types.FunctionCall(id=call_id, name=fn_name, args=fn_args or {})))
        if text is not None:
            parts.append(types.Part.from_text(text=text))
        return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=parts))])

    turn_scripts = [
        # Run 1: Top 5 insurance payers -> 100% SQL
        [
            [make_chunk(fn_name="run_duckdb_sql", call_id="c1", fn_args={
                "sql": 'SELECT p."NAME", SUM(e."TOTAL_CLAIM_COST") AS total_cost FROM encounters e JOIN payers p ON e."PAYER" = p."Id" GROUP BY p."NAME" ORDER BY total_cost DESC LIMIT 5'
            })],
            [make_chunk(text="Top 5 payers computed via DuckDB SQL.")],
        ],
        # Run 2: Welch's t-test -> zero-copy SQL hand-off to WarmPythonWorker
        [
            [make_chunk(fn_name="run_python_code", call_id="c2", fn_args={
                "sql": 'SELECT pt."GENDER", e."TOTAL_CLAIM_COST" FROM encounters e JOIN patients pt ON e."PATIENT" = pt."Id"',
                "code": "t, p = stats.ttest_ind(df[df['GENDER']=='F']['TOTAL_CLAIM_COST'], df[df['GENDER']=='M']['TOTAL_CLAIM_COST'], equal_var=False)\nprint(f't={t:.3f}, p={p:.4f}')",
            })],
            [make_chunk(text="Welch's t-test complete.")],
        ],
    ]

    for script in turn_scripts:
        idx = {"i": 0}

        class FakeModels:
            async def generate_content_stream(self, *, model, contents, config):
                captured_configs.append(config)
                chunks = script[idx["i"]]
                idx["i"] += 1
                return FakeResponseStream(chunks)

        class FakeClient:
            def __init__(self, **_kwargs):
                self.aio = SimpleNamespace(models=FakeModels(), aclose=lambda: _noop())

        async def _noop():
            return None

        monkeypatch.setattr("agentic.agent.react_loop.genai.Client", FakeClient)
        agent = ReActAgent(api_key="test-key", model="gemini-test")
        is_first = len(captured_configs) == 0
        prompt = (
            "List the top 5 insurance payers ranked by total claim costs"
            if is_first
            else "Run Welch's t-test comparing claim costs by patient gender"
        )
        t0 = time.perf_counter()
        events = [e async for e in agent.stream_query(prompt, dataset_paths=synthea_dataset_dir)]
        elapsed_s = time.perf_counter() - t0
        tool_calls = [e["tool"] for e in events if e["type"] == "tool_call"]
        tool_results = [e["result"] for e in events if e["type"] == "tool_result"]
        assert all(r.get("error") is None for r in tool_results), tool_results
        if is_first:
            assert tool_calls == ["run_duckdb_sql"]
            assert elapsed_s < 2.5
        else:
            assert tool_calls == ["run_python_code"]
            assert "t=" in tool_results[0]["stdout"]
            assert elapsed_s < 3.5

    assert "encounters.PAYER = payers.Id" in captured_configs[0].system_instruction
    assert 'patients."Id"' in captured_configs[0].system_instruction

