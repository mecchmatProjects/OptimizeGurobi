from types import SimpleNamespace

from experiments import run_full_heuristic_tournament as tournament


def test_milp_row_separates_solver_objective_from_common_cost(monkeypatch, tmp_path):
    class FakeOptimizer:
        def __init__(self, _path):
            self.flight_ids = [1, 2]
            self.objective_mode = "early_check"

        def build_model(self, **_kwargs):
            self.model = SimpleNamespace(
                X=[(1, 0), (2, 0)],
                x={(1, 0): 1.0, (2, 0): 1.0},
                P=[0],
                D=[0],
                C=["A"],
                y={(0, 0, "A"): 1.0},
            )

        def solve(self, **_kwargs):
            return {"status": "optimal", "obj": 35.0, "n_vars": 2, "n_cons": 1}

        @staticmethod
        def _flight_cost(flight, _aircraft):
            return 10.0 * flight

    monkeypatch.setattr(tournament, "MILP_Sheduler", FakeOptimizer)

    row = tournament.milp_row("test", tmp_path / "input.json", "A-only", integrated=True)

    assert row["solver_objective"] == 35.0
    assert row["total_cost"] == 35.0
    assert row["objective_mode"] == "early_check"
    assert row["assignment_cost"] == 30.0
    assert row["maintenance_cost"] == 100.0
    assert row["comparable_total_cost"] == 130.0
    assert row["assigned"] == 2
    assert row["coverage_pct"] == 100.0
