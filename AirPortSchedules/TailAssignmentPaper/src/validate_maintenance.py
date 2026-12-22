"""Independent, post-hoc verification of maintenance-threshold compliance.

Recomputes each aircraft's A/B flight-minute counter in continuous time from
a SOLVED ``MILP_Sheduler``'s raw ``x`` and trigger (``z``/``w``) values via a
plain sequential walk over the assigned flights -- NOT via ``mega``,
``maintenance_start`` or any of the model's own C13 rows.  It is therefore
independent of defects in those rows (the vacuous original Khaled et al.
(2018) Eq. (13) and the incomplete day-window split pair; see
docs/model_math.tex).

Rule checked (departure + positioning): a flight may depart only while the
minutes flown since the latest covering check, plus prior minutes before the
horizon, are below the threshold, unless a covering check is triggered right
after that flight.  A triggered check resets the counter at the trigger's
arrival; the model grounds the aircraft from that arrival to the check end.
With the check hierarchy enabled, a heavier check covers lighter ones.

Only the A/B (flight-hour) types are validated.  C/D calendar types are
governed by C12/C12b and are out of scope.

Usage
-----
    python src/validate_maintenance.py --data data/instances/FILE.json \\
        [--solver cbc] [--c13 exact|split|paper] [--no-check-hierarchy] \\
        [--disable-checks B C D] [--csv results/tables/validation_report.csv]

Can also be used as a library::

    from validate_maintenance import validate_solved_model
    violations = validate_solved_model(opt)
"""
import argparse
import csv
import sys
from collections import defaultdict

sys.path.insert(0, '.')  # allow running as `python src/validate_maintenance.py` from repo root

from pyomo.environ import value as pyo_value

from model import MILP_Sheduler, run_milp


def _solved_flight_sequence(opt):
    """Return {aircraft_id: [flight_id, ...]} sorted by departure time.

    Only includes flights whose x[i, j] == 1 in the current (solved) model.
    """
    m = opt.model
    seq = defaultdict(list)
    for i in m.F:
        for j in opt._x_aircrafts_for_flight(i):
            if pyo_value(m.x[i, j]) > 0.5:
                seq[j].append(i)
    for flights in seq.values():
        flights.sort(key=lambda f: opt.flight_data[f]['departureTime'])
    return seq


def _solved_triggers(opt):
    """Return {aircraft_id: {flight_id: {check, ...}}} of selected triggers."""
    m = opt.model
    if opt.use_global_maint_trigger:
        index_set, trigger = m.W, m.w
    else:
        index_set, trigger = m.Z, m.z
    out = defaultdict(lambda: defaultdict(set))
    for i, j, _day, c in index_set:
        if pyo_value(trigger[i, j, _day, c]) > 0.5:
            out[j][i].add(c)
    return out


def validate_solved_model(opt, tol=1e-6):
    """Verify A/B flight-minute thresholds on a solved MILP_Sheduler.

    Returns a list of violation dicts (empty list means compliant).  Each
    violation names the flight that departs with an expired counter.
    """
    m = opt.model
    seq_by_ac = _solved_flight_sequence(opt)
    triggers = _solved_triggers(opt)
    hierarchy = getattr(opt, 'use_check_hierarchy', True)
    violations = []

    for j in m.P:
        flights = seq_by_ac.get(j, [])
        for c in opt.CHECK_LIST:
            if opt.check_days[c] is not None:
                continue  # C/D calendar-day type: out of scope here
            cover = set(opt.CHECK_HIERARCHY[c]) if hierarchy else {c}
            threshold_min = opt.check_hrs[c] * 60.0
            counter = opt.init_check_hrs[c].get(j, 0.0) * 60.0
            for f in flights:
                checked_after = bool(triggers[j].get(f, set()) & cover)
                if counter >= threshold_min - tol and not checked_after:
                    violations.append({
                        'aircraft': j,
                        'check': c,
                        'flight': f,
                        'departure_min': opt.flight_data[f]['departureTime'],
                        'counter_min': counter,
                        'threshold_min': threshold_min,
                        'excess_min': counter - threshold_min,
                    })
                counter += opt.flight_data[f]['duration']
                if checked_after:
                    counter = 0.0
    return violations


