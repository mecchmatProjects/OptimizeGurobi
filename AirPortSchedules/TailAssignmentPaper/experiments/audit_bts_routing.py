"""Audit the three archived BTS routing pilots without invoking a solver."""

import argparse
import csv
import hashlib
import io
import json
import math
import subprocess
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLES = ROOT / "results" / "tables"
ARCHIVE = "b09e92bb1825d717913dcc30da7b6a2aa8afd2cb"
STUDIES = (
    ("bts_study_20261129_v3", "bts_benchmark_202509"),
    ("bts_study_202504_WN_20261130_151028", "bts_benchmark_202504_WN_quick_20261130_151028"),
    ("bts_study_202510_DL_20261130_151028", "bts_benchmark_202510_DL_quick_20261130_151028"),
)


def archived(path):
    relative = path.relative_to(ROOT.parents[1]).as_posix()
    return subprocess.check_output(
        ["git", "cat-file", "blob", f"{ARCHIVE}:{relative}"], cwd=ROOT.parents[1],
    )


def verify(content, expected, label):
    if hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch: {label}")
    return content


def verified_file(path, expected):
    return verify(path.read_bytes() if path.is_file() else archived(path), expected, path)


def csv_rows(content):
    return list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline="")))


def replay(instance, certificate):
    flights = instance["Flights"]
    tails = instance["Aircrafts"]
    assignment = certificate["assignment"]
    if (certificate["maintenance_events"] or len(assignment) != len(flights)
            or set(assignment) != {str(f[0]) for f in flights}
            or not set(assignment.values()) <= set(tails)):
        raise ValueError("Expected complete routing-only certificate")
    routes = defaultdict(list)
    cost = 0
    columns = {tail: index for index, tail in enumerate(tails)}
    for flight, costs in zip(flights, instance["Cost_Matrix"], strict=True):
        tail = assignment[str(flight[0])]
        routes[tail].append(flight)
        cost += costs[columns[tail]]
    turn = instance["Parameters"]["Min_Turn_Minutes"]
    overlaps = breaks = 0
    for tail, route in routes.items():
        position = instance["AIRCRAFT_INIT_POS"][str(tail)]
        route.sort(key=lambda flight: (flight[3], flight[0]))
        for index, (_, origin, destination, departure, arrival) in enumerate(route):
            if departure >= arrival:
                raise ValueError("Nonpositive flight duration")
            breaks += origin != position
            position = destination
            for following in route[index + 1:]:
                if following[3] >= arrival + turn:
                    break
                overlaps += 1
    return ("FAIL" if overlaps or breaks else "PASS"), overlaps, cost


def check_timetable(instance, source, normalized):
    epoch = datetime.fromisoformat(source["start_date"] + "T00:00:00+00:00")
    records = instance["BTS_Record_Ids"]
    if len(records) != len(set(records)):
        raise ValueError("Repeated BTS record IDs in an instance")
    for flight, record_id in zip(instance["Flights"], records, strict=True):
        row = normalized[str(record_id)]
        times = [(datetime.fromisoformat(row[key]) - epoch).total_seconds() / 60
                 for key in ("departure_utc", "arrival_utc")]
        if (flight[1:] != [row["origin"], row["destination"], *times]
                or row["carrier"] != source["carrier"]
                or times[1] - times[0] != int(row["scheduled_block_minutes"])):
            raise ValueError(f"Timetable disagrees with normalized BTS record {record_id}")


