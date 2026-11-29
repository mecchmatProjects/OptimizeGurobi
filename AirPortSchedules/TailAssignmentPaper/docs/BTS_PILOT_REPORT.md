# BTS routing pilot and discrepancy report

Date: 29 November 2026.

## Verdict and approved scope

**The new evidence demonstrates an actual basic-model feasibility defect on
public-timetable-derived inputs. It does not close the operational-maintenance,
independent-source breadth or public-release gaps.**

The approved run was ten density-one, ten-aircraft, seven-day inputs,
replicates 0..9, with both formulations and ten seconds per solve. All 320
generated inputs were audited without maintenance optimization. The ten
inputs were selected before observing solver results; there was no
outcome-based replacement. The full 1,000-call workload was not run.

The updated [paper source](../paper/main.tex) reports the findings in the
[computational section](../paper/sections/07_computational.tex), with the
abstract, introduction, literature and conclusion aligned. Historical
synthetic experiment results are retained separately, not relabelled as BTS
results. The reconstructed workload CSVs retain `NOT_RUN`.

## Inputs and protocol

- Source: official US BTS September 2025 Reporting Carrier On-Time Performance
  ZIP, Southwest (`WN`); timezone mapping from OpenFlights.
- Selection: 562,439 source rows; 452,078 other-carrier rows, 472
  cancelled/diverted rows and 977 outside-horizon rows excluded; 108,912
  scheduled flights retained.
- This is retrospective schedule selection, not a disruption forecast.
  Scheduled block times, not actual airborne hours, define flight duration.
- Homogeneous compatibility, inferred initial positions, 30-minute turns,
  assignment costs and maintenance parameters are assumptions. No observed
  airline assignment costs, maintenance histories or operational tail
  assignments are used.
- All 320 generated samples share one source-month cluster and can share
  flights. They do not represent 320 independent airline/month observations.
- Pilot flight counts range from 301 to 332.
- CPLEX 12.9.0.0; Pyomo 6.10.1; Python 3.12.0; Windows 10.
- One solver thread, wall-clock limit 10 seconds (`clocktype=2`), presolve on
  (`"y"` in the CPLEX shell), default cuts, seed 20261129, relative MIP
  tolerance 1e-4, no warm start. Profile order alternates by replicate.
- Both profiles include strict-time routing balance and exclude maintenance.
  `pairwise_overlap` adds explicit pairwise rows, not clique rows.
  `allow_ferry=True` is the model API's routing-balance switch, not permission
  to operate unscheduled ferry flights.

Default cuts and the absence of presolve-off runs differ from Khaled's
original Tables 5/6 protocol. These are paired routing-feasibility tests,
not a claimed replication of those tables.

## Measured results

Source: [runs.csv](../results/tables/bts_study_20261129_v3/runs.csv) and
[summary.json](../results/tables/bts_study_20261129_v3/summary.json).

**All 20 models report optimality; all returned model gaps are zero to
numerical precision.** No pilot run timed out or lacked an incumbent.
However, model optimality does not imply physical feasibility.

| Replicate | Flights | Basic objective | Corrected objective | Basic replay | Corrected replay |
|---:|---:|---:|---:|:---:|:---:|
| 0 | 315 | 1,450,484 | 1,453,012 | FAIL | PASS |
| 1 | 320 | 1,473,340 | 1,478,131 | FAIL | PASS |
| 2 | 312 | 1,421,983 | 1,421,983 | PASS | PASS |
| 3 | 314 | 1,461,549 | 1,461,549 | PASS | PASS |
| 4 | 320 | 1,480,286 | 1,480,286 | PASS | PASS |
| 5 | 321 | 1,472,027 | 1,472,027 | PASS | PASS |
| 6 | 321 | 1,431,712 | 1,431,712 | PASS | PASS |
| 7 | 326 | 1,432,783 | 1,432,783 | PASS | PASS |
| 8 | 332 | 1,570,675 | 1,576,200 | FAIL | PASS |
| 9 | 301 | 1,389,833 | 1,389,833 | PASS | PASS |

Objectives are synthetic cost units, not dollars. The corrected objectives
exceed the invalid basic objectives by 0.174287%, 0.325180% and 0.351760%
for replicates 0, 1 and 8. Invalid low-cost solutions are not operational
savings or physical upper bounds. Among the seven jointly valid optima,
maximum absolute objective difference is 1.4668330550193787e-08
(floating-point noise).

The three failed basic assignments satisfy every active basic-model row,
including in a separate reconstruction from the saved assignments. They
contain eight conflicting flight pairs. Each has a same-origin,
same-departure conflict, demonstrating the corner case rather than merely
suggesting one from objective differences.

