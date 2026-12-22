"""Gather branch/working-tree inputs into a new, non-destructive evidence catalog.

No solver is invoked. Result rows are linked only when a raw CSV and its
metadata agree on hashes and the row's input name maps to one input hash.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path, PurePosixPath, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
DEFAULT_OUTPUT = ROOT / "data" / "paper_test_catalog"
EXCLUDED_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".idea", ".vs"}
PAPER_FAMILIES = (
    "a_only_large_20261021", "a_only_large_p4050_20261022",
    "a_only_multiseed10_20261021", "a_only_multiseed_20261020",
    "a_only_prefix_subset_20261020", "five_method_longflight_e14_e21_compact",
)


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def safe_stem(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48] or "instance"


def input_description(data: bytes, suffix: str) -> dict | None:
    if suffix.lower() == ".dat":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        if not (re.search(r"\bFlight\s*=", text, re.I)
                and re.search(r"\bAircrafts\s*=", text, re.I)):
            return None
        return {"format": "dat", "P": "", "F": "", "H": "", "units": "unverified",
                "schema": "legacy DAT; manual conversion/validation required"}
    try:
        instance = json.loads(data)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(instance, dict):
        return None
    aircraft, flights = instance.get("Aircrafts"), instance.get("Flights")
    if not isinstance(aircraft, list) or not aircraft or not isinstance(flights, list) or not flights:
        return None
    if not all(isinstance(row, list) and len(row) == 5 for row in flights):
        return None
    parameters = instance.get("Parameters") or {}
    if not isinstance(parameters, dict):
        parameters = {}
    horizon = parameters.get("Target_Horizon_Days", "")
    if not horizon:
        try:
            horizon = math.floor(max(float(row[4]) for row in flights) / 1440) + 1
        except (ValueError, TypeError):
            horizon = ""
    required = ("AIRCRAFT_INIT_POS", "Cost_Matrix", "Maintenance_Thresholds",
                "Maintenance_Durations", "Station_Capacity", "Initial_Checks")
    missing = [key for key in required if instance.get(key) is None]
    return {
        "format": "json", "P": len(aircraft), "F": len(flights), "H": horizon,
        "thresholds": json.dumps(instance.get("Maintenance_Thresholds"), sort_keys=True),
        "initial_checks": json.dumps(instance.get("Initial_Checks"), sort_keys=True),
        "author_description": " ".join(str(part) for part in instance.get("_comment", []))
        if isinstance(instance.get("_comment"), list) else str(instance.get("_comment", "")),
        "units": json.dumps(instance.get("Units") or instance.get("Maintenance_Basis") or
                            "legacy/unspecified; inspect source", sort_keys=True),
        "schema": "missing: " + ", ".join(missing) if missing else "required fields present; not solved",
    }


def classify(locations: list[str], previous_categories: set[str], fmt: str) -> tuple[str, str, bool]:
    if fmt == "dat":
        return "unclassified", "legacy DAT: schema and maintenance policy unverified", False
    lower = [location.lower().replace("\\", "/") for location in locations]
    paper = any(any(f"/{family}/" in f"/{location}/" for family in PAPER_FAMILIES)
                or bool(re.search(r"/feasible_instances/[^/]+\.json$", location))
                or location.endswith("/instances/c13_loophole_test.json")
                or location.endswith("/event_vs_legacy_clean_test.json")
                for location in lower)
    if any("no_maint_test" in name or "no_maintenance" in name for name in lower):
        return "no_maintenance", "routing-only policy; no maintenance enabled", paper
    if previous_categories == {"no_maintenance"}:
        return "no_maintenance", "previous catalog, exact input hash; verify active run policy", paper
    if (any("/a_only_" in name or "/five_method_longflight_e14_e21_compact/" in name
            or "/feasible_family_smoke/a/" in name
            or "/phase1_feasible_subset_a/" in name or "/step7_feasible_large_a/" in name
            or name.endswith("/instances/c13_loophole_test.json")
            or name.endswith("/event_vs_legacy_clean_test.json") for name in lower)
            or previous_categories == {"a_only"}):
        return "a_only", "A-only source family; enable only A checks", paper
    if (any("/abcd" in name or "/inputsabcd/" in name or "/fore_benchgen" in name
            or "/feasible_family_smoke_ab/" in name or "/feasible_family_smoke_abcd/" in name
            for name in lower)
            or (previous_categories and previous_categories <= {"abcd", "abcd/partial"})):
        return "abcd", "thesis hierarchy candidate; active policy must be checked", False
    return "unclassified", "maintenance scenario not established by input alone", paper


def branch_objects() -> tuple[list[dict], dict[str, list[str]]]:
    lines = subprocess.check_output(
        ["git", "for-each-ref", "--format=%(refname:short) %(objectname)",
         "refs/heads", "refs/remotes/origin"], cwd=REPO, text=True,
    ).splitlines()
    refs = [{"ref": line.split(" ", 1)[0], "commit": line.split(" ", 1)[1]} for line in lines]
    objects: dict[str, list[str]] = defaultdict(list)
    for ref in refs:
        raw = subprocess.check_output(["git", "ls-tree", "-r", "-z", ref["commit"]], cwd=REPO)
        for item in raw.split(b"\0"):
            if not item:
                continue
            header, raw_path = item.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            path = raw_path.decode("utf-8", errors="surrogateescape")
            if kind == "blob" and mode != "120000" and path.lower().endswith((".json", ".dat")):
                objects[oid].append(f"{ref['ref']}@{ref['commit']}:{path}")
    return refs, objects


def object_data(objects: dict[str, list[str]]):
    process = subprocess.Popen(["git", "cat-file", "--batch"], cwd=REPO,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("Unable to open git cat-file pipes")
    try:
        for oid in sorted(objects):
            process.stdin.write((oid + "\n").encode("ascii"))
            process.stdin.flush()
            header = process.stdout.readline().decode("ascii").strip().split()
            if len(header) != 3 or header[0] != oid or header[1] != "blob":
                raise ValueError(f"Git object unavailable: {oid}: {header}")
            size = int(header[2])
            data = process.stdout.read(size)
            if len(data) != size or process.stdout.read(1) != b"\n":
                raise ValueError(f"Truncated Git object: {oid}")
            yield data, objects[oid]
    finally:
        process.stdin.close()
        process.stdout.close()
        code = process.wait()
        if code:
            raise RuntimeError(f"git cat-file exited {code}")


def workspace_data(output: Path):
    for directory, dirs, names in os.walk(REPO):
        current = Path(directory)
        dirs[:] = [name for name in dirs if name.lower() not in EXCLUDED_DIRS
                   and not name.lower().endswith(".venv")
                   and (current / name).resolve() != output.resolve()]
        for name in names:
            path = current / name
            if path.suffix.lower() not in {".json", ".dat"} or path.is_symlink():
                continue
            if path.is_relative_to(ROOT) and "data/tests/" in path.relative_to(ROOT).as_posix().lower():
                continue
            yield path.read_bytes(), [f"WORKTREE:{path.relative_to(REPO).as_posix()}"]


def previous_catalog() -> tuple[dict[str, set[str]], dict]:
    path = ROOT / "data" / "tests" / "manifest.csv"
    categories: dict[str, set[str]] = defaultdict(set)
    state = defaultdict(int)
    if not path.is_file():
        return categories, {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            source = ROOT / row["source_path"]
            if not source.is_file():
                state["missing"] += 1
            elif digest(source.read_bytes()) != row["sha256"]:
                state["changed"] += 1
            else:
                state["matching"] += 1
                categories[row["sha256"]].add(row["category"])
    return categories, dict(state)


def result_evidence() -> tuple[list[dict], dict]:
    output, audit = [], defaultdict(int)
    for folder in (ROOT / "results" / "tables", ROOT / "gurobi_results"):
        if not folder.is_dir():
            continue
        for meta_path in sorted(folder.glob("*.metadata.json")):
            csv_path = meta_path.with_name(meta_path.name.replace(".metadata.json", ".csv"))
            if not csv_path.is_file():
                audit["missing_csv"] += 1
                continue
            try:
                metadata = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                runs = metadata.get("runs", [metadata])
                with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                    rows = list(csv.DictReader(handle))
            except (ValueError, UnicodeDecodeError, OSError):
                audit["unreadable_metadata_or_csv"] += 1
                continue
            if not isinstance(runs, list) or len(runs) != 1:
                audit["unsupported_metadata"] += 1
                continue
            for run in runs:
                if not isinstance(run, dict) or not isinstance(run.get("inputs"), dict):
                    audit["missing_input_manifest"] += 1
                    continue
                if run.get("result_csv_sha256") != digest(csv_path.read_bytes()):
                    audit["csv_hash_mismatch_or_missing"] += 1
                    continue
                names: dict[str, set[str]] = defaultdict(set)
                for path, item in run["inputs"].items():
                    sha = item.get("sha256") if isinstance(item, dict) else item
                    if isinstance(sha, str) and re.fullmatch(r"[a-fA-F0-9]{64}", sha):
                        names[PureWindowsPath(path).stem].add(sha.lower())
                for row in rows:
                    name = row.get("stem") or row.get("case") or row.get("file") or ""
                    stem = PureWindowsPath(name).stem
                    matches = names.get(stem, set())
                    if len(matches) != 1:
                        audit["unmatched_or_ambiguous_result_rows"] += 1
                        continue
                    config = run.get("configuration") or run.get("config") or {}
                    solver = row.get("solver") or config.get("solver") or run.get("solver") or "unrecorded"
                    output.append({
                        "input_sha256": next(iter(matches)),
                        "source_csv": csv_path.relative_to(ROOT).as_posix(),
                        "source_metadata": meta_path.relative_to(ROOT).as_posix(),
                        "result_csv_sha256": run["result_csv_sha256"],
                        "model": row.get("formulation") or row.get("profile_id") or row.get("profile") or "",
                        "solver": solver,
                        "solver_version": config.get("solver_version") or run.get("solver_version") or "",
                        "threads": config.get("threads", run.get("threads", "")),
                        "time_limit_s": config.get("time_limit_s", run.get("time_limit_s", "")),
                        "lp_relaxation": config.get("lp_relaxation", ""),
                        "status": row.get("status", ""), "objective": row.get("objective", ""),
                        "bound": row.get("lower_bound") or row.get("dual_bound") or "",
                        "gap_pct": row.get("gap_pct", ""), "cpu_s": row.get("cpu_s", ""),
                        "wall_s": row.get("wall_s", ""), "build_s": row.get("build_s", ""),
                        "replay_status": row.get("replay_status", ""),
                        "replay_violation_count": row.get("replay_violation_count", ""),
                        "policy": json.dumps(config, sort_keys=True, default=str),
                    })
                audit["hash_verified_metadata_records"] += 1
    return output, dict(audit)


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def build(output: Path) -> None:
    if output.exists():
        raise FileExistsError(f"Catalog already exists; choose a fresh path: {output}")
    if not output.resolve().is_relative_to((ROOT / "data").resolve()):
        raise ValueError("Catalog output must be a new directory within data")
    refs, objects = branch_objects()
    categories, previous_state = previous_catalog()
    instances: dict[str, dict] = {}
    skipped = defaultdict(int)
    for data, locations in itertools.chain(object_data(objects), workspace_data(output)):
        name = locations[0].split(":", 1)[1]
        desc = input_description(data, Path(name).suffix)
        if desc is None:
            skipped["not_recognized_instance"] += 1
            continue
        key = digest(data)
        if key not in instances:
            instances[key] = {"data": data, "description": desc, "locations": []}
        instances[key]["locations"].extend(locations)
    results, result_audit = result_evidence()
    by_hash: dict[str, list[dict]] = defaultdict(list)
    for row in results:
        by_hash[row["input_sha256"]].append(row)

    output.mkdir(parents=True)
    rows = []
    for sha, item in sorted(instances.items()):
        desc = item["description"]
        locations = sorted(set(item["locations"]))
        category, reason, paper = classify(locations, categories.get(sha, set()), desc["format"])
        preferred = next((name for name in locations if name.startswith("WORKTREE:")), locations[0])
        filename = PurePosixPath(preferred.split(":", 1)[1]).stem
        prefix = {"no_maintenance": "nm", "a_only": "a", "abcd": "abcd", "unclassified": "unknown"}[category]
        test_id = f"{prefix}_p{desc['P'] or 'x'}_f{desc['F'] or 'x'}_h{desc['H'] or 'x'}_{safe_stem(filename)}_{sha[:12]}"
        relative = f"{category}/{test_id}.{desc['format']}"
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item["data"])
        rows.append({
            "test_id": test_id, "category": category, "paper_relevant": paper,
            "classification_evidence": reason, "file": relative, "sha256": sha,
            "P": desc["P"], "F": desc["F"], "H": desc["H"], "units": desc["units"],
            "thresholds": desc.get("thresholds", ""), "initial_checks": desc.get("initial_checks", ""),
            "author_description": desc.get("author_description", ""),
            "schema": desc["schema"], "source_locations": json.dumps(locations),
            "hash_matched_result_rows": len(by_hash[sha]),
        })

    fields = list(rows[0]) if rows else []
    if not fields:
        raise ValueError("No valid input instances were found")
    write_csv(output / "manifest.csv", fields, rows)
    result_fields = ["input_sha256", "source_csv", "source_metadata", "result_csv_sha256",
                     "model", "solver", "solver_version", "threads", "time_limit_s", "lp_relaxation", "status",
                     "objective", "bound", "gap_pct", "cpu_s", "wall_s", "build_s",
                     "replay_status", "replay_violation_count", "policy"]
    write_csv(output / "recorded_results.csv", result_fields, results)
    adaptations = []
    for stem in ("ABCD_capacity_bottleneck_test", "ABCD_multi_check_test", "ABCD_near_threshold_test"):
        matching = [row for row in rows if row["category"] == "abcd"
                    and any(location.startswith("WORKTREE:") and location.endswith(f"/instances/{stem}.json")
                            for location in json.loads(row["source_locations"]))]
        if len(matching) != 1:
            raise ValueError(f"Expected one current input for A-only adaptation: {stem}")
        source = matching[0]
        adaptations.append({
            "scenario_id": f"a_adapt_{safe_stem(stem)}_{source['sha256'][:12]}",
            "source_test_id": source["test_id"], "input_file": source["file"],
            "input_sha256": source["sha256"], "enabled_checks": ["A"],
            "model_api": {"enabled_checks": ["A"]},
            "objective_and_other_flags": "application defaults; specify and record before solving",
            "expected": "Build an A-only model from the unchanged input; no B/C/D check variables. "
                        "Feasibility and optimum are unknown until separately solved and replayed.",
            "not_equivalent_to": "original ABCD hierarchy case; do not reuse its objective or status",
        })
    adaptation_dir = output / "a_only" / "adaptations"
    adaptation_dir.mkdir(parents=True, exist_ok=True)
    (adaptation_dir / "scenarios.json").write_text(json.dumps(adaptations, indent=2) + "\n", encoding="utf-8")
    report = {
        "schema": 1, "branch_refs": refs, "git_candidate_blobs": len(objects),
        "instances": len(rows), "categories": dict((name, sum(row["category"] == name for row in rows))
                                                  for name in ("no_maintenance", "a_only", "abcd", "unclassified")),
        "paper_instances": sum(row["paper_relevant"] for row in rows),
        "a_only_policy_adaptations": len(adaptations),
        "previous_catalog_local_source_hashes": previous_state,
        "result_import_audit": result_audit, "result_rows": len(results),
        "rows_matching_gathered_inputs": sum(row["input_sha256"] in instances for row in results),
        "unrecognized_input_candidates": dict(skipped),
        "limitations": [
            "Git refs are the local refs listed here, not deleted or inaccessible remote branches.",
            "Unclassified inputs and legacy DAT are retained without inferred model semantics.",
            "No solver was run. Existing solver statuses concern their recorded historical model and tolerance.",
            "A model optimum is not a physically feasible optimum if its saved replay failed or is unavailable.",
            "Objective values are not complete aircraft-flight assignment solutions. LP results are relaxations.",
            "Sidecars and original historical paths are not rewritten; source locations are recorded by content hash.",
        ],
    }
    (output / "inventory.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    write_paper_report(output, rows, by_hash, adaptations)
    (output / "README.md").write_text(
        "# Gathered test data\n\n"
        "This catalog copies recognized original input bytes without changing source files. "
        "See `inventory.json` for branch commits, counts and limitations, `manifest.csv` for "
        "hashes and all locations, and `PAPER_TESTS.md` for the paper subset. "
        "`recorded_results.csv` contains only results whose CSV and input hashes match recorded "
        "metadata; it does not assert independent solution replay.\n\n"
        "- `no_maintenance/`: use routing-only policy explicitly.\n"
        "- `a_only/`: A-family inputs; use A-only policy explicitly.\n"
        "- `a_only/adaptations/`: policy-only A adaptations of selected ABCD inputs; no original "
        "ABCD result is inherited.\n"
        "- `abcd/`: thesis hierarchy scenarios, not paper evidence.\n"
        "- `unclassified/`: ambiguous JSON and original DAT, not automatically executable. "
        "DAT conversion leaves maintenance values unspecified; do not invent them.\n\n"
        "For an adaptation, resolve `input_file` in `a_only/adaptations/scenarios.json` relative "
        "to this catalog and pass that path to `python src\\model.py --mode milp --data PATH "
        "--only-checks A --solver cplex --time-limit 60`. This runs a new solve; select the "
        "formulation and solver settings explicitly when comparing historical results.\n\n"
        "Categories describe the intended scenario, not a proof of feasibility. Original files, "
        "existing catalog and historical results are unchanged. Gitignored, missing and inaccessible "
        "data cannot be recovered from Git; see the inventory and source paths.\n",
        encoding="utf-8")


def write_paper_report(output: Path, rows: list[dict], results: dict[str, list[dict]],
                       adaptations: list[dict]) -> None:
    lines = [
        "# Paper test instances and recorded results", "",
        "This is the paper-family subset of the full manifest; ABCD-only thesis scenarios are excluded.",
        "Some historical branch versions are family candidates, not proven participants in a paper run.",
        "Each input is identified by its exact bytes. Values below are historical model results,",
        "not new solves; optimal means solver-reported optimal under the stated model/tolerance.",
        "Objectives are not complete aircraft-flight assignment solutions. LP results are relaxations.",
        "A failed or missing replay is not evidence of physical feasibility. Objective and timing",
        "values from differing formulations, objectives, solvers or machines are not comparable.", "",
        "Input size H is the declared target horizon when available; otherwise it is derived from",
        "the last arrival and is not necessarily the model's actual effective horizon.", "",
        "Historical CSV/metadata paths, full configuration and SHA256 hashes are in",
        "`recorded_results.csv`. An empty result list means no hash-bound result was located,",
        "not infeasibility or a zero-time solve. Legacy row-level witness tests do not alone",
        "prove an optimal objective for the full optimization problem.", "",
    ]
    for row in sorted((item for item in rows if item["paper_relevant"]),
                      key=lambda item: item["test_id"]):
        lines += [f"## {row['test_id']}", "",
                  f"- Input: `{row['file']}`; SHA256 `{row['sha256']}`.",
                  f"- Scenario: {row['classification_evidence']}; P={row['P']}, F={row['F']}, H={row['H']}.",
                  f"- Units/basis: `{row['units']}`. Schema: {row['schema']}.",
                  f"- Declared thresholds: `{row['thresholds']}`; initial counters: `{row['initial_checks']}`.",
                  f"- Source-supplied description (not independently verified): {row['author_description'] or 'not supplied'}.",
                  "- Expected application behavior: parse the declared input and apply the specified",
                  "  formulation; report infeasibility, timeout and missing incumbent distinctly.",
                  "  Replay-passing feasibility is separate from solver termination.",
                  "- Original locations and branch commits: see `manifest.csv`.", ""]
        matching = results.get(row["sha256"], [])
        if matching:
            lines += ["| Model | Solver | Version | Threads | Limit s | LP | Status | Objective | Bound | Gap % | CPU s | Wall s | Replay | Source |",
                      "|---|---|---|---:|---:|---|---|---:|---:|---:|---:|---:|---|---|"]
            for result in matching:
                cells = [result[key] for key in ("model", "solver", "solver_version", "threads", "time_limit_s",
                                                   "lp_relaxation", "status", "objective", "bound",
                                                   "gap_pct", "cpu_s", "wall_s", "replay_status", "source_csv")]
                lines.append("| " + " | ".join(str(cell).replace("|", r"\|") for cell in cells) + " |")
            lines.append("")
        else:
            lines += ["**Exact solution / solver result:** not established by hash-matched records.", ""]
    lines += ["# A-only policy adaptations of thesis cases", "",
              "These preserve the original input bytes but explicitly disable B/C/D checks.",
              "They are new scenarios, not equivalent to their source ABCD tests; existing",
              "ABCD objectives, statuses, and physical interpretations do not transfer.", ""]
    for scenario in adaptations:
        lines += [f"## {scenario['scenario_id']}", "",
                  f"- Input: `{scenario['input_file']}`; SHA256 `{scenario['input_sha256']}`.",
                  f"- Expected: {scenario['expected']}",
                  "- Exact solution and Gurobi/CPLEX timing: not established for this adaptation.", ""]
    (output / "PAPER_TESTS.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    try:
        build(args.output)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")
    print(f"Catalog written to {args.output}")


if __name__ == "__main__":
    main()
