"""Known-answer A-only cases for the policy-matched paper formulations."""

import json

import pytest
from pyomo.environ import SolverFactory, TerminationCondition, value

from src.compact_a_event_model import (
    UniformFlexibleDayMILPScheduler,
    UniformFlexibleEventMILPScheduler,
)
from src.validate_maintenance import validate_solved_model


@pytest.fixture(scope="module")
def solver():
    backend = SolverFactory("highs")
    if not backend.available(exception_flag=False):
        pytest.skip("HiGHS is required for the A-check boundary solves")
    backend.options["time_limit"] = 10
    return backend


@pytest.mark.parametrize("builder", [UniformFlexibleDayMILPScheduler, UniformFlexibleEventMILPScheduler])
@pytest.mark.parametrize(
    "flights,tails,initial,capacity,expected",
    [
        pytest.param([[10, 20]], 1, 5, 1, 100, id="first-arrival-exact-limit"),
        pytest.param([[10, 20]], 1, 6, 1, None, id="arrival-over-limit-cannot-reset-retroactively"),
        pytest.param([[1420, 1430], [1480, 1490]], 1, 0, 1, 300, id="overnight-check-before-final-flight"),
        pytest.param([[1420, 1430], [1479, 1489]], 1, 0, 1, None, id="overnight-release-one-minute-short"),
        pytest.param([[0, 10], [0, 10], [60, 70], [60, 70]], 2, 0, 2, 600, id="two-bays"),
        pytest.param([[0, 10], [0, 10], [60, 70], [60, 70]], 2, 0, 1, None, id="simultaneous-required-checks-one-bay"),
    ],
)
def test_a_check_boundaries(builder, flights, tails, initial, capacity, expected, tmp_path, solver):
    aircraft = list(range(tails))
    instance = {
        "Aircrafts": aircraft,
        "AIRCRAFT_INIT_POS": {str(tail): "M" for tail in aircraft},
        "Flights": [[fid, "M", "M", *times] for fid, times in enumerate(flights, 1)],
        "Cost_Matrix": [[100] * tails for _ in flights],
        "Maintenance_Families": ["A"],
        "Maintenance_Thresholds": {"A": 15, "B": 99999, "C": 9999, "D": 9999},
        "Maintenance_Durations": {"A": 20, "B": 20, "C": 20, "D": 20},
        "Station_Capacity": {"M": capacity},
        "Initial_Checks": {"A": {str(tail): initial for tail in aircraft}},
    }
    path = tmp_path / "a_check_boundary.json"
    path.write_text(json.dumps(instance), encoding="utf-8")
    scheduler = builder(str(path))
    model = scheduler.build_model()
    result = solver.solve(model, load_solutions=False)
    if expected is None:
        assert result.solver.termination_condition == TerminationCondition.infeasible
    else:
        assert result.solver.termination_condition == TerminationCondition.optimal
        model.solutions.load_from(result)
        assert value(model.obj) == pytest.approx(expected)
        assert validate_solved_model(scheduler) == []
