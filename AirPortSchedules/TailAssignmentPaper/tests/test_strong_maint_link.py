import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from model import MILP_Sheduler, Scheduler


SOURCE = ROOT / "data" / "feasible_family_smoke" / "A" / "DataCplex_density=0.5_p=4_h=7_test_0.json"


def test_minute_calendar_thresholds_force_due_checks(tmp_path):
    day = 1440
    data = {
        "Flights": [[i, "M", "M", 100, 200] for i in range(3)],
        "Aircrafts": [0, 1, 2],
        "AIRCRAFT_INIT_POS": {str(i): "M" for i in range(3)},
        "Cost_Matrix": [[1 if i == j else 10000 for j in range(3)] for i in range(3)],
        "Maintenance_Thresholds": {"A": 27000, "B": 210 * day,
                                   "C": 600 * day, "D": 2880 * day},
        "Maintenance_Durations": {"A": 360, "B": 2 * day,
                                  "C": 10 * day, "D": 30 * day},
        "Station_Capacity": {"M": 3},
        "Initial_Checks": {
            "A": {"0": 0, "1": 0, "2": 0},
            "B": {"0": 206 * day, "1": 0, "2": 0},
            "C": {"0": 0, "1": 596 * day, "2": 0},
            "D": {"0": 0, "1": 0, "2": 2876 * day},
        },
        "Maintenance_Basis": {"A": "flight", "B": "calendar",
                              "C": "calendar", "D": "calendar"},
        "Units": {"Maintenance_Thresholds": "minutes", "Initial_Checks": "minutes"},
        "Parameters": {"Target_Horizon_Days": 7},
    }
    path = tmp_path / "calendar_minutes.json"
    path.write_text(json.dumps(data))
    scheduler = MILP_Sheduler(str(path))
    model = scheduler.build_model(allow_checks_beyond_horizon=True)
    assert scheduler.check_days == {"A": None, "B": 210, "C": 600, "D": 2880}
    assert len(model.c12b) == 3
    assert any("z[0,0,2,B]" in str(row.expr) and "x[0,0]" in str(row.expr)
               for row in model.c9.values())
    scheduler.print_report = lambda out_path=None, summary=None: None
    summary = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert summary["solution_loaded"]
    checks = {(event["aircraft"], event["check"]) for event in scheduler.get_events()
              if event["type"] == "MAINT"}
    assert checks == {(0, "B"), (1, "C"), (2, "D")}


def test_legacy_thresholds_remain_mixed_units():
    scheduler = MILP_Sheduler(str(SOURCE))
    assert scheduler.check_days["B"] is None
    assert scheduler.check_days["C"] == scheduler.data["Maintenance_Thresholds"]["C"]


