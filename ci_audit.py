#!/usr/bin/env python3
"""ci-audit: find slow, variable and flaky CI jobs from a timings export.

Input CSV columns: job,duration_s,status[,commit_sha]
(status: success|failure|cancelled|canceled|skipped; cancelled/skipped
are excluded from duration and failure stats; median/p90 use successful
runs only, so an early failure cannot hide a slow job. See README.
Optional commit_sha -- aliases commit, sha -- separates true flakes,
same commit both passing and failing, from failures on distinct
commits, which are usually real regressions. See README.)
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
import math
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
    excluded_runs: int = 0  # cancelled/skipped: no verdict, not a failure
    successful_runs: int = 0  # runs behind median_s/p90_s
    cost: float | None = None  # set when a runner cost rate is supplied
    # Set only when completed rows carry a commit_sha (else None, so
    # old CSVs/JSON consumers see no invented commit data):
    commits: int | None = None  # distinct commits among completed runs
    flaky_commits: int | None = None  # commits with both pass and fail


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already-sorted list."""
    if not sorted_values:
        return 0.0
    rank = max(1, -(-int(pct * len(sorted_values)) // 100))  # ceil
    return sorted_values[min(rank, len(sorted_values)) - 1]


def analyse(rows, slow_seconds=600, variable_ratio=1.8, flaky_pct=10.0,
            cost_per_hour=None):
    """rows: iterable of dicts with job/duration_s/status. Returns JobReports
    sorted by median duration, slowest first."""
    if cost_per_hour is not None and (
            not math.isfinite(cost_per_hour) or cost_per_hour < 0):
        raise ValueError("cost_per_hour must be a finite number >= 0")
    durations: dict[str, list[float]] = defaultdict(list)  # completed
    success_durations: dict[str, list[float]] = defaultdict(list)
    failures: dict[str, int] = defaultdict(int)
    excluded: dict[str, int] = defaultdict(int)
    excluded_s: dict[str, float] = defaultdict(float)
    # job -> commit -> set of completed statuses seen for that commit
    commit_status: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set))
    commit_rows: dict[str, int] = defaultdict(int)  # completed, with commit
    for row in rows:
        job = str(row["job"]).strip()
        if not job:
            continue
        duration = float(row["duration_s"])
        if not math.isfinite(duration) or duration < 0:
            raise ValueError(
                f"duration_s for job {job!r} must be finite and >= 0: {duration}")
        status = str(row["status"]).strip().lower()
        if status in ("cancelled", "canceled", "skipped"):
            # No verdict on the code: a superseded/cancelled run is not a
            # failure and its partial duration would skew median/p90.
            # Its runner time still counts toward total/cost below.
            excluded[job] += 1
            excluded_s[job] += duration
            continue
        if status not in ("success", "failure"):
            raise ValueError(
                f"unknown status {status!r} for job {job!r}; expected "
                "success, failure, cancelled, canceled or skipped "
                "(map timed_out etc. to failure in your export)")
        durations[job].append(duration)
        if status == "failure":
            failures[job] += 1
        else:
            # A job that dies in 20s has not shown its normal duration;
            # letting failures into median/p90 can hide a 15-minute job.
            success_durations[job].append(duration)
        commit = ""
        for key in ("commit_sha", "commit", "sha"):
            if row.get(key):
                commit = str(row[key]).strip().lower()
                break
        if commit:
            commit_status[job][commit].add(status)
            commit_rows[job] += 1

    reports = []
    for job, values in durations.items():
        ordered = sorted(success_durations[job])
        # No successful run yet: 0 means "no normal duration observed",
        # not a fast job; fail_pct/verdicts carry the real signal.
        median = statistics.median(ordered) if ordered else 0.0
        p90 = percentile(ordered, 90)
        fail_pct = 100.0 * failures[job] / len(values)
        verdicts = []
        if median > slow_seconds:
            verdicts.append("SLOW: cache / parallelise / split")
        if median > 0 and p90 > variable_ratio * median:
            verdicts.append("VARIABLE: check runner load and cache misses")
        commits = commit_status.get(job) or None
        flaky_commits = (
            sum(1 for seen in commits.values() if len(seen) > 1)
            if commits else None)
        if commits:
            # Commit data present: only a commit that both passed and
            # failed proves nondeterminism. Failures spread over
            # distinct commits are usually real regressions -- calling
            # them flaky would send you quarantining a working alarm.
            if flaky_commits:
                verdicts.append(
                    f"FLAKY: same commit passed and failed "
                    f"({flaky_commits} of {len(commits)} commits); "
                    "quarantine, then root-cause")
            elif fail_pct > flaky_pct:
                if commit_rows[job] == len(values):
                    verdicts.append(
                        "FAILING: failures on distinct commits, no "
                        "same-commit pass/fail -- likely real "
                        "regressions, not flakes")
                else:  # partial coverage cannot prove "distinct"
                    verdicts.append(
                        f"FAILING: no same-commit pass/fail in commit "
                        f"data ({commit_rows[job]} of {len(values)} runs "
                        "carry commit_sha) -- check regressions before "
                        "quarantining")
        elif fail_pct > flaky_pct:
            verdicts.append("FLAKY: quarantine, then root-cause")
        reports.append(JobReport(
            job=job, runs=len(values), median_s=median, p90_s=p90,
            fail_pct=fail_pct, total_s=sum(values) + excluded_s[job],
            verdicts=verdicts or ["ok"], excluded_runs=excluded[job],
            successful_runs=len(ordered),
            cost=((sum(values) + excluded_s[job]) / 3600 * cost_per_hour
                  if cost_per_hour is not None else None),
            commits=len(commits) if commits else None,
            flaky_commits=flaky_commits,
        ))
    return sorted(reports, key=lambda r: -r.median_s)


