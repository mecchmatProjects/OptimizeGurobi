"""Audit the BTS benchmark and run a prespecified ten-input routing pilot.

No maintenance problem is solved here. Result gaps certify the optimized
model only; independently failed routing incumbents are not physical bounds.
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import math
import statistics
import sys
import time
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd
from pyomo.environ import Constraint, SolverFactory, Var, value
from tqdm import tqdm

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from generate_bts_benchmark import sha256, write_json
from src.benchmark_validation import (
    certify_option_a_input,
    certify_option_b_input,
    extract_milp_certificate,
    validate_benchmark_certificate,
)
from src.experiment_utils import ExperimentCSV, experiment_metadata
from src.model import MILP_Sheduler
from src.solver_utils import (
    apply_threads,
    apply_time_limit,
    completed_status,
    extract_bounds,
    finite,
    solve_and_load,
    solver_details,
    termination_of,
)

LOGGER = logging.getLogger(__name__)
PROFILES = ("basic_balance", "pairwise_overlap")
FIELDS = [
    "stem", "P", "H", "F", "vars", "constraints", "nodes_max", "gap_pct", "cpu_s",
    "objective", "profile", "replicate", "input_sha256", "source_cluster",
    "status", "loaded", "solver", "solver_version", "time_limit_s", "threads",
    "solver_seed", "presolve", "cuts", "warm_start", "build_s", "solve_wall_s",
    "total_wall_s", "raw_dual_bound", "raw_primal_bound", "bound_consistent",
    "physical_objective", "replay_status", "replay_errors", "overlap_pairs",
    "max_overlap_minutes", "model_row_violations", "solver_message",
    "solver_return_code", "error",
]


def verified_inputs(dataset: Path) -> tuple[dict, list[Path]]:
    manifest = json.loads((dataset / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("status") != "COMPLETE":
        raise ValueError("Dataset is incomplete")
    paths = []
    for entry in manifest["instances"].values():
        path = (dataset / entry["path"]).resolve()
        if not path.is_relative_to(dataset.resolve()):
            raise ValueError("Instance path escapes the dataset")
        if sha256(path) != entry["sha256"]:
            raise ValueError(f"Instance hash mismatch: {path.name}")
        paths.append(path)
    if len(paths) != len(set(paths)) or len(paths) != manifest["unique_instance_count"]:
        raise ValueError("Dataset inventory count/uniqueness mismatch")
    for name, digest in manifest["files"].items():
        path = (dataset / name).resolve()
        if not path.is_relative_to(dataset.resolve()) or sha256(path) != digest:
            raise ValueError(f"Dataset sidecar mismatch: {name}")
    return manifest, sorted(paths)


def fleet_lower_bound(instance: dict) -> int:
    """Independent airport inventory bound with arrivals usable at arrival+turn."""
    turn = instance["Parameters"]["Min_Turn_Minutes"]
    events = []
    for _, origin, destination, departure, arrival in instance["Flights"]:
        events.extend(((departure, 1, origin), (arrival + turn, 0, destination)))
    balance, required = Counter(), Counter()
    for _, departure, airport in sorted(events):
        balance[airport] += 1 if departure else -1
        required[airport] = max(required[airport], balance[airport])
    return sum(required.values())


def audit_dataset(paths: list[Path], output: Path) -> dict:
    rows, details = [], {}
    for path in tqdm(paths, desc="Auditing BTS inputs"):
        instance = json.loads(path.read_text(encoding="utf-8"))
        parameters = instance["Parameters"]
        replay = validate_benchmark_certificate(instance, instance["Routing_Certificate"])
        lower = fleet_lower_bound(instance)
        actual = len(set(instance["Routing_Certificate"]["assignment"].values()))
        if replay["status"] != "PASS" or lower != actual or lower != parameters["Minimum_Fleet"]:
            raise ValueError(f"Routing certificate/minimum-fleet discrepancy: {path.name}")
        flights = instance["Flights"]
        ties = Counter((flight[1], flight[3]) for flight in flights)
        option_a, option_b = certify_option_a_input(instance), certify_option_b_input(instance)
        rows.append({
            "stem": path.stem, "P": len(instance["Aircrafts"]),
            "H": parameters["Target_Horizon_Days"], "F": len(flights),
            "input_sha256": sha256(path), "source_cluster": parameters["Source_Cluster"],
            "requested_density": parameters["Requested_Density"],
            "achieved_density": parameters["Achieved_Density"],
            "minimum_fleet_lower": lower, "certificate_fleet": actual,
            "routing_replay": replay["status"], "option_a": option_a["status"],
            "option_b": option_b["status"],
            "cross_midnight_flights": sum(int(flight[3] // 1440) != int(flight[4] // 1440)
                                           for flight in flights),
            "simultaneous_departure_groups": sum(count > 1 for count in ties.values()),
            "missing_service_windows": "Maintenance_Service_Windows" not in instance,
            "missing_buffers": "A" not in instance.get("Maintenance_Buffers", {}),
            "missing_protected_periods": "Protected_Maintenance_Periods" not in instance,
        })
        details[path.stem] = {"option_a": option_a, "option_b": option_b}
    frame = pd.DataFrame(rows)
    frame.to_csv(output / "input_audit.csv", index=False)
    write_json(output / "input_audit_details.json", details)
    return {
        "inputs": len(rows), "routing_pass": int(frame.routing_replay.eq("PASS").sum()),
        "option_a_supported": int(frame.option_a.eq("SUPPORTED").sum()),
        "option_b_supported": int(frame.option_b.eq("SUPPORTED").sum()),
        "inputs_with_cross_midnight": int(frame.cross_midnight_flights.gt(0).sum()),
        "inputs_with_departure_ties": int(frame.simultaneous_departure_groups.gt(0).sum()),
        "source_clusters": int(frame.source_cluster.nunique()),
        "maintenance_solved": 0,
    }


def overlap_violations(instance: dict, certificate: dict) -> list[dict]:
    routes = defaultdict(list)
    for flight in instance["Flights"]:
        aircraft = certificate["assignment"].get(str(flight[0]))
        if aircraft is not None:
            routes[aircraft].append(flight)
    violations = []
    turn = instance["Parameters"]["Min_Turn_Minutes"]
    for aircraft, flights in routes.items():
        for first, second in itertools.combinations(flights, 2):
            overlap = min(first[4] + turn, second[4] + turn) - max(first[3], second[3])
            if overlap > 0:
                violations.append({
                    "aircraft": aircraft, "flights": [first[0], second[0]],
                    "overlap_with_turn_minutes": overlap,
                    "same_origin_and_departure": first[1] == second[1] and first[3] == second[3],
                })
    return violations


def summarize_runs(rows: list[dict]) -> dict:
    summary = {}
    for profile in PROFILES:
        group = [row for row in rows if row["profile"] == profile]
        if not group:
            raise ValueError(f"No results for {profile}")
        gaps = [row["gap_pct"] for row in group if row["gap_pct"] is not None]
        summary[profile] = {
            "runs": len(group), "status_counts": dict(Counter(row["status"] for row in group)),
            "loaded": sum(row["loaded"] for row in group),
            "replay_pass": sum(row["replay_status"] == "PASS" for row in group),
            "replay_fail": sum(row["replay_status"] == "FAIL" for row in group),
            "no_incumbent": sum(not row["loaded"] for row in group),
            "mean_solve_wall_s": statistics.mean(row["solve_wall_s"] for row in group),
            "median_solve_wall_s": statistics.median(row["solve_wall_s"] for row in group),
            "mean_build_s": statistics.mean(row["build_s"] for row in group),
            "mean_total_wall_s": statistics.mean(row["total_wall_s"] for row in group),
            "model_gap_min_pct": min(gaps) if gaps else None,
            "model_gap_max_pct": max(gaps) if gaps else None,
            "overlap_pairs": sum(row["overlap_pairs"] for row in group),
            "max_overlap_minutes": max(row["max_overlap_minutes"] for row in group),
        }
    by_stem = defaultdict(dict)
    for row in rows:
        if row["profile"] in by_stem[row["stem"]]:
            raise ValueError("Duplicate input/profile run")
        by_stem[row["stem"]][row["profile"]] = row
    differences = []
    for pair in by_stem.values():
        if set(pair) != set(PROFILES):
            raise ValueError("Incomplete paired run")
        if all(row["status"] == "optimal" and row["replay_status"] == "PASS"
               for row in pair.values()):
            differences.append(pair["pairwise_overlap"]["objective"] - pair["basic_balance"]["objective"])
    summary["pairs"] = {
        "inputs": len(by_stem), "jointly_optimal_and_physically_valid": len(differences),
        "valid_objective_difference_max_abs": max(map(abs, differences)) if differences else None,
        "inference": "descriptive_only_one_solve_per_profile_shared_source_month",
    }
    return summary


def run_one(
    path: Path, profile: str, log: Path, solver_name: str = "cplex",
    time_limit: float = 10, threads: int = 1, solver_seed: int = 20261129,
) -> tuple[dict, dict]:
    if profile not in PROFILES:
        raise ValueError(f"Unknown profile: {profile}")
    if time_limit <= 0 or threads < 1:
        raise ValueError("Positive time limit and thread count required")
    if solver_name not in ("cplex", "highs"):
        raise ValueError("This pilot has verified configuration support for cplex and highs only")
    started = time.perf_counter()
    instance = json.loads(path.read_text(encoding="utf-8"))
    scheduler = MILP_Sheduler(path, prepare_maintenance=False)
    model = scheduler.build_model(
        use_maintenance=False, allow_ferry=True,
        use_overlap=profile == "pairwise_overlap", use_clique_overlap=False,
        use_sanity=False, use_aircraft_routing_reachability=False,
        objective="early_check",
    )
    build_s = time.perf_counter() - started
    solver = SolverFactory(solver_name)
    if not solver.available(False):
        raise RuntimeError(f"Solver unavailable: {solver_name}")
    solver_version = solver.version()
    if solver_version is None:
        raise RuntimeError("Solver version unavailable; cannot record a reproducible protocol")
    apply_time_limit(solver, solver_name, time_limit)
    apply_threads(solver, solver_name, threads)
    if solver_name == "cplex":
        solver.options.update({
            "preprocessing presolve": "y", "randomseed": solver_seed,
            "mip tolerances mipgap": 1e-4, "clocktype": 2,
        })
    else:
        solver.options.update({"presolve": "on", "random_seed": solver_seed, "mip_rel_gap": 1e-4})
    # Do not submit the supplied routing certificate as a MIP start.
    for variable in model.component_data_objects(Var):
        variable.set_value(None)
    solve_started = time.perf_counter()
    if solver_name == "highs":
        solver.options["log_file"] = str(log)
        result, loaded, objective = solve_and_load(solver, model, tee=False)
    else:
        result, loaded, objective = solve_and_load(solver, model, tee=False, logfile=str(log))
    solve_wall_s = time.perf_counter() - solve_started
    status = termination_of(result)
    dual, primal, _, nodes = extract_bounds(result)
    if nodes is None:
        statistics_ = getattr(getattr(result, "solver", None), "statistics", None)
        branch = getattr(statistics_, "branch_and_bound", None)
        parsed_nodes = finite(getattr(branch, "number_of_created_subproblems", None))
        nodes = int(parsed_nodes) if parsed_nodes is not None else None
    saved = {"status": status, "loaded": loaded}
    replay = {"status": "NO_INCUMBENT", "errors": []}
    violations, bad_rows = [], []
    consistent, gap = None, None
    if loaded:
        certificate = extract_milp_certificate(scheduler)
        replay = validate_benchmark_certificate(instance, certificate)
        violations = overlap_violations(instance, certificate)
        for constraint in model.component_data_objects(Constraint, active=True):
            body = value(constraint.body)
            if body is None:
                raise ValueError("Loaded incumbent has undefined constraint activity")
            lower, upper = value(constraint.lower), value(constraint.upper)
            if (lower is not None and body < lower - 1e-5) or (
                upper is not None and body > upper + 1e-5
            ):
                bad_rows.append(constraint.name)
        cost = sum(instance["Cost_Matrix"][index][certificate["assignment"][str(flight[0])]]
                   for index, flight in enumerate(instance["Flights"]))
        if objective is None or not math.isclose(cost, objective, rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError("Returned objective disagrees with saved assignment")
        consistent = (dual is not None and dual <= objective + 1e-5
                      and (primal is None or math.isclose(primal, objective, rel_tol=1e-7)))
        if consistent and dual is not None:
            gap = 100 * max(0.0, objective - dual) / max(abs(objective), 1e-12)
        saved.update(certificate=certificate, replay=replay,
                     overlaps=violations, model_row_violations=bad_rows)
    error = ""
    if not completed_status(status) or bad_rows or (loaded and not consistent):
        error = f"Solver/model discrepancy: status={status}, bound_consistent={consistent}, row_violations={len(bad_rows)}"
    if profile == "pairwise_overlap" and replay["status"] == "FAIL":
        error = "Corrected routing incumbent failed independent replay"
    if "infeasible" in status.lower() or "unbounded" in status.lower():
        error = "Solver status contradicts the independently certified bounded routing instance"
    row = {
        "stem": path.stem, "P": len(instance["Aircrafts"]),
        "H": instance["Parameters"]["Target_Horizon_Days"], "F": len(instance["Flights"]),
        "vars": sum(1 for _ in model.component_data_objects(Var)),
        "constraints": sum(1 for _ in model.component_data_objects(Constraint, active=True)),
        "nodes_max": nodes, "gap_pct": gap,
        "cpu_s": None,  # External solver CPU time is not measured by perf_counter.
        "objective": objective, "profile": profile,
        "replicate": instance["Parameters"]["Replicate"],
        "input_sha256": sha256(path), "source_cluster": instance["Parameters"]["Source_Cluster"],
        "status": status, "loaded": loaded, "solver": solver_name,
        "solver_version": ".".join(map(str, solver_version)),
        "time_limit_s": time_limit, "threads": threads, "solver_seed": solver_seed,
        "presolve": "on", "cuts": "solver_default", "warm_start": False,
        "build_s": build_s, "solve_wall_s": solve_wall_s,
        "total_wall_s": time.perf_counter() - started, "raw_dual_bound": dual,
        "raw_primal_bound": primal, "bound_consistent": consistent,
        "physical_objective": objective if replay["status"] == "PASS" else None,
        "replay_status": replay["status"], "replay_errors": len(replay["errors"]),
        "overlap_pairs": len(violations),
        "max_overlap_minutes": max((row["overlap_with_turn_minutes"] for row in violations), default=0),
        "model_row_violations": len(bad_rows), **solver_details(result, solver), "error": error,
    }
    return row, saved


def run_study(dataset: Path, output: Path, solver_name: str = "cplex",
              time_limit: float = 10) -> dict:
    if output.exists():
        raise FileExistsError(f"Use a new study directory: {output}")
    manifest, paths = verified_inputs(dataset)
    # Select before solving, never by feasibility, runtime or solver outcome.
    selected = [path for path in paths if path.name.startswith("DataCplex_density=1_p=10_h=7_test_")]
    instances = [json.loads(path.read_text(encoding="utf-8")) for path in selected]
    if len(selected) != 10 or {item["Parameters"]["Replicate"] for item in instances} != set(range(10)):
        raise ValueError("Pilot requires exactly the ten P10/H7/density=1 replicates 0..9")
    output.mkdir(parents=True)
    (output / "schedules").mkdir()
    (output / "solver_logs").mkdir()
    config = {
        "solver": solver_name, "threads": 1, "time_limit_s": time_limit,
        "solver_seed": 20261129, "presolve": "on", "cuts": "solver_default",
        "mip_relative_gap": 1e-4, "warm_start": False,
        "profiles": list(PROFILES), "pilot_P": 10, "pilot_H": 7, "pilot_density": 1,
        "order": "alternate profile order by replicate parity",
        "maintenance": False, "pairwise_not_clique": True,
        "dataset_manifest_sha256": sha256(dataset / "manifest.json"),
        "runner_sha256": sha256(Path(__file__)),
    }
    metadata = experiment_metadata(ROOT, selected, config)
    write_json(output / "protocol.json", metadata)
    audit = audit_dataset(paths, output)
    rows = []
    with ExperimentCSV(output / "runs.csv", FIELDS, metadata) as records:
        for path, instance in tqdm(list(zip(selected, instances)), desc="Paired BTS routing pilot"):
            index = instance["Parameters"]["Replicate"]
            profiles = PROFILES if index % 2 == 0 else tuple(reversed(PROFILES))
            for profile in profiles:
                # CPLEX rejects '=' in logfile names used by the input naming convention.
                name = f"r{index}_{profile}"
                row, saved = run_one(
                    path, profile, output / "solver_logs" / f"{name}.log",
                    solver_name=solver_name, time_limit=time_limit,
                )
                write_json(output / "schedules" / f"{name}.json", saved)
                records.write(row)
                rows.append(row)
                LOGGER.info("%s %s: %s, replay=%s, gap=%s", path.stem, profile,
                            row["status"], row["replay_status"], row["gap_pct"])
                if row["error"]:
                    raise RuntimeError(row["error"])
    summary = {
        "audit": audit, "pilot": summarize_runs(rows),
        "pilot_flight_min": min(len(item["Flights"]) for item in instances),
        "pilot_flight_max": max(len(item["Flights"]) for item in instances),
        "dataset_source": manifest["source"], "dataset_pools": manifest["pools"],
        "source_cluster": manifest["source_cluster"],
        "independent_source_months": 1, "table10_11_solved": False,
    }
    write_json(output / "summary.json", summary)
    source_paths = [*sorted((ROOT / "src").glob("*.py")),
                    ROOT / "requirements.txt", ROOT / "tests" / "generate_bts_benchmark.py",
                    Path(__file__), ROOT / "tests" / "test_bts_pilot.py"]
    with zipfile.ZipFile(output / "sources.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for path in source_paths:
            archive.write(path, path.relative_to(ROOT).as_posix())
    files = {path.relative_to(output).as_posix(): sha256(path)
             for path in sorted(output.rglob("*")) if path.is_file()}
    write_json(output / "manifest.json", {
        "status": "COMPLETE", "files": files, "input_manifest_sha256": sha256(dataset / "manifest.json"),
        "data_directory": str(dataset.resolve()), "public_deposit": False,
    })
    LOGGER.info("Completed %d paired model solves; audited %d inputs", len(rows), len(paths))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path,
                        default=ROOT / "results" / "tables" / "bts_benchmark_202509")
    parser.add_argument("--output-dir", type=Path,
                        default=ROOT / "results" / "tables" / "bts_study_20261129")
    parser.add_argument("--solver", default="cplex", choices=("cplex", "highs"))
    parser.add_argument("--time-limit", type=float, default=10)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        run_study(args.dataset, args.output_dir, args.solver, args.time_limit)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")


if __name__ == "__main__":
    main()
