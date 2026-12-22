"""Fresh CPLEX verification of the thesis test catalog (``data/tests/manifest.csv``).

Each (test, policy) pair runs in its own subprocess, so memory is released
between runs and a hard timeout applies. A worker calls ``model.run_milp`` with
the application defaults, then audits the incumbent independently of the model:

* flights assigned out of F, and the maintenance events by check type (from ``get_events``);
* own-aircraft overlaps: a flight overlapping another flight, or a check, on the same tail;
* minute-accurate flight-hour audit (flights departing when the counter already reached
  the threshold, unless a covering check follows) and calendar initial-deadline audit, both
  recomputed from the events;
* the violation count of ``validate_maintenance.validate_solved_model``, the same
  departure + positioning rule recomputed from the raw ``x`` and trigger values;
* for certified instances, the model objective evaluated at the planted certificate
  (an upper bound on the optimum when the certificate is representable).

Usage::

    python experiments/verify_test_catalog.py --tiers 1 --out results/tables/data_tests_verification_20261222
    python experiments/verify_test_catalog.py --tiers 2 3 --out <same dir> --resume
"""
import argparse
import csv
import json
import logging
import math
import os
import platform
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from tqdm import tqdm

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'data' / 'tests'
logger = logging.getLogger('verify_test_catalog')

# The isolated C13 policies follow the thesis loophole protocol (Ch. 8): A checks only,
# no hierarchy and prior hours (C13b in the day modes) disabled, so only the flight-hour
# formulation itself is compared: exact (default), the day-window split pair and the
# original Khaled et al. (2018) row.
C13_ISOLATED = dict(enabled_checks=['A'], use_check_hierarchy=False, use_existing_hrs=False)
POLICY_KWARGS = {
    'classical': dict(use_maintenance=False),
    'abcd': {},
    'a_only': dict(enabled_checks=['A']),
    'c13_iso_exact': dict(C13_ISOLATED, c13_formulation='exact'),
    'c13_iso_split': dict(C13_ISOLATED, c13_formulation='split'),
    'c13_iso_paper': dict(C13_ISOLATED, c13_formulation='paper'),
    'abcd_beyond_horizon': dict(allow_checks_beyond_horizon=True),
    # Default checks with the former day-window C13 forms, for the matched comparison.
    'abcd_c13_split': dict(c13_formulation='split'),
    'abcd_c13_paper': dict(c13_formulation='paper'),
}
ORDER = 'ABCD'
FIELDS = ['stem', 'policy', 'category', 'P', 'H', 'F', 'vars', 'constraints', 'z_vars', 'nodes_max',
          'gap_pct', 'cpu_s', 'objective', 'status', 'dual_bound', 'build_s', 'total_s', 'time_limit_s',
          'assigned', 'unassigned', 'checks', 'checks_after_horizon', 'early_check_min', 'assignment_cost',
          'own_overlaps', 'fh_overdue_departures', 'fh_overdue_check_day', 'calendar_deadline_misses',
          'ab_validator_violations',
          'certificate_objective', 'certificate_check', 'error']


def _overlaps(events):
    by_tail = {}
    for event in events:
        by_tail.setdefault(event['aircraft'], []).append(event)
    count = 0
    for items in by_tail.values():
        items.sort(key=lambda e: e['start'])
        for k, first in enumerate(items):
            for second in items[k + 1:]:
                if second['start'] >= first['end'] - 1e-9:
                    break
                if 'FLIGHT' in (first['type'], second['type']):
                    count += 1
    return count


