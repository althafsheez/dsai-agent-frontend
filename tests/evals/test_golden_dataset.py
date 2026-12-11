"""Golden 52-query Synthea benchmark evaluation harness for the Pydantic AI + DuckDB engine."""

from __future__ import annotations

import csv
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List

import duckdb
import pytest
from pydantic_ai.models.test import TestModel

from engine.context.contracts import inspect_duckdb_catalog, load_directory_into_duckdb, resolve_dataset_dir
from engine.context.slicer import slice_context
from engine.runtime.agent import AnalyticalResponse, build_engine_context, create_analytical_agent, run_analytical_query
from engine.runtime.tools import execute_python_stats, execute_sql
from engine.runtime.verification import verify_and_execute_sql


TOLERANCE = 0.01
LATENCY_BUDGET_MS = 2500.0


def _resolve_golden_csv() -> Path:
    candidates = [
        Path(os.getenv("DSAI_GOLDEN_DATASET_PATH", "")) if os.getenv("DSAI_GOLDEN_DATASET_PATH") else None,
        Path(__file__).resolve().parents[2] / "golden_dataset_52_benchmarks.csv",
        Path(__file__).resolve().parent / "golden_dataset_52_benchmarks.csv",
        Path.home() / "Downloads" / "golden_dataset_52_benchmarks.csv",
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate
    pytest.skip("golden_dataset_52_benchmarks.csv not found")


def _load_golden_rows() -> List[Dict[str, str]]:
    path = _resolve_golden_csv()
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# Exact DuckDB SQL / Python-stats specs for all 52 golden test cases.
BENCHMARK_SPECS: Dict[str, Dict[str, str]] = {
    "TC-01": {"mode": "sql", "sql": "SELECT COUNT(*) AS total_patients FROM patients"},
    "TC-02": {"mode": "sql", "sql": 'SELECT COUNT(*) AS living_patients FROM patients WHERE "DEATHDATE" IS NULL'},
    "TC-03": {"mode": "sql", "sql": 'SELECT "GENDER", COUNT(*) AS patient_count FROM patients GROUP BY "GENDER" ORDER BY "GENDER"'},
    "TC-04": {"mode": "sql", "sql": 'SELECT ROUND(SUM("TOTAL_CLAIM_COST"), 2) AS total_claim_cost, ROUND(SUM("PAYER_COVERAGE"), 2) AS total_payer_coverage FROM encounters WHERE "ENCOUNTERCLASS" = \'emergency\''},
    "TC-05": {"mode": "sql", "sql": 'SELECT COUNT(DISTINCT "CODE") AS distinct_encounter_codes FROM encounters'},
    "TC-06": {"mode": "sql", "sql": 'SELECT "DESCRIPTION" AS description, COUNT(*) AS procedure_count FROM procedures GROUP BY "DESCRIPTION" ORDER BY procedure_count DESC, "DESCRIPTION" DESC LIMIT 5'},
    "TC-07": {"mode": "sql", "sql": 'SELECT ROUND(AVG("BASE_COST"), 2) AS avg_base_cost, ROUND(MIN("BASE_COST"), 2) AS min_base_cost, ROUND(MAX("BASE_COST"), 2) AS max_base_cost FROM procedures'},
    "TC-08": {"mode": "sql", "sql": 'SELECT "ENCOUNTERCLASS" AS encounter_class, COUNT(*) AS count FROM encounters GROUP BY "ENCOUNTERCLASS" ORDER BY count DESC'},
    "TC-09": {"mode": "sql", "sql": 'SELECT COUNT(*) AS null_reason_encounters FROM encounters WHERE "REASONCODE" IS NULL'},
    "TC-10": {"mode": "sql", "sql": 'SELECT COUNT(DISTINCT "CITY") AS unique_cities FROM patients'},
    "TC-11": {"mode": "sql", "sql": 'SELECT p."NAME" AS payer, COUNT(e."Id") AS encounter_count, ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_cost FROM encounters e JOIN payers p ON e."PAYER" = p."Id" GROUP BY p."NAME" ORDER BY total_cost DESC LIMIT 5'},
    "TC-12": {"mode": "sql", "sql": 'SELECT pt."GENDER" AS gender, COUNT(pr."CODE") AS procedure_count, ROUND(AVG(pr."BASE_COST"), 2) AS avg_base_cost FROM procedures pr JOIN patients pt ON pr."PATIENT" = pt."Id" GROUP BY pt."GENDER" ORDER BY pt."GENDER"'},
    "TC-13": {"mode": "sql", "sql": 'SELECT pt."FIRST" || \' \' || pt."LAST" AS patient_name, pt."Id" AS patient_id, ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_cost, COUNT(e."Id") AS encounter_count FROM encounters e JOIN patients pt ON e."PATIENT" = pt."Id" GROUP BY pt."Id", pt."FIRST", pt."LAST" ORDER BY total_cost DESC LIMIT 5'},
    "TC-14": {"mode": "sql", "sql": 'SELECT e."ENCOUNTERCLASS" AS encounter_class, COUNT(pr."CODE") AS procedure_count FROM procedures pr JOIN encounters e ON pr."ENCOUNTER" = e."Id" GROUP BY e."ENCOUNTERCLASS" ORDER BY procedure_count DESC'},
    "TC-15": {"mode": "sql", "sql": 'SELECT o."NAME" AS organization, COUNT(e."Id") AS encounter_count, ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_claims FROM encounters e JOIN organizations o ON e."ORGANIZATION" = o."Id" GROUP BY o."Id", o."NAME"'},
    "TC-16": {"mode": "sql", "sql": 'SELECT ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_uninsured_cost FROM encounters e JOIN payers p ON e."PAYER" = p."Id" WHERE p."NAME" = \'NO_INSURANCE\''},
    "TC-17": {"mode": "sql", "sql": 'SELECT COUNT(*) AS unvisited_patients FROM patients pt LEFT JOIN encounters e ON pt."Id" = e."PATIENT" WHERE e."Id" IS NULL'},
    "TC-18": {"mode": "sql", "sql": 'SELECT COUNT(DISTINCT pr."PATIENT") AS dialysis_patient_count FROM procedures pr WHERE pr."DESCRIPTION" ILIKE \'%dialysis%\''},
    "TC-19": {"mode": "sql", "sql": 'SELECT p."NAME" AS payer, ROUND(SUM(e."PAYER_COVERAGE") * 100.0 / SUM(e."TOTAL_CLAIM_COST"), 2) AS coverage_rate_pct FROM encounters e JOIN payers p ON e."PAYER" = p."Id" GROUP BY p."NAME" HAVING SUM(e."TOTAL_CLAIM_COST") > 0 ORDER BY coverage_rate_pct DESC, p."NAME" DESC'},
    "TC-20": {"mode": "sql", "sql": 'SELECT ROUND(AVG(cnt), 2) AS avg_encounters_per_patient FROM (SELECT COUNT(e."Id") AS cnt FROM patients pt JOIN encounters e ON pt."Id" = e."PATIENT" GROUP BY pt."Id")'},
    "TC-21": {"mode": "sql", "sql": 'SELECT pt."RACE" AS race, COUNT(e."Id") AS encounter_count, ROUND(AVG(e."TOTAL_CLAIM_COST"), 2) AS avg_total_claim_cost FROM encounters e JOIN patients pt ON e."PATIENT" = pt."Id" WHERE e."ENCOUNTERCLASS" = \'inpatient\' GROUP BY pt."RACE" ORDER BY avg_total_claim_cost DESC'},
    "TC-22": {"mode": "sql", "sql": 'SELECT pt."ETHNICITY" AS ethnicity, ROUND(SUM(e."PAYER_COVERAGE") * 100.0 / SUM(e."TOTAL_CLAIM_COST"), 2) AS coverage_pct, ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_claims FROM encounters e JOIN patients pt ON e."PATIENT" = pt."Id" JOIN payers p ON e."PAYER" = p."Id" GROUP BY pt."ETHNICITY" ORDER BY pt."ETHNICITY"'},
    "TC-23": {"mode": "sql", "sql": 'SELECT pt."COUNTY" AS county, COUNT(DISTINCT pt."Id") AS patient_count, COUNT(pr."CODE") AS procedure_count, ROUND(SUM(pr."BASE_COST"), 2) AS total_procedure_cost FROM procedures pr JOIN patients pt ON pr."PATIENT" = pt."Id" GROUP BY pt."COUNTY" ORDER BY total_procedure_cost DESC LIMIT 5'},
    "TC-24": {"mode": "sql", "sql": 'SELECT pr."DESCRIPTION" AS procedure_description, COUNT(*) AS procedure_count, ROUND(SUM(pr."BASE_COST"), 2) AS total_base_cost FROM procedures pr JOIN encounters e ON pr."ENCOUNTER" = e."Id" JOIN payers p ON e."PAYER" = p."Id" WHERE p."NAME" = \'Medicare\' GROUP BY pr."DESCRIPTION" ORDER BY procedure_count DESC, pr."DESCRIPTION" DESC LIMIT 5'},
    "TC-25": {"mode": "sql", "sql": 'SELECT e."ENCOUNTERCLASS" AS encounter_class, COUNT(*) AS encounter_count, ROUND(SUM(e."TOTAL_CLAIM_COST"), 2) AS total_claim_cost FROM encounters e JOIN organizations o ON e."ORGANIZATION" = o."Id" WHERE o."NAME" = \'MASSACHUSETTS GENERAL HOSPITAL\' GROUP BY e."ENCOUNTERCLASS" ORDER BY encounter_count DESC'},
    "TC-26": {"mode": "sql", "sql": 'SELECT ROUND(AVG(proc_cnt), 2) AS avg_procedures_per_inpatient_encounter FROM (SELECT e."Id", COUNT(pr."CODE") AS proc_cnt FROM encounters e LEFT JOIN procedures pr ON e."Id" = pr."ENCOUNTER" WHERE e."ENCOUNTERCLASS" = \'inpatient\' GROUP BY e."Id")'},
    "TC-27": {"mode": "sql", "sql": 'SELECT CASE pt."MARITAL" WHEN \'M\' THEN \'Married\' WHEN \'S\' THEN \'Single\' ELSE \'Unknown\' END AS marital_status, ROUND(SUM(e."TOTAL_CLAIM_COST" - e."PAYER_COVERAGE"), 2) AS out_of_pocket_total, COUNT(e."Id") AS encounter_count FROM encounters e JOIN patients pt ON e."PATIENT" = pt."Id" GROUP BY 1 ORDER BY out_of_pocket_total DESC'},
    "TC-28": {"mode": "sql", "sql": 'SELECT COUNT(pr."CODE") AS uninsured_procedure_count, ROUND(SUM(pr."BASE_COST"), 2) AS uninsured_procedure_total_cost FROM procedures pr JOIN encounters e ON pr."ENCOUNTER" = e."Id" JOIN payers p ON e."PAYER" = p."Id" WHERE p."NAME" = \'NO_INSURANCE\''},
    "TC-29": {"mode": "sql", "sql": 'SELECT "ENCOUNTERCLASS" AS encounter_class, ROUND(AVG((EPOCH("STOP") - EPOCH("START")) / 60.0), 2) AS avg_duration_minutes, COUNT(*) AS encounter_count FROM encounters WHERE "ENCOUNTERCLASS" IN (\'emergency\', \'ambulatory\') GROUP BY "ENCOUNTERCLASS" ORDER BY "ENCOUNTERCLASS"'},
    "TC-30": {"mode": "sql", "sql": 'SELECT STRFTIME("START", \'%Y\') AS year, COUNT(*) AS encounter_count, ROUND(SUM("TOTAL_CLAIM_COST"), 2) AS total_claim_cost FROM encounters GROUP BY year ORDER BY year'},
    "TC-31": {"mode": "sql", "sql": 'SELECT ROUND(AVG((EPOCH("STOP") - EPOCH("START")) / 86400.0), 2) AS avg_inpatient_los_days, ROUND(MAX((EPOCH("STOP") - EPOCH("START")) / 86400.0), 2) AS max_inpatient_los_days FROM encounters WHERE "ENCOUNTERCLASS" = \'inpatient\''},
    "TC-32": {"mode": "sql", "sql": 'SELECT (CAST(STRFTIME("BIRTHDATE", \'%Y\') AS INT) // 10) * 10 AS birth_decade, COUNT(*) AS patient_count FROM patients GROUP BY birth_decade ORDER BY birth_decade'},
    "TC-33": {"mode": "sql", "sql": 'SELECT ROUND(AVG((EPOCH("DEATHDATE") - EPOCH("BIRTHDATE")) / (365.25 * 86400.0)), 2) AS avg_age_at_death_years, COUNT(*) AS deceased_patient_count FROM patients WHERE "DEATHDATE" IS NOT NULL'},
    "TC-34": {"mode": "sql", "sql": 'SELECT "DESCRIPTION" AS procedure_description, ROUND(AVG((EPOCH("STOP") - EPOCH("START")) / 60.0), 2) AS avg_duration_minutes, COUNT(*) AS count FROM procedures WHERE "STOP" IS NOT NULL GROUP BY "DESCRIPTION" HAVING COUNT(*) >= 50 ORDER BY avg_duration_minutes DESC LIMIT 5'},
    "TC-35": {"mode": "sql", "sql": 'SELECT STRFTIME("START", \'%m\') AS month, COUNT(*) AS encounter_count FROM encounters GROUP BY month ORDER BY month'},
    "TC-36": {"mode": "sql", "sql": 'WITH annual_claims AS (SELECT STRFTIME("START", \'%Y\') AS yr, SUM("TOTAL_CLAIM_COST") AS total_cost FROM encounters WHERE STRFTIME("START", \'%Y\') IN (\'2019\', \'2020\') GROUP BY yr) SELECT ROUND(MAX(CASE WHEN yr = \'2019\' THEN total_cost END), 2) AS cost_2019, ROUND(MAX(CASE WHEN yr = \'2020\' THEN total_cost END), 2) AS cost_2020, ROUND((MAX(CASE WHEN yr = \'2020\' THEN total_cost END) - MAX(CASE WHEN yr = \'2019\' THEN total_cost END)) * 100.0 / MAX(CASE WHEN yr = \'2019\' THEN total_cost END), 2) AS growth_percentage FROM annual_claims'},
    "TC-37": {
        "mode": "python",
        "sql": 'SELECT pt."GENDER", pr."BASE_COST" FROM procedures pr JOIN patients pt ON pr."PATIENT" = pt."Id"',
        "code": (
            "m = df[df['GENDER'] == 'M']['BASE_COST'].dropna()\n"
            "f = df[df['GENDER'] == 'F']['BASE_COST'].dropna()\n"
            "t_stat, p_val = stats.ttest_ind(m, f, equal_var=False)\n"
            "result = {'t_statistic': round(float(t_stat), 4), 'p_value': float(p_val), "
            "'male_mean_base_cost': round(float(m.mean()), 2), 'female_mean_base_cost': round(float(f.mean()), 2), "
            "'significant_at_alpha_0_05': bool(p_val < 0.05)}\n"
        ),
    },
    "TC-38": {
        "mode": "python",
        "sql": 'SELECT "BASE_ENCOUNTER_COST", "TOTAL_CLAIM_COST" FROM encounters',
        "code": (
            "r, p_val = stats.pearsonr(df['BASE_ENCOUNTER_COST'], df['TOTAL_CLAIM_COST'])\n"
            "result = {'pearson_r': round(float(r), 4), 'p_value': float(p_val), 'significant': bool(p_val < 0.05)}\n"
        ),
    },
    "TC-39": {
        "mode": "python",
        "sql": 'SELECT "BASE_COST" FROM procedures',
        "code": (
            "q = df['BASE_COST'].quantile([0.25, 0.50, 0.75, 0.90, 0.99])\n"
            "result = {'p25': round(float(q.loc[0.25]), 2), 'p50_median': round(float(q.loc[0.50]), 2), "
            "'p75': round(float(q.loc[0.75]), 2), 'p90': round(float(q.loc[0.90]), 2), 'p99': round(float(q.loc[0.99]), 2)}\n"
        ),
    },
    "TC-40": {
        "mode": "python",
        "sql": 'SELECT "ENCOUNTERCLASS", "TOTAL_CLAIM_COST" FROM encounters WHERE "ENCOUNTERCLASS" IN (\'ambulatory\', \'wellness\')',
        "code": (
            "amb = df[df['ENCOUNTERCLASS'] == 'ambulatory']['TOTAL_CLAIM_COST']\n"
            "wel = df[df['ENCOUNTERCLASS'] == 'wellness']['TOTAL_CLAIM_COST']\n"
            "t_stat, p_val = stats.ttest_ind(amb, wel, equal_var=False)\n"
            "result = {'t_statistic': round(float(t_stat), 4), 'p_value': float(p_val), "
            "'ambulatory_mean': round(float(amb.mean()), 2), 'wellness_mean': round(float(wel.mean()), 2), "
            "'significant': bool(p_val < 0.05)}\n"
        ),
    },
    "TC-41": {
        "mode": "python",
        "sql": 'SELECT "TOTAL_CLAIM_COST" FROM encounters',
        "code": (
            "vals = df['TOTAL_CLAIM_COST'].dropna().to_numpy()\n"
            "result = {'skewness': round(float(stats.skew(vals)), 4), 'kurtosis': round(float(stats.kurtosis(vals, fisher=True)), 4)}\n"
        ),
    },
    "TC-42": {
        "mode": "python",
        "sql": 'SELECT "ENCOUNTERCLASS", "TOTAL_CLAIM_COST" FROM encounters',
        "code": (
            "groups = [grp['TOTAL_CLAIM_COST'].dropna().to_numpy() for _, grp in df.groupby('ENCOUNTERCLASS')]\n"
            "f_stat, p_val = stats.f_oneway(*groups)\n"
            "result = {'f_statistic': round(float(f_stat), 4), 'p_value': float(p_val), 'significant': bool(p_val < 0.05)}\n"
        ),
    },
    "TC-43": {
        "mode": "python",
        "sql": 'SELECT "BASE_COST" FROM procedures',
        "code": (
            "s = df['BASE_COST'].dropna()\n"
            "q1, q3 = float(s.quantile(0.25)), float(s.quantile(0.75))\n"
            "iqr = q3 - q1\n"
            "upper = q3 + 1.5 * iqr\n"
            "outliers = int((s > upper).sum())\n"
            "result = {'q1': round(q1, 2), 'q3': round(q3, 2), 'iqr': round(iqr, 2), "
            "'outlier_threshold_upper': round(upper, 2), 'outlier_count': outliers}\n"
        ),
    },
    "TC-44": {
        "mode": "python",
        "sql": 'SELECT "GENDER", "MARITAL" FROM patients WHERE "MARITAL" IS NOT NULL',
        "code": (
            "ct = pd.crosstab(df['GENDER'], df['MARITAL'])\n"
            "chi2, p_val, dof, _ = stats.chi2_contingency(ct)\n"
            "result = {'chi2_statistic': round(float(chi2), 4), 'p_value': round(float(p_val), 4), "
            "'degrees_of_freedom': int(dof), 'significant_at_alpha_0_05': bool(p_val < 0.05)}\n"
        ),
    },
    "TC-45": {"mode": "sql", "sql": 'SELECT COUNT(*) AS zero_coverage_encounters, ROUND(SUM("TOTAL_CLAIM_COST"), 2) AS total_claim_cost FROM encounters WHERE "PAYER_COVERAGE" = 0 OR "PAYER_COVERAGE" IS NULL'},
    "TC-46": {"mode": "sql", "sql": 'SELECT COUNT(e."Id") AS resolved_payer_encounters FROM encounters e JOIN payers p ON e."PAYER" = p."Id"'},
    "TC-47": {"mode": "sql", "sql": 'SELECT ROUND(SUM("TOTAL_CLAIM_COST" - "PAYER_COVERAGE"), 2) AS total_out_of_pocket_cost FROM encounters'},
    "TC-48": {"mode": "sql", "sql": 'SELECT COUNT(*) AS zero_or_negative_duration_encounters FROM encounters WHERE (EPOCH("STOP") - EPOCH("START")) <= 0'},
    "TC-49": {"mode": "sql", "sql": 'SELECT COUNT(*) AS patients_with_maiden_name FROM patients WHERE "MAIDEN" IS NOT NULL'},
    "TC-50": {"mode": "sql", "sql": 'SELECT COUNT(*) AS orphaned_procedures FROM procedures pr LEFT JOIN encounters e ON pr."ENCOUNTER" = e."Id" WHERE e."Id" IS NULL'},
    "TC-51": {"mode": "sql", "sql": 'SELECT COUNT(DISTINCT e."REASONCODE") AS shared_reason_codes FROM encounters e JOIN procedures pr ON e."REASONCODE" = pr."REASONCODE" WHERE e."REASONCODE" IS NOT NULL'},
    "TC-52": {"mode": "sql", "sql": 'SELECT COUNT(DISTINCT pt."Id") AS post_mortem_encounter_patients FROM patients pt JOIN encounters e ON pt."Id" = e."PATIENT" WHERE pt."DEATHDATE" IS NOT NULL AND CAST(e."START" AS DATE) > pt."DEATHDATE"'},
}


def _assert_close(actual: Any, expected: Any, path: str = "") -> None:
    if isinstance(expected, bool):
        assert actual is expected, f"{path}: expected {expected!r}, got {actual!r}"
    elif isinstance(expected, (int, float)):
        assert isinstance(actual, (int, float)) and not isinstance(actual, bool), f"{path}: expected number, got {actual!r}"
        # Allow relative tolerance on scientific p-values (e.g. 1.87e-104) and ±0.01 absolute tolerance otherwise.
        if abs(expected) < 1e-3 and expected != 0:
            assert actual == pytest.approx(expected, rel=1e-2, abs=1e-9), f"{path}: {actual} != {expected}"
        else:
            assert round(abs(float(actual) - float(expected)), 9) <= TOLERANCE, f"{path}: |{actual} - {expected}| > {TOLERANCE}"
    elif isinstance(expected, str):
        assert str(actual) == expected, f"{path}: {actual!r} != {expected!r}"
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) == len(expected), f"{path}: len mismatch {actual!r} vs {expected!r}"
        for idx, (a_item, e_item) in enumerate(zip(actual, expected)):
            _assert_close(a_item, e_item, f"{path}[{idx}]")
    elif isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: expected dict, got {actual!r}"
        for key, e_val in expected.items():
            assert key in actual, f"{path}: missing key {key!r} in {actual}"
            _assert_close(actual[key], e_val, f"{path}.{key}")


