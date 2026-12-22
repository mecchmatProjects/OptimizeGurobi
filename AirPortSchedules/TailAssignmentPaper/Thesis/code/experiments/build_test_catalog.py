"""Build the uniform thesis test catalog in ``data/tests/``.

The catalog is copy-only: every instance is copied byte-for-byte from its
historical location, which stays untouched. Provenance (source path, byte and
canonical SHA-256) is recorded in ``data/tests/manifest.csv``.

Usage::

    python experiments/build_test_catalog.py build     # copies + manifest + recorded results
    python experiments/build_test_catalog.py archive   # instances on any branch that are not catalogued
    python experiments/build_test_catalog.py readme --verification results/tables/<run>/verification.csv

Identifiers follow ``<prefix>_<family>_p<P>_f<F>_h<H>[_<tag>]`` where the prefix
is ``nm`` (no maintenance), ``a`` (A-check family), ``abcd`` (full hierarchy) or
``ab`` (partial A+B hierarchy, stored under ``abcd/partial``).
"""
import argparse
import csv
import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
CATALOG = DATA / 'tests'
TABLES = ROOT / 'results' / 'tables'
GIT_ROOT = ROOT.parents[1]

logger = logging.getLogger('build_test_catalog')

PREFIX = {'no_maintenance': 'nm', 'a_only': 'a', 'abcd': 'abcd', 'abcd/partial': 'ab'}
SIDECARS = ('solution', 'validation', 'metrics')
CANON_KEYS = ('Aircrafts', 'AIRCRAFT_INIT_POS', 'Flights', 'Maintenance_Thresholds',
              'Maintenance_Durations', 'Station_Capacity', 'Initial_Checks', 'Cost_Matrix',
              'Maintenance_Basis', 'Parameters', 'Units')

FAMILIES = {
    'cur': 'Curated boundary suite',
    'ctl': 'Strengthening control cases',
    'long': 'Long family (metadata-unit random fleets)',
    'c13': 'Constraint (13) witnesses',
    'fam': 'Constructive exact-feasible family',
    's7': 'Step 7 small tier (constructive A family)',
    'fbg': 'fore-benchgen v2 certified family',
    'rnd': 'Khaled-style random grid (DataCplex)',
    'm25': 'Phase-1 25-instance density/size matrix',
    'meta': 'Minute-basis metadata instances',
}

# Policies understood by experiments/verify_test_catalog.py.
POLICIES = ('classical', 'abcd', 'a_only', 'c13_iso_exact', 'c13_iso_split', 'c13_iso_paper',
            'abcd_beyond_horizon', 'abcd_c13_split', 'abcd_c13_paper')
C13_ISO = 'a_only@60 c13_iso_exact@60 c13_iso_split@60 c13_iso_paper@60'

CUR = 'data/instances/'
FAM_USE = ('Thesis Ch. 8 exact-feasible tournament (experiments/run_exact_feasible.py, '
           'run_full_heuristic_tournament.py)')
CUR_USE = ('Thesis Ch. 8 curated boundary suite; step4 LP bounds, step5 sensitivity bases, '
           'step6 arc-vs-path, exact-feasible tournament')


def _entry(category, family, tag, src, cls, policies, use, expect, tier=1):
    return dict(category=category, family=family, tag=tag, src=src, cls=cls,
                policies=policies, tier=tier, use=use, expect=expect)


