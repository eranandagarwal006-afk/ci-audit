#!/usr/bin/env python3
"""ci-audit: find slow, variable and flaky CI jobs from a timings export.

Input CSV columns: job,duration_s,status   (status: success|failure)
Usage:
    python3 ci_audit.py timings.csv
    python3 ci_audit.py timings.csv --format markdown
    python3 ci_audit.py timings.csv --format json --slow-seconds 900

No network, no credentials, standard library only.
Original code; contains no employer code, data or references.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass


@dataclass
class JobReport:
    job: str
    runs: int
    median_s: float
    p90_s: float
    fail_pct: float
    total_s: float
    verdicts: list[str]


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already-sorted list."""
    if not sorted_values:
        return 0.0
    rank = max(1, -(-int(pct * len(sorted_values)) // 100))  # ceil
    return sorted_values[min(rank, len(sorted_values)) - 1]


def analyse(rows, slow_seconds=600, variable_ratio=1.8, flaky_pct=10.0):
    """rows: iterable of dicts with job/duration_s/status. Returns JobReports
    sorted by median duration, slowest first."""
    durations: dict[str, list[float]] = defaultdict(list)
    failures: dict[str, int] = defaultdict(int)
    for row in rows:
        job = str(row["job"]).strip()
        if not job:
            continue
        duration = float(row["duration_s"])
        if duration < 0:
            raise ValueError(f"negative duration_s for job {job!r}: {duration}")
        durations[job].append(duration)
        if str(row["status"]).strip().lower() != "success":
            failures[job] += 1

    reports = []
    for job, values in durations.items():
        ordered = sorted(values)
        median = statistics.median(ordered)
        p90 = percentile(ordered, 90)
        fail_pct = 100.0 * failures[job] / len(values)
        verdicts = []
        if median > slow_seconds:
            verdicts.append("SLOW: cache / parallelise / split")
        if median > 0 and p90 > variable_ratio * median:
            verdicts.append("VARIABLE: check runner load and cache misses")
        if fail_pct > flaky_pct:
            verdicts.append("FLAKY: quarantine, then root-cause")
        reports.append(JobReport(
            job=job, runs=len(values), median_s=median, p90_s=p90,
            fail_pct=fail_pct, total_s=sum(values),
            verdicts=verdicts or ["ok"],
        ))
    return sorted(reports, key=lambda r: -r.median_s)


def render_text(reports) -> str:
    lines = [f"{'job':<28} {'runs':>5} {'median_s':>9} {'p90_s':>8} {'fail%':>6}  verdict"]
    for r in reports:
        lines.append(
            f"{r.job:<28} {r.runs:>5} {r.median_s:>9.0f} {r.p90_s:>8.0f} "
            f"{r.fail_pct:>5.0f}%  {'; '.join(r.verdicts)}"
        )
    total = sum(r.total_s for r in reports)
    if total:
        top = max(r.total_s for r in reports)
        lines.append(
            f"\nTotal CI time in sample: {total / 3600:.1f} runner-hours. "
            f"Top job share: {100 * top / total:.0f}%"
        )
    return "\n".join(lines)


def render_markdown(reports) -> str:
    lines = ["| Job | Runs | Median (s) | p90 (s) | Fail % | Verdict |",
             "|---|---:|---:|---:|---:|---|"]
    for r in reports:
        lines.append(
            f"| {r.job} | {r.runs} | {r.median_s:.0f} | {r.p90_s:.0f} | "
            f"{r.fail_pct:.0f}% | {'; '.join(r.verdicts)} |"
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv_file", nargs="?", default="sample-timings.csv",
                        help="CSV with job,duration_s,status columns")
    parser.add_argument("--format", choices=["text", "markdown", "json"],
                        default="text")
    parser.add_argument("--slow-seconds", type=float, default=600,
                        help="median above this is SLOW (default 600)")
    parser.add_argument("--variable-ratio", type=float, default=1.8,
                        help="p90/median above this is VARIABLE (default 1.8)")
    parser.add_argument("--flaky-pct", type=float, default=10.0,
                        help="failure %% above this is FLAKY (default 10)")
    args = parser.parse_args(argv)

    try:
        with open(args.csv_file, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames or []
            rows = list(reader)
    except OSError as exc:
        print(f"error: cannot read {args.csv_file}: {exc}", file=sys.stderr)
        return 2
    if not {"job", "duration_s", "status"} <= set(fieldnames):
        print("error: CSV must have job,duration_s,status columns",
              file=sys.stderr)
        return 2
    if not rows:
        print("error: CSV has the right columns but no data rows",
              file=sys.stderr)
        return 2
    try:
        reports = analyse(rows, args.slow_seconds, args.variable_ratio,
                          args.flaky_pct)
    except (TypeError, ValueError) as exc:
        print(f"error: bad row data: {exc}", file=sys.stderr)
        return 2
    if not reports:
        print("No job rows found.")
        return 1

    if args.format == "json":
        print(json.dumps([asdict(r) for r in reports], indent=2))
    elif args.format == "markdown":
        print(render_markdown(reports))
    else:
        print(render_text(reports))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