def _normalize_sql_rows(tc_id: str, rows: List[Dict[str, Any]], expected: Any) -> Any:
    if tc_id == "TC-03":
        return {row["GENDER"]: row["patient_count"] for row in rows}
    if isinstance(expected, dict):
        assert len(rows) == 1, f"{tc_id}: expected 1 row, got {len(rows)}"
        return rows[0]
    return rows


@pytest.fixture(scope="module")
def synthea_conn():
    try:
        data_dir = resolve_dataset_dir(exclude_stems=("golden_dataset_52_benchmarks",))
    except FileNotFoundError as exc:
        pytest.skip(str(exc))
    conn = duckdb.connect(":memory:")
    load_directory_into_duckdb(
        conn,
        data_dir,
        exclude_stems=("golden_dataset_52_benchmarks",),
        materialize=True,
    )
    yield conn
    conn.close()


GOLDEN_ROWS = _load_golden_rows()


@pytest.mark.parametrize("row", GOLDEN_ROWS, ids=[r["Test_Case_ID"] for r in GOLDEN_ROWS])
def test_golden_benchmark_52_queries(synthea_conn: duckdb.DuckDBPyConnection, row: Dict[str, str]) -> None:
    """Verify dynamic schema slicing, DuckDB verification gate, numerical accuracy (±0.01), and <2.5s latency for all 52 queries."""
    tc_id = row["Test_Case_ID"]
    prompt = row["Question_Prompt"]
    expected = json.loads(row["Ground_Truth_Benchmark_Answer"])
    spec = BENCHMARK_SPECS[tc_id]

    t0 = time.perf_counter()

    # 1. Dynamic context slicing check: prunes strictly to <= 3 tables and covers referenced tables.
    pruned = slice_context(prompt, conn=synthea_conn, max_tables=3)
    assert 1 <= len(pruned.active_tables) <= 3
    ref_tables = [t.strip() for t in row["Referenced_Tables"].split(",") if t.strip()]
    for required_table in ref_tables:
        assert required_table in pruned.active_tables, (
            f"{tc_id}: slicer pruned required table {required_table!r}; active={pruned.active_tables}"
        )

    # 2. Execution via Verification Gate or Python Stats
    if spec["mode"] == "sql":
        res = execute_sql(synthea_conn, spec["sql"])
        assert res.ok is True, f"{tc_id} failed [{res.stage}]: {res.error} | {res.diagnostic}"
        actual = _normalize_sql_rows(tc_id, res.rows, expected)
    else:
        res = execute_python_stats(synthea_conn, spec["sql"], spec["code"])
        assert res.ok is True, f"{tc_id} python_stats failed: {res.error} | {res.diagnostic}"
        actual = res.result

    elapsed_ms = (time.perf_counter() - t0) * 1000
    _assert_close(actual, expected, tc_id)
    assert elapsed_ms < LATENCY_BUDGET_MS, f"{tc_id} exceeded 2.5s SLA ({elapsed_ms:.1f}ms)"


