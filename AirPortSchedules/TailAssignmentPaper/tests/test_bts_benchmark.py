import csv
import json
import random
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import maximum_bipartite_matching

from generate_bts_benchmark import (
    Leg,
    build_instance,
    departure_utc,
    generate,
    load_timezones,
    minimum_rotations,
    read_bts,
    sha256,
    table_cases,
)
from src.benchmark_validation import validate_benchmark_certificate
from src.model import MILP_Sheduler


def bts_fixture(tmp_path, days=15, fleet=24):
    source = tmp_path / "bts.csv"
    zones = tmp_path / "zones.csv"
    zones.write_text("iata,timezone\nAAA,UTC\nBBB,UTC\n", encoding="utf-8")
    fields = ["FL_DATE", "OP_UNIQUE_CARRIER", "OP_CARRIER_FL_NUM", "ORIGIN",
              "DEST", "CRS_DEP_TIME", "CRS_ARR_TIME", "CRS_ELAPSED_TIME",
              "CANCELLED", "DIVERTED"]
    with source.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(fields)
        for offset in range(days):
            for aircraft in range(fleet):
                for hour, origin, destination in ((8, "AAA", "BBB"), (12, "BBB", "AAA")):
                    writer.writerow([
                        (date(2025, 9, 1) + timedelta(days=offset)).isoformat(),
                        "WN", f"{aircraft}-{hour}", origin, destination,
                        hour * 100 + 2 * aircraft, (hour + 1) * 100 + 2 * aircraft,
                        60, 0, 0,
                    ])
    return source, zones


def test_bts_aliases_zip_timezones_and_source_rows(tmp_path, monkeypatch):
    source, zones = bts_fixture(tmp_path, days=1, fleet=1)
    archive = tmp_path / "bts.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.write(source, source.name)
        bundle.writestr("readme.html", "metadata")
    reader = pd.read_csv

    def one_row_chunks(*args, **kwargs):
        kwargs["chunksize"] = 1
        return reader(*args, **kwargs)

    monkeypatch.setattr(pd, "read_csv", one_row_chunks)
    legs, rows, audit = read_bts(
        [archive], load_timezones(zones), "WN", date(2025, 9, 1), 1,
    )
    assert legs == [Leg(1, "AAA", "BBB", 480, 540), Leg(2, "BBB", "AAA", 720, 780)]
    assert [row["csv_row"] for row in rows] == [2, 3]
    assert audit["sources"][0]["sha256"] == sha256(archive)
    assert audit["counts"]["retained"] == 2


def test_dst_and_midnight_are_not_silently_guessed():
    zone = ZoneInfo("America/New_York")
    assert departure_utc(date(2025, 9, 1), "2400", zone) == datetime(
        2025, 9, 2, 4, tzinfo=timezone.utc,
    )
    with pytest.raises(ValueError, match="Ambiguous or nonexistent"):
        departure_utc(date(2025, 11, 2), "0130", zone)
    with pytest.raises(ValueError, match="Ambiguous or nonexistent"):
        departure_utc(date(2025, 3, 9), "0230", zone)


def test_timezone_arrival_and_horizon_boundary_validation(tmp_path):
    source = tmp_path / "bts.csv"
    source.write_text(
        "FlightDate,Reporting_Airline,Flight_Number_Reporting_Airline,Origin,Dest,"
        "CRSDepTime,CRSArrTime,CRSElapsedTime,Cancelled,Diverted\n"
        "2025-09-01,WN,1,JFK,LAX,2000,2300,360,0,0\n"
        "2025-09-01,WN,2,JFK,LAX,0600,0900,360,0,0\n"
        "2025-09-01,WN,3,JFK,LAX,0600,0900,360,1,0\n",
        encoding="utf-8",
    )
    zones = {"JFK": ZoneInfo("America/New_York"), "LAX": ZoneInfo("America/Los_Angeles")}
    legs, _, audit = read_bts([source], zones, "WN", date(2025, 9, 1), 1)
    assert legs == [Leg(2, "JFK", "LAX", 600, 960)]
    assert audit["counts"]["outside_utc_window"] == 1
    assert audit["counts"]["cancelled_or_diverted"] == 1
    with pytest.raises(ValueError, match="Missing timezone"):
        read_bts([source], {"JFK": zones["JFK"]}, "WN", date(2025, 9, 1), 1)
    with pytest.raises(ValueError, match="CRSArrTime disagrees"):
        read_bts([source], {"JFK": zones["JFK"], "LAX": zones["JFK"]},
                 "WN", date(2025, 9, 1), 1)