def render_text(reports) -> str:
    show_cost = any(r.cost is not None for r in reports)
    show_excl = any(r.excluded_runs for r in reports)
    show_commits = any(r.commits is not None for r in reports)
    header = (f"{'job':<28} {'runs':>5} {'median_s':>9} {'p90_s':>8} "
              f"{'fail%':>6}")
    if show_commits:
        header += f" {'commits':>7} {'flaky_c':>7}"
    if show_excl:
        header += f" {'excl':>5}"
    if show_cost:
        header += f" {'cost':>9}"
    lines = [header + "  verdict"]
    for r in reports:
        line = (f"{r.job:<28} {r.runs:>5} {r.median_s:>9.0f} "
                f"{r.p90_s:>8.0f} {r.fail_pct:>5.0f}%")
        if show_commits:
            line += (f" {r.commits if r.commits is not None else '-':>7} "
                     f"{r.flaky_commits if r.flaky_commits is not None else '-':>7}")
        if show_excl:
            line += f" {r.excluded_runs:>5}"
        if show_cost:
            line += f" {r.cost:>9.2f}"
        lines.append(line + f"  {'; '.join(r.verdicts)}")
    total = sum(r.total_s for r in reports)
    if total:
        top = max(r.total_s for r in reports)
        lines.append(
            f"\nTotal CI time in sample: {total / 3600:.1f} runner-hours. "
            f"Top job share: {100 * top / total:.0f}%"
        )
        if show_cost:
            lines.append(
                f"Total runner cost in sample: "
                f"{sum(r.cost for r in reports):.2f} "
                f"(currency units of your --cost-per-hour rate)")
    return "\n".join(lines)


def render_markdown(reports) -> str:
    show_cost = any(r.cost is not None for r in reports)
    show_excl = any(r.excluded_runs for r in reports)
    show_commits = any(r.commits is not None for r in reports)
    cols = ["Job", "Runs", "Median (s)", "p90 (s)", "Fail %"]
    if show_commits:
        cols += ["Commits", "Flaky commits"]
    if show_excl:
        cols.append("Excluded")
    if show_cost:
        cols.append("Cost")
    cols.append("Verdict")
    lines = ["| " + " | ".join(cols) + " |",
             "|" + "---|" * len(cols)]
    for r in reports:
        # Job names come from CI systems and may contain | or newlines;
        # either would silently corrupt the Markdown table structure.
        safe_job = r.job.replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        cells = [safe_job, str(r.runs), f"{r.median_s:.0f}", f"{r.p90_s:.0f}",
                 f"{r.fail_pct:.0f}%"]
        if show_commits:
            cells.append(str(r.commits) if r.commits is not None else "-")
            cells.append(str(r.flaky_commits)
                         if r.flaky_commits is not None else "-")
        if show_excl:
            cells.append(str(r.excluded_runs))
        if show_cost:
            cells.append(f"{r.cost:.2f}")
        cells.append("; ".join(r.verdicts))
        lines.append("| " + " | ".join(cells) + " |")
    
    return "\n".join(lines)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Subcommands keep one entry point for the whole toolkit while the
    # original `ci_audit.py timings.csv` form stays untouched.
    if argv and argv[0] == "verify":
        import ci_verify
        return ci_verify.main(argv[1:])
    if argv and argv[0] == "embedded":
        import embedded_audit
        return embedded_audit.main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv_file", nargs="?", default="sample-timings.csv",
                        help="CSV with job,duration_s,status columns "
                             "(optional commit_sha column)")
    parser.add_argument("--format", choices=["text", "markdown", "json"],
                        default="text")
    parser.add_argument("--slow-seconds", type=float, default=600,
                        help="median above this is SLOW (default 600)")
    parser.add_argument("--variable-ratio", type=float, default=1.8,
                        help="p90/median above this is VARIABLE (default 1.8)")
    parser.add_argument("--flaky-pct", type=float, default=10.0,
                        help="failure %% above this is FLAKY (default 10)")
    parser.add_argument("--cost-per-hour", type=float, default=None,
                        help="runner cost per hour in your currency; "
                             "adds a cost column (total_s/3600 x rate)")
    args = parser.parse_args(argv)

    try:
        # utf-8-sig: Excel/Windows exports often carry a BOM, which would
        # otherwise rename the first column to "\ufeffjob" and fail.
        with open(args.csv_file, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            fieldnames = [name.strip() for name in (reader.fieldnames or [])]
            rows = [{key.strip(): value for key, value in row.items()
                     if key is not None} for row in reader]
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
                          args.flaky_pct, cost_per_hour=args.cost_per_hour)
    except (TypeError, ValueError) as exc:
        print(f"error: bad row data: {exc}", file=sys.stderr)
        return 2
    if not reports:
        print("No completed (success/failure) job rows found.")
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