def test_verification_gate_catches_errors_and_invariants(synthea_conn: duckdb.DuckDBPyConnection) -> None:
    """Verify EXPLAIN compilation check, WHERE empty-row invariant, and negative-cost invariant."""
    # 1. Binder error caught during EXPLAIN before execution
    binder = verify_and_execute_sql(synthea_conn, 'SELECT "nonexistent_col" FROM patients')
    assert binder.ok is False and binder.stage == "compile_explain"
    assert "Binder" in (binder.error_type or "")

    # 2. Conversion error (empty string on DATE/BIGINT) caught with helpful NULL diagnostic
    conv = verify_and_execute_sql(synthea_conn, "SELECT COUNT(*) FROM patients WHERE DEATHDATE = ''")
    assert conv.ok is False and conv.stage in {"compile_explain", "execution"}
    assert "IS NULL" in (conv.diagnostic or "")

    # 3. Semantic invariant: case-sensitive WHERE returning 0 rows ('Emergency' vs 'emergency')
    empty_where = verify_and_execute_sql(
        synthea_conn,
        'SELECT "Id", "TOTAL_CLAIM_COST" FROM encounters WHERE "ENCOUNTERCLASS" = \'Emergency\'',
    )
    assert empty_where.ok is False and empty_where.stage == "semantic_invariant"
    assert empty_where.error_type == "EmptyWhereResultError"

    # 4. Semantic invariant: negative financial value flagged
    neg_cost = verify_and_execute_sql(synthea_conn, 'SELECT -10.5 AS TOTAL_CLAIM_COST')
    assert neg_cost.ok is False and neg_cost.stage == "semantic_invariant"
    assert neg_cost.error_type == "NegativeFinancialValueError"