def _threshold_audit(opt, events):
    """Recompute threshold compliance from the event list, independently of C12/C13.

    Flight-hour checks: walk each tail in time order. A flight is an overdue departure
    when the counter since the last covering check already reaches the threshold; the
    flight that crosses the threshold and the positioning flight immediately followed by a
    covering check are allowed (departure + positioning rule, which the default exact C13
    enforces). Overdue departures on a day on which a covering check starts are reported
    separately; they locate where the day-granular 'split'/'paper' C13 modes leak.
    Calendar checks: an aircraft whose initial deadline lies inside the horizon must
    start a covering check no later than day ceil(remaining) (the C12b rule).
    A check of level >= c covers c when the hierarchy is enabled.
    Returns (overdue on non-check days, overdue on check days, calendar deadline misses).
    """
    def covers(check, c):
        return ORDER.index(check) >= ORDER.index(c) if opt.use_check_hierarchy else check == c

    by_tail = {}
    for event in events:
        by_tail.setdefault(event['aircraft'], []).append(event)
    overdue = overdue_check_day = misses = 0
    horizon = len(opt.days)
    for j in opt.aircraft_ids:
        items = sorted(by_tail.get(j, []), key=lambda e: e['start'])
        for c in opt.CHECK_LIST:
            covering = [e for e in items if e['type'] == 'MAINT' and covers(e['check'], c)]
            if opt.check_days[c] is None:
                threshold = opt.check_hrs[c] * 60.0
                counter = opt.init_check_hrs[c].get(j, 0.0) * 60.0
                check_days = {e['day'] for e in covering}
                for k, e in enumerate(items):
                    if e['type'] == 'MAINT' and covers(e['check'], c):
                        counter = 0.0
                    elif e['type'] == 'FLIGHT':
                        nxt = items[k + 1] if k + 1 < len(items) else None
                        positioning = nxt is not None and nxt['type'] == 'MAINT' and covers(nxt['check'], c)
                        if counter >= threshold - 1e-6 and not positioning:
                            if e['day'] in check_days:
                                overdue_check_day += 1
                            else:
                                overdue += 1
                        counter += e['end'] - e['start']
            else:
                remaining = opt.check_days[c] - opt.init_check_hrs[c].get(j, 0.0) / 24.0
                if remaining <= horizon:
                    cutoff = max(min(opt.days), math.ceil(remaining))
                    misses += not any(e['day'] <= cutoff for e in covering)
    return int(overdue), int(overdue_check_day), int(misses)


def _certificate_objective(instance_path, policy_kwargs, scheduler_kwargs):
    """Objective of the corrected model at the planted certificate (fixed variables)."""
    from benchmark_validation import verify_milp_certificate
    from model import MILP_Sheduler
    from pyomo.environ import value
    certificate_path = instance_path.with_name(instance_path.name[:-5] + '.solution.json')
    if not certificate_path.exists():
        return '', ''
    certificate = json.loads(certificate_path.read_text(encoding='utf-8'))
    scheduler = MILP_Sheduler(str(instance_path), **scheduler_kwargs)
    build = {k: v for k, v in policy_kwargs.items() if k != 'enabled_checks'}
    result = verify_milp_certificate(scheduler, certificate, **build)
    if result['status'] != 'PASS':
        return '', f"FAIL: {'; '.join(result['errors'][:3])}"
    return round(value(scheduler.model.obj), 4), f"PASS ({result['checked_constraints']} rows)"


def worker(test_id, policy, limit, outdir):
    sys.path.insert(0, str(ROOT / 'src'))
    from model import run_milp
    from validate_maintenance import validate_solved_model

    row = next(r for r in csv.DictReader(open(CATALOG / 'manifest.csv', encoding='utf-8'))
               if r['test_id'] == test_id)
    instance = CATALOG / row['category'] / f'{test_id}.json'
    kwargs = POLICY_KWARGS[policy]
    run_txt = outdir / 'runs' / f'{test_id}__{policy}.txt'
    started = time.perf_counter()
    opt, summary = run_milp(str(instance), solver='cplex', tee=False, time_limit=limit,
                            out_txt=str(run_txt), gantt_path=None, show_gantt=False, **kwargs)
    total = time.perf_counter() - started
    out = dict(stem=test_id, policy=policy, category=row['category'], P=row['P'], H=row['H'], F=row['F'],
               vars=summary['n_vars'], constraints=summary['n_cons'], z_vars=getattr(opt, 'z_var_count', ''),
               nodes_max=summary.get('nodes') if summary.get('nodes') is not None else '',
               gap_pct=round(summary['gap'] * 100, 4) if summary.get('gap') is not None else '',
               cpu_s=round(summary['cpu'], 3), objective=summary['obj'] if summary['obj'] is not None else '',
               status=summary['status'],
               dual_bound=summary['dual_bound'] if summary.get('dual_bound') is not None else '',
               build_s=round(total - summary['cpu'], 3), total_s=round(total, 3), time_limit_s=limit,
               early_check_min=summary.get('early_check_minutes', ''))
    if summary.get('solution_loaded'):
        events = opt.get_events()
        flights = [e for e in events if e['type'] == 'FLIGHT']
        checks = [e for e in events if e['type'] == 'MAINT']
        counts = Counter(e['check'] for e in checks)
        if opt.use_maintenance:
            (out['fh_overdue_departures'], out['fh_overdue_check_day'],
             out['calendar_deadline_misses']) = _threshold_audit(opt, events)
            out['ab_validator_violations'] = len(validate_solved_model(opt))
        out.update(
            assigned=len(flights), unassigned=int(row['F']) - len(flights),
            checks=' '.join(f'{c}:{counts[c]}' for c in 'ABCD' if counts[c]) or 'none',
            checks_after_horizon=sum(1 for e in checks if e.get('ends_after_horizon')),
            assignment_cost=sum(opt._flight_cost(int(e['label'][1:]), e['aircraft']) for e in flights),
            own_overlaps=_overlaps(events))
        solution = dict(test_id=test_id, policy=policy, status=summary['status'], objective=summary['obj'],
                        assignment={e['label'][1:]: e['aircraft'] for e in flights},
                        maintenance_events=[dict(tail=e['aircraft'], check=e['check'], day=e['day'],
                                                 start=e['start'], end=e['end']) for e in checks])
        (outdir / 'solutions').mkdir(exist_ok=True)
        (outdir / 'solutions' / f'{test_id}__{policy}.json').write_text(json.dumps(solution, indent=1),
                                                                         encoding='utf-8')
    if row['sidecars'] and 'solution' in row['sidecars'] and policy == 'abcd':
        out['certificate_objective'], out['certificate_check'] = _certificate_objective(
            instance, kwargs, dict(max_hour_check_deferral_days=3))
    return out


