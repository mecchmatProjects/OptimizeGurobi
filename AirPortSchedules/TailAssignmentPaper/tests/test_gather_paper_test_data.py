import csv
import json

import pytest

from experiments import gather_paper_test_data as gather


def test_classification_does_not_infer_maintenance_from_filename_alone():
    assert gather.classify(["WORKTREE:AirPortSchedules/data/random.json"], set(), "json")[0] == "unclassified"
    assert gather.classify(["WORKTREE:AirPortSchedules/data/random.dat"], set(), "dat")[0] == "unclassified"
    assert gather.classify(["WORKTREE:AirPortSchedules/data/a_only_large_20261021/case.json"],
                           set(), "json") == ("a_only", "A-only source family; enable only A checks", True)


def test_existing_output_is_never_overwritten(tmp_path):
    with pytest.raises(FileExistsError, match="already exists"):
        gather.build(tmp_path)


def test_result_linking_requires_matching_csv_and_unambiguous_input_hash(tmp_path, monkeypatch):
    root = tmp_path
    folder = root / "gurobi_results"
    folder.mkdir()
    csv_path = folder / "run.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["stem", "formulation", "status", "objective"])
        writer.writeheader()
        writer.writerow({"stem": "case", "formulation": "corrected", "status": "optimal", "objective": "9"})
    meta = {
        "runs": [{"inputs": {r"data\case.json": {"sha256": "a" * 64}},
                  "result_csv_sha256": gather.digest(csv_path.read_bytes()),
                  "configuration": {"solver": "gurobi", "solver_version": "11", "lp_relaxation": True}}],
    }
    metadata_path = folder / "run.metadata.json"
    metadata_path.write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(gather, "ROOT", root)
    rows, _ = gather.result_evidence()
    assert len(rows) == 1 and rows[0]["input_sha256"] == "a" * 64
    assert rows[0]["solver"] == "gurobi" and rows[0]["lp_relaxation"] is True
    meta["runs"][0]["inputs"][r"other\case.json"] = {"sha256": "b" * 64}
    metadata_path.write_text(json.dumps(meta), encoding="utf-8")
    rows, audit = gather.result_evidence()
    assert not rows and audit["unmatched_or_ambiguous_result_rows"] == 1
    csv_path.write_text("changed", encoding="utf-8")
    rows, audit = gather.result_evidence()
    assert not rows and audit["csv_hash_mismatch_or_missing"] == 1


@pytest.mark.parametrize("name", [
    "ABCD_capacity_bottleneck_test",
    "ABCD_multi_check_test",
    "ABCD_near_threshold_test",
])
def test_adaptations_build_with_only_a_checks(name, monkeypatch):
    from src import model

    def forbid_solver(*_args, **_kwargs):
        raise AssertionError("A-only adaptation validation must not invoke a solver")

    monkeypatch.setattr(model, "SolverFactory", forbid_solver)
    instance = gather.ROOT / "data" / "instances" / f"{name}.json"
    scheduler = model.MILP_Sheduler(str(instance), enabled_checks=["A"])
    scheduler.build_model()
    assert scheduler.model is not None
    assert set(getattr(scheduler.model, "C")) == {"A"}