def test_minimum_rotations_matches_independent_bipartite_solution():
    rng = random.Random(842)
    for _ in range(20):
        legs = []
        for index in range(30):
            departure = rng.randrange(800)
            origin, destination = rng.sample(["A", "B", "C"], 2)
            legs.append(Leg(index, origin, destination, departure,
                            departure + rng.randrange(20, 121)))
        edges = [(i, j) for i, first in enumerate(legs) for j, second in enumerate(legs)
                 if first.destination == second.origin
                 and first.arrival + 30 <= second.departure]
        graph = csr_matrix(
            ([1] * len(edges), ([i for i, _ in edges], [j for _, j in edges])),
            shape=(len(legs), len(legs)),
        )
        matched = maximum_bipartite_matching(graph)
        paths = minimum_rotations(legs)
        assert len(paths) == len(legs) - sum(matched >= 0)
        assert sorted(leg.record_id for path in paths for leg in path) == list(range(30))
        for path in paths:
            assert all(first.destination == second.origin
                       and first.arrival + 30 <= second.departure
                       for first, second in zip(path, path[1:]))
    exact_turn = [Leg(0, "A", "B", 10, 20), Leg(1, "B", "A", 50, 60)]
    assert len(minimum_rotations(exact_turn)) == 1
    assert len(minimum_rotations(exact_turn, 31)) == 2


def test_floor_density_replay_determinism_and_model_compatibility(tmp_path):
    rotations = [[Leg(i, f"A{i}", "M", 60, 120)] for i in range(40)]
    instance = build_instance(rotations, 10, 7, 0.95, 0, "source-month")
    assert instance == build_instance(rotations, 10, 7, 0.95, 0, "source-month")
    assert instance["Parameters"]["Minimum_Fleet"] == 9
    assert instance["Parameters"]["Achieved_Density"] == 0.9
    assert len(instance["Aircrafts"]) == 10
    assert len(set(instance["Routing_Certificate"]["assignment"].values())) == 9
    assert build_instance(rotations, 30, 7, 0.95, 0, "month")[
        "Parameters"]["Minimum_Fleet"] == 28
    assert validate_benchmark_certificate(
        instance, instance["Routing_Certificate"],
    )["status"] == "PASS"
    path = tmp_path / "case.json"
    path.write_text(json.dumps(instance), encoding="utf-8")
    scheduler = MILP_Sheduler(path, prepare_maintenance=False)
    model = scheduler.build_model(use_maintenance=False)
    from pyomo.environ import Constraint, value

    for (flight, aircraft), variable in model.x.items():
        variable.set_value(int(instance["Routing_Certificate"]["assignment"][str(flight)]
                               == aircraft))
    for row in model.component_data_objects(Constraint, active=True):
        body = value(row.body)
        assert body is not None
        if row.lower is not None:
            lower = value(row.lower)
            assert lower is not None and lower <= body + 1e-7
        if row.upper is not None:
            upper = value(row.upper)
            assert upper is not None and body <= upper + 1e-7


def test_full_and_quick_table_workloads_share_inputs_and_keep_variants():
    full = table_cases()
    assert Counter(case.table for case in full) == {5: 320, 6: 320, 10: 240, 11: 120}
    assert len({case.name for case in full}) == 320
    assert len({case.name for case in full if case.table == 10}) == 120
    assert {(case.dmax, case.hours) for case in full if case.table == 10} == {(4, 64), (5, 72)}
    assert {(case.dmax, case.hours, case.landings) for case in full if case.table == 11} == {
        (4, None, 14),
    }
    quick = table_cases(quick=True)
    assert Counter(case.table for case in quick) == {5: 80, 6: 80, 10: 40, 11: 20}
    assert {(case.p, case.h) for case in quick} == {(10, 7), (10, 15), (20, 7), (20, 15)}


def test_generator_outputs_are_hashed_reproducible_and_not_solver_results(tmp_path):
    source, zones = bts_fixture(tmp_path)
    first = generate(source, zones, tmp_path / "first", date(2025, 9, 1),
                     quick=True, replicates=2)
    repeated = generate(source, zones, tmp_path / "second", date(2025, 9, 1),
                        quick=True, replicates=2)
    assert first == repeated
    assert first["unique_instance_count"] == 16
    assert first["status"] == "COMPLETE"
    assert first["exact_khaled_reproduction"] is False
    for item in first["instances"].values():
        assert sha256(tmp_path / "first" / item["path"]) == item["sha256"]
    for table in (5, 6, 10, 11):
        frame = pd.read_csv(tmp_path / "first" / f"table{table}_cases.csv")
        assert frame["status"].eq("NOT_RUN").all()
        assert frame[["vars", "constraints", "nodes_max", "gap_pct", "cpu_s", "objective"]].isna().all().all()
        assert frame["source_cluster"].nunique() == 1
        if table == 11:
            assert frame["cumulative_resource"].eq("landings").all()
            assert frame["runner_requirements"].str.contains("not implemented").all()
    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        generate(source, zones, tmp_path / "first", date(2025, 9, 1), quick=True)


def test_incomplete_sources_and_duplicate_schedules_fail_explicitly(tmp_path):
    source, zones = bts_fixture(tmp_path, days=1, fleet=1)
    with pytest.raises(ValueError, match="No WN source records for dates"):
        read_bts([source], load_timezones(zones), "WN", date(2025, 9, 1), 7)
    with source.open(encoding="utf-8") as stream:
        rows = stream.readlines()
    with source.open("a", encoding="utf-8") as stream:
        stream.write(rows[1])
    with pytest.raises(ValueError, match="Duplicate scheduled flight"):
        read_bts([source], load_timezones(zones), "WN", date(2025, 9, 1), 1)