def catalog_entries():
    """Return the catalog specification (one dict per test)."""
    e = []
    # ---------------- no maintenance ----------------
    e.append(_entry('no_maintenance', 'cur', 'no_checks_due', CUR + 'ABCD_no_maint_test.json',
                    'thesis-required', 'abcd@60 classical@60', CUR_USE,
                    'Feasible. All counters stay below their thresholds, so the integrated '
                    'model schedules no check and its optimum equals the classical optimum.'))
    e.append(_entry('no_maintenance', 'ctl', 'long_control', 'data/step7_long_control.json',
                    'regression', 'abcd@60 classical@60',
                    'Step 7 strengthening control (step7_*_control CSVs)',
                    'Feasible single-aircraft chain of 12 flights; thresholds are not reached, '
                    'so no check is scheduled and both policies give the same optimum.'))
    e.append(_entry('no_maintenance', 'ctl', 'strong_link_tiny', 'data/step7_strong_link_tiny.json',
                    'regression', 'abcd@60 classical@60',
                    'Step 7 strong-link LP control (step7_strong_link_lp_tiny.csv)',
                    'Feasible two-flight instance; the trigger-link strengthening must not '
                    'change the optimum.'))
    for tag, name in (('md_r1', 'md30_p20_h30_r1'), ('ld_r1', 'ld30_p30_h30_r1'),
                      ('xd_r1', 'xd30_p40_h30_r1')):
        e.append(_entry('no_maintenance', 'long', tag, f'data/Long_family/{name}.json',
                        'thesis-required', '',
                        'Thesis Ch. 8 classical 30-day study (thesis_final_20261003/classical_h30*.csv) '
                        'and Table strength_overlap_m20 (Gurobi overlap probe)',
                        'Classical routing (--no-maintenance) is feasible; CPLEX 12.9 does not '
                        'prove optimality within 10,000 s. Not re-run here (cost).', tier=4))
    # ---------------- A-check family ----------------
    e.append(_entry('a_only', 'c13', 'loophole', CUR + 'c13_loophole_test.json', 'thesis-required',
                    C13_ISO,
                    'Thesis Ch. 4 Constraint (13) defect and Ch. 8 loophole validation '
                    '(results/tables/c13/c13_loophole_validation.csv)',
                    'INFEASIBLE under the exact C13 and the split pair: one aircraft must fly '
                    'four 350-minute flights (1,400 minutes) with a 1,000-minute A threshold and no '
                    'station can host a check. The original paper C13 (c13_iso_paper) is a false '
                    'OPTIMAL (objective 400): F4 departs with 1,050 minutes, one violation reported '
                    'by both audits. a_only (exact, prior hours on) is infeasible.'))
    e.append(_entry('a_only', 'c13', 'splitgap', 'data/c13_witness/c13_split_gap_test.json',
                    'thesis-required', C13_ISO,
                    'Thesis Ch. 4 incompleteness of the day-window split C13 (gap-2 witness)',
                    'INFEASIBLE under the exact C13 (270-minute A threshold). The split pair is a '
                    'false OPTIMAL (objective 1,550, A checks after F1 and F5): it relaxes both rows '
                    'of a window whose endpoint days both carry a check, and F4 departs with 300 '
                    'minutes (one violation). The paper row is a false OPTIMAL without checks '
                    '(objective 500; F4 and F5 violate). a_only is infeasible.'))
    for tag, src in (('d050', 'data/feasible_family_smoke/A/DataCplex_density=0.5_p=4_h=7_test_0.json'),
                     ('d080', 'data/phase1_feasible_subset_A/DataCplex_density=0.8_p=4_h=7_test_0.json'),
                     ('d050', 'data/phase1_feasible_subset_A/DataCplex_density=0.5_p=6_h=10_test_0.json')):
        e.append(_entry('a_only', 'fam', tag, src, 'thesis-required',
                        'a_only@120 abcd@120 classical@120', FAM_USE,
                        'Feasible by construction (A threshold 270 flight minutes binds). '
                        'Integrated cost >= classical cost; every flight covered.'))
    for k in range(20):
        e.append(_entry('a_only', 's7', f'd065_t{k:02d}',
                        f'data/step7_feasible_large_A/DataCplex_density=0.65_p=8_h=14_test_{k}.json',
                        'thesis-required', 'a_only@120 abcd@120',
                        'Thesis Ch. 6 strengthening small tier (strength_bounds_tierS_A.csv, '
                        'step7_feasible_large_A*_cplexamp_*.csv)',
                        'Feasible and solved to proven optimality in seconds; LP bound equals '
                        'the MILP optimum (thesis Table strength_bounds_summary).', tier=2))
    # ---------------- full hierarchy ----------------
    curated = (
        ('capacity_bottleneck', 'ABCD_capacity_bottleneck_test',
         'Feasible, objective 8,000 (= classical) under all three C13 forms: MRO capacity '
         'forces checks to be staggered between aircraft and every flight is covered. The '
         'early-check term is zero, so 3 A checks (exact) and 4 A checks (split/paper) are '
         'alternative optima; greedy/Dijkstra leave a flight uncovered.'),
        ('check_hierarchy', 'ABCD_check_hierarchy_test',
         'Feasible, objective 13,000 (= classical) with one A and two B checks under all '
         'C13 forms; a heavier check satisfies lighter due checks (hierarchy).'),
        ('near_threshold', 'ABCD_near_threshold_test',
         'INFEASIBLE under all C13 forms. The file has no Target_Horizon_Days, so the model '
         'uses days 1..8; a C check (14 days) due by day 4 and a D check (42 days) due by '
         'day 6 cannot end inside the horizon. With --allow-checks-beyond-horizon the optimum '
         'is 34,400 (A, B, C, D; two checks end after the horizon). Classical optimum 20,000.'),
        ('all_checks', 'ABCD_all_checks_test',
         'Feasible, objective 23,400 under all C13 forms: one check of each type A/B/C/D, '
         '2,880 early-check minutes (5 x 2,880 = 14,400) plus assignment cost 9,000 '
         '(= classical). Historically recorded as infeasible under HiGHS with older models.'),
        ('multi_check', 'ABCD_multi_check_test',
         'Feasible. Exact C13: 30,400 with two A checks on tail 0 (F7 is a positioning '
         'flight) plus B, C, D. Split pair: 31,895, the second A moves from after F7 (day 4) '
         'to after F5 (day 3), +299 early minutes. Paper row: false OPTIMAL 30,400 with one A check; F7 and F8 '
         'violate the A limit. Classical optimum 16,000. Historically recorded as infeasible.'),
        ('two_b_one_c', 'ABCD_two_b_one_c_test',
         'Feasible, objective 14,000 (= classical) with two B checks and one C check under '
         'all C13 forms; no early-check minutes. Historically recorded as infeasible.'),
    )
    c13_matched = 'abcd@60 abcd_c13_split@60 abcd_c13_paper@60 classical@60'
    for tag, stem, expect in curated:
        policies = c13_matched + (' abcd_beyond_horizon@60' if tag == 'near_threshold' else '')
        e.append(_entry('abcd', 'cur', tag, f'{CUR}{stem}.json', 'thesis-required',
                        policies, CUR_USE, expect))
    e.append(_entry('abcd', 'fam', 'd050',
                    'data/feasible_family_smoke_abcd/ABCD/DataCplex_density=0.5_p=4_h=7_test_0.json',
                    'thesis-required', 'abcd@120 classical@120', FAM_USE,
                    'Feasible by construction with short C/D day thresholds (8/10 days).'))
    for r in range(1, 6):
        e.append(_entry('abcd', 'fbg', f'sma1_r{r}', f'data/fore_benchgen_v2/pilot_grid/sma1_p8_h8_r{r}.json',
                        'thesis-required', 'abcd@300',
                        'Thesis Ch. 6/8 medium tier (strength_bounds_tierM.csv, '
                        'fore_benchgen_v2_validation_milp_pilot.csv)',
                        'Feasible with a planted certificate (generator PASS). The MILP optimum '
                        'is at most the certificate cost; HiGHS proved optimality in ~5 s.', tier=2))
    for r in range(1, 6):
        e.append(_entry('abcd', 'fbg', f'sma2_r{r}', f'data/fore_benchgen_v2/pilot_grid/sma2_p8_h21_r{r}.json',
                        'thesis-required', 'abcd@600',
                        'fore-benchgen pilot grid (fore_benchgen_v2_sma2_milp_*.csv)',
                        'Feasible with a planted certificate; HiGHS proved optimality in 54-74 s.',
                        tier=3))
    for fam, p, h, reps in (('med1', 20, 8, 3), ('sma3', 8, 35, 3)):
        for r in range(1, reps + 1):
            e.append(_entry('abcd', 'fbg', f'{fam}_r{r}',
                            f'data/fore_benchgen_v2/large_grid/{fam}_p{p}_h{h}_r{r}.json',
                            'thesis-required', '',
                            'Thesis Ch. 6 large tier, build-only (strength_bounds_tierL.csv, '
                            'strength_bounds_scaling.csv)',
                            'Feasible with a planted certificate; used for model-size (z) '
                            'reduction only, no MILP solve reported.', tier=4))
    e.append(_entry('abcd', 'fbg', 'med3_r1', 'data/feasible_p20_h39/med3_p20_h39_r1.json',
                    'thesis-required', '',
                    'Thesis Table strength_p20_h39; tests/test_benchmark_validation.py',
                    'Feasible with a planted certificate (generator and MILP certificate PASS); '
                    'Gurobi proved optimality.', tier=4))
    for name in ('ld07_p30_h7_r1', 'xd07_p40_h7_r1'):
        e.append(_entry('abcd', 'long', name[:2] + '_r1', f'data/Long_family/{name}.json',
                        'regression', '', 'No thesis exhibit; Long-family 7-day members',
                        'Large random fleet; no reference solution.', tier=4))
    for name in ('md14_p20_h14_r1', 'ld07_p30_h14_r1', 'xd14_p40_h14_r1', 'ld21_p30_h21_r1',
                 'xd21_p40_h21_r1'):
        e.append(_entry('abcd', 'long', name[:2] + '_r1', f'data/Long_family/{name}.json', 'thesis-required', '',
                        'Thesis Ch. 8 integrated LP bounds (thesis_final_20261003/lp_evidence.csv)',
                        'Integrated LP relaxation solves; MILP not attempted in the thesis.',
                        tier=4))
    for path in sorted((DATA / 'instances').glob('DataCplex_density=*.json')):
        m = re.search(r'density=([\d.]+)_p=(\d+)_h=(\d+)', path.name)
        dtag = 'd' + f'{float(m.group(1)):.2f}'.replace('.', '')[:3]
        e.append(_entry('abcd', 'rnd', dtag, f'data/instances/{path.name}', 'thesis-required',
                        'abcd@300 classical@300',
                        'Thesis Ch. 8 Khaled-style random grid (phase3_scalability, step4 LP bounds)',
                        'Random density grid. Density 0.5 files are feasible. Density >= 0.95 '
                        'files with h <= 21 are routing-infeasible even without maintenance; '
                        'the p=10, h=30, density 1 file is routing-feasible, but the ABCD MILP '
                        'finds no incumbent within 300 s.', tier=3))
    for path in sorted((DATA / 'phase1_25_forced').glob('I*.json')):
        m = re.match(r'(I\d\d)_density=([\d.]+)_p=(\d+)_h=(\d+)', path.name)
        dtag = m.group(1).lower() + '_d' + f'{float(m.group(2)):.2f}'.replace('.', '')[:3]
        e.append(_entry('abcd', 'm25', dtag, f'data/phase1_25_forced/{path.name}', 'thesis-required',
                        'abcd@120 classical@120',
                        'Thesis Ch. 8 heuristic comparison matrix (experiments/phase2_comparison.py)',
                        'Forced-maintenance 5x5 density/size matrix; used for heuristic '
                        'comparison. Strict-coverage MILP is infeasible with and without '
                        'maintenance: every file has an airport whose departures outnumber the '
                        'aircraft that can reach it in time (no ferry), so heuristics must leave '
                        'flights unassigned.', tier=3))
    e.append(_entry('abcd', 'meta', 'sd_r1', 'data/test_check1/sd07_p10_f196_h7_r1.json',
                    'thesis-required', 'abcd@600 abcd_beyond_horizon@600',
                    'Post-correction regression for minute-basis thresholds and multi-day check overlap '
                    '(results/tables/test_check1_20261221)',
                    'Minute-basis A/B/C/D thresholds. Within the horizon, all due B/C/D checks '
                    'cannot complete, so the default policy is infeasible; with '
                    '--allow-checks-beyond-horizon a schedule covers all 196 flights and no '
                    'flight overlaps its own aircraft check.', tier=3))
    e.append(_entry('abcd', 'meta', 'ld_r1', 'data/ld07_p30_f574_h7_r1.json', 'thesis-required',
                    '', 'Thesis Ch. 8 pending re-run (marked \\recheck)',
                    'Minute-basis 30-aircraft case; must be re-run with the corrected model.',
                    tier=4))
    e.append(_entry('abcd/partial', 'fam', 'd050',
                    'data/feasible_family_smoke_ab/AB/DataCplex_density=0.5_p=4_h=7_test_0.json',
                    'thesis-required', 'abcd@120 classical@120', FAM_USE,
                    'Feasible by construction; A and B checks bind, C/D (30/45 days) do not.'))
    return e


