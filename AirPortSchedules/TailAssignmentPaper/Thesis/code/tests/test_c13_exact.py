"""Regression tests for the exact minute-level C13 (the default) and the
independent departure + positioning validator."""
import json
import sys
from pathlib import Path

import pytest
from pyomo.environ import value

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from model import MILP_Sheduler
from validate_maintenance import validate_solved_model

WITNESS = ROOT / "data" / "c13_witness" / "c13_split_gap_test.json"
DAY = 1440


def _instance(tmp_path, flights, threshold, prior=0):
    """One aircraft starting at M; only M can host an A check."""
    data = {
        "Flights": flights,
        "Aircrafts": [0],
        "AIRCRAFT_INIT_POS": {"0": "M"},
        "Cost_Matrix": [[100]] * len(flights),
        "Maintenance_Thresholds": {"A": threshold, "B": 999999, "C": 999999, "D": 999999},
        "Maintenance_Durations": {"A": 60, "B": 2880, "C": 20160, "D": 60480},
        "Station_Capacity": {"M": 1},
        "Initial_Checks": {"A": {"0": prior}, "B": {"0": 0},
                           "C_Days": {"0": 0}, "D_Days": {"0": 0}},
    }
    path = tmp_path / "c13_case.json"
    path.write_text(json.dumps(data))
    return path


def _solve(path, c13_formulation="exact", **build):
    scheduler = MILP_Sheduler(str(path), enabled_checks=["A"])
    scheduler.build_model(allow_ferry=False, c13_formulation=c13_formulation, **build)
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=60, warm_start=False)
    return scheduler, result


def _check_flights(scheduler):
    """Flights followed by a selected A-check trigger."""
    model = scheduler.model
    return sorted(i for (i, _j, _d, c) in model.Z if value(model.z[i, _j, _d, c]) > 0.5)


@pytest.mark.parametrize("c13_formulation, feasible",
                         [("exact", False), ("split", True), ("paper", True)])
def test_split_gap_witness_is_rejected_only_by_exact_c13(c13_formulation, feasible):
    """Day 2 flies 450 minutes away from M with a 270-minute A threshold."""
    scheduler, result = _solve(WITNESS, c13_formulation)
    assert result["solution_loaded"] is feasible
    if feasible:
        violations = validate_solved_model(scheduler)
        assert any(v["flight"] == 4 and v["counter_min"] >= 300 for v in violations)


@pytest.mark.parametrize("last_destination, feasible", [("M", True), ("X", False)])
def test_departure_at_threshold_needs_a_check_after_that_flight(
        tmp_path, last_destination, feasible):
    """F1 departs at 150 < 200 and lands at 250 (crossing flight).  F2 departs
    at 250 >= 200, so it is allowed only as a positioning flight into a check."""
    path = _instance(tmp_path, [[0, "M", "X", 100, 250], [1, "X", "Y", 300, 400],
                                [2, "Y", last_destination, 500, 600]], threshold=200)
    scheduler, result = _solve(path)
    assert result["solution_loaded"] is feasible
    if feasible:
        assert _check_flights(scheduler) == [2]
        assert validate_solved_model(scheduler) == []


@pytest.mark.parametrize("threshold, feasible", [(200, False), (201, True)])
def test_threshold_is_strict_at_departure(tmp_path, threshold, feasible):
    """F1 departs with exactly 200 flight minutes and no check can follow it."""
    path = _instance(tmp_path, [[0, "M", "X", 100, 300], [1, "X", "Y", 400, 450]],
                     threshold=threshold)
    _scheduler, result = _solve(path)
    assert result["solution_loaded"] is feasible


@pytest.mark.parametrize("prior, use_existing_hrs, feasible",
                         [(950, True, False), (850, True, True), (950, False, True)])
def test_prior_minutes_count_towards_the_first_departures(
        tmp_path, prior, use_existing_hrs, feasible):
    path = _instance(tmp_path, [[0, "M", "X", 100, 200],
                                [1, "X", "Y", DAY + 100, DAY + 200],
                                [2, "Y", "M", DAY + 300, DAY + 400]],
                     threshold=1000, prior=prior)
    scheduler, result = _solve(path, use_existing_hrs=use_existing_hrs)
    assert result["solution_loaded"] is feasible
    if feasible and use_existing_hrs:
        assert _check_flights(scheduler) == [2]


def test_counters_rebuilt_from_assignments_satisfy_every_c13_row(tmp_path):
    """MIP starts and certificates rebuild the counters from x and z only."""
    path = _instance(tmp_path, [[0, "M", "M", 100, 140], [1, "M", "M", 300, 400],
                                [2, "M", "M", DAY + 100, DAY + 260],
                                [3, "M", "X", 2 * DAY + 100, 2 * DAY + 220]],
                     threshold=150, prior=100)
    scheduler, result = _solve(path)
    assert result["solution_loaded"]
    model = scheduler.model
    for variable in list(model.c13_cum.values()) + list(model.c13_level.values()):
        variable.set_value(None)
    scheduler._set_c13_exact_values()
    for row in model.c13.values():
        body = value(row.body)
        assert row.lower is None or body >= value(row.lower) - 1e-6
        assert row.upper is None or body <= value(row.upper) + 1e-6