Concrete witness: in [replicate 0's saved basic assignment](../results/tables/bts_study_20261129_v3/schedules/r0_basic_balance.json),
aircraft 9 operates both flight 151 HOU-HRL, `(departure, arrival)=(5090,5155)`,
and flight 152 HOU-ONT, `(5090,5285)`. Times are minutes from the common UTC
origin. One aircraft cannot depart Houston for both destinations at once.
Their turn-extended occupancy intervals overlap for 95 minutes. Across the
three failing schedules, the largest such intersection is 160 minutes;
this statistic includes the 30-minute turn, not just time in flight.

### Descriptive timing, not a speedup claim

| Wall-clock metric, seconds | Basic | Pairwise corrected |
|---|---:|---:|
| Mean construction | 0.102821 | 0.271605 |
| Mean solve call | 0.409440 | 0.878896 |
| Median solve call | 0.406993 | 0.806781 |
| Mean total per run | 0.594477 | 1.339552 |

Solve-call time includes writing the model, calling the solver and loading
the solution. Total time also includes construction and independent replay.
External solver CPU time was not measured; `cpu_s` is deliberately empty.
Single repeats, subsecond measurements, shared source data and one machine
do not support general runtime rankings or significance inference.

The earlier manuscript's corrected input-level paired timing analysis is
unchanged: repetitions are averaged within input before Wilcoxon/Holm
inference. The BTS pilot is not pooled with it and does not provide new
evidence for Option A versus Option B speed.

## Full 320-input audit

Source: [input_audit.csv](../results/tables/bts_study_20261129_v3/input_audit.csv)
and [complete certificate diagnostics](../results/tables/bts_study_20261129_v3/input_audit_details.json).

| Check | Result |
|---|---:|
| Routing coverage/continuity/turn replay | 320/320 PASS |
| Inventory fleet lower bound matches certificate and declared minimum | 320/320 |
| Inputs with same-origin simultaneous departures | 314/320 |
| Inputs with UTC day-crossing flights | 320/320 |
| Option A input certificate supported | 0/320 |
| Option B input certificate supported | 0/320 |
| Maintenance optimization solves | 0 |

Every input lacks maintenance service windows and A-check buffers. Option B
also lacks protected periods, and all inputs violate its same-day-flight
assumption. These are **unsupported**, not proven infeasible maintenance
instances. Routing certificates are not maintenance certificates.

## Discrepancies and remaining gaps

1. **Basic formulation defect observed.** Three model-optimal assignments are
   physically invalid. The existing pairwise correction eliminates these
   returned violations in all ten cases. The observation is 3/10 in this
   selected sample, not an estimate of prevalence across airlines.
2. **Original benchmark not recovered/authenticated.** These are new
   semi-synthetic BTS-based inputs, not Khaled's author files. The original
   prose states 400 basic inputs; the displayed two-density, four-fleet,
   four-horizon grid with ten replicates contains 320. The generator follows
   the printed rows. Maintenance printed rows use H=15,21,30, while the
   surrounding prose also mentions H=7.
3. **Fractional density requires a policy.** The approved floor policy gives
   0.90, 0.95, 28/30 and 0.95 at P=10,20,30,40 for nominal density 0.95.
   Requested and achieved densities remain separate.
4. **No operational maintenance validation.** Missing windows, buffers,
   protected periods and actual initial counters require documented data or
   explicitly synthetic scenarios. Adding arbitrary values until inputs pass
   would not repair this evidence gap.
5. **Maintenance table support is incomplete.** The model does not consume
   generated station/day/aircraft maintenance costs or implement Table 11's
   landing-count resource. The JSON's A threshold is 64 hours; Table 10's
   72-hour variant requires an explicit override. No Table 10/11 result is
   claimed.
6. **Breadth is limited.** Only one carrier/month is sourced and only ten
   seven-day inputs are optimized. Larger P/H cells are audited, not solved.
   Assignment costs, compatibility and inferred initial positions limit
   operational interpretation.
7. **Public release remains open.** The historical
   [November 20 archive](../results/archive/profile_evidence_20261120/)
   still matches its stored ZIP hash, but contains an outdated timing
   summarizer/manuscript, omits the paired timing CSV and lacks
   `experiments/run_khaled_30day.py`, imported by its tests. A prior extracted
   test-collection check failed on that missing module. It is preserved as
   history, not silently overwritten or called submission-ready.
   The new local `sources.zip` is an executed-source snapshot, not a full
   portable distribution: data live separately, dependencies are not fully
   frozen, no clean-machine full-release test was performed, and no DOI or
   public deposit was created. OpenFlights attribution/licensing must
   accompany any redistribution.

### Fixed setup failures, excluded from scientific results

- [First attempt](../results/tables/bts_study_20261129/) aborted before the
  first optimization because CPLEX rejects `=` in logfile names:
  `ERROR: Unallowed character (=) found in CPLEX log file path/name.`
  Logs now use `r0_basic_balance.log`, etc.
- [Second attempt](../results/tables/bts_study_20261129_v2/) returned
  `unknown` with no incumbent because numeric `1` was not valid CPLEX shell
  presolve input. The log reported
  `New value for presolve indicator ['y' or 'n']: New value could not be interpreted.`
  The runner stopped explicitly. Presolve now uses `"y"`, and a regression
  test exercises the actual CPLEX interface.
- Neither incomplete attempt has a completion manifest. Neither is counted
  as infeasibility, timeout or a performance observation. The completed v3
  evidence contains no such option error.

## Reproduction and evidence fingerprints

Generate data using [REPRODUCIBILITY Section 14](REPRODUCIBILITY.md), then:

```powershell
.\.venv\Scripts\python.exe tests\run_bts_pilot.py `
  --dataset results\tables\bts_benchmark_202509 `
  --solver cplex --time-limit 10 `
  --output-dir results\tables\bts_study_20261129_v3
```

Use a new output-directory name to repeat this command: existing directories
are rejected to protect evidence. The [runner](../tests/run_bts_pilot.py)
verifies the dataset manifest before auditing and solving. It records the
actual solver-returned assignment; it never substitutes the supplied routing
certificate when a solver fails or has no incumbent. Unknown statuses, invalid
bounds, violated model rows and failed corrected replay cause explicit errors.

| Evidence | SHA256 |
|---|---|
| Dataset manifest | `740d225536c112f4863e85648a4b66cdff91ecc2632eaeee71e9b62ac56c3a72` |
| Study manifest | `cd29bc1998092caff94c62dc6470d835d774c20c6ac7534dbeab21ad402700a7` |
| Protocol | `fd017a10b1a16ad16804d43fb7f8d6f058b613b5b819026e960a1fe4127fa12e` |
| Raw runs CSV | `220950d6d22575e2ccb77b9091929f643dd6470c2df88683bdeb9292c7f16ef0` |
| Executed source ZIP | `c881855782e2013f6555dcb0443a7d9a10e2b65620c1dd2292d9e280e28a6f90` |
| Executed runner | `748ba0e0e6ed228a644fbafa638374b93ff61b0c3f9b8f9864f6ddb2f6bcf8e2` |

The [protocol](../results/tables/bts_study_20261129_v3/protocol.json) records
HEAD `31be89b3db00ac44b3815bdc263ab97e14305cae` plus source/input hashes.
The runner was a working-tree addition at execution: the commit alone does
not identify it; use the executed source ZIP and runner hash. The
[study manifest](../results/tables/bts_study_20261129_v3/manifest.json)
hashes every saved result and sidecar and explicitly records
`public_deposit=false`. Results and source data remain local, git-ignored
files; the report is not a substitute for preserving that evidence.

## Validation

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests
.\.venv\Scripts\python.exe -m pytest -q Thesis\code\tests\test_bts_pilot.py
```

- Root: **106 passed**, exit code 0.
- New mirrored pilot tests: **5 passed**, exit code 0; both CPLEX and HiGHS
  solver-integration branches executed, no skips.
- Pylance diagnostics: no findings in either new root Python file.
- All 20 saved solver assignments were replayed again; objectives and input/
  evidence hashes were checked. All three invalid witnesses satisfy every
  row of their separately rebuilt basic models.
- The new runner and tests are synchronized to the Thesis mirror. No
  production optimization code or canonical data file was changed.
- The current [paper PDF](../paper/main.pdf) is rebuilt (49 pages).
  Section 5.8 starts on page 40; the measured routing results are Table 10
  on page 42. Both new data citations resolve, and the rendered methodology
  and table pages were visually checked.

Build note: `latexmk` could not start because this MiKTeX installation lacks
Perl. Direct `pdflatex`, `bibtex`, `pdflatex`, `pdflatex` succeeded in an
isolated build directory with the paper on `TEXINPUTS`/`BIBINPUTS`. Running
from that directory also avoided picking up an older bibliography in the
paper directory. No dependency installation was needed. The final build has
no undefined citations/references. Pre-existing warnings remain: an empty
pages field for `minoux1984column` and a 0.481-point overfull line outside
the new material.

Runtime validation scope: this is a Python/Pyomo CLI, with real local solver
integration and filesystem evidence. Docker, browser E2E, authentication and
database tiers are not applicable. Computational pilot **PASS** (exit code 0)
means the approved experiment completed and preserved even invalid-basic
outcomes; it does not mean the basic model or maintenance validation passed.

**Publication assessment:** the paper now has a stronger, concrete routing
impact demonstration and more accurate scope/limitations. The result alone
does not establish EJOR readiness or close the outstanding maintenance,
independent-data and public-artifact requirements.
