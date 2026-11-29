"""Generate BTS-based, semi-synthetic counterparts of Khaled Tables 5/6/10/11.

This is a data generator, not a pytest test or a solver runner. See
docs/REPRODUCIBILITY.md, "BTS-based reconstruction", for acquisition commands,
assumptions, table counts and the limits of compatibility with existing runners.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import heapq
import json
import logging
import math
import random
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR
from importlib.metadata import version
from pathlib import Path
from typing import Generator, TextIO
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pandas as pd
from tqdm import tqdm

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.benchmark_validation import validate_benchmark_certificate
from src.generate_instances import output_name, stable_seed

LOGGER = logging.getLogger(__name__)
UTC = timezone.utc
BTS_URL = "https://www.transtats.bts.gov/Fields.asp?gnoyr_VQ=FGJ"
AIRPORT_URL = "https://openflights.org/data.php"
ALIASES = {
    "FLIGHTDATE": "date", "FLDATE": "date",
    "REPORTINGAIRLINE": "carrier", "OPUNIQUECARRIER": "carrier",
    "FLIGHTNUMBERREPORTINGAIRLINE": "number", "OPCARRIERFLNUM": "number",
    "ORIGIN": "origin", "DEST": "destination",
    "CRSDEPTIME": "departure", "CRSARRTIME": "arrival",
    "CRSELAPSEDTIME": "elapsed", "CANCELLED": "cancelled", "DIVERTED": "diverted",
}
REQUIRED = set(ALIASES.values())
RESULT_COLUMNS = ("vars", "constraints", "nodes_max", "gap_pct", "cpu_s", "objective")


@dataclass(frozen=True)
class Leg:
    record_id: int
    origin: str
    destination: str
    departure: int
    arrival: int


@dataclass(frozen=True)
class Case:
    table: int
    p: int
    h: int
    density: float
    index: int
    variant: str
    presolve: bool
    dmax: int | None = None
    hours: int | None = None
    landings: int | None = None

    @property
    def name(self) -> str:
        return output_name(self.density, self.p, self.h, self.index)


def table_cases(quick: bool = False, replicates: int = 10) -> list[Case]:
    if replicates < 1:
        raise ValueError("replicates must be positive")
    fleets = (10, 20) if quick else (10, 20, 30, 40)
    horizons = (7, 15) if quick else (7, 15, 21, 30)
    cases = []
    for p in fleets:
        for h in horizons:
            for index in range(replicates):
                for table, density in ((5, 0.95), (6, 1.0)):
                    for presolve in (False, True):
                        cases.append(Case(table, p, h, density, index,
                                          "basic", presolve))
                if h >= 15:
                    for dmax, hours in ((4, 64), (5, 72)):
                        cases.append(Case(10, p, h, 1.0, index,
                                          f"dmax{dmax}_Tmax{hours}", True,
                                          dmax=dmax, hours=hours))
                    cases.append(Case(11, p, h, 1.0, index, "dmax4_nu14", True,
                                      dmax=4, landings=14))
    return cases


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()


def write_json(path: Path, value: object) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
        stream.write("\n")


def field_name(name: object) -> str | None:
    if not isinstance(name, str):
        return None
    return ALIASES.get("".join(char for char in name.upper() if char.isalnum()))


@contextmanager
def csv_source(path: Path) -> Generator[tuple[TextIO, str], None, None]:
    if path.suffix.lower() == ".zip":
        import io

        with ZipFile(path) as archive:
            members = sorted(name for name in archive.namelist()
                             if name.lower().endswith(".csv"))
            if len(members) != 1:
                raise ValueError(f"{path}: expected exactly one CSV member")
            with archive.open(members[0]) as raw:
                with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
                    yield stream, members[0]
    else:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            yield stream, path.name


def load_timezones(path: Path) -> dict[str, ZoneInfo]:
    """Read OpenFlights airports.dat, or a two-column iata,timezone CSV."""
    zones = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        first = next(reader, None)
        if first is None:
            raise ValueError("Airport timezone file is empty")
        custom = [value.lower().strip() for value in first] == ["iata", "timezone"]

        def add(row: list[str]) -> None:
            if len(row) < (2 if custom else 12):
                raise ValueError(f"Malformed airport timezone row: {row}")
            airport, zone = (row[0], row[1]) if custom else (row[4], row[11])
            if airport in ("", r"\N") or zone in ("", r"\N"):
                return
            parsed = ZoneInfo(zone)
            if airport in zones and zones[airport] != parsed:
                raise ValueError(f"Conflicting timezones for {airport}")
            zones[airport] = parsed

        if not custom:
            add(first)
        for row in reader:
            add(row)
    if not zones:
        raise ValueError("No airport timezones loaded")
    return zones


def integer(value: str, label: str) -> int:
    number = float(value)
    if not math.isfinite(number) or not number.is_integer():
        raise ValueError(f"{label} must be a finite integer, got {value!r}")
    return int(number)


def hhmm_minutes(value: str) -> int:
    number = integer(value, "HHMM")
    if number == 2400:
        return 1440
    hour, minute = divmod(number, 100)
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError(f"Invalid HHMM time: {value!r}")
    return hour * 60 + minute


def departure_utc(day: date, hhmm: str, zone: ZoneInfo) -> datetime:
    local = datetime.combine(day, time()) + timedelta(minutes=hhmm_minutes(hhmm))
    candidates = {
        local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        for fold in (0, 1)
        if local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        .astimezone(zone).replace(tzinfo=None) == local
    }
    if len(candidates) != 1:
        raise ValueError(f"Ambiguous or nonexistent local departure: {local} {zone}")
    return candidates.pop()


def read_bts(
    paths: list[Path], zones: dict[str, ZoneInfo], carrier: str,
    start: date, days: int,
) -> tuple[list[Leg], list[dict], dict]:
    """Read scheduled completed-service records; preserve all exclusion counts."""
    if days < 1:
        raise ValueError("days must be positive")
    if len(paths) != 1:
        raise ValueError("Use one complete monthly CSV/ZIP per benchmark generation")
    epoch = datetime.combine(start, time(), tzinfo=UTC)
    end = start + timedelta(days=days)
    audit = Counter()
    observed_dates: set[date] = set()
    identities: set[tuple[str, ...]] = set()
    normalized = []
    legs = []
    source_records = []
    for source_index, path in enumerate(paths):
        digest = sha256(path)
        if any(source["sha256"] == digest for source in source_records):
            raise ValueError(f"Duplicate source file: {path}")
        with csv_source(path) as (stream, member):
            source_records.append({"path": str(path.resolve()), "sha256": digest,
                                   "member": member})
            chunks = pd.read_csv(stream, dtype=str, keep_default_na=False,
                                 usecols=lambda name: field_name(name) is not None,
                                 chunksize=100_000)
            row_offset = 0
            for frame in chunks:
                frame = frame.rename(columns=field_name)
                if set(frame.columns) != REQUIRED or frame.columns.duplicated().any():
                    raise ValueError(
                        f"{path}: missing or ambiguous BTS columns; "
                        f"required logical fields: {sorted(REQUIRED)}; "
                        f"got {list(frame.columns)}"
                    )
                audit["source_rows"] += len(frame)
                frame["_record_id"] = range(row_offset + 1, row_offset + len(frame) + 1)
                selected = frame.loc[frame["carrier"].str.strip() == carrier]
                audit["other_carrier"] += len(frame) - len(selected)
                for row in selected.to_dict(orient="records"):
                    record_id = row["_record_id"]
                    if not isinstance(record_id, int):
                        raise ValueError("Invalid internal CSV record index")
                    csv_row = record_id + 1
                    try:
                        flight_day = date.fromisoformat(str(row["date"]).strip()[:10])
                        if not start <= flight_day < end:
                            audit["outside_local_date_window"] += 1
                            continue
                        observed_dates.add(flight_day)
                        cancelled = integer(str(row["cancelled"]), "Cancelled")
                        diverted = integer(str(row["diverted"]), "Diverted")
                        if cancelled not in (0, 1) or diverted not in (0, 1):
                            raise ValueError("Cancelled and Diverted must be 0 or 1")
                        if cancelled or diverted:
                            audit["cancelled_or_diverted"] += 1
                            continue
                        if any(not str(row[key]).strip() for key in REQUIRED):
                            audit["missing_schedule_field"] += 1
                            continue
                        origin = str(row["origin"]).strip()
                        destination = str(row["destination"]).strip()
                        if origin not in zones or destination not in zones:
                            raise ValueError(f"Missing timezone for {origin}/{destination}")
                        elapsed = integer(str(row["elapsed"]), "CRSElapsedTime")
                        if elapsed <= 0:
                            raise ValueError("CRSElapsedTime must be positive")
                        dep = departure_utc(flight_day, str(row["departure"]), zones[origin])
                        arr = dep + timedelta(minutes=elapsed)
                        local_arr = arr.astimezone(zones[destination])
                        if (local_arr.hour * 60 + local_arr.minute
                                != hhmm_minutes(str(row["arrival"])) % 1440):
                            raise ValueError("CRSArrTime disagrees with timezone/CRSElapsedTime")
                        identity = (flight_day.isoformat(), carrier, str(row["number"]),
                                    origin, destination, str(row["departure"]))
                        if identity in identities:
                            raise ValueError(f"Duplicate scheduled flight: {identity}")
                        identities.add(identity)
                        dep_min = int((dep - epoch).total_seconds() // 60)
                        arr_min = int((arr - epoch).total_seconds() // 60)
                        if not 0 <= dep_min < arr_min < days * 1440:
                            audit["outside_utc_window"] += 1
                            continue
                        # Record IDs are global CSV row ordinals, not aircraft identities.
                        leg = Leg(record_id, origin, destination, dep_min, arr_min)
                        legs.append(leg)
                        normalized.append({
                            "record_id": record_id, "source_index": source_index,
                            "csv_row": csv_row, "flight_date": flight_day.isoformat(),
                            "carrier": carrier, "flight_number": str(row["number"]),
                            "origin": origin, "destination": destination,
                            "departure_utc": dep.isoformat(), "arrival_utc": arr.isoformat(),
                            "scheduled_block_minutes": elapsed,
                        })
                    except (ValueError, KeyError) as exc:
                        raise ValueError(f"{path.name}, CSV row {csv_row}: {exc}") from exc
                row_offset += len(frame)
    missing_days = sorted(
        (start + timedelta(days=offset)).isoformat()
        for offset in range(days)
        if start + timedelta(days=offset) not in observed_dates
    )
    if missing_days:
        raise ValueError(f"No {carrier} source records for dates: {missing_days}")
    if not legs:
        raise ValueError("No usable BTS flights in the requested window")
    audit["retained"] = len(legs)
    for key in ("cancelled_or_diverted", "missing_schedule_field", "outside_utc_window"):
        if audit[key]:
            LOGGER.warning("Excluded %d BTS rows: %s", audit[key], key)
    return sorted(legs, key=lambda leg: (leg.departure, leg.arrival, leg.record_id)), normalized, {
        "sources": source_records, "counts": dict(audit),
    }


def minimum_rotations(legs: list[Leg], min_turn: int = 30) -> list[list[Leg]]:
    """Exact free-start path cover for homogeneous aircraft and no ferrying.

    At each airport, eligible predecessor sets are nested by departure time.
    Matching each departure to the earliest unused eligible arrival maximizes
    cardinality at that airport. Airports partition the bipartite graph, so the
    resulting acyclic matching is a global minimum path cover, in O(F log F).
    """
    if min_turn < 0:
        raise ValueError("min_turn must be nonnegative")
    available: dict[str, list[tuple[int, int]]] = defaultdict(list)
    rotations: list[list[Leg]] = []
    seen = set()
    for leg in sorted(legs, key=lambda item: (item.departure, item.arrival, item.record_id)):
        if leg.record_id in seen or not 0 <= leg.departure < leg.arrival:
            raise ValueError("Flights need unique record IDs and valid positive intervals")
        seen.add(leg.record_id)
        queue = available[leg.origin]
        if queue and queue[0][0] <= leg.departure:
            _, rotation = heapq.heappop(queue)
        else:
            rotation = len(rotations)
            rotations.append([])
        rotations[rotation].append(leg)
        heapq.heappush(available[leg.destination], (leg.arrival + min_turn, rotation))
    return rotations


def build_instance(
    rotations: list[list[Leg]], p: int, h: int, density: float, index: int,
    cluster_id: str, min_turn: int = 30, station_capacity: int = 2,
    check_duration: int = 60,
) -> dict:
    if not 0 < density <= 1 or p < 1 or h < 1 or index < 0:
        raise ValueError("Invalid density, fleet, horizon or replicate")
    if station_capacity < 1 or check_duration < 1:
        raise ValueError("Capacity and check duration must be positive")
    if p > len(rotations):
        raise ValueError(f"Requested {p} aircraft but source minimum fleet is {len(rotations)}")
    active = int((Decimal(str(density)) * p).to_integral_value(rounding=ROUND_FLOOR))
    if active == 0:
        raise ValueError("Floor density produces an empty flight set")
    seed = stable_seed(density, p, h, index)
    rng = random.Random(seed)
    fleet = sorted(rng.sample(range(len(rotations)), p))
    used = sorted(rng.sample(fleet, active))
    selected = sorted(
        (leg for rotation in used for leg in rotations[rotation]),
        key=lambda leg: (leg.departure, leg.arrival, leg.record_id),
    )
    if any(leg.arrival >= h * 1440 for leg in selected):
        raise ValueError("Source rotations extend beyond the requested horizon")
    achieved_minimum = len(minimum_rotations(selected, min_turn))
    if achieved_minimum != active:
        raise ValueError("Source rotations are not a minimum path cover")
    owner = {leg.record_id: fleet.index(rotation)
             for rotation in used for leg in rotations[rotation]}
    flights = [[fid, leg.origin, leg.destination, leg.departure, leg.arrival]
               for fid, leg in enumerate(selected, 1)]
    activity = Counter(leg.origin for leg in selected) + Counter(
        leg.destination for leg in selected)
    airports = sorted(activity)
    mro = sorted(airports, key=lambda airport: (-activity[airport], airport))[
        :max(1, len(airports) // 4)
    ]
    aircraft = list(range(p))
    certificate = {
        "assignment": {str(fid): owner[leg.record_id]
                       for fid, leg in enumerate(selected, 1)},
        "maintenance_events": [],
    }
    instance = {
        "Aircrafts": aircraft,
        "AIRCRAFT_INIT_POS": {str(slot): rotations[rotation][0].origin
                              for slot, rotation in enumerate(fleet)},
        "Flights": flights,
        "Cost_Matrix": [[rng.randint(1000, 9000) for _ in aircraft] for _ in flights],
        "Station_Capacity": {airport: station_capacity if airport in mro else 0
                             for airport in airports},
        "Maintenance_Thresholds": {"A": 64 * 60, "B": 72 * 60, "C": h + 1, "D": h + 1},
        "Maintenance_Durations": {"A": check_duration, "B": check_duration,
                                  "C": 1440, "D": 2880},
        "Initial_Checks": {key: {str(aid): 0 for aid in aircraft}
                           for key in ("A", "B", "C_Days", "D_Days")},
        "Parameters": {
            "Target_Horizon_Days": h, "Min_Turn_Minutes": min_turn,
            "Benchmark_Family": "bts_khaled_style_semi_synthetic",
            "Requested_Density": density, "Achieved_Density": achieved_minimum / p,
            "Minimum_Fleet": achieved_minimum, "Density_Rounding": "floor",
            "Seed": seed, "Replicate": index, "Source_Cluster": cluster_id,
            "Time_Basis": "UTC", "Exposure_Basis": "scheduled_block_minutes",
        },
        "BTS_Record_Ids": [leg.record_id for leg in selected],
        "Routing_Certificate": certificate,
        "Maintenance_Benchmark": {
            "status": "not_validated",
            "costs_station_day_aircraft": {
                station: {str(day): [rng.randint(100, 500) for _ in aircraft]
                          for day in range(1, h + 1)}
                for station in mro
            },
            "cost_units": "synthetic_arbitrary_units",
            "required_runner_support": [
                "apply table-specific hour/calendar/landing limits from the workload CSV",
                "consume station/day/aircraft maintenance costs (not read by src/model.py)",
                "enforce overnight executability and independently replay maintenance",
            ],
        },
    }
    replay = validate_benchmark_certificate(instance, certificate, strict_a_hour_limit=False)
    if replay["status"] != "PASS":
        raise ValueError(f"Routing replay failed: {replay['errors']}")
    return instance


def generate(
    source: Path, airport_timezones: Path, output: Path, start: date,
    carrier: str = "WN", quick: bool = False, replicates: int = 10,
    min_turn: int = 30, station_capacity: int = 2, check_duration: int = 60,
) -> dict:
    cases = table_cases(quick, replicates)
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}; choose a fresh directory")
    if min_turn < 0 or station_capacity < 1 or check_duration < 1:
        raise ValueError("Turn must be nonnegative; capacity and duration must be positive")
    zones = load_timezones(airport_timezones)
    legs, normalized, audit = read_bts(
        [source], zones, carrier, start,
        max(case.h for case in cases),
    )
    used_airports = {leg.origin for leg in legs} | {leg.destination for leg in legs}
    cluster_id = json_hash({
        "source_sha256": audit["sources"][0]["sha256"], "carrier": carrier,
        "start": start.isoformat(),
    })
    pools = {}
    pool_info = {}
    for h in sorted({case.h for case in cases}):
        window = [leg for leg in legs if leg.arrival < h * 1440]
        rotations = minimum_rotations(window, min_turn)
        if len(rotations) < max(case.p for case in cases if case.h == h):
            raise ValueError(f"H={h}: only {len(rotations)} source rotations; need a larger source")
        pools[h] = rotations
        pool_info[str(h)] = {"flights": len(window), "minimum_fleet": len(rotations)}

    output.mkdir(parents=True)
    instances = output / "instances"
    instances.mkdir()
    pd.DataFrame(normalized).to_csv(output / "source_flights.csv", index=False)
    write_json(output / "source_audit.json", audit)
    unique = {case.name: case for case in cases}
    inventory = {}
    seen: dict[tuple[int, int, float], set[str]] = defaultdict(set)
    for name, case in tqdm(sorted(unique.items()), desc="BTS benchmark instances"):
        instance = build_instance(
            pools[case.h], case.p, case.h, case.density, case.index, cluster_id,
            min_turn, station_capacity, check_duration,
        )
        timetable_hash = json_hash(instance["Flights"])
        key = (case.p, case.h, case.density)
        if timetable_hash in seen[key]:
            raise ValueError(
                f"Duplicate timetable in cell {key}; no manifest published. "
                "Use a larger source or fewer replicates; costs do not create a new timetable."
            )
        seen[key].add(timetable_hash)
        path = instances / name
        write_json(path, instance)
        inventory[name] = {
            "path": path.relative_to(output).as_posix(), "sha256": sha256(path),
            "F": len(instance["Flights"]), "timetable_sha256": timetable_hash,
            "minimum_fleet": instance["Parameters"]["Minimum_Fleet"],
            "achieved_density": instance["Parameters"]["Achieved_Density"],
            "routing_replay": "PASS", "maintenance_replay": "NOT_RUN",
        }

    counts = {}
    for table in (5, 6, 10, 11):
        rows = []
        for case in cases:
            if case.table != table:
                continue
            item = inventory[case.name]
            row = {
                "stem": Path(case.name).stem, "P": case.p, "H": case.h, "F": item["F"],
                **dict.fromkeys(RESULT_COLUMNS),
                "table": table, "variant": case.variant, "replicate": case.index,
                "input_path": item["path"], "input_sha256": item["sha256"],
                "timetable_sha256": item["timetable_sha256"], "source_cluster": cluster_id,
                "requested_density": case.density, "achieved_density": item["achieved_density"],
                "minimum_fleet": item["minimum_fleet"], "presolve": case.presolve,
                "cut_generation": False if table in (5, 6) else True,
                "use_maintenance": table in (10, 11),
                "enabled_checks": "A" if table in (10, 11) else "",
                "dmax_days": case.dmax, "Tmax_hours": case.hours,
                "nu_landings": case.landings,
                "cumulative_resource": "landings" if table == 11 else (
                    "scheduled_block_minutes" if table == 10 else ""),
                "routing_replay": "PASS", "maintenance_replay": "NOT_RUN",
                "status": "NOT_RUN",
                "current_runner_supports_all_requirements": table in (5, 6),
                "runner_requirements": (
                    "basic routing; maintenance disabled" if table in (5, 6) else
                    "table overrides; synthetic maintenance costs; overnight replay"
                    + ("; landing-count rows (not implemented in src/model.py)" if table == 11 else "")
                ),
            }
            rows.append(row)
        pd.DataFrame(rows).to_csv(output / f"table{table}_cases.csv", index=False)
        counts[str(table)] = {"planned_runs": len(rows),
                              "distinct_inputs": len({row["input_path"] for row in rows}),
                              "size_cells": len({(row["P"], row["H"]) for row in rows})}
    manifest = {
        "status": "COMPLETE", "kind": "benchmark_inputs_not_solver_results",
        "exact_khaled_reproduction": False,
        "reference": {"doi": "10.1016/j.ejor.2017.06.045", "section": "4.1",
                      "tables": [5, 6, 10, 11]},
        "bts_source_url": BTS_URL, "airport_source_url": AIRPORT_URL,
        "airport_data_license": "OpenFlights: ODbL 1.0 / Database Contents License 1.0",
        "timezone_database": {code: zone.key for code, zone in sorted(zones.items())
                              if code in used_airports},
        "airport_timezones_sha256": sha256(airport_timezones),
        "generator_sha256": sha256(Path(__file__)),
        "environment": {"python": sys.version, "pandas": version("pandas"),
                        "tzdata": version("tzdata") if sys.platform == "win32" else "system zoneinfo"},
        "carrier": carrier, "start_date": start.isoformat(), "clock": "UTC",
        "source_cluster": cluster_id, "source": audit, "pools": pool_info,
        "quick": quick, "replicates_per_cell": replicates, "tables": counts,
        "unique_instance_count": len(inventory), "instances": inventory,
        "assumptions": [
            "Reconstructed BTS timetables, NOT the original Asian airline dataset.",
            "Completed/non-diverted service only; retrospective filtering is recorded.",
            "Scheduled departure and elapsed block time, not realized times or air time.",
            "UTC days; flights crossing a horizon boundary are excluded, not truncated.",
            "Homogeneous interchangeable fleet; inferred free-start positions, no ferrying.",
            "Minimum path cover, then sample P rotations and floor(density*P) active rotations.",
            "Uniform integer assignment costs 1000..9000; no original airline costs.",
            "Top max(1,floor(airports/4)) stations by takeoffs+landings; ties use airport code.",
            f"Synthetic station daily quota {station_capacity}, A duration {check_duration} minutes.",
            "Synthetic station/day/aircraft maintenance costs uniform integers 100..500.",
            "Zero pre-horizon maintenance exposure; other check types disabled in table workloads.",
            "Shared timetables across tables/variants; overlapping samples are not independent source months.",
            "Only routing is certified. Maintenance feasibility and solver results remain unmeasured.",
            "Table 10/11 workload requirements are NOT automatically applied by existing runners.",
            "Published table rows imply 320 basic timetables, despite the article's prose count of 400.",
        ],
        "files": {path.name: sha256(path) for path in sorted(output.iterdir()) if path.is_file()},
    }
    write_json(output / "manifest.json", manifest)
    LOGGER.info("Created %d inputs and %d planned runs in %s",
                len(inventory), len(cases), output)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bts", type=Path, required=True, help="Official BTS monthly CSV or ZIP")
    parser.add_argument("--airport-timezones", type=Path, required=True,
                        help="OpenFlights airports.dat or CSV with iata,timezone header")
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2025, 9, 1))
    parser.add_argument("--carrier", default="WN")
    parser.add_argument("--output-dir", type=Path,
                        default=ROOT / "results" / "tables" / "bts_benchmark_202509")
    size = parser.add_mutually_exclusive_group()
    size.add_argument("--quick", action="store_true", help="P=10,20; H=7,15")
    size.add_argument("--full", action="store_true", help="Full published table grids (default)")
    parser.add_argument("--replicates", type=int, default=10)
    parser.add_argument("--min-turn", type=int, default=30)
    parser.add_argument("--station-capacity", type=int, default=2)
    parser.add_argument("--check-duration", type=int, default=60)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        generate(args.bts, args.airport_timezones, args.output_dir, args.start_date,
                 args.carrier, args.quick, args.replicates, args.min_turn,
                 args.station_capacity, args.check_duration)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")


if __name__ == "__main__":
    main()