def print_violations(violations, label=None):
    header = f"\n=== Maintenance validation{f' — {label}' if label else ''} ==="
    print(header)
    if not violations:
        print("  PASS: 0 violations (no A/B-expired departure)")
        return
    print(f"  FAIL: {len(violations)} violation(s) found")
    for v in violations:
        print(f"    aircraft {v['aircraft']}  check {v['check']}  flight {v['flight']} "
              f"departs at {v['departure_min']:.0f} with counter {v['counter_min']:.1f} min "
              f">= threshold {v['threshold_min']:.1f} min")


def _main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--data', required=True, help='JSON instance file to solve and validate')
    parser.add_argument('--solver', default='cbc', help='Pyomo solver name (default: cbc)')
    parser.add_argument('--time-limit', type=int, default=300)
    parser.add_argument('--c13', dest='c13_formulation', default=None,
                        choices=MILP_Sheduler.C13_FORMULATIONS,
                        help="Flight-hour formulation to solve with (default 'exact').")
    parser.add_argument('--use-paper-c13', action='store_true',
                        help="Alias for --c13 paper (original Khaled et al. (2018) C13).")
    parser.add_argument('--no-check-hierarchy', dest='use_check_hierarchy',
                        action='store_false')
    parser.add_argument('--no-existing-hrs', dest='use_existing_hrs',
                        action='store_false',
                        help='Ignore prior hours in the model (omits C13b in day modes).')
    parser.add_argument('--disable-checks', nargs='+', default=None, metavar='CHECK')
    parser.add_argument('--csv', default=None, help='Append a result row to this CSV file')
    parser.set_defaults(use_check_hierarchy=True, use_existing_hrs=True)
    args = parser.parse_args()

    enabled_checks = None
    if args.disable_checks:
        enabled_checks = [c for c in ['A', 'B', 'C', 'D'] if c not in args.disable_checks]

    opt, info = run_milp(
        data_path=args.data, solver=args.solver, tee=False,
        time_limit=args.time_limit, show_gantt=False,
        use_check_hierarchy=args.use_check_hierarchy,
        use_existing_hrs=args.use_existing_hrs,
        enabled_checks=enabled_checks,
        use_paper_c13=args.use_paper_c13,
        c13_formulation=args.c13_formulation,
    )

    status = info.get('status') if isinstance(info, dict) else str(info)
    formulation = getattr(opt, 'c13_formulation', args.c13_formulation)
    label = f"{args.data}  (c13={formulation})  status={status}"

    if status != 'optimal':
        print(f"\n=== Maintenance validation — {label} ===")
        print(f"  SKIPPED: solver status is '{status}', no solved schedule to validate.")
        violations = []
    else:
        violations = validate_solved_model(opt)
        print_violations(violations, label=label)

    if args.csv:
        write_header = False
        try:
            with open(args.csv, 'r', encoding='utf-8'):
                pass
        except FileNotFoundError:
            write_header = True
        with open(args.csv, 'a', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            if write_header:
                w.writerow(['data', 'c13_formulation', 'solver_status', 'n_violations',
                            'aircraft', 'check', 'flight', 'departure_min',
                            'counter_min', 'threshold_min', 'excess_min'])
            if violations:
                for v in violations:
                    w.writerow([args.data, formulation, status, len(violations),
                                v['aircraft'], v['check'], v['flight'],
                                v['departure_min'], v['counter_min'],
                                v['threshold_min'], v['excess_min']])
            else:
                w.writerow([args.data, formulation, status, 0,
                            '', '', '', '', '', '', ''])


if __name__ == '__main__':
    _main()