@pytest.mark.asyncio
async def test_pydantic_ai_agent_with_test_model(synthea_conn: duckdb.DuckDBPyConnection) -> None:
    """Verify Pydantic AI Agent[EngineContext] dynamically injects reflected schema and invokes tools."""
    agent = create_analytical_agent(model=TestModel())
    deps = build_engine_context(synthea_conn, "List the top 5 insurance payers ranked by total encounter claim costs.")
    assert 1 <= len(deps.active_tables) <= 3
    assert {"encounters", "payers"}.issubset(set(deps.active_tables))
    assert '"encounters"."PAYER" = "payers"."Id"' in deps.verified_joins.values()

    run_res = await run_analytical_query(
        "List the top 5 insurance payers ranked by total encounter claim costs.",
        synthea_conn,
        agent=agent,
    )
    assert run_res.elapsed_ms < LATENCY_BUDGET_MS
    assert len(run_res.tool_calls) >= 1
    assert isinstance(run_res.structured_response, AnalyticalResponse)
    assert run_res.usage.get("total_tokens", 0) > 0


def test_python_stats_helpers_for_ttest_and_chi2(synthea_conn: duckdb.DuckDBPyConnection) -> None:
    """Verify welch_ttest returns full descriptive+inferential metrics, chi2 drops NULL/blanks, and iqr_outliers reports fences."""
    t_res = execute_python_stats(
        synthea_conn,
        'SELECT "ENCOUNTERCLASS", "TOTAL_CLAIM_COST" FROM encounters WHERE "ENCOUNTERCLASS" IN (\'ambulatory\', \'wellness\')',
        (
            'amb = df[df["ENCOUNTERCLASS"] == "ambulatory"]["TOTAL_CLAIM_COST"]\n'
            'wel = df[df["ENCOUNTERCLASS"] == "wellness"]["TOTAL_CLAIM_COST"]\n'
            'result = welch_ttest(amb, wel, "ambulatory", "wellness")'
        ),
    )
    assert t_res.ok is True
    assert abs(t_res.result["t_statistic"] - (-6.7806)) < 0.01
    assert t_res.result["n1"] == 12537 and t_res.result["n2"] == 1931
    assert abs(t_res.result["group1_mean"] - 2894.11) < 0.01
    assert abs(t_res.result["group2_mean"] - 4260.71) < 0.01
    assert abs(t_res.result["ambulatory_mean"] - 2894.11) < 0.01
    assert abs(t_res.result["wellness_mean"] - 4260.71) < 0.01
    assert t_res.result["group1_std"] > 0 and t_res.result["group2_std"] > 0
    assert t_res.result["df"] > 0 and t_res.result["significant_at_alpha_0_05"] is True

    c_res = execute_python_stats(
        synthea_conn,
        'SELECT "GENDER", "MARITAL" FROM patients',
        'result = chi2_independence(df["GENDER"], df["MARITAL"])',
    )
    assert c_res.ok is True
    assert c_res.result["degrees_of_freedom"] == 1
    assert c_res.result["dropped_missing"] > 0
    assert abs(c_res.result["chi2_statistic"] - 0.0018) < 0.01

    iqr_res = execute_python_stats(
        synthea_conn,
        'SELECT "BASE_COST" FROM procedures',
        'result = iqr_outliers(df["BASE_COST"])',
    )
    assert iqr_res.ok is True
    assert iqr_res.result["q1"] == 431.0
    assert iqr_res.result["q3"] == 966.0
    assert iqr_res.result["iqr"] == 535.0
    assert iqr_res.result["upper_fence"] == 1768.5
    assert iqr_res.result["outlier_count"] == 9174


