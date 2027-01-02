#!/usr/bin/env python3
"""ci-audit verify: did a CI change actually save time? Prove it.

Compares two timings CSVs (same format as ci_audit.py:
job,duration_s,status[,commit_sha]) from *any* CI system -- GitHub
Actions, GitLab, Jenkins, a shell script on a build server -- and
answers, per job and overall: PROVEN_SAVING, LIKELY_SAVING, NO_SAVING,
REGRESSION or INCONCLUSIVE.

Honesty rules (the whole point of this tool):
- Median/p90 use successful runs only; cancelled/skipped are excluded
  from durations and failure % (their runner time still counts in
  totals), exactly as ci_audit.py. Unknown statuses are rejected.
- A saving is PROVEN only with enough successful runs on both sides
  (--min-runs, default 5), a median saving of at least
  --min-saving-pct (default 10%), an effect at least ~2 standard
  errors of the median difference (noise estimated from the IQR), and
  no material rise in failure %. One fast run proves nothing.
- Faster-but-failing-more is never PROVEN: a failure-% rise beyond
  --max-fail-increase-pp (default 5 points) downgrades the verdict.
- "Sum of job medians" is NOT pipeline wall-clock time when jobs run
  in parallel; it is labelled as such everywhere. Runner-seconds and
  wall-clock are different currencies and are never mixed.
- Jobs present on only one side are listed as unmatched and excluded
  from the overall comparison -- a deleted job is not a "saving"
  this tool will claim, and a new job is not a regression it invents.
- What this cannot control: cache warm/cold state, commit mix, runner
  load, time of day. The report says so. Matched, repeated runs are
  the user's part of the experiment; refusing to over-claim is ours.

Usage:
    python3 ci_verify.py before.csv after.csv
    python3 ci_verify.py before.csv after.csv --format markdown
    python3 ci_verify.py before.csv after.csv --fail-if-not-proven
    python3 ci_audit.py verify before.csv after.csv   # same thing

Exit codes: 0 = analysis done (or PROVEN, with --fail-if-not-proven);
1 = --fail-if-not-proven and overall verdict is not PROVEN_SAVING;
2 = input error. No network, no credentials, standard library only.
Original code; contains no employer code, data or references.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field as dc_field, field

from ci_audit import percentile

EXCLUDED = ("cancelled", "canceled", "skipped")


@dataclass
class JobSummary:
    job: str
    runs: int = 0               # completed (success+failure)
    successful_runs: int = 0
    excluded_runs: int = 0      # cancelled/skipped
    median_s: float = 0.0       # successful runs only; 0 = none observed
    p90_s: float = 0.0
    fail_pct: float = 0.0
    total_s: float = 0.0        # all runner time incl. excluded
    iqr_s: float = 0.0          # spread of successful durations
    failures: int = 0
    success_durations: list = dc_field(default_factory=list, repr=False)


@dataclass
class JobComparison:
    job: str
    before: JobSummary
    after: JobSummary
    median_saving_s: float = 0.0
    median_saving_pct: float | None = None   # None if before median is 0
    p90_saving_s: float = 0.0
    fail_pct_delta_pp: float = 0.0
    runner_s_per_run_before: float | None = None
    runner_s_per_run_after: float | None = None
    effect_se: float | None = None  # saving / SE of median difference
    verdict: str = "INCONCLUSIVE"
    reasons: list[str] = field(default_factory=list)


def summarise(rows) -> dict[str, JobSummary]:
    """rows: dicts job/duration_s/status. Same status rules as ci_audit."""
    success: dict[str, list[float]] = defaultdict(list)
    out: dict[str, JobSummary] = {}

    def summary(job: str) -> JobSummary:
        return out.setdefault(job, JobSummary(job=job))

    for row in rows:
        if row.get("job") is None or row.get("duration_s") is None \
                or row.get("status") is None:
            raise ValueError(f"incomplete row (missing column value): {row!r}")
        job = str(row["job"]).strip()
        if not job:
            continue
        duration = float(row["duration_s"])
        if not math.isfinite(duration) or duration < 0:
            raise ValueError(
                f"duration_s for job {job!r} must be finite and >= 0: {duration}")
        status = str(row["status"]).strip().lower()
        s = summary(job)
        s.total_s += duration
        if status in EXCLUDED:
            s.excluded_runs += 1
            continue
        if status not in ("success", "failure"):
            raise ValueError(
                f"unknown status {status!r} for job {job!r}; expected "
                "success, failure, cancelled, canceled or skipped "
                "(map timed_out etc. to failure in your export)")
        s.runs += 1
        if status == "success":
            s.successful_runs += 1
            success[job].append(duration)
    for job, s in out.items():
        ordered = sorted(success[job])
        if ordered:
            s.median_s = statistics.median(ordered)
            s.p90_s = percentile(ordered, 90)
            if len(ordered) >= 4:
                q1, _, q3 = statistics.quantiles(ordered, n=4,
                                                 method="inclusive")
                s.iqr_s = q3 - q1
        s.failures = s.runs - s.successful_runs
        s.success_durations = ordered
        s.fail_pct = 100.0 * s.failures / s.runs if s.runs else 0.0
    return out


def _median_se(summary: JobSummary) -> float:
    """Approx standard error of the median from the IQR (large-n path)."""
    if summary.successful_runs < 1 or summary.iqr_s <= 0:
        return 0.0
    sigma = summary.iqr_s / 1.349
    return 1.253 * sigma / math.sqrt(summary.successful_runs)


def _bootstrap_effect(pairs, saving: float):
    """Effect = saving / SE, SE from a deterministic bootstrap of the
    median difference (pairs: list of (before_vals, after_vals); the
    statistic is the sum of per-job medians). IQR-based SE collapses
    to zero on quantised durations with wild tails and would call
    anything PROVEN; resampling the actual durations does not.
    Returns None when SE cannot be estimated, inf only when every
    duration is literally constant on both sides."""
    if not pairs or any(not b or not a for b, a in pairs):
        return None
    if all(len(set(b)) == 1 and len(set(a)) == 1 for b, a in pairs):
        return math.inf if saving > 0 else -math.inf if saving < 0 else 0.0
    if max(len(b) for b, _ in pairs) > 200:
        return None  # caller falls back to IQR approximation
    rng = random.Random(20270102)
    diffs = []
    for _ in range(1000):
        total = 0.0
        for before_vals, after_vals in pairs:
            total += (statistics.median(rng.choices(before_vals,
                                                    k=len(before_vals)))
                      - statistics.median(rng.choices(after_vals,
                                                      k=len(after_vals))))
        diffs.append(total)
    se = statistics.pstdev(diffs)
    return saving / se if se > 0 else None


def compare_job(before: JobSummary, after: JobSummary, min_runs=5,
                min_saving_pct=10.0, max_fail_increase_pp=5.0
                ) -> JobComparison:
    c = JobComparison(job=before.job, before=before, after=after)
    c.median_saving_s = before.median_s - after.median_s
    c.p90_saving_s = before.p90_s - after.p90_s
    c.fail_pct_delta_pp = after.fail_pct - before.fail_pct
    if before.median_s > 0:
        c.median_saving_pct = 100.0 * c.median_saving_s / before.median_s
    for attr, s in (("runner_s_per_run_before", before),
                    ("runner_s_per_run_after", after)):
        # Runner-seconds per completed run: comparable across unequal
        # sample sizes, unlike raw totals. Still not wall-clock.
        setattr(c, attr, s.total_s / s.runs if s.runs else None)
    c.effect_se = _bootstrap_effect(
        [(before.success_durations, after.success_durations)],
        c.median_saving_s)
    if c.effect_se is None:
        se = math.hypot(_median_se(before), _median_se(after))
        c.effect_se = c.median_saving_s / se if se > 0 else None

    reasons = c.reasons
    # Hard floor: whatever --min-runs says, <3 successful runs a side
    # cannot support any saving claim, even LIKELY.
    min_runs = max(min_runs, 3)
    if before.successful_runs < min_runs or after.successful_runs < min_runs:
        c.verdict = "INCONCLUSIVE"
        reasons.append(
            f"only {before.successful_runs} successful runs before and "
            f"{after.successful_runs} after (need {min_runs} each); "
            "collect more runs before claiming a saving")
        return c
    if before.median_s <= 0:
        c.verdict = "INCONCLUSIVE"
        reasons.append("no successful before-duration observed; "
                       "a percentage saving cannot be computed")
        return c

    if after.median_s <= 0:
        c.verdict = "INCONCLUSIVE"
        reasons.append("after median is 0s -- that is an export/data "
                       "error until proven otherwise, not a 100% saving")
        return c
    pct = c.median_saving_pct or 0.0
    # Cancelled/skipped asymmetry is survivorship bias: cancelling
    # slow runs manufactures a saving success-only medians cannot see.
    def excluded_share(s):
        total = s.runs + s.excluded_runs
        return 100.0 * s.excluded_runs / total if total else 0.0
    excluded_delta = excluded_share(after) - excluded_share(before)
    # Require a material count too: one cancellation in 8 runs is
    # 11 points of pure small-sample noise.
    excluded_worse = (excluded_delta > max_fail_increase_pp
                      and after.excluded_runs - before.excluded_runs >= 3)
    if excluded_worse:
        reasons.append(
            f"cancelled/skipped share rose {excluded_delta:.1f} points "
            f"({before.excluded_runs} -> {after.excluded_runs} excluded "
            "runs); cancelling slow runs can manufacture a saving")
    fail_worse = (c.fail_pct_delta_pp > max_fail_increase_pp
                  or excluded_worse)
    if fail_worse:
        reasons.append(
            f"failure rate rose {c.fail_pct_delta_pp:.1f} points "
            f"({before.fail_pct:.0f}% -> {after.fail_pct:.0f}%); "
            "faster but failing more is not a proven saving")
    strong = c.effect_se is not None and abs(c.effect_se) >= 2.0
    if pct <= -min_saving_pct and strong:
        c.verdict = "REGRESSION"
        reasons.append(f"median rose {-pct:.1f}% "
                       f"({before.median_s:.0f}s -> {after.median_s:.0f}s), "
                       "well beyond run-to-run noise")
    elif pct >= min_saving_pct and strong and not fail_worse:
        c.verdict = "PROVEN_SAVING"
        reasons.append(
            f"median fell {pct:.1f}% ({before.median_s:.0f}s -> "
            f"{after.median_s:.0f}s) over {before.successful_runs}/"
            f"{after.successful_runs} successful runs, beyond noise, "
            "with no material failure-rate rise")
    elif pct > 0 and not fail_worse and (
            pct >= min_saving_pct / 2
            or (c.effect_se is not None and c.effect_se >= 1.0)):
        c.verdict = "LIKELY_SAVING"
        reasons.append(
            f"median fell {pct:.1f}% but the evidence is not yet "
            f"conclusive (need >={min_saving_pct:.0f}% and ~2 SE; "
            f"effect is {c.effect_se if c.effect_se is None else round(c.effect_se, 2)} SE) "
            "-- more runs, or a bigger effect, would settle it")
    elif abs(pct) < min_saving_pct / 2 and not fail_worse:
        c.verdict = "NO_SAVING"
        reasons.append(f"median moved only {pct:+.1f}%; within the "
                       "no-effect band")
    else:
        c.verdict = "INCONCLUSIVE"
        reasons.append(
            f"median moved {pct:+.1f}% but run-to-run noise is too "
            "large to call it; collect more runs or reduce variance "
            "(cache state, runner load) first")
    return c


def compare(before_rows, after_rows, min_runs=5, min_saving_pct=10.0,
            max_fail_increase_pp=5.0, cost_per_hour=None) -> dict:
    if min_runs < 1:
        raise ValueError("min_runs must be >= 1")
    if not math.isfinite(min_saving_pct) or min_saving_pct < 0:
        raise ValueError("min_saving_pct must be finite and >= 0")
    if not math.isfinite(max_fail_increase_pp) or max_fail_increase_pp < 0:
        raise ValueError("max_fail_increase_pp must be finite and >= 0")
    if cost_per_hour is not None and (
            not math.isfinite(cost_per_hour) or cost_per_hour < 0):
        raise ValueError("cost_per_hour must be a finite number >= 0")
    before = summarise(before_rows)
    after = summarise(after_rows)
    matched = sorted(set(before) & set(after))
    comparisons = [compare_job(before[j], after[j], min_runs,
                               min_saving_pct, max_fail_increase_pp)
                   for j in matched]
    comparisons.sort(key=lambda c: -abs(c.median_saving_s))

    sum_before = sum(before[j].median_s for j in matched)
    sum_after = sum(after[j].median_s for j in matched)
    overall_pct = (100.0 * (sum_before - sum_after) / sum_before
                   if sum_before > 0 else None)
    # Overall verdict judges the aggregate (sum of job medians) on its
    # own evidence, with guards: a material per-job regression or a
    # failure-rate rise downgrades a proven aggregate to LIKELY
    # (mixed result, read the table), and jobs with too few runs must
    # not dominate the sum. A tiny noisy job neither proves nor
    # vetoes the whole pipeline.
    verdicts = [c.verdict for c in comparisons]
    agg_effect = _bootstrap_effect(
        [(before[j].success_durations, after[j].success_durations)
         for j in matched], sum_before - sum_after)
    if agg_effect is None:
        agg_se = math.hypot(*[_median_se(s) for j in matched
                              for s in (before[j], after[j])]) \
            if matched else 0.0
        agg_effect = ((sum_before - sum_after) / agg_se
                      if agg_se > 0 else None)
    # Thin jobs are judged by how much of the *saving* they supply,
    # not their share of the before-sum: a small thin job collapsing
    # to zero must not manufacture an overall proof.
    total_saving = sum_before - sum_after
    thin_saving = sum(before[j].median_s - after[j].median_s
                      for j in matched
                      if before[j].successful_runs < max(min_runs, 3)
                      or after[j].successful_runs < max(min_runs, 3))
    thin_share = (thin_saving / total_saving
                  if total_saving > 0 else 0.0)
    def share(c):
        return c.before.median_s / sum_before if sum_before > 0 else 0.0
    # Material guards are share-weighted: a tiny job neither proves
    # nor vetoes; a material job regressing/failing downgrades.
    fail_worse = any(
        share(c) >= 0.05 and (c.fail_pct_delta_pp > max_fail_increase_pp
                              or "cancelled/skipped share rose"
                              in " ".join(c.reasons))
        for c in comparisons)
    material_regression = any(
        share(c) >= 0.05 and c.median_saving_pct is not None
        and c.median_saving_pct <= -min_saving_pct
        for c in comparisons)
    overall_reasons: list[str] = []
    if not comparisons or sum_before <= 0:
        overall = "INCONCLUSIVE"
        overall_reasons.append("no matched jobs with a before median")
    elif thin_share > 0.1:
        overall = "INCONCLUSIVE"
        overall_reasons.append(
            f"jobs with too few successful runs supply "
            f"{100 * thin_share:.0f}% of the claimed saving; "
            "collect more runs")
    elif overall_pct <= -min_saving_pct and agg_effect is not None \
            and agg_effect <= -2.0:
        overall = "REGRESSION"
        overall_reasons.append("aggregate median-sum rose beyond noise")
    elif overall_pct >= min_saving_pct and agg_effect is not None \
            and agg_effect >= 2.0:
        if "REGRESSION" in verdicts or material_regression or fail_worse:
            overall = "LIKELY_SAVING"
            overall_reasons.append(
                "aggregate saving is proven, but a job regressed or "
                "failures rose -- mixed result, read the per-job table")
        else:
            overall = "PROVEN_SAVING"
            overall_reasons.append(
                "aggregate median-sum fell beyond run-to-run noise "
                "with no material regression or failure-rate rise")
    elif overall_pct > 0 and not fail_worse and (
            overall_pct >= min_saving_pct / 2
            or (agg_effect is not None and agg_effect >= 1.0)):
        overall = "LIKELY_SAVING"
        overall_reasons.append("aggregate moved the right way but is "
                               "not yet conclusive")
    elif abs(overall_pct) < min_saving_pct / 2 and not fail_worse:
        overall = "NO_SAVING"
        overall_reasons.append("aggregate within the no-effect band")
    else:
        overall = "INCONCLUSIVE"
        overall_reasons.append("aggregate movement is within noise")

    result = {
        "overall_verdict": overall,
        "overall_reasons": overall_reasons,
        "aggregate_effect_se": agg_effect,
        "matched_jobs": matched,
        "only_before": sorted(set(before) - set(after)),
        "only_after": sorted(set(after) - set(before)),
        # Labelled for what it is: parallel jobs make this larger than
        # wall-clock; serial jobs make it an estimate of it.
        "sum_of_job_medians_before_s": sum_before,
        "sum_of_job_medians_after_s": sum_after,
        "sum_of_job_medians_saving_pct": overall_pct,
        "jobs": comparisons,
        "caveats": [
            "Sum of job medians is not pipeline wall-clock time when "
            "jobs run in parallel.",
            "Cache warm/cold state, commit mix and runner load are not "
            "controlled by this tool; keep them matched across the "
            "before/after windows.",
            "Unmatched jobs are excluded from the overall verdict.",
            "PROVEN means the stated gates passed (>=10% median "
            "saving, ~2 bootstrap SE, enough runs, no material "
            "failure/cancellation rise) -- a strong signal, not a "
            "guarantee; jobs sharing runners/cache are not fully "
            "independent samples.",
        ],
    }
    if cost_per_hour is not None:
        # Cost of the median-sum change per pipeline run, at the
        # caller's runner rate. An estimate, labelled as one.
        result["estimated_cost_saving_per_run"] = (
            (sum_before - sum_after) / 3600.0 * cost_per_hour)
        result["cost_per_hour"] = cost_per_hour
    return result


def _fmt_pct(value) -> str:
    return "n/a" if value is None else f"{value:+.1f}%"


def render_text(result: dict) -> str:
    lines = [f"Overall: {result['overall_verdict']}  "
             f"(sum of job medians "
             f"{result['sum_of_job_medians_before_s']:.0f}s -> "
             f"{result['sum_of_job_medians_after_s']:.0f}s, "
             f"{_fmt_pct(result['sum_of_job_medians_saving_pct'])}; "
             "not wall-clock if jobs run in parallel)"]
    lines += [f"  - {r}" for r in result.get("overall_reasons", [])]
    if "estimated_cost_saving_per_run" in result:
        lines.append(
            f"Estimated runner-cost saving per run: "
            f"{result['estimated_cost_saving_per_run']:.2f} "
            f"(at {result['cost_per_hour']:g}/hour; estimate from "
            "job medians, not a bill)")
    for c in result["jobs"]:
        lines.append(
            f"\n{c.job}: {c.verdict}  median "
            f"{c.before.median_s:.0f}s -> {c.after.median_s:.0f}s "
            f"(saving {_fmt_pct(c.median_saving_pct)}), p90 "
            f"{c.before.p90_s:.0f}s -> {c.after.p90_s:.0f}s, fail "
            f"{c.before.fail_pct:.0f}% ({c.before.failures}/"
            f"{c.before.runs}) -> {c.after.fail_pct:.0f}% "
            f"({c.after.failures}/{c.after.runs}), excluded "
            f"{c.before.excluded_runs} -> {c.after.excluded_runs}, "
            f"successful runs {c.before.successful_runs}/"
            f"{c.after.successful_runs}")
        lines += [f"  - {r}" for r in c.reasons]
    if result["only_before"]:
        lines.append("\nOnly in before (excluded): "
                     + ", ".join(result["only_before"]))
    if result["only_after"]:
        lines.append("Only in after (excluded): "
                     + ", ".join(result["only_after"]))
    lines.append("\nCaveats:")
    lines += [f"  - {c}" for c in result["caveats"]]
    return "\n".join(lines)


def render_markdown(result: dict) -> str:
    lines = [f"**Overall: {result['overall_verdict']}** — sum of job "
             f"medians {result['sum_of_job_medians_before_s']:.0f}s → "
             f"{result['sum_of_job_medians_after_s']:.0f}s "
             f"({_fmt_pct(result['sum_of_job_medians_saving_pct'])}; "
             "not wall-clock if jobs run in parallel)", "",
             "| Job | Verdict | Median before (s) | Median after (s) | "
             "Saving | p90 before → after (s) | Fail % before → after | "
             "Successful runs |",
             "|---|---|---:|---:|---:|---|---|---|"]
    for c in result["jobs"]:
        job = c.job.replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        lines.append(
            f"| {job} | {c.verdict} | {c.before.median_s:.0f} | "
            f"{c.after.median_s:.0f} | {_fmt_pct(c.median_saving_pct)} | "
            f"{c.before.p90_s:.0f} → {c.after.p90_s:.0f} | "
            f"{c.before.fail_pct:.0f}% → {c.after.fail_pct:.0f}% | "
            f"{c.before.successful_runs}/{c.after.successful_runs} |")
    lines += [f"- Overall: {r}"
              for r in result.get("overall_reasons", [])]
    if "estimated_cost_saving_per_run" in result:
        lines.append(
            f"- Estimated runner-cost saving per run: "
            f"{result['estimated_cost_saving_per_run']:.2f} "
            f"(at {result['cost_per_hour']:g}/hour; estimate from "
            "job medians, not a bill)")
    for c in result["jobs"]:
        lines += [f"- **{c.job}**: {r}" for r in c.reasons]
    if result["only_before"]:
        lines.append("- Only in before (excluded): "
                     + ", ".join(result["only_before"]))
    if result["only_after"]:
        lines.append("- Only in after (excluded): "
                     + ", ".join(result["only_after"]))
    lines += ["", "Caveats:"] + [f"- {c}" for c in result["caveats"]]
    return "\n".join(lines)


def _read_csv(path: str):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = [n.strip() for n in (reader.fieldnames or [])]
        rows = [{k.strip(): v for k, v in row.items() if k is not None}
                for row in reader]
    if not {"job", "duration_s", "status"} <= set(fieldnames):
        raise ValueError(f"{path}: CSV must have job,duration_s,status columns")
    if not rows:
        raise ValueError(f"{path}: CSV has the right columns but no data rows")
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a CI change saved time: before vs after CSVs")
    parser.add_argument("before_csv")
    parser.add_argument("after_csv")
    parser.add_argument("--format", choices=["text", "markdown", "json"],
                        default="text")
    parser.add_argument("--min-runs", type=int, default=5,
                        help="successful runs needed each side (default 5)")
    parser.add_argument("--min-saving-pct", type=float, default=10.0,
                        help="median saving %% for PROVEN (default 10)")
    parser.add_argument("--max-fail-increase-pp", type=float, default=5.0,
                        help="failure-rate rise (points) that blocks "
                             "PROVEN (default 5)")
    parser.add_argument("--cost-per-hour", type=float, default=None,
                        help="runner cost/hour; adds an estimated "
                             "saving-per-run figure")
    parser.add_argument("--fail-if-not-proven", action="store_true",
                        help="exit 1 unless overall verdict is "
                             "PROVEN_SAVING (for CI gates)")
    args = parser.parse_args(argv)
    try:
        result = compare(_read_csv(args.before_csv),
                         _read_csv(args.after_csv),
                         min_runs=args.min_runs,
                         min_saving_pct=args.min_saving_pct,
                         max_fail_increase_pp=args.max_fail_increase_pp,
                         cost_per_hour=args.cost_per_hour)
    except (OSError, TypeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        payload = dict(result)
        payload["jobs"] = [asdict(c) for c in result["jobs"]]
        for job in payload["jobs"]:
            for side in ("before", "after"):
                job[side].pop("success_durations", None)
        if payload.get("aggregate_effect_se") is not None and not \
                math.isfinite(payload["aggregate_effect_se"]):
            payload["aggregate_effect_se"] = (
                "inf" if payload["aggregate_effect_se"] > 0 else "-inf")
        for job in payload["jobs"]:
            # inf is not valid JSON for strict parsers; spell it out.
            if job["effect_se"] is not None and not math.isfinite(
                    job["effect_se"]):
                job["effect_se"] = "inf" if job["effect_se"] > 0 else "-inf"
        print(json.dumps(payload, indent=2))
    elif args.format == "markdown":
        print(render_markdown(result))
    else:
        print(render_text(result))
    if args.fail_if_not_proven and result["overall_verdict"] != "PROVEN_SAVING":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
