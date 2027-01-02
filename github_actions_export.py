#!/usr/bin/env python3
"""Export GitHub Actions job timings as a ci-audit CSV.

Two ways in, same CSV out (job,duration_s,status,commit_sha):

1. From the GitHub API (token from the environment, never an argument):

       GITHUB_TOKEN=... python3 github_actions_export.py \
           --repo owner/repo --limit 50 > timings.csv
       python3 ci_audit.py timings.csv

   A token is only needed for private repos / higher rate limits;
   public repos work without one. Create a fine-grained token with
   read-only Actions access. It is read from GITHUB_TOKEN or GH_TOKEN
   and is never printed.

2. Offline, from JSON you saved yourself (no network, no token):

       gh api repos/owner/repo/actions/runs/123/jobs > jobs.json
       python3 github_actions_export.py --from-json jobs.json > timings.csv

   --from-json accepts one jobs payload ({"jobs": [...]}) or a JSON
   list of such payloads / job objects, e.g. concatenated per-run
   exports merged with jq -s.

Job duration is completed_at - started_at. Conclusions map to
ci-audit statuses: success/failure/cancelled/skipped pass through,
timed_out and startup_failure count as failure, neutral/stale/
action_required are skipped (no verdict on the code), and jobs that
have not completed are skipped. Standard library only.
Original code; contains no employer code, data or references.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

API = "https://api.github.com"
CONCLUSION_MAP = {
    "success": "success",
    "failure": "failure",
    "timed_out": "failure",
    "startup_failure": "failure",
    "cancelled": "cancelled",
    "skipped": "skipped",
    # neutral / stale / action_required: no verdict -> row omitted
}


def _parse_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def job_to_row(job):
    """One GitHub Actions job object -> ci-audit row dict, or None."""
    if job.get("status") != "completed":
        return None
    status = CONCLUSION_MAP.get(job.get("conclusion") or "")
    if status is None:
        return None
    started = _parse_time(job.get("started_at"))
    completed = _parse_time(job.get("completed_at"))
    if started is None or completed is None:
        if status not in ("cancelled", "skipped"):
            return None  # a verdict with no timing would skew stats
        duration = 0.0
    else:
        duration = (completed - started).total_seconds()
        if duration < 0:
            return None
    name = str(job.get("name") or "").strip()
    if not name:
        return None
    return {"job": name, "duration_s": f"{duration:.0f}",
            "status": status,
            "commit_sha": str(job.get("head_sha") or "").strip()}


def jobs_to_rows(payloads):
    """Jobs payload(s) -> ci-audit rows.

    Accepts a {"jobs": [...]} dict, a list of job objects, or a list
    mixing both (merged per-run exports)."""
    if isinstance(payloads, dict):
        payloads = [payloads]
    rows = []
    for item in payloads or []:
        jobs = item.get("jobs", []) if isinstance(item, dict) else [item]
        if isinstance(item, dict) and "jobs" not in item:
            jobs = [item]  # a bare job object
        for job in jobs:
            if isinstance(job, dict):
                row = job_to_row(job)
                if row:
                    rows.append(row)
    return rows


def write_csv(rows, out):
    writer = csv.DictWriter(
        out, fieldnames=["job", "duration_s", "status", "commit_sha"])
    writer.writeheader()
    writer.writerows(rows)


def _api_get(path, token):
    request = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ci-audit-github-actions-export",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def fetch_rows(repo, limit, token):
    """Most recent `limit` workflow runs' jobs for owner/repo."""
    rows, page, seen = [], 1, 0
    while seen < limit:
        per_page = min(100, limit - seen)
        data = _api_get(
            f"/repos/{repo}/actions/runs?per_page={per_page}&page={page}",
            token)
        runs = data.get("workflow_runs", [])
        if not runs:
            break
        for run in runs:
            seen += 1
            # Every attempt, not just the latest: a job that failed
            # then passed on rerun of the same commit is exactly the
            # flake evidence ci-audit's commit_sha column looks for.
            attempts = range(1, int(run.get("run_attempt") or 1) + 1)
            for attempt in attempts:
                job_page = 1
                while True:  # matrix builds can exceed 100 jobs/run
                    jobs = _api_get(
                        f"/repos/{repo}/actions/runs/{run['id']}"
                        f"/attempts/{attempt}/jobs"
                        f"?per_page=100&page={job_page}", token)
                    rows.extend(jobs_to_rows(jobs))
                    if len(jobs.get("jobs", [])) < 100:
                        break
                    job_page += 1
        page += 1
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Export GitHub Actions job timings as ci-audit CSV")
    parser.add_argument("--repo", help="owner/repo (API mode)")
    parser.add_argument("--limit", type=int, default=50,
                        help="workflow runs to fetch (default 50)")
    parser.add_argument("--from-json", metavar="FILE",
                        help="convert saved jobs JSON instead of the API")
    parser.add_argument("--output", metavar="FILE",
                        help="write CSV here instead of stdout")
    args = parser.parse_args(argv)

    if bool(args.repo) == bool(args.from_json):
        parser.error("give exactly one of --repo or --from-json")
    if args.limit < 1:
        parser.error("--limit must be >= 1")
    if args.repo and (args.repo.count("/") != 1
                      or not all(args.repo.split("/"))):
        parser.error("--repo must look like owner/repo")

    try:
        if args.from_json:
            with open(args.from_json, encoding="utf-8") as f:
                rows = jobs_to_rows(json.load(f))
        else:
            token = os.environ.get("GITHUB_TOKEN") \
                or os.environ.get("GH_TOKEN")
            rows = fetch_rows(args.repo, args.limit, token)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ValueError, KeyError) as exc:
        print(f"error: bad GitHub Actions data: {exc}", file=sys.stderr)
        return 2
    except urllib.error.HTTPError as exc:
        hint = (" (private repo or rate limit? set GITHUB_TOKEN)"
                if exc.code in (401, 403, 404) else "")
        print(f"error: GitHub API {exc.code} {exc.reason}{hint}",
              file=sys.stderr)
        return 2
    except urllib.error.URLError as exc:
        print(f"error: cannot reach GitHub API: {exc.reason}",
              file=sys.stderr)
        return 2

    if not rows:
        print("error: no completed jobs found", file=sys.stderr)
        return 1
    if args.output:
        with open(args.output, "w", newline="", encoding="utf-8") as f:
            write_csv(rows, f)
    else:
        write_csv(rows, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
