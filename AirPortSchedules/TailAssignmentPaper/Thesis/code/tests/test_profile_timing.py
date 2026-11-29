import math

from experiments.generate_profile_timing import build_instance
from experiments.summarize_profile_timing import input_level_log_ratios
from src.benchmark_validation import certify_option_b_input, validate_benchmark_certificate


def test_repeated_timing_pairs_are_aggregated_by_independent_input():
    values = input_level_log_ratios([
        ("input-a", 2.0, 1.0),
        ("input-a", 0.5, 1.0),
        ("input-b", 4.0, 1.0),
        ("input-b", 4.0, 1.0),
    ])

    assert len(values) == 2
    assert math.isclose(values[0], 0.0, abs_tol=1e-12)
    assert math.isclose(values[1], math.log(4.0), abs_tol=1e-12)


def test_profile_timing_generator_is_deterministic_and_certified():
    first, first_certificate = build_instance(3, 4, 0)
    repeated, repeated_certificate = build_instance(3, 4, 0)
    other, other_certificate = build_instance(3, 4, 1)

    assert first == repeated
    assert first_certificate == repeated_certificate
    assert first["Cost_Matrix"] != other["Cost_Matrix"]
    assert certify_option_b_input(first)["status"] == "SUPPORTED"
    assert certify_option_b_input(other)["status"] == "SUPPORTED"
    for instance, certificate in (
        (first, first_certificate),
        (other, other_certificate),
    ):
        report = validate_benchmark_certificate(
            instance,
            certificate,
            capacity_semantics="simultaneous",
            strict_a_hour_limit=True,
        )
        assert report["status"] == "PASS"