# ---------------------------------------------------------------------------
# Instance metadata
# ---------------------------------------------------------------------------

def canonical_sha(doc):
    core = {k: doc[k] for k in CANON_KEYS if k in doc}
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def describe(path):
    raw = path.read_bytes()
    doc = json.loads(raw)
    flights = doc['Flights']
    params = doc.get('Parameters') or {}
    arrivals = [float(f[4]) for f in flights]
    horizon = params.get('Target_Horizon_Days')
    if horizon is None:
        m = re.search(r'h=(\d+)', path.name)
        horizon = int(m.group(1)) if m else math.ceil(max(arrivals) / 1440)
    capacity = doc.get('Station_Capacity') or {}
    units = doc.get('Units') or {}
    if doc.get('Maintenance_Basis'):
        basis = (f"thresholds in {units.get('Maintenance_Thresholds', params.get('Threshold_Units', '?'))}; "
                 + ', '.join(f'{c}={b}' for c, b in sorted(doc['Maintenance_Basis'].items())))
    elif 'A_B_counters' in units:
        basis = f"A/B {units['A_B_counters']}, C/D {units['C_D_counters']}"
    else:
        basis = 'legacy default: A/B flight minutes, C/D days'
    return dict(
        P=len(doc['Aircrafts']), F=len(flights), H=int(horizon),
        airports=len({f[1] for f in flights} | {f[2] for f in flights}),
        mro_stations=sum(1 for v in capacity.values() if float(v) > 0),
        thresholds=json.dumps(doc.get('Maintenance_Thresholds', {}), sort_keys=True),
        durations=json.dumps(doc.get('Maintenance_Durations', {}), sort_keys=True),
        threshold_units=basis,
        check_coverage=params.get('Check_Coverage', ''),
        mandatory_checks=params.get('Mandatory_Checks', ''),
        bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(), canon_sha256=canonical_sha(doc),
    )


def test_id(entry, meta):
    prefix = PREFIX[entry['category']]
    base = f"{prefix}_{entry['family']}_p{meta['P']}_f{meta['F']}_h{meta['H']}"
    return f"{base}_{entry['tag']}" if entry['tag'] else base


def working_tree_hashes():
    by_sha = defaultdict(list)
    for path in DATA.rglob('*.json'):
        if CATALOG in path.parents or re.search(r'\.(solution|validation|metrics|manifest)\.json$', path.name):
            continue
        by_sha[hashlib.sha256(path.read_bytes()).hexdigest()].append(path.relative_to(ROOT).as_posix())
    return by_sha


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

MANIFEST_FIELDS = ['test_id', 'category', 'family', 'family_name', 'class', 'tier', 'policies', 'P', 'F', 'H',
                   'airports', 'mro_stations', 'thresholds', 'durations', 'threshold_units',
                   'check_coverage', 'mandatory_checks', 'sidecars', 'bytes', 'sha256', 'canon_sha256',
                   'source_path', 'duplicate_paths', 'thesis_use', 'expected']