def audit_study(study_name, dataset_name):
    study, dataset = TABLES / study_name, TABLES / dataset_name
    manifest = json.loads(archived(study / "manifest.json"))
    source = json.loads(verify(archived(dataset / "manifest.json"),
                               manifest["input_manifest_sha256"], dataset))
    protocol = json.loads(verified_file(study / "protocol.json", manifest["files"]["protocol.json"]))
    config = protocol["config"]
    if (config["maintenance"] is not False or config["pairwise_not_clique"] is not True
            or config["dataset_manifest_sha256"] != manifest["input_manifest_sha256"]):
        raise ValueError(f"Unexpected routing pilot protocol: {study_name}")
    protocol_inputs = {path.replace("\\", "/").rsplit("/", 1)[-1]: digest
                       for path, digest in protocol["inputs"].items()}
    rows = csv_rows(verified_file(study / "runs.csv", manifest["files"]["runs.csv"]))
    normalized_path = dataset / "source_flights.csv"
    normalized_rows = csv_rows(verified_file(normalized_path, source["files"][normalized_path.name]))
    normalized = {row["record_id"]: row for row in normalized_rows}
    if len(normalized) != len(normalized_rows):
        raise ValueError(f"Duplicate source record IDs: {normalized_path}")
    for raw in source["source"]["sources"]:
        # Archive metadata contains Windows absolute paths; only their suffix is portable.
        parent, filename = raw["path"].replace("\\", "/").split("/")[-2:]
        verify((TABLES / parent / filename).read_bytes(), raw["sha256"], filename)

    cases = {}
    pairs = defaultdict(dict)
    for row in rows:
        stem, profile = row["stem"], row["profile"]
        if profile not in {"basic_balance", "pairwise_overlap"} or profile in pairs[stem]:
            raise ValueError(f"Unexpected or duplicate profile: {stem}, {profile}")
        entry = source["instances"][stem + ".json"]
        if (row["input_sha256"] != entry["sha256"]
                or row["input_sha256"] != protocol_inputs[stem + ".json"]
                or row["source_cluster"] != source["source_cluster"]):
            raise ValueError(f"Input provenance mismatch: {stem}")
        if stem not in cases:
            instance = json.loads(verified_file(dataset / entry["path"], entry["sha256"]))
            check_timetable(instance, source, normalized)
            if replay(instance, instance["Routing_Certificate"])[0] != "PASS":
                raise ValueError(f"Source routing certificate failed: {stem}")
            cases[stem] = instance
        schedule = f"schedules/r{row['replicate']}_{profile}.json"
        saved = json.loads(verified_file(study / schedule, manifest["files"][schedule]))
        if not saved["loaded"] or row["loaded"] != "True" or saved["status"] != row["status"]:
            raise ValueError(f"Incumbent or termination mismatch: {study_name}/{schedule}")
        status, overlaps, cost = replay(cases[stem], saved["certificate"])
        if (status != row["replay_status"] or status != saved["replay"]["status"]
                or overlaps != int(row["overlap_pairs"]) or overlaps != len(saved["overlaps"])
                or not math.isclose(cost, float(row["objective"]), abs_tol=1e-5, rel_tol=0)
                or (profile == "pairwise_overlap" and status != "PASS")):
            raise ValueError(f"Replay discrepancy: {study_name}/{schedule}")
        pairs[stem][profile] = {"status": status, "overlaps": overlaps, "model_objective": cost,
                                "solve_wall_s": float(row["solve_wall_s"])}
    if len(pairs) != 10 or any(len(pair) != 2 for pair in pairs.values()):
        raise ValueError(f"Expected ten complete pilot pairs: {study_name}")

    return {
        "study": study_name, "carrier": source["carrier"], "start_date": source["start_date"],
        "source_cluster": source["source_cluster"], "cases": len(pairs),
        "legacy_fail": sum(pair["basic_balance"]["status"] == "FAIL" for pair in pairs.values()),
        "corrected_pass": sum(pair["pairwise_overlap"]["status"] == "PASS" for pair in pairs.values()),
        "source_record_ids": len({rid for instance in cases.values() for rid in instance["BTS_Record_Ids"]}),
        "sampled_leg_occurrences": sum(len(instance["Flights"]) for instance in cases.values()),
        "pairs": dict(pairs),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New JSON audit output (default: stdout)")
    args = parser.parse_args()
    result = {"archive_revision": ARCHIVE, "scope": "no-ferry routing; no maintenance or new solves",
              "studies": [audit_study(*study) for study in STUDIES]}
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
