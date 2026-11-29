import json

import pytest
from pyomo.environ import SolverFactory

from generate_bts_benchmark import Leg, build_instance, sha256, write_json
from run_bts_pilot import (
    audit_dataset,
    fleet_lower_bound,
    overlap_violations,
    run_one,
    summarize_runs,
    verified_inputs,
)


def tied_departures(tmp_path):
    instance = build_instance(
        [[Leg(1, "AAA", "BBB", 60, 120)], [Leg(2, "AAA", "BBB", 60, 120)]],
        2, 7, 1.0, 0, "fixture",
    )
    instance["Cost_Matrix"] = [[1, 100], [1, 100]]
    path = tmp_path / "instance.json"
    write_json(path, instance)
    return path, instance


@pytest.mark.parametrize("solver_name", ["cplex", "highs"])
def test_actual_solver_replays_invalid_basic_and_valid_corrected_solutions(tmp_path, solver_name):
    if not SolverFactory(solver_name).available(False):
        pytest.skip(f"{solver_name} unavailable")
    path, instance = tied_departures(tmp_path)
    basic, basic_schedule = run_one(path, "basic_balance", tmp_path / "basic.log", solver_name)
    corrected, corrected_schedule = run_one(path, "pairwise_overlap", tmp_path / "corrected.log", solver_name)
    assert basic["status"] == corrected["status"] == "optimal"
    assert basic["objective"] == 2
    assert basic["replay_status"] == "FAIL"
    assert basic["physical_objective"] is None
    assert basic["model_row_violations"] == 0
    assert basic["overlap_pairs"] == 1
    assert basic_schedule["overlaps"][0]["same_origin_and_departure"]
    assert corrected["objective"] == corrected["physical_objective"] == 101
    assert corrected["replay_status"] == "PASS"
    assert corrected["overlap_pairs"] == 0
    assert corrected_schedule["replay"]["status"] == "PASS"
    assert corrected["vars"] == basic["vars"]
    assert corrected["constraints"] > basic["constraints"]
    assert basic["cpu_s"] is None and not basic["warm_start"]
    assert fleet_lower_bound(instance) == 2
    summary = summarize_runs([basic, corrected])
    assert summary["pairs"]["jointly_optimal_and_physically_valid"] == 0
    assert summary["pairs"]["valid_objective_difference_max_abs"] is None


def test_inventory_tampering_fails_before_any_solve(tmp_path):
    path, _ = tied_departures(tmp_path)
    write_json(tmp_path / "manifest.json", {
        "status": "COMPLETE", "unique_instance_count": 1,
        "instances": {"case": {"path": path.name, "sha256": sha256(path)}}, "files": {},
    })
    _, paths = verified_inputs(tmp_path)
    assert paths == [path]
    path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Instance hash mismatch"):
        verified_inputs(tmp_path)


def test_dataset_audit_does_not_confuse_unsupported_with_infeasible(tmp_path):
    path, instance = tied_departures(tmp_path)
    output = tmp_path / "audit"
    output.mkdir()
    report = audit_dataset([path], output)
    assert report == {
        "inputs": 1, "routing_pass": 1, "option_a_supported": 0,
        "option_b_supported": 0, "inputs_with_cross_midnight": 0,
        "inputs_with_departure_ties": 1, "source_clusters": 1, "maintenance_solved": 0,
    }
    assert overlap_violations(instance, instance["Routing_Certificate"]) == []
    diagnostics = json.loads((output / "input_audit_details.json").read_text())
    assert any("Service_Windows" in error for error in
               diagnostics[path.stem]["option_a"]["errors"])
    instance["Parameters"]["Minimum_Fleet"] = 1
    write_json(path, instance)
    with pytest.raises(ValueError, match="minimum-fleet discrepancy"):
        audit_dataset([path], output)


def test_summary_retains_timeouts_without_incumbents_and_rejects_missing_pairs():
    base = {
        "stem": "x", "status": "maxTimeLimit", "loaded": False,
        "replay_status": "NO_INCUMBENT", "gap_pct": None, "solve_wall_s": 10.5,
        "build_s": 1, "total_wall_s": 12, "overlap_pairs": 0, "max_overlap_minutes": 0,
        "objective": None,
    }
    rows = [{**base, "profile": profile} for profile in ("basic_balance", "pairwise_overlap")]
    summary = summarize_runs(rows)
    assert summary["basic_balance"]["no_incumbent"] == 1
    assert summary["basic_balance"]["model_gap_min_pct"] is None
    assert summary["basic_balance"]["mean_solve_wall_s"] == 10.5
    assert summary["pairs"]["jointly_optimal_and_physically_valid"] == 0
    with pytest.raises(ValueError, match="No results"):
        summarize_runs(rows[:1])
    with pytest.raises(ValueError, match="Duplicate"):
        summarize_runs(rows + rows)