def test_unknown_maintenance_basis_is_rejected(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Maintenance_Basis"] = {"B": "cycles"}
    path = tmp_path / "bad_basis.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="basis"):
        MILP_Sheduler(str(path))


def test_calendar_deadline_on_final_day_is_enforced(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Maintenance_Basis"] = {"B": "calendar"}
    data["Parameters"] = {"Target_Horizon_Days": 7, "Threshold_Units": "minutes"}
    data["Maintenance_Thresholds"]["B"] = 210 * 1440
    data["Initial_Checks"]["B"] = {str(j): 0 for j in data["Aircrafts"]}
    data["Initial_Checks"]["B"][str(data["Aircrafts"][0])] = 203 * 1440
    path = tmp_path / "final_day.json"
    path.write_text(json.dumps(data))
    scheduler = MILP_Sheduler(str(path), enabled_checks=["B"])
    model = scheduler.build_model()
    assert len(model.c12b) == 1
    assert f"mega[{data['Aircrafts'][0]},7,B]" in str(model.c12b[1].expr)


@pytest.mark.parametrize("check", ["B", "C", "D"])
def test_heuristic_recognizes_calendar_minute_deadline(tmp_path, check):
    day = 1440
    data = {
        "Flights": [[0, "M", "M", 100, 200], [1, "M", "M", 5 * day, 5 * day + 100]],
        "Aircrafts": [0],
        "AIRCRAFT_INIT_POS": {"0": "M"},
        "Cost_Matrix": [[1], [1]],
        "Maintenance_Thresholds": {"A": 100000, "B": 100 * day,
                                   "C": 100 * day, "D": 100 * day},
        "Maintenance_Durations": {c: 60 for c in "ABCD"},
        "Station_Capacity": {"M": 1},
        "Initial_Checks": {c: {"0": 0} for c in "ABCD"},
        "Maintenance_Basis": {"A": "flight", "B": "calendar",
                              "C": "calendar", "D": "calendar"},
        "Units": {"Maintenance_Thresholds": "minutes", "Initial_Checks": "minutes"},
    }
    data["Maintenance_Thresholds"][check] = 10 * day
    data["Initial_Checks"][check]["0"] = 6 * day
    path = tmp_path / "heuristic_calendar.json"
    path.write_text(json.dumps(data))
    result = Scheduler(str(path), allow_ferry=False).get_timeline(0, [0, 1])
    assert result is not None
    assert [event["check"] for event in result["events"] if event["kind"] == "MAINT"] == [check]


def test_due_multiday_check_blocks_subsequent_flights(tmp_path):
    day = 1440
    data = {
        "Flights": [[0, "M", "M", 100, 200], [1, "M", "M", 2 * day + 100, 2 * day + 200]],
        "Aircrafts": [0],
        "AIRCRAFT_INIT_POS": {"0": "M"},
        "Cost_Matrix": [[1], [1]],
        "Maintenance_Thresholds": {"A": 100000, "B": 10 * day,
                                   "C": 100 * day, "D": 100 * day},
        "Maintenance_Durations": {"A": 60, "B": 2 * day, "C": day, "D": day},
        "Station_Capacity": {"M": 1},
        "Initial_Checks": {c: {"0": 8 * day if c == "B" else 0} for c in "ABCD"},
        "Maintenance_Basis": {"A": "flight", "B": "calendar",
                              "C": "calendar", "D": "calendar"},
        "Units": {"Maintenance_Thresholds": "minutes", "Initial_Checks": "minutes"},
        "Parameters": {"Target_Horizon_Days": 4},
    }
    path = tmp_path / "overlap.json"
    path.write_text(json.dumps(data))
    scheduler = MILP_Sheduler(str(path), enabled_checks=["B"])
    scheduler.build_model(allow_checks_beyond_horizon=True)
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["status"] == "infeasible"
    assert not result["solution_loaded"]


def test_deferred_check_can_remain_active_without_later_triggers(tmp_path):
    day = 1440
    data = {
        "Flights": [[0, "M", "M", 100, 200]],
        "Aircrafts": [0],
        "AIRCRAFT_INIT_POS": {"0": "M"},
        "Cost_Matrix": [[1]],
        "Maintenance_Thresholds": {"A": 100000, "B": 10 * day,
                                   "C": 100 * day, "D": 100 * day},
        "Maintenance_Durations": {"A": 60, "B": 2 * day, "C": day, "D": day},
        "Station_Capacity": {"M": 1},
        "Initial_Checks": {c: {"0": 8 * day if c == "B" else 0} for c in "ABCD"},
        "Maintenance_Basis": {"A": "flight", "B": "calendar",
                              "C": "calendar", "D": "calendar"},
        "Units": {"Maintenance_Thresholds": "minutes", "Initial_Checks": "minutes"},
        "Parameters": {"Target_Horizon_Days": 4},
    }
    path = tmp_path / "deferred.json"
    path.write_text(json.dumps(data))
    scheduler = MILP_Sheduler(str(path), enabled_checks=["B"])
    model = scheduler.build_model(allow_checks_beyond_horizon=True)
    assert (0, 0, 3, "B") not in model.Z
    assert model.y[0, 3, "B"].ub == 1
    model.maintenance_start[0, 2, "B"].fix(1)
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["solution_loaded"]
    assert model.y[0, 3, "B"].value > 0.5


def _single_b_check_instance(tmp_path, duration_days, horizon_days):
    day = 1440
    data = {
        "Flights": [[0, "M", "M", 100, 200]],
        "Aircrafts": [0],
        "AIRCRAFT_INIT_POS": {"0": "M"},
        "Cost_Matrix": [[1]],
        "Maintenance_Thresholds": {"A": 100000, "B": 10 * day,
                                   "C": 100 * day, "D": 100 * day},
        "Maintenance_Durations": {"A": 60, "B": duration_days * day, "C": day, "D": day},
        "Station_Capacity": {"M": 1},
        "Initial_Checks": {c: {"0": 8 * day if c == "B" else 0} for c in "ABCD"},
        "Maintenance_Basis": {"A": "flight", "B": "calendar",
                              "C": "calendar", "D": "calendar"},
        "Units": {"Maintenance_Thresholds": "minutes", "Initial_Checks": "minutes"},
        "Parameters": {"Target_Horizon_Days": horizon_days},
    }
    path = tmp_path / "single_b.json"
    path.write_text(json.dumps(data))
    return MILP_Sheduler(str(path), enabled_checks=["B"])


def test_default_mode_multiday_check_needs_one_trigger(tmp_path):
    scheduler = _single_b_check_instance(tmp_path, duration_days=2, horizon_days=4)
    model = scheduler.build_model()
    assert not scheduler.maintenance_warnings
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["solution_loaded"]
    occupied = [d for d in model.D if model.y[0, d, "B"].value > 0.5]
    assert len(occupied) == 2 and occupied[-1] <= 4
    assert sum(v.value > 0.5 for v in model.z.values()) == 1


def test_default_mode_reports_due_check_that_cannot_finish(tmp_path):
    scheduler = _single_b_check_instance(tmp_path, duration_days=5, horizon_days=4)
    scheduler.build_model()
    assert len(scheduler.maintenance_warnings) == 1
    assert "--allow-checks-beyond-horizon" in scheduler.maintenance_warnings[0]
    overrun = _single_b_check_instance(tmp_path, duration_days=5, horizon_days=4)
    overrun.build_model(allow_checks_beyond_horizon=True)
    assert not overrun.maintenance_warnings


def test_global_trigger_metadata_uses_single_start_and_occupancy(tmp_path):
    scheduler = _single_b_check_instance(tmp_path, duration_days=2, horizon_days=4)
    model = scheduler.build_model(use_global_maint_trigger=True)
    assert len(model.c10) > 0
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["solution_loaded"]
    occupied = [d for d in model.D if model.y[0, d, "B"].value > 0.5]
    assert len(occupied) == 2 and occupied[-1] <= 4
    assert sum(v.value > 0.5 for v in model.z.values()) == 1


def test_memory_efficient_formulation_is_default(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Cost_Matrix"][0][0] = 10000
    fixture = tmp_path / "fast_defaults.json"
    fixture.write_text(json.dumps(data))

    default = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    default_model = default.build_model(allow_ferry=False)

    alternative = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    alternative_model = alternative.build_model(
        allow_ferry=False,
        use_clique_overlap=False,
        use_sparse_maint_aircraft_domain=False,
        use_day_specific_maintenance_bounds=False,
    )

    assert default.use_sparse_maint_aircraft_domain
    assert default.use_day_specific_maintenance_bounds
    assert not default.use_global_maint_trigger
    assert len(default_model.Z) < len(alternative_model.Z)
    assert len(default_model.c_overlap) < len(alternative_model.c_overlap)


def test_one_trigger_per_flight_link_is_always_active(tmp_path):
    """C9 is sum_d z[i,j,d,c] <= x[i,j] whatever the legacy flag says."""
    data = json.loads(SOURCE.read_text())
    data["Maintenance_Durations"]["C"] = 2 * 24 * 60
    fixture = tmp_path / "multi_day_c.json"
    fixture.write_text(json.dumps(data))

    rows = []
    for flag in (False, True):
        scheduler = MILP_Sheduler(str(fixture), enabled_checks=["C"])
        model = scheduler.build_model(
            allow_ferry=False,
            use_overlap=False,
            use_strong_maint_link=flag,
        )
        rows.append(sorted(str(row.expr) for row in model.c9.values()))
    assert rows[0] == rows[1]
    assert any(row.count("z[") >= 2 for row in rows[0])


def _legacy_instance(tmp_path, name, flights, costs, thresholds, durations,
                     initial, n_aircraft=1):
    aircraft = list(range(n_aircraft))
    data = {
        "Flights": flights,
        "Aircrafts": aircraft,
        "AIRCRAFT_INIT_POS": {str(j): "M" for j in aircraft},
        "Cost_Matrix": costs,
        "Maintenance_Thresholds": thresholds,
        "Maintenance_Durations": durations,
        "Station_Capacity": {"M": n_aircraft},
        "Initial_Checks": {
            key: {str(j): initial.get(key, {}).get(j, 0) for j in aircraft}
            for key in ("A", "B", "C_Days", "D_Days")
        },
    }
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def _own_aircraft_overlaps(events):
    checks = [e for e in events if e["type"] == "MAINT"]
    flights = [e for e in events if e["type"] == "FLIGHT"]
    return [(c["aircraft"], c["check"], f["label"]) for c in checks for f in flights
            if f["aircraft"] == c["aircraft"]
            and f["start"] < c["end"] and f["end"] > c["start"]]


def test_legacy_multiday_check_blocks_own_flights(tmp_path):
    """Legacy-format inputs must not fly an aircraft during its own check."""
    day = 1440
    path = _legacy_instance(
        tmp_path, "legacy_overlap.json",
        flights=[[0, "M", "M", 100, 200], [1, "M", "M", day + 100, day + 200]],
        costs=[[1, 100], [1, 100]],
        thresholds={"A": 100000, "B": 100000, "C": 30, "D": 200},
        durations={"A": 60, "B": 60, "C": 2 * day, "D": 60},
        initial={"C_Days": {0: 29}},
        n_aircraft=2,
    )
    scheduler = MILP_Sheduler(str(path), enabled_checks=["C"])
    model = scheduler.build_model(allow_ferry=False)
    assert len(model.c_maintenance_intervals) > 0
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["solution_loaded"]
    events = scheduler.get_events()
    assert any(e["type"] == "MAINT" and e["aircraft"] == 0 for e in events)
    assert _own_aircraft_overlaps(events) == []


@pytest.mark.parametrize("prior_minutes, feasible", [(950, False), (850, True)])
def test_c13b_limits_prior_hours_on_day_one(tmp_path, prior_minutes, feasible):
    """Day-window C13b: prior hours plus day-1 flying above the limit need a
    day-1 check.

    The aircraft is away from the station on day 1, so it can only be checked
    after returning on day 2.  C13b belongs to the split/paper day-window
    formulations; the exact C13 counterpart is in ``test_c13_exact.py``.
    """
    day = 1440
    path = _legacy_instance(
        tmp_path, "legacy_day_one.json",
        flights=[[0, "M", "X", 100, 200], [1, "X", "M", day + 100, day + 200]],
        costs=[[1], [1]],
        thresholds={"A": 1000, "B": 100000, "C": 100, "D": 200},
        durations={"A": 60, "B": 60, "C": 60, "D": 60},
        initial={"A": {0: prior_minutes}},
    )
    scheduler = MILP_Sheduler(str(path), enabled_checks=["A"])
    model = scheduler.build_model(allow_ferry=False, c13_formulation="split")
    assert len(model.c13b) == len(scheduler.days)
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["solution_loaded"] is feasible


@pytest.mark.parametrize("c13_formulation", ["exact", "split"])
def test_one_day_checks_may_run_on_consecutive_days(tmp_path, c13_formulation):
    """Back-to-back overnight A checks are allowed; only overlaps are not.

    Without a day-1 check F2 departs M at 240 flight minutes towards X,
    where no check is possible; without a day-2 check F4 departs at 160.  Both
    formulations therefore need checks on days 1 and 2.
    """
    day = 1440
    path = _legacy_instance(
        tmp_path, "legacy_back_to_back.json",
        flights=[[0, "M", "M", 100, 140], [1, "M", "M", 300, 400],
                 [2, "M", "X", day + 100, day + 180],
                 [3, "X", "M", day + 300, day + 380],
                 [4, "M", "X", 2 * day + 100, 2 * day + 220]],
        costs=[[1], [1], [1], [1], [1]],
        thresholds={"A": 150, "B": 100000, "C": 100, "D": 200},
        durations={"A": 60, "B": 60, "C": 60, "D": 60},
        initial={"A": {0: 100}},
    )
    scheduler = MILP_Sheduler(str(path), enabled_checks=["A"])
    scheduler.build_model(allow_ferry=False, c13_formulation=c13_formulation)
    scheduler.print_report = lambda out_path=None, summary=None: None
    result = scheduler.solve(solver_name="highs", time_limit=30, warm_start=False)
    assert result["solution_loaded"]
    events = scheduler.get_events()
    assert sorted(e["day"] for e in events if e["type"] == "MAINT") == [1, 2]
    assert _own_aircraft_overlaps(events) == []


def test_legacy_unfinishable_calendar_check_is_reported(tmp_path):
    path = _legacy_instance(
        tmp_path, "legacy_unfinishable.json",
        flights=[[0, "M", "M", 100, 200]],
        costs=[[1]],
        thresholds={"A": 100000, "B": 100000, "C": 30, "D": 200},
        durations={"A": 60, "B": 60, "C": 20 * 1440, "D": 60},
        initial={"C_Days": {0: 28}},
    )
    strict = MILP_Sheduler(str(path), enabled_checks=["C"])
    strict.build_model(allow_ferry=False)
    assert len(strict.maintenance_warnings) == 1
    assert "--allow-checks-beyond-horizon" in strict.maintenance_warnings[0]
    overrun = MILP_Sheduler(str(path), enabled_checks=["C"])
    overrun.build_model(allow_ferry=False, allow_checks_beyond_horizon=True)
    assert not overrun.maintenance_warnings


def test_sparse_maintenance_domain_removes_infeasible_aircraft_arcs(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Cost_Matrix"][0][0] = 10000
    fixture = tmp_path / "sparse_domain.json"
    fixture.write_text(json.dumps(data))

    baseline = MILP_Sheduler(str(fixture))
    baseline_model = baseline.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_sparse_maint_aircraft_domain=False,
    )
    sparse = MILP_Sheduler(str(fixture))
    sparse_model = sparse.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_sparse_maint_aircraft_domain=True,
    )

    assert len(list(sparse_model.Z)) < len(list(baseline_model.Z))
    assert all(
        (flight, aircraft) in sparse_model.X
        for flight, aircraft, _, _ in sparse_model.Z
    )


def test_global_maintenance_trigger_uses_aircraft_link_variables(tmp_path):
    data = json.loads(SOURCE.read_text())
    fixture = tmp_path / "global_trigger.json"
    fixture.write_text(json.dumps(data))

    baseline = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    baseline_model = baseline.build_model(
        allow_ferry=False,
        use_overlap=False,
    )
    global_trigger = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    global_model = global_trigger.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_global_maint_trigger=True,
    )

    assert global_model.Z.dimen == 3
    assert global_model.W.dimen == 4
    assert global_trigger.z_var_count == len(global_model.Z)
    assert global_trigger.w_var_count == len(global_model.W)
    assert global_trigger.z_var_count < baseline.z_var_count

    c9_rows = [str(row.expr) for row in global_model.c9.values()]
    assert any("w[" in row and "z[" in row for row in c9_rows)
    assert any("w[" in row and "x[" in row for row in c9_rows)


def test_instance_minimum_turn_overrides_legacy_default(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Parameters"] = {
        "Min_Turn_Minutes": 45,
        "Target_Horizon_Days": 7,
    }
    fixture = tmp_path / "custom_turn.json"
    fixture.write_text(json.dumps(data))

    scheduler = MILP_Sheduler(str(fixture), enabled_checks=["A"])
    scheduler.build_model(use_maintenance=False, use_overlap=True)

    assert scheduler.min_turn == 45
    assert scheduler.days == list(range(1, 8))


def test_heuristic_enforces_instance_minimum_turn(tmp_path):
    data = {
        "Flights": [[0, "A", "B", 0, 60], [1, "B", "A", 100, 160]],
        "Aircrafts": [0],
        "AIRCRAFT_INIT_POS": {"0": "A"},
        "Initial_Checks": {
            "A": {"0": 0}, "B": {"0": 0},
            "C_Days": {"0": 0}, "D_Days": {"0": 0},
        },
        "Maintenance_Thresholds": {"A": 10000, "B": 20000, "C": 100, "D": 200},
        "Maintenance_Durations": {"A": 60, "B": 60, "C": 60, "D": 60},
        "Station_Capacity": {"A": 1, "B": 1},
        "Cost_Matrix": [[1], [1]],
        "Parameters": {"Min_Turn_Minutes": 45},
    }
    fixture = tmp_path / "custom_turn_heuristic.json"
    fixture.write_text(json.dumps(data))

    assert Scheduler(str(fixture), allow_ferry=False).get_timeline(0, [0, 1]) is None


def test_empty_capacity_rows_are_skipped(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Station_Capacity"] = {airport: 0 for airport in data["Station_Capacity"]}
    fixture = tmp_path / "empty_capacity.json"
    fixture.write_text(json.dumps(data))

    scheduler = MILP_Sheduler(str(fixture))
    model = scheduler.build_model(allow_ferry=False, use_overlap=False)

    assert len(list(model.c10)) == 0


def test_tight_c13_m_is_opt_in_and_interval_bounded():
    """The tight day-window M applies to the split/paper C13 rows."""
    scheduler = MILP_Sheduler(str(SOURCE), enabled_checks=["A"])

    baseline = scheduler.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_tight_c13_m=False,
        c13_formulation="split",
    )
    tight_scheduler = MILP_Sheduler(str(SOURCE), enabled_checks=["A"])
    tight = tight_scheduler.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_tight_c13_m=True,
        c13_formulation="split",
    )

    assert len(list(baseline.c13)) == len(list(tight.c13))
    assert tight_scheduler._c13_big_m("A", 1, 1, 3) >= 0
    assert "9999999" in str(next(iter(baseline.c13.values())).expr)
    assert "9999999" not in str(next(iter(tight.c13.values())).expr)