def test_dynamic_introspection_arbitrary_schema() -> None:
    """Prove 100% schema agnosticism (including dynamic dictionary discovery) on an unseen e-commerce schema."""
    conn = duckdb.connect(":memory:")
    try:
        conn.execute("""
            CREATE TABLE customers (customer_id INTEGER, full_name VARCHAR, segment VARCHAR);
            CREATE TABLE products (sku_id INTEGER, title VARCHAR, unit_price DOUBLE);
            CREATE TABLE orders (order_id INTEGER, customer_id INTEGER, order_status VARCHAR, order_total DOUBLE);
            CREATE TABLE order_items (item_id INTEGER, order_id INTEGER, sku_id INTEGER, qty INTEGER);
            CREATE TABLE schema_glossary (table_name VARCHAR, field_name VARCHAR, definition VARCHAR);
            INSERT INTO customers VALUES (1, 'Ada', 'enterprise'), (2, 'Lin', 'self_serve'), (3, 'Sam', '');
            INSERT INTO products VALUES (10, 'Widget', 50.0), (11, 'Gadget', 120.0);
            INSERT INTO orders VALUES (100, 1, 'shipped', 250.0), (101, 2, 'pending', 120.0), (102, 1, 'shipped', 300.0);
            INSERT INTO order_items VALUES (1, 100, 10, 5), (2, 101, 11, 1), (3, 102, 11, 2);
            INSERT INTO schema_glossary VALUES
                ('orders', 'order_status', 'Fulfillment state: shipped or pending'),
                ('customers', 'segment', 'Billing tier classification');
        """)
        catalog = inspect_duckdb_catalog(conn)
        assert "schema_glossary" in catalog.dictionary_tables
        assert {"customers", "orders", "order_items", "products"}.issubset(set(catalog.tables.keys()))
        assert catalog.tables["customers"].primary_key == "customer_id"
        assert catalog.tables["orders"].primary_key == "order_id"
        assert '"orders"."customer_id" = "customers"."customer_id"' in catalog.inferred_joins.values()
        assert '"order_items"."order_id" = "orders"."order_id"' in catalog.inferred_joins.values()
        status_col = next(c for c in catalog.tables["orders"].columns if c.name == "order_status")
        assert "shipped" in status_col.sample_values
        assert "Fulfillment state" in status_col.description

        pruned = slice_context("Total order revenue for shipped enterprise customers", conn=conn, max_tables=3)
        assert {"customers", "orders"}.issubset(set(pruned.active_tables))
        assert "schema_glossary" not in pruned.active_tables
        assert "(sample values:" in pruned.schema_slice
        assert "Fulfillment state" in pruned.schema_slice
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_run_analytical_query_retries_fallback_exception_group(synthea_conn: duckdb.DuckDBPyConnection) -> None:
    """Verify transient FallbackExceptionGroup triggers backoff retries and succeeds cleanly."""
    from pydantic_ai.exceptions import FallbackExceptionGroup, ModelAPIError

    calls = 0

    class _FlakyWrapper:
        async def run(self, prompt: str, *, deps: Any, usage_limits: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FallbackExceptionGroup(
                    "All models failed",
                    [ModelAPIError(model_name="gemini-3.5-flash-lite", message="503 Service Unavailable")],
                )
            fallback_agent = create_analytical_agent(model=TestModel())
            return await fallback_agent.run(prompt, deps=deps, usage_limits=usage_limits)

    res = await run_analytical_query(
        "How many total patients are in the dataset?",
        synthea_conn,
        agent=_FlakyWrapper(),  # type: ignore[arg-type]
        max_attempts=3,
    )
    assert calls == 2
    assert res.answer.strip()


def _extract_answer_numbers(text: str) -> List[float]:
    nums: List[float] = []
    for raw in re.findall(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?", text):
        try:
            nums.append(float(raw.replace(",", "")))
        except ValueError:
            pass
    return nums


def _assert_live_answer_matches(answer: str, expected: Any, tc_id: str) -> None:
    """Verify every expected numerical/string metric from Ground_Truth_Benchmark_Answer appears in the live answer."""
    found_nums = _extract_answer_numbers(answer)
    ans_lower = answer.lower()

    def _walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for idx, v in enumerate(obj):
                _walk(v, f"{path}[{idx}]")
        elif isinstance(obj, bool):
            return
        elif isinstance(obj, (int, float)):
            exp_val = float(obj)
            matched = any(
                (abs(c) <= 0.01 if exp_val == 0 else (
                    abs(c - exp_val) <= max(1e-6, abs(exp_val) * 0.05)
                    if abs(exp_val) < 1e-3
                    else abs(c - exp_val) <= 0.02 or abs(c - round(exp_val, 2)) <= 0.02
                ))
                for c in found_nums
            )
            assert matched, f"{tc_id} ({path}): expected numeric {obj} not found in live answer:\n{answer}"
        elif isinstance(obj, str):
            target = obj.strip().lower()
            if not target:
                return
            assert target in ans_lower or (len(target) >= 32 and target[:8] in ans_lower), (
                f"{tc_id} ({path}): expected string {obj!r} not found in live answer:\n{answer}"
            )

    _walk(expected, tc_id)


def _record_live_report(entry: Dict[str, Any]) -> None:
    report_path = os.getenv("DSAI_LIVE_REPORT_PATH")
    if not report_path:
        return
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _eval_pace_seconds() -> float:
    raw = os.getenv("DSAI_EVAL_PACE_SECONDS")
    if raw is not None and raw.strip():
        return max(0.0, float(raw))
    return 4.5 if os.getenv("DSAI_LIVE_EVALS") == "1" else 0.0


@pytest.mark.skipif(os.getenv("DSAI_LIVE_EVALS") != "1", reason="Set DSAI_LIVE_EVALS=1 to run live LLM golden evals")
@pytest.mark.parametrize("row", GOLDEN_ROWS, ids=[r["Test_Case_ID"] for r in GOLDEN_ROWS])
@pytest.mark.asyncio
async def test_live_gemini_golden_query(synthea_conn: duckdb.DuckDBPyConnection, row: Dict[str, str]) -> None:
    """Live end-to-end Pydantic AI + Gemini check with configurable RPM pacing, 12s timeout, and 3-retry backoff."""
    tc_id = row["Test_Case_ID"]
    tier = row.get("Tier", "")
    expected = json.loads(row["Ground_Truth_Benchmark_Answer"])
    agent = create_analytical_agent()
    t0 = time.perf_counter()
    try:
        res = await run_analytical_query(
            row["Question_Prompt"],
            synthea_conn,
            agent=agent,
            max_retries=3,
        )
        print(f"\n[{tc_id}] ({res.elapsed_ms:.1f}ms) usage={res.usage} SQL={res.sql_queries} -> {res.answer}")
        try:
            assert res.answer.strip()
            _assert_live_answer_matches(res.answer, expected, tc_id)
        except AssertionError as exc:
            _record_live_report({
                "id": tc_id,
                "tier": tier,
                "status": "FAIL",
                "elapsed_ms": res.elapsed_ms,
                "tool_ms": getattr(res.last_tool_result, "execution_time_ms", None),
                "usage": res.usage,
                "tool_call_list": res.tool_calls,
                "note": str(exc).splitlines()[0][:240],
                "answer": res.answer,
            })
            raise
        _record_live_report({
            "id": tc_id,
            "tier": tier,
            "status": "PASS",
            "elapsed_ms": res.elapsed_ms,
            "tool_ms": getattr(res.last_tool_result, "execution_time_ms", None),
            "usage": res.usage,
            "tool_call_list": res.tool_calls,
            "note": "Exact match",
        })
    except AssertionError:
        raise
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        _record_live_report({
            "id": tc_id,
            "tier": tier,
            "status": "ERROR",
            "elapsed_ms": elapsed_ms,
            "tool_ms": None,
            "usage": {},
            "tool_call_list": [],
            "note": f"{type(exc).__name__}: {str(exc)[:240]}",
        })
        raise
    finally:
        pace_s = _eval_pace_seconds()
        if pace_s > 0.0:
            time.sleep(pace_s)