def build(args):
    duplicates = working_tree_hashes()
    rows, seen = [], set()
    for entry in catalog_entries():
        src = ROOT / entry['src']
        if not src.exists():
            raise FileNotFoundError(src)
        meta = describe(src)
        tid = test_id(entry, meta)
        if tid in seen:
            raise ValueError(f'duplicate test id {tid}')
        seen.add(tid)
        target_dir = CATALOG / entry['category']
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target_dir / f'{tid}.json')
        sidecars = []
        for kind in SIDECARS:
            side = src.with_name(src.name[:-5] + f'.{kind}.json')
            if side.exists():
                shutil.copyfile(side, target_dir / f'{tid}.{kind}.json')
                sidecars.append(kind)
        others = [p for p in duplicates.get(meta['sha256'], []) if p != entry['src']]
        rows.append(dict(test_id=tid, category=entry['category'], family=entry['family'],
                         family_name=FAMILIES[entry['family']], **{'class': entry['cls']},
                         tier=entry['tier'], policies=entry['policies'], sidecars=' '.join(sidecars),
                         source_path=entry['src'], duplicate_paths=' | '.join(others),
                         thesis_use=entry['use'], expected=entry['expect'], **meta))
    with open(CATALOG / 'manifest.csv', 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_FIELDS, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    recorded = recorded_results({r['source_path']: r['test_id'] for r in rows})
    with open(CATALOG / 'recorded_results.csv', 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=RECORDED_FIELDS)
        writer.writeheader()
        writer.writerows(recorded)
    logger.info('catalogued %d tests, %d recorded result rows', len(rows), len(recorded))


# ---------------------------------------------------------------------------
# recorded (historical) results
# ---------------------------------------------------------------------------

RECORDED_FIELDS = ['test_id', 'policy', 'solver', 'status', 'objective', 'bound', 'gap_pct', 'time_s',
                   'time_kind', 'vars', 'constraints', 'objective_basis', 'source']


def _read(rel):
    path = TABLES / rel
    if not path.exists():
        logger.warning('recorded source missing: %s', rel)
        return []
    with open(path, newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return ''


def recorded_results(by_source):
    stem_to_id = {Path(src).name[:-5]: tid for src, tid in by_source.items()}
    out = []

    def add(tid, **kw):
        if tid:
            row = {k: '' for k in RECORDED_FIELDS}
            row.update(test_id=tid, **kw)
            out.append(row)

    hist = 'historical objective (assignment + 100 per check-day)'
    for r in _read('_batch_hierarchy_highs.csv'):
        add(stem_to_id.get(r['stem']), policy='abcd', solver='HiGHS', status=r['status'],
            objective=_num(r['objective']), gap_pct=_num(r['gap_pct']), time_s=_num(r['wall_s']),
            time_kind='wall', vars=r['num_vars'], constraints=r['num_constraints'],
            objective_basis=hist, source='results/tables/_batch_hierarchy_highs.csv')
    labels = {
        'feas_A_p4h7_d05': 'data/feasible_family_smoke/A/DataCplex_density=0.5_p=4_h=7_test_0.json',
        'feas_AB_p4h7_d05': 'data/feasible_family_smoke_ab/AB/DataCplex_density=0.5_p=4_h=7_test_0.json',
        'feas_ABCD_p4h7_d05': 'data/feasible_family_smoke_abcd/ABCD/DataCplex_density=0.5_p=4_h=7_test_0.json',
        'feas_A_p4h7_d08': 'data/phase1_feasible_subset_A/DataCplex_density=0.8_p=4_h=7_test_0.json',
        'feas_A_p6h10_d05': 'data/phase1_feasible_subset_A/DataCplex_density=0.5_p=6_h=10_test_0.json',
        'ABCD_cap_botl': CUR + 'ABCD_capacity_bottleneck_test.json',
        'ABCD_hier': CUR + 'ABCD_check_hierarchy_test.json',
        'ABCD_near_thr': CUR + 'ABCD_near_threshold_test.json',
        'ABCD_no_maint': CUR + 'ABCD_no_maint_test.json',
    }
    for r in _read('exact_feasible/full_seven_method_tournament.csv'):
        if r['method'] not in ('classical_milp', 'integrated_milp'):
            continue
        add(by_source.get(labels.get(r['label'], '')),
            policy='classical' if r['method'] == 'classical_milp' else 'abcd', solver='HiGHS',
            status=r['status'], objective=_num(r['total_cost']), gap_pct=_num(r['mip_gap']),
            time_s=_num(r['wall_s']), time_kind='wall (incl. build)', vars=r['num_vars'],
            constraints=r['num_constraints'],
            objective_basis=f"{hist}; assignment {r['assignment_cost']}, events {r['maintenance_events']}",
            source='results/tables/exact_feasible/full_seven_method_tournament.csv (120 s limit)')
    for r in _read('c13/c13_loophole_validation.csv'):
        paper = r['use_paper_c13'] == 'True'
        note = (f"violation: {r['accumulated_min']} > {r['threshold_min']} min" if paper else 'no violation')
        add(by_source.get(CUR + 'c13_loophole_test.json'),
            policy='c13_iso_paper' if paper else 'c13_iso_split', solver='not recorded',
            status=r['solver_status'],
            objective_basis=note, source='results/tables/c13/c13_loophole_validation.csv')
    for rel, variant_kind in (('step7_feasible_large_A_cplexamp_milp.csv', 'baseline'),
                              ('step7_feasible_large_A_combined_cplexamp_milp.csv', 'combined')):
        for r in _read(rel):
            if r['variant'].startswith('strong_link'):
                continue
            add(stem_to_id.get(r['instance']), policy=f'default checks ({variant_kind})',
                solver='cplexamp (AMPL CPLEX)', status=r['status'], objective=_num(r['objective']),
                time_s=_num(r['runtime_s']), time_kind='solver', vars=r['variables'],
                constraints=r['constraints'], objective_basis=hist, source=f'results/tables/{rel}')
    for r in _read('strength_bounds_tierS_A.csv'):
        if r['mode'] not in ('milp', 'lp') or r['variant'] not in ('baseline', 'combined'):
            continue
        add(stem_to_id.get(r['instance']), policy=f"{r['mode']} ({r['variant']})", solver='HiGHS',
            status=r['status'], objective=_num(r['objective']), bound=_num(r['dual_bound']),
            gap_pct=_num(r['mip_gap']), time_s=_num(r['runtime_s']), time_kind='solver',
            vars=r['variables'], constraints=r['constraints'],
            objective_basis='strength-study objective', source='results/tables/strength_bounds_tierS_A.csv')
    for rel in ('fore_benchgen_v2_validation_milp_pilot.csv', 'fore_benchgen_v2_sma2_milp_probe.csv',
                'fore_benchgen_v2_sma2_milp_remaining_pilot.csv'):
        for r in _read(rel):
            add(stem_to_id.get(r['stem']), policy='abcd', solver='HiGHS', status=r['status'],
                objective=_num(r['objective']), gap_pct=_num(r['gap_pct']), time_s=_num(r['cpu_s']),
                time_kind='solver', vars=r['vars'], constraints=r['constraints'],
                objective_basis=f"certificate {r['certificate_status']}", source=f'results/tables/{rel}')
    for rel, policy in (('phase3/_batch_p3_integrated_milp.csv', 'abcd'),
                        ('phase3/_batch_p3_classical_milp.csv', 'classical')):
        for r in _read(rel):
            add(stem_to_id.get(r['stem']), policy=policy, solver='not recorded (phase3 default cbc)',
                status=r['status'], objective=_num(r['objective']), gap_pct=_num(r['gap_pct']),
                time_s=_num(r['wall_s']), time_kind='wall', vars=r['num_vars'],
                constraints=r['num_constraints'], objective_basis=hist,
                source=f'results/tables/{rel} (120 s limit)')
    for rel, policy in (('phase2/_batch_integrated_milp.csv', 'abcd'),
                        ('phase2/_batch_classical_milp.csv', 'classical')):
        for r in _read(rel):
            add(stem_to_id.get(r['stem']), policy=policy, solver='not recorded', status=r['status'],
                time_s=_num(r['wall_s']), time_kind='wall',
                objective_basis='no incumbent; run aborted at about 2-50 s', source=f'results/tables/{rel}')
    for r in _read('thesis_final_20261003/lp_evidence.csv'):
        add(stem_to_id.get(r['instance']), policy=f"LP relaxation, ABCD, cap={r['max_deferral_days']}",
            solver='CPLEX 12.9', status=r['status'], objective=_num(r['lp_bound']),
            time_s=_num(r['total_wall_s']), time_kind='wall (incl. build)', vars=r['n_var'],
            constraints=r['n_con'], objective_basis='LP lower bound',
            source='results/tables/thesis_final_20261003/lp_evidence.csv')
    for r in _read('thesis_final_20261003/classical_h30_complete_rev3.csv'):
        add(stem_to_id.get(r['instance']), policy='classical', solver='CPLEX 12.9', status=r['status'],
            objective=_num(r['primal_bound']), bound=_num(r['dual_bound']), gap_pct=_num(r['relative_gap_pct']),
            time_s=_num(r['wall_s']), time_kind='wall (10,000 s limit)', vars=r['variables'],
            constraints=r['constraints'], objective_basis='assignment cost',
            source='results/tables/thesis_final_20261003/classical_h30_complete_rev3.csv')
    gurobi_probe = (('md30_p20_h30_r1', 1160575.8, 1014693.0, 12.57),
                    ('ld30_p30_h30_r1', 1745535.1, 1511232.3, 13.42),
                    ('xd30_p40_h30_r1', 2310431.0, 2010885.6, 12.96))
    for stem, inc, lb, gap in gurobi_probe:
        add(stem_to_id.get(stem), policy='classical (interval cliques)', solver='Gurobi', status='time limit',
            objective=inc, bound=lb, gap_pct=gap, time_s=20, time_kind='limit',
            objective_basis='assignment cost', source='Thesis/tables/strength_overlap_m20.tex')
    add(stem_to_id.get('med3_p20_h39_r1'), policy='abcd', solver='Gurobi', status='optimal',
        objective=2054196, time_s=31.0, time_kind='solver (build 90.7 s)', vars=254520,
        constraints=669912, objective_basis='historical objective; certificate PASS',
        source='Thesis/tables/strength_p20_h39.tex')
    add(stem_to_id.get('sd07_p10_f196_h7_r1'), policy='abcd', solver='CPLEX 12.9',
        status='infeasible or unbounded', time_s=70.52, time_kind='solver', vars=24710, constraints=52756,
        objective_basis='early-check objective', source='results/tables/test_check1_20261221/run.log')
    add(stem_to_id.get('sd07_p10_f196_h7_r1'), policy='abcd_beyond_horizon', solver='CPLEX 12.9',
        status='time limit', objective=382332.1, gap_pct=9.5847, time_s=1804.68, time_kind='solver',
        vars=24710, constraints=53826,
        objective_basis='early-check objective; 196/196 flights, 0 own-aircraft overlaps',
        source='results/tables/test_check1_20261221/sd07_p10_f196_h7_r1_overhorizon_milp.txt')
    for rel in ('oop_bench_cplex_small_smoke.csv', 'oop_all_methods_compare_v2.csv'):
        for r in _read(rel):
            if r['method'] == 'milp_compact' and r['solver'].startswith('cplex'):
                add(stem_to_id.get(r['stem']), policy='abcd', solver='CPLEX (version not recorded)',
                    status=r['status'], objective=_num(r['objective']), gap_pct=_num(r['gap_pct']),
                    time_s=_num(r['wall_s']), time_kind='wall', objective_basis=hist,
                    source=f'results/tables/{rel}')
    return out


# ---------------------------------------------------------------------------
# archive listing (read-only scan of the working tree and every branch)
# ---------------------------------------------------------------------------

SIDECAR_RE = re.compile(r'\.(solution|manifest|metrics|validation|routes|meta|events)\.json$', re.I)


def _git(*args):
    return subprocess.run(['git', '-C', str(GIT_ROOT), *args], capture_output=True, check=True).stdout


def archive(args):
    with open(CATALOG / 'manifest.csv', newline='', encoding='utf-8') as handle:
        catalogued = {r['canon_sha256'] for r in csv.DictReader(handle)}
    found = {}

    def add(raw, location):
        try:
            doc = json.loads(raw)
        except ValueError:
            return
        if not isinstance(doc, dict) or 'Flights' not in doc or 'Aircrafts' not in doc:
            return
        key = canonical_sha(doc)
        if key in catalogued:
            return
        params = doc.get('Parameters') or {}
        arrivals = [float(f[4]) for f in doc['Flights']] or [0]
        rec = found.setdefault(key, dict(
            canon_sha256=key, P=len(doc['Aircrafts']), F=len(doc['Flights']),
            H=params.get('Target_Horizon_Days', math.ceil(max(arrivals) / 1440)),
            thresholds=json.dumps(doc.get('Maintenance_Thresholds', {}), sort_keys=True),
            locations=set()))
        rec['locations'].add(location)

    scan_root = GIT_ROOT / 'AirPortSchedules'
    for path in scan_root.rglob('*.json'):
        rel = path.relative_to(GIT_ROOT).as_posix()
        if SIDECAR_RE.search(path.name) or any(s in rel for s in ('/results/', '/.venv/', '/venv/',
                                                                   '/releases/', '/data/tests/')):
            continue
        add(path.read_bytes(), f'WT:{rel}')
    refs = _git('for-each-ref', '--format=%(refname:short)', 'refs/heads', 'refs/remotes').decode().split()
    blobs = defaultdict(list)
    for ref in (r for r in refs if not r.endswith('/HEAD')):
        for line in _git('ls-tree', '-r', ref, '--', 'AirPortSchedules').decode('utf-8', 'replace').splitlines():
            meta, path = line.split('\t', 1)
            _, kind, blob = meta.split()
            if (kind == 'blob' and path.lower().endswith('.json') and not SIDECAR_RE.search(path)
                    and '/results/' not in path and '/releases/' not in path):
                blobs[blob].append(f'{ref}:{path}')
    for blob, locations in blobs.items():
        raw = _git('cat-file', '-p', blob)
        for location in locations:
            add(raw, location)
    with open(CATALOG / 'archive_manifest.csv', 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=['canon_sha256', 'P', 'F', 'H', 'thresholds',
                                                    'n_locations', 'locations'])
        writer.writeheader()
        for rec in sorted(found.values(), key=lambda r: min(r['locations'])):
            locs = sorted(rec['locations'])
            writer.writerow({**rec, 'n_locations': len(locs), 'locations': ' | '.join(locs)})
    logger.info('archive: %d uncatalogued canonical instances', len(found))


# ---------------------------------------------------------------------------
# README generation
# ---------------------------------------------------------------------------

POLICY_TEXT = {
    'classical': 'routing only (`--no-maintenance`): coverage, turn/overlap rows, assignment cost',
    'abcd': 'application defaults: all check types in the file, hierarchy, exact C13, early-check objective',
    'a_only': 'defaults restricted to A checks (`--only-checks A`)',
    'c13_iso_exact': 'A only, no hierarchy, prior hours ignored; exact C13 (harness/API only)',
    'c13_iso_split': 'same isolation; day-window split pair (`c13_formulation="split"`)',
    'c13_iso_paper': 'same isolation; original Khaled et al. (2018) row (`c13_formulation="paper"`)',
    'abcd_beyond_horizon': 'defaults with `--allow-checks-beyond-horizon`',
    'abcd_c13_split': 'defaults with `--c13 split`',
    'abcd_c13_paper': 'defaults with `--c13 paper`',
}

FAMILY_TEXT = {
    'cur': ('Hand-built boundary cases from `data/instances/`. Legacy unit convention (A/B flight '
            'minutes, C/D days) and no `Target_Horizon_Days`, so the model horizon is '
            '`max(8, last arrival day + 1)` days.'),
    'ctl': 'Tiny control instances of the Step 7 strengthening study (`data/step7_*.json`).',
    'long': ('Long-family random fleets (`data/Long_family/`), 20-40 aircraft and 7-30 days. '
             'Tier 4: not solved by the verification harness.'),
    'c13': ('Constraint (13) witnesses. Each is solved under the three C13 forms with A checks only, '
            'no hierarchy and no prior hours, so only the C13 form decides (thesis Ch. 4 and 8).'),
    'fam': ('Constructive exact-feasible instances (`data/feasible_family_smoke*`, '
            '`data/phase1_feasible_subset_A`) of the Ch. 8 exact-feasible tournament.'),
    's7': 'Step 7 small tier: density 0.65, 8 aircraft, 14 days (`data/step7_feasible_large_A/`).',
    'fbg': ('fore-benchgen v2 instances with a planted feasible certificate (`data/fore_benchgen_v2/`, '
            '`data/feasible_p20_h39/`). `certificate_objective` is the model objective at the '
            'certificate, an upper bound on the optimum when the certificate is representable.'),
    'rnd': 'Khaled-style random grid (`data/instances/DataCplex_density=*.json`).',
    'm25': 'Phase-1 forced-maintenance 5x5 density/size matrix (`data/phase1_25_forced/`).',
    'meta': ('Minute-basis metadata instances: thresholds in minutes with a declared basis per check '
             '(`Maintenance_Basis`) and an explicit `Target_Horizon_Days`.'),
}

README_HEAD = """# Thesis test catalog (`data/tests/`)

Generated by `python experiments/build_test_catalog.py readme`; edit the generator, not this file.

The catalog gathers every instance the thesis and its regression suite rely on, under uniform
names, classified by maintenance content. It is copy-only: each file is a byte-for-byte copy
of its historical source, which stays in place. `manifest.csv` records the source path, byte
SHA-256 and canonical SHA-256 of every test, and any other working-tree path with the same
bytes.

## 1. Layout and naming

| Folder | Content |
|---|---|
| `no_maintenance/` | instances whose thresholds are not reached in the horizon, and routing-only instances |
| `a_only/` | A-check families and the Constraint (13) witnesses |
| `abcd/` | full A/B/C/D hierarchy instances |
| `abcd/partial/` | A+B family (C/D thresholds not reached) |
| `manifest.csv` | one row per test: size, thresholds, units, class, tier, policies, provenance, expected behaviour |
| `recorded_results.csv` | historical results found in `results/tables/` and thesis tables (solver, status, objective, time) |
| `archive_manifest.csv` | instances found on any branch or folder that are *not* catalogued (with all locations) |

Identifiers are `<prefix>_<family>_p<P>_f<F>_h<H>[_<tag>]`: prefix `nm` (no maintenance),
`a` (A only), `abcd` (full hierarchy) or `ab` (partial A+B); `P` aircraft, `F` flights,
`H` horizon days as declared by the file (or the last arrival day). Sidecars
`<id>.solution.json`, `.validation.json`, `.metrics.json` are copied when the source has them.

## 2. Classes, tiers and policies

* **Class**: `thesis-required` (cited by a thesis table, figure or claim) or `regression`.
* **Tier**: 1 = seconds, 2 = up to 5 minutes, 3 = up to 10 minutes per run, 4 = not solved by
  the harness (large; LP-bound, build-only or long classical runs, see recorded results).
* **Policies** (manifest column `policies`, `name@time_limit_s`):

| Policy | Model |
|---|---|
"""

README_RULES = """
## 3. Model rules the expectations refer to

* **Flight-hour checks** (A, and B unless declared calendar): an aircraft may depart only if
  its counter since the last covering check is strictly below the limit, unless a covering
  check is triggered after that flight. One crossing flight (departs below, lands above) and
  one positioning flight to the check station are therefore allowed. The default exact C13
  (`--c13 exact`) enforces exactly this rule (thesis Theorem `thm:c13_exact`); `--c13 split`
  and `--c13 paper` are comparison forms that can accept violating schedules (Section 7).
* **Calendar checks** (C, D; B in metadata instances): day windows (C12) and initial deadlines
  (C12b).
* **Hierarchy**: D covers C, B, A; C covers B, A; B covers A.
* **Occupancy**: a check occupies its full duration. No flight of the same aircraft may overlap
  it at any airport (interval blocking), and it must end inside the horizon unless
  `--allow-checks-beyond-horizon` is given. Station capacity is charged on every occupied day.
* **Horizon**: `Parameters.Target_Horizon_Days` if present, else `max(8, last arrival day + 1)`.
* **A/B deferral**: the default cap is three days (`--max-hour-check-deferral-days`); `none`
  restores the full remaining horizon. A cap restricts the feasible set.
* **Objective** (default `--objective early_check`): assignment cost + 5 x early-check minutes
  (limit minus counter at each performed check; `--early-check-penalty`). Historical results
  used `check_days` (assignment + 100 per check-day) or other objectives and are **not
  comparable** with the fresh objective values; compare statuses and audits instead.

## 4. Fresh verification

"""

README_TAIL = """
## 7. Constraint (13) history

1. Khaled et al. (2018), eq. (13), `--c13 paper`: the big-M term `M(2 - y_d - y_d')` relaxes the
   row whenever an endpoint day has no check. Witness `a_c13_p1_f4_h3_loophole`: false optimal
   400, the fourth flight departs with 1,050 minutes against a 1,000-minute limit.
2. Endpoint-anchored split pair (former default, `--c13 split`): closes that loophole but is
   still incomplete, because a day-granular row cannot separate the flights before and after
   a check on the same day. Witness `a_c13_p1_f5_h3_splitgap`: false optimal 1,550 with one
   violating departure. On `abcd_cur_p4_f16_h4_multi_check` it moves a check one day early
   (31,895 instead of 30,400).
3. Exact minute-level counters (current default, `--c13 exact`): both witnesses infeasible, no
   audit violation on any catalogued run.

Solver status alone does not reveal these defects (every false-feasible schedule is reported
optimal); they are found by the audits, which rebuild the counters without the C13 rows.

## 8. Known approximations and open issues

* The exact C13 is exact for the rule of Section 3; a stricter landing rule (counter at most
  the limit after every landing) is a different model. The heuristic timeline oracle uses
  that stricter rule, so heuristic and MILP route sets can differ near the limits.
* The early-check objective counts calendar checks at day granularity.
* Legacy files without `Target_Horizon_Days` get a minimum 8-day horizon; with the strict
  occupancy horizon this makes `abcd_cur_p6_f20_h4_near_threshold` infeasible (a 14-day C and a
  42-day D check cannot end inside 8 days).
* `experiments/run_batch.py` does not pass `allow_checks_beyond_horizon`; the ACO heuristic
  ignores `enabled_checks`; the C13 variants of `reproduce_tables.py` do not forward their flags.
* Recorded (historical) results predate the corrected model and objective; they are kept for
  provenance only.

## 9. Reproduction

```powershell
# rebuild the catalog, the manifest and recorded_results.csv (copy-only)
python experiments/build_test_catalog.py build
# list uncatalogued instances on every branch and folder
python experiments/build_test_catalog.py archive
# fresh CPLEX verification (one subprocess per run, audits included)
python experiments/verify_test_catalog.py --tiers 1 --out results/tables/<run>
python experiments/verify_test_catalog.py --tiers 2 3 --out results/tables/<run> --resume
# regenerate this file
python experiments/build_test_catalog.py readme --verification results/tables/<run>/verification.csv
# optionally include a separate tier-4 worker result
python experiments/build_test_catalog.py readme --verification results/tables/<run>/verification.csv `
  --supplemental-run results/tables/<run>/tier4_p20_h39.json
# one test from the command line
python src/model.py --mode milp --solver cplex --time-limit 60 `
  --data data/tests/abcd/abcd_cur_p4_f16_h4_multi_check.json
```
"""


def _fmt(value, digits=0):
    if value in (None, ''):
        return ''
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isnan(number):
        return ''
    if digits == 0:
        return f'{round(number):,}'
    return f'{number:,.{digits}f}'


def _md(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


def readme(args):
    with open(CATALOG / 'manifest.csv', newline='', encoding='utf-8') as handle:
        tests = list(csv.DictReader(handle))
    with open(CATALOG / 'recorded_results.csv', newline='', encoding='utf-8') as handle:
        recorded = defaultdict(list)
        for row in csv.DictReader(handle):
            recorded[row['test_id']].append(row)
    fresh, metas = {}, []
    for path in args.verification:
        path = Path(path)
        with open(path, newline='', encoding='utf-8') as handle:
            for row in csv.DictReader(handle):
                fresh[row['stem'], row['policy']] = row
        metas += [json.loads(m.read_text(encoding='utf-8'))
                  for m in sorted(path.parent.glob('metadata_tiers_*.json'))]
        run_dir = path.parent.relative_to(ROOT).as_posix() if path.is_absolute() else path.parent.as_posix()

    out = [README_HEAD.rstrip('\n')]
    out += [f'| `{name}` | {text} |' for name, text in POLICY_TEXT.items()]
    out.append(README_RULES.rstrip('\n') + '\n')
    if metas:
        m = metas[0]
        limits = sorted({float(r['time_limit_s']) for r in fresh.values()
                         if r.get('time_limit_s') not in ('', None)})
        limit_text = ', '.join(f'{_fmt(limit, 0)} s' for limit in limits) or 'not recorded'
        out.append(f"Run directory `{run_dir}` (`verification.csv`, per-run solutions in `solutions/`). "
                   f"Solver: {m.get('solver')}, CPLEX {m.get('cplex')}, default threads and "
                   f"tolerances (relative MIP gap 0.01 %), heuristic warm start (the `run_milp` "
                   f"default, which also sets `mip limits cutpasses {m.get('cutpasses')}`), "
                   f"Python {m.get('python')}, "
                   f"{m.get('machine')}, {m.get('cpu_count')} logical CPUs, A/B deferral cap "
                   f"{m.get('max_hour_check_deferral_days')} days. Per-run time limit(s): "
                   f"{limit_text}. Started "
                   + ', '.join(f"{x.get('started')} (tier{'s' if len(x.get('tiers', [])) > 1 else ''} {', '.join(map(str, x.get('tiers', [])))})"
                               for x in metas) + '.')
    out.append("""
Each (test, policy) pair runs in its own process with the time limit recorded in
`verification.csv` (`time_limit_s`), which can override the manifest budget. The worker
calls `model.run_milp` and then audits the incumbent independently of the model rows:

* `own_overlaps`: a flight overlapping another flight or a check of the same aircraft;
* `fh_overdue`: departures that break the flight-hour rule of Section 3, recomputed from the
  event list (`+n` = on a day on which a covering check starts);
* `cal_miss`: calendar initial deadlines missed;
* `validator`: violations found by `src/validate_maintenance.py` from the raw `x` and trigger values;
* `certificate`: for fore-benchgen tests, the planted certificate checked against the model rows.

`optimal` means proven within CPLEX's default gap; `maxTimeLimit` is the best incumbent at the
limit, with its gap. Times are seconds: `cpu` is the solver time reported by CPLEX, `total`
is measured around `model.run_milp` and includes model construction, but excludes the worker's
independent post-solve audits and certificate verification.
""")
    # summary
    runs = [fresh[k] for k in fresh if k[0] in {t['test_id'] for t in tests}]
    status_count = defaultdict(int)
    for r in runs:
        status_count[r['status'] or 'error'] += 1
    audit_bad = [r for r in runs if r['status'] not in ('infeasible', '') and r['policy'] in
                 ('abcd', 'a_only', 'c13_iso_exact', 'abcd_beyond_horizon') and
                 any((r.get(k) or '0') not in ('0', '') for k in
                     ('own_overlaps', 'fh_overdue_departures', 'fh_overdue_check_day',
                      'calendar_deadline_misses', 'ab_validator_violations'))]
    out.append('## 5. Summary\n')
    out.append('| Category | Tier | Tests | Runs verified |')
    out.append('|---|---|---|---|')
    groups = defaultdict(list)
    for t in tests:
        groups[t['category'], t['tier']].append(t)
    for (cat, tier), items in sorted(groups.items()):
        n_runs = sum(1 for t in items for k in fresh if k[0] == t['test_id'])
        out.append(f'| {cat} | {tier} | {len(items)} | {n_runs} |')
    out.append('')
    out.append('Fresh run statuses: ' + ', '.join(f'{k} {v}' for k, v in sorted(status_count.items()))
               + f'. Default-model runs (exact C13) with any audit violation: {len(audit_bad)}.')
    pending = [(t['test_id'], p.split('@')[0]) for t in tests for p in t['policies'].split()
               if (t['test_id'], p.split('@')[0]) not in fresh]
    if pending:
        out.append(f'Runs listed in the manifest but not yet verified: {len(pending)} '
                   '(regenerate this file after the run completes).')
    out.append('')

    out.append('## 6. Tests\n')
    by_family = defaultdict(list)
    for t in tests:
        by_family[t['category'], t['family']].append(t)
    for (cat, fam), items in by_family.items():
        out.append(f"### `{cat}` / {FAMILIES[fam]} (`{fam}`)\n")
        out.append(FAMILY_TEXT.get(fam, '') + '\n')
        out.append('| Test | P | F | H | Tier | Class | Thresholds | Units | Source |')
        out.append('|---|---|---|---|---|---|---|---|---|')
        for t in items:
            out.append(f"| `{t['test_id']}` | {t['P']} | {t['F']} | {t['H']} | {t['tier']} | {t['class']} | "
                       f"`{_md(t['thresholds'])}` | {_md(t['threshold_units'])} | `{t['source_path']}` |")
        out.append('')
        expects = defaultdict(list)
        for t in items:
            expects[t['expected']].append(t['test_id'])
        for text, ids in expects.items():
            who = 'All tests' if len(ids) == len(items) and len(items) > 1 else ', '.join(f'`{i}`' for i in ids)
            out.append(f'**Expected** ({who}): {_md(text)}\n')
        uses = sorted({t['thesis_use'] for t in items})
        out.append('**Thesis use**: ' + '; '.join(_md(u) for u in uses) + '\n')
        rows = [(t, fresh[t['test_id'], p.split('@')[0]]) for t in items for p in t['policies'].split()
                if (t['test_id'], p.split('@')[0]) in fresh]
        if rows:
            out.append('Fresh CPLEX results:\n')
            out.append('| Test | Policy | Status | Objective | Gap % | Checks | Early min | Overlaps | '
                       'FH overdue | Cal miss | Validator | Certificate | cpu s | total s |')
            out.append('|---|---|---|---|---|---|---|---|---|---|---|---|---|---|')
            for t, r in rows:
                overdue = r['fh_overdue_departures']
                if (r['fh_overdue_check_day'] or '0') not in ('0', ''):
                    overdue = f"{overdue} +{r['fh_overdue_check_day']}"
                cert = ''
                if r['certificate_check']:
                    cert = f"{_fmt(r['certificate_objective'])} {r['certificate_check'].split(' ')[0]}"
                status = r['status'] or ('error: ' + _md(r['error'])[:60])
                out.append(f"| `{t['test_id']}` | {r['policy']} | {status} | {_fmt(r['objective'])} | "
                           f"{_fmt(r['gap_pct'], 3)} | {r['checks']} | {_fmt(r['early_check_min'])} | "
                           f"{r['own_overlaps']} | {overdue} | {r['calendar_deadline_misses']} | "
                           f"{r['ab_validator_violations']} | {cert} | {_fmt(r['cpu_s'], 2)} | "
                           f"{_fmt(r['total_s'], 2)} |")
            out.append('')
        hist = [(t['test_id'], h) for t in items for h in recorded.get(t['test_id'], [])]
        if hist:
            out.append('<details><summary>Recorded historical results '
                       f'({len(hist)} rows; objectives not comparable)</summary>\n')
            out.append('| Test | Policy | Solver | Status | Objective | Bound | Gap % | Time s | Time kind | Source |')
            out.append('|---|---|---|---|---|---|---|---|---|---|')
            for tid, h in hist:
                out.append(f"| `{tid}` | {_md(h['policy'])} | {_md(h['solver'])} | {_md(h['status'])} | "
                           f"{_fmt(h['objective'], 1)} | {_fmt(h['bound'], 1)} | {_fmt(h['gap_pct'], 3)} | "
                           f"{_fmt(h['time_s'], 2)} | {_md(h['time_kind'])} | `{_md(h['source'])}` |")
            out.append('\n</details>\n')
    out.append(README_TAIL)
    if args.supplemental_run is not None:
        path = args.supplemental_run
        result = json.loads(path.read_text(encoding='utf-8'))
        meta_paths = sorted(path.parent.glob('metadata_tiers_*.json'))
        meta = json.loads(meta_paths[0].read_text(encoding='utf-8')) if meta_paths else {}
        overdue = result.get('fh_overdue_departures', '')
        if result.get('fh_overdue_check_day') not in ('', None, '0', 0):
            overdue = f"{overdue} +{result['fh_overdue_check_day']}"
        out.append('\n## 10. Supplemental tier-4 CPLEX run\n')
        out.append(f"Run file `{path.as_posix()}`; "
                   f"solver: {meta.get('solver', 'CPLEX')}, CPLEX {meta.get('cplex', 'version not recorded')}. "
                   "This is outside the tier 1--3 harness counts.\n")
        out.append('| Test | Policy | Limit s | Status | Objective | Gap % | Vars | Constraints | '
                   'z vars | Checks | After horizon | Overlaps | FH overdue | Calendar misses | '
                   'Validator | Certificate objective | Certificate | CPU s | Total s |')
        out.append('|---|---|---:|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---|---:|---:|')
        out.append(f"| `{result.get('stem', '')}` | {result.get('policy', '')} | "
                   f"{_fmt(result.get('time_limit_s'))} | {result.get('status', '')} | "
                   f"{_fmt(result.get('objective'), 1)} | {_fmt(result.get('gap_pct'), 3)} | "
                   f"{_fmt(result.get('vars'))} | {_fmt(result.get('constraints'))} | "
                   f"{_fmt(result.get('z_vars'))} | {result.get('checks', '')} | "
                   f"{_fmt(result.get('checks_after_horizon'))} | "
                   f"{_fmt(result.get('own_overlaps'))} | {_fmt(overdue)} | "
                   f"{_fmt(result.get('calendar_deadline_misses'))} | "
                   f"{_fmt(result.get('ab_validator_violations'))} | "
                   f"{_fmt(result.get('certificate_objective'), 1)} | "
                   f"{result.get('certificate_check', '')} | {_fmt(result.get('cpu_s'), 2)} | "
                   f"{_fmt(result.get('total_s'), 2)} |")
    target = CATALOG / 'README.md'
    target.write_text('\n'.join(out), encoding='utf-8', newline='\n')
    logger.info('wrote %s (%d tests, %d fresh runs, %d pending)', target, len(tests), len(runs), len(pending))


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('build')
    sub.add_parser('archive')
    rd = sub.add_parser('readme')
    rd.add_argument('--verification', nargs='+', required=True,
                    help='verification.csv file(s) from experiments/verify_test_catalog.py')
    rd.add_argument('--supplemental-run', type=Path,
                    help='separate tier-4 worker result JSON to include after the catalog')
    args = parser.parse_args()
    {'build': build, 'archive': archive, 'readme': readme}[args.command](args)


if __name__ == '__main__':
    sys.exit(main())