def test_reachability_removes_deferred_trigger_after_station_departure(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Maintenance_Durations"]["C"] = 2 * 24 * 60
    data["Flights"].append([15, "M", "H", 500, 560])
    data["Cost_Matrix"].append([10, 10, 10, 10])
    fixture = tmp_path / "reachability.json"
    fixture.write_text(json.dumps(data))

    baseline = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    baseline_model = baseline.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_day_spacing=False,
        use_capacity=False,
        use_maint_reachability=False,
    )
    filtered = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    filtered_model = filtered.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_day_spacing=False,
        use_capacity=False,
        use_maint_reachability=True,
    )

    assert len(list(filtered_model.Z)) < len(list(baseline_model.Z))


def test_strong_maintenance_conflicts_disaggregate_blocked_flights(tmp_path):
    data = json.loads(SOURCE.read_text())
    data["Maintenance_Durations"]["C"] = 2 * 24 * 60
    data["Flights"].extend([
        [15, "M", "H", 150, 210],
        [16, "M", "H", 240, 300],
    ])
    data["Cost_Matrix"].extend([[10, 10, 10, 10], [10, 10, 10, 10]])
    fixture = tmp_path / "strong_conflicts.json"
    fixture.write_text(json.dumps(data))

    baseline = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    baseline_model = baseline.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_day_spacing=False,
        use_capacity=False,
        use_strong_maint_conflicts=False,
    )
    strong = MILP_Sheduler(str(fixture), enabled_checks=["C"])
    strong_model = strong.build_model(
        allow_ferry=False,
        use_overlap=False,
        use_day_spacing=False,
        use_capacity=False,
        use_strong_maint_conflicts=True,
    )

    assert len(list(strong_model.c8)) > len(list(baseline_model.c8))


def test_retired_c15_and_c12days_add_no_duplicate_rows():
    scheduler = MILP_Sheduler(str(SOURCE), enabled_checks=["C"])
    model = scheduler.build_model(allow_ferry=False, use_overlap=False)

    assert len(list(model.c15)) == 0
    assert not hasattr(model, "c12days")