def _plan(args):
    rows = list(csv.DictReader(open(CATALOG / 'manifest.csv', encoding='utf-8')))
    jobs = []
    for row in rows:
        if int(row['tier']) not in args.tiers or not row['policies']:
            continue
        if args.only and not re.search(args.only, row['test_id']):
            continue
        for spec in row['policies'].split():
            policy, limit = spec.split('@')
            jobs.append((row['test_id'], policy, args.time_limit or int(limit)))
    return jobs


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--tiers', type=int, nargs='+', default=[1])
    parser.add_argument('--out', required=True)
    parser.add_argument('--only', help='regex filter on test_id')
    parser.add_argument('--time-limit', type=int, help='override the per-test limits in the manifest')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--worker', nargs=3, metavar=('TEST_ID', 'POLICY', 'LIMIT'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    outdir = Path(args.out).resolve()
    (outdir / 'runs').mkdir(parents=True, exist_ok=True)

    if args.worker:
        test_id, policy, limit = args.worker
        print('RESULT ' + json.dumps(worker(test_id, policy, int(limit), outdir), default=str))
        return 0

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    csv_path = outdir / 'verification.csv'
    done = set()
    if args.resume and csv_path.exists():
        done = {(r['stem'], r['policy']) for r in csv.DictReader(open(csv_path, encoding='utf-8'))}
    meta = dict(started=datetime.now().isoformat(timespec='seconds'), solver='cplex (Pyomo shell interface)',
                cplex=_cplex_version(), python=sys.version.split()[0], machine=platform.processor(),
                cpu_count=os.cpu_count(), threads='CPLEX default', cutpasses=0,
                max_hour_check_deferral_days=3, tiers=args.tiers)
    with open(outdir / f"metadata_tiers_{'_'.join(map(str, args.tiers))}.json", 'w', encoding='utf-8') as handle:
        json.dump(meta, handle, indent=1)
    jobs = [j for j in _plan(args) if (j[0], j[1]) not in done]
    write_header = not csv_path.exists()
    with open(csv_path, 'a', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction='ignore')
        if write_header:
            writer.writeheader()
        for test_id, policy, limit in tqdm(jobs, desc='verify', unit='run'):
            cmd = [sys.executable, str(Path(__file__).resolve()), '--out', str(outdir),
                   '--worker', test_id, policy, str(limit)]
            env = dict(os.environ, MPLBACKEND='Agg', PYTHONIOENCODING='utf-8')
            try:
                proc = subprocess.run(cmd, cwd=outdir, env=env, capture_output=True, text=True,
                                      encoding='utf-8', errors='replace', timeout=3 * limit + 600)
                line = next((l for l in reversed(proc.stdout.splitlines()) if l.startswith('RESULT ')), None)
                if line is None:
                    tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ['no output']
                    result = dict(stem=test_id, policy=policy, status='error', error=tail[0][:300])
                else:
                    result = json.loads(line[7:])
            except subprocess.TimeoutExpired:
                result = dict(stem=test_id, policy=policy, status='harness_timeout', time_limit_s=limit)
            writer.writerow(result)
            handle.flush()
            logger.info('%s %s: %s obj=%s cpu=%s', test_id, policy, result.get('status'),
                        result.get('objective'), result.get('cpu_s'))
    return 0


def _cplex_version():
    try:
        from pyomo.environ import SolverFactory
        version = SolverFactory('cplex').version()
        return '.'.join(map(str, version)) if version else 'unknown'
    except Exception:  # noqa: BLE001 - metadata only
        return 'unknown'


if __name__ == '__main__':
    sys.exit(main())
